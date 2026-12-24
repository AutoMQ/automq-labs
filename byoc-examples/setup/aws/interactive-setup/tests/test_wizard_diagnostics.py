"""Exercise the shareable diagnostics through the CLI and its common UI."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch

from core import AWSReadError, SetupError
from deployment_preparation import PreparationError
from progress import ReportingAWS, operation
from setup import UI, main
from i18n import tr, use_language
from wizard_diagnostics import FILENAME, begin_step, complete_step, diagnostic_session, pause, mark_prepared, mark_completed, fail_operation, record_error, record_named_choice


def read_events(root):
    return [json.loads(line) for line in (root / FILENAME).read_text().splitlines()]


class WizardDiagnosticTests(unittest.TestCase):
    def test_uninstall_dns_is_not_anonymous_and_unknown_directories_stay_private(self):
        from wizard_diagnostics import ACTIVE, terraform_step
        report = Mock()
        token = ACTIVE.set(report)
        try:
            for name in ('dns', 'dns-records', 'console-init', 'private-name'):
                terraform_step(Path(name), 'show')
                self.assertEqual(report.last_terraform_step,
                                 ('other' if name == 'private-name' else name, 'show'))
        finally:
            ACTIVE.reset(token)

    def test_interrupt_and_resume_append_ordered_sessions_in_the_original_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'deployment'

            def plain_ui(inputs):
                show = Mock()
                def read(_prompt):
                    return next(inputs)
                return UI(read=read, show=show)

            with redirect_stderr(StringIO()), redirect_stdout(StringIO()) as output, \
                 patch('setup.UI', side_effect=lambda **kwargs: plain_ui(iter(['2', '1']))), \
                 patch('setup.read_home_command', side_effect=KeyboardInterrupt):
                self.assertEqual(main(['--output', str(root), '--ui', 'plain']), 130)

            original = read_events(root)
            self.assertEqual(original[0]['command'], 'configure')
            self.assertEqual(original[-1]['step'], 'home')
            self.assertEqual(original[-1]['outcome'], 'interrupted')
            self.assertIn('Session result: Interrupted', output.getvalue())
            self.assertEqual(stat.S_IMODE((root / FILENAME).stat().st_mode), 0o600)
            self.assertTrue((root / 'state' / 'records' / '.configuration-resume.private.json').is_file())

            with redirect_stderr(StringIO()), redirect_stdout(StringIO()), \
                 patch('setup.UI', side_effect=lambda **kwargs: plain_ui(iter([]))), \
                 patch('setup.read_home_command', side_effect=EOFError):
                self.assertEqual(main(['--deploy-from', str(root), '--ui', 'plain']), 130)

            events = read_events(root)
            self.assertEqual(events[:len(original)], original)
            resumed = events[len(original):]
            self.assertEqual(resumed[0]['command'], 'resume_configuration')
            self.assertNotEqual(resumed[0]['session'], original[0]['session'])
            steps = [row['step'] for row in resumed if row['event'] == 'step_started']
            self.assertEqual(steps, ['home'])
            self.assertEqual(resumed[-1]['outcome'], 'interrupted')

    def test_only_unresolved_operation_failures_show_contact_details(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for outcome, status in (('finished', 0), ('paused', 0), ('failed', 1)):
                with self.subTest(outcome=outcome), redirect_stdout(StringIO()) as out, diagnostic_session() as report:
                    report.start(root, 'continue_helm_deployment')
                    record_error(SetupError('A check failed on the first attempt'))
                    if outcome == 'paused':
                        pause()
                    report.finish(status)
                    self.assertEqual(read_events(root)[-1]['outcome'], outcome)
                    if outcome == 'failed':
                        self.assertIn(str(root / FILENAME), out.getvalue())
                        self.assertIn('include it when you contact AutoMQ Support', out.getvalue())
                        self.assertIn('https://go.automq.com/slack', out.getvalue())
                        self.assertIn('support@automq.com', out.getvalue())
                    else:
                        self.assertIn('Session result:', out.getvalue())
                        self.assertNotIn('support@automq.com', out.getvalue())

    def test_noninteractive_error_shows_safe_diagnostic_code_without_raw_details(self):
        lines = []
        ui = UI(show=lines.append)
        ui.show_error('Verification failed', SetupError('Kafka address is not ready',
                      diagnostic_code='bootstrap-dns', details=('SYNTHETIC_PRIVATE_DETAIL',)))
        self.assertIn('Diagnostic code: bootstrap-dns', lines)
        self.assertNotIn('SYNTHETIC_PRIVATE_DETAIL', '\n'.join(lines))
        show = Mock(interactive=False)
        UI(show=show).show_error('Verification failed', SetupError('Kafka address is not ready',
                                  diagnostic_code='bootstrap-dns', details=('SYNTHETIC_PRIVATE_DETAIL',)))
        notice = show.error_card.call_args.args[0]
        self.assertIn('Diagnostic code: bootstrap-dns', notice['sections'][0]['plainDetail'])
        self.assertNotIn('SYNTHETIC_PRIVATE_DETAIL', notice['sections'][0]['plainDetail'])
        self.assertNotIn('SYNTHETIC_PRIVATE_DETAIL', notice['sections'][0]['detail'])
        self.assertIn('Diagnostic code: bootstrap-dns', notice['sections'][0]['detail'])

    def test_error_display_preserves_safe_reason_impact_and_recovery_in_both_languages(self):
        for language in ('en', 'zh-CN'):
            with self.subTest(language=language), use_language(language):
                lines = []
                action = 'Retry the check.' if language == 'en' else '重新检查。'
                impact = 'No result is available.' if language == 'en' else '尚无检查结果。'
                error = SetupError(' ', impact=impact, recovery=(action,),
                                   details=('SYNTHETIC_PRIVATE_DETAIL',),
                                   diagnostic_code='SYNTHETIC_UNKNOWN_CODE')
                UI(show=lines.append).show_error('Check failed', error, recovery=(action,))
                output = '\n'.join(lines)
                self.assertIn(tr('The cause is unknown.'), output)
                self.assertIn(impact, output)
                self.assertEqual(output.count(action), 1)
                self.assertNotIn('SYNTHETIC_PRIVATE_DETAIL', output)
                self.assertNotIn('SYNTHETIC_UNKNOWN_CODE', output)
                show = Mock(interactive=False)
                UI(show=show).show_error('Check failed', error, recovery=(action,))
                notice = show.error_card.call_args.args[0]
                self.assertEqual(notice['sections'][0]['summary'], tr('The cause is unknown.'))
                self.assertEqual(notice['sections'][1]['summary'], impact + '\n' + action)
                self.assertEqual(notice['sections'][1]['detail'], '')
                self.assertNotIn('SYNTHETIC_PRIVATE_DETAIL', json.dumps(notice))
                self.assertNotIn('SYNTHETIC_UNKNOWN_CODE', json.dumps(notice))

    def test_deployment_outcomes_distinguish_prepared_completed_and_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for marker, status, expected in (
                    (mark_prepared, 0, 'prepared'), (mark_completed, 0, 'completed'),
                    (mark_prepared, 1, 'failed'), (mark_completed, 130, 'interrupted')):
                with self.subTest(expected=expected), diagnostic_session() as report:
                    report.start(root, 'continue_helm_deployment')
                    marker()
                    self.assertEqual(report.finish(status), status)
                    self.assertEqual(read_events(root)[-1]['outcome'], expected)

    def test_terminal_result_precedence_and_successful_retry(self):
        cases = (
            ((), 0, 'finished', 0),
            ((pause,), 0, 'paused', 0),
            ((pause, mark_prepared), 0, 'prepared', 0),
            ((mark_completed, pause), 0, 'paused', 0),
            ((pause, mark_completed), 0, 'completed', 0),
            ((mark_prepared, fail_operation), 0, 'failed', 1),
            ((fail_operation, mark_completed), 0, 'failed', 1),
            ((mark_completed,), 7, 'failed', 7),
            ((fail_operation, mark_completed), 130, 'interrupted', 130),
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for markers, result, expected, status in cases:
                with self.subTest(expected=expected, result=result), redirect_stdout(StringIO()) as out, diagnostic_session() as report:
                    report.start(root, 'configure')
                    # A recoverable check failure does not mark the session failed.
                    record_error(SetupError('Synthetic recoverable check failure'))
                    for marker in markers:
                        marker()
                    self.assertEqual(report.finish(result), status)
                    terminal = read_events(root)[-1]
                    self.assertEqual(terminal['outcome'], expected)
                    self.assertEqual(terminal['exit_code'], status)
                    self.assertIn('Session result: ' + expected.capitalize(), out.getvalue())

    def test_cli_maps_existing_workflow_results_to_terminal_report(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for marker, expected in ((mark_prepared, 'prepared'), (pause, 'paused'),
                                     (mark_completed, 'completed'), (fail_operation, 'failed')):
                def workflow(args, report):
                    report.start(root, 'configure')
                    marker()
                    return 0
                with self.subTest(expected=expected), redirect_stdout(StringIO()) as out, \
                     patch('setup.run_setup_workflow', side_effect=workflow):
                    status = main(['--output', str(root), '--ui', 'plain'])
                    self.assertEqual(status, 1 if expected == 'failed' else 0)
                    self.assertEqual(read_events(root)[-1]['outcome'], expected)
                    self.assertIn('Session result: ' + expected.capitalize(), out.getvalue())

    def test_cli_reports_prepared_in_explicit_chinese_without_claiming_completion(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            def workflow(args, report):
                report.start(root, 'configure')
                mark_prepared()
                return 0
            with redirect_stdout(StringIO()) as out, patch('setup.run_setup_workflow', side_effect=workflow):
                status = main(['--lang', 'zh-CN', '--output', str(root), '--ui', 'plain'])
            self.assertEqual(status, 0)
            self.assertIn('会话结果：已准备。部署文件已保存，尚未验证部署完成。', out.getvalue())
            self.assertEqual(read_events(root)[-1]['outcome'], 'prepared')
            self.assertNotIn('support@automq.com', out.getvalue())

    def test_recovery_instructions_are_not_repeated(self):
        lines = []
        ui = UI(show=lines.append)
        ui.show_error('Check failed', SetupError('Resource unavailable',
                      recovery=('Retry the check.',)), recovery=('Retry the check.',))
        self.assertEqual(lines.count('Retry the check.'), 1)

    def test_console_revision_failure_shows_support_even_on_the_interactive_exit_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'review.json').write_text('{}')
            with redirect_stdout(StringIO()) as out, \
                 patch('identity_recovery.selected_revision', side_effect=PreparationError('Missing revision')):
                status = main(['--deploy-from', str(root), '--ui', 'plain'])
            self.assertEqual(status, 1)
            self.assertEqual(read_events(root)[-1]['exit_code'], 1)
            self.assertIn(str(root.resolve() / FILENAME), out.getvalue())
            self.assertIn('support@automq.com', out.getvalue())
            self.assertEqual(read_events(root)[-1]['outcome'], 'failed')

    def test_only_explicit_safe_fields_survive_choices_errors_and_aws_checks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            private = {
                'name': 'unique-customer-kafka-name',
                'account': '981122334455',
                'home': {'config': 'UNIQUE_DOCKER_CONFIG_TOKEN'},
                'role': 'arn:aws:iam::981122334455:role/customer-role',
                'certificate': 'UNIQUE_PRIVATE_KEY_DATA',
                'vpc': {'VpcId': 'vpc-unique-customer-vpc'},
                'instance_type': 'unique-unpublished-instance',
                'software_fs': 'efs',
                'capacity_mode': 'karpenter',
            }
            private_value = 'unique-secret-from-terminal'
            ui = UI(read=lambda _: private_value, show=lambda _: None)
            aws = Mock(region='us-east-1')
            aws.read.side_effect = AWSReadError('ec2', 'describe-vpcs', 'AccessDenied',
                                                command='aws ec2 describe-vpcs --vpc-ids vpc-unique-customer-vpc')
            wrapped = ReportingAWS(aws, ui.show)

            with redirect_stdout(StringIO()), diagnostic_session() as report:
                report.start(root, 'configure')
                begin_step('software_identity', 21, private)
                record_named_choice('create')
                record_named_choice(private_value)
                ui.prompt('Private input')
                ui.choose('Choose a resource', lambda: [private_value], str, str)
                ui.show_error('Dynamic title ' + private['name'], SetupError(
                    private['role'], details=(private['certificate'],), recovery=(private_value,)))
                with self.assertRaises(AWSReadError):
                    wrapped.read('ec2', 'describe-vpcs', '--vpc-ids', private['vpc']['VpcId'])
                with self.assertRaises(SetupError):
                    with operation(ui.show, private['home']['config'], stage='deploy.kafka_traffic_check'):
                        raise SetupError(private_value, diagnostic_code='bootstrap-dns')
                complete_step(private)
                report.finish(1)

            data = (root / FILENAME).read_text()
            for value in (private['name'], private['account'], private['home']['config'], private['role'],
                          private['certificate'], private['vpc']['VpcId'], private['instance_type'], private_value):
                self.assertNotIn(value, data)
            events = read_events(root)
            step = next(row for row in events if row['event'] == 'step_completed')
            self.assertEqual(step['configuration'], {'capacity_mode': 'karpenter', 'software_fs': 'efs'})
            failed = [row for row in events if row['event'] == 'check_finished']
            self.assertEqual(failed[0]['aws_code'], 'AccessDenied')
            self.assertEqual(failed[0]['action'], 'describe-vpcs')
            self.assertEqual(failed[1]['verification_phase'], 'bootstrap-dns')
            selection = next(row for row in events if row['event'] == 'choice')
            self.assertEqual(selection['index'], 1)

    def test_existing_unrelated_diagnostics_file_is_neither_changed_nor_presented_as_shareable(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            existing = root / FILENAME
            existing.write_text('existing private data\n')
            with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err, diagnostic_session() as report:
                report.start(root, 'configure')
                report.finish(0)
            self.assertEqual(existing.read_text(), 'existing private data\n')
            self.assertIn('Session result: Finished', out.getvalue())
            self.assertNotIn(str(existing), out.getvalue())
            self.assertIn('Could not save the complete diagnostic log', err.getvalue())
