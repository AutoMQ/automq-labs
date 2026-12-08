"""Exercise manual AWS resource forms without any AWS credentials or API calls."""

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from core import Back
from deployment_preparation import PreparationError
from flows import AWSWizard
from setup import UI
from test_setup import fixture


class ManualResourceTests(unittest.TestCase):
    def wizard(self, *answers):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        recorded = []
        entries = iter(answers)
        wizard = AWSWizard(Path(temp.name) / 'bundle', UI(lambda _: next(entries), recorded.append))
        wizard.state.update(fixture(), configuration_mode='manual')
        wizard.state['home']['clusterVersion'] = '8.4.13'
        wizard.configure_aws()
        self.addCleanup(lambda: self.assertIsNone(next(entries, None)))
        return wizard, recorded

    def test_subnet_format_retry_and_explicit_confirmation(self):
        wizard, messages = self.wizard(
            'subnet-xyz', ' subnet-0123456789abcdef0 ', 'us-east-1a', 'use1-az1', '10.0.1.0/24', '42',
            '', 'yes',
        )
        wizard.state['az_count'] = 1
        wizard.network()
        subnet = wizard.state['subnet']
        self.assertEqual(subnet['SubnetId'], 'subnet-0123456789abcdef0')
        self.assertEqual(subnet['AvailabilityZoneId'], 'use1-az1')
        self.assertEqual(subnet['AvailableIpAddressCount'], 42)
        self.assertEqual(wizard.state['network']['dns'], 'user confirmed')
        record = wizard.state['manual_confirmations']['Kafka node subnets']
        self.assertIn('describe-subnets', record['commands'][0].command)
        self.assertIn('describe-route-tables', record['commands'][1].command)
        self.assertIn('describe-network-acls', record['commands'][2].command)
        text = '\n'.join(messages)
        self.assertIn('Could not accept Subnet 1 ID', text)
        self.assertIn('Explicit confirmation is required', text)
        self.assertIn('AvailableIpAddressCount', record['commands'][0].expected)
        self.assertIn('Main set to true', record['commands'][1].expected)
        self.assertIn('RuleAction allow', record['commands'][2].expected)
        for command in record['commands']:
            self.assertIn(command.expected + '\n' + command.command, text)
        self.assertLess(text.index('In Amazon VPC → Subnets, switch to'), text.index('\nSubnet 1 ID\n'))
        self.assertIn('describe-subnets --region us-east-1 --no-cli-pager --filters Name=vpc-id', text)

    def test_manual_eks_subnet_checks_nat_before_accepting_the_selection(self):
        wizard, _ = self.wizard('subnet-0123456789abcdef0', 'us-east-1a', 'use1-az1', '10.0.1.0/24', '42', 'yes')
        wizard.state.update(az_count=1, deploy_type='K8S')
        with patch.object(wizard.aws, 'read', side_effect=AssertionError('Manual setup called AWS')):
            wizard.network()
        commands = wizard.state['manual_confirmations']['Kafka node subnets']['commands']
        self.assertIn('active 0.0.0.0/0 route with a NatGatewayId', commands[1].expected)
        self.assertIn('describe-nat-gateways', commands[-1].command)
        self.assertIn('ConnectivityType public', commands[-1].expected)

    def test_manual_eks_selection_attests_execution_api_connectivity_and_read_access(self):
        arn = 'arn:aws:eks:us-east-1:123456789012:cluster/customer-eks'
        wizard, messages = self.wizard(arn, '', 'yes')
        with patch.object(wizard.aws, 'read', side_effect=AssertionError('Manual setup called AWS')), patch(
                'subprocess.run', side_effect=AssertionError('Manual setup ran a command')):
            wizard.eks_target()
        self.assertEqual(wizard.state['eks'], {'name': 'customer-eks', 'arn': arn})
        record = wizard.state['manual_confirmations']['Existing EKS cluster']
        commands = record['commands']
        self.assertEqual(len(commands), 3)
        self.assertIn('PublicCidrs:resourcesVpcConfig.publicAccessCidrs', commands[0].command)
        self.assertIn('get --raw=/version', commands[1].command)
        self.assertIn('gitVersion', commands[1].expected)
        self.assertIn('--kubeconfig "$automq_check_dir/kubeconfig"', commands[1].command)
        for resource in ('nodes', 'daemonsets.apps', 'deployments.apps', 'csidrivers.storage.k8s.io'):
            self.assertIn('auth can-i list ' + resource, commands[2].command)
        self.assertIn('all four permission checks must return yes', commands[2].expected)
        self.assertNotIn('list pods', commands[2].command)
        self.assertIn('--kubeconfig "$automq_eks_check_dir/kubeconfig"', commands[2].command)
        self.assertIn('mktemp -d', commands[2].command)
        for command in commands:
            subprocess.run(['bash', '-n'], input=command.command, text=True, check=True)
        output = '\n'.join(messages)
        self.assertIn('actual execution machine', output)
        self.assertIn('proxy exit', output)
        self.assertIn('required /32 address', output)
        self.assertIn('private network access', output)
        self.assertIn('Explicit confirmation is required', output)

    def test_manual_new_console_also_attests_cross_namespace_pod_read_access(self):
        arn = 'arn:aws:eks:us-east-1:123456789012:cluster/customer-eks'
        wizard, _ = self.wizard(arn, 'yes')
        wizard.state['console_mode'] = 'new'
        with patch.object(wizard.aws, 'read', side_effect=AssertionError('Manual setup called AWS')), patch(
                'subprocess.run', side_effect=AssertionError('Manual setup ran a command')):
            wizard.eks_target()
        record = wizard.state['manual_confirmations']['Existing EKS cluster']
        permissions = record['commands'][2]
        self.assertIn('auth can-i list pods --all-namespaces', permissions.command)
        self.assertEqual(permissions.command.count('auth can-i'), 5)
        self.assertIn('all five permission checks must return yes', permissions.expected)
        self.assertIn('list Pods across all namespaces', '\n'.join(record['requirements']))
        subprocess.run(['bash', '-n'], input=permissions.command, text=True, check=True)

    def test_existing_data_bucket_must_differ_from_ops_bucket(self):
        wizard, _ = self.wizard('existing', 'automq-ops-test', 'kafka-data-example', 'yes')
        wizard.data_bucket()
        self.assertEqual(wizard.state['data_bucket'], 'kafka-data-example')
        record = wizard.state['manual_confirmations']['Data Bucket']
        self.assertTrue(all('--bucket kafka-data-example' in item.command for item in record['commands']))
        self.assertIn('LocationConstraint', record['commands'][0].expected)
        self.assertIn('NoSuchTagSet', record['commands'][1].expected)
        self.assertIn('NoSuchLifecycleConfiguration', record['commands'][2].expected)

    def test_manual_ec2_instance_picker_checks_the_selected_architecture(self):
        wizard, messages = self.wizard('c6g.4xlarge', 'c6g.2xlarge', 'yes')
        wizard.state.update(sizing_mode='quick', wal='EBSWAL', az_count=1,
                            subnets=[{'AvailabilityZone': 'us-east-1a', 'AvailableIpAddressCount': 12}])
        wizard.instance_type()
        self.assertEqual(wizard.state['instance_type'], 'c6g.2xlarge')
        self.assertEqual(wizard.state['node_count'], 3)
        text = '\n'.join(messages)
        self.assertIn('3 nodes × r6i.large · 2 vCPU, 16 GiB per node · x86_64 · Recommended', text)
        self.assertIn('3 nodes × c6g.2xlarge · 8 vCPU, 16 GiB per node · arm64', text)
        no_match = next(line for line in messages if line.startswith('No matching instance type.'))
        self.assertIn('c6g.2xlarge', no_match)
        self.assertNotIn('c6g.4xlarge', no_match)
        offerings, images = wizard.state['manual_confirmations']['Kafka node instance type']['commands']
        self.assertIn('Name=instance-type,Values=c6g.2xlarge', offerings.command)
        self.assertIn('Name=location,Values=us-east-1a', offerings.command)
        self.assertIn('-arm64', images.command)

    def test_manual_instance_picker_shows_catalog_when_no_plan_fits(self):
        wizard, messages = self.wizard()
        wizard.state.update(sizing_mode='quick', wal='EBSWAL', az_count=1,
                            subnets=[{'AvailabilityZone': 'us-east-1a', 'AvailableIpAddressCount': 2}])
        with self.assertRaises(Back):
            wizard.instance_type()
        catalog_hint = next(line for line in messages if line.startswith('Instance types in the wizard catalog for EBS WAL'))
        self.assertIn('r6in.large', catalog_hint)
        self.assertNotIn('m7g.4xlarge', catalog_hint)
        output = '\n'.join(messages)
        self.assertIn('No Kafka capacity option fits', output)
        self.assertIn('free IPv4 addresses for at most 2 Kafka nodes', output)

    def test_public_dns_uses_prepared_values_without_auto_mq_cloud(self):
        wizard, _ = self.wizard('/hostedzone/ZENV123', 'arn:aws:iam::999999999999:role/env/public-dns', 'yes')
        wizard.state['dns_mode'] = 'public'
        with patch('home.prepare_public_dns') as prepare:
            wizard.dns()
        prepare.assert_not_called()
        self.assertEqual(wizard.state['zone']['Id'], 'ZENV123')
        self.assertEqual(wizard.state['public_dns']['crossAccountRole'],
                         'arn:aws:iam::999999999999:role/env/public-dns')
        record = wizard.state['manual_confirmations']['Kafka public DNS']
        self.assertIn('get-role', record['commands'][1].command)
        self.assertIn('PrivateZone must be false', record['commands'][0].expected)
        self.assertIn('Role.Arn', record['commands'][1].expected)

    def test_private_dns_explains_lookup_before_prompt_and_during_retry(self):
        wizard, messages = self.wizard('kafka.example.internal', '/hostedzone/ZFIXTURE',
                                       'kafka.example.internal', 'yes')
        wizard.state['dns_mode'] = 'private'
        wizard.dns()
        self.assertEqual(wizard.state['zone'], {'Id': 'ZFIXTURE', 'Name': 'kafka.example.internal.'})
        output = '\n'.join(messages)
        lookup = next(line for line in messages if line.startswith('aws route53 list-hosted-zones-by-vpc'))
        first_prompt = output.index('\nRoute 53 private hosted zone ID\n')
        self.assertLess(output.index(lookup), first_prompt)
        self.assertIn('--vpc-id ' + wizard.state['vpc']['VpcId'], lookup)
        self.assertIn('--vpc-region us-east-1', lookup)
        retry = output[output.index('Could not accept Route 53 private hosted zone ID'):]
        self.assertIn('Hosted zone ID and Domain name from the same zone', retry)
        self.assertIn(lookup, retry)

    def test_manual_console_image_supplies_root_device_mapping(self):
        wizard, _ = self.wizard('1', 'existing-key', 'ami-0123456789abcdef0', '', 'yes')
        wizard.state['console_subnet'] = {'AvailabilityZone': 'us-east-1a'}
        wizard.console_key()
        self.assertEqual(wizard.state['console_ami'],
                         {'ImageId': 'ami-0123456789abcdef0', 'RootDeviceName': '/dev/xvda'})
        self.assertEqual(wizard.state['console_key_pair'], {'KeyName': 'existing-key'})
        commands = wizard.state['manual_confirmations']['Console SSH key pair']['commands']
        self.assertEqual(len(commands), 4)
        self.assertIn('Name=location,Values=us-east-1a', commands[-1].command)
        self.assertIn('Parameter.Value', commands[1].expected)
        self.assertIn('RootDeviceName', commands[2].expected)

    def test_manual_new_console_reuses_confirmed_kafka_subnet_by_default(self):
        wizard, messages = self.wizard('')
        wizard.state.update(console_mode='new', node_count=3)
        kafka = dict(wizard.state['subnet'], VpcId=wizard.state['vpc']['VpcId'], AvailableIpAddressCount=4)
        wizard.state['subnets'] = [kafka]
        with patch.object(wizard.aws, 'read', side_effect=AssertionError('Manual setup called AWS')):
            wizard.console_subnet()
        self.assertEqual(wizard.state['console_subnet'], kafka)
        self.assertIn(kafka['SubnetId'], '\n'.join(messages))
        self.assertIn('Reuse the suggested Kafka subnet', '\n'.join(messages))

    def test_new_console_reselects_a_subnet_with_enough_free_addresses(self):
        wizard, messages = self.wizard()
        wizard.state.update(console_mode='new', node_count=3)
        kafka = dict(wizard.state['subnet'], VpcId=wizard.state['vpc']['VpcId'], AvailableIpAddressCount=3)
        dedicated = dict(kafka, SubnetId='subnet-console')
        wizard.state['subnets'] = [kafka]
        with patch.object(wizard, 'subnets', side_effect=[[kafka], [dedicated]]) as choose:
            wizard.console_subnet()
        self.assertEqual(choose.call_count, 2)
        self.assertEqual(wizard.state['console_subnet'], dedicated)
        self.assertIn('at least 4', '\n'.join(messages))

    def test_manual_console_can_plan_a_new_key_without_aws_credentials(self):
        wizard, messages = self.wizard('2', 'ami-0123456789abcdef0', '', 'yes')
        wizard.state['console_subnet'] = {'AvailabilityZone': 'us-east-1a'}
        with patch.object(wizard.aws, 'read', side_effect=AssertionError('Manual setup called AWS')):
            wizard.console_key()
        key = wizard.state['console_key_pair']
        self.assertTrue(key['CreateAtInstall'])
        self.assertRegex(key['KeyName'], r'^automq-console-[a-f0-9]{16}$')
        self.assertFalse((wizard.directory / '.console-ssh-key').exists())
        self.assertIn('ec2:ImportKeyPair', '\n'.join(messages))
        commands = wizard.state['manual_confirmations']['Console SSH key pair']['commands']
        self.assertFalse(any('describe-key-pairs' in command.command for command in commands))

    def test_manual_console_can_plan_a_security_group_without_aws_credentials(self):
        wizard, messages = self.wizard('2')
        wizard.state['console_source'] = '10.20.0.0/24'
        with patch.object(wizard.aws, 'read', side_effect=AssertionError('Manual setup called AWS')):
            wizard.console_sg()
        plan = wizard.state['console_security_group']
        self.assertTrue(plan['CreateAtInstall'])
        self.assertEqual(plan['SourceCidr'], '10.20.0.0/24')
        self.assertNotIn('GroupId', plan)
        self.assertIn('ec2:AuthorizeSecurityGroupIngress', '\n'.join(messages))

    def test_public_console_access_uses_a_single_source_and_dedicated_resources(self):
        wizard, messages = self.wizard('public-ssh', '0.0.0.0/0', '8.8.4.4', 'yes', 'private')
        wizard.state.update(console_mode='new', console_deploy='IAAS',
                            console_security_group={'GroupId': 'sg-0123456789abcdef0'},
                            console_key_pair={'KeyName': 'existing'},
                            console_subnet=wizard.state['subnet'])
        subnet = dict(wizard.state['subnet'], SubnetId='subnet-public')
        with (patch('eks_endpoint_access.current_public_ipv4', side_effect=PreparationError('lookup unavailable')),
              patch.object(wizard, 'manual_subnets', return_value=[subnet]),
              patch.object(wizard, 'manual_console_public_subnet') as verify):
            wizard.console_web()
        verify.assert_called_once_with(subnet)
        self.assertEqual(wizard.state['console_web_access'], {'mode': 'public-ssh', 'sourceCidr': '8.8.4.4/32'})
        self.assertEqual(wizard.state['console_subnet'], subnet)
        self.assertTrue(wizard.state['console_security_group']['PublicSSH'])
        self.assertNotIn('console_config', wizard.state)
        self.assertTrue(wizard.state['console_key_pair']['CreateAtInstall'])
        self.assertIn('The wizard could not detect', '\n'.join(messages))
        self.assertIn('Enter one public IPv4 address', '\n'.join(messages))
        wizard.console_web()
        self.assertEqual(wizard.state['console_web_access'], {'mode': 'private'})
        self.assertEqual(wizard.state['console_subnet'], wizard.state['subnet'])
        self.assertEqual(wizard.state['console_key_pair']['KeyName'], 'existing')
        self.assertEqual(wizard.state['console_security_group'], {'GroupId': 'sg-0123456789abcdef0'})
        self.assertNotIn('console_config', wizard.state)

    def test_public_console_https_uses_the_reviewed_hostname_and_removes_tls_when_switching_modes(self):
        wizard, messages = self.wizard('public-https', 'Console.Example.com.', 'yes', 'private')
        wizard.state.update(console_mode='new', console_deploy='IAAS',
                            console_security_group={'GroupId': 'sg-0123456789abcdef0'},
                            console_key_pair={'KeyName': 'existing'},
                            console_subnet=wizard.state['subnet'])
        subnet = dict(wizard.state['subnet'], SubnetId='subnet-public')
        with (patch('eks_endpoint_access.current_public_ipv4', return_value='8.8.4.4'),
              patch('certificates.validate_console_certificate') as verify_tls,
              patch.object(wizard, 'file', side_effect=[(None, 'chain'), (None, 'private key')]),
              patch.object(wizard, 'manual_subnets', return_value=[subnet]),
              patch.object(wizard, 'manual_console_public_subnet') as verify_subnet):
            wizard.console_web()
        verify_tls.assert_called_once_with('chain', 'private key', 'console.example.com')
        verify_subnet.assert_called_once_with(subnet)
        self.assertEqual(wizard.state['console_web_access'],
                         {'mode': 'public-https', 'origin': 'https://console.example.com', 'sourceCidr': '8.8.4.4/32'})
        self.assertTrue(wizard.state['console_security_group']['PublicHTTPS'])
        self.assertEqual(wizard.state['console_https_tls']['key'], 'private key')
        self.assertIn('Open Console at https://console.example.com', '\n'.join(messages))
        wizard.console_web()
        self.assertEqual(wizard.state['console_web_access'], {'mode': 'private'})
        self.assertNotIn('console_https_tls', wizard.state)

    def test_public_http_plans_direct_access_without_requesting_tls_files(self):
        wizard, messages = self.wizard('public-http', 'yes')
        subnet = dict(wizard.state['subnet'], SubnetId='subnet-public')
        wizard.state.update(console_mode='new', console_deploy='IAAS', console_subnet=subnet,
                            console_security_group={'GroupId': 'sg-0123456789abcdef0'},
                            console_key_pair={'KeyName': 'existing'})
        with (patch('eks_endpoint_access.current_public_ipv4', return_value='8.8.4.4'),
              patch.object(wizard, 'manual_subnets', return_value=[subnet]),
              patch.object(wizard, 'manual_console_public_subnet'),
              patch.object(wizard, 'file') as read_file):
            wizard.console_web()
        read_file.assert_not_called()
        self.assertEqual(wizard.state['console_web_access'], {'mode': 'public-http', 'sourceCidr': '8.8.4.4/32'})
        self.assertTrue(wizard.state['console_security_group']['PublicHTTP'])
        self.assertIn('without TLS encryption', '\n'.join(messages))

    def test_public_console_detects_ipv4_and_only_prompts_to_override_on_request(self):
        for replacement in (None, '8.8.8.8'):
            with self.subTest(replacement=replacement):
                answers = ('e', replacement, 'yes') if replacement else ('yes',)
                wizard, messages = self.wizard(*answers)
                wizard.state.update(console_mode='new', console_deploy='IAAS',
                                    console_security_group={'GroupId': 'sg-0123456789abcdef0'},
                                    console_key_pair={'KeyName': 'existing'},
                                    console_subnet=wizard.state['subnet'])
                with (patch('eks_endpoint_access.current_public_ipv4', return_value='8.8.4.4') as detect,
                      patch.object(wizard, 'manual_subnets', return_value=[wizard.state['subnet']]),
                      patch.object(wizard, 'manual_console_public_subnet')):
                    access = wizard.public_console_access({})
                detect.assert_called_once_with()
                self.assertEqual(access['sourceCidr'], f'{replacement or "8.8.4.4"}/32')
                transcript = '\n'.join(messages)
                self.assertIn('Detected public IPv4 8.8.4.4', transcript)
                self.assertEqual('https://checkip.amazonaws.com' in transcript, bool(replacement))

    def test_manual_console_ingress_keeps_arn_and_cidr_policy_local(self):
        arn = 'arn:aws:acm:us-east-1:123456789012:certificate/01234567-89ab-cdef-0123-456789abcdef'
        wizard, _ = self.wizard('console.example.com', arn, '10.20.1.0/24,10.20.0.0/24', 'yes')
        wizard.state['console_eks'] = {'arn': 'arn:aws:eks:us-east-1:123456789012:cluster/demo'}
        result = wizard.manual_console_ingress({})
        self.assertEqual(result['origin'], 'https://console.example.com')
        self.assertEqual(result['sources'], '10.20.0.0/23')
        commands = wizard.state['manual_confirmations']['Private HTTPS entry for Console']['commands']
        self.assertIn(arn, commands[0].command)
        self.assertIn('Certificate.Status must be ISSUED', commands[0].expected)
        self.assertIn('console.example.com or *.example.com', commands[0].expected)

    def test_existing_console_https_source_appears_before_entry_and_retry(self):
        wizard, messages = self.wizard('url', 'http://console.example.com', 'https://console.example.com')
        wizard.state['console_mode'] = 'existing'
        wizard.console_web()
        self.assertEqual(wizard.state['console_web_access']['origin'], 'https://console.example.com')
        text = '\n'.join(messages)
        source = 'Use the fixed HTTPS address provided by the team that hosts Console.'
        self.assertLess(text.index(source), text.index('Console HTTPS address, for example'))
        self.assertIn(source, text[text.index('Could not accept Console HTTPS address'):])

    def test_manual_amp_uses_verified_workspace_without_lookup(self):
        arn = 'arn:aws:aps:us-east-1:123456789012:workspace/ws-01234567-89ab-cdef-0123-456789abcdef'
        endpoint = 'https://aps-workspaces.us-east-1.amazonaws.com/workspaces/' + arn.rsplit('/', 1)[1]
        wizard, _ = self.wizard(arn, endpoint, 'yes', '')
        wizard.state['metrics_auth'] = 'sigv4'
        wizard.metrics_target()
        self.assertEqual(wizard.state['metrics']['prometheusArn'], arn)
        self.assertEqual(wizard.state['metrics']['endPoint'], endpoint + '/api/v1/remote_write')
        record = wizard.state['manual_confirmations']['AMP Workspace']
        self.assertIn('--workspace-id ' + arn.rsplit('/', 1)[1], record['commands'][0].command)
        self.assertIn('status.statusCode must be ACTIVE', record['commands'][0].expected)
