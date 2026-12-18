"""Synthetic EC2 settings delivery. Never connect to SSH, a provider or AWS."""
import base64
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from core import Back, SetupError, combine
import native_runtime_iam as iam
from setup import main
from native_console_host import deliver, pin
from native_console_key import prepare as prepare_key
import native_runtime_secret as legacy
from native_terraform_cloud_init import RECEIVER
from native_terraform_delivery import load, inputs_for
from native_terraform_lifecycle import (NativeError, CONTROL, _digest, _write_journal,
                                         validate_plan, lifecycle)
from test_local_console_runtime import PUBLIC, LAUNCH, fixture
from test_native_delivery import journey, ManualJourneyUI, unexpected, legacy_reader
from test_native_terraform_lifecycle import private


class ConsoleDelivery(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        home = patch.dict(os.environ, HOME=str(base))
        home.start()
        self.addCleanup(home.stop)
        self.folder = base / 'out'
        self.root = self.folder / 'terraform'
        self.stage = self.root / 'console'
        self.payload = self.folder / 'state/console/runtime.env'
        self.ui = Mock()
        self.ui.choose.return_value = ("skip", "")
        self.ui.confirm_dialog.return_value = True

    def export(self, public=True):
        ui = ManualJourneyUI('IAAS', 'new')
        if public:
            ui.selections['How will you open Console?'] = 'public-ssh'
            ui.confirm = lambda *a, **kw: None
        with patch('eks_endpoint_access.current_public_ipv4', return_value=LAUNCH['PublicIp']):
            self.assertEqual(journey(self.folder, 'IAAS', 'new', ui, references=False)[0], 0)
        return load(self.root)

    def check_files(self):
        raw = self.payload.read_bytes()
        for path in (self.root, self.folder / 'iam'):
            for f in path.rglob('*'):
                if f.is_file():
                    content = f.read_bytes()
                    self.assertNotRegex(content.lower(), b'secretsmanager|secrets manager|runtime_secret|runtime-secret')
                    self.assertTrue(raw not in content and base64.b64encode(raw) not in content)
        self.assertFalse((self.root / legacy.STAGE).exists())
        self.assertFalse(iam.legacy_parameter_grant(iam.bound(self.root, load(self.root))))
        self.assertEqual(inputs_for(self.ui, self.root, load(self.root), object(), local=True), {})
        self.ui.prompt.assert_not_called()
        doc = json.loads((self.stage / 'main.tf.json').read_text())
        self.assertEqual(set(doc['variable']), {'ordinary'})
        boot = doc['resource']['aws_instance']['console']['user_data']
        self.assertIn(sha256(raw).hexdigest(), boot)
        self.assertLess(len(boot.encode()), 14500)
        config = json.loads(boot.split('\n', 1)[1])
        self.assertIn('enable --now automq-console.path', config['runcmd'][0][-1])
        files = {f['path']: f for f in config['write_files']}
        self.assertEqual(files[RECEIVER]['permissions'], '0700')
        self.assertIn(RECEIVER + ' --check', files['/etc/systemd/system/automq-console.service']['content'])
        return files[RECEIVER]['content']

    def export_legacy_policy(self):
        def with_legacy(modules, selected, bindings):
            policy = combine(modules, selected, bindings)
            if 'ec2' in selected and 'RunNewCompute' in {s['Sid'] for s in policy['Statement']}:
                policy['Statement'].append(dict(Sid='ReadSSM', Effect='Allow',
                                                Action=['ssm:GetParameters'], Resource=['*']))
            return policy

        with patch('core.combine', side_effect=with_legacy):
            info = self.export()
        self.assertTrue(iam.legacy_parameter_grant(iam.bound(self.root, info)))
        return info

    def resume_to_preflight(self, *args, expected=0):
        with patch('setup.UI', return_value=self.ui), patch('subprocess.Popen', side_effect=unexpected), \
                patch('native_terraform_delivery.prerequisites', side_effect=Back) as gate:
            self.assertEqual(main(['--deploy-from', str(self.folder), '--ui', 'plain', *args]), expected)
        return gate.called

    def test_new_console_runtime_has_no_parameter_read(self):
        target = iam.bound(self.root, self.export())
        self.assertNotIn('ssm:GetParameter', json.dumps(target['roles']['console']))
        self.assertNotIn('ssm:GetParameter', (self.folder / 'iam/console-permissions.json').read_text())
        self.assertNotIn('ssm:GetParameter', (self.root / iam.STAGE / 'main.tf.json').read_text())
        self.assertTrue(self.resume_to_preflight())
        self.ui.confirm_dialog.assert_not_called()

    def test_unused_iam_update_requires_consent_preserves_console_and_retries(self):
        info = self.export_legacy_policy()
        original = iam.bound(self.root, info)
        with self.assertRaisesRegex(ValueError, 'unused Console IAM'):
            iam.check_plan(self.root / iam.STAGE, {}, 'create')
        self.assertFalse(self.resume_to_preflight('--preview'))
        self.ui.confirm_dialog.assert_not_called()
        self.ui.confirm_dialog.return_value = False
        self.assertFalse(self.resume_to_preflight())
        self.assertEqual(load(self.root), info)
        self.ui.confirm_dialog.return_value = True
        self.assertTrue(self.resume_to_preflight())
        updated = load(self.root)
        original['roles']['console']['policy']['Statement'].remove(iam.LEGACY_PARAMETER_GRANT)
        self.assertEqual(iam.bound(self.root, updated), original)
        self.assertEqual(updated['bundle_sha256'], info['bundle_sha256'])
        self.assertNotEqual(updated['runtime_iam']['digest'], info['runtime_iam']['digest'])
        self.assertTrue((self.folder / 'state/records/console-before-iam.json').is_file())
        self.ui.confirm_dialog.reset_mock()
        self.assertTrue(self.resume_to_preflight())
        self.ui.confirm_dialog.assert_not_called()

    def test_unused_iam_protects_manual_policy_and_started_exports(self):
        info = self.export_legacy_policy()
        policy = self.folder / 'iam/console-permissions.json'
        before = policy.read_bytes()
        for marker in (self.root / iam.STAGE / 'saved.tfplan',
                       self.folder / 'state/console/console-launch.json'):
            private(marker, b'{}')
            self.assertFalse(self.resume_to_preflight(expected=1))
            self.assertEqual(load(self.root), info)
            self.assertEqual(policy.read_bytes(), before)
            marker.unlink()
        custom = before.replace(b'ssm:GetParameters', b'ssm:GetParameter')
        policy.write_bytes(custom)
        self.assertFalse(self.resume_to_preflight(expected=1))
        self.assertEqual(policy.read_bytes(), custom)
        self.ui.confirm_dialog.assert_not_called()

    def test_private_host_key_lookup_but_no_new_service_or_access_rule(self):
        self.assertEqual(self.export(False)['runtime_delivery'], 'admin-stdin-v1')
        self.check_files()
        self.assertIn('ec2:GetConsoleOutput', (self.root / 'permissions.json').read_text())
        self.assertTrue(load(self.root)['console_init_sha256'])
        self.assertNotIn('public_ip', (self.root / 'console-init/main.tf.json').read_text())
        self.assertIn('administrator', (self.root / 'README.md').read_text())
        private(self.folder / 'state/records/console.inputs.json', b'{}')
        with self.assertRaises(ValueError):
            inputs_for(self.ui, self.root, load(self.root), object())

    def test_published_key_does_not_change_private_receipt_requirements(self):
        from native_terraform_ec2_bootstrap import BOOTSTRAP, LAUNCH as launch_file, bootstrap_status
        self.export(False)
        launch = self.stage / launch_file
        private(launch, json.dumps(dict(InstanceId=LAUNCH['InstanceId'], PrivateIp='10.0.0.4')).encode())
        private(self.stage / BOOTSTRAP, json.dumps(dict(status='completed', state_sha256=None,
                                                       launch_sha256=_digest(launch))).encode())
        self.assertEqual(bootstrap_status(self.stage), 'completed')
        self.assertFalse((self.payload.parent / '.console-known-hosts').exists())

    def test_public_receipt_requires_matching_launch_and_pinned_host(self):
        from native_terraform_ec2_bootstrap import BOOTSTRAP, LAUNCH as launch_file, bootstrap_status
        self.export()
        launch = self.stage / launch_file
        private(launch, json.dumps(LAUNCH).encode())
        hosts = self.payload.parent / '.console-known-hosts'
        private(hosts, b'fixture')
        record = dict(status='completed', state_sha256=None, launch_sha256=_digest(launch),
                      host_sha256=_digest(hosts))
        private(self.stage / BOOTSTRAP, json.dumps(record).encode())
        self.assertEqual(bootstrap_status(self.stage), 'completed')
        private(hosts, b'changed')
        with self.assertRaisesRegex(ValueError, 'host key changed'):
            bootstrap_status(self.stage)
        private(launch, json.dumps(dict(InstanceId=LAUNCH['InstanceId'])).encode())
        del record['host_sha256']
        record['launch_sha256'] = _digest(launch)
        private(self.stage / BOOTSTRAP, json.dumps(record).encode())
        with self.assertRaisesRegex(ValueError, 'access mode changed'):
            bootstrap_status(self.stage)

    def test_receiver_atomic_replay_identity_and_integrity(self):
        self.assertEqual(self.export()['runtime_delivery'], 'ssh-stdin-v1')
        dest = self.folder / 'isolated' / 'runtime.env'
        # Substitute only the test owner and private filesystem location.
        program = self.check_files().replace('/etc/automq-console', str(dest.parent)).replace(
            'meta.st_uid == 0', 'meta.st_uid == ' + str(os.getuid()))
        script = self.folder / 'receiver.py'
        script.write_text(program)
        raw = self.payload.read_bytes()

        def receive(data, *flags):
            result = subprocess.run([sys.executable, '-I', str(script), *flags], input=data,
                                    capture_output=True, timeout=10, env={})
            self.assertFalse(raw in result.stderr + result.stdout)
            return result.returncode

        self.assertNotEqual(receive(raw[:-1]), 0)
        self.assertFalse(dest.exists())
        self.assertEqual(receive(raw), 0)
        original = dest.stat()
        self.assertEqual(original.st_mode & 0o777, 0o600)
        self.assertEqual(dest.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(receive(raw), 0)
        self.assertEqual(dest.stat().st_ino, original.st_ino)
        self.assertEqual(receive(b'', '--check'), 0)
        dest.write_bytes(b'other')
        self.assertNotEqual(receive(raw), 0)
        self.assertNotEqual(receive(b'', '--check'), 0)
        self.assertEqual(dest.read_bytes(), b'other')
        dest.unlink()
        dest.symlink_to(self.payload)
        self.assertNotEqual(receive(raw), 0)
        self.assertTrue(dest.is_symlink())
        self.assertEqual(list(dest.parent.iterdir()), [dest])

    def test_strict_stdin_only_failure_and_retry(self):
        info = self.export()
        raw = self.payload.read_bytes()
        digest = sha256(raw).hexdigest()
        hosts = self.payload.parent / '.console-known-hosts'
        pinned = pin(self.ui, self.payload.parent, LAUNCH, info,
                     call=Mock(side_effect=[dict(Account=info['account']), PUBLIC]))
        with patch('native_terraform_ec2_console.key_path', return_value='fake-key'), \
                patch('native_console_host.subprocess.run') as run:
            def send():
                deliver(self.stage, LAUNCH, self.payload, digest, pinned)
            hosts.write_text('different')
            with self.assertRaises(SetupError):
                send()
            hosts.write_text(pinned)
            self.payload.write_bytes(b'changed')
            with self.assertRaises(SetupError):
                send()
            run.assert_not_called()
            self.payload.write_bytes(raw)
            run.side_effect = [subprocess.CalledProcessError(255, 'ssh', stderr=raw), None]
            with self.assertRaises(SetupError) as failure:
                send()
            self.assertEqual(run.call_count, 1)
            send()
            self.assertEqual(run.call_count, 2)
            for args, kwargs in run.call_args_list:
                self.assertIn('StrictHostKeyChecking=yes', args[0])
                self.assertIn('GlobalKnownHostsFile=/dev/null', args[0])
                self.assertIn(f'UserKnownHostsFile="{hosts}"', args[0])
                self.assertEqual(args[0][-4:], ['ec2-user@' + LAUNCH['PublicIp'], 'sudo', '-n', RECEIVER])
                self.assertTrue(kwargs['input'] == raw)
                self.assertEqual(kwargs['stderr'], subprocess.DEVNULL)
                self.assertEqual(kwargs['stdout'], subprocess.DEVNULL)
                text = str((args, failure.exception, self.ui.method_calls)).encode()
                self.assertTrue(raw not in text and base64.b64encode(raw) not in text)

    @legacy_reader()
    def previous(self, status):
        info = self.export_legacy_policy()
        stage = self.root / legacy.STAGE
        stage.mkdir(mode=0o700)
        for name, data in legacy.render(legacy.target(self.root, info)).items():
            private(stage / name, data.encode())
        control = stage / CONTROL
        control.mkdir(mode=0o700)
        private(stage / '.terraform.lock.hcl', b'fixture')
        private(control / 'empty-input.json', b'{}\n')
        record = dict(stage=status, package_sha256=_digest(stage / 'manifest.json'),
                      address=legacy.ADDRESSES, state_sha256=None, lock_sha256=_digest(stage / '.terraform.lock.hcl'),
                      variables_sha256=_digest(control / 'empty-input.json'))
        if status == 'installed':
            _, state = fixture(stage, 'delete')
            private(stage / 'terraform.tfstate', json.dumps(state).encode())
            record['state_sha256'] = _digest(stage / 'terraform.tfstate')
        elif status == 'planned_create':
            plan = control / ('plan-' + '0' * 32 + '.tfplan')
            private(plan, b'fixture')
            record.update(plan_file=plan.name, plan_sha256=_digest(plan))
        if status != 'new':
            _write_journal(control, record)
        return info, stage

    def test_prepared_stage_only_archived_with_consent(self):
        info, stage = self.previous('new')
        names = ['data', 'cluster-sg', 'runtime-iam', 'console', 'kafka']
        self.ui.confirm_dialog.return_value = False
        self.assertIsNone(legacy.prepare(self.ui, self.root, info, names))
        self.assertTrue(stage.exists())
        self.assertEqual(load(self.root), info)
        self.ui.confirm_dialog.return_value = True
        legacy.prepare(self.ui, self.root, info, names)
        self.check_files()

    def test_old_saved_plan_is_never_applied_and_key_survives(self):
        info, stage = self.previous('planned_create')
        key = prepare_key(self.stage, create=True)
        receipt = key.parent / 'binding.json'
        saved = _digest(receipt)
        with patch('subprocess.Popen', side_effect=unexpected):
            self.assertEqual(lifecycle(self.ui, stage, 'deploy', bundle_root=self.root,
                                       review_delivery=unexpected, runner=unexpected), 1)
            legacy.prepare(self.ui, self.root, info, ['data', 'cluster-sg', 'runtime-iam', 'console', 'kafka'])
            self.assertEqual(prepare_key(self.stage), key)
            self.assertEqual(_digest(receipt), saved)
        self.assertTrue(list((self.folder / 'state/records/unused-runtime-secret').rglob('*.tfplan')))
        self.check_files()

    def test_installed_legacy_secret_preserves_ownership_and_delete_checks(self):
        info, stage = self.previous('installed')
        plan, _ = fixture(stage, 'delete')
        self.assertEqual(legacy.references(self.root, info)['runtime_secret_version'], 'a' * 32)
        validate_plan(json.dumps(plan), legacy.ADDRESSES, 'delete', directory=stage)
        plan['resource_changes'][1]['change']['before']['version_id'] = 'z' * 32
        with self.assertRaises(NativeError):
            validate_plan(json.dumps(plan), legacy.ADDRESSES, 'delete', directory=stage)
        with self.assertRaises(ValueError):
            legacy.prepare(self.ui, self.root, info, ['console', 'kafka'])
        self.assertEqual(load(self.root), info)
        self.assertTrue(stage.exists())
