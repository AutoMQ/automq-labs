"""Exercise the configuration-mode entry point and exports without cloud access."""
import base64
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from core import AWSReadError, Back, ManualEntry
from flows import AWSWizard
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
            'Which Console will manage your cluster?': console_mode,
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

    def confirm(self, text, *, details=None, accept=None, decline=None):
        if accept:
            self.manual_confirmations.append(accept)

    def secret(self, title):
        return 'fixture-password-long'


class ConfigurationModeTests(unittest.TestCase):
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
                ui = ManualJourneyUI(platform, console_mode)
                folder = Path(temp) / 'output'
                wizard = AWSWizard(folder, ui=ui, aws_factory=unexpected, home_reader=unexpected)
                wizard.enable_configuration_modes()
                with patch('setup.read_home_command', return_value=home), \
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
                self.assertTrue(ui.manual_confirmations)
                self.assertTrue(all(query.expected.strip()
                                    for item in state['manual_confirmations'].values()
                                    for query in item['commands']))
                self.assertNotIn('Verify read-only AWS access', '\n'.join(ui.messages))
                review = json.loads((folder / 'review.json').read_text())
                self.assertEqual(review['manualVerification']['status'], 'operator-attested')
                self.assertIn('VPC', review['manualVerification']['resources'])
                self.assertNotIn('State', state['vpc'])
                self.assertEqual((folder / 'deployment-preparation' / 'preparation-plan.json').is_file(), True)
                script = folder / 'manual-verification' / 'verify-manual-resources.sh'
                subprocess.run(['bash', '-n', script], check=True)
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

    def test_automatic_account_uses_current_sts_identity_without_prompting(self):
        with TemporaryDirectory() as temp:
            messages = []
            wizard = AWSWizard(Path(temp) / 'output', ui=UI(read=unexpected, show=messages.append))
            identity = {'Account': ACCOUNT, 'Arn': f'arn:aws:sts::{ACCOUNT}:assumed-role/guide/session'}
            wizard.state.update(configuration_mode='automatic', home={'region': REGION})
            wizard.aws = Mock(region=REGION)
            wizard.aws.read.return_value = identity
            wizard.discovery_account()
            self.assertEqual(wizard.state['account'], ACCOUNT)
            wizard.aws.read.assert_called_once_with('sts', 'get-caller-identity')
            self.assertIn(identity['Arn'], '\n'.join(messages))
            self.assertNotIn('12-digit AWS account ID', '\n'.join(messages))

    def test_automatic_account_read_failure_can_retry_or_switch_to_offline(self):
        for action in ('retry', 'manual'):
            with self.subTest(action=action), TemporaryDirectory() as temp:
                answers = iter([action, ACCOUNT] if action == 'manual' else [action])
                messages = []
                wizard = AWSWizard(Path(temp) / 'output', ui=UI(read=lambda _: next(answers), show=messages.append))
                wizard.state.update(configuration_mode='automatic', home={'region': REGION})
                aws = Mock(region=REGION)
                wizard.aws = aws
                aws.read.side_effect = [
                    AWSReadError('sts', 'get-caller-identity', 'ExpiredToken'),
                    {'Account': ACCOUNT, 'Arn': f'arn:aws:iam::{ACCOUNT}:role/guide'},
                ]
                wizard.discovery_account()
                self.assertEqual(wizard.state['account'], ACCOUNT)
                self.assertEqual(wizard.state['configuration_mode'], 'manual' if action == 'manual' else 'automatic')
                self.assertEqual(aws.read.call_count, 1 if action == 'manual' else 2)
                self.assertIn('Could not identify the target AWS account', '\n'.join(messages))
                self.assertEqual('12-digit AWS account ID' in '\n'.join(messages), action == 'manual')

    def test_preflight_uses_current_access_and_defers_manual_entry_until_needed(self):
        with TemporaryDirectory() as temp:
            answers = iter(['current'])
            messages = []
            ui = UI(read=lambda _: next(answers), show=messages.append)
            wizard = AWSWizard(Path(temp) / 'output', ui=ui, aws_factory=lambda region: type('AWS', (), {'region': region})())
            wizard.state.update(configuration_mode='automatic', account=ACCOUNT, home={'region': REGION},
                                deploy_type='K8S', console_mode='new')
            wizard.configure_aws()
            failed = {
                'identity': {'Account': ACCOUNT, 'Arn': f'arn:aws:iam::{ACCOUNT}:role/guide'},
                'identity_error': None, 'failed_groups': ['network'],
                'checks': [{'group': 'network', 'status': 'failed', 'action': 'ec2:DescribeVpcs'}],
            }
            with patch('discovery_permissions.run_discovery_preflight', return_value=failed) as probe:
                wizard.discovery_preflight()
            self.assertNotIn('manual_groups', wizard.state)
            self.assertEqual(wizard.resource('network', lambda: 'discovered', unexpected), 'discovered')
            self.assertEqual(wizard.resource('eks', lambda: 'discovered', unexpected), 'discovered')
            text = '\n'.join(messages)
            self.assertIn('Check the current identity’s read-only permissions', text)
            self.assertIn('Continue with current permissions and enter values manually if needed', text)
            self.assertIn('AutoMQ Console (control plane) and Kafka (data plane)', text)
            self.assertNotIn('Choose optional discovery permissions', text)
            probe.assert_called_once()
            self.assertTrue((wizard.directory / 'discovery-read-policy.json').is_file())

    def test_preflight_can_review_the_full_policy_before_any_aws_checks(self):
        with TemporaryDirectory() as temp:
            messages = []
            answers = iter(['policy', 'json', 'back', 'current'])
            with patch('discovery_permissions.run_discovery_preflight',
                       return_value={'identity_error': None, 'checks': []}) as probe:
                def answer(_):
                    probe.assert_not_called()
                    return next(answers)

                wizard = AWSWizard(Path(temp) / 'output', ui=UI(read=answer, show=messages.append))
                wizard.state.update(configuration_mode='automatic', account=ACCOUNT, home={'region': REGION},
                                    deploy_type='IAAS', console_mode='new')
                wizard.aws = Mock(region=REGION)
                wizard.discovery_preflight()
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
            answers = iter(['prepare', 'policy', 'back', 'retry'])
            messages = []
            wizard = AWSWizard(Path(temp) / 'output', ui=UI(read=lambda _: next(answers), show=messages.append))
            wizard.state.update(configuration_mode='automatic', account=ACCOUNT, home={'region': REGION},
                                deploy_type='K8S', console_mode='new')
            wizard.aws = Mock(region=REGION)
            passed = {'identity': {'Account': ACCOUNT}, 'identity_error': None, 'checks': []}
            denied = {**passed, 'checks': [{'status': 'failed', 'action': 'ec2:DescribeVpcs'}]}
            with patch('discovery_permissions.run_discovery_preflight', side_effect=[denied, passed]) as probe:
                wizard.discovery_preflight()
            self.assertEqual(probe.call_count, 2)
            output = '\n'.join(messages)
            self.assertIn('discovery-read-policy.json', output)
            self.assertIn('route53:ListHostedZonesByVPC', output)
            self.assertIn('Read-only checks passed', output)

    def test_explicit_manual_action_preserves_other_groups(self):
        def switch():
            raise ManualEntry()

        with TemporaryDirectory() as temp:
            wizard = AWSWizard(Path(temp) / 'output', ui=UI(show=lambda _: None))
            wizard.state['configuration_mode'] = 'automatic'
            self.assertEqual(wizard.resource('eks', switch, lambda: 'manual'), 'manual')
            self.assertTrue(wizard.manual_enabled('eks'))
            self.assertFalse(wizard.manual_enabled('network'))
