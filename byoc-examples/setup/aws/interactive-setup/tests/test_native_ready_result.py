"""Read-only CLI resume and the localized deployment result."""
from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import shlex
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from setup import main, UI
from test_verification_local import export_tls


class ResultTests(TestCase):
    def test_copyable_result_in_narrow_terminal(self):
        from rich.console import Console
        from console_access import ConsoleProbeError
        from deployment_files import wizard_command
        from display import Display
        from i18n import use_language
        from native_terraform_delivery import _ready_page

        info = dict(mode='new_console', name='demo', platform='ec2', region='us-east-1',
                    console_web='public-http', listeners=['SASL_SSL'], retained_data_bucket=True,
                    removal_sha256='a' * 64)
        with TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / "Team's demo [1]"
            root = folder / 'terraform'
            (root / 'verification').mkdir(parents=True)
            (root / 'verification/README.md').touch()
            for lang, heading, profile in [('zh-CN', '卸载本次部署', "dev's team"), ('en', 'Uninstall this deployment', '')]:
                output = StringIO()
                ui = UI(show=Display(Console(file=output, width=40, force_terminal=True)))
                env = dict(AWS_PROFILE=profile, AWS_SECRET_ACCESS_KEY='never-print-this')
                with use_language(lang), patch.dict(os.environ, env, clear=True), \
                        patch('console_access.verified_web_origin', side_effect=ConsoleProbeError('unverified')), \
                        patch('subprocess.Popen', side_effect=AssertionError):
                    _ready_page(ui, root, info)
                page = output.getvalue()
                self.assertIn(heading, page)
                self.assertIn('S3', page)
                self.assertIn('unverified', page)
                self.assertNotIn('never-print-this', page)
                for path in ['state/console/runtime.env', 'terraform/README.md', 'terraform/verification/README.md',
                             'state/records/TERRAFORM-REMOVAL.md']:
                    self.assertIn(str(folder / path), page)
                for flag in ['--cleanup-from', '--open-console-from']:
                    line, = [line for line in page.splitlines() if flag in line]
                    prefix = [f'AWS_PROFILE={profile}'] if profile else []
                    self.assertEqual(shlex.split(line), [*prefix, 'AWS_REGION=us-east-1', *wizard_command(),
                                                         '--lang', lang, flag, str(folder)])

    def test_only_recheck_installed(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / 'example'
            export_tls(folder)
            for state, failure, expected in [('installed', None, 0), ('installed', KeyboardInterrupt(), 130),
                                             ('installed', TimeoutError(), 1), ('uncertain', None, 1)]:
                ui = Mock()
                with patch('setup.UI', return_value=ui), patch('native_terraform_bundle._status', return_value=state), \
                     patch('verification_flow.ready', side_effect=failure) as ready, \
                     patch('native_terraform_delivery.bundle_lifecycle') as lifecycle, \
                     patch('subprocess.Popen', side_effect=AssertionError), redirect_stdout(StringIO()):
                    result = main(['--lang', 'zh-CN', '--check-ready-from', str(folder)])
                    self.assertEqual(result, expected)
                    lifecycle.assert_not_called()
                    self.assertEqual(ready.call_count, int(state == 'installed'))
                    page = str(ui.mock_calls)
                    self.assertEqual('Kafka 已就绪' in page, expected == 0)
                    self.assertEqual('--cleanup-from' in page, expected == 0)
                    self.assertEqual('--check-ready-from' in page, failure is not None)
                    if not expected:
                        for text in ['--open-console-from', 'output -json endpoints', 'CONSOLE_INITIAL_PASSWORD',
                                     'SASL_SSL', 'mTLS', 'verification/README.md']:
                            self.assertIn(text, page)

    def test_direct_eks_waits_for_matched_ready_kafka_port_with_shared_budget(self):
        from verification_flow import ready
        info = dict(mode='direct_eks', name='demo', namespace='test', workload='demo', access='internal',
                    context='context', listeners=['PLAINTEXT'])
        now = [0]
        def advance(n):
            now[0] += n
        calls = []
        def read(cmd, timeout):
            calls.append(timeout)
            self.assertLessEqual(now[0] + timeout, 600)
            return dict(metadata=dict(name=cmd[3], namespace='test'), subsets=[
                dict(addresses=[dict(ip='10.1.2.3')], ports=[dict(port=9092 if now[0] == 596 else 9093)])])
        with patch('verification_flow.checked_output', side_effect=['demo', 'deployed'] * 2), \
                patch('verification_flow.context', return_value=(['kubectl'], 'uid')), \
                patch('time.monotonic', side_effect=lambda: now[0]), patch('time.sleep', side_effect=advance), \
                patch('verification_flow.read', side_effect=read) as probe:
            result = ready(Mock(), Path('fixture'), info, None, None)
            self.assertEqual(result['endpoints'], {'PLAINTEXT': 'demo-controller-headless.test.svc:9092'})
            self.assertEqual(calls[-1], 4)
            now[0] = 0
            probe.side_effect = lambda *a, **kw: None
            from verification_flow import ReadinessReported
            with self.assertRaises(ReadinessReported):
                ready(Mock(), Path('fixture'), info, None, None)
            self.assertEqual(now[0], 600)

    def test_console_connection_and_reads_share_the_deadline(self):
        from contextlib import contextmanager
        from verification_flow import ready
        info = dict(mode='existing_console', name='demo', listeners=['SSL'])
        now = [0]
        client = Mock()
        @contextmanager
        def connect(*args):
            now[0] += 599
            yield client
        def fetch(*a, **kw):
            self.assertEqual(kw['timeout'], 1)
            now[0] += 1
            return dict(instanceId='kf-test', name='demo', state='Running')
        client.request.side_effect = fetch
        with patch('verification_flow.checked_output', return_value='kf-test'), \
                patch('verification_flow.console_client', connect), patch('time.monotonic', side_effect=lambda: now[0]), \
                patch('time.sleep', side_effect=AssertionError):
            with self.assertRaises(ValueError):
                ready(Mock(), Path('fixture'), info, None, None)
            client.request.assert_called_once()
