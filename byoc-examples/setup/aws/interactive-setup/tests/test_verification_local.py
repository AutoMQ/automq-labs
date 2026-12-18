"""Synthetic public Console, two TLS listeners. No AWS, SSH or live deployment."""
import json
import os
from contextlib import ExitStack, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from certificates import local_test_tls, test_client_directory
from native_terraform_delivery import load
from native_terraform_ec2_bootstrap import KAFKA_VARS
from native_terraform_lifecycle import _digest, _control, _write_journal, _package
from setup import main
from test_native_delivery import ManualJourneyUI, journey, unexpected
from test_native_terraform_lifecycle import private
from test_verification_client import Probe
from verification import success
from verification_flow import deployment_choice, PENDING, local_runner, ready as resolve_target
from verification_local import connections, generated, ssh_route
from verification_runners import LOCAL, validate_config
from verification_wire import batch, unpack_batch, crc32c, BrokerCheck


def export_tls(folder, *, public=True, new_zone=False, web=False):
    ui = ManualJourneyUI('IAAS', 'new')
    if new_zone:
        ui.selections['How should Kafka get a private hosted zone?'] = 'terraform'
        ask = ui.prompt
        ui.prompt = lambda title, *a, **kw: 'trial.internal' if title == 'Private domain for Kafka' else ask(title, *a, **kw)
    ui.selections['TLS server certificate'] = 'test'
    if public:
        ui.selections['How will you open Console?'] = 'public-http' if web else 'public-ssh'
    ui.confirm = lambda *args, **kwargs: None
    multi = ui.multi
    ui.multi = lambda t, *a, **kw: {'Kafka transport': '2', 'Kafka authentication': '1,2'}.get(t, multi(t, *a, **kw))
    directory, tls = local_test_tls(folder, 'trial.internal', client_id='c' * 32)

    def issue(records, domain, client_id):
        if new_zone:
            assert domain == 'trial.internal'
        path = test_client_directory(records, client_id)
        directory.rename(path)
        return path, tls

    with patch('certificates.local_test_tls', side_effect=issue), \
            patch('eks_endpoint_access.current_public_ipv4', return_value='8.8.8.8'):
        assert journey(folder, 'IAAS', 'new', ui, references=False)[0] == 0
    root = folder / 'terraform'
    info = load(root)
    assert info['listeners'] == ['SASL_SSL', 'SSL'] and info['runtime_delivery'] == ('ssh-stdin-v1' if public else 'admin-stdin-v1')
    assert not (root / 'verification/runner.json').exists()
    return root


def inputs(root):
    from native_terraform_ec2_bootstrap import _write_private
    path = root.parent / 'state/records' / KAFKA_VARS
    ca = generated(root, load(root)['test_mtls'])['ca']
    _write_private(path, dict(prepared_features=dict(security=dict(certificate_authority=ca))))
    stage = root / 'kafka'
    address, digest = _package(stage)
    _write_journal(_control(stage), dict(stage='installed', address=address, package_sha256=digest,
                                        variables_sha256=_digest(path), lock_sha256='a' * 64, state_sha256='b' * 64))


def ready(ui, directory, info, config, token):
    return dict(run_id=token, cluster_id='cluster-1', endpoints={
        'SASL_SSL': 'bootstrap.trial.internal:9112', 'SSL': 'bootstrap.trial.internal:9122'})


class LocalFixture:
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name).resolve() / 'case'
        home = patch.dict(os.environ, HOME=tmp.name)
        home.start()
        self.addCleanup(home.stop)
        self.root = export_tls(self.out)
        self.info = load(self.root)
        self.ui = Mock()
        self.ui.confirm_dialog.return_value = True
        self.ui.prompt.return_value = 'test-user'
        self.ui.secret.return_value = 'synthetic-private-marker'
        self.ui.choose.side_effect = lambda title, fetch, *args, **kw: fetch()[0]
        self.calls = []
        stack = ExitStack()
        self.addCleanup(stack.close)
        for name in ('subprocess.Popen', 'socket.create_connection', 'verification_runners.ManagedClient.start',
                     'native_terraform_delivery.bundle_lifecycle', 'native_terraform_lifecycle.lifecycle'):
            stack.enter_context(patch(name, side_effect=unexpected))
        stack.enter_context(patch('setup.UI', return_value=self.ui))
        stack.enter_context(patch('verification_flow.ready', side_effect=ready))
        self.route = stack.enter_context(patch('verification_local.ssh_route', return_value=['ssh', 'fixture']))
        self.probes = [Probe(), Probe()]

        def fake(servers, cluster_id, dial, created, owned):
            self.calls.append(servers)
            probe = self.probes[int(servers.endswith('9122'))]
            probe.denied = False
            return probe

        stack.enter_context(patch('verification_local.BrokerCheck', side_effect=fake))

    def command(self, *args):
        with redirect_stdout(StringIO()):
            return main(['--verify-from', str(self.out), *args])

    def reports(self):
        files = list((self.root / 'verification-runs').glob('*/report.json'))
        return [json.loads(f.read_text()) for f in files]


class LocalChecks(LocalFixture, unittest.TestCase):
    def test_explicit_verification_after_apply_and_no_verification_on_preview_or_skip(self):
        from native_terraform_bundle import _status
        done = False

        def apply(ui, root, operation, *args, **kwargs):
            nonlocal done
            if not kwargs['preview'] and kwargs['review_delivery'](root / 'kafka', 'create', 'a' * 64):
                inputs(root)
                done = True
            return 0

        def status(path):
            return 'installed' if done else _status(path)

        cmd = ['--deploy-from', str(self.out), '--with-verification']
        with patch('native_terraform_delivery.prerequisites'), patch('native_data_bucket.installed', return_value=True), \
                patch('native_terraform_delivery.prepare_operator_key', return_value=True), \
                patch('native_terraform_bundle._status', side_effect=status), \
                patch('native_terraform_delivery.bundle_lifecycle', side_effect=apply):
            self.assertEqual(main(cmd + ['--preview']), 0)
            self.ui.choose.assert_not_called()
            self.ui.confirm_dialog.return_value = False
            self.assertEqual(main(cmd), 0)
            self.assertFalse(done)
            self.route.assert_not_called()
            self.assertEqual(self.ui.choose.call_args_list[0].args[4][0], 'skip')
            self.ui.confirm_dialog.return_value = True
            self.assertEqual(main(cmd), 0)
            self.assertTrue(done)
            self.assertTrue(success(self.reports()[0]))
            self.assertEqual(len(self.calls), 2)
            with patch('native_terraform_delivery.bundle_lifecycle', side_effect=unexpected):
                self.assertEqual(main(cmd), 0)
                self.assertEqual(len(self.calls), 4)
        with patch('verification_flow.runner_config', side_effect=unexpected):
            self.ui.choose.side_effect = lambda *a, **kw: ('skip', '')
            self.assertIsNone(deployment_choice(self.ui, self.root, self.info))

    def test_post_deploy_review_decline_and_partial_report(self):
        from verification_flow import offer_after_deployment
        from configuration_checkpoint import locked
        inputs(self.root)
        with locked(self.out), locked(self.root):
            self.ui.confirm_dialog.return_value = False
            self.assertEqual(offer_after_deployment(self.ui, self.root, self.info), 0)
            self.route.assert_not_called()
            self.assertFalse(self.reports())
            self.assertIn('--verify-from', self.ui.show.call_args.args[0])
            self.ui.confirm_dialog.return_value = True
            self.ui.prompt.return_value = ''
            self.assertEqual(offer_after_deployment(self.ui, self.root, self.info), 1)
        report, = self.reports()
        self.assertEqual(report['listeners']['SSL']['count'], 100)
        self.assertEqual(report['listeners']['SASL_SSL']['status'], 'unverified')
        self.assertEqual(report['cleanup'], 'clean')
        path = self.root / 'verification-runs' / report['run_id'] / 'report.json'
        self.assertIn(str(path), str(self.ui.show.call_args_list))
        self.assertIn('--verify-from', self.ui.show.call_args.args[0])
        self.assertNotIn('synthetic-private-marker', str(self.ui.show.call_args_list))

    def test_post_deploy_bad_client_configuration_shows_retry_without_starting(self):
        from verification_flow import offer_after_deployment
        private(self.root / 'verification/runner.json', b'{"other": true}')
        self.ui.confirm_dialog.return_value = False
        with patch.dict(os.environ, AWS_PROFILE='test profile'):
            self.assertEqual(offer_after_deployment(self.ui, self.root, self.info), 1)
        self.route.assert_not_called()
        self.assertFalse(self.reports())
        import shlex
        command = shlex.split(self.ui.show.call_args.args[0])
        self.assertIn('AWS_PROFILE=test profile', command)
        self.assertEqual(command[-2:], ['--verify-from', str(self.out)])

    def test_cli_missing_sasl_independent_retry_and_no_leak(self):
        self.assertEqual(local_runner(self.ui, self.root, self.info), LOCAL)
        self.ui.confirm_dialog.return_value = False
        self.assertEqual(self.command(), 0)
        self.route.assert_not_called()
        self.ui.prompt.assert_not_called()
        inputs(self.root)
        self.ui.confirm_dialog.return_value = True
        self.ui.prompt.return_value = ''
        self.assertEqual(self.command(), 1)
        old = self.reports()[0]
        self.assertEqual(old['listeners']['SASL_SSL']['status'], 'unverified')
        self.assertEqual(old['listeners']['SSL']['count'], 100)
        self.assertFalse(success(old))
        self.ui.prompt.return_value = 'test-user'
        self.assertEqual(self.command('--verification-action', 'retry', '--run-id', old['run_id']), 0)
        self.assertTrue(any(success(d) for d in self.reports()))
        self.assertEqual(len(set(self.probes[1].deleted)), 2)
        self.assertFalse((self.root / 'verification/runner.json').exists())
        for path in [*self.root.rglob('report.json'), *self.out.glob('*diagnostics*.jsonl')]:
            self.assertNotIn('synthetic-private-marker', path.read_text())
            self.assertNotIn('PRIVATE KEY', path.read_text())

    def test_missing_mtls_and_bad_runner_never_silently_skip(self):
        inputs(self.root)
        runner = self.root / 'verification/runner.json'
        private(runner, b'{"other":true}')
        self.assertEqual(deployment_choice(self.ui, self.root, self.info), PENDING)
        identity = test_client_directory(self.out, self.info['test_mtls']['id']) / 'SSL.json'
        identity.chmod(0o644)
        self.assertEqual(self.command(), 1)
        rows = self.reports()[0]['listeners']
        self.assertEqual(rows['SASL_SSL']['status'], 'passed')
        self.assertEqual(rows['SSL']['status'], 'unverified')
        self.assertEqual(runner.read_bytes(), b'{"other":true}')

    def test_cleanup_retry_uses_original_id_only(self):
        inputs(self.root)
        original = self.probes[1].delete
        self.probes[1].delete = Mock(side_effect=TimeoutError())
        self.assertEqual(self.command(), 1)
        old = self.reports()[0]
        self.assertEqual(old['cleanup'], 'incomplete')
        self.probes[1].delete = original
        cmd = ['--verification-action', 'cleanup', '--run-id', old['run_id']]
        self.assertEqual(self.command(*cmd), 0)
        self.assertEqual(self.reports()[0]['cleanup'], 'clean')
        self.assertEqual(self.command(*cmd), 0)
        self.assertEqual(len(self.probes[1].deleted), 1)
        self.assertEqual(len(self.probes[1].sent), 1)

    def test_interrupted_roundtrip_removes_only_own_topic(self):
        inputs(self.root)
        self.probes[0].exchange = Mock(side_effect=KeyboardInterrupt)
        self.assertEqual(self.command(), 130)
        self.assertEqual(len(self.probes[0].deleted), 1)
        self.assertFalse(self.probes[1].sent)
        self.assertEqual(self.reports()[0]['cleanup'], 'clean')
        self.assertFalse(success(self.reports()[0]))

    def test_transport_binding_and_record_integrity(self):
        for change in [dict(mode='existing_console'), dict(platform='eks'), dict(listeners=['PLAINTEXT']),
                       dict(runtime_delivery='admin-stdin-v1')]:
            with self.assertRaises(ValueError):
                validate_config(dict(self.info, **change), LOCAL)
        with self.assertRaises(ValueError):
            ssh_route(self.root)
        identity = generated(self.root, self.info['test_mtls'])
        with ExitStack() as stack:
            dial = connections(stack, ['ssh', 'fixture'], 'a.trial.internal:9122', identity)
            for address in ('a.invalid:9122', 'a.trial.internal:22', 'a.trial.internal;echo:9122'):
                with self.assertRaises(ValueError):
                    dial(address, lambda: 1)
        self.assertEqual(crc32c(b'123456789'), 0xe3069283)
        encoded = batch([b'a', b'b'])
        self.assertEqual(list(unpack_batch(encoded)), [(0, b'a'), (1, b'b')])
        with self.assertRaises(ValueError):
            list(unpack_batch(encoded[:-1] + b'\1'))
        broker = BrokerCheck('', 'cluster-1', unexpected, unexpected, 'a' * 22)
        broker.describe = Mock(return_value='b' * 22)
        with self.assertRaises(ValueError):
            broker.delete('fixture', 1)

    def test_console_resource_id_is_not_the_protocol_cluster_id(self):
        from contextlib import nullcontext
        client = Mock()
        client.request.side_effect = [
            dict(instanceId='kf-fixture', name=self.info['name'], kafkaClusterId='kafka-protocol-id', state='Running'),
            dict(list=[dict(protocol=key, bootstrapServers=value)
                       for key, value in ready(None, None, None, None, None)['endpoints'].items()])]
        with patch('verification_flow.checked_output', return_value='kf-fixture'), \
                patch('verification_flow.console_client', return_value=nullcontext(client)):
            target = resolve_target(self.ui, self.root, self.info, LOCAL, '1' * 32)
        self.assertEqual(target['cluster_id'], 'kafka-protocol-id')
        self.assertEqual(set(target['endpoints']), {'SASL_SSL', 'SSL'})
        for call in client.request.call_args_list:
            self.assertEqual(call.args[0], 'GET')
            self.assertIn('/kf-fixture', call.args[1])

    def test_pinned_host_change_blocks_local_transport(self):
        from native_terraform_ec2_bootstrap import LAUNCH, BOOTSTRAP
        stage = self.root / 'console'
        hosts = self.out / 'state/console/.console-known-hosts'
        private(hosts, b'8.8.8.8 ssh-ed25519 fixture\n')
        private(stage / LAUNCH, b'{"PublicIp":"8.8.8.8"}')
        private(stage / BOOTSTRAP, json.dumps(dict(host_sha256=_digest(hosts))).encode())
        key = self.out / 'synthetic-key'
        private(key, b'fixture')
        with patch('native_terraform_bundle._status', return_value='installed'), \
                patch('native_terraform_ec2_bootstrap.bootstrap_status', return_value='completed'), \
                patch('native_terraform_ec2_console.key_path', return_value=key):
            route = ssh_route(self.root)
            self.assertEqual(route[-1], 'ec2-user@8.8.8.8')
            self.assertIn('StrictHostKeyChecking=yes', route)
            self.assertIn('IdentityAgent=none', route)
            private(hosts, b'8.8.8.8 ssh-ed25519 changed\n')
            with self.assertRaises(ValueError):
                ssh_route(self.root)

    def test_ambiguous_create_records_intent_and_never_guesses_ownership(self):
        channel = Mock()
        channel.call.side_effect = TimeoutError()
        recorded = []
        broker = BrokerCheck('bootstrap.trial.internal:9112', 'kafka-id', lambda *args: channel, recorded.append)
        broker.controller = 'broker1.trial.internal:9112'
        with self.assertRaises(TimeoutError):
            broker.create('fixture', 1)
        self.assertEqual(recorded, [None])
        self.assertIsNone(broker.owned)
        self.assertEqual(channel.call.call_count, 1)
