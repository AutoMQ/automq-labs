import copy
import unittest

from core import AWSReadError
from endpoints import inspect_endpoints, inspect_required_network


class NetworkInventory:
    region = 'us-east-1'

    def __init__(self):
        self.calls = []
        self.denied = set()
        self.vpc = 'vpc-test'
        self.kafka = self.subnet('subnet-kafka', 'a', '10.1.0.0/24')
        self.console = self.subnet('subnet-console', 'b', '10.1.1.0/24')
        self.endpoint_subnets = [
            self.subnet('subnet-endpoint-a', 'a', '10.2.0.0/24'),
            self.subnet('subnet-endpoint-b', 'b', '10.2.1.0/24'),
        ]
        self.s3 = {
            'VpcEndpointId': 'vpce-s3',
            'VpcId': self.vpc,
            'State': 'available',
            'ServiceName': f'com.amazonaws.{self.region}.s3',
            'VpcEndpointType': 'Gateway',
            'RouteTableIds': ['rtb-workload'],
        }
        self.ec2 = {
            'VpcEndpointId': 'vpce-ec2',
            'VpcId': self.vpc,
            'State': 'available',
            'ServiceName': f'com.amazonaws.{self.region}.ec2',
            'VpcEndpointType': 'Interface',
            'PrivateDnsEnabled': True,
            'SubnetIds': [row['SubnetId'] for row in self.endpoint_subnets],
            'Groups': [{'GroupId': 'sg-a'}, {'GroupId': 'sg-b'}],
        }
        self.groups = [
            self.group('sg-a', ['10.1.0.0/25']),
            self.group('sg-b', ['10.1.0.128/25', '10.1.1.0/24']),
        ]
        self.nat = {
            'NatGatewayId': 'nat-public',
            'VpcId': self.vpc,
            'State': 'available',
            'SubnetId': 'subnet-nat',
            'ConnectivityType': 'public',
        }
        self.workload_table = {
            'VpcId': self.vpc,
            'RouteTableId': 'rtb-workload',
            'Associations': [{'Main': True}],
            'Routes': [
                {'DestinationPrefixListId': 'pl-s3', 'GatewayId': 'vpce-s3', 'State': 'active'},
                {'DestinationCidrBlock': '0.0.0.0/0', 'NatGatewayId': 'nat-public', 'State': 'active'},
            ],
        }
        self.nat_table = {
            'VpcId': self.vpc,
            'RouteTableId': 'rtb-nat',
            'Associations': [{'SubnetId': 'subnet-nat'}],
            'Routes': [{'DestinationCidrBlock': '0.0.0.0/0', 'GatewayId': 'igw-test', 'State': 'active'}],
        }
        self.regional_nat_table = None

    def subnet(self, subnet_id, zone, cidr):
        return {'SubnetId': subnet_id, 'VpcId': self.vpc, 'AvailabilityZone': self.region + zone, 'CidrBlock': cidr}

    def group(self, group_id, cidrs):
        return {'GroupId': group_id, 'VpcId': self.vpc, 'IpPermissions': [
            {'IpProtocol': 'tcp', 'FromPort': 443, 'ToPort': 443,
             'IpRanges': [{'CidrIp': cidr} for cidr in cidrs]},
        ]}

    def state(self, platform):
        state = {'vpc': {'VpcId': self.vpc}, 'deploy_type': platform, 'subnets': [self.kafka]}
        if platform == 'K8S':
            state['console_eks_subnets'] = [self.console]
        else:
            state['console_subnet'] = self.console
        return state

    def read(self, service, operation, *args):
        self.calls.append((operation, args))
        if operation in self.denied:
            raise AWSReadError(service, operation, 'UnauthorizedOperation')
        if operation == 'describe-route-tables':
            if args[0] == '--route-table-ids':
                return {'RouteTables': [self.regional_nat_table]}
            return {'RouteTables': [self.workload_table, self.nat_table]}
        if operation == 'describe-vpc-endpoints':
            return {'VpcEndpoints': [self.s3, self.ec2]}
        if operation == 'describe-subnets':
            subnets = [self.kafka, self.console, *self.endpoint_subnets]
            return {'Subnets': [row for row in subnets if row['SubnetId'] in args[1:]]}
        if operation == 'describe-security-groups':
            return {'SecurityGroups': [row for row in self.groups if row['GroupId'] in args[1:]]}
        if operation == 'describe-nat-gateways':
            return {'NatGateways': [self.nat]}
        raise AssertionError((service, operation, args))


class RequiredNetworkTests(unittest.TestCase):
    def setUp(self):
        self.aws = NetworkInventory()

    def inspect(self, platform='IAAS'):
        state = self.aws.state(platform)
        subnet_ids = [self.aws.kafka['SubnetId'], self.aws.console['SubnetId']]
        result = inspect_endpoints(self.aws, self.aws.vpc, subnet_ids, state)
        return inspect_required_network(self.aws, state, result)

    def assert_ready(self, platform='IAAS'):
        self.assertEqual(self.inspect(platform), {'blockers': [], 'unverified': []})

    def route53(self, ranges, *, rules=None, **overrides):
        aws = NetworkInventory()
        state = dict(aws.state('IAAS'), dns_mode='private', console_mode='new', console_deploy='IAAS',
                     console_security_group={'CreateAtInstall': True}, transport=['tls'],
                     terraform_groups={'cluster-sg': {}})
        state.update(overrides)
        ep = dict(aws.ec2, ServiceName='com.amazonaws.route53', VpcEndpointId='vpce-dns',
                  Groups=[dict(GroupId='sg-route53')])
        group = aws.group('sg-route53', ranges)
        group['IpPermissions'].extend(rules or [])
        aws.groups.append(group)
        read = aws.read

        def discover(service, action, *args):
            self.assertTrue(action.startswith('describe-'))
            value = read(service, action, *args)
            if action == 'describe-vpc-endpoints':
                value['VpcEndpoints'].append(ep)
            return value

        aws.read = discover
        result = inspect_endpoints(aws, aws.vpc, ['subnet-console', 'subnet-kafka'], state)
        return inspect_required_network(aws, state, result)

    def test_route53_private_dns_blocks_console_even_with_nat_and_kafka_access(self):
        from i18n import use_language
        for lang in ('en', 'zh-CN'):
            with use_language(lang):
                result = self.route53(['10.1.0.0/24'], rules=[
                    dict(IpProtocol='-1', UserIdGroupPairs=[dict(GroupId='sg-other')])])
                issue, = result['blockers']
                for part in ('443', 'Console', 'subnet-console', 'sg-route53', 'vpce-dns'):
                    self.assertIn(part, issue['message'])
                self.assertIn('describe-security-groups', issue['commands'][0])
                self.assertFalse(result['unverified'])

    def test_route53_matches_reused_groups_and_full_subnet_union(self):
        rule = dict(IpProtocol='tcp', FromPort=443, ToPort=443,
                    UserIdGroupPairs=[dict(GroupId='sg-client')])
        clear = dict(blockers=[], unverified=[])
        self.assertEqual(self.route53([], rules=[rule], console_security_group=dict(GroupId='sg-client'),
                                     cluster_security_groups=[dict(GroupId='sg-client')], terraform_groups={}), clear)
        self.assertEqual(self.route53(['10.1.0.0/24', '10.1.1.0/25', '10.1.1.128/25']), clear)
        self.assertEqual(self.route53(['10.1.1.0/24'], transport=['plaintext']), clear)
        public = self.route53([], dns_mode='public')
        self.assertFalse(public['blockers'])
        self.assertNotIn('vpce-dns', str(public))
        issue, = self.route53(['10.1.1.0/24'])['blockers']
        self.assertIn('Kafka', issue['message'])

    def test_route53_partial_indirect_or_unknown_source_cannot_prove_denial(self):
        for result in (self.route53(['10.1.0.0/24', '10.1.1.7/32']),
                       self.route53([], rules=[dict(IpProtocol='-1', PrefixListIds=[dict(PrefixListId='pl-1')])]),
                       self.route53(['10.1.0.0/24'], console_mode='existing'),
                       self.route53([], console_deploy='K8S', deploy_type='K8S')):
            self.assertFalse(result['blockers'])
            self.assertTrue(result['unverified'])

    def test_ec2_checks_union_of_endpoint_security_group_rules_without_requiring_nat(self):
        self.assert_ready()
        self.assertFalse(any(operation == 'describe-nat-gateways' for operation, _ in self.aws.calls))

    def test_public_console_requires_an_internet_gateway_route_for_its_subnet(self):
        state = self.aws.state('IAAS')
        subnet_ids = [self.aws.kafka['SubnetId'], self.aws.console['SubnetId']]
        result = inspect_endpoints(self.aws, self.aws.vpc, subnet_ids, state)
        table = result['subnetRouteTables'][self.aws.console['SubnetId']]
        for mode in ('public-ssh', 'public-https', 'public-http'):
            with self.subTest(mode=mode):
                state['console_web_access'] = {'mode': mode}
                result['defaultIpv4Routes'][table] = {'kind': 'nat'}
                issue, = inspect_required_network(self.aws, state, result)['blockers']
                self.assertIn('Public Console subnet', issue['message'])
                result['defaultIpv4Routes'][table] = {'kind': 'igw'}
                self.assertEqual(inspect_required_network(self.aws, state, result)['blockers'], [])

    def test_eks_checks_zonal_public_nat_and_its_subnet_route(self):
        self.assert_ready('K8S')
        self.assertIn(('describe-nat-gateways', ('--nat-gateway-ids', 'nat-public')), self.aws.calls)

    def test_eks_supports_regional_nat_upstream_route_table(self):
        self.aws.nat.pop('SubnetId')
        self.aws.nat.update(AvailabilityMode='regional', RouteTableId='rtb-regional-nat')
        self.aws.regional_nat_table = copy.deepcopy(self.aws.nat_table)
        self.aws.regional_nat_table.update(RouteTableId='rtb-regional-nat', Associations=[])
        self.assert_ready('K8S')
        self.assertIn(('describe-route-tables', ('--route-table-ids', 'rtb-regional-nat')), self.aws.calls)

    def test_private_dns_off_blocks_the_ec2_endpoint(self):
        self.aws.ec2['PrivateDnsEnabled'] = False
        issue, = self.inspect()['blockers']
        self.assertIn('needs an available EC2 interface endpoint with Private DNS enabled', issue['message'])
        self.assertIn('vpce-ec2', issue['message'])
        self.assertIn('Private DNS: Disabled', issue['message'])

    def test_endpoint_covers_workload_availability_zones_using_separate_subnets(self):
        self.aws.ec2['SubnetIds'].pop()
        issue, = self.inspect()['blockers']
        self.assertIn('us-east-1b', issue['message'])
        self.assertIn('vpce-ec2', issue['message'])
        self.assertIn('describe-vpc-endpoints', issue['commands'][0])

    def test_missing_inbound_tcp_443_is_a_blocker(self):
        self.aws.groups[1]['IpPermissions'][0].update(FromPort=80, ToPort=80)
        issue, = self.inspect()['blockers']
        self.assertIn('TCP 443 inbound coverage', issue['message'])
        self.assertIn('10.1.0.0/24', issue['message'])
        self.assertIn('10.1.1.0/24', issue['message'])

    def test_group_references_leave_endpoint_https_connectivity_unverified(self):
        self.aws.groups[1]['IpPermissions'][0].update(IpRanges=[], UserIdGroupPairs=[{'GroupId': 'sg-nodes'}])
        result = self.inspect()
        self.assertFalse(result['blockers'])
        issue, = result['unverified']
        self.assertIn('may allow TCP 443', issue['message'])

    def test_s3_association_does_not_pass_with_a_blackhole_prefix_list_route(self):
        self.aws.workload_table['Routes'][0]['State'] = 'blackhole'
        issue, = self.inspect()['blockers']
        self.assertIn('S3 prefix-list route', issue['message'])
        self.assertIn('rtb-workload', issue['commands'][0])

    def test_eks_groups_subnets_without_an_active_nat_route_by_table(self):
        self.aws.workload_table['Routes'][1]['State'] = 'blackhole'
        issue, = self.inspect('K8S')['blockers']
        self.assertIn('no active IPv4 default route', issue['message'])
        self.assertCountEqual(issue['subnetIds'], ['subnet-kafka', 'subnet-console'])
        self.assertEqual(len(issue['commands']), 1)
        self.assertIn('rtb-workload', issue['commands'][0])

    def test_eks_checks_nat_status_public_connectivity_and_vpc(self):
        for property_name, invalid in [('State', 'pending'), ('ConnectivityType', 'private'), ('VpcId', 'vpc-other')]:
            with self.subTest(property_name=property_name):
                original = self.aws.nat[property_name]
                self.aws.nat[property_name] = invalid
                try:
                    issue, = self.inspect('K8S')['blockers']
                    self.assertIn('not an available public NAT gateway', issue['message'])
                    self.assertIn('nat-public', issue['commands'][0])
                finally:
                    self.aws.nat[property_name] = original

    def test_eks_checks_the_nat_upstream_internet_gateway_route(self):
        self.aws.nat_table['Routes'][0]['State'] = 'blackhole'
        issue, = self.inspect('K8S')['blockers']
        self.assertIn('no verified active IPv4 default route to an Internet Gateway', issue['message'])
        self.assertIn('rtb-nat', issue['commands'][1])

    def test_eks_aggregates_independent_aws_read_failures(self):
        self.aws.denied.update(['describe-security-groups', 'describe-nat-gateways'])
        issues = self.inspect('K8S')['blockers']
        self.assertEqual(len(issues), 2)
        self.assertTrue(all('UnauthorizedOperation' in item['details'][0] for item in issues))
        self.assertTrue(all('AWS denied the read request' in item['recovery'] for item in issues))
        self.assertIn('describe-security-groups', issues[0]['commands'][0])
        self.assertIn('describe-nat-gateways', issues[1]['commands'][0])
