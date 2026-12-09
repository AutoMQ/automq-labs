from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import Back, SetupError
from endpoints import egress_impact, inspect_endpoints, inspect_required_network, s3_command, unrestricted_s3_policy
from setup import UI, Wizard


class FakeAWS:
    region = 'us-east-1'

    def __init__(self, endpoints=()):
        self.endpoints = list(endpoints)
        self.tables = [
            {'RouteTableId': 'rtb-main', 'Associations': [{'Main': True}]},
            {'RouteTableId': 'rtb-explicit', 'Associations': [{'SubnetId': 'subnet-a'}]}]

    def read(self, service, operation, *args, timeout=None):
        assert service == 'ec2'
        if operation == 'describe-subnets':
            assert args == ('--subnet-ids', 'subnet-b')
            return {'Subnets': [{'SubnetId': 'subnet-b', 'VpcId': 'vpc-test',
                                 'AvailabilityZone': 'us-east-1a', 'CidrBlock': '10.0.1.0/24'}]}
        if operation == 'describe-security-groups':
            assert args == ('--group-ids', 'sg-ec2')
            return {'SecurityGroups': [{'GroupId': 'sg-ec2', 'IpPermissions': [
                {'IpProtocol': 'tcp', 'FromPort': 443, 'ToPort': 443, 'IpRanges': [{'CidrIp': '10.0.1.0/24'}]},
            ]}]}
        if operation == 'describe-nat-gateways':
            assert args == ('--nat-gateway-ids', 'nat-test')
            return {'NatGateways': [{'NatGatewayId': 'nat-test', 'VpcId': 'vpc-test', 'State': 'available',
                                     'ConnectivityType': 'public', 'SubnetId': 'subnet-nat'}]}
        assert args == ('--filters', 'Name=vpc-id,Values=vpc-test')
        if operation == 'describe-route-tables':
            return {'RouteTables': self.tables}
        if operation == 'describe-vpc-endpoints':
            return {'VpcEndpoints': self.endpoints}
        raise AssertionError(operation)


def gateway(**overrides):
    value = {'VpcEndpointId': 'vpce-test', 'VpcId': 'vpc-test', 'State': 'available',
             'VpcEndpointType': 'Gateway', 'ServiceName': 'com.amazonaws.us-east-1.s3',
             'RouteTableIds': ['rtb-main'], 'PolicyDocument': '{"Statement": []}'}
    value.update(overrides)
    return value


class EndpointTests(unittest.TestCase):
    def test_explicit_and_main_associations_and_coverage(self):
        result = inspect_endpoints(FakeAWS([gateway()]), 'vpc-test', ['subnet-a', 'subnet-b'])
        self.assertEqual(result['subnetRouteTables'], {'subnet-a': 'rtb-explicit', 'subnet-b': 'rtb-main'})
        self.assertEqual(result['s3MissingRouteTables'], ['rtb-explicit'])
        self.assertEqual(result['connectivity'], 'not tested')

    def test_wrong_vpc_region_and_type_do_not_satisfy_s3(self):
        values = [gateway(VpcId='vpc-other'), gateway(ServiceName='com.amazonaws.us-west-2.s3'),
                  gateway(VpcEndpointType='Interface'), gateway(State='deleted')]
        result = inspect_endpoints(FakeAWS(values), 'vpc-test', ['subnet-b'])
        self.assertEqual(result['s3MissingRouteTables'], ['rtb-main'])
        self.assertEqual(result['s3Gateways'], [])

    def test_missing_association_cannot_pass(self):
        aws = FakeAWS()
        aws.tables = []
        with self.assertRaises(SetupError):
            inspect_endpoints(aws, 'vpc-test', ['subnet-b'])

    def test_malformed_route_inventory_fails_with_scoped_read_only_command(self):
        aws = FakeAWS()
        aws.tables = [None]
        with self.assertRaisesRegex(SetupError, 'AWS did not return a usable RouteTables list') as raised:
            inspect_endpoints(aws, 'vpc-test', ['subnet-b'])
        self.assertEqual(raised.exception.details, (
            'aws ec2 describe-route-tables --region us-east-1 --no-cli-pager --filters Name=vpc-id,Values=vpc-test',
        ))

    def test_create_modify_pending_and_stale_command(self):
        state = {'home': {'region': 'us-east-1'}, 'name': 'test', 'vpc': {'VpcId': 'vpc-test'}}
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            result = inspect_endpoints(FakeAWS(), 'vpc-test', ['subnet-a', 'subnet-b'])
            path = s3_command(directory, state, result)
            command = path.read_text()
            self.assertIn('create-vpc-endpoint', command)
            self.assertIn('automq-origin', command)
            self.assertIn('setup-command', command)
            self.assertIn('rtb-explicit rtb-main', command)
            subprocess.run(['bash', '-n', str(path)], check=True)
            result = inspect_endpoints(FakeAWS([gateway()]), 'vpc-test', ['subnet-a', 'subnet-b'])
            command = s3_command(directory, state, result).read_text()
            self.assertIn('--add-route-table-ids rtb-explicit', command)
            self.assertIn('modify-vpc-endpoint', command)
            self.assertNotIn('policy-document', command)
            self.assertNotIn('rtb-main', command)
            pending = inspect_endpoints(FakeAWS([gateway(State='pending')]), 'vpc-test', ['subnet-b'])
            self.assertIsNone(s3_command(directory, state, pending))
            self.assertFalse(path.exists())
            s3_command(directory, state, result)
            complete = inspect_endpoints(FakeAWS([gateway()]), 'vpc-test', ['subnet-b'])
            self.assertIsNone(s3_command(directory, state, complete))
            self.assertFalse(path.exists())

    def test_optional_interfaces_show_configuration_without_claiming_connectivity(self):
        endpoint = gateway(VpcEndpointType='Interface', ServiceName='com.amazonaws.us-east-1.ec2', PrivateDnsEnabled=False)
        result = inspect_endpoints(FakeAWS([endpoint]), 'vpc-test', ['subnet-b'])
        ec2 = next(x for x in result['interfaces'] if x['service'] == 'EC2')
        self.assertEqual(ec2['endpoints'][0]['privateDnsEnabled'], False)
        self.assertEqual(result['connectivity'], 'not tested')

    def test_s3_policy_summary_only_recognizes_unrestricted_policy(self):
        allow = {'Principal': '*', 'Effect': 'Allow', 'Action': '*', 'Resource': '*'}
        self.assertTrue(unrestricted_s3_policy({'Statement': [allow]}))
        self.assertFalse(unrestricted_s3_policy({'Statement': [{**allow, 'Condition': {}}]}))
        self.assertFalse(unrestricted_s3_policy(None))

    def test_network_summary_continues_without_asking_for_confirmation(self):
        with tempfile.TemporaryDirectory() as temp:
            messages = []
            read = Mock(side_effect=AssertionError('Unexpected network prompt'))
            wizard = Wizard(Path(temp) / 'bundle', UI(read, messages.append))
            wizard.aws = FakeAWS([gateway()])
            wizard.state.update(home={'region': 'us-east-1'}, name='test', vpc={'VpcId': 'vpc-test'},
                                subnet={'SubnetId': 'subnet-b'})
            wizard.check_service_access(['subnet-b'])
            output = '\n'.join(messages)
            self.assertIn('data bucket', output)
            self.assertIn('S3 routing check passed', output)
            self.assertIn('No active IPv4 default route was found', output)
            self.assertNotIn('rtb-main', output)
            self.assertIn('rtb-main', (wizard.directory / 'network-preflight.md').read_text())
            self.assertEqual(wizard.state['service_access']['verification'], 'configuration-checked')
            read.assert_not_called()

    def test_network_details_explain_nat_and_group_only_applicable_apis(self):
        ec2 = gateway(VpcEndpointId='vpce-ec2', VpcEndpointType='Interface', ServiceName='com.amazonaws.us-east-1.ec2',
                      PrivateDnsEnabled=True, SubnetIds=['subnet-b'], Groups=[{'GroupId': 'sg-ec2'}])
        sts = gateway(VpcEndpointId='vpce-sts', VpcEndpointType='Interface',
                      ServiceName='com.amazonaws.us-east-1.sts', State='pending', PrivateDnsEnabled=True)
        aws = FakeAWS([gateway(), ec2, sts])
        aws.tables[0]['Routes'] = [
            {'DestinationCidrBlock': '0.0.0.0/0', 'State': 'active', 'NatGatewayId': 'nat-test'},
            {'DestinationPrefixListId': 'pl-s3', 'GatewayId': 'vpce-test', 'State': 'active'},
        ]
        aws.tables.append({'RouteTableId': 'rtb-public', 'Associations': [{'SubnetId': 'subnet-nat'}],
                           'Routes': [{'DestinationCidrBlock': '0.0.0.0/0', 'GatewayId': 'igw-test', 'State': 'active'}]})
        with tempfile.TemporaryDirectory() as temp:
            answers = iter(['d', 'b'])
            messages = []
            wizard = Wizard(Path(temp) / 'bundle', UI(lambda _: next(answers), messages.append))
            wizard.aws = aws
            wizard.state.update(home={'region': 'us-east-1'}, name='test', vpc={'VpcId': 'vpc-test'}, deploy_type='K8S')
            assessment = {'blockers': [{'message': 'NAT check failed', 'recovery': 'Check the NAT gateway', 'commands': []}],
                          'unverified': []}
            with patch('setup.inspect_required_network', return_value=assessment), self.assertRaises(Back):
                wizard.check_service_access(['subnet-b'])
        output = '\n'.join(messages)
        self.assertIn('IPv4 through NAT', output)
        self.assertIn('AWS APIs with private DNS configured', output)
        self.assertIn('AWS APIs that need a reachable outbound path', output)
        self.assertIn('the listed operation may fail', output)
        self.assertIn('network policy allows HTTPS to their public endpoints', output)
        self.assertIn('Check their status and private DNS below', output)
        self.assertIn('Kubernetes API has separate public and private access settings', output)
        self.assertNotIn('Auto Scaling', output)
        self.assertLess(output.index('How this network affects the deployment'), output.index('nat-test'))

    def test_blocked_checks_are_reported_together_and_prevent_continue(self):
        with tempfile.TemporaryDirectory() as temp:
            answers = iter(['d', 'b'])
            messages = []
            wizard = Wizard(Path(temp) / 'bundle', UI(lambda _: next(answers), messages.append))
            wizard.aws = FakeAWS()
            wizard.state.update(home={'region': 'us-east-1'}, name='test', vpc={'VpcId': 'vpc-test'}, deploy_type='K8S')
            with self.assertRaises(Back):
                wizard.check_service_access(['subnet-b'])
            output = '\n'.join(messages)
            self.assertIn('S3 route missing for these subnets', output)
            self.assertIn('needs an available EC2 interface endpoint', output)
            self.assertIn('has no active IPv4 default route to a public NAT gateway', output)
            self.assertIn('Recheck network', output)
            self.assertNotIn('Confirm and continue', output)
            self.assertNotIn('service_access', wizard.state)
            report = (wizard.directory / 'network-preflight.md').read_text()
            self.assertIn('describe-route-tables', report)
            self.assertIn('describe-vpc-endpoints', report)
            self.assertIn('prepare-s3-endpoint.sh', report)

    def test_network_blocker_returns_directly_to_console_subnets(self):
        from flows import AWSWizard

        with tempfile.TemporaryDirectory() as temp:
            messages = []
            read = Mock(return_value='s')
            wizard = AWSWizard(Path(temp) / 'bundle', UI(read, messages.append))
            wizard.aws = FakeAWS([gateway()])
            wizard.aws.tables[0]['Routes'] = [
                {'DestinationCidrBlock': '0.0.0.0/0', 'State': 'active', 'GatewayId': 'igw-test'},
                {'DestinationPrefixListId': 'pl-s3', 'GatewayId': 'vpce-test', 'State': 'active'},
            ]
            console_subnets = ['subnet-b', 'subnet-c', 'subnet-d']
            wizard.state.update(home={'region': 'us-east-1'}, name='test', vpc={'VpcId': 'vpc-test'},
                                deploy_type='K8S', console_mode='new',
                                console_eks_subnets=[{'SubnetId': subnet} for subnet in console_subnets])

            with self.assertRaises(Back) as error:
                wizard.check_service_access(console_subnets)

            self.assertEqual(error.exception.target, 'console_eks_subnets')
            output = '\n'.join(messages)
            self.assertEqual(output.count('has no active IPv4 default route to a public NAT gateway'), 1)
            self.assertIn('These subnets use an Internet Gateway.', output)
            self.assertIn('s. Choose different Console subnets', output)
            self.assertIn('r. Recheck network', output)
            self.assertNotIn('Choose different Kafka subnets', output)
            self.assertNotIn('Fix manually', output)
            self.assertNotIn('service_access', wizard.state)

    def test_network_local_repair_confirms_once_and_rechecks_until_s3_is_ready(self):
        class Forms:
            def __init__(self):
                self.calls = []

            def select(self, title, options, current='', actions=(), **kwargs):
                self.calls.append((options, list(actions)))
                return 'local' if len(self.calls) == 1 else 'yes'

        ec2 = gateway(VpcEndpointId='vpce-ec2', VpcEndpointType='Interface', ServiceName='com.amazonaws.us-east-1.ec2',
                      PrivateDnsEnabled=True, SubnetIds=['subnet-b'], Groups=[{'GroupId': 'sg-ec2'}])
        aws = FakeAWS([gateway(RouteTableIds=[]), ec2])
        with tempfile.TemporaryDirectory() as temp:
            messages = []
            ui = UI(show=messages.append)
            ui.forms = Forms()
            ui.preparation_target = {'account': '123456789012', 'region': 'us-east-1'}
            wizard = Wizard(Path(temp) / 'bundle', ui)
            wizard.aws = aws
            wizard.state.update(home={'region': aws.region}, name='test', vpc={'VpcId': 'vpc-test'}, deploy_type='IAAS')

            def run(command, **kwargs):
                self.assertEqual(command[0], 'bash')
                script = Path(command[1]).read_text()
                self.assertIn('--vpc-endpoint-id vpce-test --add-route-table-ids rtb-main', script)
                self.assertIn('ec2:ModifyVpcEndpoint', '\n'.join(messages))

            def propagate(_delay):
                if aws.endpoints[0]['RouteTableIds']:
                    aws.tables[0]['Routes'] = [
                        {'DestinationPrefixListId': 'pl-s3', 'GatewayId': 'vpce-test', 'State': 'active'},
                    ]
                else:
                    aws.endpoints[0]['RouteTableIds'].append('rtb-main')

            with patch('deployment_preparation.verify_preparation_account') as verify, \
                    patch('deployment_preparation.run', side_effect=run) as execute, \
                    patch('setup.time.sleep', side_effect=propagate) as settle:
                wizard.check_service_access(['subnet-b'])
            verify.assert_called_once_with(ui.preparation_target)
            execute.assert_called_once()
            self.assertEqual(settle.call_count, 2)
            self.assertEqual(wizard.state['service_access']['verification'], 'configuration-checked')
            self.assertFalse((wizard.directory / 'prepare-s3-endpoint.sh').exists())
            self.assertEqual(len(ui.forms.calls), 2)
            self.assertEqual(ui.forms.calls[0], (
                [('local', 'Let the wizard repair S3 routing and recheck the network'), ('manual', 'View the S3 repair command'),
                 ('r', 'Recheck network'), ('b', 'Back')],
                ['local. Let the wizard repair S3 routing and recheck the network', 'manual. View the S3 repair command',
                 'r. Recheck network', 'b. Back', 'd. View network details'],
            ))
            self.assertNotIn(('d', 'View technical details'), ui.forms.calls[1][0])

    def test_network_wrong_account_keeps_manual_fix_available_without_writes(self):
        from deployment_preparation import PreparationError

        with tempfile.TemporaryDirectory() as temp:
            answers = iter(['local', 'yes', 'manual', 'b', 'b'])
            messages = []
            ui = UI(lambda _: next(answers), messages.append)
            ui.preparation_target = {'account': '123456789012', 'region': 'us-east-1'}
            wizard = Wizard(Path(temp) / 'bundle', ui)
            wizard.aws = FakeAWS([gateway(RouteTableIds=[])])
            wizard.state.update(home={'region': 'us-east-1'}, name='test', vpc={'VpcId': 'vpc-test'})
            with patch('deployment_preparation.verify_preparation_account', side_effect=PreparationError(
                    'This preparation expects account 123456789012')), patch('deployment_preparation.run') as execute:
                with self.assertRaises(Back):
                    wizard.check_service_access(['subnet-b'])
            execute.assert_not_called()
            output = '\n'.join(messages)
            self.assertIn('current AWS CLI identity is in a different account', output)
            self.assertIn('aws ec2 modify-vpc-endpoint', output)
            self.assertIn('r. Recheck network', output)
            self.assertNotIn('service_access', wizard.state)

    def test_network_repair_keeps_other_blockers_and_does_not_offer_the_completed_fix_again(self):
        with tempfile.TemporaryDirectory() as temp:
            answers = iter(['local', 'yes', 'b'])
            messages = []
            ui = UI(lambda _: next(answers), messages.append)
            ui.preparation_target = {'account': '123456789012', 'region': 'us-east-1'}
            wizard = Wizard(Path(temp) / 'bundle', ui)
            wizard.aws = FakeAWS()
            wizard.state.update(home={'region': 'us-east-1'}, name='test', vpc={'VpcId': 'vpc-test'}, deploy_type='K8S')

            def create_endpoint(command, **kwargs):
                self.assertIn('create-vpc-endpoint', Path(command[1]).read_text())
                wizard.aws.endpoints.append(gateway())
                wizard.aws.tables[0]['Routes'] = [
                    {'DestinationPrefixListId': 'pl-s3', 'GatewayId': 'vpce-test', 'State': 'active'},
                ]

            with patch('deployment_preparation.verify_preparation_account'), \
                    patch('deployment_preparation.run', side_effect=create_endpoint) as execute:
                with self.assertRaises(Back):
                    wizard.check_service_access(['subnet-b'])
            execute.assert_called_once()
            output = '\n'.join(messages)
            self.assertEqual(output.count('local. Let the wizard repair S3 routing and recheck the network'), 1)
            self.assertNotIn('Fix manually', output)
            self.assertNotIn('Confirm and continue', output)
            self.assertNotIn('service_access', wizard.state)

    def test_public_dns_checks_each_ec2_kafka_subnet_not_console_only(self):
        state = {'deploy_type': 'IAAS', 'dns_mode': 'public', 'vpc': {'VpcId': 'vpc-test'},
                 'subnets': [{'SubnetId': 'subnet-nat'}, {'SubnetId': 'subnet-isolated'}],
                 'console_subnet': {'SubnetId': 'subnet-console'}}
        result = {'subnetRouteTables': {'subnet-nat': 'rtb-nat', 'subnet-isolated': 'rtb-isolated',
                                        'subnet-console': 'rtb-console'},
                  'defaultIpv4Routes': {'rtb-nat': {'kind': 'nat', 'target': 'nat-test'},
                                        'rtb-isolated': {'kind': 'none', 'target': ''},
                                        'rtb-console': {'kind': 'none', 'target': ''}}}
        aws = Mock(region='us-east-1')
        with patch('endpoints._check_active_s3_routes'), patch('endpoints._check_ec2_interface'):
            assessment = inspect_required_network(aws, state, result)
            self.assertEqual(len(assessment['blockers']), 1)
            self.assertEqual(assessment['blockers'][0]['subnetIds'], ['subnet-isolated'])
            self.assertIn('Public DNS requires outbound internet access', assessment['blockers'][0]['message'])
            self.assertIn('describe-route-tables', assessment['blockers'][0]['commands'][0])
            self.assertEqual(len(assessment['unverified']), 1)
            self.assertEqual(assessment['unverified'][0]['subnetIds'], ['subnet-nat'])
            self.assertIn('does not prove', assessment['unverified'][0]['message'])
            state['dns_mode'] = 'private'
            self.assertEqual(inspect_required_network(aws, state, result), {'blockers': [], 'unverified': []})
        aws.read.assert_not_called()

    def test_public_dns_igw_and_custom_routes_are_not_connectivity_proof(self):
        state = {'deploy_type': 'IAAS', 'dns_mode': 'public', 'vpc': {'VpcId': 'vpc-test'},
                 'subnets': [{'SubnetId': 'subnet-igw'}, {'SubnetId': 'subnet-custom'}]}
        result = {'subnetRouteTables': {'subnet-igw': 'rtb-igw', 'subnet-custom': 'rtb-custom'},
                  'defaultIpv4Routes': {'rtb-igw': {'kind': 'igw', 'target': 'igw-test'},
                                        'rtb-custom': {'kind': 'custom', 'target': 'tgw-test'}}}
        aws = Mock(region='us-east-1')
        with patch('endpoints._check_active_s3_routes'), patch('endpoints._check_ec2_interface'):
            assessment = inspect_required_network(aws, state, result)
        self.assertEqual(assessment['blockers'], [])
        self.assertEqual({item['subnetIds'][0] for item in assessment['unverified']},
                         {'subnet-igw', 'subnet-custom'})
        self.assertTrue(all('does not prove' in item['message'] for item in assessment['unverified']))
        aws.read.assert_not_called()

    def test_public_dns_isolated_ec2_reaches_existing_network_blocker_and_report(self):
        interface = gateway(VpcEndpointId='vpce-ec2', VpcEndpointType='Interface',
                            ServiceName='com.amazonaws.us-east-1.ec2', PrivateDnsEnabled=True,
                            SubnetIds=['subnet-b'], Groups=[{'GroupId': 'sg-ec2'}])
        aws = FakeAWS([gateway(), interface])
        aws.tables[0]['Routes'] = [
            {'DestinationPrefixListId': 'pl-s3', 'GatewayId': 'vpce-test', 'State': 'active'},
        ]
        with tempfile.TemporaryDirectory() as temp:
            messages = []
            wizard = Wizard(Path(temp) / 'bundle', UI(lambda _: 'b', messages.append))
            wizard.aws = aws
            wizard.state.update(home={'region': 'us-east-1'}, name='test',
                                vpc={'VpcId': 'vpc-test'}, deploy_type='IAAS', dns_mode='public',
                                subnet={'SubnetId': 'subnet-b', 'AvailabilityZone': 'us-east-1a',
                                        'CidrBlock': '10.0.1.0/24'})
            with self.assertRaises(Back):
                wizard.check_service_access(['subnet-b'])
            output = '\n'.join(messages)
            self.assertIn('Public DNS requires outbound internet access from Kafka subnet subnet-b', output)
            self.assertNotIn('service_access', wizard.state)
            report = (wizard.directory / 'network-preflight.md').read_text()
            self.assertIn('Public DNS internet access from Kafka', report)
            self.assertIn('curl', report)
            self.assertIn('An HTTP response verifies reachability of this endpoint only', report)

    def test_public_dns_requirement_visible_and_manual_handoff_retains_it(self):
        from flows import AWSWizard
        from i18n import use_language

        for language, expected in (
                ('en', 'Public DNS requires outbound internet access'),
                ('zh-CN', '公共 DNS 要求 Kafka 工作负载子网能够访问公网')):
            with self.subTest(language=language), tempfile.TemporaryDirectory() as temp, use_language(language):
                messages = []
                wizard = AWSWizard(Path(temp) / 'bundle', UI(show=messages.append))
                wizard.aws = Mock(region='us-east-1')
                wizard.state.update(home={'region': 'us-east-1'}, vpc={'VpcId': 'vpc-test'},
                                    deploy_type='IAAS', transport=['plaintext'])
                with patch.object(wizard, 'option', return_value='public'):
                    wizard.dns_mode()
                self.assertIn(expected, '\n'.join(messages))
                with patch.object(wizard, 'manual_fields') as fields:
                    wizard.manual_service_access(['subnet-a'])
                checks = '\n'.join(fields.call_args.args[2])
                self.assertIn(expected, checks)
                wizard.aws.read.assert_not_called()

    def test_route_impact_reports_mixed_and_inactive_routes_conservatively(self):
        aws = FakeAWS()
        aws.tables[0]['Routes'] = [
            {'DestinationCidrBlock': '0.0.0.0/0', 'State': 'blackhole', 'NatGatewayId': 'nat-unready'},
        ]
        aws.tables[1]['Routes'] = [
            {'DestinationCidrBlock': '0.0.0.0/0', 'State': 'active', 'GatewayId': 'igw-test'},
        ]
        mixed = inspect_endpoints(aws, 'vpc-test', ['subnet-a', 'subnet-b'])
        self.assertIn('Outbound routing varies', egress_impact(mixed))
        self.assertEqual(mixed['defaultIpv4Routes']['rtb-main']['kind'], 'none')
        public = inspect_endpoints(aws, 'vpc-test', ['subnet-a'])
        self.assertIn('public address or an outbound proxy', egress_impact(public))
