"""Only synthetic credentials in isolated wizard output directories."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from configuration_checkpoint import ConfigurationCheckpoint
from core import Back
from flows import AWSWizard
from i18n import use_language
from setup import UI
from step_info import summary_lines
from test_configuration_modes import ManualJourneyUI, unexpected
from test_native_delivery import journey


class ConsoleLogin(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.lines = []

    def wizard(self, resume=False):
        w = AWSWizard(self.root / 'draft', UI(show=self.lines.append), resume=resume)
        w.delivery = True
        w.ui.secret = unexpected
        w.nodes = ['console_storage', 'console_password', 'review']
        w.console_storage = Mock()
        w.review = Mock(side_effect=KeyboardInterrupt)
        return w

    def test_fresh_console_exports_only_private_initial_login(self):
        passwords = set()
        for platform in ('IAAS', 'K8S'):
            for index in range(2):
                out = self.root / (platform + str(index))
                ui = ManualJourneyUI(platform, 'new')
                original = ui.secret

                def secret(title):
                    if 'admin password' in title:
                        self.fail('The initial Console password must not prompt')
                    return original(title)

                ui.secret = secret
                code, messages = journey(out, platform, 'new', ui)
                self.assertEqual(code, 0)
                folder = out / 'state/console'
                if platform == 'IAAS':
                    source = folder / 'runtime.env'
                    values = dict(line.split('=', 1) for line in source.read_text().splitlines())
                    self.assertTrue(values['CONSOLE_INITIAL_USER'] == 'admin')
                    password = values['CONSOLE_INITIAL_PASSWORD']
                    field = 'CONSOLE_INITIAL_PASSWORD'
                else:
                    source = folder / 'console-secret.json'
                    password = json.loads(source.read_text())['stringData']['password']
                    field = 'stringData.password'
                self.assertEqual(source.stat().st_mode & 0o777, 0o600)
                self.assertEqual(len(password), 16)
                self.assertTrue(all(any(c in chars for c in password) for chars in
                                    ('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz',
                                     '0123456789', '-_.')))
                self.assertFalse(password in passwords or password in messages)
                passwords.add(password)
                # Portable EC2 instructions must refer to the copy delivered to
                # the administrator. EKS still uses the original protected input.
                login = out / 'secrets/console/runtime.env' if platform == 'IAAS' else source
                self.assertTrue(login.is_file())
                for text in (messages, (out / 'terraform/README.md').read_text()):
                    self.assertIn('admin', text)
                    self.assertIn(field, text)
                    self.assertIn(str(login.relative_to(out)), text)
                    if platform == 'IAAS':
                        self.assertNotIn(str(source.relative_to(out)), text)
                self.assertEqual((out / 'state/.gitignore').read_text(), '*\n')
                for path in out.rglob('*'):
                    if platform == 'IAAS' and path == out / 'secrets/console/runtime.env':
                        self.assertTrue(path.read_bytes() == source.read_bytes())
                        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                    elif path.is_file() and path != source:
                        self.assertFalse(password.encode() in path.read_bytes(), path.relative_to(out))

    def test_output_reopens_interrupted_login_without_repeating_setup(self):
        out = self.root / 'resume'
        with patch.object(AWSWizard, 'console_password', side_effect=KeyboardInterrupt):
            self.assertEqual(journey(out, 'IAAS', 'new')[0], 130)
        checkpoint = ConfigurationCheckpoint(out / 'state/records').path
        self.assertEqual(json.loads(checkpoint.read_text())['step'], 'console_password')
        self.assertEqual(checkpoint.stat().st_mode & 0o777, 0o600)
        (out / 'state/.gitignore').unlink()  # Previous releases did not create this file.
        with patch.object(AWSWizard, 'console_storage', side_effect=unexpected), \
                patch.object(AWSWizard, 'console_choice', side_effect=unexpected), \
                patch.object(ManualJourneyUI, 'secret', side_effect=unexpected):
            code, messages = journey(out, 'IAAS', 'new')
        self.assertEqual(code, 0)
        self.assertIn('Resuming configuration', messages)
        self.assertIn('CONSOLE_INITIAL_PASSWORD', messages)
        self.assertFalse(checkpoint.exists())
        self.assertEqual((out / 'state/.gitignore').read_text(), '*\n')

    def test_legacy_checkpoint_at_prompt_back_and_resume(self):
        w = self.wizard()
        state = dict(console_mode='new', console_deploy='IAAS', deploy_type='IAAS',
                     configuration_mode='manual', console_security_group={}, console_ami={},
                     console_key_pair={'KeyName': 'fixture'})
        w.state = state
        w.snapshots = [state]
        ConfigurationCheckpoint(w.directory).save(w, {}, 1)
        first = self.wizard(True)
        with self.assertRaises(KeyboardInterrupt):
            first.run(persist=True, resume=True)
        first.console_storage.assert_not_called()
        password = first.state['console_password']
        self.assertTrue(first.state['console_config']['password'] == password)
        self.assertFalse(password in str(summary_lines(first.state)))
        second = self.wizard(True)
        second.review.side_effect = Back()
        second.console_storage.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            second.run(persist=True, resume=True)
        second.console_storage.assert_called_once()
        third = self.wizard(True)
        with self.assertRaises(KeyboardInterrupt):
            third.run(persist=True, resume=True)
        self.assertTrue(third.state['console_password'] == password)
        self.assertFalse(password in '\n'.join(self.lines))

    def test_previous_explicit_password_and_repeated_visit(self):
        for platform in ('IAAS', 'K8S'):
            with TemporaryDirectory() as tmp, use_language('zh-CN'):
                w = AWSWizard(Path(tmp) / 'out', UI(show=self.lines.append))
                w.delivery = True
                w.ui.secret = unexpected
                w.state.update(console_deploy=platform, console_security_group={}, console_ami={},
                               console_key_pair={'KeyName':'fixture'}, console_password='fixture-old-password')
                for _ in range(2):
                    w.console_password()
                    self.assertTrue(w.state['console_password'] == 'fixture-old-password')
                self.assertNotIn('fixture-old-password', '\n'.join(self.lines))
        self.assertIn('首次登录', '\n'.join(self.lines))

    def test_existing_and_direct_do_not_generate(self):
        with patch('setup.generate_initial_password', side_effect=unexpected):
            for platform, mode in [('IAAS', 'existing'), ('K8S', 'existing'), ('K8S', 'software')]:
                out = self.root / (platform + mode)
                code, messages = journey(out, platform, mode)
                self.assertEqual(code, 0)
                self.assertNotIn('CONSOLE_INITIAL_PASSWORD', messages)
                self.assertNotIn('stringData.password', messages)
