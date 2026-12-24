"""Check prompts against the actual Terraform delivery path, without cloud clients."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from core import Back, SetupError
from flows import AWSWizard
from i18n import use_language
from setup import UI
from test_native_delivery import ManualJourneyUI, journey, legacy_reader


class DeliveryChoiceTests(unittest.TestCase):
    def wizard(self, answers, **state):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        messages = []
        source = iter(answers)
        w = AWSWizard(Path(folder.name) / 'out', UI(lambda _: next(source), messages.append))
        w.delivery = Mock()
        w.ui.native_delivery = True
        w.ui.step_inputs = {}
        w.state.update(state)
        return w, messages

    def test_three_zone_ebs_rejected_at_wal_and_never_reselected(self):
        for platform in ('IAAS', 'K8S'):
            for mode in ('new', 'existing'):
                with self.subTest(platform=platform, mode=mode):
                    w, lines = self.wizard(['', '1'], console_mode=mode,
                                           deploy_type=platform, az_count=3)
                    w.ui.step_inputs['option', 'kafka.console.wal'] = 'EBSWAL'
                    w.wal()
                    self.assertNotIn('EBS WAL', '\n'.join(lines))
                    self.assertEqual(w.state['wal'], 'S3WAL')
                    self.assertIn('No option selected. Enter a number from the list.', lines)
                    w.delivery.assert_not_called()

    def test_private_only_dns_keeps_tls_requirements_without_public_choice(self):
        w, lines = self.wizard([], transport=['tls'], auth=['mtls', 'sasl'])
        with patch('certificates.openssl_binary'):
            w.dns_mode()
        hint = ' '.join(lines)
        self.assertEqual(w.state['dns_mode'], 'private')
        self.assertIn('server certificate chain and private key', hint)
        self.assertIn('CA bundle', hint)
        self.assertIn('network routes', hint)
        self.assertNotIn('public DNS', hint)

    def test_metrics_limit_before_endpoint_or_credentials(self):
        for platform, mode in [('K8S', 'existing'), ('IAAS', 'existing'), ('K8S', 'new')]:
            with self.subTest(platform=platform, mode=mode):
                w, lines = self.wizard([], console_mode=mode, deploy_type=platform, console_deploy=platform)
                w.metrics_mode()
                self.assertEqual(w.state['metrics_auth'], 'off')
                self.assertNotIn('Basic authentication', '\n'.join(lines))
                self.assertNotIn('unavailable', '\n'.join(lines))
        w, _ = self.wizard(['5'], console_mode='new', console_deploy='IAAS', deploy_type='IAAS')
        w.metrics_mode()
        self.assertEqual(w.state['metrics_auth'], 'noauth')

    def test_direct_eks_exports_without_an_unused_client_secret(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / 'delivery'
            ui = ManualJourneyUI('K8S', 'software')
            ui.selections['Kafka client security'] = 'SASL_SSL'
            with patch.object(ui, 'prompt', wraps=ui.prompt) as prompt:
                result, _ = journey(root, 'K8S', 'software', ui)
            self.assertEqual(result, 0)
            titles = [c.args[0] for c in prompt.call_args_list]
            self.assertIn('Kafka TLS Secret name', titles)
            self.assertIn('Kafka SASL Secret name', titles)
            self.assertNotIn('Kafka test client Secret name', titles)
            self.assertTrue((root / 'terraform/kafka/main.tf.json').is_file())

    def test_custom_settings_are_checked_at_platform_selection(self):
        w, _ = self.wizard([], console_mode='existing', instance_configs={'fixture': '1'})
        with self.assertRaises(Back) as back:
            w.deployment()
        self.assertEqual(back.exception.target, 'console_choice')
        self.assertNotIn('deploy_type', w.state)
        w, _ = self.wizard(['1'], console_mode='new', instance_configs={'fixture': '1'})
        w.deployment()
        self.assertEqual(w.state['deploy_type'], 'IAAS')

    @legacy_reader()
    def test_incomplete_runtime_inputs_name_the_field_without_echoing_values(self):
        import json
        from types import SimpleNamespace
        from native_terraform_delivery import inputs_for, load
        for platform, field in [('IAAS', 'runtime_secret_arn'), ('K8S', 'kubeconfig_path')]:
            with self.subTest(platform=platform), TemporaryDirectory() as tmp:
                out = Path(tmp).resolve() / 'fixture'
                self.assertEqual(journey(out, platform, 'new')[0], 0)
                root = out / 'terraform'
                params = json.loads((root / 'console/inputs.example.json').read_text())
                params[field] = 'invalid-private-marker'
                path = out / 'state/records/console.inputs.json'
                path.write_text(json.dumps(params))
                path.chmod(0o600)
                ui = Mock()
                with self.assertRaises(ValueError):
                    inputs_for(ui, root, load(root), SimpleNamespace())
                message = ui.explain.call_args.args[0]
                self.assertIn(field, message)
                self.assertIn(str(path), message)
                self.assertNotIn(params[field], message)

    def test_saved_incompatible_review_cannot_leave_a_partial_bundle(self):
        from native_terraform_delivery import prepare
        for settings in (dict(wal='EBSWAL', az_count=3), dict(metrics={'enabled': True})):
            with self.subTest(settings=settings):
                w, _ = self.wizard([], console_mode='existing', deploy_type='K8S', **settings)
                with self.assertRaisesRegex(SetupError, 'metrics|EBS WAL'):
                    prepare(w, 'fixture')
                self.assertFalse((w.directory / 'terraform').exists())

    def test_eks_service_account_does_not_promise_missing_files(self):
        for mode in ('software', 'new', 'existing'):
            with self.subTest(mode=mode):
                w, lines = self.wizard([''], console_mode=mode, eks={'name': 'fixture'}, namespace='fixture')
                w.choose_software_service_account_source = Mock(return_value='existing')
                w.workload_serviceaccount()
                self.assertIn('role binding', '\n'.join(lines))
                self.assertNotIn('prepare-deployment.sh', '\n'.join(lines))
                self.assertNotIn('.yaml', '\n'.join(lines))
                self.assertEqual(w.state['service_account'], 'automq-sa')

    def test_software_offline_role_prompts_only_for_arn_and_keeps_policy_in_summary(self):
        w, lines = self.wizard([], software_service_account_source='existing', configuration_mode='manual',
                               eks={'name': 'fixture', 'arn': 'arn:aws:eks:us-east-1:123456789012:cluster/fixture'},
                               home={'region': 'us-east-1'}, namespace='fixture', service_account='fixture',
                               account='123456789012', cluster_binding='pod', software_instance='fixture',
                               data_bucket='examples-data', software_ops_bucket='examples-ops')
        w.binding = Mock()
        w.ui.set_step_info([], [])
        w.manual_fields = Mock(return_value={'arn': 'arn:aws:iam::123456789012:role/fixture'})
        w.aws = Mock()
        w.software_identity()
        w.manual_fields.assert_called_once()
        self.assertEqual(w.manual_fields.call_args.args[1][0][0], 'arn')
        self.assertEqual(w.aws.mock_calls, [])
        self.assertNotIn('How should Kafka get its AWS role?', lines)
        summary = '\n'.join(w.ui.step_views['summary'])
        for expected in ('cluster-trust-policy.json', 'cluster-permissions.json', 'examples-data', 'examples-ops'):
            self.assertIn(expected, summary)
        self.assertFalse(w.state['software_create_role'])

    def test_existing_role_entry_is_the_fallback_after_empty_discovery(self):
        w, lines = self.wizard(['', ''], software_service_account_source='existing',
                               eks={'name': 'fixture', 'arn': 'arn:aws:eks:us-east-1:123456789012:cluster/fixture'},
                               home={'region': 'us-east-1'}, namespace='fixture', service_account='fixture',
                               account='123456789012', cluster_binding='pod', software_instance='fixture')
        w.binding = Mock()
        w.manual_enabled = Mock(return_value=False)
        w.resource = lambda _, discover, manual: discover()
        w.aws = Mock()
        w.aws.read.return_value = {'Roles': []}
        w.show_input_source = Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            w.software_identity()
        w.show_input_source.assert_called_once()
        self.assertEqual(w.state['_choices']['No matching Kafka IAM role was found'], 'manual')
        self.assertNotIn('software_create_role', w.state)

    def test_uninstall_points_to_only_the_unfinished_verification_run(self):
        from types import SimpleNamespace
        import shlex
        from native_terraform_delivery import _operate
        with TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / 'test export'
            token = 'a' * 32
            (folder / 'terraform' / 'verification-runs' / token).mkdir(parents=True)
            ui = Mock()
            info = {'stages': [{'name': 'kafka'}]}
            with patch('native_terraform_delivery.load', return_value=info), \
                    patch('native_terraform_bundle._status', return_value='installed'), \
                    patch('native_terraform_delivery.inputs_for'), \
                    patch('verification.load_run', return_value=SimpleNamespace(data={'cleanup': 'pending'})), \
                    patch('native_terraform_delivery.prerequisites', side_effect=AssertionError):
                self.assertEqual(_operate(ui, folder, 'uninstall', SimpleNamespace()), 1)
            args = shlex.split(ui.show.call_args.args[0])
            self.assertEqual(args[2:], ['--verify-from', str(folder), '--verification-action', 'cleanup', '--run-id', token])

    def test_filtered_huh_and_plain_details_match_in_both_languages(self):
        for lang in ('en', 'zh-CN'):
            with use_language(lang):
                w, lines = self.wizard(['1'], console_mode='new', deploy_type='IAAS', az_count=3)
                w.wal()
                self.assertNotIn('EBS WAL', '\n'.join(lines))
                self.assertEqual(w.state['wal'], 'S3WAL')
                w, _ = self.wizard([], console_mode='new', deploy_type='IAAS', az_count=3)
                forms = w.ui.forms = Mock()
                def select(title, rows, current, **kw):
                    self.assertIsNone(current)
                    self.assertEqual([k for k, _ in rows], ['1', '2'])
                    self.assertEqual([e['label'] for e in forms.option_guide.entries],
                                     [label for _, label in rows])
                    self.assertNotIn('EBS WAL', str(forms.option_guide.entries))
                    return '2'
                forms.select.side_effect = select
                w.wal()
                self.assertEqual(w.state['wal'], 'FSWAL')

    def test_back_skips_fixed_steps_and_leaves_the_resource_list(self):
        w, _ = self.wizard(['1', 'b', '2', '1'], console_mode='existing', deploy_type='IAAS')
        w.nodes = ['layout', 'metrics_mode', 'schema']
        w.run()
        self.assertEqual(w.state['az_count'], 3)
        for fn in (w.console_key, w.console_sg):
            w.resource = Mock(side_effect=Back)
            w.manual_enabled = Mock(return_value=True)
            with self.assertRaises(Back):
                fn()
            w.resource.assert_called_once()
        with self.assertRaises(Back):
            w.option('No matches', [])

    def test_resource_help_never_promises_creation(self):
        for lang, label in [('en', 'How to prepare'), ('zh-CN', '如何准备')]:
            with self.subTest(lang=lang), use_language(lang):
                w, lines = self.wizard(['c', '1'])
                prepare = Mock(side_effect=AssertionError)
                self.assertEqual(w.ui.choose('Bucket', lambda: ['fixture'], str, str,
                                             prepare=prepare, prepare_label='c. Create a bucket'), 'fixture')
                prepare.assert_not_called()
                self.assertNotIn(label, '\n'.join(lines))
                self.assertNotIn('c. Create a bucket', '\n'.join(lines))
