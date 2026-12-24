"""Exercise EC2 resource selection and the prepare, execute, refresh menu flow."""

import base64
from collections import deque
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from test_setup import fixture, grants_for, resources_for
from core import AWS
from flows import AWSWizard
from i18n import use_language
from setup import UI


ACCOUNT = '123456789012'
REGION = 'us-east-1'
RUN = 'ec2-resource-test'
VPC = {'VpcId': 'vpc-test', 'CidrBlock': '10.0.0.0/16', 'State': 'available'}
POLICY = 'arn:aws:iam::123456789012:policy/existing-console-policy'


class ResourceInventory:
    def __init__(self, new):
        self.region = REGION
        self.subnets = [self.subnet(letter) for letter in ('ab' if new else 'abc')]
        self.groups = [] if new else [self.group('broker', [22, 9090, 9092, 9093, 9102, 9103]), self.group('efs', [2049])]
        self.zone = None if new else 'ZEXISTING'
        self.bucket = None if new else 'existing-data'
        self.roles = [] if new else ['existing-broker', 'existing-console']
        self.endpoint_routes = ['rtb-main'] if new else ['rtb-main', 'rtb-c']
        self.public_subnet = None
        self.outbound_route = False
        self.applied = []

    @staticmethod
    def subnet(letter):
        number = 'abc'.index(letter) + 1
        return {'SubnetId': f'subnet-{letter}', 'VpcId': VPC['VpcId'], 'State': 'available',
                'AvailabilityZone': REGION + letter, 'AvailabilityZoneId': f'use1-az{number}',
                'CidrBlock': f'10.0.{number}.0/24', 'AvailableIpAddressCount': 200}

    @staticmethod
    def group(name, ports):
        return {'GroupName': name, 'GroupId': f'sg-{name}', 'VpcId': VPC['VpcId'],
                'IpPermissions': [{'IpProtocol': 'tcp', 'FromPort': port, 'ToPort': port,
                                   'IpRanges': [{'CidrIp': VPC['CidrBlock']}]} for port in ports],
                'IpPermissionsEgress': []}

    @staticmethod
    def role(name):
        return {'RoleName': name, 'Arn': f'arn:aws:iam::{ACCOUNT}:role/{name}',
                'AssumeRolePolicyDocument': {'Statement': [{
                    'Effect': 'Allow', 'Principal': {'Service': 'ec2.amazonaws.com'}, 'Action': 'sts:AssumeRole'
                }]}}

    def read(self, service, operation, *args, timeout=None):
        if timeout is not None:
            assert 0 < timeout <= 15, timeout
        if operation not in AWS.ALLOWED[service]:
            raise AssertionError(f'Wizard attempted {service} {operation}')
        def s3_routes(table_id):
            routes = [{'DestinationPrefixListId': 'pl-s3', 'GatewayId': 'vpce-existing', 'State': 'active'}] if table_id in self.endpoint_routes else []
            if self.outbound_route:
                routes.append({'DestinationCidrBlock': '0.0.0.0/0',
                               'NatGatewayId': 'nat-test', 'State': 'active'})
            return routes

        if operation == 'describe-security-groups' and '--group-ids' in args:
            return {'SecurityGroups': [self.group('endpoint', [443])]}
        response = {
            'get-caller-identity': {'Account': ACCOUNT},
            'describe-vpcs': {'Vpcs': [VPC]},
            'describe-subnets': {'Subnets': self.subnets},
            'describe-vpc-attribute': {'EnableDnsSupport': {'Value': True}, 'EnableDnsHostnames': {'Value': True}},
            'describe-availability-zones': {'AvailabilityZones': [{'ZoneName': REGION + az} for az in 'abc']},
            'describe-instance-type-offerings': {'InstanceTypeOfferings': [{'InstanceType': 'm7g.xlarge'}]},
            'describe-images': {'Images': [
                {'ImageId': 'ami-test', 'RootDeviceName': '/dev/xvda', 'Architecture': 'x86_64', 'State': 'available'}
            ]},
            'get-parameter': {'Parameter': {'Value': 'ami-test'}},
            'describe-key-pairs': {'KeyPairs': [{'KeyName': 'existing-key', 'KeyPairId': 'key-test'}]},
            'list-hosted-zones-by-vpc': {'HostedZoneSummaries': [
                {'Name': 'orders.internal.', 'HostedZoneId': self.zone}
            ] if self.zone else []},
            'get-hosted-zone': {'HostedZone': {'Id': self.zone, 'Name': 'orders.internal.', 'Config': {'PrivateZone': True}},
                                'VPCs': [{'VPCId': VPC['VpcId'], 'VPCRegion': REGION}]},
            'list-tags-for-resources': {'ResourceTagSets': [{'ResourceId': self.zone, 'Tags': []}]},
            'list-tags-for-resource': {'ResourceTagSet': {'Tags': []}},
            'list-buckets': {'Buckets': [{'Name': name} for name in ('automq-ops-test', self.bucket) if name]},
            'get-bucket-location': {'LocationConstraint': None},
            'get-bucket-tagging': {'TagSet': []},
            'get-bucket-lifecycle-configuration': {'Rules': []},
            'describe-security-groups': {'SecurityGroups': self.groups},
            'list-roles': {'Roles': [self.role(name) for name in self.roles]},
            'list-attached-role-policies': {'AttachedPolicies': [{'PolicyArn': POLICY}] if args[-1:] == ('existing-console',) else []},
            'describe-route-tables': {'RouteTables': [
                {'RouteTableId': 'rtb-main', 'Associations': [{'Main': True}], 'Routes': s3_routes('rtb-main')},
                {'RouteTableId': 'rtb-c', 'Routes': s3_routes('rtb-c'), 'Associations': [
                    {'SubnetId': row['SubnetId']} for row in self.subnets if row['SubnetId'] == 'subnet-c'
                ]},
            ]},
            'describe-vpc-endpoints': {'VpcEndpoints': [
                {'VpcEndpointId': 'vpce-existing', 'VpcId': VPC['VpcId'], 'VpcEndpointType': 'Gateway',
                 'ServiceName': f'com.amazonaws.{REGION}.s3', 'State': 'available',
                 'RouteTableIds': self.endpoint_routes, 'PolicyDocument': '{"Version":"2012-10-17","Statement":[]}'},
                {'VpcEndpointId': 'vpce-ec2', 'VpcId': VPC['VpcId'], 'VpcEndpointType': 'Interface',
                 'ServiceName': f'com.amazonaws.{REGION}.ec2', 'State': 'available', 'PrivateDnsEnabled': True,
                 'SubnetIds': [row['SubnetId'] for row in self.subnets], 'Groups': [{'GroupId': 'sg-endpoint'}]},
            ]},
        }
        if operation == 'get-role':
            assert args[-1] in self.roles
            return {'Role': self.role(args[-1])}
        if operation == 'list-instance-profiles-for-role':
            assert args[-1] in self.roles
            return {'InstanceProfiles': [{'Arn': f'arn:aws:iam::{ACCOUNT}:instance-profile/{args[-1]}'}]}
        if operation == 'describe-route-tables' and self.public_subnet:
            response[operation]['RouteTables'].append({
                'RouteTableId': 'rtb-public', 'Associations': [{'SubnetId': self.public_subnet}],
                'Routes': s3_routes('rtb-public') + [
                    {'DestinationCidrBlock': '0.0.0.0/0', 'GatewayId': 'igw-test', 'State': 'active'}],
            })
        return deepcopy(response[operation])

    def apply(self, path):
        """Model the operator's command execution and subsequent AWS discovery."""
        subprocess.run(['bash', '-n', str(path)], check=True)
        command = path.read_text()
        self.applied.append(path.name)
        if path.name == 'prepare-s3-endpoint.sh':
            assert 'modify-vpc-endpoint' in command and '--add-route-table-ids rtb-c' in command
            assert '--policy-document' not in command and '--create-vpc-endpoint' not in command
            self.endpoint_routes.append('rtb-c')
        elif path.name == 'prepare-private-zone.sh':
            assert f'VPCRegion={REGION},VPCId={VPC["VpcId"]}' in command
            self.zone = 'ZPREPARED'
        elif path.name == 'prepare-data-bucket.sh':
            self.bucket = f'automq-setup-{RUN}-{ACCOUNT}-{REGION}'
            assert f'--bucket {self.bucket}' in command and 'put-public-access-block' in command
        elif path.name in ('prepare-cluster-sg.sh', 'prepare-fs-sg.sh', 'prepare-console-sg.sh'):
            name, ports = {
                'prepare-cluster-sg.sh': ('broker', [22, 9090, 9092, 9093, 9102, 9103]),
                'prepare-fs-sg.sh': ('efs', [2049]),
                'prepare-console-sg.sh': ('console', [22, 8080]),
            }[path.name]
            assert f'--vpc-id {VPC["VpcId"]}' in command
            for port in ports:
                assert f'--port {port} --cidr 10.0.0.0/16' in command
            self.groups.append(self.group(name, ports))
        elif path.name in ('prepare-cluster-role.sh', 'prepare-console-role.sh'):
            name = f'automq-setup-{RUN}-{path.stem.removeprefix("prepare-")}'
            assert f'--role-name {name}' in command and f'--instance-profile-name {name}' in command
            self.roles.append(name)
        else:
            raise AssertionError(path.name)


class ScenarioUI(UI):
    def __init__(self, inventory, answers):
        super().__init__(read=lambda _: 'r', show=self.record)
        self.inventory = inventory
        self.answers = {key: deque(values) for key, values in answers.items()}
        self.step = self.section_title = ''

    @staticmethod
    def record(message):
        if message.startswith('\nERROR:') or message == 'Select a displayed resource by number or exact identifier.':
            raise AssertionError(message)

    def heading(self, title, step=False):
        if step:
            self.step = title.split(' | ', 1)[1]
            self.section_title = ''
        else:
            self.section_title = title
        super().heading(title, step)

    def prompt(self, text, current=None, **display_options):
        if text.startswith('Enter yes to confirm'):
            return 'yes'
        if text == 'Enter cluster name':
            return RUN
        if text == 'Console HTTPS address, for example https://console.example.com':
            return 'https://console.example.com'
        if text == 'Peak Kafka write rate in MiB/s':
            return '1'
        if text == 'AWS resource tags (optional)':
            return ''
        key = (self.step, self.section_title)
        if key == ('Kafka node subnets', 'Kafka node subnets') and text == 'Next action':
            assert display_options['actions'] == ['r. Refresh resources']
            # An external network operator has added the missing subnet before the refresh.
            self.inventory.subnets.append(self.inventory.subnet('c'))
        if key in self.answers:
            if not self.answers[key]:
                raise AssertionError(f'Unexpected repeated prompt: {key}')
            return self.answers[key].popleft()
        if current is not None:
            return current
        raise AssertionError(f'Unexpected prompt {key} {text}')

    def preparation(self, path, back_label='Back to resource list', **display_options):
        choice = super().preparation(path, back_label, **display_options)
        if choice == 'r':
            self.inventory.apply(path)
        return choice

    def run_preparation_here(self, path, target):
        self.confirm('Apply the verified preparation script')
        self.inventory.apply(path)
        return True


class EC2ResourceStories(unittest.TestCase):
    def test_console_security_group_menu_names_creation_and_when_it_runs(self):
        for select_existing in (True, False):
            with self.subTest(select_existing=select_existing), use_language('zh-CN'), tempfile.TemporaryDirectory() as tmp:
                inventory = ResourceInventory(new=True)
                group = inventory.group('console', [22, 8080])
                group['IpPermissionsEgress'] = [{'IpProtocol': '-1', 'IpRanges': [{'CidrIp': '0.0.0.0/0'}]}]
                inventory.groups.append(group)
                answers = iter(['existing', '1'] if select_existing else [''])
                output = []
                ui = UI(read=lambda _: next(answers), show=output.append)
                wizard = AWSWizard(Path(tmp) / 'out', ui)
                wizard.aws = inventory
                wizard.state.update(name=RUN, vpc=VPC, console_source=VPC['CidrBlock'])

                wizard.console_sg()

                text = '\n'.join(output)
                self.assertIn('由向导在安装时创建 Console 专用安全组（推荐）', text)
                if select_existing:
                    self.assertIn('c. 由向导创建 Console 安全组', text)
                    self.assertIn('安全组 sg-console 已通过 Console 规则检查', text)
                    self.assertEqual(wizard.state['console_security_group']['GroupId'], 'sg-console')
                else:
                    self.assertTrue(wizard.state['console_security_group']['CreateAtInstall'])
                self.assertNotIn('c. 准备 Console 安全组', text)

    def test_switching_wal_to_console_managed_security_group_clears_previous_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = []
            answers = iter(['', 'yes'])
            wizard = AWSWizard(Path(tmp) / 'out', UI(read=lambda _: next(answers), show=output.append))
            wizard.state.update(vpc=VPC, configuration_mode='manual',
                                filesystem={'fileSystemType': 'EFS_PROVISIONED', 'securityGroups': ['sg-previous']})

            wizard.fs_sg()

            self.assertNotIn('securityGroups', wizard.state['filesystem'])
            self.assertIn('Let AutoMQ Console create the security group at deployment (recommended)', '\n'.join(output))

    def run_scenario(self, new=False, managed=False, public_console=False):
        inventory = ResourceInventory(new)
        # The successful Public DNS journey must represent a standard outbound
        # route in each Kafka subnet; isolated subnets are covered by the new
        # network-preflight rejection tests.
        inventory.outbound_route = managed
        if public_console:
            inventory.public_subnet = 'subnet-b'
            inventory.endpoint_routes.append('rtb-public')
        choose = {
            ('Choose a deployment method', 'How do you want to deploy AutoMQ?'): ['new' if new else 'existing'],
            ('Choose VPC', 'Select VPC'): [VPC['VpcId']],
            ('Kafka cluster availability zones', 'How many availability zones should the Kafka cluster run in?'): ['3'],
            ('Kafka node subnets', 'Kafka node subnets'): ['r', '1,2,3'] if new else ['1,2,3'],
            ('Kafka write-ahead log (WAL)', 'WAL storage'): ['FSWAL'],
            ('Kafka WAL file system', 'File system'): ['EFS_PROVISIONED'],
            ('Kafka node instance type', 'Instance type available in every selected AZ'): ['m7g.xlarge'],
            ('Kafka DNS mode', 'DNS mode'): ['public' if managed else 'private'],
            ('Kafka DNS resources', 'How should Kafka get a private hosted zone?'): ['create' if new else 'reuse'],
            ('Kafka DNS resources', 'Select private hosted zone'): ['ZPREPARED'] if new else ['ZEXISTING'],
            ('Kafka DNS resources', 'Create a Kafka private hosted zone'): ['copy'] if new else [],
            ('AWS network access for Console and Kafka', 'Review network requirements'): ['local'] if new else [],
            ('Kafka data bucket', 'Data Bucket'): ['existing', 'c', f'automq-setup-{RUN}-{ACCOUNT}-{REGION}'] if new
                                           else ['managed'] if managed else ['existing', 'existing-data'],
            ('Cluster security group', 'Security group preparation'): ['managed' if managed else 'existing'],
            ('Cluster security group', 'Security groups'): ['c', '1'] if new else ['1'],
            ('EFS mount target subnets', 'EFS mount-target subnets'): ['1,2,3'],
            ('WAL file system security group', 'Security group preparation'): ['managed' if managed else 'existing'],
            ('WAL file system security group', 'Security groups'): ['c', '1'] if new else ['1'],
            ('Console subnet', 'Console subnet'): [] if new else ['1'],
            ('Console subnet', 'Where should the EC2 Console run?'): ['reuse'] if new else [],
            ('Console security group', 'How will you prepare the Console security group?'): ['existing'],
            ('Console security group', 'Select Console security group'): ['c', 'sg-console'],
            ('Console SSH key pair', 'Select SSH key pair (private key stays with you)'): ['existing-key'],
            ('Console SSH key pair', 'How will you provide the Console SSH key?'): ['existing'],
            ('Console Web UI access', 'How will you open Console?'): [
                'public-ssh' if public_console else 'private' if new else 'url'],
            ('Kafka cluster IAM role', 'How should Kafka get its IAM role?'): ['new' if new else 'existing'],
            ('Kafka cluster IAM role', 'Select Role'): [] if new else ['existing-broker'],
            ('Console IAM role', 'How should AutoMQ Console get its IAM role?'): ['new'] if new else [],
            ('Console IAM role', 'Select Role'): [] if new else ['existing-console'],
            ('Review and prepare the deployment', 'How will you run this deployment?'): ['later'],
        }
        home = dict(fixture()['home'], clientId='test-id', clientSecret='test-secret')
        config = base64.b64encode(json.dumps(home).encode()).decode()
        command = f'docker run -e CONFIG={config} -e CLOUD_PROVIDER=aws automq.azurecr.io/automq/automq-byoc-console:8.4.13-aws'
        public_dns = {'hostedZoneId': 'ZPUBLIC', 'crossAccountRole': 'arn:aws:iam::999999999999:role/dns'}
        with tempfile.TemporaryDirectory() as tmp, patch('setup.read_home_command', return_value=command), \
                patch('home.prepare_public_dns', return_value=public_dns) as home_dns, \
                patch('getpass.getpass', return_value='test-password-long'), \
                patch('eks_endpoint_access.current_public_ipv4', return_value='8.8.4.4'):
            output = Path(tmp) / 'bundle'
            ui = ScenarioUI(inventory, choose)
            wizard = AWSWizard(output, ui, aws_factory=lambda _: inventory, home_reader=lambda _: {'available': True})
            if public_console:
                with patch.object(wizard, 'console_web', side_effect=KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        wizard.run(persist=True)
                wizard = AWSWizard(output, ui, aws_factory=lambda _: inventory, resume=True)
                wizard.run(persist=True, resume=True)
            else:
                wizard.run()
            body = json.loads((output / 'cluster-request.json').read_text())
            review = json.loads((output / 'review.json').read_text())
            console_policy = json.loads((output / 'console-role-policy.json').read_text())
            plan = json.loads((output / 'deployment-preparation' / 'preparation-plan.json').read_text())
            role_names = [f'automq-setup-{RUN}-{purpose}' for purpose in ('cluster-role', 'console-role')] if new else inventory.roles
            spec = body['spec']
            if not managed:
                self.assertEqual(spec['fileSystemForFsWal']['securityGroups'], ['sg-efs'])
            self.assertEqual('arn:aws:s3:::automq-data-*' in resources_for(console_policy, 's3:CreateBucket'), managed)
            self.assertEqual(bool(grants_for(console_policy, 'ec2:CreateSecurityGroup')), managed)
            self.assertEqual(spec['instanceRole'], role_names[0])
            self.assertEqual([x['subnet'] for x in spec['networks']], ['subnet-a', 'subnet-b', 'subnet-c'])
            self.assertEqual(spec['fileSystemForFsWal']['subnetIds'], ['subnet-a', 'subnet-b', 'subnet-c'])
            self.assertEqual((output / 'install-console.sh').exists(), new)
            self.assertTrue((output / 'generate-curl.sh').is_file())
            self.assertFalse((output / 'prepare-s3-endpoint.sh').exists())
            for role, purpose in zip(role_names, ('cluster-role', 'console-role')):
                authorization = (output / f'authorize-{purpose}.sh').read_text()
                self.assertIn('aws iam attach-role-policy', authorization)
                self.assertIn(f'--role-name {role} --policy-arn', authorization)
            if managed:
                self.assertEqual(spec['dnsZoneType'], 'PUBLIC')
                self.assertEqual(spec['dataBuckets'], [])
                self.assertNotIn('securityGroups', spec)
                self.assertEqual(body['features']['inboundRules'], [
                    {'listenerName': 'PLAINTEXT', 'cidrs': ['10.0.0.0/16']}
                ])
                self.assertNotIn('securityGroups', spec['fileSystemForFsWal'])
                home_dns.assert_called_once()
                report = (output / 'network-preflight.md').read_text()
                self.assertIn('Public DNS internet access from Kafka', report)
                self.assertIn('does not prove outbound internet access', report)
            else:
                self.assertEqual(spec['dnsZone'], inventory.zone)
                self.assertEqual(spec['dataBuckets'], [{'bucketName': inventory.bucket}])
                self.assertEqual(spec['securityGroups'], ['sg-broker'])
                self.assertEqual(spec['fileSystemForFsWal']['securityGroups'], ['sg-efs'])
                self.assertNotIn('inboundRules', body['features'])
                home_dns.assert_not_called()
            self.assertEqual(review['vpcServiceAccess']['s3MissingRouteTables'], [])
            self.assertEqual(review['vpcServiceAccess']['s3Gateways'][0]['VpcEndpointId'], 'vpce-existing')
            if new:
                launch = (output / 'prepare-console-ec2.sh').read_text()
                self.assertIn(f'instance-profile/{role_names[1]}', launch)
                for planned_role, name in zip(plan['roles'], role_names):
                    self.assertTrue(planned_role['create'])
                    self.assertEqual(planned_role['instanceProfile']['arn'], f'arn:aws:iam::{ACCOUNT}:instance-profile/{name}')
                if public_console:
                    self.assertEqual(review['consoleAccess'], {'mode': 'public-ssh', 'sourceCidr': '8.8.4.4/32'})
                    self.assertEqual(review['configurationSummary']['consoleSubnet'], 'subnet-b')
                    self.assertIn('--subnet-id subnet-b', launch)
                    self.assertIn('--associate-public-ip-address', launch)
                    self.assertIn('prepare-console-security-group.sh', launch)
                    self.assertNotIn('--key-name existing-key', launch)
                else:
                    self.assertIn('--subnet-id subnet-a', launch)
                    self.assertIn('--key-name existing-key', launch)
                self.assertCountEqual(inventory.applied, [
                    'prepare-private-zone.sh', 'prepare-data-bucket.sh', 'prepare-cluster-sg.sh',
                    'prepare-fs-sg.sh', 'prepare-console-sg.sh', 'prepare-s3-endpoint.sh',
                ])
                self.assertFalse((output / 'prepare-subnet.sh').exists())
            else:
                self.assertIn(POLICY, json.dumps(console_policy))
                self.assertEqual(inventory.applied, [])
                self.assertFalse(list(output.glob('prepare-*.sh')))

    def test_select_existing_resources(self):
        self.run_scenario()

    def test_prepare_missing_resources_and_refresh(self):
        self.run_scenario(new=True)

    def test_public_console_resumes_before_web_access_and_exports_the_default_subnet(self):
        self.run_scenario(new=True, public_console=True)

    def test_public_console_default_ignores_a_remembered_private_kafka_subnet(self):
        inventory = ResourceInventory(new=False)
        inventory.public_subnet = 'subnet-b'
        for kafka_subnets in (inventory.subnets[:2], inventory.subnets[:1]):
            with self.subTest(shared_public=len(kafka_subnets) > 1), tempfile.TemporaryDirectory() as temp:
                messages = []
                answers = iter(['', 'subnet-b'])
                ui = UI(read=lambda _: next(answers), show=messages.append)
                wizard = AWSWizard(Path(temp) / 'out', ui)
                wizard.aws = inventory
                wizard.state.update(vpc=VPC, subnets=kafka_subnets, node_count=3,
                                    _multi_choices={'Public subnet for Console': [inventory.subnets[0]]})
                selected = wizard.discover_public_console_subnet()
                self.assertEqual(selected['SubnetId'], 'subnet-b')
                self.assertIsNone(next(answers, None), 'stale selection must require explicit input')
                self.assertNotIn('subnet-a', '\n'.join(messages))
                self.assertEqual('Selected Kafka subnet' in '\n'.join(messages), len(kafka_subnets) > 1)

    def test_reuse_console_and_network_with_cmp_managed_dependencies(self):
        self.run_scenario(managed=True)
