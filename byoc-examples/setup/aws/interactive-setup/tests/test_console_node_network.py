"""Verify Console EFS source groups belong to every eligible EKS node."""
import copy
import unittest
from unittest.mock import Mock, patch

from console_node_network import console_node_security_groups
from core import SetupError
from deployment_preparation import PreparationError


VPC = 'vpc-test'
FIRST = 'i-00000000000000001'
SECOND = 'i-00000000000000002'
COMMON = 'sg-00000000000000001'
ONLY_FIRST = 'sg-00000000000000002'
ONLY_SECOND = 'sg-00000000000000003'
UNATTACHED = 'sg-00000000000000004'


def node(identifier, zone, *, ready=True, **spec):
    return {'metadata': {'name': identifier, 'labels': {'topology.kubernetes.io/zone': zone}},
            'spec': {'providerID': f'aws:///{zone}/{identifier}', **spec},
            'status': {'conditions': [{'type': 'Ready', 'status': 'True' if ready else 'False'}]}}


def instance(identifier, zone, groups):
    return {'InstanceId': identifier, 'VpcId': VPC, 'State': {'Name': 'running'},
            'Placement': {'AvailabilityZone': zone},
            'SecurityGroups': [{'GroupId': group} for group in groups]}


class ConsoleNodeNetworkTests(unittest.TestCase):
    def setUp(self):
        self.cluster = {'name': 'demo', 'resourcesVpcConfig': {
            'vpcId': VPC, 'clusterSecurityGroupId': UNATTACHED}}
        self.subnets = [{'AvailabilityZone': 'us-east-1b'}, {'AvailabilityZone': 'us-east-1a'}]
        self.nodes = [node(FIRST, 'us-east-1a'), node(SECOND, 'us-east-1b')]
        self.instances = {
            FIRST: instance(FIRST, 'us-east-1a', [COMMON, ONLY_FIRST]),
            SECOND: instance(SECOND, 'us-east-1b', [COMMON, ONLY_SECOND]),
        }
        self.groups = {identifier: {'GroupId': identifier, 'GroupName': 'group-' + identifier,
                                    'VpcId': VPC} for identifier in (COMMON, ONLY_FIRST, ONLY_SECOND, UNATTACHED)}
        self.read = Mock(side_effect=self.aws)

    def aws(self, service, operation, *args):
        self.assertEqual(service, 'ec2')
        if operation == 'describe-instances':
            self.assertEqual(args[0], '--instance-ids')
            return {'Reservations': [{'Instances': [self.instances[identifier]
                                                    for identifier in args[1:] if identifier in self.instances]}]}
        if operation == 'describe-security-groups':
            self.assertEqual(args[0], '--group-ids')
            return {'SecurityGroups': [self.groups[identifier] for identifier in args[1:] if identifier in self.groups]}
        self.fail('Unexpected operation: ' + operation)

    def resolve(self, nodes=None):
        return console_node_security_groups('us-east-1', self.cluster, self.subnets, self.read,
                                            nodes=self.nodes if nodes is None else nodes)

    def test_only_groups_actually_shared_by_all_nodes_are_returned(self):
        before = copy.deepcopy((self.nodes, self.instances, self.groups))
        self.assertEqual(self.resolve(), [self.groups[COMMON]])
        self.read.assert_any_call('ec2', 'describe-instances', '--instance-ids', FIRST, SECOND)
        self.read.assert_any_call('ec2', 'describe-security-groups', '--group-ids', COMMON)
        self.assertEqual((self.nodes, self.instances, self.groups), before)
        self.assertNotIn(UNATTACHED, str(self.read.call_args_list))

    def test_nodes_are_read_using_selected_zones_when_not_handed_off(self):
        with patch('eks.read_eks_nodes', return_value={'nodes': {'items': self.nodes}}) as collect:
            self.assertEqual(console_node_security_groups(
                'us-east-1', self.cluster, self.subnets, self.read), [self.groups[COMMON]])
        collect.assert_called_once_with('us-east-1', self.cluster,
                                        'topology.kubernetes.io/zone in (us-east-1a,us-east-1b)')

    def test_handoff_results_do_not_call_kubernetes(self):
        with patch('eks.read_eks_nodes', side_effect=AssertionError('No local Kubernetes access')) as collect:
            self.assertEqual(self.resolve(), [self.groups[COMMON]])
        collect.assert_not_called()

    def test_wrong_instance_vpc_or_zone_stops_selection(self):
        for field, value in (('VpcId', 'vpc-other'), ('Placement', {'AvailabilityZone': 'us-east-1c'})):
            with self.subTest(field=field):
                original = copy.deepcopy(self.instances[FIRST])
                self.instances[FIRST][field] = value
                with self.assertRaisesRegex(SetupError, 'outside the deployment VPC or selected availability zone'):
                    self.resolve()
                self.instances[FIRST] = original

    def test_stopped_node_instance_cannot_be_a_source(self):
        self.instances[FIRST]['State']['Name'] = 'stopped'
        with self.assertRaisesRegex(SetupError, 'not running'):
            self.resolve()

    def test_no_shared_group_does_not_offer_a_group_covering_only_one_node(self):
        self.instances[FIRST]['SecurityGroups'] = [{'GroupId': ONLY_FIRST}]
        self.instances[SECOND]['SecurityGroups'] = [{'GroupId': ONLY_SECOND}]
        with self.assertRaisesRegex(SetupError, 'no security group in common'):
            self.resolve()
        self.assertTrue(all(call.args[1] != 'describe-security-groups' for call in self.read.call_args_list))

    def test_ineligible_nodes_are_excluded_without_requesting_their_instances(self):
        excluded = [
            node('not-a-valid-instance', 'us-east-1a', taints=[{'key': 'dedicated', 'effect': 'NoSchedule'}]),
            node('not-a-valid-instance', 'us-east-1a', taints=[{'key': 'draining', 'effect': 'NoExecute'}]),
            node('not-a-valid-instance', 'us-east-1a', unschedulable=True),
            node('not-a-valid-instance', 'us-east-1a', ready=False),
            node('not-a-valid-instance', 'us-east-1c'),
        ]
        self.resolve([self.nodes[0], *excluded])
        self.read.assert_any_call('ec2', 'describe-instances', '--instance-ids', FIRST)

    def test_prefer_no_schedule_does_not_exclude_a_console_node(self):
        self.nodes[1]['spec']['taints'] = [{'key': 'preferred', 'effect': 'PreferNoSchedule'}]
        self.assertEqual(self.resolve(), [self.groups[COMMON]])

    def test_no_eligible_nodes_stops_selection(self):
        with self.assertRaisesRegex(SetupError, 'No Ready node'):
            self.resolve([])
        self.read.assert_not_called()

    def test_missing_or_mismatched_provider_id_requires_fresh_results(self):
        for provider in (None, '', 'i-00000000000000001', 'aws:///us-east-1b/' + FIRST,
                         'aws:///us-east-1a/i-invalid'):
            with self.subTest(provider=provider):
                self.nodes[0]['spec']['providerID'] = provider
                with self.assertRaisesRegex(SetupError, 'fresh EKS results with node provider IDs'):
                    self.resolve()
        self.read.assert_not_called()

    def test_incomplete_instance_or_node_responses_stop_selection(self):
        del self.instances[SECOND]
        with self.assertRaisesRegex(SetupError, 'network data is incomplete'):
            self.resolve()
        self.read.reset_mock()
        with self.assertRaisesRegex(SetupError, 'network data is incomplete'):
            self.resolve([{}])
        self.read.assert_not_called()

    def test_security_group_vpc_and_complete_response_are_verified(self):
        self.groups[COMMON]['VpcId'] = 'vpc-other'
        with self.assertRaisesRegex(SetupError, 'could not be verified in VPC'):
            self.resolve()
        del self.groups[COMMON]
        with self.assertRaisesRegex(SetupError, 'could not be verified in VPC'):
            self.resolve()

    def test_kubernetes_read_failure_explains_how_to_recover(self):
        with patch('eks.read_eks_nodes', side_effect=PreparationError('network timeout')):
            with self.assertRaisesRegex(SetupError, 'Check Kubernetes API access and node read permissions'):
                console_node_security_groups('us-east-1', self.cluster, self.subnets, self.read)
        self.read.assert_not_called()


if __name__ == '__main__':
    unittest.main()
