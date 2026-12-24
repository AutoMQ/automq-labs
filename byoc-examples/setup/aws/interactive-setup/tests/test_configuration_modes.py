"""Exercise the configuration-mode entry point and exports without cloud access."""
import base64
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from configuration_checkpoint import ConfigurationCheckpoint
from core import AWSReadError, Back, ManualEntry
from flows import AWSWizard
from i18n import tr, use_language
from model import cluster_version
from setup import UI


ACCOUNT = '123456789012'
REGION = 'us-east-1'


def unexpected(*args, **kwargs):
    raise AssertionError(('Unexpected call during offline configuration', args, kwargs))


class ManualJourneyUI(UI):
    def __init__(self, platform, console_mode):
        self.messages = []
        self.manual_confirmations = []
        self.entered_roles = set()
        super().__init__(show=self.messages.append)
        self.selections = {
            'How should the wizard get your AWS resources?': 'manual',
            'Choose the deployment platform for Kafka and Console': platform,
            'Choose the deployment platform for Kafka': platform,
            'How do you want to deploy AutoMQ?': console_mode,
            'How will you check node taints?': 'none',
        }

    def choose(self, title, fetch, label, identity, current=None, *args, **kwargs):
        rows = fetch()
        if title in self.selections:
            return next(row for row in rows if identity(row) == self.selections[title])
        return current if current is not None else rows[0]

    def multi(self, title, labels, current, count, actions):
        return current or '1'

    def prompt(self, title, current=None, **kwargs):
        inputs = {
            '12-digit AWS account ID': ACCOUNT,
            'Public IPv4 address of the machine that will install and open Console': '8.8.8.8',
            'AWS resource tags (optional)': '',
            'VPC ID': 'vpc-0123456789abcdef0',
            'VPC IPv4 CIDR': '10.20.0.0/16',
            'Subnet 1 ID': 'subnet-0123456789abcdef0',
            'Subnet 1 availability zone name': REGION + 'a',
            'Subnet 1 availability zone ID': 'use1-az1',
            'Subnet 1 IPv4 CIDR': '10.20.1.0/24',
            'Subnet 1 available IPv4 address count': '200',
            'Subnet IDs separated by commas': 'subnet-0123456789abcdef0',
            'Route 53 private hosted zone ID': 'ZFIXTURE',
            'Route 53 private hosted zone name': 'kafka.example.internal',
            'Console security group ID': 'sg-0123456789abcdef0',
            'EC2 SSH key pair name for Console': 'test-key',
            'Amazon Linux 2023 x86_64 AMI ID for Console': 'ami-0123456789abcdef0',
            'EKS cluster ARN': f'arn:aws:eks:{REGION}:{ACCOUNT}:cluster/fixture-eks',
            'Managed node group': 'fixture-node-group',
            'Existing Kafka S3 data bucket': 'fixture-kafka-data',
            'Existing Kafka S3 ops bucket': 'fixture-kafka-operations',
            'Storage class for Kafka metadata': 'fixture-metadata-gp3',
            'Existing Kafka workload IAM role ARN': f'arn:aws:iam::{ACCOUNT}:role/kafka-fixture',
            'Kafka node instance type': 'm7g.xlarge',
            'Console HTTPS address, for example https://console.example.com': 'https://console.example.internal',
            'EC2 instance profile ARN': f'arn:aws:iam::{ACCOUNT}:instance-profile/fixture',
            'IAM role trust policy file path or one-line JSON': json.dumps({
                'Version': '2012-10-17', 'Statement': [{
                    'Effect': 'Allow', 'Principal': {'Service': 'ec2.amazonaws.com'}, 'Action': 'sts:AssumeRole',
                }],
            }),
        }
        if title == 'IAM role ARN':
            name = 'console' if 'EC2 instance profile ARN' in self.entered_roles else 'cluster'
            return f'arn:aws:iam::{ACCOUNT}:role/{name}'
        if title == 'EC2 instance profile ARN':
            self.entered_roles.add(title)
        if title in inputs:
            return inputs[title]
        if current is not None:
            return str(current)
        raise AssertionError(f'No fixture value for {title}')

    def confirm(self, text, *, details=None, accept=None, decline=None, edit_label=None):
        if accept:
            self.manual_confirmations.append(accept)

    def secret(self, title):
        return 'fixture-password-long'


class ConfigurationModeTests(unittest.TestCase):
    def test_stable_option_id_keeps_legacy_choice_across_title_changes(self):
        with TemporaryDirectory() as temp:
            wizard = AWSWizard(Path(temp) / 'output', UI(show=lambda _: None))
            with use_language('zh-CN'):
                legacy_title = tr('How do you want to size Kafka?')
            wizard.state['_choices'] = {legacy_title: 'plan'}
            options = [('quick', 'Quick start'), ('plan', 'Plan capacity')]
            with patch.object(wizard.ui, 'choose', side_effect=lambda title, fetch, label, identity, current, **kw: current):
                self.assertEqual(wizard.option('Renamed sizing question', options,
                                               option_id='kafka.sizing',
                                               legacy_titles=('How do you want to size Kafka?',)), 'plan')
                self.assertEqual(wizard.option('Another title', options, option_id='kafka.sizing'), 'plan')
            self.assertEqual(wizard.state['_choices']['kafka.sizing'], 'plan')

    def test_stable_option_precedence_and_invalid_value_after_checkpoint_restore(self):
        title = 'How do you want to size Kafka?'
        with use_language('zh-CN'):
            translated = tr(title)
        key = 'kafka.sizing'
        options = [('plan', 'Plan capacity'), ('quick', 'Quick start')]
        cases = [
            ({title: 'quick'}, {}, 'quick'),
            ({translated: 'quick'}, {}, 'quick'),
            ({title: 'plan', key: 'quick'}, {('option', title): 'plan'}, 'quick'),
            ({key: 'quick'}, {('option', key): 'plan'}, 'plan'),
            ({title: 'quick'}, {('option', title): 'plan'}, 'plan'),
            ({title: 'quick', key: 'removed'}, {}, None),
        ]
        for saved, draft, expected in cases:
            with self.subTest(saved=saved, draft=draft), TemporaryDirectory() as temp:
                folder = Path(temp) / 'output'
                before = AWSWizard(folder, UI(show=lambda _: None))
                before.nodes = ['sizing']
                initial = {'_choices': saved.copy()}
                before.state = initial.copy()
                scope = before.input_scope('sizing', initial)
                before.input_drafts[scope] = draft.copy()
                checkpoint = ConfigurationCheckpoint(folder)
                with use_language('zh-CN'):
                    checkpoint.save(before, initial, 0)
                lines = []
                after = AWSWizard(folder, UI(show=lines.append), resume=True)
                after.nodes = before.nodes[:]
                _, index = checkpoint.restore(after)
                self.assertEqual(index, 0)
                after.ui.step_inputs = after.input_drafts[scope]
                def select(label, fetch, format_row, identity, current, **kwargs):
                    self.assertEqual(current[0] if current else None, expected)
                    # The menu always requires a selection, even for an invalid old value.
                    return next(row for row in fetch() if row[0] == 'quick')
                with patch.object(after.ui, 'choose', side_effect=select) as choose:
                    self.assertEqual(after.option('Renamed question', options,
                                                  option_id=key, legacy_titles=(title,)), 'quick')
                    choose.assert_called_once()
                self.assertEqual(after.state['_choices'][key], 'quick')
                for alias, value in saved.items():
                    if alias != key:
                        self.assertEqual(after.state['_choices'][alias], value)
                if expected is None:
                    self.assertTrue(any('no longer available' in line for line in lines))

    def test_invalid_stable_option_requires_an_explicit_plain_menu_selection(self):
        for language in ('en', 'zh-CN'):
            with self.subTest(language=language), TemporaryDirectory() as temp, use_language(language):
                answers = iter(['', '2'])
                lines = []
                ui = UI(read=lambda _: next(answers), show=lines.append)
                wizard = AWSWizard(Path(temp) / 'output', ui, aws_factory=unexpected)
                wizard.state['_choices'] = {'kafka.sizing': 'removed'}
                selected = wizard.option(tr('How do you want to size Kafka?'),
                                         [('plan', 'Plan capacity'), ('quick', 'Quick start')],
                                         option_id='kafka.sizing')
                self.assertEqual(selected, 'quick')
                self.assertEqual(wizard.state['_choices']['kafka.sizing'], 'quick')
                self.assertTrue(any(tr('Your saved selection is no longer available. Choose an available option to continue.')
                                    in line for line in lines))

    def test_stable_draft_does_not_read_legacy_titles(self):
        with TemporaryDirectory() as temp:
            wizard = AWSWizard(Path(temp) / 'output', UI(show=lambda _: None))
            wizard.state['_choices'] = {'kafka.sizing': 'quick', 'Old title': 'plan'}
            with patch.object(wizard.ui, 'remembered_input', wraps=wizard.ui.remembered_input) as remember, \
                 patch.object(wizard.ui, 'choose', side_effect=lambda title, fetch, label, identity, current, **kw: current):
                self.assertEqual(wizard.option('New title', [('plan', 'Plan'), ('quick', 'Quick')],
                                               option_id='kafka.sizing', legacy_titles=('Old title',)), 'quick')
                self.assertEqual([call.args[1] for call in remember.call_args_list], ['kafka.sizing'])

    def test_migrated_planning_steps_store_stable_ids_in_all_modes(self):
        for mode in ('new', 'existing', 'software'):
            with self.subTest(mode=mode), TemporaryDirectory() as temp:
                wizard = AWSWizard(Path(temp) / 'output', UI(show=lambda _: None), aws_factory=unexpected)
                wizard.state.update(console_mode=mode, deploy_type='K8S')
                with patch.object(wizard.ui, 'choose', side_effect=lambda title, fetch, label, identity, current, **kw: current):
                    wizard.layout()
                    wizard.sizing()
                    if mode == 'software':
                        wizard.software_wal()
                        wal_key = 'kafka.direct_eks.wal'
                    else:
                        wizard.wal()
                        wizard.schema()
                        wal_key = 'kafka.console.wal'
                saved = wizard.state['_choices']
                self.assertEqual(saved['kafka.availability_zones'], '1')
                self.assertEqual(saved['kafka.sizing'], 'quick')
                self.assertIn(wal_key, saved)
                self.assertEqual(saved.get('kafka.schema_registry'), 'off' if mode != 'software' else None)

    def test_revisited_steps_offer_previous_values_without_reusing_confirmation(self):
        for vpc_changes in (False, True):
            with self.subTest(vpc_changes=vpc_changes), TemporaryDirectory() as temp:
                answers = iter(['', 'chosen-cluster', 'picked-resource', 'yes',
                                'b', 'b', 'vpc-new' if vpc_changes else '', '', '', 'yes'])
                messages = []
                ui = UI(read=lambda _: next(answers), show=messages.append)
                wizard = AWSWizard(Path(temp) / 'output', ui=ui, aws_factory=unexpected)
                wizard.state.update(configuration_mode='manual', account=ACCOUNT, home={'region': REGION})
                wizard.nodes = ['context', 'cluster_name', 'test_resource', 'review']
                review_runs = []

                def context():
                    vpc = ui.prompt('Select test VPC', 'vpc-old')
                    wizard.state['vpc'] = {'VpcId': vpc}

                def resource():
                    wizard.state['test_resource'] = wizard.manual_fields(
                        'Example resource', [('name', 'Resource name', 'default-resource', str)],
                        ['Check the resource name.'], [],
                    )['name']

                def review():
                    review_runs.append(True)
                    if len(review_runs) == 1:
                        raise Back()

                wizard.context, wizard.test_resource, wizard.review = context, resource, review
                state = wizard.run()
                self.assertEqual(state['name'], 'chosen-cluster')
                self.assertEqual(state['test_resource'], 'default-resource' if vpc_changes else 'picked-resource')
                self.assertEqual(messages.count('Confirm only after the selected resources pass these checks.'), 2)

    def test_resource_default_uses_refreshed_identity_and_ignores_missing_resource(self):
        messages = []
        answers = iter(['', '1'])
        ui = UI(read=lambda _: next(answers), show=messages.append)
        ui.step_inputs = {('resource', 'Subnets'): 'subnet-b'}
        self.assertEqual(ui.choose('Subnets', lambda: ['subnet-b', 'subnet-a'], str, str), 'subnet-b')
        messages.clear()
        self.assertEqual(ui.choose('Subnets', lambda: ['subnet-a'], str, str), 'subnet-a')
        self.assertFalse(any('Current/default:' in message for message in messages))

    def test_vpc_result_guidance_precedes_each_command_in_terminal_and_exports(self):
        from manual_verification import export_manual_verification

        with TemporaryDirectory() as temp:
            ui = ManualJourneyUI('IAAS', 'new')
            wizard = AWSWizard(Path(temp) / 'output', ui=ui, aws_factory=unexpected)
            wizard.state.update(configuration_mode='manual', account=ACCOUNT, home={'region': REGION},
                                deploy_type='IAAS')
            wizard._manual_context()
            rows = wizard.state['manual_confirmations']['VPC']['commands']
            self.assertEqual(len(rows), 3)
            self.assertIn('State is available', rows[0].expected)
            for row, field in zip(rows[1:], ('EnableDnsSupport.Value', 'EnableDnsHostnames.Value')):
                self.assertIn(f'--query {field} --output json', row.command)
                self.assertIn(f'{field} returns true', row.expected)
            readme, script = export_manual_verification(wizard.directory, wizard.state)
            messages = '\n'.join(ui.messages)
            self.assertIn(str(readme.resolve()), messages)
            self.assertIn(str(script.resolve()), messages)
            for index, check in enumerate(rows, 1):
                command, expected = check.command, check.expected
                with self.subTest(index=index):
                    self.assertEqual(ui.messages[ui.messages.index(command) - 1], f'{index}. {expected}')
                    self.assertIn(f'{index}. {expected}\n\n   ```bash\n   {command}', readme.read_text())
                    self.assertIn(f'{expected}' + "'\n" + command, script.read_text())
            self.assertIn('Edit VPC settings', '\n'.join(ui.messages))

    def test_export_accepts_legacy_manual_commands_and_keeps_current_guidance(self):
        from manual_verification import VerificationCommand, export_manual_verification

        legacy = 'aws ec2 describe-vpcs --output json'
        current = 'aws ec2 describe-vpc-attribute --attribute enableDnsSupport'
        requirement = 'Confirm the VPC is available and DNS resolution is enabled.'
        expected = 'EnableDnsSupport.Value is true.'
        state = {
            'account': ACCOUNT, 'home': {'region': REGION},
            'manual_confirmations': {
                'VPC': {'label': 'VPC', 'requirements': [requirement],
                        'commands': [legacy, VerificationCommand(current, expected)]},
            },
        }
        with TemporaryDirectory() as temp:
            readme, script = export_manual_verification(Path(temp), state)
            checklist = readme.read_text()
            self.assertIn(requirement, checklist)
            self.assertIn(f'1. Compare the output with the listed requirements for this resource.\n\n'
                          f'   ```bash\n   {legacy}', checklist)
            self.assertIn(f'2. {expected}\n\n   ```bash\n   {current}', checklist)
            self.assertIn(f'{legacy} || failed=1', script.read_text())
            self.assertIn(f'{current} || failed=1', script.read_text())
            subprocess.run(['bash', '-n', script], check=True)

    def test_verification_script_checks_account_and_distinguishes_expected_s3_errors(self):
        from manual_verification import VerificationCommand, export_manual_verification

        state = {
            'account': ACCOUNT, 'home': {'region': REGION},
            'manual_confirmations': {
                'Data bucket': {'label': 'Data bucket', 'requirements': [], 'commands': [
                    VerificationCommand('aws s3api get-bucket-tagging', 'No tags is acceptable.', 'NoSuchTagSet'),
                    VerificationCommand('aws s3api get-bucket-lifecycle-configuration', 'No rules is acceptable.',
                                        'NoSuchLifecycleConfiguration'),
                ]},
            },
        }
        with TemporaryDirectory() as temp:
            root = Path(temp)
            aws = root / 'aws'
            aws.write_text('''#!/usr/bin/env bash
printf '%s\\n' "$2" >> "$CALL_LOG"
case "$2" in
  get-caller-identity) printf '%s\\n' "$CURRENT_ACCOUNT"; exit 0 ;;
  get-bucket-tagging) code=${TAG_ERROR:-NoSuchTagSet} ;;
  get-bucket-lifecycle-configuration) code=NoSuchLifecycleConfiguration ;;
esac
printf 'An error occurred (%s) when calling the AWS operation\\n' "$code" >&2
exit 254
''')
            aws.chmod(0o700)
            _, script = export_manual_verification(root, state)
            log = root / 'calls'
            env = {**os.environ, 'PATH': str(root) + os.pathsep + os.environ['PATH'], 'CALL_LOG': str(log)}
            for account, tag_error, expected_status in (
                    ('999999999999', 'NoSuchTagSet', 1), (ACCOUNT, 'NoSuchTagSet', 0), (ACCOUNT, 'AccessDenied', 1)):
                with self.subTest(account=account, tag_error=tag_error):
                    log.unlink(missing_ok=True)
                    result = subprocess.run(['bash', script], text=True, capture_output=True,
                                            env={**env, 'CURRENT_ACCOUNT': account, 'TAG_ERROR': tag_error})
                    self.assertEqual(result.returncode, expected_status, result.stderr)
                    if account != ACCOUNT:
                        self.assertEqual(log.read_text().splitlines(), ['get-caller-identity'])
                        self.assertIn(ACCOUNT, result.stderr)
                    elif tag_error == 'AccessDenied':
                        self.assertIn('AccessDenied', result.stderr)
                    else:
                        self.assertIn('Expected AWS response · NoSuchTagSet', result.stdout)
                        self.assertIn('Expected AWS response · NoSuchLifecycleConfiguration', result.stdout)

    def test_full_manual_ec2_and_eks_export_without_instantiating_aws_client(self):
        config = base64.b64encode(json.dumps({
            'environmentId': 'env-fixture', 'clientId': 'id', 'clientSecret': 'fixture-home-secret',
            'region': REGION, 'opsBucket': {'bucketName': 'fixture-ops'},
        }).encode()).decode()
        home = (f'docker run -e CONFIG={config} -e CLOUD_PROVIDER=aws '
                'automq.azurecr.io/automq/automq-byoc-console:8.4.7-aws')
        for platform, console_mode in [('IAAS', 'new'), ('IAAS', 'existing'), ('K8S', 'new'), ('K8S', 'existing')]:
            with self.subTest(platform=platform, console=console_mode), TemporaryDirectory() as temp:
                class MetadataJourneyUI(ManualJourneyUI):
                    def prompt(self, title, current=None, **kwargs):
                        if title == "Optional cluster description":
                            return "Reviewed test cluster"
                        if title == "AWS resource tags (optional)":
                            return "Team=platform"
                        return super().prompt(title, current, **kwargs)
                ui = MetadataJourneyUI(platform, console_mode)
                folder = Path(temp) / 'output'
                wizard = AWSWizard(folder, ui=ui, aws_factory=unexpected, home_reader=unexpected)
                wizard.enable_configuration_modes()
                with patch.dict(os.environ, {'PATH': str(Path(temp) / 'empty-path')}, clear=True), \
                     patch('setup.read_home_command', return_value=home), \
                     patch('final_deployment.finish_deployment', side_effect=unexpected), \
                     patch('subprocess.run', side_effect=unexpected):
                    with patch.object(wizard, 'review', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                        wizard.run(persist=True)
                    self.assertFalse((folder / 'review.json').exists())
                    retry = AWSWizard(folder, ui=ui, aws_factory=unexpected, home_reader=unexpected, resume=True)
                    retry.enable_configuration_modes()
                    with patch.object(ui, 'confirm', wraps=ui.confirm) as confirmed:
                        state = retry.run(persist=True, resume=True)
                    confirmed.assert_called_once()
                    self.assertFalse((folder / '.configuration-resume.private.json').exists())
                self.assertEqual(state['configuration_mode'], 'manual')
                self.assertEqual(state['deploy_type'], platform)
                summary = '\n'.join(ui.messages)
                self.assertNotRegex(summary, r'[\u3400-\u4dbf\u4e00-\u9fff]')
                self.assertIn('Manual deployment handoff', summary)
                self.assertIn('Deployment and verification are not confirmed by this handoff.', summary)
                self.assertIn('Deployment file guide:', summary)
                self.assertIn('--deploy-from', summary)
                if console_mode == 'existing':
                    self.assertIn('At deployment, the wizard submits the Kafka creation request through the existing Console OpenAPI.', summary)
                else:
                    self.assertIn('Choose EC2 for both, or run both on the same EKS cluster.', summary)
                self.assertTrue(ui.manual_confirmations)
                self.assertTrue(all(query.expected.strip()
                                    for item in state['manual_confirmations'].values()
                                    for query in item['commands']))
                self.assertNotIn('Choose how the wizard uses AWS permissions', '\n'.join(ui.messages))
                review = json.loads((folder / 'review.json').read_text())
                self.assertEqual(review['manualVerification']['status'], 'operator-attested')
                handoff = folder / 'terraform-ordinary-handoff'
                manifest = json.loads((handoff / 'manifest.json').read_text())
                self.assertEqual(manifest['input_source'], 'wizard_review')
                self.assertEqual(manifest['reviewed_target'], {'environment_id': state['home']['environmentId']})
                self.assertEqual(manifest['reviewed_metadata'], {'description': state['description'], 'tags': state['tags']})
                self.assertEqual(manifest['reviewed_metadata']['description'], 'Reviewed test cluster')
                self.assertEqual(manifest['reviewed_metadata']['tags'], [{'name': 'Team', 'value': 'platform'}])
                self.assertEqual(manifest['reviewed_security_choices']['authentication_methods'], state['auth'])
                self.assertEqual(manifest['reviewed_security_choices']['transit_encryption_modes'], state['transport'])
                if platform == 'K8S' and console_mode == 'new':
                    from setup import main as setup_main
                    stage = manifest['reviewed_console_stage']
                    self.assertEqual(stage['kube_context'], state['console_eks']['arn'])
                    self.assertIn('Chart.yaml', stage['chart_files'])
                    target = Path(temp) / 'native-console'
                    with patch('builtins.print'):
                        self.assertEqual(setup_main(['--terraform-native-console-package', str(target), '--terraform-input', str(handoff / 'manifest.json')]), 0)
                    native_manifest = json.loads((target / 'manifest.json').read_text())
                    self.assertEqual(native_manifest['owned_resource'], 'helm_release.console')
                    self.assertEqual(native_manifest['required_external_inputs'], ['kubeconfig_path'])
                    self.assertNotIn('fixture-home-secret', (target / 'ordinary.auto.tfvars.json').read_text())
                else:
                    self.assertNotIn('reviewed_console_stage', manifest)

                from setup import main as setup_main
                native = Path(temp) / 'native'
                with patch('builtins.print'):
                    result = setup_main(['--terraform-native-package', str(native), '--terraform-input', str(handoff / 'manifest.json')])
                if manifest['native_unmapped']:
                    self.assertEqual(result, 1)
                    self.assertFalse(native.exists())
                else:
                    self.assertEqual(result, 0)
                    ordinary = json.loads((native / 'ordinary.auto.tfvars.json').read_text())['ordinary']
                    self.assertEqual(ordinary['description'], 'Reviewed test cluster')
                    self.assertEqual(ordinary['tags'], {'Team': 'platform'})

                self.assertIn('terraform-ordinary-handoff/README.md', (folder / 'deployment-files.md').read_text())
                self.assertEqual(manifest['execution_status'], 'not_executable')
                self.assertEqual(manifest['ordinary_request']['ordinary']['name'], state['name'])
                self.assertEqual(manifest['ordinary_request']['ordinary']['node_count'], state['node_count'])
                self.assertEqual(manifest['ordinary_request']['ordinary']['version'], cluster_version(state['home']))
                self.assertNotIn('fixture-home-secret', (handoff / 'manifest.json').read_text())
                if platform == 'IAAS':
                    variables = json.loads((handoff / 'kafka.ordinary.tfvars.json').read_text())
                    self.assertEqual(variables['instance_name'], state['name'])
                    self.assertEqual(variables['broker_instance_type'], state['instance_type'])
                    self.assertEqual(variables['schema_registry_enabled'], state['schema'])
                    if console_mode == 'new':
                        self.assertEqual(manifest['status'], 'partial_ordinary_variables')
                        values = json.loads((handoff / 'console.ordinary.tfvars.json').read_text())
                        self.assertNotIn('name_prefix', values)
                        self.assertEqual(values['console_image'], state['home']['image'])
                else:
                    self.assertEqual(manifest['status'], 'unsupported')
                    self.assertFalse(list(handoff.glob('*.tfvars.json')))

                self.assertIn('VPC', review['manualVerification']['resources'])
                self.assertNotIn('State', state['vpc'])
                self.assertEqual((folder / 'deployment-preparation' / 'preparation-plan.json').is_file(), True)
                script = folder / 'manual-verification' / 'verify-manual-resources.sh'
                subprocess.run(['bash', '-n', script], check=True)
                self.assertNotRegex(script.read_text(), r'[\u3400-\u4dbf\u4e00-\u9fff]')
                self.assertNotIn('fixture-home-secret', script.read_text())
                self.assertNotIn('fixture-home-secret', '\n'.join(ui.messages))
                if platform == 'K8S':
                    self.assertTrue(list(script.parent.glob('*eks*sh')))
                    if console_mode == 'new':
                        self.assertEqual(state['eks'], state['console_eks'])
                else:
                    plan = json.loads((folder / 'deployment-preparation' / 'preparation-plan.json').read_text())
                    self.assertTrue(plan['roles'][0]['create'])
                    self.assertIn('instanceProfile', plan['roles'][0])
                    self.assertEqual(plan['roles'][1]['create'], console_mode == 'new')
                    self.assertEqual('instanceProfile' in plan['roles'][1], console_mode == 'new')

    def test_manual_direct_eks_exports_without_aws_credentials_or_tools(self):
        for wal in ('s3', 'ebs', 'efs', 'fsx'):
            with self.subTest(wal=wal), TemporaryDirectory() as temp:
                self.check_offline_direct_export(temp, wal)
        with TemporaryDirectory() as temp:
            self.check_offline_direct_export(temp, 'fsx', security_source='prepare')

    def check_offline_direct_export(self, temp, wal, security_source='auto'):
        folder = Path(temp) / 'output'
        class Journey(ManualJourneyUI):
            def prompt(self, title, current=None, **kwargs):
                for index, zone in enumerate('abc', 1):
                    inputs = {f'Subnet {index} ID': 'subnet-' + str(index).zfill(17),
                              f'Subnet {index} availability zone name': REGION + zone,
                              f'Subnet {index} availability zone ID': f'use1-az{index}',
                              f'Subnet {index} IPv4 CIDR': f'10.20.{index}.0/24',
                              f'Subnet {index} available IPv4 address count': '200'}
                    if title in inputs:
                        return inputs[title]
                if title == 'Kafka FSx for NetApp ONTAP volume claim':
                    return 'kafka-fsx-wal'
                if title == 'Kafka node security group for EFS':
                    return 'sg-0123456789abcdef0'
                if title == 'Peak Kafka write rate in MiB/s':
                    return '5'
                if title == 'Kafka node instance type' and wal == 'ebs':
                    return 'r6i.large'
                return super().prompt(title, current, **kwargs)

        ui = Journey('K8S', 'software')
        ui.selections['Kafka WAL storage'] = wal
        ui.selections['How should Kafka’s metadata disk be configured?'] = 'manual'
        if wal in ('efs', 'fsx'):
            ui.selections['How many availability zones should the Kafka cluster run in?'] = '3'
        if wal == 'fsx':
            ui.selections['Kafka client security'] = 'SASL_SSL'
            ui.selections['How should Kafka’s client security files be prepared?'] = security_source
        wizard = AWSWizard(folder, ui=ui, aws_factory=unexpected, home_reader=unexpected, organized=True)
        wizard.enable_configuration_modes()

        with patch.dict(os.environ, {'PATH': str(Path(temp) / 'empty-path')}, clear=True), \
             patch.object(ui, 'confirm_dialog', return_value=True), \
             patch('subprocess.run', side_effect=unexpected), \
             patch('socket.create_connection', side_effect=unexpected):
            state = wizard.run(persist=True)

        self.assertEqual(state['configuration_mode'], 'manual')
        self.assertEqual(state['account'], ACCOUNT)
        self.assertEqual(wizard.software_exit, 0)
        self.assertTrue((folder / 'helm' / 'values.json').is_file())
        handoff = folder / 'terraform-ordinary-handoff'
        manifest = json.loads((handoff / 'manifest.json').read_text())
        self.assertEqual(manifest['mode'], 'direct_eks')
        from hashlib import sha256
        self.assertEqual(manifest['reviewed_target']['namespace'], state['namespace'])
        self.assertEqual(manifest['reviewed_target']['kube_context'], state['eks']['arn'])
        self.assertEqual(manifest['reviewed_target']['reviewed_values_sha256'],
                         sha256((folder / 'helm' / 'values.json').read_bytes()).hexdigest())

        self.assertIn('terraform-ordinary-handoff/README.md', (folder / 'README.md').read_text())
        self.assertEqual(manifest['status'], 'unsupported')
        self.assertEqual(manifest['ordinary_request']['wal'], wal)
        if wal in ('efs', 'fsx'):
            from native_terraform_package import render_package
            native = render_package(manifest['ordinary_request'], manifest['reviewed_target'],
                                    manifest['reviewed_storage'])
            values = json.loads((folder / 'helm' / 'values.json').read_text())
            storage = json.loads(native['ordinary.auto.tfvars.json'])['ordinary']['reviewed_storage']
            self.assertEqual(storage['claim_name'], values['extraVolumes'][0]['persistentVolumeClaim']['claimName'])
            self.assertEqual(storage['file_system_count'], state['filesystem']['fileSystemCount'])
            self.assertEqual(storage['throughput_mibps_per_file_system'], state['filesystem']['throughputMiBpsPerFileSystem'])

        self.assertEqual(manifest['ordinary_request']['ordinary']['version'], state['home']['softwareVersion'])
        self.assertIsNone(manifest['ordinary_request']['ordinary']['schema_registry'])
        self.assertFalse(list(handoff.glob('*.tfvars.json')))

        self.assertTrue((folder / 'iam' / 'cluster-permissions.json').is_file())
        self.assertTrue((folder / 'iam' / 'cluster-trust-policy.json').is_file())
        self.assertTrue((folder / 'EKS-RBAC.md').is_file())
        plan = json.loads((folder / 'state' / 'records' / 'software-plan.json').read_text())
        self.assertEqual(plan['wal'], wal)
        if wal == 'ebs':
            values = json.loads((folder / 'helm' / 'values.json').read_text())
            self.assertEqual(len(plan['placement']['zones']), 1)
            self.assertEqual(plan['placement']['instanceType'], 'r6i.large')
            self.assertIn('s3.wal.path=0@block:///dev/wal', values['global']['config'])
            self.assertTrue(values['controller']['persistence']['wal']['enabled'])
            self.assertTrue(values['broker']['persistence']['wal']['enabled'])
            self.assertNotIn('extraVolumes', values)
        if wal == 'fsx':
            self.assertEqual(bool(plan.get('generateTestSecurity')), security_source == 'auto')
            guide = (folder / 'kafka-client-security.md').read_text()
            self.assertIn('test-only option' if security_source == 'auto' else 'create secret generic', guide)
        self.assertTrue(plan['createRole'])
        self.assertTrue(plan['manualChecksPending'])
        self.assertTrue((folder / 'iam' / 'prepare-kafka-identity.sh').is_file())
        self.assertTrue((folder / 'kafka-client-security.md').is_file() if wal == 'fsx'
                        else not (folder / 'kafka-client-security.md').exists())
        self.assertIn('Pending verification', (folder / 'manual-verification' / 'README.md').read_text())
        manual_checks = (folder / 'manual-verification' / 'verify-manual-resources.sh').read_text()
        self.assertIn('get storageclass fixture-metadata-gp3', manual_checks)
        guide = (folder / 'README.md').read_text()
        self.assertIn('--deploy-from', guide)
        summary = '\n'.join(ui.messages)
        self.assertNotRegex(guide + summary, r'[\u3400-\u4dbf\u4e00-\u9fff]')
        self.assertIn('Manual deployment handoff', summary)
        self.assertIn('Deployment and verification are not confirmed by this handoff.', summary)
        self.assertIn(f'Deployment file guide: {folder.resolve() / "README.md"}', summary)
        self.assertIn('Kafka Pods run on worker nodes in the selected EKS cluster.', summary)
        self.assertNotIn('Console deploys Kafka Pods', summary)
        self.assertNotIn('Checking the wizard’s read-only AWS access', summary)

    @staticmethod
    def discovery_response(service, operation):
        from discovery_permissions import _reads
        read = next(r for r in _reads('K8S', 'software', ()) if (r.service, r.operation) == (service, operation))
        return {read.field: {'Value': 'ami-abcd'} if read.scope == 'public-ami' else []}

    def test_automatic_account_is_read_once_without_another_choice(self):
        with TemporaryDirectory() as temp:
            messages = []
            identity = {'Account': ACCOUNT, 'Arn': f'arn:aws:sts::{ACCOUNT}:assumed-role/guide/session'}
            aws = Mock(region=REGION)
            aws.read.side_effect = lambda svc, op, *args: identity if svc == 'sts' else self.discovery_response(svc, op)
            wizard = AWSWizard(Path(temp) / 'output', ui=UI(read=unexpected, show=messages.append))
            wizard.enable_configuration_modes()
            wizard.state.update(configuration_mode='automatic', home={'region': REGION},
                                deploy_type='K8S', console_mode='software')
            wizard.aws = aws
            self.assertFalse(wizard.enabled_step('discovery_account'))
            self.assertTrue(wizard.enabled_step('discovery_preflight'))
            wizard.discovery_preflight()
            self.assertEqual(wizard.state['account'], ACCOUNT)
            calls = [request.args for request in aws.read.call_args_list]
            self.assertEqual(calls[0], ('sts', 'get-caller-identity'))
            self.assertEqual(calls.count(('sts', 'get-caller-identity')), 1)
            self.assertIn(identity['Arn'], '\n'.join(messages))
            self.assertNotIn('12-digit AWS account ID', '\n'.join(messages))

    def test_automatic_account_read_failure_can_retry_or_switch_to_offline(self):
        for action in ('retry', 'manual'):
            with self.subTest(action=action), TemporaryDirectory() as temp:
                answers = iter([action, ACCOUNT] if action == 'manual' else [action])
                messages = []
                wizard = AWSWizard(Path(temp) / 'output', ui=UI(read=lambda _: next(answers), show=messages.append))
                wizard.state.update(configuration_mode='automatic', home={'region': REGION},
                                    deploy_type='K8S', console_mode='software')
                aws = Mock(region=REGION)
                wizard.aws = aws
                identities = iter([
                    AWSReadError('sts', 'get-caller-identity', 'ExpiredToken'),
                    {'Account': ACCOUNT, 'Arn': f'arn:aws:iam::{ACCOUNT}:role/guide'},
                ])

                def read(service, operation, *args):
                    if service != 'sts':
                        return self.discovery_response(service, operation)
                    response = next(identities)
                    if isinstance(response, Exception):
                        raise response
                    return response

                aws.read.side_effect = read
                wizard.discovery_preflight()
                self.assertEqual(wizard.state['account'], ACCOUNT)
                self.assertEqual(wizard.state['configuration_mode'], 'manual' if action == 'manual' else 'automatic')
                calls = [request.args for request in aws.read.call_args_list]
                self.assertEqual(calls.count(('sts', 'get-caller-identity')), 1 if action == 'manual' else 2)
                self.assertIn('Could not verify the AWS identity for discovery', '\n'.join(messages))
                self.assertEqual('12-digit AWS account ID' in '\n'.join(messages), action == 'manual')

    def test_preflight_uses_current_access_and_defers_manual_entry_until_needed(self):
        cases = (
            ('IAAS', 'new', 'AutoMQ Console (control plane) and Kafka (data plane)'),
            ('K8S', 'new', 'AutoMQ Console (control plane) and Kafka (data plane)'),
            ('IAAS', 'existing', 'The existing Console needs permission to create and manage the new Kafka cluster.'),
            ('K8S', 'existing', 'The existing Console needs permission to create and manage the new Kafka cluster.'),
            ('K8S', 'software', 'For Helm deployment on EKS, review the operator’s Kubernetes permissions'),
        )
        for platform, console_mode, expected_scope in cases:
            with self.subTest(platform=platform, console_mode=console_mode), TemporaryDirectory() as temp:
                answers = iter(['current'])
                messages = []
                ui = UI(read=lambda _: next(answers), show=messages.append)
                wizard = AWSWizard(Path(temp) / 'output', ui=ui, aws_factory=lambda region: type('AWS', (), {'region': region})())
                wizard.state.update(configuration_mode='automatic', account=ACCOUNT, home={'region': REGION},
                                    deploy_type=platform, console_mode=console_mode)
                wizard.configure_aws()
                failed = {
                    'identity': {'Account': ACCOUNT, 'Arn': f'arn:aws:iam::{ACCOUNT}:role/guide'},
                    'identity_error': None, 'failed_groups': ['network'],
                    'checks': [{'group': 'network', 'status': 'failed', 'category': 'denied', 'action': 'ec2:DescribeSubnets'}],
                }
                with patch('discovery_permissions.run_discovery_preflight', return_value=failed) as probe:
                    wizard.discovery_preflight()
                self.assertNotIn('manual_groups', wizard.state)
                self.assertEqual(wizard.resource('network', lambda: 'discovered', unexpected), 'discovered')
                self.assertEqual(wizard.resource('eks', lambda: 'discovered', unexpected), 'discovered')
                text = '\n'.join(messages)
                self.assertNotIn('Let the wizard check permissions (recommended)', text)
                self.assertIn('Continue discovery and enter values manually where available', text)
                self.assertIn(expected_scope, text)
                self.assertNotIn('Choose optional discovery permissions', text)
                probe.assert_called_once()
                self.assertTrue((wizard.directory / 'discovery-read-policy.json').is_file())

    def test_automatic_choice_authorizes_just_the_existing_reads_for_each_route(self):
        for platform, mode in [('IAAS', 'new'), ('IAAS', 'existing'), ('K8S', 'new'),
                               ('K8S', 'existing'), ('K8S', 'software')]:
            with self.subTest(mode=mode, platform=platform), TemporaryDirectory() as temp:
                messages = []
                answer = Mock(side_effect=['automatic'])
                wizard = AWSWizard(Path(temp) / 'output', ui=UI(read=answer, show=messages.append))
                wizard.configuration_mode()
                self.assertEqual(wizard.state['configuration_mode'], 'automatic')
                before = '\n'.join(messages)
                self.assertIn('Manual entry only checks input formats.', before)
                self.assertIn('No AWS resources are changed.', before)
                self.assertIn('Review the read-only IAM policy', before)
                wizard.state.update(home={'region': REGION}, deploy_type=platform, console_mode=mode)
                wizard.aws = Mock(region=REGION)
                identity = {'Account': ACCOUNT, 'Arn': f'arn:aws:iam::{ACCOUNT}:role/guide'}
                with patch('discovery_permissions.run_discovery_preflight',
                           return_value={'identity': identity, 'identity_error': None, 'checks': []}) as probe:
                    wizard.discovery_preflight()
                probe.assert_called_once_with(wizard.aws, None, platform, mode, features=set())
                self.assertEqual(wizard.state['account'], ACCOUNT)
                answer.assert_called_once()
                self.assertTrue(wizard._fixed_step)

    def test_preflight_can_switch_to_manual_planning_before_any_aws_checks(self):
        with TemporaryDirectory() as temp:
            answers = iter(['manual', ACCOUNT])
            messages = []
            wizard = AWSWizard(Path(temp) / 'output', ui=UI(read=lambda _: next(answers), show=messages.append))
            wizard.state.update(configuration_mode='automatic', home={'region': REGION},
                                deploy_type='K8S', console_mode='software')
            wizard.checkpoint = Mock()  # Legacy checkpoint without first-step intent
            aws = Mock(region=REGION)
            wizard.aws = aws
            with patch('discovery_permissions.run_discovery_preflight', side_effect=unexpected):
                wizard.discovery_preflight()
            aws.read.assert_not_called()
            self.assertTrue(wizard.manual_enabled('network'))
            self.assertEqual(wizard.state['account'], ACCOUNT)
            self.assertEqual(wizard.state['home']['region'], REGION)
            output = '\n'.join(messages)
            self.assertIn('Start read-only discovery', output)
            self.assertIn('Enter resources manually and export Terraform configuration (no AWS access required)', output)
            self.assertIn('Enter the AWS account where Kafka will run.', output)

    def test_preflight_can_review_the_full_policy_before_any_aws_checks(self):
        with TemporaryDirectory() as temp:
            messages = []
            answers = iter(['i', ACCOUNT, 'json', 'back', 'automatic'])
            identity = {'Account': ACCOUNT, 'Arn': f'arn:aws:iam::{ACCOUNT}:role/guide'}
            with patch('discovery_permissions.run_discovery_preflight',
                       return_value={'identity': identity, 'identity_error': None, 'checks': []}) as probe:
                def answer(_):
                    probe.assert_not_called()
                    return next(answers)

                wizard = AWSWizard(Path(temp) / 'output', ui=UI(read=answer, show=messages.append))
                wizard.state.update(configuration_mode='automatic', home={'region': REGION},
                                    deploy_type='IAAS', console_mode='new')
                wizard.aws = Mock(region=REGION)
                wizard.home_reader = Mock(return_value={'available': True})
                wizard.configuration_mode()
                wizard.discovery_preflight()
                wizard.home_reader.assert_called_once()
                probe.assert_called_once()
            output = '\n'.join(messages)
            summary, _, _ = output.partition('Complete read-only policy JSON')
            self.assertIn('VPC and networking', summary)
            self.assertIn('IAM roles and instance profiles', summary)
            self.assertIn('Route 53 private DNS', summary)
            self.assertIn(f'Requests must target AWS Region {REGION}.', summary)
            policy = (wizard.directory / 'discovery-read-policy.json').read_text().rstrip()
            self.assertIn(policy, messages)
            for statement in json.loads(policy)['Statement']:
                for action in statement['Action']:
                    self.assertIn(action, summary)

    def test_preflight_can_review_policy_and_retry_after_failed_reads(self):
        with TemporaryDirectory() as temp:
            answers = iter(['i', 'back', 'retry'])
            messages = []
            wizard = AWSWizard(Path(temp) / 'output', ui=UI(read=lambda _: next(answers), show=messages.append))
            wizard.state.update(configuration_mode='automatic', account=ACCOUNT, home={'region': REGION},
                                deploy_type='K8S', console_mode='new')
            wizard.aws = Mock(region=REGION)
            passed = {'identity': {'Account': ACCOUNT, 'Arn': f'arn:aws:iam::{ACCOUNT}:role/guide'},
                      'identity_error': None, 'checks': []}
            denied = {**passed, 'checks': [{'status': 'failed', 'category': 'denied', 'action': 'ec2:DescribeVpcs'}]}
            with patch('discovery_permissions.run_discovery_preflight', side_effect=[denied, passed]) as probe:
                wizard.discovery_preflight()
            self.assertEqual(probe.call_count, 2)
            output = '\n'.join(messages)
            self.assertIn('discovery-read-policy.json', output)
            self.assertIn('route53:ListHostedZonesByVPC', output)
            self.assertIn('Read-only checks passed', output)

    def test_mismatched_account_only_checks_identity_and_back_never_approves(self):
        for language in ('en', 'zh-CN'):
            with TemporaryDirectory() as temp, use_language(language):
                lines = []
                aws = Mock(region=REGION)
                aws.read.return_value = {'Account': '210987654321', 'Arn': 'arn:aws:iam::210987654321:role/other'}
                wizard = AWSWizard(Path(temp) / 'output', ui=UI(read=lambda _: 'b', show=lines.append))
                wizard.state.update(configuration_mode='automatic', discovery_intent='automatic', account=ACCOUNT,
                                    home={'region': REGION}, deploy_type='IAAS', console_mode='new')
                wizard.aws = aws
                with self.assertRaises(Back):
                    wizard.discovery_preflight()
                self.assertEqual(wizard.state['account'], ACCOUNT)
                self.assertEqual(wizard.state['configuration_mode'], 'automatic')
                aws.read.assert_called_once_with('sts', 'get-caller-identity')
                self.assertFalse((wizard.directory / 'discovery-read-policy.json').exists())
                self.assertIn(tr('The AWS CLI is using account {0}, but this deployment targets account {1}.',
                                 '210987654321', ACCOUNT), '\n'.join(lines))

    def test_non_permission_failures_never_offer_partial_discovery(self):
        for code in ('ExpiredToken', 'EndpointConnectionError', 'UnexpectedResponse'):
            with self.subTest(code=code), TemporaryDirectory() as temp:
                messages = []
                answers = Mock(side_effect=['manual'])
                wizard = AWSWizard(Path(temp) / 'output', ui=UI(read=answers, show=messages.append))
                wizard.state.update(configuration_mode='automatic', home={'region': REGION},
                                    deploy_type='K8S', console_mode='software')
                wizard.snapshots = [dict(wizard.state)]
                error = AWSReadError('ec2', 'describe-vpcs', code)
                wizard.aws = Mock(region=REGION)
                def read(service, *args):
                    if service == 'sts':
                        return {'Account': ACCOUNT, 'Arn': f'arn:aws:iam::{ACCOUNT}:role/guide'}
                    raise error

                wizard.aws.read.side_effect = read
                wizard.discovery_preflight()
                output = '\n'.join(messages)
                self.assertIn(error.message, output)
                self.assertIn(error.recovery[0], output)
                self.assertNotIn('Continue discovery', output)
                self.assertNotIn('View and save', output)
                self.assertNotIn('Read-only checks passed', output)
                answers.assert_called_once()
                self.assertEqual(wizard.state['account'], ACCOUNT)
                self.assertEqual(wizard.snapshots[0]['configuration_mode'], 'manual')

    def test_explicit_manual_action_preserves_other_groups(self):
        def switch():
            raise ManualEntry()

        with TemporaryDirectory() as temp:
            wizard = AWSWizard(Path(temp) / 'output', ui=UI(show=lambda _: None))
            wizard.state['configuration_mode'] = 'automatic'
            self.assertEqual(wizard.resource('eks', switch, lambda: 'manual'), 'manual')
            self.assertTrue(wizard.manual_enabled('eks'))
            self.assertFalse(wizard.manual_enabled('network'))
