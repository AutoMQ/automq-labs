"""Fresh synthetic wizard exports, never a real AWS profile or deployment."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from core import SetupError
from flows import AWSWizard
from i18n import use_language
from native_private_zone import ADDRESS, conflicts, validate_name, ZoneConflict
from native_terraform_delivery import _bind_dns_input, _kafka_digest, load
from native_terraform_lifecycle import validate_plan, NativeError
from setup import UI
from test_native_delivery import ManualJourneyUI, journey, unexpected
from test_native_terraform_lifecycle import private


def state_for(info):
    zone = info['private_zone']
    attrs = dict(id='ZTEST123', zone_id='ZTEST123', name=zone['name'], force_destroy=False,
                 tags={'AutoMQDeployment': zone['owner']},
                 vpc=[dict(vpc_id=info['vpc'], vpc_region=info['region'])])
    return dict(version=4, resources=[dict(mode='managed', type='aws_route53_zone', name='kafka',
                instances=[dict(attributes=attrs)])], outputs=dict(
                    zone_id=dict(value='ZTEST123', type='string'), zone_name=dict(value=zone['name'], type='string')))


def inventory(info, *, extra=False, more=False, owner=None, incomplete=False):
    zone = info['private_zone']

    def read(service, operation, *args):
        assert service == 'route53'
        if operation == 'list-hosted-zones-by-vpc':
            return dict(HostedZoneSummaries=[dict(Name='internal.')])
        assert 'ZTEST123' in args
        if operation == 'get-hosted-zone':
            return dict(HostedZone=dict(Id='/hostedzone/ZTEST123', Name=zone['name'] + '.',
                        Config=dict(PrivateZone=True), ResourceRecordSetCount=2),
                        VPCs=[dict(VPCId=info['vpc'], VPCRegion=info['region'])] * (2 if more else 1))
        if operation == 'list-tags-for-resource':
            return dict(ResourceTagSet=dict(ResourceId='ZTEST123', Tags=[
                dict(Key='AutoMQDeployment', Value=owner or zone['owner'])]))
        assert operation == 'list-resource-record-sets'
        return dict(IsTruncated=incomplete, ResourceRecordSets=[dict(Name=zone['name'] + '.', Type=t)
                     for t in (['NS', 'SOA', 'A'] if extra else ['NS', 'SOA'])])
    return read


class PrivateZoneTests(unittest.TestCase):
    def test_selection_remembers_and_checks_conflicts_without_writes(self):
        for lang in ('zh-CN', 'en'):
            with TemporaryDirectory() as tmp, use_language(lang):
                answers = iter(['', '', '', '', '2', ''])
                messages = []
                wizard = AWSWizard(Path(tmp) / "out", UI(read=lambda *a: next(answers), show=messages.append))
                wizard.delivery = Mock(side_effect=unexpected)
                wizard.state.update(name='sample', dns_mode='private', vpc=dict(VpcId='vpc-01234567'))
                wizard.aws = Mock(region='us-east-1')
                wizard.aws.read.return_value = dict(HostedZoneSummaries=[])
                wizard.dns()
                first = wizard.state['zone']
                self.assertEqual(first['Name'], 'sample.automq.internal.')
                self.assertNotIn('Id', first)
                wizard.dns()
                self.assertEqual(wizard.state['zone'], first)
                self.assertEqual([c.args[:2] for c in wizard.aws.read.call_args_list],
                                 [('route53', 'list-hosted-zones-by-vpc')] * 2)
                self.assertIn('推荐' if lang == 'zh-CN' else 'recommended', '\n'.join(messages))
                wizard.resource = Mock()
                wizard.dns()
                wizard.dns()
                self.assertEqual(wizard.resource.call_count, 2)
                self.assertEqual(wizard.state['_choices']['kafka.zone.source'], 'reuse')

    def test_domain_constraints(self):
        for value in ['-bad.internal', 'bad', '*.example.com', 'a..b', '10.2.3.4', 'route53.amazonaws.com']:
            with self.assertRaises(SetupError):
                validate_name(value)
        self.assertEqual(validate_name('Kafka.Example.'), 'kafka.example')
        self.assertEqual(conflicts('a.example', [dict(Name='example.'), dict(Name='sub.a.example.')]),
                         ['example', 'sub.a.example'])
        with self.assertRaises(ZoneConflict):
            conflicts('a.example', [dict(Name='A.EXAMPLE.')])

    def sample(self, platform='IAAS', mode='existing'):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name).resolve() / 'new'
        ui = ManualJourneyUI(platform, mode)
        ui.selections['How should Kafka get a private hosted zone?'] = 'terraform'
        with patch('core.AWS._run', side_effect=unexpected), patch('subprocess.Popen', side_effect=unexpected):
            self.assertEqual(journey(folder, platform, mode, ui)[0], 0)
        return folder / 'terraform'

    def test_all_console_modes_and_external_roles(self):
        for platform in ('IAAS', 'K8S'):
            for mode in ('new', 'existing'):
                with self.subTest(platform=platform, mode=mode):
                    root = self.sample(platform, mode)
                    info = load(root)
                    zone = info['private_zone']
                    self.assertEqual(zone['name'], info['name'] + '.automq.internal')
                    config = json.loads((root / 'dns/main.tf.json').read_bytes())
                    resource = config['resource']['aws_route53_zone']['kafka']
                    self.assertEqual(resource['vpc'], [dict(vpc_id=info['vpc'], vpc_region=info['region'])])
                    self.assertIs(resource['force_destroy'], False)
                    for part, sid in [('cluster', 'TlsDns'), ('console', 'ManagePrivateDNS')]:
                        policy = config['output'][part + '_dns_policy']['value']
                        self.assertEqual(policy['Statement'][0]['Sid'], sid)
                        self.assertEqual(policy['Statement'][0]['Resource'],
                                         ['arn:aws:route53:::hostedzone/${aws_route53_zone.kafka.zone_id}'])
                        self.assertNotIn('hostedzone/', (root.parent / f'iam/{part}-permissions.json').read_text())
                    doc = (root / 'README.md').read_text()
                    self.assertIn('terraform -chdir=terraform/dns output -raw zone_id', doc)
                    self.assertLess(doc.index('terraform -chdir=terraform/dns init'),
                                    doc.index('terraform -chdir=terraform/kafka init'))
                    if 'input_sha256' in info:
                        path = root.parent / 'state/records/kafka.inputs.json'
                        with patch('native_private_zone.installed', return_value='ZTEST123'):
                            for _ in range(2):
                                _bind_dns_input(root, info, path, 'ZTEST123')
                            values = json.loads(path.read_bytes())
                            values.pop('console_endpoint')
                            self.assertEqual(values['prepared_compute_specs']['dns_zone'], 'ZTEST123')
                            self.assertEqual(_kafka_digest(root, info, values), info['input_sha256'])
                            values['prepared_compute_specs']['dns_zone'] = 'ZOTHER'
                            with self.assertRaises(ValueError):
                                _kafka_digest(root, info, values)

    def test_readiness_requires_deployed_zone_and_matching_endpoints(self):
        from contextlib import nullcontext
        from native_terraform_lifecycle import _digest
        from verification_flow import ready
        root = self.sample()
        info = load(root)
        path = root.parent / 'state/records/kafka.inputs.json'
        with patch('native_private_zone.installed', return_value='ZTEST123') as zone:
            _bind_dns_input(root, info, path, zone.return_value)
            record = dict(variables_sha256=_digest(path, private=True))
            rows = [dict(protocol=p, bootstrapServers='broker.' + info['private_zone']['name'] + ':9092')
                    for p in info['listeners']]
            with patch('verification_flow._read_journal', return_value=record), \
                    patch('verification_flow.checked_output', return_value='instance'), \
                    patch('verification_flow.console_client', return_value=nullcontext()), \
                    patch('verification_flow.wait_for_endpoints', return_value=({'kafkaClusterId': 'cluster'}, rows)) as wait:
                self.assertEqual(ready(Mock(), root, info, None, 'run')['cluster_id'], 'cluster')
                rows[0]['bootstrapServers'] += ',broker.other.internal:9092'
                with self.assertRaises(ValueError):
                    ready(Mock(), root, info, None, 'run')
                zone.return_value = 'ZOTHER'
                with self.assertRaises(ValueError):
                    ready(Mock(), root, info, None, 'run')
                self.assertEqual(wait.call_count, 2)

    def test_remove_exact_owned_private_zone_only(self):
        root = self.sample()
        info = load(root)
        child = root / 'dns'
        state = state_for(info)
        private(child / 'terraform.tfstate', json.dumps(state).encode())
        attrs = state['resources'][0]['instances'][0]['attributes']
        auto = json.loads((child / 'ordinary.auto.tfvars.json').read_bytes())
        plan = dict(applyable=True, complete=True, resource_changes=[dict(address=ADDRESS, mode='managed',
                    change=dict(actions=['delete'], before=attrs, after=None))],
                    variables=dict(ordinary=dict(value=auto['ordinary'])))
        with patch('core.AWS.read', side_effect=inventory(info)):
            validate_plan(json.dumps(plan).encode(), ADDRESS, 'delete', directory=child)
            for field, value in [('vpc', []), ('tags', {}), ('id', 'ZOTHER'), ('force_destroy', True)]:
                changed = deepcopy(plan)
                changed['resource_changes'][0]['change']['before'][field] = value
                with self.assertRaises(NativeError):
                    validate_plan(json.dumps(changed).encode(), ADDRESS, 'delete', directory=child)
        for change in (dict(more=True), dict(extra=True), dict(owner='other'), dict(incomplete=True)):
            with patch('core.AWS.read', side_effect=inventory(info, **change)), self.assertRaises(ZoneConflict):
                validate_plan(json.dumps(plan).encode(), ADDRESS, 'delete', directory=child)

    def test_removal_waits_for_consumers_and_rechecks_after_approval(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from setup import main
        from native_terraform_lifecycle import _control, _digest, _package, _write_journal, lifecycle
        from native_terraform_bundle import _status
        from test_native_terraform_lifecycle import FakeTerraform
        root = self.sample()
        child = root / 'dns'
        info = load(root)
        state = state_for(info)
        attrs = state['resources'][0]['instances'][0]['attributes']
        auto = json.loads((child / 'ordinary.auto.tfvars.json').read_bytes())
        plan = dict(applyable=True, complete=True, resource_changes=[dict(address=ADDRESS, mode='managed',
                    change=dict(actions=['delete'], before=attrs, after=None))],
                    variables=dict(ordinary=dict(value=auto['ordinary'])))
        control = _control(child)
        private(child / 'terraform.tfstate', json.dumps(state).encode())
        private(child / '.terraform.lock.hcl', b'fixture')
        private(control / 'empty-input.json', b'{}\n')
        address, digest = _package(child)
        _write_journal(control, dict(stage='installed', address=address, package_sha256=digest,
            variables_sha256=_digest(control / 'empty-input.json'), lock_sha256=_digest(child / '.terraform.lock.hcl'),
            state_sha256=_digest(child / 'terraform.tfstate')))
        fake = FakeTerraform(child, ADDRESS)
        fake.bad_plan = json.dumps(plan).encode()
        ui = Mock()
        cmd = ['--cleanup-from', str(root.parent)]
        with patch('setup.UI', return_value=ui), patch('subprocess.Popen', side_effect=unexpected), \
                patch('native_terraform_delivery.prerequisites'), patch('core.AWS.read', side_effect=inventory(info)) as aws, \
                patch('native_terraform_lifecycle._runner', return_value=fake), redirect_stdout(StringIO()), \
                patch.dict(lifecycle.__kwdefaults__, dependency_check=lambda p: ('metadata_matches', {})):
            with patch('native_terraform_bundle._status', side_effect=lambda p: 'installed' if p.name == 'kafka' else _status(p)), \
                    patch('native_terraform_delivery.bundle_lifecycle', return_value=1):
                self.assertEqual(main(cmd), 1)
                self.assertFalse(fake.calls)
            ui.confirm_dialog.return_value = False
            self.assertEqual(main(cmd), 0)
            self.assertEqual(_status(child), 'planned_destroy')
            self.assertFalse(fake.applied)

            def drift(*args, **kw):
                aws.side_effect = inventory(info, more=True)
                return True

            ui.confirm_dialog.side_effect = drift
            self.assertEqual(main(cmd), 1)
            self.assertFalse(fake.applied)
            aws.side_effect = inventory(info)
            ui.confirm_dialog.side_effect = None
            ui.confirm_dialog.return_value = True
            self.assertEqual(main(cmd), 0)
            self.assertEqual(_status(child), 'destroyed')
            self.assertEqual(main(cmd), 0)
            self.assertEqual(fake.applied, ['delete'])

    def test_return_and_old_checkpoint_do_not_change_reuse_to_create(self):
        from configuration_checkpoint import ConfigurationCheckpoint
        from core import Back
        with TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / 'out'
            def wizard(resume):
                w = AWSWizard(folder, UI(read=lambda *a: '', show=lambda *a: None), resume=resume)
                w.nodes = ['dns', 'after']
                w.delivery = Mock(side_effect=unexpected)
                w.resource = Mock()
                return w
            first = wizard(False)
            state = dict(name='old', dns_mode='private', configuration_mode='manual',
                         zone=dict(Name='old.internal.', Id='ZEXISTING'))
            first.snapshots = [state]
            first.state = state
            ConfigurationCheckpoint(folder).save(first, {}, 1)
            restored = wizard(True)
            restored.after = Mock(side_effect=[Back(), None])
            restored.run(persist=True, resume=True)
            restored.resource.assert_called_once()
            self.assertEqual(restored.state['zone'], state['zone'])
            self.assertEqual(restored.state['_choices']['kafka.zone.source'], 'reuse')
