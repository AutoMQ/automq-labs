"""In-memory Terraform and AWS boundaries. Only synthetic local lock files."""
from contextlib import ExitStack
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from core import Back
from i18n import use_language
from native_terraform_check import preflight
from native_terraform_delivery import prerequisites
from native_terraform_lifecycle import NativeError
from test_native_terraform_check import lock, version


class ProviderBatch(unittest.TestCase):
    names = ['data', 'cluster-sg', 'runtime-iam', 'console', 'kafka']

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.info = dict(platform='ec2', account='fixture', region='fixture',
                         stages=[dict(name=n) for n in self.names])
        for name in self.names:
            child = self.root / name
            child.mkdir(mode=0o700)
            (child / 'manifest.json').write_text('{"kind":"fixture"}')
        self.ui = Mock()
        self.ui.confirm_dialog.return_value = True
        self.calls = []
        self.fail_stage = None
        self.incomplete = None
        stack.enter_context(patch('shutil.which', return_value='/mock'))
        stack.enter_context(patch('subprocess.Popen', side_effect=AssertionError('No real commands')))
        stack.enter_context(patch('native_terraform_lifecycle._package', return_value=('fixture', 'digest')))
        stack.enter_context(patch('native_terraform_check.inspect_package',
                                  side_effect=lambda d: (*self.pin(d), [])))
        stack.enter_context(patch('native_terraform_check.preflight',
                                  side_effect=lambda d: preflight(d, query=lambda x: (True, version(*self.pin(x))))))
        stack.enter_context(patch('native_terraform_lifecycle._runner', side_effect=self.runner))
        self.account = stack.enter_context(patch('verification_runners.account'))

    def pin(self, child):
        return ('automq/automq', '0.4.10') if child.name == 'kafka' else ('hashicorp/aws', '6.13.0')

    def prepare(self, child, install=True):
        provider, required = self.pin(child)
        (child / '.terraform.lock.hcl').write_text(lock(provider, required))
        if install:
            (child / '.terraform/providers/registry.terraform.io' / provider / required).mkdir(parents=True)

    def runner(self, child, control):
        def run(args, timeout):
            expected = ['init', '-backend=false', '-input=false', '-no-color']
            if (child / '.terraform.lock.hcl').exists():
                expected.append('-lockfile=readonly')
            self.assertEqual(args, expected)
            self.assertEqual(timeout, 180)
            self.calls.append(child.name)
            if child.name == self.fail_stage:
                raise NativeError('private-marker')
            self.prepare(child, install=child.name != self.incomplete)
        return run

    def check(self):
        prerequisites(self.ui, self.root, self.info, {})

    def test_one_confirmation_and_progress_then_no_repeat(self):
        with use_language('zh-CN'):
            self.check()
            self.check()
        self.assertEqual(self.calls, self.names)
        self.ui.confirm_dialog.assert_called_once()
        message = self.ui.confirm_dialog.call_args.args[1]
        for name in [*self.names, 'hashicorp/aws 6.13.0', 'automq/automq 0.4.10', '不会部署']:
            self.assertIn(name, message)
        output = '\n'.join(c.args[0] for c in self.ui.explain.call_args_list)
        for i, name in enumerate(self.names, 1):
            self.assertIn(f'[{i}/5] {name}', output)
        self.assertIn('已就绪', output)

    def test_existing_lock_without_cache_and_partial_failure_resume(self):
        for name in self.names[:2]:
            self.prepare(self.root / name)
        self.prepare(self.root / 'runtime-iam', install=False)
        self.fail_stage = 'console'
        with self.assertRaises(NativeError):
            self.check()
        self.account.assert_not_called()
        self.assertEqual(self.calls, ['runtime-iam', 'console'])
        self.assertNotIn('private-marker', str(self.ui.mock_calls))
        self.assertIn('[2/3] console', self.ui.explain.call_args.args[0])
        self.fail_stage = None
        self.check()
        self.assertEqual(self.calls, ['runtime-iam', 'console', 'console', 'kafka'])
        self.assertEqual(self.ui.confirm_dialog.call_count, 2)
        message = self.ui.confirm_dialog.call_args.args[1]
        self.assertNotIn('runtime-iam', message)
        self.assertNotIn('cluster-sg', message)
        self.assertIn('console', message)
        self.assertIn('kafka', message)

    def test_decline_never_initializes_or_checks_account(self):
        self.ui.confirm_dialog.return_value = False
        with self.assertRaises(Back):
            self.check()
        self.account.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_late_lock_conflict_stops_before_any_initialization(self):
        for bad in ('broken', lock('automq/automq', '0.1.0')):
            (self.root / 'kafka/.terraform.lock.hcl').write_text(bad)
            with self.assertRaises((NativeError, ValueError)):
                self.check()
        self.ui.confirm_dialog.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_lock_changed_during_confirmation_stops_before_init(self):
        self.prepare(self.root / 'data', install=False)

        def change(*args, **kwargs):
            with (self.root / 'data/.terraform.lock.hcl').open('a') as file:
                file.write('\n')
            return True
        self.ui.confirm_dialog.side_effect = change
        with self.assertRaises((NativeError, ValueError)):
            self.check()
        self.assertEqual(self.calls, [])

    def test_init_success_without_provider_is_not_ready(self):
        self.incomplete = 'data'
        with self.assertRaises((NativeError, ValueError)):
            self.check()
        self.assertEqual(self.calls, ['data'])
        self.account.assert_not_called()

    def test_three_ready_two_missing_only_console_and_kafka_approved(self):
        for stage in self.names[:3]:
            self.prepare(self.root / stage)
        with use_language('zh-CN'):
            self.check()
        self.ui.confirm_dialog.assert_called_once()
        lines = self.ui.confirm_dialog.call_args.args[1].splitlines()
        self.assertEqual(lines[2:], ['console · hashicorp/aws 6.13.0', 'kafka · automq/automq 0.4.10'])
        self.assertEqual(self.calls, ['console', 'kafka'])
        self.assertIn('[2/2] kafka', str(self.ui.explain.call_args_list))

    def test_timeout_is_reported_without_command_or_output(self):
        error = subprocess.TimeoutExpired(['private-marker'], 180, stderr=b'private-marker')
        with patch('native_terraform_lifecycle._runner', return_value=Mock(side_effect=error)):
            with self.assertRaises(NativeError):
                self.check()
        message = self.ui.explain.call_args.args[0]
        self.assertIn('[1/5] data', message)
        self.assertIn('180 seconds', message)
        self.assertNotIn('private-marker', str(self.ui.mock_calls))
        self.account.assert_not_called()
