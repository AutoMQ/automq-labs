import base64
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from core import AWS, AWSReadError, Back, SetupError, policies, request_body, write_private
from deployment_preparation import PreparationError
from model import estimated_node_count, filesystem, listeners
from eks import check_evidence, scheduling, trust, validate_cluster
from eks_console import generate_eks_console
from flows import AWSWizard
from i18n import tr, use_language
from setup import UI
from test_setup import fixture


def cluster():
    return {'name':'test-eks','arn':'arn:aws:eks:us-east-1:123456789012:cluster/test-eks','status':'ACTIVE','version':'1.33',
        'resourcesVpcConfig':{'vpcId':'vpc-123','subnetIds':['subnet-123']},'accessConfig':{'authenticationMode':'API'},
        'identity':{'oidc':{'issuer':'https://oidc.eks.us-east-1.amazonaws.com/id/TEST'}}}


def evidence():
    return {'clusterArn':cluster()['arn'],'nodes':{'items':[{'metadata':{'name':'node'},'status':{'conditions':[{'type':'Ready','status':'True'}]}}]},
        'daemonsets':{'items':[{'metadata':{'name':'aws-node'},'status':{'numberReady':1,'desiredNumberScheduled':1}}]},
        'deployments':{'items':[{'metadata':{'name':name},'status':{'availableReplicas':1}} for name in ['aws-load-balancer-controller','ebs-csi-controller','efs-csi-controller']]},
        'storageclasses':{'items':[{'metadata':{'name':x},'provisioner':'ebs.csi.aws.com','volumeBindingMode':'WaitForFirstConsumer','parameters':{'tagSpecification_1':'automqVendor=automq','encrypted':'true' if x.endswith('encrypted') else 'false'}} for x in ['automq-disk-eks-gp3','automq-disk-eks-gp3-encrypted']]},
        'drivers':{'items':[{'metadata':{'name':x}} for x in ['ebs.csi.aws.com','efs.csi.aws.com']]}}


class CompleteModelTests(unittest.TestCase):
    def test_managed_eks_configuration_checks_each_selected_zone(self):
        with tempfile.TemporaryDirectory() as temp:
            output = []
            wizard = AWSWizard(Path(temp) / 'out', UI(show=output.append))
            wizard.state.update(eks=cluster(), home={'region': 'us-east-1'}, capacity_mode='managed',
                                nodegroup={'nodegroupName': 'group'}, instance_type='m7g.xlarge',
                                node_count=3, schedule='{}', wal='S3WAL',
                                subnets=[{'AvailabilityZone': 'us-east-1a'}])

            def node(zone, index):
                return {
                    'metadata': {'name': f'{zone}-{index}', 'labels': {
                        'eks.amazonaws.com/nodegroup': 'group', 'node.kubernetes.io/instance-type': 'm7g.xlarge',
                        'topology.kubernetes.io/zone': zone}},
                    'spec': {'taints': [], 'unschedulable': False},
                    'status': {'conditions': [{'type': 'Ready', 'status': 'True'}]},
                }

            snapshot = {'nodes': {'items': [node(f'us-east-1{az}', 0) for az in 'abc']}}
            with self.assertRaisesRegex(SetupError, 'us-east-1a: 1 eligible Ready nodes, 3 needed'):
                wizard.check_managed_kafka_placement(snapshot)
            with patch.object(wizard, 'manual_fields') as confirm:
                result = wizard.manual_eks_checks(cluster(), 'automq-eks', False)
            self.assertTrue(result['userConfirmed'])
            self.assertIn('at least 3 eligible Ready nodes in each selected availability zone (us-east-1a)',
                          '\n'.join(confirm.call_args.args[2]))

            snapshot['nodes']['items'].extend(node('us-east-1a', index) for index in (1, 2))
            self.assertTrue(wizard.check_managed_kafka_placement(snapshot))
            self.assertNotIn('us-east-1a: 3 eligible Ready nodes, 3 needed', output)

    def test_custom_tags_skip_or_explain_how_to_fix_bad_input(self):
        with tempfile.TemporaryDirectory() as temp:
            for index, (raw, error) in enumerate([
                ('', None),
                ('{"name":', 'column'),
                ('{"name":"Team"}', 'Tag 1 needs a non-empty name and value'),
                ('{"name":"Team","name":"Dept","value":"dev"}', "field 'name' appears twice"),
                ('Team platform', 'needs an equals sign'),
                ('Team=', 'needs a non-empty name and value'),
                ('[{"name":"Team","value":"a"},{"name":"Team","value":"b"}]', 'Rename or remove the duplicate'),
                ('{"name":"automq-owned","value":"dev"}', 'Rename it'),
                ('AWS:Key=dev', 'reserved prefix'),
                ('Team=AWS:value', 'Enter a different value'),
                ('Team=pla#tform', 'remove'),
                ('Team=' + 'a' * 257, '256 characters'),
            ]):
                with self.subTest(index=index):
                    messages = []
                    answers = iter([raw, 'Environment=dev,Team=platform'])
                    ui = UI(lambda _: next(answers), messages.append)
                    wizard = AWSWizard(Path(temp) / str(index), ui)
                    wizard.custom_tags()
                    if error:
                        self.assertIn(error, '\n'.join(messages))
                        self.assertIn(raw, messages)
                        self.assertEqual(wizard.state['tags'], [
                            {'name': 'Environment', 'value': 'dev'},
                            {'name': 'Team', 'value': 'platform'},
                        ])
                    else:
                        self.assertEqual(wizard.state['tags'], [])

    def test_ec2_client_network_sets_the_kafka_listener_source_ranges(self):
        from resources import sg_rules

        vpc_cidr = '10.0.0.0/16'
        cases = [
            (['vpc'], [vpc_cidr]),
            (['other', '10.20.0.0/16, 10.30.0.0/16'], ['10.20.0.0/16', '10.30.0.0/16']),
        ]
        for inputs, expected in cases:
            with self.subTest(location=inputs[0]), tempfile.TemporaryDirectory() as temp:
                answers = iter(inputs)
                wizard = AWSWizard(Path(temp) / 'bundle', UI(lambda _: next(answers), lambda _: None))
                wizard.state.update(fixture(), deploy_type='IAAS', listeners=listeners(['plaintext'], ['sasl']))
                wizard.state['vpc']['CidrBlock'] = vpc_cidr
                wizard.client_network()

                self.assertEqual(wizard.state['client_cidrs'], expected)
                for cidr in expected:
                    self.assertIn((9102, cidr, 'SASL_PLAINTEXT client access'), sg_rules(wizard.state))
                body = request_body(wizard.state)
                self.assertEqual([rule['cidrs'] for rule in body['features']['inboundRules']], [expected])

    def test_capacity_limits(self):
        self.assertEqual(filesystem(200,'ONTAP_V2')['fileSystemCount'],2)
        self.assertEqual(filesystem(2500,'ONTAP_V2')['throughputMiBpsPerFileSystem'],768)
        self.assertEqual(filesystem(1,'EFS_PROVISIONED')['throughputMiBpsPerFileSystem'],11)
        for value,kind in [(9601,'ONTAP_V2'),(407,'EFS_PROVISIONED')]:
            with self.assertRaises(SetupError): filesystem(value,kind)

    def test_cluster_capacity_uses_read_write_and_concurrent_replay(self):
        instance = {'cpu': 4, 'bandwidthMiBps': 240, 'directWriteMiBps': 40}
        self.assertEqual(estimated_node_count(instance, 'S3WAL', 10, 10, 0, 3), 3)
        self.assertEqual(estimated_node_count(instance, 'S3WAL', 10, 700, 0, 3), 6)
        self.assertEqual(estimated_node_count(instance, 'S3WAL', 10, 10, 700, 3), 6)
        self.assertEqual(estimated_node_count(instance, 'S3WAL', 170, 10, 0, 3), 6)
        self.assertIsNone(estimated_node_count(instance, 'S3WAL', 10, 1e308, 0, 3))

    def test_invalid_replay_rate_reopens_only_that_field(self):
        with tempfile.TemporaryDirectory() as temp:
            messages = []
            answers = iter(['20', 'NaN', '4'])
            wizard = AWSWizard(Path(temp) / 'bundle', UI(lambda _: next(answers), messages.append))
            wizard.read_peak()
            self.assertEqual(wizard.state['read_peak'], 20.0)
            self.assertEqual(wizard.state['replay_peak'], 4.0)
            self.assertEqual(messages.count('Peak Kafka read rate across all consumer groups (MiB/s)'), 1)
            self.assertEqual(messages.count('Additional concurrent replay read rate (MiB/s, optional)'), 2)
            self.assertIn('Enter a finite rate of 0 or more in MiB/s, such as 20.', messages)

    def test_remote_write_rejects_invalid_port_and_does_not_repeat_credentials(self):
        with tempfile.TemporaryDirectory() as temp:
            messages = []
            valid = 'https://metrics.example.com:9090/api/v1/write'
            answers = iter(['https://metrics.example.com:abc', 'https://metrics.example.com:65536',
                            'https://operator:do-not-echo@metrics.example.com/api/v1/write', valid, ''])
            wizard = AWSWizard(Path(temp) / 'bundle', UI(lambda _: next(answers), messages.append))
            wizard.state['metrics_auth'] = 'noauth'
            wizard.metrics_target()
            self.assertEqual(wizard.state['metrics']['endPoint'], valid)
            self.assertEqual(sum(line.startswith('Enter the complete HTTP or HTTPS remote write URL') for line in messages), 3)
            self.assertNotIn('do-not-echo', '\n'.join(messages))

    def test_subnet_picker_explains_impossible_az_count_before_collecting_selections(self):
        base = {'AvailabilityZone': 'us-east-1a', 'VpcId': 'vpc-123', 'AvailableIpAddressCount': 100,
                'State': 'available'}

        class Inventory:
            region = 'us-east-1'

            def read(self, service, operation, *args):
                assert (service, operation) == ('ec2', 'describe-subnets')
                return {'Subnets': [
                    dict(base, SubnetId='subnet-1', CidrBlock='10.0.1.0/24'),
                    dict(base, SubnetId='subnet-2', CidrBlock='10.0.2.0/24'),
                    dict(base, SubnetId='subnet-3', CidrBlock='10.0.3.0/24'),
                ]}

        with tempfile.TemporaryDirectory() as temp:
            messages = []
            wizard = AWSWizard(Path(temp) / 'bundle', UI(lambda _: 'b', messages.append))
            wizard.aws = Inventory()
            wizard.state['vpc'] = {'VpcId': 'vpc-123'}
            with self.assertRaises(Back):
                wizard.subnets('Kafka node subnets', 3)
            self.assertIn('eligible subnets in only 1 availability zones. This step needs 3.', '\n'.join(messages))
            self.assertNotIn('_multi_choices', wizard.state)

    def test_eks_subnet_steps_retry_invalid_zone_coverage_and_nat_before_advancing(self):
        subnet_rows = [
            {'SubnetId': f'subnet-{index}', 'AvailabilityZone': 'us-east-1' + zone, 'VpcId': 'vpc-123',
             'CidrBlock': f'10.0.{index}.0/24', 'AvailableIpAddressCount': 100, 'State': 'available'}
            for index, zone in enumerate('aabc', 1)
        ]

        class Inventory:
            region = 'us-east-1'

            def read(self, service, operation, *args):
                assert service == 'ec2'
                if operation == 'describe-subnets':
                    return {'Subnets': subnet_rows}
                if operation == 'describe-vpc-attribute':
                    return {args[-1][0].upper() + args[-1][1:]: {'Value': True}}
                if operation == 'describe-route-tables':
                    return {'RouteTables': [
                        {'RouteTableId': 'rtb-private', 'Associations': [{'Main': True}], 'Routes': [
                            {'DestinationCidrBlock': '0.0.0.0/0', 'State': 'active', 'NatGatewayId': 'nat-test'},
                        ]},
                        {'RouteTableId': 'rtb-public',
                         'Associations': [{'SubnetId': 'subnet-1'}, {'SubnetId': 'subnet-nat'}], 'Routes': [
                            {'DestinationCidrBlock': '0.0.0.0/0', 'State': 'active', 'GatewayId': 'igw-test'},
                        ]},
                    ]}
                if operation == 'describe-nat-gateways':
                    return {'NatGateways': [
                        {'NatGatewayId': 'nat-test', 'VpcId': 'vpc-123', 'State': 'available',
                         'ConnectivityType': 'public', 'SubnetId': 'subnet-nat'},
                    ]}
                raise AssertionError((operation, args))

        with tempfile.TemporaryDirectory() as temp:
            messages = []
            # Bulk route lookup unavailable, individual selection recheck remains mandatory.
            from endpoints import inspect_eks_subnet_nat
            def partial(aws, vpc, ids):
                if len(ids) == 4:
                    raise SetupError('Incomplete bulk NAT inventory')
                return inspect_eks_subnet_nat(aws, vpc, ids)
            guard = patch('endpoints.inspect_eks_subnet_nat', side_effect=partial)
            guard.start()
            self.addCleanup(guard.stop)
            answers = iter(['1,2,3', '1,3,4', '2,3,4', '1', '2', '3'])
            wizard = AWSWizard(Path(temp) / 'bundle', UI(lambda _: next(answers), messages.append))
            wizard.state.update(vpc={'VpcId': 'vpc-123', 'State': 'available'}, deploy_type='K8S',
                                az_count=3, sizing_mode='quick', console_eks=cluster())
            wizard.aws = Inventory()

            wizard.network()
            self.assertEqual(wizard.state['subnets'], subnet_rows[1:])
            output = '\n'.join(messages)
            self.assertIn('Incomplete bulk NAT inventory', output)
            self.assertIn('The 3 selected subnets cover 2 availability zones.', output)
            self.assertIn('Current/default: 1,2,3', output)
            self.assertIn('Current/default: 1,3,4', output)
            self.assertIn('Route table rtb-public has no active IPv4 default route to a public NAT gateway for EKS subnets subnet-1.', output)

            messages.clear()
            with patch('eks_console.check_console_capacity', side_effect=[SetupError('Console needs more memory'), None]) as capacity:
                wizard.console_eks_subnets()
            self.assertEqual(wizard.state['console_eks_subnets'], [subnet_rows[2]])
            self.assertEqual([call.args[2] for call in capacity.call_args_list], [[subnet_rows[1]], [subnet_rows[2]]])
            output = '\n'.join(messages)
            self.assertIn('These subnets use an Internet Gateway.', output)
            self.assertIn('Console needs more memory', output)
            self.assertIn('Current/default: 2', output)
            self.assertNotIn('Confirm that a node in the selected zones', output)
            self.assertIsNone(next(answers, None))

    def test_quick_start_asks_for_writes_only_after_selecting_filesystem_wal(self):
        with tempfile.TemporaryDirectory() as temp:
            answers = iter(['1', '', '2', '3', '10', 'yes'])
            wizard = AWSWizard(Path(temp) / 'bundle', UI(lambda _: next(answers), lambda _: None))
            wizard.state.update(deploy_type='K8S', az_count=3)
            wizard.sizing()
            self.assertFalse(wizard.node_enabled('peak'))
            self.assertFalse(wizard.node_enabled('read_peak'))
            wizard.wal()
            self.assertEqual(wizard.state['wal'], 'S3WAL')
            self.assertNotIn('peak', wizard.state)

            wizard.wal()
            wizard.fs_type()
            self.assertEqual(wizard.state['node_count'], 3)
            self.assertEqual(wizard.state['filesystem'], filesystem(10, 'EFS_PROVISIONED'))
            self.assertNotIn('read_peak', wizard.state)

    def test_wal_menu_explains_unavailable_choices_before_selection(self):
        cases = [
            ('K8S', 1, 100, None, None),
            ('IAAS', 1, 100, None, None),
            ('K8S', 3, 406.4, 'File system WAL with EFS', None),
            ('K8S', 3, 500, None, 406.4),
            ('IAAS', 3, 100, 'Shared file system WAL', None),
            ('IAAS', 3, 9600, 'File system WAL with FSx for NetApp ONTAP', 406.4),
            ('IAAS', 3, 9601, None, 9600),
        ]
        with tempfile.TemporaryDirectory() as temp:
            for lang in ('en', 'zh-CN'):
                for deploy, zones, peak, filesystem_label, limit in cases:
                    with self.subTest(lang=lang, deploy=deploy, zones=zones, peak=peak), use_language(lang):
                        messages = []
                        directory = Path(temp) / f'{lang}-{deploy}-{zones}-{peak}'
                        wizard = AWSWizard(directory, UI(lambda _: '3' if filesystem_label else '2', messages.append))
                        wizard.state.update(deploy_type=deploy, az_count=zones, peak=peak)
                        wizard.wal()

                        hint = ' '.join(messages[:messages.index(tr('WAL storage'))])
                        ebs = tr('{0} (recommended)', 'EBS WAL') if zones == 1 else 'EBS WAL'
                        self.assertIn(f'1. {ebs} · ' + tr('P99 < 10 ms · one fixed 20 GiB volume per node'), messages)
                        self.assertIn('2. S3 WAL · ' + tr('500 ms+ · no separate disk'), messages)
                        if filesystem_label:
                            expected = ('EFS P50 20–50 ms · FSxN P99 ≈ 10 ms'
                                        if filesystem_label == 'Shared file system WAL' else 'P50 20–50 ms · shared storage'
                                        if 'EFS' in filesystem_label else 'P99 ≈ 10 ms · shared storage')
                            self.assertIn(f'3. {tr(filesystem_label)} · {tr(expected)}', messages)
                            self.assertEqual(wizard.state['wal'], 'FSWAL')
                        else:
                            self.assertFalse(any(line.startswith('3. ') for line in messages))
                            self.assertEqual(wizard.state['wal'], 'S3WAL')
                        if zones == 1:
                            self.assertIn(tr('Kafka cluster availability zones'), hint)
                            self.assertIn(tr('Three AZs'), hint)
                        if limit:
                            self.assertIn(f'{limit} MiB/s', hint)
                            self.assertIn(tr('Kafka peak write rate'), hint)
                        if deploy == 'K8S' and zones == 3:
                            self.assertIn('Amazon EFS', hint)
                            self.assertIn('FSx for NetApp ONTAP', hint)
                            self.assertIn(tr('Kafka cluster deployment'), hint)
                            self.assertIn('EC2', hint)

    def test_filesystem_step_explains_only_the_selected_type(self):
        cases = [
            ('K8S', 1, [], 'EFS_PROVISIONED', 'EFS', 'FSx', '10 MiB/s'),
            ('IAAS', 1, ['1'], 'EFS_PROVISIONED', 'EFS', 'FSx', '10 MiB/s'),
            ('IAAS', 1, ['2'], 'ONTAP_V2', 'FSx for NetApp ONTAP', 'EFS', '150 MiB/s'),
            ('IAAS', 500, [], 'ONTAP_V2', 'FSx for NetApp ONTAP', 'EFS', '150 MiB/s'),
        ]
        with tempfile.TemporaryDirectory() as temp:
            for lang in ('en', 'zh-CN'):
                for deploy_type, peak, inputs, kind, name, other, limit in cases:
                    with self.subTest(lang=lang, deploy_type=deploy_type, name=name, peak=peak), use_language(lang):
                        answers = iter([*inputs, 'yes'])
                        messages = []
                        directory = Path(temp) / f'{lang}-{deploy_type}-{kind}-{peak}'
                        wizard = AWSWizard(directory, UI(lambda _: next(answers), messages.append))
                        wizard.state.update(deploy_type=deploy_type, peak=peak)
                        wizard.fs_type()

                        plan = wizard.state['filesystem']
                        self.assertEqual(plan['fileSystemType'], kind)
                        preview = tr('Planned file systems: {0} · Throughput per file system: {1} MiB/s',
                                     plan['fileSystemCount'], plan['throughputMiBpsPerFileSystem'])
                        if deploy_type == 'K8S':
                            self.assertEqual(messages[0], tr('Amazon EFS is the only file system AutoMQ supports for Kafka WAL on EKS.'))
                            self.assertEqual(plan['fileSystemCount'], 1)
                        explanation = messages[messages.index(preview) + 1]
                        self.assertIn(name, explanation)
                        self.assertIn(limit, explanation)
                        self.assertNotIn(other, explanation)

    def test_security_combinations(self):
        self.assertEqual(len(listeners(['plaintext','tls'],['sasl','anonymous','mtls'])),4)
        for t,a in [(['tls'],['anonymous']),(['plaintext'],['mtls']),(['tls'],[])]:
            with self.assertRaises(SetupError): listeners(t,a)

    def test_authentication_options_follow_transport(self):
        cases = [
            (['plaintext'], '', ['anonymous'], 'can connect without credentials', 'Anonymous'),
            (['plaintext'], '1', ['sasl'], 'Mutual TLS', 'Anonymous'),
            (['tls'], '', ['sasl'], 'Anonymous', 'Mutual TLS'),
            (['plaintext', 'tls'], '', ['sasl'], 'SASL', None),
            (['plaintext'], '2', ['anonymous'], 'Mutual TLS', 'Anonymous'),
            (['tls'], '2', ['mtls'], 'Anonymous', 'Mutual TLS'),
            (['plaintext', 'tls'], '2,3', ['anonymous', 'mtls'], 'SASL', None),
        ]
        with tempfile.TemporaryDirectory() as temp:
            for transport, selection, auth, hint, single_mode_label in cases:
                with self.subTest(transport=transport, selection=selection):
                    messages = []
                    directory = Path(temp) / '-'.join(transport) / (selection or 'default')
                    wizard = AWSWizard(directory, UI(lambda _: selection, messages.append))
                    wizard.state['transport'] = transport
                    wizard.authentication()

                    title_position = messages.index('Kafka authentication')
                    self.assertIn(hint, ' '.join(messages[:title_position]))
                    if single_mode_label:
                        options = [line for line in messages[title_position:] if line.startswith(('1. ', '2. ', '3. '))]
                        self.assertEqual(len(options), 2)
                        self.assertIn(single_mode_label, options[1])
                    self.assertEqual(wizard.state['auth'], auth)
                    self.assertEqual(wizard.state['listeners'], listeners(transport, auth))

    def test_dns_menu_explains_tls_material_before_selection(self):
        with tempfile.TemporaryDirectory() as temp:
            messages = []
            wizard = AWSWizard(Path(temp) / 'bundle', UI(lambda _: '2', messages.append))
            wizard.state.update(transport=['tls'], auth=['mtls'])
            wizard.dns_mode()

            hint = ' '.join(messages[:messages.index('DNS mode')])
            self.assertIn('a VPC associated with that zone', hint)
            self.assertIn('resolve Kafka names through public DNS', hint)
            self.assertIn('network routes and security rules', hint)
            self.assertIn('server certificate chain and private key', hint)
            self.assertIn('AutoMQ Console requests the server certificate', hint)
            self.assertIn('client CA bundle with either DNS mode', hint)
            self.assertEqual(wizard.state['dns_mode'], 'public')

    def test_private_dns_filters_single_label_zones_only_for_tls(self):
        zones = {'Z-SINGLE': 'demo-private.', 'Z-TLS': 'demo-private.internal.'}

        class AWS:
            region = 'us-east-1'

            def read(self, service, operation, *args):
                if operation == 'list-hosted-zones-by-vpc':
                    return {'HostedZoneSummaries': [
                        {'HostedZoneId': zone_id, 'Name': name} for zone_id, name in zones.items()
                    ]}
                if operation == 'get-hosted-zone':
                    zone_id = args[-1]
                    return {'HostedZone': {'Id': zone_id, 'Name': zones[zone_id], 'Config': {'PrivateZone': True}},
                            'VPCs': [{'VPCId': 'vpc-123', 'VPCRegion': self.region}]}
                if operation == 'list-tags-for-resources':
                    return {'ResourceTagSets': [{'ResourceId': zone_id, 'Tags': []} for zone_id in args[3:]]}
                return {'ResourceTagSet': {'Tags': []}}

        with tempfile.TemporaryDirectory() as temp:
            for transport, expected in [('plaintext', 'Z-SINGLE'), ('tls', 'Z-TLS')]:
                with self.subTest(transport=transport):
                    messages = []
                    wizard = AWSWizard(Path(temp) / transport, UI(lambda _: '1', messages.append))
                    wizard.state.update(name='demo', dns_mode='private', transport=[transport], vpc={'VpcId': 'vpc-123'})
                    wizard.aws = AWS()
                    wizard.dns()

                    self.assertEqual(wizard.state['zone']['Id'], expected)
                    if transport == 'tls':
                        self.assertTrue(any('at least two labels' in message for message in messages))
                        self.assertNotIn('Z-SINGLE', '\n'.join(messages))

    def test_private_dns_lists_customer_zones_and_guides_an_empty_list(self):
        account = '123456789012'
        zones = {
            'ZAWS': ('eks.us-east-1.amazonaws.com.', {'OwningService': 'eks.amazonaws.com'}),
            'ZEXTERNAL': ('other.internal.', {'OwningAccount': '432109876543'}),
            'ZCMP': ('managed.automq.private.', {'OwningAccount': account}),
            'ZDEFAULT': ('older.automq.private.', {'OwningAccount': account}),
            'ZCUSTOMER': ('aaa.internal.', {'OwningAccount': account}),
            'ZTEST': ('demo.automq.internal.', {'OwningAccount': account}),
        }

        class AWS:
            region = 'us-east-1'

            def __init__(self, case):
                self.case = case
                self.read_batches = []
                self.selected = []

            def read(self, service, operation, *args):
                if operation == 'list-hosted-zones-by-vpc':
                    return {'HostedZoneSummaries': [
                        {'HostedZoneId': zone_id, 'Name': name, 'Owner': owner}
                        for zone_id, (name, owner) in zones.items()
                        if self.case != 'empty' or zone_id in ('ZAWS', 'ZCMP')
                    ]}
                if operation == 'list-tags-for-resources':
                    self.read_batches.append(args[3:])
                    if self.case == 'denied':
                        raise AWSReadError(service, operation, 'AccessDenied', 'aws route53 list-tags-for-resources --resource-type hostedzone --resource-ids ZTEST')
                    return {'ResourceTagSets': [
                        {'ResourceId': zone_id, 'Tags': [{'Key': 'automqVendor', 'Value': 'automq'}] if zone_id == 'ZCMP' else []}
                        for zone_id in args[3:]
                    ]}
                if operation == 'get-hosted-zone':
                    zone_id = args[-1]
                    self.selected.append(zone_id)
                    return {'HostedZone': {'Id': zone_id, 'Name': zones[zone_id][0], 'Config': {'PrivateZone': True}},
                            'VPCs': [{'VPCId': 'vpc-123', 'VPCRegion': self.region}]}
                if operation == 'list-tags-for-resource':
                    return {'ResourceTagSet': {'Tags': []}}
                raise AssertionError(operation)

        for case, answer in [('verified', '1'), ('denied', 'ZTEST'), ('empty', 'b')]:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                messages = []
                zone_answers = ('d', '', answer) if case == 'denied' else (answer,)
                if case == 'empty':
                    zone_answers += ('b',)
                answers = iter(('reuse', *zone_answers))
                wizard = AWSWizard(Path(temp) / 'bundle', UI(lambda _: next(answers), messages.append))
                wizard.state.update(name='demo', account=account, dns_mode='private', vpc={'VpcId': 'vpc-123'})
                wizard.aws = AWS(case)
                if case == 'empty':
                    with self.assertRaises(Back):
                        wizard.dns()
                    self.assertEqual(wizard.aws.selected, [])
                    self.assertTrue(any('No private hosted zones are available' in line for line in messages))
                    self.assertTrue(any('Have the wizard create a private hosted zone' in line for line in messages))
                else:
                    wizard.dns()
                    self.assertEqual(wizard.aws.selected, ['ZTEST'])
                menu = '\n'.join(line for line in messages if line[:1].isdigit())
                self.assertNotIn('ZAWS', menu)
                self.assertTrue(all('ZAWS' not in batch and 'ZEXTERNAL' not in batch for batch in wizard.aws.read_batches))
                if case == 'verified':
                    self.assertIn('1. demo.automq.internal. | ZTEST · Matches this Kafka cluster name', menu)
                    self.assertIn('3. older.automq.private. | ZDEFAULT · AutoMQ default domain', menu)
                    self.assertNotIn('ZEXTERNAL', menu)
                    self.assertIn('Zone owned by another account', '\n'.join(messages))
                    self.assertNotIn('ZCMP', menu)
                if case == 'denied':
                    self.assertIn('ZTEST · Matches this Kafka cluster name · Tags to verify after selection', menu)
                    self.assertIn('aws route53 list-tags-for-resources', '\n'.join(messages))

    def test_nlb_menu_excludes_subnets_without_capacity(self):
        with tempfile.TemporaryDirectory() as temp:
            messages = []
            wizard = AWSWizard(Path(temp) / 'bundle', UI(lambda _: '1', messages.append))
            node_subnet = dict(fixture()['subnet'], VpcId='vpc-123', State='available',
                               AvailableIpAddressCount=7, CidrBlock='10.0.1.0/24')
            other_subnet = dict(node_subnet, SubnetId='subnet-eligible', AvailableIpAddressCount=8)
            other_zone = dict(other_subnet, SubnetId='subnet-outside', AvailabilityZone='us-east-1b')
            wizard.state.update(subnets=[node_subnet], az_count=1, vpc=fixture()['vpc'])
            with patch.object(wizard, 'aws', create=True) as aws, patch('flows.validate_network') as validate:
                aws.read.return_value = {'Subnets': [node_subnet, other_subnet, other_zone]}
                wizard.lb_subnets()

            menu = messages.index('NLB subnets')
            self.assertIn(node_subnet['SubnetId'], ' '.join(messages[:menu]))
            self.assertIn('8 free IP addresses', ' '.join(messages[:menu]))
            self.assertNotIn('Kafka NLB subnets', messages)
            self.assertNotIn(other_zone['SubnetId'], ' '.join(messages[menu:]))
            self.assertEqual(wizard.state['lb_subnets'], [other_subnet])
            validate.assert_called_once_with(aws, wizard.state['vpc'], other_subnet, min_ips=8)

    def test_back_from_automatic_filesystem_confirmation_returns_to_wal(self):
        with tempfile.TemporaryDirectory() as temp:
            answers = iter(['3', 'b', '2'])
            wizard = AWSWizard(Path(temp) / 'bundle', UI(lambda _: next(answers), lambda _: None))
            wizard.state.update(deploy_type='K8S', az_count=3, peak=1)
            wizard.nodes = ['wal', 'fs_type']
            state = wizard.run()

            self.assertEqual(state['wal'], 'S3WAL')
            self.assertNotIn('filesystem', state)

    def test_back_from_public_dns_confirmation_returns_to_dns_mode(self):
        with tempfile.TemporaryDirectory() as temp:
            answers = iter(['2', 'b', '1'])
            wizard = AWSWizard(Path(temp) / 'bundle', UI(lambda _: next(answers), lambda _: None))
            wizard.nodes = ['dns_mode', 'dns']
            with patch('setup.Wizard.dns') as private_dns, patch('home.prepare_public_dns') as public_dns:
                state = wizard.run()

            self.assertEqual(state['dns_mode'], 'private')
            private_dns.assert_called_once()
            public_dns.assert_not_called()

    def test_eks_request_and_policy_are_scoped(self):
        state=fixture();state.update(deploy_type='K8S',eks=cluster(),namespace='automq',service_account='automq-sa',
            lb_subnets=[state['subnet']],wal='FSWAL',filesystem=filesystem(100,'EFS_PROVISIONED'),
            data_bucket='existing-data',node_count=6,metrics={'enabled':True,'authType':'sigv4','prometheusArn':'arn:aws:aps:us-east-1:123456789012:workspace/ws-test'},
            dns_mode='public',public_dns={'crossAccountRole':'arn:aws:iam::999999999999:role/dns'})
        body=request_body(state)
        self.assertEqual(body['spec']['deployType'],'K8S')
        self.assertEqual(body['spec']['kubernetesClusterId'],'test-eks')
        self.assertNotIn('dnsZone',body['spec'])
        self.assertEqual(body['features']['walMode'],'FSWAL')
        c,p=policies(state)
        text=json.dumps(p)
        self.assertNotIn('ec2:RunInstances',text)
        self.assertNotIn('fsx:CreateFileSystem',text)
        self.assertIn('elasticfilesystem:CreateFileSystem',text)
        self.assertIn('existing-data',text)
        self.assertNotIn('automq-data-*',text)
        self.assertIn('aps:RemoteWrite',json.dumps(c))
        self.assertNotIn('<',text)

    def test_evidence_and_scheduling(self):
        self.assertEqual(check_evidence(evidence(),cluster(),'FSWAL')['readyNodes'],1)
        broken=evidence();broken['drivers']['items']=[]
        with self.assertRaises(SetupError): check_evidence(broken,cluster(),'EBSWAL')
        self.assertEqual(json.loads(scheduling('{"tolerations": []}')),{'tolerations':[]})
        with self.assertRaises(SetupError): scheduling('{"nodeSelector": {}}')
        self.assertIn('AssumeRoleWithWebIdentity',json.dumps(trust(fixture(),cluster(),'automq','automq-sa','irsa')))

    def test_cluster_storageclasses_are_not_required_or_validated(self):
        data=evidence()
        data.pop('storageclasses')
        self.assertEqual(check_evidence(data,cluster(),'EBSWAL')['readyNodes'],1)
        data['storageclasses']={'items':[{'metadata':{'name':'automq-disk-eks-gp3-encrypted'},'parameters':{}}]}
        self.assertEqual(check_evidence(data,cluster(),'EBSWAL')['readyNodes'],1)
        from eks import evidence_command, component_commands
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)
            self.assertNotIn('storageclasses',evidence_command(path,fixture(),cluster(),'automq-eks').read_text())
            self.assertNotIn('automq-disk-eks',component_commands(path,dict(fixture(),wal='EBSWAL'),cluster(),data,'automq-eks').read_text())

    def test_eks_console_renders_and_keeps_credentials_out_of_values(self):
        state=fixture();state.update(console_eks=cluster(),console_password='TEST_PASSWORD',api_credentials={'accessKey':'TEST_AK','secretKey':'TEST_SK'})
        state['home'].update(config='ENCODED_CONFIG',image='automq.azurecr.io/automq/automq-byoc-console:8.4.7-aws')
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp);generate_eks_console(path,state)
            for file in path.glob('*.sh'): subprocess.run(['bash','-n',str(file)],check=True)
            rendered=subprocess.run(['helm','template','automq-console',str(path/'console-chart'),'--namespace','automq-console','--values',str(path/'console-values.json')],capture_output=True,text=True,check=True).stdout
            for literal in ['CONSOLE_INITIAL_ACCESS_KEY','CONSOLE_INITIAL_SECRET_KEY','secretKeyRef','mountPath: /data','name: automq-console']:
                self.assertIn(literal,rendered)
            import yaml
            services=[doc['metadata']['name'] for doc in yaml.safe_load_all(rendered) if doc and doc.get('kind')=='Service']
            self.assertEqual(len(services),1)
            access_script = (path/'access-console.sh').read_text()
            self.assertIn('service/'+services[0],access_script)
            self.assertIn('SETUP_CONSOLE_PORT="${1:-8080}"',access_script)
            self.assertIn('"${SETUP_CONSOLE_PORT}:80" --address 127.0.0.1',access_script)
            self.assertIn('readinessProbe:\n            tcpSocket:\n              port: web',rendered)
            for secret in ['TEST_PASSWORD','TEST_AK','TEST_SK','ENCODED_CONFIG']: self.assertNotIn(secret,rendered)
            self.assertNotIn('value: "admin"\n            - name: CLOUD_PROVIDER',rendered)
            for file in path.rglob('*'):
                if file.is_file(): self.assertEqual(file.stat().st_mode & 0o777,0o600)

class EKSCapacityTests(unittest.TestCase):
    def test_compute_catalog_uses_wal_for_quick_start_and_workload_plans(self):
        block_types = {'r6in.large', 'r6i.large', 'c6g.2xlarge'}
        direct_types = {'m7g.xlarge', 'm7g.2xlarge', 'm7g.4xlarge'}
        for mode, platform in (('new', 'IAAS'), ('existing', 'K8S'), ('software', 'K8S')):
            for wal, expected in (('EBSWAL', block_types), ('S3WAL', direct_types), ('FSWAL', direct_types)):
                zones = 1 if mode == 'software' and wal == 'EBSWAL' else 3
                for sizing in ('quick', 'plan'):
                    with self.subTest(mode=mode, platform=platform, wal=wal, sizing=sizing), tempfile.TemporaryDirectory() as temp:
                        wizard = AWSWizard(Path(temp) / 'bundle')
                        wizard.state.update(console_mode=mode, deploy_type=platform, wal=wal, sizing_mode=sizing,
                                            node_count=3, peak=10, read_peak=20, replay_peak=0, az_count=zones)
                        plans = wizard.compute_options(wizard.instance_catalog())
                        self.assertEqual({item['type'] for item, _ in plans}, expected)
                        hint = wizard.instance_catalog_hint()
                        self.assertTrue(all(name in hint for name in expected))
                        self.assertFalse(any(name in hint for name in (direct_types | block_types) - expected))

    def test_ec2_explains_missing_wal_offering_and_insufficient_subnet_addresses(self):
        with tempfile.TemporaryDirectory() as temp:
            wizard = AWSWizard(Path(temp) / 'bundle', UI(show=lambda _: None))
            wizard.state.update(wal='S3WAL', sizing_mode='quick', node_count=3, az_count=1,
                                subnets=[{'AvailabilityZone': 'us-east-1a', 'AvailableIpAddressCount': 2}])
            catalog = {item['type']: item for item in wizard.instance_catalog()}
            with patch.object(wizard, 'offered_instance_types', return_value=[catalog['r6i.large']]):
                with self.assertRaisesRegex(SetupError, 'does not offer any instance type for S3 WAL.*us-east-1a'):
                    wizard.discover_instance_type()
            with patch.object(wizard, 'offered_instance_types', return_value=[catalog['m7g.xlarge']]):
                with self.assertRaisesRegex(SetupError, 'IPv4 addresses for at most 2.*needs 3 nodes of type m7g.xlarge'):
                    wizard.discover_instance_type()

    def test_subnet_step_shows_quick_start_capacity_before_selection(self):
        messages = []
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        wizard = AWSWizard(Path(temp.name) / 'bundle', UI(show=messages.append))
        wizard.state.update(deploy_type='K8S', sizing_mode='quick', az_count=1, configuration_mode='manual')

        def choose(*_, require_nat, kafka_nodes):
            self.assertTrue(kafka_nodes)
            self.assertTrue(require_nat)
            self.assertIn('each selected availability zone needs at least 3 eligible Ready nodes', messages[0])
            return [{'State': 'available'}]

        with patch.object(wizard, 'subnets', side_effect=choose), patch('eks.read_eks_nodes') as read:
            wizard.network()
        read.assert_not_called()

    def test_quick_start_checks_managed_capacity_in_the_subnet_step(self):
        def node(zone, *, group='brokers', instance_type='m7g.xlarge', cordoned=False):
            return {'metadata': {'labels': {'eks.amazonaws.com/nodegroup': group,
                                            'node.kubernetes.io/instance-type': instance_type,
                                            'topology.kubernetes.io/zone': zone}},
                    'spec': {'taints': [], 'unschedulable': cordoned},
                    'status': {'conditions': [{'type': 'Ready', 'status': 'True'}]}}

        zone = 'us-east-1a'
        scattered = [node(zone), node('us-east-1b'), node('us-east-1c'), node(zone, group='other'),
                     node(zone, instance_type='m7g.2xlarge'), node(zone, cordoned=True)]
        cases = [('shortage', 'managed', scattered), ('enough', 'managed', [node(zone) for _ in range(3)]),
                 ('unavailable', 'managed', None), ('karpenter', 'karpenter', [])]
        for case, mode, nodes in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                messages = []
                answers = iter([mode])
                wizard = AWSWizard(Path(temp) / 'bundle', UI(lambda _: next(answers), messages.append))
                wizard.state.update(deploy_type='K8S', sizing_mode='quick', az_count=1, eks=cluster())
                wizard.aws = MagicMock(spec=AWS, region='us-east-1')
                subnet = {'SubnetId': 'subnet-123', 'AvailabilityZone': zone, 'State': 'available'}
                with patch.object(wizard, 'subnets', return_value=[subnet]), patch('eks.read_eks_nodes') as read:
                    if nodes is None:
                        read.side_effect = PreparationError('Forbidden')
                    else:
                        read.return_value = {'nodes': {'items': nodes}}
                    if case == 'shortage':
                        with self.assertRaisesRegex(SetupError, r'us-east-1a.*at most 1 schedulable Ready nodes.*Kafka needs 3'):
                            wizard.network()
                        self.assertNotIn('subnets', wizard.state)
                        self.assertNotIn('subnet_capacity_mode', wizard.state)
                    else:
                        wizard.network()
                        self.assertEqual(wizard.state['subnets'], [subnet])
                        with patch.object(wizard, 'discover_eks_capacity') as later:
                            wizard.eks_capacity()
                        later.assert_called_once_with(mode)
                    if mode == 'managed':
                        read.assert_called_once_with('us-east-1', cluster(),
                                                     'eks.amazonaws.com/nodegroup,topology.kubernetes.io/zone=us-east-1a')
                    else:
                        read.assert_not_called()
                self.assertEqual('Could not read managed nodes' in '\n'.join(messages), case == 'unavailable')

    def test_managed_node_group_checks_live_ready_capacity_before_accepting_selection(self):
        subnets = [{'SubnetId': f'subnet-{index}', 'AvailabilityZone': f'us-east-1{zone}'}
                   for index, zone in enumerate('abc', 1)]
        group = {'nodegroupName': 'brokers', 'status': 'ACTIVE', 'instanceTypes': ['m7g.xlarge'],
                 'subnets': [subnet['SubnetId'] for subnet in subnets],
                 'scalingConfig': {'maxSize': 5, 'desiredSize': 3}}

        def node(zone, *, cordoned=False, ready=True):
            return {'metadata': {'labels': {'eks.amazonaws.com/nodegroup': 'brokers',
                                            'node.kubernetes.io/instance-type': 'm7g.xlarge',
                                            'topology.kubernetes.io/zone': zone}},
                    'spec': {'unschedulable': True} if cordoned else {},
                    'status': {'conditions': [{'type': 'Ready', 'status': 'True' if ready else 'False'}]}}

        one_per_az = [node(f'us-east-1{az}') for az in 'abc']
        one_per_az.extend([node('us-east-1a', cordoned=True), node('us-east-1a', ready=False)])
        enough = [node('us-east-1a') for _ in range(3)]
        for case in ('shortage', 'enough', 'three_az', 'three_az_shortage', 'unavailable', 'source_already_selected'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                messages = []
                early_source = case == 'source_already_selected'
                three_az = case.startswith('three_az')
                answers = iter(['brokers'] if early_source else ['managed', 'brokers'])
                wizard = AWSWizard(Path(temp) / 'bundle', UI(lambda _: next(answers), messages.append))
                wizard.state.update(deploy_type='K8S', eks=cluster(), sizing_mode='quick', node_count=3,
                                    subnets=subnets if three_az else subnets[:1])
                if early_source:
                    wizard.state['subnet_capacity_mode'] = 'managed'
                wizard.aws = MagicMock(spec=AWS, region='us-east-1')
                wizard.aws.read.side_effect = [{'nodegroups': ['brokers']}, {'nodegroup': group}]
                inventory = enough if case in ('enough', 'source_already_selected') else one_per_az
                if case == 'three_az_shortage':
                    inventory = [node('us-east-1a'), node('us-east-1b')]
                with patch('deployment_preparation.verify_eks_api', return_value={}), \
                     patch('deployment_preparation.run', return_value=json.dumps({'items': inventory})) as run:
                    if case == 'unavailable':
                        run.side_effect = PreparationError('Forbidden')
                    if case in ('shortage', 'three_az_shortage'):
                        message = ('us-east-1c: 0 eligible Ready nodes, 1 needed' if three_az
                                   else 'us-east-1a: 1 eligible Ready nodes, 3 needed')
                        with self.assertRaisesRegex(SetupError, message) as error:
                            wizard.eks_capacity()
                        self.assertNotIn('nodegroup', wizard.state)
                        if three_az:
                            self.assertNotIn('us-east-1a:', str(error.exception))
                            self.assertNotIn('us-east-1b:', str(error.exception))
                    else:
                        wizard.eks_capacity()
                        self.assertEqual(wizard.state['nodegroup'], group)
                    command = run.call_args.args[0]
                    self.assertIn(cluster()['arn'], command)
                    self.assertIn('eks.amazonaws.com/nodegroup=brokers,node.kubernetes.io/instance-type=m7g.xlarge', command)
                output = '\n'.join(messages)
                self.assertIn('Select the managed node group for Kafka', output)
                if early_source:
                    self.assertNotIn('Choose where Kafka gets its nodes', output)
                if case == 'unavailable':
                    self.assertIn('import results at EKS checks for Kafka', output)
                    self.assertIn('topology.kubernetes.io/zone', output)
                else:
                    self.assertNotIn('Could not verify', output)
                if case in ('enough', 'three_az', 'source_already_selected'):
                    self.assertIn(f'Kafka capacity · 3 × m7g.xlarge · {3 if three_az else 1} availability zones', output)
                    self.assertNotIn('eligible Ready nodes,', output)
                    self.assertNotIn('Node group size:', output)
                self.assertNotIn('Use this node group and instance type for Kafka?', output)
                self.assertIsNone(next(answers, None))

    def test_eks_menu_shows_fixes_inline_and_blocks_without_a_valid_cluster(self):
        wrong_vpc = dict(cluster(), name='wrong-vpc', resourcesVpcConfig={'vpcId': 'vpc-other'})
        creating = dict(cluster(), name='creating', status='CREATING')
        config_map = dict(cluster(), name='legacy-auth', accessConfig={'authenticationMode': 'CONFIG_MAP'})
        available = cluster()
        candidates = {item['name']: item for item in (wrong_vpc, creating, config_map, available)}

        class AWS:
            region = 'us-east-1'

            def __init__(self, include_available):
                self.include_available = include_available
                self.list_calls = 0

            def read(self, service, operation, *args):
                if operation == 'list-clusters':
                    self.list_calls += 1
                    names = [wrong_vpc['name'], creating['name'], config_map['name'], 'denied']
                    if self.include_available:
                        names.append(available['name'])
                    return {'clusters': names}
                name = args[-1]
                if name == 'denied':
                    raise AWSReadError(service, operation, 'AccessDeniedException',
                                       'aws eks describe-cluster --name denied')
                return {'cluster': candidates[name]}

        cases = [
            ('default', ['1'], 1),
            ('no eligible cluster', ['m', '1', 'd', 'b'], 0),
        ]
        for case, inputs, menu_count in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                messages = []
                answers = iter(inputs)
                wizard = AWSWizard(Path(temp) / 'out', UI(lambda _: next(answers), messages.append))
                wizard.ui.manual_available = True
                wizard.aws = AWS(include_available=bool(menu_count))
                wizard.state.update(vpc={'VpcId': 'vpc-123', 'Tags': [{'Key': 'Name', 'Value': 'selected-demo'}]},
                                    vpc_names={'vpc-other': 'workload-demo'})

                if menu_count:
                    self.assertEqual(wizard.choose_eks(), available)
                else:
                    with self.assertRaises(Back):
                        wizard.choose_eks()
                self.assertEqual(wizard.aws.list_calls, 1)
                menu = [line for line in messages if line[:3] in ('1. ', '2. ', '3. ')]
                self.assertEqual(menu, ['1. test-eks · Kubernetes 1.33'] * menu_count)
                text = '\n'.join(messages)
                self.assertIn('selected-demo (vpc-123)', text)
                self.assertNotIn('d. View why resources were excluded', text)
                self.assertNotIn('m. Enter this resource group manually', text)
                self.assertEqual('A verified EKS cluster is required to continue.' in text, not menu_count)
                self.assertEqual('! Could not verify EKS clusters' in text, not menu_count)
                self.assertNotIn('Create cluster in the AWS console', text)
                for detail in ('workload-demo (vpc-other)', 'Recheck when they are ACTIVE', 'Access → Access entries → Manage access',
                               'eks:DescribeCluster', 'aws eks describe-cluster --name denied'):
                    self.assertEqual(detail in text, not menu_count, detail)
                self.assertNotIn('EKS cluster wrong-vpc belongs to', text)

    def test_large_eks_inventory_limits_vpc_suggestions_and_groups_blockers(self):
        from progress import ReportingAWS

        class Inventory:
            region = 'us-east-1'

            def read(self, service, operation, *args):
                if operation == 'list-clusters':
                    return {'clusters': [f'lab-cluster-{index}' for index in range(100)]}
                name = args[-1]
                index = int(name.rsplit('-', 1)[1])
                if index >= 95:
                    raise AWSReadError(service, operation, 'AccessDeniedException', f'aws eks describe-cluster --name {name}')
                item = dict(cluster(), name=name)
                if index < 85:
                    slot = index // 17
                    item['resourcesVpcConfig'] = {'vpcId': f'vpc-alternative-{slot}'}
                    if slot == 4:
                        item['status'] = 'FAILED'
                elif index < 90:
                    item['status'] = 'UPDATING'
                else:
                    item['accessConfig'] = {'authenticationMode': 'CONFIG_MAP'}
                return {'cluster': item}

        with tempfile.TemporaryDirectory() as temp:
            messages = []
            answers = iter(['b'])
            wizard = AWSWizard(Path(temp) / 'out', UI(lambda _: next(answers), messages.append))
            wizard.aws = ReportingAWS(Inventory(), messages.append)
            wizard.state['vpc'] = {'VpcId': 'vpc-123'}
            with self.assertRaises(Back):
                wizard.choose_eks()
            text = '\n'.join(messages)
        self.assertIn('status and authentication of 100 EKS clusters', text)
        self.assertNotIn('eks / describe-cluster', text)
        self.assertIn('vpc-alternative-0, vpc-alternative-1, vpc-alternative-2', text)
        self.assertNotIn('vpc-alternative-3', text)
        self.assertNotIn('vpc-alternative-4', text)
        self.assertIn('1 more VPCs also have matching EKS clusters', text)
        self.assertEqual(text.count('5 clusters in this VPC are being created or updated.'), 1)
        self.assertEqual(text.count('5 clusters in this VPC use CONFIG_MAP.'), 1)
        self.assertIn('could not read the configuration of 5 EKS clusters', text)
        self.assertEqual(text.count('aws eks describe-cluster --name'), 1)
        self.assertNotIn('lab-cluster-0', text)

    def test_eks_blocking_card_lists_requirements_and_known_remedies(self):
        class Inventory:
            region = 'us-east-1'

            def __init__(self, include_alternative):
                self.include_alternative = include_alternative

            def read(self, service, operation, *args):
                if operation == 'list-clusters':
                    return {'clusters': ['test-eks'] if self.include_alternative else []}
                return {'cluster': dict(cluster(), resourcesVpcConfig={'vpcId': 'vpc-other'})}

        for include_alternative in (True, False):
            with self.subTest(include_alternative=include_alternative), tempfile.TemporaryDirectory() as temp:
                messages = []
                wizard = AWSWizard(Path(temp) / 'out', UI(lambda _: 'b', messages.append))
                wizard.aws = Inventory(include_alternative)
                wizard.state['vpc'] = {'VpcId': 'vpc-123'}
                with self.assertRaises(Back):
                    wizard.choose_eks()
                text = '\n'.join(messages)
                for line in ('! Blocked · No EKS cluster in the selected VPC meets the requirements',
                             'It belongs to the deployment AWS account, Region us-east-1, and VPC vpc-123.',
                             'Its status is ACTIVE.', 'Its authentication mode is API or API_AND_CONFIG_MAP',
                             'Create cluster in the AWS console', 'A verified EKS cluster is required to continue.'):
                    self.assertIn(line, text)
                self.assertEqual('Use an EKS cluster in a different VPC.' in text, include_alternative)
                self.assertEqual('v. Reselect VPC' in text, include_alternative)
                self.assertEqual('Verify the current AWS account and Region.' in text, not include_alternative)

    def test_eks_reselect_jumps_to_vpc_and_reruns_dependent_steps(self):
        class Inventory:
            region = 'us-east-1'

            def read(self, service, operation, *args):
                if operation == 'list-clusters':
                    return {'clusters': ['test-eks']}
                return {'cluster': cluster()}

        with tempfile.TemporaryDirectory() as temp:
            answers = iter(['v', '1', 'yes'])
            wizard = AWSWizard(Path(temp) / 'out', UI(lambda _: next(answers), lambda _: None))
            wizard.nodes = ['context', 'network', 'eks_target']
            wizard.state['deploy_type'] = 'K8S'
            network_report = wizard.directory / 'network-preflight.md'
            visits = []

            def choose_vpc():
                selected = 'vpc-123' if visits else 'vpc-old'
                visits.append(selected)
                wizard.state['vpc'] = {'VpcId': selected}
                wizard.aws = Inventory()
                self.assertNotIn('subnet', wizard.state)
                self.assertFalse(network_report.exists())

            def check_network():
                selected = wizard.state['vpc']['VpcId']
                wizard.state['subnet'] = {'SubnetId': 'subnet-for-' + selected}
                write_private(network_report, selected)

            wizard.context = choose_vpc
            wizard.network = check_network
            with patch.object(wizard, 'precheck_eks_access', return_value=True):
                result = wizard.run(persist=True)
            self.assertEqual(visits, ['vpc-old', 'vpc-123'])
            self.assertEqual(result['eks'], cluster())
            self.assertEqual(result['subnet']['SubnetId'], 'subnet-for-vpc-123')
            self.assertEqual(network_report.read_text(), 'vpc-123')

    def test_incompatible_cluster_explains_reason_and_scoped_commands(self):
        target = cluster()
        cases = [
            (target, 'vpc-selected', 'Choose VPC', 'vpc-123'),
            (dict(target, status='UPDATING'), 'vpc-123', 'UPDATING', 'aws eks wait cluster-active'),
            (dict(target, status='FAILED'), 'vpc-123', 'FAILED', 'inspect the cluster health'),
            (dict(target, accessConfig={'authenticationMode': 'CONFIG_MAP'}), 'vpc-123',
             'does not allow switching back', 'authenticationMode=API_AND_CONFIG_MAP'),
        ]
        validate_cluster(target, 'vpc-123', 'us-east-1')
        for candidate, expected_vpc, explanation, action in cases:
            with self.subTest(candidate=candidate, vpc=expected_vpc):
                with self.assertRaises(SetupError) as error:
                    validate_cluster(candidate, expected_vpc, 'us-east-1')
                message = '\n'.join((str(error.exception), *error.exception.details))
                self.assertIn(explanation, message)
                self.assertIn(action, message)
                if expected_vpc != 'vpc-123':
                    self.assertIn(expected_vpc, message)
                self.assertIn('aws eks describe-cluster --region us-east-1 --no-cli-pager --name test-eks', message)
                if candidate.get('status') == 'FAILED':
                    self.assertNotIn('wait cluster-active', message)
                self.assertNotIn('aws eks update-cluster-config', str(error.exception))
                self.assertNotIn('aws eks describe-cluster', str(error.exception))

    def test_malformed_eks_cluster_cannot_be_selected(self):
        class Inventory:
            region = 'us-east-1'

            def read(self, service, operation, *args):
                assert service == 'eks'
                if operation == 'list-clusters':
                    return {'clusters': ['unreadable', 'test-eks']}
                if args == ('--name', 'unreadable'):
                    return {'cluster': {'name': 'unreadable', 'status': 'ACTIVE'}}
                return {'cluster': cluster()}

        with tempfile.TemporaryDirectory() as temp:
            messages = []
            answers = iter(['unreadable', 'test-eks'])
            wizard = AWSWizard(Path(temp) / 'bundle', UI(lambda _: next(answers), messages.append))
            wizard.aws = Inventory()
            wizard.state['vpc'] = {'VpcId': 'vpc-123'}
            self.assertEqual(wizard.choose_eks(), cluster())
            actual = '\n'.join(messages)
            self.assertIn('No option matches that input.', actual)
            self.assertNotIn('1. unreadable', actual)

    def test_managed_node_group_provides_the_type_after_selection(self):
        cases = [
            ('configured', ['m7g.xlarge'], [], 'm7g.xlarge'),
            ('launch template', [], [], 'm7g.xlarge'),
            ('mixed', ['t3.medium', 'r6i.large', 'm7g.xlarge'], ['m7g.xlarge'], 'm7g.xlarge'),
            ('unsupported', ['t3.medium'], [], None),
        ]
        for case, types, choices, expected in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                group = {'nodegroupName': 'brokers', 'status': 'ACTIVE', 'instanceTypes': types,
                         'launchTemplate': {'id': 'lt-test', 'version': '4'}, 'subnets': ['subnet-123'],
                         'scalingConfig': {'maxSize': 5, 'desiredSize': 3}}
                queries = []
                class AWS:
                    region = 'us-east-1'
                    def read(self, service, operation, *args):
                        queries.append((service, operation, args))
                        if operation == 'list-nodegroups':
                            return {'nodegroups': ['brokers']}
                        if operation == 'describe-nodegroup':
                            return {'nodegroup': group}
                        if operation == 'describe-launch-template-versions':
                            return {'LaunchTemplateVersions': [{'LaunchTemplateData': {'InstanceType': 'm7g.xlarge'}}]}
                        raise AssertionError(operation)

                messages = []
                answers = iter(['managed', 'brokers', *choices, 'yes'])
                wizard = AWSWizard(Path(temp) / 'bundle', UI(lambda _: next(answers), messages.append))
                wizard.state.update(deploy_type='K8S', eks=cluster(), node_count=3,
                                    subnets=[{'SubnetId': 'subnet-123', 'AvailabilityZone': 'us-east-1a'}])
                wizard.aws = AWS()
                self.assertFalse(wizard.node_enabled('instance_type'))
                if expected is None:
                    with self.assertRaisesRegex(SetupError, r'brokers \(t3\.medium\)'):
                        wizard.eks_capacity()
                    self.assertNotIn('instance_type', wizard.state)
                else:
                    with patch('eks.read_eks_nodes', side_effect=PreparationError('Forbidden')):
                        wizard.eks_capacity()
                    self.assertEqual(wizard.state['instance_type'], expected)
                    self.assertEqual(wizard.state['instance_spec']['type'], expected)
                    self.assertNotIn('t3.medium', '\n'.join(messages))
                self.assertEqual([query[1] for query in queries[:2]], ['list-nodegroups', 'describe-nodegroup'])
                if case == 'launch template':
                    self.assertEqual(queries[2][2], ('--launch-template-id', 'lt-test', '--versions', '4'))
                else:
                    self.assertEqual(len(queries), 2)

    def test_prepare_new_aws_node_group_asks_for_its_instance_type(self):
        class AWS:
            region = 'us-east-1'
            groups = []
            def read(self, service, operation, *args):
                if operation == 'list-nodegroups':
                    return {'nodegroups': self.groups}
                if operation == 'describe-instance-type-offerings':
                    return {'InstanceTypeOfferings': [{'InstanceType': 'm7g.xlarge'}]}
                if operation == 'describe-nodegroup':
                    return {'nodegroup': {'nodegroupName': 'new-brokers', 'status': 'ACTIVE', 'subnets': ['subnet-123'],
                                          'instanceTypes': ['m7g.xlarge'], 'scalingConfig': {'maxSize': 4, 'desiredSize': 4}}}
                raise AssertionError(operation)

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'bundle'
            aws = AWS()
            answers = iter(['managed', 'c', 'm7g.xlarge', 'r', 'new-brokers', 'yes'])
            def read(_):
                value = next(answers)
                if value == 'r':
                    script = (path / 'prepare-nodegroup.sh').read_text()
                    self.assertIn('--instance-types m7g.xlarge --ami-type AL2023_ARM_64_STANDARD', script)
                    subprocess.run(['bash', '-n', str(path / 'prepare-nodegroup.sh')], check=True)
                    aws.groups = ['new-brokers']
                return value

            wizard = AWSWizard(path, UI(read, lambda _: None))
            wizard.aws = aws
            wizard.state.update(fixture(), deploy_type='K8S', eks=cluster(), node_count=3,
                                subnets=[{'SubnetId': 'subnet-123', 'AvailabilityZone': 'us-east-1a'}])
            with patch('eks.read_eks_nodes', side_effect=PreparationError('Forbidden')):
                wizard.eks_capacity()
            self.assertEqual(wizard.state['instance_type'], 'm7g.xlarge')

    def test_malformed_managed_group_does_not_replace_previous_capacity(self):
        group = {'nodegroupName': 'candidate', 'status': 'ACTIVE', 'instanceTypes': ['m7g.xlarge'],
                 'subnets': ['subnet-123'], 'scalingConfig': {'maxSize': 5, 'desiredSize': 3}}
        invalid_details = [
            {'nodegroupName': 'other'},
            {'scalingConfig': {'maxSize': 3, 'desiredSize': 5}},
            {'taints': [{'key': 'dedicated', 'effect': 'UNKNOWN'}]},
        ]
        for details in invalid_details:
            with self.subTest(details=details), tempfile.TemporaryDirectory() as temp:
                answers = iter(['managed', 'candidate'])
                wizard = AWSWizard(Path(temp) / 'bundle', UI(lambda _: next(answers), lambda _: None))
                wizard.state.update(deploy_type='K8S', eks=cluster(), node_count=3, capacity_mode='karpenter',
                                    subnets=[{'SubnetId': 'subnet-123'}])
                wizard.aws = MagicMock(spec=AWS, region='us-east-1')
                wizard.aws.read.side_effect = [{'nodegroups': ['candidate']}, {'nodegroup': group | details}]
                with self.assertRaisesRegex(SetupError, 'AWS did not return a usable configuration for node group candidate') as error:
                    wizard.eks_capacity()
                self.assertIn('describe-nodegroup', error.exception.details[0])
                self.assertEqual(wizard.state['capacity_mode'], 'karpenter')
                self.assertNotIn('nodegroup', wizard.state)

    def test_karpenter_resolves_the_type_and_targets_selected_nodepool(self):
        queries = []
        class AWS:
            region = 'us-east-1'
            def read(self, service, operation, *args):
                queries.append(operation)
                if operation != 'describe-instance-type-offerings':
                    raise AssertionError(operation)
                return {'InstanceTypeOfferings': [{'InstanceType': name} for name in ('r6i.large', 'm7g.xlarge', 'm7g.2xlarge')]}

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = cluster()
            pool = {'metadata': {'name': 'kafka-pool'}, 'spec': {'limits': {'cpu': '16000m'}, 'template': {'spec': {
                'nodeClassRef': {'name': 'nodes'}, 'requirements': [
                    {'key': 'kubernetes.io/arch', 'operator': 'In', 'values': ['arm64']},
                    {'key': 'karpenter.k8s.aws/instance-family', 'operator': 'In', 'values': ['m7g']},
                    {'key': 'karpenter.k8s.aws/instance-generation', 'operator': 'Gt', 'values': ['5']},
                    {'key': 'topology.kubernetes.io/zone', 'operator': 'In', 'values': ['us-east-1a']},
                    {'key': 'karpenter.sh/capacity-type', 'operator': 'In', 'values': ['on-demand']},
                ], 'taints': [{'key': 'dedicated', 'value': 'kafka', 'effect': 'NoSchedule'}]}}}}
            results = root / 'checks.json'
            data = evidence()
            data['collectedAt'] = '2026-12-08T08:14:00+00:00'
            data['nodes']['items'][0]['metadata']['labels'] = {
                'karpenter.sh/nodepool': 'kafka-pool',
                'node.kubernetes.io/instance-type': 'm7g.xlarge',
                'topology.kubernetes.io/zone': 'us-east-1a',
            }
            data.update(nodepools={'items': [pool]}, nodeclasses={'items': [
                {'metadata': {'name': 'nodes'}, 'status': {'subnets': [{'id': 'subnet-123'}]}}]})
            results.write_text(json.dumps(data))
            answers = iter(['karpenter', 'import', str(results), '1'])
            messages = []
            wizard = AWSWizard(root / 'bundle', UI(lambda _: next(answers), messages.append))
            wizard.aws = AWS()
            state = fixture()
            wizard.state.update(state, deploy_type='K8S', wal='S3WAL', eks=target, node_count=3, subnets=[state['subnet']],
                                sizing_mode='plan', az_count=1, peak=10, read_peak=650, replay_peak=0,
                                lb_subnets=[state['subnet']], namespace='automq', service_account='automq-sa')
            wizard.eks_capacity()
            self.assertEqual(queries, [])
            wizard.eks_prerequisites()
            wizard.eks_schedule()
            self.assertEqual(queries, ['describe-instance-type-offerings'])

            body = request_body(wizard.state)
            self.assertEqual(body['spec']['nodeConfig']['instanceTypes'], ['m7g.xlarge'])
            self.assertEqual(body['spec']['reservedNodeCount'], 4)
            schedule = json.loads(body['spec']['scheduleSpec'])
            terms = schedule['affinity']['nodeAffinity']['requiredDuringSchedulingIgnoredDuringExecution']['nodeSelectorTerms']
            self.assertEqual(terms[0]['matchExpressions'], [{'key': 'karpenter.sh/nodepool', 'operator': 'In', 'values': ['kafka-pool']}])
            self.assertEqual(schedule['tolerations'], [
                {'key': 'dedicated', 'operator': 'Equal', 'value': 'kafka', 'effect': 'NoSchedule'},
            ])
            output = '\n'.join(messages)
            self.assertIn('EC2 capacity types allowed by kafka-pool · On-Demand', output)
            self.assertIn('Ready m7g.xlarge nodes in kafka-pool · us-east-1a 1', output)
            self.assertIn('Imported EKS results collected at 2026-12-08 08:14:00 UTC', output)
            self.assertNotIn('The wizard could not evaluate these requirements', output)

    def test_karpenter_scheduling_rejects_an_unrelated_pool(self):
        spec = {'affinity': {'nodeAffinity': {'requiredDuringSchedulingIgnoredDuringExecution': {'nodeSelectorTerms': [
            {'matchExpressions': [{'key': 'karpenter.sh/nodepool', 'operator': 'In', 'values': ['other-pool']}]}
        ]}}}}
        with self.assertRaisesRegex(SetupError, 'excludes NodePool kafka-pool'):
            scheduling(json.dumps(spec), nodepool='kafka-pool')

    def test_karpenter_explains_instance_type_and_cpu_limit_failures_separately(self):
        with tempfile.TemporaryDirectory() as temp:
            wizard = AWSWizard(Path(temp) / 'bundle')
            wizard.state.update(console_mode='software', wal='FSWAL', sizing_mode='quick', node_count=3,
                                subnets=[{'SubnetId': 'subnet-a', 'AvailabilityZone': 'us-east-1a'}])
            requirement = {'key': 'node.kubernetes.io/instance-type', 'operator': 'In', 'values': ['r6i.large']}
            pool = {'metadata': {'name': 'test-pool'}, 'spec': {'limits': {'cpu': 6}, 'template': {'spec': {
                'nodeClassRef': {'name': 'nodes'}, 'requirements': [requirement],
            }}}}
            evidence = {'nodeclasses': {'items': [
                {'metadata': {'name': 'nodes'}, 'status': {'subnets': [{'id': 'subnet-a'}]}},
            ]}}
            with patch.object(wizard, 'offered_instance_types') as offered:
                with self.assertRaisesRegex(SetupError, 'r6i.large.*None can be used for File system WAL') as error:
                    wizard.karpenter_compute_options(pool, evidence)
                self.assertIn('m7g.xlarge', ' '.join(error.exception.recovery))
                offered.assert_not_called()
                requirement['values'] = ['m7g.xlarge']
                offered.return_value = []
                with self.assertRaisesRegex(SetupError, 'AWS does not list.*m7g.xlarge'):
                    wizard.karpenter_compute_options(pool, evidence)
                offered.return_value = [entry for entry in wizard.instance_catalog() if entry['type'] == 'm7g.xlarge']
                with self.assertRaisesRegex(SetupError, 'CPU limit is 6 vCPU.*3 × m7g.xlarge.*12 vCPU total'):
                    wizard.karpenter_compute_options(pool, evidence)
                pool['spec']['limits']['cpu'] = 12
                requirements = pool['spec']['template']['spec']['requirements']
                requirements.append({'key': 'example.com/workload', 'operator': 'In', 'values': ['kafka']})
                requirements.append({'key': 'karpenter.sh/capacity-type', 'operator': 'NotIn',
                                     'values': ['spot', 'reserved']})
                plans, unchecked, capacity_types = wizard.karpenter_compute_options(pool, evidence)
                self.assertEqual([(entry['type'], count) for entry, count in plans], [('m7g.xlarge', 3)])
                self.assertEqual(unchecked, ['example.com/workload'])
                self.assertEqual(capacity_types, ('on-demand',))
                requirements[-1]['values'].append('on-demand')
                with self.assertRaisesRegex(SetupError, 'excludes all supported EC2 capacity types'):
                    wizard.karpenter_compute_options(pool, evidence)

    def test_scheduling_rejects_scalar_tolerations_at_the_bad_entry(self):
        spec = {'tolerations': [{'key': 'dedicated', 'operator': 'Exists'}, 'invalid']}
        with self.assertRaisesRegex(SetupError, 'Toleration 2 must be an object'):
            scheduling(json.dumps(spec))
        self.assertEqual(json.loads(scheduling(json.dumps({'tolerations': spec['tolerations'][:1]}))),
                         {'tolerations': spec['tolerations'][:1]})


class CustomEKSSchedulingTests(unittest.TestCase):
    @staticmethod
    def affinity(key, *values):
        return {'affinity': {'nodeAffinity': {'requiredDuringSchedulingIgnoredDuringExecution': {
            'nodeSelectorTerms': [{'matchExpressions': [{'key': key, 'operator': 'In', 'values': list(values)}]}],
        }}}}

    def test_literal_instance_type_error_names_the_selected_type(self):
        raw = json.dumps(self.affinity('node.kubernetes.io/instance-type', 'r6i.xlarge'))
        with self.assertRaisesRegex(SetupError, 'r6i.xlarge.*wizard selected m7g.xlarge'):
            scheduling(raw, instance_type='m7g.xlarge')

    def test_incompatible_karpenter_instance_family_fails_validation(self):
        from eks import check_scheduling_selection

        spec = self.affinity('karpenter.k8s.aws/instance-family', 'r6i')
        state = {'capacity_mode': 'karpenter', 'karpenter_nodepool': 'brokers', 'instance_type': 'm7g.xlarge',
                 'instance_spec': {'type': 'm7g.xlarge', 'architecture': 'arm', 'cpu': 4, 'memoryGiB': 16}}
        with self.assertRaisesRegex(SetupError, 'instance-family allows r6i.*uses m7g'):
            check_scheduling_selection(spec, state)

    def test_empty_karpenter_pool_can_still_disprove_a_custom_label(self):
        from eks import check_scheduling_selection

        spec = self.affinity('workload-tier', 'streaming')
        data = {'nodepools': {'items': [{
            'metadata': {'name': 'brokers'},
            'spec': {'template': {'metadata': {'labels': {'workload-tier': 'batch'}}}},
        }]}, 'nodes': {'items': []}}
        with self.assertRaisesRegex(SetupError, 'NodePool brokers requires workload-tier In batch'):
            check_scheduling_selection(spec, {'capacity_mode': 'karpenter', 'karpenter_nodepool': 'brokers'}, data)

    def test_snapshot_reports_label_and_taint_mismatches(self):
        from eks import scheduling_snapshot_message

        target = cluster()
        nodes = {'clusterArn': target['arn'], 'nodes': {'items': [{
            'metadata': {'name': 'worker-a', 'labels': {
                'node.kubernetes.io/instance-type': 'm7g.xlarge',
                'topology.kubernetes.io/zone': 'us-east-1a',
                'eks.amazonaws.com/nodegroup': 'brokers',
                'workload-tier': 'batch',
            }},
            'spec': {'unschedulable': False, 'taints': [
                {'key': 'dedicated', 'value': 'kafka', 'effect': 'NoSchedule'},
            ]},
            'status': {'conditions': [{'type': 'Ready', 'status': 'True'}]},
        }]}}
        state = {'nodegroup': {'nodegroupName': 'brokers'}, 'instance_type': 'm7g.xlarge',
                 'subnets': [{'AvailabilityZone': 'us-east-1a'}]}
        message = scheduling_snapshot_message({}, {'workload-tier': {'streaming'}}, state, nodes)
        for phrase in ('No Ready node', 'workload-tier', 'dedicated:NoSchedule'):
            self.assertIn(phrase, message)

    def test_legacy_evidence_leaves_node_match_pending(self):
        from eks import scheduling_snapshot_message

        self.assertIn('snapshot lacks node labels', scheduling_snapshot_message({}, {}, {}, evidence()))


class FullAWSStories(unittest.TestCase):
    def test_console_reuses_kafka_eks_and_its_check_results(self):
        with tempfile.TemporaryDirectory() as temp:
            messages = []
            wizard = AWSWizard(Path(temp) / 'out', UI(show=messages.append))
            target = cluster()
            wizard.state.update(deploy_type='K8S', eks=target, wal='FSWAL',
                                **{'automq-eks_evidence': evidence()})
            with patch.object(wizard, 'choose_eks') as picker, patch.object(wizard, 'collect_evidence') as collect:
                wizard.console_eks()
            picker.assert_not_called()
            collect.assert_not_called()
            self.assertEqual(wizard.state['console_eks'], target)
            self.assertEqual(wizard.state['console_eks_checks']['readyNodes'], 1)
            self.assertIn(tr('AutoMQ Console will use the same EKS cluster as Kafka ({0}).', target['name']), messages)

    def test_single_platform_choice_selects_matching_console_setup(self):
        for platform in ('IAAS', 'K8S'):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as temp:
                answers = iter([platform])
                wizard = AWSWizard(Path(temp) / 'out', UI(lambda _: next(answers), lambda _: None))
                wizard.state.update(console_mode='new', home=dict(
                    image='automq.azurecr.io/automq/automq-byoc-console:8.4.19-aws'))
                wizard.deployment()
                self.assertEqual(wizard.state['deploy_type'], platform)
                self.assertEqual(wizard.state['console_deploy'], platform)
                self.assertNotIn('console_deployment', wizard.nodes)
                self.assertEqual(wizard.node_enabled('console_eks'), platform == 'K8S')
                self.assertEqual(wizard.node_enabled('console_subnet'), platform == 'IAAS')

    def test_permission_preview_uses_each_selected_platform(self):
        for kafka_on_eks in (False, True):
            for console in ('K8S' if kafka_on_eks else 'IAAS', 'existing'):
                with self.subTest(kafka_on_eks=kafka_on_eks, console=console), tempfile.TemporaryDirectory() as temp:
                    output = []
                    wizard = AWSWizard(Path(temp) / 'out', UI(show=output.append))
                    console_cluster = 'kafka-eks' if kafka_on_eks else 'console-eks'
                    wizard.state.update(deploy_type='K8S' if kafka_on_eks else 'IAAS', eks={'name': 'kafka-eks'},
                                        console_mode='existing' if console == 'existing' else 'new',
                                        console_deploy=console, console_eks={'name': console_cluster})
                    wizard.permissions_preview()
                    preview = '\n'.join(output)
                    self.assertEqual('Kafka Pods on kafka-eks' in preview, kafka_on_eks)
                    self.assertEqual('Kafka on EC2' in preview, not kafka_on_eks)
                    self.assertEqual('EKS access entry → Deploy and manage Kafka on kafka-eks' in preview, kafka_on_eks)
                    self.assertEqual(f'Console Pod on {console_cluster}' in preview, console == 'K8S')
                    self.assertEqual('Console on EC2' in preview, console == 'IAAS')
                    self.assertEqual('Existing AutoMQ Console → Current Console IAM role' in preview, console == 'existing')

    def test_complete_ec2_and_eks_stories(self):
        for deploy,console_new,wal,az_count,dns,binding,existing,lang,sizing in [
            ('IAAS',False,'EBSWAL',1,'private','pod',False,'en','quick'),
            ('IAAS',True,'S3WAL',3,'private','pod',False,'en','quick'),
            ('K8S',False,'EBSWAL',1,'private','pod',False,'en','quick'),
            ('K8S',True,'FSWAL',3,'private','pod',False,'en','plan'),
            ('K8S',True,'FSWAL',3,'private','pod',False,'zh-CN','plan'),
            ('IAAS',False,'FSWAL',3,'public','pod',True,'en','plan'),
            ('K8S',True,'S3WAL',3,'public','irsa',True,'en','quick')]:
            with self.subTest(deploy=deploy,new=console_new,wal=wal,lang=lang), \
                    tempfile.TemporaryDirectory() as temp, use_language(lang):
                directory=Path(temp);evidence_path=directory/'evidence.json';evidence_path.write_text(json.dumps(evidence()))
                vpc={'VpcId':'vpc-123','CidrBlock':'10.0.0.0/16','State':'available'}
                subnets=[{'SubnetId':f'subnet-{i}','VpcId':'vpc-123','State':'available','AvailabilityZone':f'us-east-1{letter}',
                    'AvailabilityZoneId':f'use1-az{i}','CidrBlock':f'10.0.{i}.0/24','AvailableIpAddressCount':200} for i,letter in enumerate('abc',1)]
                eks_cluster=cluster();eks_cluster['resourcesVpcConfig']['subnetIds']=[x['SubnetId'] for x in subnets]
                expected_type = 'r6i.large' if wal == 'EBSWAL' else 'm7g.xlarge'
                node_evidence = []
                for subnet in subnets:
                    for index in range(8):
                        zone = subnet['AvailabilityZone']
                        node_evidence.append({
                            'metadata': {'name': f'node-{zone}-{index}', 'labels': {
                                'topology.kubernetes.io/zone': zone,
                                'node.kubernetes.io/instance-type': expected_type,
                                'eks.amazonaws.com/nodegroup': 'group'}},
                            'spec': {'taints': [], 'unschedulable': False},
                            'status': {'conditions': [{'type': 'Ready', 'status': 'True'}]},
                        })
                evidence_path.write_text(json.dumps({**evidence(), 'clusterArn': eks_cluster['arn'],
                                                     'nodes': {'items': node_evidence}}))
                roles=[{'RoleName':name,'Arn':f'arn:aws:iam::123456789012:role/{name}','AssumeRolePolicyDocument':{'Statement':[{'Effect':'Allow','Principal':{'Service':'ec2.amazonaws.com'},'Action':'sts:AssumeRole'}]}} for name in ['cluster','console']]
                if deploy == 'K8S':
                    roles[0]['AssumeRolePolicyDocument'] = trust(fixture(), eks_cluster, 'automq', 'automq-sa', binding)
                    if console_new:
                        roles[1]['AssumeRolePolicyDocument'] = trust(fixture(), eks_cluster, 'automq-console', 'automq-console', binding)
                calls=[]
                class FakeAWS:
                    def __init__(self,region): self.region=region
                    def read(self,service,op,*args):
                        calls.append((service,op))
                        def arg(name): return args[args.index(name)+1]
                        if op=='get-caller-identity': return {'Account':'123456789012'}
                        if op=='describe-vpcs': return {'Vpcs':[vpc]}
                        if op=='describe-subnets': return {'Subnets':subnets}
                        if op=='describe-vpc-attribute': return {'EnableDnsHostnames':{'Value':True},'EnableDnsSupport':{'Value':True}}
                        if op=='describe-instance-type-offerings': return {'InstanceTypeOfferings':[{'InstanceType':x} for x in ['r6i.large','m7g.xlarge','t3.large']]}
                        if op=='describe-images': return {'Images':[{'ImageId':'ami-test','RootDeviceName':'/dev/xvda','Architecture':'x86_64','State':'available'}]}
                        if op=='get-parameter': return {'Parameter':{'Value':'ami-test'}}
                        if op=='list-hosted-zones-by-vpc': return {'HostedZoneSummaries':[{'Name':'test.internal.','HostedZoneId':'ZTEST'}]}
                        if op=='get-hosted-zone': return {'HostedZone':{'Id':'/hostedzone/ZTEST','Name':'test.internal.','Config':{'PrivateZone':True}},'VPCs':[{'VPCId':'vpc-123','VPCRegion':'us-east-1'}]}
                        if op=='list-tags-for-resources': return {'ResourceTagSets': [{'ResourceId': 'ZTEST', 'Tags': []}]}
                        if op=='list-tags-for-resource': return {'ResourceTagSet': {'Tags': []}}
                        if op=='describe-security-groups': return {'SecurityGroups':[{'GroupName':'console','GroupId':'sg-test','VpcId':'vpc-123','IpPermissions':[{'IpProtocol':'-1','IpRanges':[{'CidrIp':'10.0.0.0/16'}]}],'IpPermissionsEgress':[]}]}
                        if op=='describe-key-pairs': return {'KeyPairs':[{'KeyName':'key','KeyPairId':'key-id'}]}
                        if op=='list-buckets': return {'Buckets':[{'Name':'existing-data'}]}
                        if op=='get-bucket-location': return {'LocationConstraint':None}
                        if op=='get-bucket-tagging': return {'TagSet':[]}
                        if op=='get-bucket-lifecycle-configuration': return {'Rules':[]}
                        if op=='get-open-id-connect-provider': return {'ClientIDList':['sts.amazonaws.com']}
                        if op=='list-roles': return {'Roles':roles}
                        if op=='get-role': return {'Role':next(r for r in roles if r['RoleName']==arg('--role-name'))}
                        if op=='list-instance-profiles-for-role': return {'InstanceProfiles':[{'Arn':'arn:aws:iam::123456789012:instance-profile/test'}]}
                        if op=='list-attached-role-policies': return {'AttachedPolicies':[]}
                        if op == 'describe-route-tables':
                            return {'RouteTables': [
                                {'RouteTableId': 'rtb-test', 'Associations': [{'Main': True}], 'Routes': [
                                    {'DestinationPrefixListId': 'pl-s3', 'GatewayId': 'vpce-test', 'State': 'active'},
                                    {'DestinationCidrBlock': '0.0.0.0/0', 'NatGatewayId': 'nat-test', 'State': 'active'},
                                ]},
                                {'RouteTableId': 'rtb-public', 'Associations': [{'SubnetId': 'subnet-nat'}], 'Routes': [
                                    {'DestinationCidrBlock': '0.0.0.0/0', 'GatewayId': 'igw-test', 'State': 'active'},
                                ]},
                            ]}
                        if op == 'describe-vpc-endpoints':
                            return {'VpcEndpoints': [
                                {'VpcEndpointId': 'vpce-test', 'VpcId': 'vpc-123', 'ServiceName': 'com.amazonaws.us-east-1.s3',
                                 'VpcEndpointType': 'Gateway', 'State': 'available', 'RouteTableIds': ['rtb-test']},
                                {'VpcEndpointId': 'vpce-ec2', 'VpcId': 'vpc-123', 'ServiceName': 'com.amazonaws.us-east-1.ec2',
                                 'VpcEndpointType': 'Interface', 'State': 'available', 'PrivateDnsEnabled': True,
                                 'SubnetIds': [row['SubnetId'] for row in subnets], 'Groups': [{'GroupId': 'sg-test'}]},
                            ]}
                        if op == 'describe-nat-gateways':
                            return {'NatGateways': [{'NatGatewayId': 'nat-test', 'VpcId': 'vpc-123', 'State': 'available',
                                                     'ConnectivityType': 'public', 'SubnetId': 'subnet-nat'}]}
                        if op=='list-clusters': return {'clusters':['test-eks']}
                        if op=='describe-cluster': return {'cluster':eks_cluster}
                        if op=='list-nodegroups': return {'nodegroups':['group']}
                        if op=='describe-nodegroup': return {'nodegroup':{'nodegroupName':'group','status':'ACTIVE','instanceTypes':[expected_type],'subnets':[x['SubnetId'] for x in subnets],'scalingConfig':{'maxSize':10,'desiredSize':4},'taints':[]}}
                        if op=='list-addons': return {'addons':['eks-pod-identity-agent']}
                        if op=='describe-addon': return {'addon':{'status':'ACTIVE'}}
                        if op=='list-pod-identity-associations': return {'associations':[{'associationId': arg('--namespace')}]}
                        if op=='describe-pod-identity-association': return {'association':{'roleArn': roles[arg('--association-id') == 'automq-console']['Arn']}}
                        if op=='list-access-entries': return {'accessEntries':[roles[1]['Arn']]}
                        if op=='describe-access-entry': return {'accessEntry':{'type':'STANDARD'}}
                        if op=='list-associated-access-policies': return {'associatedAccessPolicies':[{'policyArn':'arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy','accessScope':{'type':'cluster'}}]}
                        raise AssertionError((service,op,args))
                class AutoUI(UI):
                    def __init__(self): super().__init__(show=lambda _:None);self.multi_count=0;self.role_count=0
                    def section(self, title):
                        self.last_title = title
                        self.show(title)
                    def confirm(self,text,*,details=None): pass
                    def preparation(self,*args,**kwargs): return 'b'
                    def choose(self,title,fetch,label,identity,current=None,prepare=None,refresh=True,**display_options):
                        rows=fetch()
                        platform_prompt = ('Choose the deployment platform for Kafka and Console' if console_new
                                           else 'Choose the deployment platform for Kafka')
                        preferred={'How do you want to deploy AutoMQ?':'new' if console_new else 'existing',platform_prompt:deploy,
                            'How many availability zones should the Kafka cluster run in?':str(az_count),
                            'How do you want to size Kafka?':sizing,
                            'WAL storage':wal,'DNS mode':dns,'AWS workload identity':binding,
                            'Data Bucket':'existing' if existing else 'managed','Security group preparation':'existing' if existing else 'managed',
                            'Prometheus Remote Write':'noauth' if existing else 'off','Schema Registry':'on' if existing else 'off'}
                        preferred['How do you want to collect EKS check results?'] = 'import'
                        preferred['Who will prepare the deployment?'] = 'later'
                        preferred['How will you run this deployment?'] = 'later'
                        if console_new:
                            preferred['How will you open Console?'] = 'local' if deploy == 'K8S' else 'private'
                        preferred = {tr(label): choice for label, choice in preferred.items()}
                        if title in preferred and isinstance(rows[0],tuple): return next(x for x in rows if identity(x)==preferred[title])
                        if title in (tr('How should {0} get its IAM role?', 'Kafka'),
                                     tr('How should {0} get its IAM role?', 'AutoMQ Console')):
                            return next(row for row in rows if identity(row) == 'existing')
                        if title in (tr('Select Role'), tr('IAM Role')):
                            role_name = ('cluster', 'console')[self.role_count]
                            self.role_count += 1
                            return next(row for row in rows if identity(row) == role_name)
                        return rows[0]
                    def prompt(self,text,current=None,**display_options):
                        if text == tr('Enter cluster name'): return 'full-story'
                        if text == tr('Peak Kafka write rate in MiB/s'):
                            assert sizing == 'plan', 'Quick start requested a write estimate'
                            return '10'
                        if text == tr('Peak Kafka read rate across all consumer groups (MiB/s)'):
                            assert sizing == 'plan', 'Quick start requested a read estimate'
                            return '700'
                        if text == tr('Additional concurrent replay read rate (MiB/s, optional)'):
                            return '0'
                        if text == tr('Remote Write URL'): return 'https://metrics.example/api/v1/write'
                        if text == tr('EKS check results file path'): return str(evidence_path)
                        if text == tr('Enter numbers separated by commas (example: 1,2,3).'):
                            self.multi_count+=1
                            # compute subnet first, transport/auth next, EFS subnets last, Console subnet last for EC2/existing.
                            if self.last_title in [tr('Kafka node subnets'), tr('EFS mount-target subnets'), tr('NLB subnets')]:
                                return ','.join(str(i) for i in range(1,az_count+1))
                            return '1'
                        return current or ''
                home={'environmentId':'env-test','clientId':'id','clientSecret':'SECRET_HOME','region':'us-east-1','opsBucket':{'bucketName':'ops-test'}}
                encoded=base64.b64encode(json.dumps(home).encode()).decode()
                command=f'docker run -e CONFIG={encoded} -e CLOUD_PROVIDER=aws automq.azurecr.io/automq/automq-byoc-console:8.4.7-aws'
                transcript = []
                def record(text):
                    if str(text).startswith(('\nERROR:', '\n错误：')):
                        raise AssertionError(text)
                    transcript.append(str(text))
                with (
                    patch('setup.read_home_command', return_value=command),
                    patch('getpass.getpass', return_value='LONG_TEST_PASSWORD'),
                    patch('home.prepare_public_dns', return_value={
                        'hostedZoneId': 'ZPUBLIC', 'crossAccountRole': 'arn:aws:iam::999999999999:role/dns',
                    }),
                    patch('eks.read_eks_nodes', return_value={'nodes': {'items': node_evidence}}),
                    patch('eks_console.check_console_capacity'),
                    patch.object(AWSWizard, 'precheck_eks_access', return_value=True),
                    patch.object(AWSWizard, '_eks_access_env', None, create=True),
                ):
                    wizard=AWSWizard(directory/'out',AutoUI(),FakeAWS,home_reader=lambda _: {'available':True},
                                     organized=console_new)
                    wizard.ui.show=record
                    state=wizard.run()
                visible_nodes = [node for node in wizard.nodes if wizard.node_enabled(node)]
                self.assertEqual('client_network' in visible_nodes, deploy == 'IAAS')
                review = json.loads((wizard.directory / 'review.json').read_text())
                self.assertEqual(review.get('consoleDeploy'), deploy if console_new else None)
                self.assertEqual('console_web' in visible_nodes, console_new)
                if console_new:
                    self.assertEqual(review['consoleAccess']['mode'], 'local' if deploy == 'K8S' else 'private')
                else:
                    self.assertNotIn('consoleAccess', review)
                if deploy == 'K8S':
                    self.assertLess(visible_nodes.index('eks_target'), visible_nodes.index('network'))
                for index, node in enumerate(visible_nodes, 1):
                    heading = tr('Step {0} | {1}', index, tr(wizard.NODE_TITLES[node]))
                    body = (line for line in transcript[transcript.index(heading) + 1:] if line.strip())
                    self.assertEqual(next(body), tr('Step overview'), node)
                    self.assertEqual(next(body), tr(wizard.NODE_PURPOSES[node]), node)
                preview_title = tr('Permissions for this deployment')
                self.assertEqual(transcript.count(preview_title), 1)
                first_role_step = 'cluster_binding' if deploy == 'K8S' else 'cluster_identity'
                last_role_step = 'console_identity'
                first_heading = tr('Step {0} | {1}', visible_nodes.index(first_role_step) + 1, tr(wizard.NODE_TITLES[first_role_step]))
                last_heading = tr('Step {0} | {1}', visible_nodes.index(last_role_step) + 1, tr(wizard.NODE_TITLES[last_role_step]))
                self.assertLess(transcript.index(first_heading), transcript.index(preview_title))
                self.assertLess(transcript.index(preview_title), transcript.index(last_heading))
                milestone_lines = [
                    tr('Deployment summary'),
                    tr('Permissions and cluster creation'),
                    tr('Deploy AutoMQ Console and Kafka') if console_new else tr('Deploy Kafka through an existing AutoMQ Console'),
                    tr('Share the permission preparation directory with your IAM administrator. Use the AWS CLI scripts or Terraform instructions in the file guide to deploy.'),
                ]
                from deployment_layout import section_directory
                guide = directory / 'out' / ('README.md' if console_new else 'deployment-files.md')
                self.assertIn('--deploy-from ', guide.read_text())
                self.assertNotIn('   bash signed-create/create-cluster.sh', transcript)
                positions = [transcript.index(line) for line in milestone_lines]
                self.assertEqual(positions, sorted(positions))
                self.assertNotIn('SECRET_HOME', '\n'.join(transcript))
                output=wizard.directory
                bundle = output / 'deployment-preparation'
                plan = json.loads((bundle / 'preparation-plan.json').read_text())
                self.assertNotIn('SECRET_HOME', (bundle / 'preparation-plan.json').read_text())
                self.assertNotIn('LONG_TEST_PASSWORD', (bundle / 'preparation-plan.json').read_text())
                self.assertEqual(bool(plan['accessCluster']), deploy == 'K8S')
                self.assertEqual('binding' in plan['roles'][1], console_new and deploy == 'K8S')
                admin_guide = (bundle / 'README.md').read_text()
                self.assertEqual(tr('If needed, install the EKS Pod Identity Agent for the selected service accounts.') in admin_guide,
                                 deploy == 'K8S' and binding == 'pod')
                self.assertEqual(tr('If needed, configure the IAM OIDC provider for the selected EKS clusters.') in admin_guide,
                                 deploy == 'K8S' and binding == 'irsa')
                for file in bundle.glob('*.sh'):
                    subprocess.run(['bash', '-n', str(file)], check=True)
                body=json.loads((section_directory(output, 'cluster')/'cluster-request.json').read_text())
                self.assertEqual(body['spec']['deployType'],deploy)
                self.assertEqual(body['features']['walMode'],wal)
                self.assertEqual(len(body['spec']['networks']),az_count)
                review = json.loads((output/'review.json').read_text())
                if console_new and deploy == 'K8S':
                    self.assertEqual(review['consoleEksArn'], plan['accessCluster']['arn'])
                    self.assertEqual(body['spec']['kubernetesClusterId'], plan['accessCluster']['name'])
                self.assertEqual(review['sizingMode'], sizing)
                self.assertEqual(review['peakBytesInMiBps'], 10 if sizing == 'plan' else None)
                self.assertEqual(review['peakBytesOutMiBps'], 700 if sizing == 'plan' else None)
                self.assertEqual(review['peakReplayBytesOutMiBps'], 0 if sizing == 'plan' else None)
                self.assertEqual(body['spec']['reservedNodeCount'], 6 if sizing == 'plan' else 3)
                if deploy == 'IAAS':
                    self.assertEqual(body['spec']['nodeConfig']['instanceTypes'],
                                     ['r6i.large' if wal == 'EBSWAL' else 'm7g.xlarge'])
                for file in output.glob('*.sh'): subprocess.run(['bash','-n',str(file)],check=True)
                self.assertNotIn('SECRET_HOME',(output/'review.json').read_text())
                if deploy=='K8S':
                    self.assertEqual(body['spec']['kubernetesServiceAccount'],'automq-sa')
                    self.assertEqual(body['spec']['nodeConfig']['instanceTypes'], [expected_type])
                if console_new and deploy=='K8S':
                    console_directory = section_directory(output, 'console')
                    review = json.loads((output/'review.json').read_text())
                    config = review['consoleKubeconfig']
                    self.assertEqual(config, 'eks-test-eks.kubeconfig')
                    self.assertIn(f'--kubeconfig {config}', (console_directory/'install-console-eks.sh').read_text())
                    self.assertIn(f'--kubeconfig {config}', (console_directory/'access-console.sh').read_text())
                    if lang == 'zh-CN':
                        self.assertIn('安装 EKS Console', (console_directory/'CONSOLE-INSTALL.md').read_text())

class BoundaryTests(unittest.TestCase):
    def test_explicit_local_test_tls_needs_no_file_input(self):
        from certificates import local_test_tls, prepared_private_key_path, validate_key, verify_server_chain
        from core import export
        from deployment_files import local_test_ca_link
        from deployment_layout import create_bundle

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'trial bundle'
            output = create_bundle(root)
            domain = 'demo.internal'
            csr_key = prepared_private_key_path(output, domain)
            csr_key.parent.mkdir(parents=True)
            csr_key.write_text('existing separate CSR key fixture')
            for mode in ('new', 'existing'):
                for language in ('en', 'zh-CN'):
                    with self.subTest(mode=mode, language=language), use_language(language):
                        messages = []
                        answers = iter(['3'])
                        wizard = AWSWizard(output, UI(lambda _: next(answers), messages.append), resume=True)
                        wizard.state = dict(fixture(), console_mode=mode, dns_mode='private',
                                            transport=['tls'], auth=['sasl'])
                        wizard.state['zone']['Name'] = domain
                        wizard.certificate()
                        self.assertTrue(wizard.state['local_test_tls'])
                        self.assertFalse(wizard.node_enabled('private_key'))
                        self.assertFalse(wizard.node_enabled('client_ca'))
                        material = wizard.state['tls_material']
                        validate_key(material['certificateChain'], material['privateKey'])
                        verify_server_chain(material['certificateChain'], material['certificateAuthority'], domain)
                        path, reused = local_test_tls(output, domain)
                        self.assertEqual(material, reused)
                        self.assertEqual({file.name for file in path.iterdir()}, {'ca.pem', 'server.pem', 'server.key'})
                        self.assertTrue(all(file.stat().st_mode & 0o777 == 0o600 for file in path.iterdir()))
                        self.assertIn(str(path / 'ca.pem'), '\n'.join(messages))
                        self.assertNotIn(material['privateKey'], '\n'.join(messages))
                        self.assertEqual(csr_key.read_text(), 'existing separate CSR key fixture')
                        security = request_body(wizard.state)['features']['security']
                        self.assertTrue(security['tlsHostnameValidationEnabled'])
                        self.assertEqual(security['certificateAuthority'], material['certificateAuthority'])
                        export(output, wizard.state)
                        self.assertEqual((root / 'kafka-test-ca.pem').read_text(), material['certificateAuthority'])
                        self.assertIn('[kafka-test-ca.pem](kafka-test-ca.pem)', local_test_ca_link(output))
                        # Switching to the existing-file route restores the normal key and CA prompts.
                        wizard.ui.read = lambda _: next(existing)
                        existing = iter(['1', str(path / 'server.pem')])
                        wizard.certificate()
                        self.assertFalse(wizard.state.get('local_test_tls'))
                        self.assertTrue(wizard.node_enabled('private_key'))
                        self.assertTrue(wizard.node_enabled('client_ca'))

    def test_local_test_tls_refuses_incomplete_bundle_and_preserves_mtls_options(self):
        from certificates import local_test_tls

        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / 'out'
            path, _ = local_test_tls(output, 'demo.internal')
            inode = (path / 'server.key').stat().st_ino
            (path / 'ca.pem').unlink()
            with self.assertRaisesRegex(SetupError, 'incomplete'):
                local_test_tls(output, 'demo.internal')
            self.assertEqual((path / 'server.key').stat().st_ino, inode)
            wizard = AWSWizard(output, UI(show=lambda _: None))
            wizard.state = dict(fixture(), dns_mode='private', transport=['tls'], auth=['mtls'],
                                local_test_tls=True)
            wizard.state['zone']['Name'] = 'demo.internal'
            with patch.object(wizard, 'option', side_effect=Back()) as select:
                with self.assertRaises(Back):
                    wizard.certificate()
            self.assertEqual([row[0] for row in select.call_args.args[1]], ['file', 'command', 'test'])
            self.assertTrue(wizard.node_enabled('private_key'))
            self.assertTrue(wizard.node_enabled('client_ca'))

    def test_certificate_preparation_reuses_csr_and_explains_unsigned_input(self):
        from certificates import certificate_info, openssl_binary, preparation, validate_key, verify_server_chain

        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / 'bundle with spaces'
            domain = 'demo.internal'
            script = preparation(output, domain)
            certificate_dir = output.with_name(output.name + '-tls') / domain
            csr = certificate_dir / 'server.csr'
            key = certificate_dir / 'server.key'
            command = ['bash', str(script)]
            output_text = subprocess.run(command, capture_output=True, text=True, check=True).stdout
            self.assertIn(str(certificate_dir.resolve() / 'server.csr'), output_text)
            self.assertIn('Send only server.csr to your CA', output_text)
            self.assertEqual(key.stat().st_mode & 0o777, 0o600)
            self.assertFalse((output / 'server.key').exists())
            inode = key.stat().st_ino
            subprocess.run(command, capture_output=True, check=True)
            self.assertEqual(key.stat().st_ino, inode)
            with self.assertRaisesRegex(SetupError, 'certificate signing request'):
                certificate_info(csr.read_text(), domain)

            ca_key, ca, leaf = (certificate_dir / name for name in ('ca.key', 'ca.pem', 'server-chain.pem'))
            binary = openssl_binary()
            subprocess.run([binary, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '90',
                            '-subj', '/CN=Fixture CA', '-addext', 'basicConstraints=critical,CA:TRUE',
                            '-keyout', str(ca_key), '-out', str(ca)], capture_output=True, check=True)
            extensions = certificate_dir / 'server.ext'
            extensions.write_text('subjectAltName=DNS:*.demo.internal\nextendedKeyUsage=serverAuth\n')
            subprocess.run([binary, 'x509', '-req', '-in', str(csr), '-CA', str(ca), '-CAkey', str(ca_key),
                            '-set_serial', '1', '-days', '60', '-extfile', str(extensions), '-out', str(leaf)],
                           capture_output=True, check=True)
            validate_key(leaf.read_text(), key.read_text())
            verify_server_chain(leaf.read_text(), ca.read_text(), domain)

            # The CSR path is already known after local preparation. Do not
            # require the operator to type it again; Enter accepts the default.
            for mode in ('new', 'existing'):
                with self.subTest(mode=mode):
                    messages = []
                    answers = iter(['2', 'r', str(leaf), ''])
                    wizard = AWSWizard(output, UI(lambda _: next(answers), messages.append), resume=True)
                    wizard.state = dict(fixture(), console_mode=mode)
                    wizard.state['zone']['Name'] = domain
                    wizard.certificate()
                    wizard.private_key()
                    self.assertEqual(wizard.state['tls_material']['privateKey'], key.read_text())
                    self.assertIn(str(key.resolve()), '\n'.join(messages))
                    self.assertNotIn(key.read_text(), '\n'.join(messages))

            # The known path cannot bypass key matching, and remains editable.
            messages = []
            answers = iter(['2', 'r', str(leaf), str(ca_key)])
            wizard = AWSWizard(output, UI(lambda _: next(answers), messages.append), resume=True)
            wizard.state = fixture()
            wizard.state['zone']['Name'] = domain
            wizard.certificate()
            with self.assertRaisesRegex(SetupError, 'does not match'):
                wizard.private_key()

            # If the key is moved after issuing the certificate, manual entry
            # is still required and works without a stale generated default.
            moved = key.with_name('moved.key')
            key.rename(moved)
            messages.clear()
            wizard.ui.read = lambda _: str(moved)
            wizard.private_key()
            self.assertEqual(wizard.state['tls_material']['privateKey'], moved.read_text())
            self.assertNotIn('Current/default:', '\n'.join(messages))

            # Selecting an existing chain after the CSR route must not offer a
            # stale generated path, even if the old file becomes available again.
            moved.rename(key)
            messages.clear()
            answers = iter(['1', str(leaf), str(key)])
            wizard.ui.read = lambda _: next(answers)
            wizard.certificate()
            self.assertNotIn('prepared_private_key_path', wizard.state)
            messages.clear()
            wizard.private_key()
            self.assertNotIn('Current/default:', '\n'.join(messages))
            self.assertEqual(wizard.state['tls_material']['privateKey'], key.read_text())

    def test_real_pem_validation_and_wrong_key(self):
        from certificates import certificate_info,validate_key
        with tempfile.TemporaryDirectory() as temp:
            p=Path(temp)
            for name in ['one','two']:
                subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-keyout',str(p/(name+'.key')),
                    '-out',str(p/(name+'.crt')),'-days','1','-subj','/CN=*.test.internal','-addext','subjectAltName=DNS:*.test.internal'],capture_output=True,check=True)
            cert=(p/'one.crt').read_text(); key=(p/'one.key').read_text()
            certificate_info(cert,'test.internal.')
            validate_key(cert,key)
            with self.assertRaises(SetupError): certificate_info(cert,'different.internal')
            with self.assertRaises(SetupError): validate_key(cert,(p/'two.key').read_text())

    def test_public_dns_metrics_fsx_request(self):
        state=fixture();state.update(dns_mode='public',public_dns={'crossAccountRole':'arn:aws:iam::999999999999:role/dns'},
            wal='FSWAL',filesystem=filesystem(2500,'ONTAP_V2'),transport=['tls'],auth=['sasl','mtls'],tls_material={'certificateAuthority':'CA'},
            metrics={'enabled':True,'authType':'noauth','endPoint':'https://metrics.example/api/v1/write','labels':[]},
            schema=True,tags=[{'name':'team','value':'streaming'}])
        body=request_body(state)
        self.assertEqual(body['features']['metricsExporter']['prometheus']['authType'],'noauth')
        self.assertEqual(body['spec']['fileSystemForFsWal']['fileSystemCount'],9)
        c,p=policies(state)
        self.assertIn('fsx:CreateFileSystem',json.dumps(p))
        self.assertNotIn('elasticfilesystem:CreateFileSystem',json.dumps(p))
        self.assertIn('arn:aws:iam::999999999999:role/dns',json.dumps(c))
        self.assertNotIn('<',json.dumps(p))

    def test_sg_commands_include_internal_and_selected_client_ports(self):
        from resources import sg_rules,sg_command,bucket_command
        state=fixture();state.update(auth=['sasl'],listeners=listeners(['tls'],['sasl']),schema=True)
        state['vpc']['CidrBlock']='10.0.0.0/16'
        rules=sg_rules(state)
        self.assertEqual({x[0] for x in rules},{22,9090,9102,9103,9112,8081})
        with tempfile.TemporaryDirectory() as temp:
            for path in [sg_command(Path(temp),state,'cluster-sg',rules),bucket_command(Path(temp),state)]:
                subprocess.run(['bash','-n',str(path)],check=True)
                self.assertNotIn('put-bucket-lifecycle',path.read_text())

    def test_missing_components_generate_separate_roles(self):
        from eks import component_commands
        state=fixture();state.update(wal='FSWAL')
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp); command=component_commands(path,state,cluster(),{},'test')
            text=command.read_text()
            for value in ['aws-ebs-csi-driver','aws-efs-csi-driver','aws-load-balancer-controller','1.10.0']:
                self.assertIn(value,text)
            self.assertNotIn('--override-existing-serviceaccounts',text)
            self.assertFalse(list(path.glob('automq-disk-eks-*')))
            subprocess.run(['bash','-n',str(command)],check=True)
