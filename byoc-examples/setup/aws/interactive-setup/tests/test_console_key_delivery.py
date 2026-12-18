"""Offline normal-menu to Terraform Console SSH key contract."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
import unittest

from flows import AWSWizard
from setup import UI
from i18n import use_language
from core import Back
from test_native_delivery import journey, ManualJourneyUI, legacy_reader
from test_configuration_modes import unexpected
from test_terminal import TerminalSession
from huh_ui import HELPER


class KeyTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        home = patch.dict(os.environ, HOME=str(self.base))
        home.start()
        self.addCleanup(home.stop)

    def wizard(self, answers):
        messages = []
        it = iter(answers)
        w = AWSWizard(self.base / 'output', UI(lambda _: next(it), messages.append))
        w.ui.native_delivery = True
        w.ui.step_inputs = {}
        w.delivery = unexpected
        w.state.update(console_mode='new', console_deploy='IAAS', deploy_type='IAAS',
                       console_subnet={'AvailabilityZone':'us-east-1a'}, subnet={})
        w.aws = Mock(region='us-east-1')
        w.resource = lambda _, discover, manual: discover()
        return w, messages

    def test_enter_records_key_without_inventory(self):
        w, lines = self.wizard(['', ''])
        w.discover_console_key = Mock()
        w.console_key()
        key = w.discover_console_key.call_args.args[0]
        self.assertTrue(key['CreateAtInstall'])
        self.assertIn('recommended', '\n'.join(lines))
        w.console_key()
        self.assertEqual(key, w.discover_console_key.call_args.args[0])
        self.assertFalse(w.aws.mock_calls)

    def test_export_and_ownership(self):
        out = self.base / 'export'
        ui = ManualJourneyUI('IAAS','new')
        ui.selections['How should Console get its SSH key pair?'] = 'create'
        with patch('subprocess.Popen', side_effect=unexpected):
            self.assertEqual(journey(out,'IAAS','new',ui)[0], 0)
        root = out / 'terraform/console'
        resources = json.loads((root / 'main.tf.json').read_text())['resource']
        self.assertEqual(resources['aws_instance']['console']['key_name'], '${aws_key_pair.console.key_name}')
        self.assertIn('aws_key_pair.console', json.loads((root / 'manifest.json').read_text())['owned_resource'])
        self.assertFalse(list(out.rglob('*.pub')))
        self.assertFalse((self.base / '.automq-console-keys').exists())
        self.assertIn('prepare-console-key.py', (out / 'OPTIONAL.md').read_text())
        self.assertNotIn('prepare-console-key.py', (root.parent / 'README.md').read_text())
        self.assertIn('ssh-keygen -t ed25519', (root.parent / 'README.md').read_text())

    def test_reuse_requires_an_explicit_inventory_choice_and_keeps_private_access(self):
        w, lines = self.wizard(['2', '', '2', ''])
        calls = []

        def read(service, operation, *args):
            calls.append(operation)
            return {'describe-key-pairs': {'KeyPairs': [
                        dict(KeyName='unrelated', KeyPairId='other'), dict(KeyName='chosen', KeyPairId='mine')]},
                    'get-parameter': {'Parameter': {'Value': 'ami-12345678'}},
                    'describe-images': {'Images': [{'Architecture':'x86_64', 'State':'available'}]}}[operation]
        w.aws.read.side_effect = read
        w.verify_console_instance_type = Mock()
        w.console_key()
        self.assertEqual(calls.count('describe-key-pairs'), 1)
        self.assertEqual(w.state['console_key_pair']['KeyName'], 'chosen')
        w.public_console_access = unexpected
        w.console_web()
        self.assertEqual(w.state['console_web_access']['mode'], 'private')
        self.assertEqual(w.state['console_key_pair']['KeyName'], 'chosen')
        self.assertIn('needs a dedicated key', '\n'.join(lines))

    def test_back_from_inventory_then_enter_dedicated(self):
        w, _ = self.wizard(['2', '1'])
        w.discover_console_key = Mock(side_effect=[Back(), None])
        w.console_key()
        self.assertIsNone(w.discover_console_key.call_args_list[0].args[0])
        self.assertTrue(w.discover_console_key.call_args.args[0]['CreateAtInstall'])

    def test_checkpoint_preserves_explicit_source_but_not_old_forced_reuse(self):
        from configuration_checkpoint import ConfigurationCheckpoint
        from i18n import tr
        for lang, saved, expected in [('zh-CN', None, True), ('en', None, True), ('zh-CN', 'existing', False)]:
            with self.subTest(lang=lang, saved=saved), use_language(lang), TemporaryDirectory() as tmp:
                folder = Path(tmp) / 'out'
                w = AWSWizard(folder, UI(show=lambda _: None))
                w.nodes = ['console_key']
                old = tr('How will you provide the Console SSH key?')
                w.state.update(console_mode='new', console_deploy='IAAS', deploy_type='IAAS',
                               _choices={old: 'existing'})
                scope = w.input_scope('console_key', w.state)
                w.input_drafts[scope] = {('option', old): 'existing'}
                if saved:
                    w.input_drafts[scope]['option','console.ssh.source'] = saved
                checkpoint = ConfigurationCheckpoint(folder)
                checkpoint.save(w, w.state, 0)
                new = AWSWizard(folder, UI(lambda _: '', lambda _: None), resume=True)
                new.nodes = w.nodes
                self.assertEqual(checkpoint.restore(new)[1], 0)
                new.delivery = unexpected
                new.ui.step_inputs = new.input_drafts[scope]
                new.resource = lambda _, discover, manual: discover()
                new.discover_console_key = Mock()
                new.console_key()
                self.assertEqual(bool(new.discover_console_key.call_args.args[0]), expected)

    def export(self):
        out = self.base / 'export'
        ui = ManualJourneyUI('IAAS', 'new')
        ui.selections['How should Console get its SSH key pair?'] = 'create'
        self.assertEqual(journey(out,'IAAS','new',ui)[0], 0)
        return out / 'terraform/console'

    def test_public_tunnel_export_and_existing_key_export(self):
        from native_terraform_ec2_console import PUBLIC_ADDRESSES, ADDRESSES, key_path
        from native_console_key import prepare
        for public in (False, True):
            out = self.base / ('public' if public else 'private')
            ui = ManualJourneyUI('IAAS', 'new')
            ui.confirm = Mock(return_value=None)
            ui.selections['How should Console get its SSH key pair?'] = 'create' if public else 'existing'
            if public:
                ui.selections['How should Console get its security group?'] = 'create'
            ui.selections['How will you open Console?'] = 'public-ssh' if public else 'private'
            with patch('eks_endpoint_access.current_public_ipv4', return_value='8.8.8.8'), \
                    patch('subprocess.Popen', side_effect=unexpected):
                self.assertEqual(journey(out, 'IAAS', 'new', ui)[0], 0)
            stage = out / 'terraform/console'
            resource = json.loads((stage / 'main.tf.json').read_text())['resource']
            owner = json.loads((stage / 'manifest.json').read_text())['owned_resource']
            self.assertEqual(owner, list(PUBLIC_ADDRESSES if public else ADDRESSES))
            self.assertEqual(resource['aws_instance']['console']['associate_public_ip_address'], public)
            self.assertFalse(list(out.rglob('*.pub')))
            if public:
                self.assertEqual(prepare(stage, create=True), key_path(stage))
                self.assertIn('aws_security_group', resource)
            else:
                self.assertNotIn('aws_key_pair', resource)
                self.assertFalse((stage / 'prepare-console-key.py').exists())
                self.assertEqual(json.loads((stage / 'ordinary.auto.tfvars.json').read_text())['ordinary']['key_name'],
                                 'test-key')

    def test_no_replacement_on_missing_tool_or_unowned_directory(self):
        from native_console_key import location, prepare
        stage = self.export()
        key, public = location(stage)
        with patch('native_console_key.shutil.which', return_value=None), patch('subprocess.run', side_effect=unexpected):
            with self.assertRaises(ValueError):
                prepare(stage, create=True)
            self.assertFalse(key.parent.exists())
            key.parent.mkdir(mode=0o700)
            key.write_bytes(b'fixture')
            with self.assertRaises(OSError):
                prepare(stage, create=True)
            self.assertEqual(key.read_bytes(), b'fixture')
            self.assertFalse(public.exists())

    def test_independent_operator_repeat_backup_and_refuse_replacement(self):
        import subprocess
        import sys
        from native_console_key import location, prepare
        stage = self.export()
        key, public = location(stage)
        def run():
            return subprocess.run([sys.executable, '-B', str(stage / 'prepare-console-key.py')],
                                  capture_output=True, timeout=15)
        result = run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        self.assertEqual(key.parent.stat().st_mode & 0o777, 0o700)
        self.assertNotIn(stage.parent.parent, key.parents)
        self.assertTrue(public.read_bytes().startswith(b'ssh-ed25519 '))
        self.assertNotIn(b'PRIVATE KEY', result.stdout + result.stderr)
        for path in stage.parent.rglob('*'):
            if path.is_file():
                self.assertNotIn(b'BEGIN OPENSSH PRIVATE KEY', path.read_bytes(), path.name)
        before = (key.stat().st_ino, key.stat().st_mtime_ns, public.read_bytes())
        self.assertEqual(run().returncode, 0)
        self.assertEqual(prepare(stage), key)
        self.assertEqual((key.stat().st_ino, key.stat().st_mtime_ns, public.read_bytes()), before)
        key.chmod(0o644)
        self.assertNotEqual(run().returncode, 0)
        key.chmod(0o600)
        public.write_bytes(b'unrelated')
        self.assertNotEqual(run().returncode, 0)
        self.assertEqual(public.read_bytes(), b'unrelated')
        public.write_bytes(before[2])
        key.unlink()
        self.assertNotEqual(run().returncode, 0)
        self.assertFalse(key.exists())

    @legacy_reader()
    def test_deploy_decline_before_local_generation_or_any_apply(self):
        from setup import main
        from native_console_key import location
        stage = self.export()
        key, public = location(stage)
        ui = Mock()
        ui.choose.return_value = ('skip','')
        ui.confirm_dialog.return_value = False
        cmd = ['--deploy-from', str(stage.parent.parent)]
        # This test isolates the operator key decision with the supported external
        # secret path. Exercise the real reference check instead of mocking it.
        from test_native_terraform_lifecycle import private
        private(stage.parent.parent / 'state/records/console.inputs.json', json.dumps(dict(
            runtime_secret_arn='arn:aws:secretsmanager:us-east-1:123456789012:secret:fixture-abcdef',
            runtime_secret_version='f' * 32)).encode())
        with patch('setup.UI', return_value=ui), \
                patch('native_terraform_delivery.prerequisites'), patch('native_terraform_delivery.bundle_lifecycle') as deploy:
            with patch('subprocess.Popen', side_effect=unexpected):
                self.assertEqual(main(cmd), 0)
                self.assertFalse(key.exists() or public.exists())
                deploy.assert_not_called()
            ui.confirm_dialog.return_value = True
            deploy.return_value = 0
            self.assertEqual(main(cmd), 0)
            self.assertTrue(key.exists() and public.exists())
            deploy.assert_called_once()
            with patch('subprocess.Popen', side_effect=unexpected):
                self.assertEqual(main(cmd), 0)
            self.assertEqual(ui.confirm_dialog.call_count, 2)

    def test_saved_plan_binds_pair_instance_and_state_id_on_removal(self):
        from native_console_key import prepare, location, public_value
        from native_terraform_ec2_console import KEY_ADDRESSES
        from native_terraform_lifecycle import validate_plan, NativeError, lifecycle
        from test_native_terraform_lifecycle import FakeTerraform, private
        from test_native_terraform_ec2_console import plan
        stage = self.export()
        key = prepare(stage, create=True)
        _, public = location(stage)
        pair = dict(key_name=key.parent.name, public_key=public_value(public), key_pair_id='key-12345678')
        inputs = self.base / 'inputs.json'
        private(inputs, b'{}')
        private(stage / '.terraform.lock.hcl', b'fixture')
        fake = FakeTerraform(stage, KEY_ADDRESSES[0])

        def show(action, entry=pair):
            data = json.loads(plan(action, KEY_ADDRESSES))
            for row in data['resource_changes']:
                row['change']['after' if action == 'create' else 'before'] = (
                    entry if row['address'] == 'aws_key_pair.console' else dict(key_name=key.parent.name))
            return json.dumps(data).encode()

        def run(args, timeout):
            if args[0] == 'show':
                return show(Path(args[-1]).read_text())
            if args[:2] == ['state','list']:
                return '\n'.join(KEY_ADDRESSES).encode() if fake.applied[-1] == 'create' else b''
            result = fake(args, timeout)
            if args[0] == 'apply' and fake.applied[-1] == 'create':
                private(stage / 'terraform.tfstate',json.dumps({'resources': [
                    dict(mode='managed', type='aws_key_pair', name='console', instances=[dict(attributes=pair)])]}).encode())
            return result

        def call(op, review):
            return lifecycle(Mock(), stage, op, inputs, runner=run, bundle_root=stage.parent,
                             review_delivery=review, dependency_check=lambda _: ('metadata_matches', {}))

        for change in (dict(public_key='foreign'), dict(key_name='wrong')):
            with self.assertRaises(NativeError):
                validate_plan(show('create', dict(pair, **change)), list(KEY_ADDRESSES), 'create', directory=stage)
        self.assertEqual(call('deploy', lambda *_: False), 0)
        self.assertFalse(fake.applied)
        original = public.read_bytes()
        def mutate(*_):
            public.write_bytes(b'unrelated')
            return True
        self.assertEqual(call('resume', mutate), 1)
        self.assertFalse(fake.applied)
        public.write_bytes(original)
        self.assertEqual(call('resume', lambda *_: True), 0)
        self.assertEqual(fake.applied, ['create'])
        with self.assertRaises(NativeError):
            validate_plan(show('delete', dict(pair, key_pair_id='key-aaaaaaaa')), list(KEY_ADDRESSES),
                          'delete', directory=stage)
        self.assertEqual(call('uninstall', lambda *_: True), 0)
        self.assertEqual(fake.applied, ['create','delete'])
        self.assertTrue(key.is_file())

    def test_destroyed_groups_recommend_a_new_plan_and_remember_explicit_reuse(self):
        from test_native_terraform_foundation import state
        for lang in ('en', 'zh-CN'):
            for manual in (True, False):
                with self.subTest(lang=lang, manual=manual), use_language(lang), TemporaryDirectory() as tmp:
                    lines = []
                    w = AWSWizard(Path(tmp) / 'out', UI(lambda _: '', lines.append))
                    w.state = dict(state(), console_mode='new', console_deploy='IAAS', deploy_type='IAAS',
                                   data_bucket='fixture-data', dns_mode='private', wal='FSWAL')
                    w.manual_enabled = lambda _: manual
                    w.delivery = unexpected
                    w.ui.step_inputs = {}
                    w.resource = Mock(return_value=[{'GroupId':'sg-87654321'}])
                    with patch('native_terraform_foundation.legacy_status', return_value='destroyed'), \
                            patch('subprocess.Popen', side_effect=unexpected):
                        w.cluster_sg()
                        w.fs_sg()
                        self.assertEqual(set(w.state['terraform_groups']), {'cluster-sg','fs-sg'})
                        self.assertIn('不会重建' if lang == 'zh-CN' else 'was deleted', '\n'.join(lines))
                        self.assertIn('（推荐）' if lang == 'zh-CN' else '(recommended)', '\n'.join(lines))
                        w.resource.assert_not_called()
                        w.ui.step_inputs['option','kafka.sg.cluster-sg'] = 'existing'
                        w.cluster_sg()
                        self.assertEqual(set(w.state['terraform_groups']), {'fs-sg'})
                        w.resource.assert_called_once()


class KeyTerminal(TerminalSession):
    @unittest.skipUnless(HELPER.is_file() and os.access(HELPER, os.X_OK), 'Build the Huh frontend first')
    def test_key_enter_and_explicit_reuse(self):
        code = """
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
from flows import AWSWizard
from huh_ui import HuhForms
from setup import UI
from i18n import use_language
with TemporaryDirectory() as tmp, use_language('zh-CN'):
    w = AWSWizard(Path(tmp) / 'out', UI(forms=HuhForms.for_terminal(sys.argv[1])))
    w.state.update(console_mode='new', console_deploy='IAAS', deploy_type='IAAS')
    w.ui.native_delivery = True
    w.delivery = True
    w.resource = lambda _, discover, manual: discover()
    w.discover_console_key = lambda key: print('SOURCE=' + ('create' if key else 'existing'), flush=True)
    w.console_key()
"""
        for mode in ('huh', 'plain'):
            for existing in (False, True):
                with self.subTest(mode=mode, existing=existing):
                    process, expect, send, output = self.terminal(['-c', code, mode],
                        columns=54 if existing else 80, rows=24, no_color=True)
                    expect(('> ' if mode == 'huh' else '') + '由向导创建专用 SSH 密钥对（推荐）')
                    expect('使用已有 EC2 密钥对')
                    if mode == 'huh':
                        expect('[F3]')
                        if existing:
                            send(b'\x1b[B')
                            expect('> 使用已有 EC2 密钥对')
                    else:
                        expect('当前值或默认值')
                        expect('> ')
                        if existing:
                            send(b'2')
                    send(b'\r')
                    expect('SOURCE=' + ('existing' if existing else 'create'))
                    self.assertEqual(process.wait(timeout=4), 0)

    @unittest.skipUnless(HELPER.is_file() and os.access(HELPER, os.X_OK), 'Build the Huh frontend first')
    def test_ssh_inventory_needs_an_active_choice(self):
        code = """
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock
from flows import AWSWizard
from huh_ui import HuhForms
from setup import UI
with TemporaryDirectory() as tmp:
    w = AWSWizard(Path(tmp) / 'out', UI(forms=HuhForms.for_terminal('huh')))
    w.state.update(console_mode='new', console_deploy='IAAS', deploy_type='IAAS',
                   console_subnet={}, subnet={})
    w.ui.native_delivery = True
    w.delivery = True
    w.resource = lambda _, discover, manual: discover()
    def read(service, operation, *args):
        return {'describe-key-pairs': {'KeyPairs': [
                     dict(KeyName='first', KeyPairId='unrelated'), dict(KeyName='second', KeyPairId='chosen')]},
                'get-parameter': {'Parameter': {'Value': 'ami-12345678'}},
                'describe-images': {'Images': [{'Architecture':'x86_64', 'State':'available'}]}}[operation]
    w.aws = Mock(region='us-east-1')
    w.aws.read.side_effect = read
    w.verify_console_instance_type = Mock()
    w.console_key()
    print('KEY=' + w.state['console_key_pair']['KeyName'], flush=True)
"""
        process, expect, send, output = self.terminal(['-c', code], no_color=True)
        expect('> Let the wizard create a dedicated SSH key pair (recommended)')
        expect('[F3]')
        send(b'\x1b[B')
        expect('> Use an existing EC2 key pair')
        send(b'\r')
        expect('first | unrelated')
        expect('second | chosen')
        self.assertNotIn(b'> first | unrelated', output)
        send(b'\r\x1b[A')
        expect('> second | chosen')
        send(b'\r')
        expect('KEY=second')
        self.assertEqual(process.wait(timeout=4), 0)
