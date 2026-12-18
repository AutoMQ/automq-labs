"""Only synthetic records, Terraform responses and IAM session evidence."""
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from native_dns_cleanup import (_audit, _record, _template, _apply_records, inspect_records,
                                check_records_plan, retire_records)
from native_private_zone import ZoneConflict
from test_native_terraform_lifecycle import private


class BrokerCleanupTests(unittest.TestCase):
    def setUp(self):
        self.host = '10-0-1-8-abc-kf-12345678.example.internal'
        self.ip = '10.0.1.8'
        self.rows = {self.host: (self.ip, [('receipt', 'CREATE')])}
        self.info = dict(account='123456789012', region='us-east-1')
        self.spec = _template(self.info, 'ZTEST', self.rows)
        self.label, = self.spec['resource']['aws_route53_record']
        self.attrs = dict(self.spec['resource']['aws_route53_record'][self.label], id=self.spec['import'][0]['id'])

    def plan(self, importing):
        change = dict(actions=['delete'], before=self.attrs, after=None)
        if importing:
            change.update(actions=['no-op'], importing={'id': self.attrs['id']}, after=self.attrs)
        return dict(applyable=True, complete=True, errored=False, resource_changes=[dict(
            type='aws_route53_record', name=self.label, change=change, address='aws_route53_record.' + self.label,
            mode='managed', provider_name='registry.terraform.io/hashicorp/aws')])

    def test_exact_record_and_author(self):
        row = dict(Name=self.host + '.', TTL=60, Type='A', ResourceRecords=[dict(Value=self.ip)])
        for edit in ({'TTL': 30}, {'AliasTarget': {}}, {'Type': 'AAAA'}, {'ResourceRecords': [dict(Value='10.0.1.9')]}):
            with self.assertRaises(ZoneConflict):
                _record(dict(row, **edit), 'kf-12345678', 'example.internal')
        self.assertEqual(_record(row, 'kf-12345678', 'example.internal'), (self.host, self.ip))
        role = dict(create_date=datetime.now(timezone.utc).isoformat(), unique_id='original', arn='fixture')
        rr = dict(name=self.host, tTL=60, type='A', resourceRecords=[dict(value=self.ip)])
        change = dict(action='CREATE', resourceRecordSet=rr)
        actor = dict(type='AssumedRole', principalId='original:session', sessionContext=dict(sessionIssuer=dict(arn='fixture')))
        event = dict(recipientAccountId=self.info['account'], eventSource='route53.amazonaws.com', userIdentity=actor,
                     requestParameters=dict(hostedZoneId='ZTEST', changeBatch=dict(changes=[change])))
        def evidence():
            aws = Mock()
            aws.read.side_effect = [dict(Events=[], NextToken='next'),
                                    dict(Events=[dict(CloudTrailEvent=json.dumps(event), EventId='receipt')])]
            return _audit(aws, self.info, 'ZTEST', role, {self.host: self.ip})
        self.assertEqual(evidence()[self.host], [('receipt', 'CREATE')])
        for key, bad in [('principalId', 'other:session'), ('type', 'IAMUser')]:
            with patch.dict(actor, {key: bad}), self.assertRaises(ZoneConflict):
                evidence()
        with patch.dict(rr, tTL=120), self.assertRaises(ZoneConflict):
            evidence()
        with patch.dict(change, action='DELETE'), self.assertRaises(ZoneConflict):
            evidence()

    def test_eks_live_review_then_dns_only_resume(self):
        from core import tags
        from eks import workload_identity_trust
        info = dict(self.info, platform='eks', mode='new_console', name='fixture', namespace='kafka', vpc='vpc-fixture',
                    context='arn:aws:eks:us-east-1:123456789012:cluster/demo',
                    private_zone=dict(name='example.internal'), eks_roots={'workload-iam': 'digest'})
        name = 'automq-setup-fixture-cluster-role'
        arn = 'arn:aws:iam::123456789012:role/' + name
        info['workloads'] = dict(cluster=dict(method='pod', namespace='kafka', serviceAccount='broker', arn=arn))
        trust = workload_identity_trust(info['account'], 'kafka', 'broker', 'pod', cluster_arn=info['context'])
        role = dict(arn=arn, name=name, unique_id='original', assume_role_policy=json.dumps(trust),
                    tags={x['Key']: x['Value'] for x in tags('fixture', 'workload')})
        assoc = dict(role_arn=arn, cluster_name='demo', namespace='kafka', service_account='broker')
        cluster = 'kf-12345678'

        def resource(kind, key, attrs):
            return dict(mode='managed', type=kind, name=key, instances=[dict(attributes=attrs)])

        states = {
            'kafka': dict(outputs=dict(instance_id=dict(value=cluster)),
                          resources=[resource('automq_kafka_instance', 'kafka', dict(id=cluster, name='fixture'))]),
            'workload-iam': dict(outputs=dict(cluster_role_arn=dict(value=arn)), resources=[
                resource('aws_iam_role', 'cluster', role), resource('aws_eks_pod_identity_association', 'cluster', assoc)])}
        broker = dict(Name=self.host + '.', TTL=60, Type='A', ResourceRecords=[dict(Value=self.ip)])
        cname = dict(Name=cluster + '.example.internal.', Type='CNAME')
        live = [broker, cname]
        status = {key: 'installed' for key in states}
        with TemporaryDirectory() as tmp, patch('native_dns_cleanup._owned', return_value='ZTEST'), \
                patch('native_dns_cleanup.verify_live', return_value=live), \
                patch('native_dns_cleanup._audit', return_value={self.host: [('receipt', 'CREATE')]}), \
                patch('native_terraform_bundle._status', side_effect=lambda child: status[child.name]), \
                patch('core.AWS.read', return_value=dict(NetworkInterfaces=[])) as interfaces:
            root = Path(tmp)
            for key, state in states.items():
                (root / key).mkdir()
                state.update(version=4, serial=1, lineage=key)
                private(root / key / 'terraform.tfstate', json.dumps(state).encode())
            _, rows, snapshot = inspect_records(root, info, active=True)
            self.assertEqual((rows, len(snapshot)), (self.rows, 2))
            interfaces.assert_not_called()
            live.remove(cname)
            for key in states:
                path = root / key / 'terraform.tfstate'
                path.rename(path.with_suffix('.tfstate.backup'))
                private(path, json.dumps(dict(version=4, serial=2, lineage=key, resources=[])).encode())
                status[key] = 'destroyed'
            self.assertEqual(inspect_records(root, info, vacant=True)[1], rows)
            with patch.dict(info['workloads']['cluster'], serviceAccount='other'), self.assertRaises(ZoneConflict):
                inspect_records(root, info, vacant=True)
            review = Mock(root=root, info=info, zone_id='ZTEST', records=rows, pending=['dns'],
                          confirmed=True, preview=False)
            def retire(folder, target, zone, reviewed, recheck, ui):
                self.assertEqual((folder, zone, reviewed), (root, 'ZTEST', self.rows))
                recheck()
                live.clear()
            with patch('native_dns_cleanup._apply_records', side_effect=retire) as apply:
                live.append(cname)
                with self.assertRaises(ZoneConflict):
                    retire_records(Mock(), review)
                live.remove(cname)
                interfaces.return_value = dict(NetworkInterfaces=[{}])
                with self.assertRaises(ZoneConflict):
                    retire_records(Mock(), review)
                interfaces.return_value = dict(NetworkInterfaces=[])
                review.preview = True
                with self.assertRaises(ZoneConflict):
                    retire_records(Mock(), review)
                apply.assert_not_called()
                review.preview = False
                retire_records(Mock(), review)
                apply.assert_called_once()

    def test_plans_are_import_only_then_exact_delete(self):
        for importing in [False, True]:
            check_records_plan(self.plan(importing), self.spec, importing)
            for field, value in [('type', 'TXT'), ('zone_id', 'ZOTHER'), ('records', ['10.0.0.2']), ('allow_overwrite', True)]:
                plan = deepcopy(self.plan(importing))
                plan['resource_changes'][0]['change']['before'][field] = value
                with self.assertRaises(ZoneConflict):
                    check_records_plan(plan, self.spec, importing)
            for mutation in [dict(resource_drift=[{}]), dict(complete=False), dict(resource_changes=[]),
                             dict(deferred_changes=[{}]), dict(problems=[{}]), dict(errored=True)]:
                with self.assertRaises(ZoneConflict):
                    check_records_plan(dict(self.plan(importing), **mutation), self.spec, importing)
            plan = self.plan(importing)
            plan['resource_changes'][0]['change']['after_unknown'] = {'name': True}
            with self.assertRaises(ZoneConflict):
                check_records_plan(plan, self.spec, importing)
            plan = self.plan(importing)
            plan['resource_changes'][0]['change']['actions'] = ['delete', 'create']
            with self.assertRaises(ZoneConflict):
                check_records_plan(plan, self.spec, importing)

    def test_changed_or_new_records_and_partial_cleanup_stop(self):
        review = Mock(root=Path('/fixture'), info=self.info, zone_id='ZTEST', records=self.rows,
                      pending=['dns'], confirmed=True, preview=False)
        for rows in (dict(self.rows, other=('10.1.2.3', [])), {self.host: (self.ip, [('new','CREATE')])}):
            with patch('native_terraform_bundle._status', return_value='destroyed'), \
                    patch('native_dns_cleanup.inspect_records', return_value=('ZTEST', rows, [])), \
                    patch('native_dns_cleanup._apply_records') as apply, self.assertRaises(ZoneConflict):
                retire_records(Mock(), review)
            apply.assert_not_called()
        with patch('native_terraform_bundle._status', return_value='installed'), self.assertRaises(ZoneConflict):
            retire_records(Mock(), review)

    def test_real_saved_file_sequence_and_no_reuse_after_removal(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'dns/.automq-native-lifecycle').mkdir(mode=0o700, parents=True)
            private(root / 'dns/.terraform.lock.hcl', b'fixture')
            private(root / 'dns/.automq-native-lifecycle/journal.json', b'fixture')
            steps = []
            stage = root / 'dns/.automq-native-lifecycle/dns-records'

            def run(args, timeout):
                if args[0] == 'plan':
                    self.assertEqual('-destroy' in args, bool(steps))
                    private(Path(next(a[5:] for a in args if a.startswith('-out='))), b'fixture')
                elif args[0] == 'show':
                    return json.dumps(self.plan(not steps)).encode()
                elif args[0] == 'apply':
                    self.assertNotIn('-auto-approve', args)
                    self.assertEqual(Path(args[-1]).parent, stage)
                    steps.append('delete' if steps else 'import')
                    private(stage / 'terraform.tfstate', steps[-1].encode())
                elif args[0] == 'state':
                    return self.spec['import'][0]['to'].encode() if len(steps) == 1 else b''
                else:
                    self.assertEqual(args[0], 'init')
                return b''
            with patch('native_dns_cleanup._runner', return_value=run):
                _apply_records(root, self.info, 'ZTEST', self.rows, Mock(), Mock())
                with self.assertRaises(ZoneConflict):
                    _apply_records(root, self.info, 'ZTEST', self.rows, Mock(), Mock())
            self.assertEqual(steps, ['import', 'delete'])
            from native_dns_cleanup import check_receipt
            check_receipt(root, False)
            (stage / 'journal.json').write_text('{"stage": "uncertain"}')
            with self.assertRaises(ZoneConflict):
                check_receipt(root, False)
