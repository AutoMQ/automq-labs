"""Offline EKS checks. Real exported bundle, CLI, client records and compensation."""
from contextlib import redirect_stdout, nullcontext
from io import StringIO
import json
import unittest
from unittest.mock import Mock, patch

from certificates import local_test_tls, test_client_directory
from native_terraform_lifecycle import _control, _digest, _package, _write_journal
from setup import main
from test_verification_access import Console
from test_verification_client import Probe
from verification import success
from verification_eks import PodRoute, PORTS
from verification_runners import job, POD


def fixture(case):
    from test_resource_strategy import Answers, StrategyTests as _Strategy
    ui = Answers('K8S', 'new', 'create')
    ui.home_tags = ['8.4.19-aws']
    ui.selections['TLS server certificate'] = 'test'
    ui.selections['How will you open Console?'] = 'local'
    ui.multi = lambda t, *a, **kw: {'Kafka transport': '1,2', 'Kafka authentication': '1,2,3'}.get(t, '1')
    ask = ui.prompt
    ui.prompt = lambda t, *a, **kw: 'orders' if t == 'Enter cluster name' else ask(t, *a, **kw)
    from tempfile import TemporaryDirectory
    tmp = TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    from pathlib import Path
    directory, tls = local_test_tls(Path(tmp.name), 'orders.automq.internal', client_id='c' * 32)

    def issue(records, domain, client_id):
        case.assertEqual(domain, 'orders.automq.internal')
        path = test_client_directory(records, client_id)
        directory.rename(path)
        return path, tls

    with patch('certificates.local_test_tls', side_effect=issue):
        root, info = _Strategy.export(case, ui)
    case.assertEqual(set(info['listeners']), set(PORTS))
    case.assertIn('eks_forward', info)
    return root, info


class PodCheck(unittest.TestCase):
    def setUp(self):
        self.root, self.info = fixture(self)
        self.out = self.root.parent
        self.ui = Mock()
        self.ui.confirm_dialog.return_value = True
        self.ui.prompt.side_effect = AssertionError('No client fields expected')
        self.ui.choose.side_effect = AssertionError('No other client choice expected')
        self.cmp = Console(self)
        self.probes = [Probe() for _ in PORTS]
        self.endpoints = {k: 'kf-test.orders.automq.internal:' + str(v) for k, v in PORTS.items()}

    def run_cli(self, *args):
        with patch('setup.UI', return_value=self.ui), redirect_stdout(StringIO()):
            return main(['--verify-from', str(self.out), *args])

    def test_approval_only_and_advanced_cancel(self):
        self.ui.confirm_dialog.return_value = False
        with patch('verification_flow.verify') as start:
            self.assertEqual(self.run_cli(), 0)
            self.ui.confirm_dialog.assert_called_once()
            self.assertIn('SCRAM', str(self.ui.confirm_dialog.call_args))
            self.ui.prompt.side_effect = ['test', 'example.invalid/test@sha256:' + 'a'*64, 'client-check']
            self.assertEqual(self.run_cli('--verification-client', 'custom'), 0)
            self.assertIn('client-check', str(self.ui.explain.call_args_list))
            start.assert_not_called()
        self.assertFalse((self.root / 'verification/runner.json').exists())
        self.assertFalse((self.root / 'verification-runs').exists())

    def test_already_installed_explicit_check_only(self):
        self.ui.confirm_dialog.return_value = False
        with patch('native_terraform_bundle._status', return_value='installed'), \
                patch('native_terraform_delivery.bundle_lifecycle', side_effect=AssertionError()) as deploy, \
                patch('native_apply_recovery.interrupted', return_value=None), \
                patch('setup.UI', return_value=self.ui), redirect_stdout(StringIO()):
            self.assertEqual(main(['--deploy-from', str(self.out), '--with-verification']), 0)
            deploy.assert_not_called()
            self.ui.confirm_dialog.assert_called_once()
            self.assertIn('SCRAM', str(self.ui.confirm_dialog.call_args))
            self.assertFalse((self.root / 'verification-runs').exists())

    def test_uninstall_proof_for_pod_run_is_read_only_and_rejects_changed_grants(self):
        from verification import fingerprint, Journal, private_folder, unfinished_runs
        from verification_access import session
        from verification_flow import verify
        token = 'd' * 32
        path = private_folder(private_folder(self.root / 'verification-runs') / token)
        log = Journal(path, {})
        target = dict(run_id=token, cluster_id=self.cmp.cluster, endpoints=self.endpoints)
        delivery = fingerprint(self.info)
        log.update(schema=1, run_id=token, config=POD, delivery=delivery, target=target, ready=True,
                   binding=fingerprint([POD, target, delivery]), phase='finished', pending=[], listeners={},
                   environment='incomplete', cleanup='incomplete')
        with patch('verification_flow.checked_output', return_value='kf-test'), \
                patch('verification_flow.console_client', side_effect=lambda *a: nullcontext(self.cmp)), \
                patch('verification_eks.PodRoute', side_effect=AssertionError('no new client')):
            with session(self.root, self.info, log) as access:
                for protocol in PORTS:
                    access.prepare(protocol, {})
                self.cmp.changes.clear()
                topics, grants, users = access.cleanup_scope()
                self.assertFalse(topics)
                self.assertCountEqual(grants, [(p, 2) for p in PORTS if p != 'PLAINTEXT'])
                self.assertCountEqual(users, ['user', 'plain_user'])
                self.cmp.extra = True
                with self.assertRaises(ValueError):
                    access.cleanup_scope()
                self.cmp.extra = False
                self.assertFalse(self.cmp.changes)
            reviewed = unfinished_runs(self.root, self.info)[token]
            log.update(pending=['SSL'])
            with self.assertRaises(ValueError):
                verify(self.ui, self.root, self.info, POD, action='cleanup', previous=token, reviewed=reviewed)
            self.assertFalse(self.cmp.changes)
            log.update(pending=[])
            self.assertEqual(verify(self.ui, self.root, self.info, POD, action='cleanup',
                                    previous=token, reviewed=reviewed), 0)
            self.assertFalse(self.cmp.users or self.cmp.grants or unfinished_runs(self.root, self.info))

    def test_four_protocols_and_denied_anonymous(self):
        path = self.out / 'state/records/kafka.inputs.json'
        address, digest = _package(self.root / 'kafka')
        _write_journal(_control(self.root / 'kafka'), dict(stage='installed', address=address,
            package_sha256=digest, variables_sha256=_digest(path), lock_sha256='a'*64, state_sha256='b'*64))

        def target(ui, root, info, cfg, token):
            return dict(run_id=token, cluster_id=self.cmp.cluster, endpoints=self.endpoints)

        def broker(servers, cluster_id, dial, created, owned):
            protocol = next(k for k,v in self.endpoints.items() if v == servers)
            probe = self.probes[list(PORTS).index(protocol)]
            probe.metadata = lambda timeout: self.cmp.cluster
            probe.denied = False

            def create(name, timeout):
                created(None)
                if self.deny and protocol == 'PLAINTEXT':
                    probe.denied = True
                    raise PermissionError()
                self.cmp.sequence += 1
                tid = str(self.cmp.sequence) * 22
                self.cmp.topics[tid] = dict(topicId=tid, name=name, system=False)
                probe.live[name] = tid
                created(tid)
            probe.create = create
            probe.delete = Mock(side_effect=PermissionError())
            return probe

        with patch('verification_flow.ready', side_effect=target), \
                patch('verification_flow.checked_output', return_value='kf-test'), \
                patch('verification_flow.console_client', side_effect=lambda *a: nullcontext(self.cmp)), \
                patch('verification_eks.PodRoute') as route, patch('verification_local.BrokerCheck', side_effect=broker):
            for self.deny in (False, True):
                self.assertEqual(self.run_cli(), int(self.deny))
                reports = list((self.root / 'verification-runs').glob('*/report.json'))
                self.assertEqual(len(reports), 1 + int(self.deny))
                report, = [row for row in map(lambda f: json.loads(f.read_text()), reports) if success(row) != self.deny]
                self.assertEqual(report['config'], POD)
                self.assertEqual(report['cleanup'], 'clean')
                self.assertEqual(set(report['listeners']), set(PORTS))
                self.assertFalse(self.cmp.users or self.cmp.grants or self.cmp.topics)
                for proto, row in report['listeners'].items():
                    self.assertEqual(row['count'], 0 if self.deny and proto == 'PLAINTEXT' else 100, row)
                self.assertNotIn(self.cmp.marker, json.dumps(report) + str(self.ui.method_calls))
                self.assertNotIn('PRIVATE KEY', json.dumps(report) + str(self.ui.method_calls))
            self.assertEqual(route.return_value.connections.call_count, 8)
            self.assertEqual(self.ui.confirm_dialog.call_count, 2)

    def test_tls_authenticates_entry_and_broker_not_loopback(self):
        import ssl
        from verification_local import generated, tls_context
        identity = generated(self.root, self.info['test_mtls'])
        folder = test_client_directory(self.root.parent, self.info['test_mtls']['id'])
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(folder / 'server.pem', folder / 'server.key')
        server.load_verify_locations(cadata=identity['ca'])
        server.verify_mode = ssl.CERT_REQUIRED
        client = tls_context(identity)

        def handshake(host):
            a, b = ssl.MemoryBIO(), ssl.MemoryBIO()
            left = client.wrap_bio(a, b, server_hostname=host)
            right = server.wrap_bio(b, a, server_side=True)
            for _ in range(10):
                for side in [left, right]:
                    try:
                        side.do_handshake()
                    except ssl.SSLWantReadError:
                        continue
                if left.version() and right.version():
                    self.assertTrue(right.getpeercert())
                    return
            self.fail('TLS handshake did not finish')

        handshake('kf-test.orders.automq.internal')
        handshake('broker-1.orders.automq.internal')
        with self.assertRaises(ssl.SSLCertVerificationError):
            handshake('127.0.0.1')

    def test_saved_runner_switch_and_post_deployment(self):
        from verification_flow import offer_after_deployment
        from native_terraform_ec2_bootstrap import _write_private
        path = self.root / 'verification/runner.json'
        cfg = dict(namespace='approved', image='example.invalid/test@sha256:' + 'b'*64, secret='client')
        _write_private(path, cfg)
        with patch('verification_flow.verify', return_value=0) as start:
            self.assertEqual(self.run_cli(), 0)
            self.assertEqual(start.call_args.args[3], cfg)
            self.assertEqual(self.run_cli('--verification-client', 'auto'), 0)
            self.assertEqual(start.call_args.args[3], POD)
            self.assertEqual(json.loads(path.read_text()), cfg)
            path.unlink()
            self.ui.choose.side_effect = lambda title, fetch, *a, **kw: fetch()[0]
            self.ui.confirm_dialog.reset_mock()
            self.assertEqual(offer_after_deployment(self.ui, self.root, self.info), 0)
            self.ui.confirm_dialog.assert_called_once()
            self.assertEqual(start.call_args.args[3], POD)


class RouteTests(unittest.TestCase):
    def setUp(self):
        r = self.route = PodRoute.__new__(PodRoute)
        r.kube, r.root = ['kubectl'], '.'
        r.release, r.instance = 'kf-id-automq-enterprise', 'kf-id'
        r.zone, r.bootstrap, r.namespace, r.account = 'x.internal', 'kf-id.x.internal', 'test', 'sa'
        owner = r.release + '-controller'
        meta = dict(name=owner + '-loadbalancer', namespace='test', annotations={
            'meta.helm.sh/release-name': 'kf-id', 'meta.helm.sh/release-namespace': 'test'})
        self.service = dict(metadata=meta, spec=dict(type='LoadBalancer', selector={
            'app.kubernetes.io/instance': r.release, 'app.kubernetes.io/component': 'controller'},
            ports=[dict(protocol='TCP', port=19112, targetPort=9112)]),
            status=dict(loadBalancer=dict(ingress=[dict(hostname='nlb.local')])))
        self.records = [dict(Name=r.bootstrap + '.', Type='CNAME', ResourceRecords=[dict(Value='nlb.local.')])]
        self.hosts, lines, self.uids = [], [], {}
        for i in range(3):
            pod = owner + '-' + str(i)
            uid = self.uids[pod] = '12345678-1234-1234-1234-12345678901' + str(i)
            ip = '10.1.2.' + str(10+i)
            host = 'broker' + str(i) + '.x.internal'
            self.hosts.append(host)
            self.records.append(dict(Name=host+'.', Type='A', ResourceRecords=[dict(Value=ip)]))
            lines.append(f'{pod}|{uid}|{ip}|sa|StatefulSet|{owner}|True|9092 9112|')
        self.pods = '\n'.join(lines)
        self.address = r.bootstrap + ':19112'
        self.bind()

    def bind(self):
        self.route.bind(self.service, self.pods, self.records, {'SASL_SSL': self.address})

    def test_kafka_metadata_distinct_brokers_and_tls_names(self):
        from contextlib import ExitStack
        from verification_wire import BrokerCheck, pack, text, Reader
        cluster = 'a'*22

        def metadata(*args):
            rows = b''.join(pack('i', i) + text(host, True) + pack('i', 9112) + b'\0\0'
                            for i, host in enumerate(self.hosts))
            return Reader(pack('i', 0) + b'\4' + rows + text(cluster, True) + pack('i', 0) + b'\1')

        process = Mock()
        process.poll.return_value = None
        with patch('final_deployment.forward_console_process',
                   side_effect=lambda *a, **kw: nullcontext(('http://127.0.0.1:3456', process))) as forward, \
                patch('verification_eks.read', side_effect=lambda cmd, *a, **kw: self.uids[cmd[-3]]) as uid, \
                patch('verification_eks.socket.create_connection'), patch('verification_eks.Channel') as channel, \
                patch('verification_local.tls_context') as tls, ExitStack() as stack:
            channel.return_value.call.side_effect = metadata
            def probe():
                dial = self.route.connections(stack, 'SASL_SSL', {'mechanism': 'SCRAM-SHA-512'})
                return BrokerCheck(self.address, cluster, dial, None).metadata(10)
            self.assertEqual(probe(), cluster)
            commands = [c.args[1] for c in forward.call_args_list]
            self.assertEqual([c[-2] for c in commands], ['pod/'+p for p in [next(iter(self.uids)), *self.uids]])
            self.assertTrue(all(c[-1] == '0:9112' and c[-3] == '127.0.0.1' for c in commands))
            self.assertEqual([c.kwargs['server_hostname'] for c in tls.return_value.wrap_socket.call_args_list],
                             [self.route.bootstrap, *self.hosts])
            self.assertEqual(channel.return_value.authenticate.call_count, 4)
            self.hosts[-1] = self.hosts[0]
            with self.assertRaises(ValueError):
                probe()
            self.hosts[-1] = '10.1.2.10'  # alias to the first broker
            with self.assertRaises(ValueError):
                probe()
            uid.side_effect = None
            uid.return_value = 'replacement'
            channel.reset_mock()
            with self.assertRaises(ValueError):
                probe()
            channel.assert_not_called()

    def test_unknown_address_port_and_wrong_service_rejected(self):
        for invalid in ('other.x.internal:9112', 'broker0.x.internal:19112', self.address, '10.1.2.11:9092'):
            with self.assertRaises(ValueError):
                self.route.resolve('SASL_SSL', invalid, False)
        self.service['spec']['ports'][0]['targetPort'] = 9092
        with self.assertRaises(ValueError):
            self.bind()
        self.service['spec']['ports'][0]['targetPort'] = 9112
        self.pods = self.pods.replace('10.1.2.11', '10.1.2.10')
        with self.assertRaises(ValueError):
            self.bind()

    def test_bind_original_kubeconfig_and_reject_wrong_namespace(self):
        from pathlib import Path
        info = dict(namespace='test', mode='new_console', context='eks', private_zone=dict(name=self.route.zone),
                    workloads=dict(cluster=dict(serviceAccount='sa')))
        inputs = dict(kubernetes_namespace='test', kubernetes_service_account='sa', dns_zone='Z1')
        target = dict(endpoints={'SASL_SSL': self.address})
        with patch('verification_eks.account'), patch('verification_flow.checked_output', return_value='kf-id'), \
                patch('verification_flow.original_vars', return_value=dict(prepared_compute_specs=inputs)), \
                patch('verification_flow.approved_kubeconfig', return_value='/fixture/config'), \
                patch('verification_eks.context', return_value=(['kubectl'], 'uid')) as context, \
                patch('native_private_zone.installed', return_value='Z1'), \
                patch('native_private_zone.verify_live', return_value=self.records), \
                patch('verification_eks.read', side_effect=['yes', self.service, self.pods]) as read:
            self.assertEqual(PodRoute(Path('.'), info, target).pods, self.route.pods)
            context.assert_called_once_with(info, 'eks', 'test', read, config='/fixture/config')
            inputs['kubernetes_namespace'] = 'different'
            with self.assertRaises(ValueError):
                PodRoute(Path('.'), info, target)

    def test_secret_projection(self):
        cfg = dict(namespace='approved', image='example.invalid/check@sha256:'+'a'*64, secret='restricted')
        def spec(listeners):
            return job(cfg, 'test', 'data', listeners)['spec']['template']['spec']
        self.assertNotIn('volumes', spec(['PLAINTEXT']))
        source = spec(['PLAINTEXT', 'SASL_SSL'])['volumes'][0]['secret']
        self.assertEqual(source['items'], [dict(key='SASL_SSL.json', path='SASL_SSL.json')])


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        from flows import AWSWizard
        w = self.w = AWSWizard.__new__(AWSWizard)
        w.delivery, w.ui, w.aws = True, Mock(), Mock()
        w.manual_enabled = Mock(return_value=False)
        w._eks_access_env = {}
        w.state = dict(account='123456789012', resource_strategy='reuse', console_mode='new',
                       deploy_type='K8S', console_deploy='K8S', namespace='automq-console',
                       home=dict(region='us-east-1', image='automq.azurecr.io/automq/automq-byoc-console:8.4.19-aws'),
                       eks=dict(arn='arn:aws:eks:us-east-1:123456789012:cluster/demo', name='demo'))
        w.state['console_eks'] = w.state['eks']
        self.choices = []
        def choose(title, fetch, label, key, current, **kwargs):
            self.assertTrue(kwargs['require_selection'])
            self.assertIsNone(current)
            self.choices.extend(key(r) for r in fetch())
            return fetch()[0]
        w.ui.choose.side_effect = choose

    def test_reuse_account_filters_console_and_skips_discovery_for_manual(self):
        with patch('deployment_preparation.verify_eks_api', return_value={}), \
                patch('deployment_preparation.run', return_value='automq-console\nbrokers\n') as run:
            self.w.workload_serviceaccount()
            self.assertEqual(self.choices, ['brokers', ''])
            self.assertEqual(self.w.state['service_account'], 'brokers')
            self.assertIn('.metadata.name', run.call_args.args[0][-1])
            self.w.manual_enabled.return_value = True
            self.w.ui.prompt.return_value = 'offline'
            self.w.workload_serviceaccount()
            self.assertEqual(self.w.state['service_account'], 'offline')
            run.assert_called_once()

    def test_acm_wildcard_and_final_check(self):
        arn = 'arn:aws:acm:us-east-1:123456789012:certificate/abc'
        self.w.ui.prompt.side_effect = ['web.example.com', '10.1.2.0/24']
        self.w.aws.read.side_effect = [dict(CertificateSummaryList=[
            dict(CertificateArn=arn+'0', DomainName='not.example.com', HasAdditionalSubjectAlternativeNames=False),
            dict(CertificateArn=arn, DomainName='*.example.com')]),
            dict(Certificate=dict(Status='ISSUED', DomainName='*.example.com', SubjectAlternativeNames=[]))]
        self.assertEqual(self.w.discover_console_ingress({})['certificate'], arn)
        self.assertEqual(self.choices, [arn, ''])
        self.w.aws.read.assert_called_with('acm', 'describe-certificate', '--certificate-arn', arn)

    def test_registered_ssm_document_must_match_program_and_owner(self):
        from verification_runners import registered_document, DOCUMENT, document
        info = dict(account='123456789012', region='us-east-1')
        desc = dict(Owner=info['account'], Name=DOCUMENT, Status='Active', DefaultVersion='4',
                    Hash='a'*64, HashType='Sha256', DocumentVersion='4')
        for body in (document(), {}):
            with patch('verification_runners.read', side_effect=[dict(Account=info['account']),
                       dict(Document=desc), dict(Status='Active', DocumentVersion='4', Content=json.dumps(body))]):
                self.assertEqual(bool(registered_document(info)), bool(body))
        with patch('verification_runners.read', side_effect=[dict(Account=info['account']),
                   dict(Document=dict(desc, Owner='000000000000'))]):
            self.assertIsNone(registered_document(info))
