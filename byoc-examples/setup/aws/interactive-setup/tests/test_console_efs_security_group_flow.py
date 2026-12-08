"""Console EFS lists verified node groups and keeps explicit manual verification."""
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from core import SetupError
from flows import AWSWizard
from setup import UI
from test_complete import cluster
from test_setup import fixture


GROUP = {'GroupId': 'sg-0123456789abcdef0', 'GroupName': 'eks-workers', 'VpcId': 'vpc-123'}


class ConsoleEFSNodeGroupFlowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.output = []
        self.wizard = AWSWizard(Path(directory.name) / 'deployment', UI(show=self.output.append))
        self.wizard.state.update(fixture(), configuration_mode='automatic', console_eks=cluster(),
                                 console_eks_subnets=[{'SubnetId': 'subnet-123', 'AvailabilityZone': 'us-east-1a'}])
        self.wizard.aws = Mock()

    def test_automatic_lists_verified_groups_and_rechecks_the_selection(self):
        self.wizard.ui.read = Mock(return_value='1')
        self.wizard.manual_input = Mock(side_effect=AssertionError('Automatic selection must not ask for an ID'))
        with patch('console_node_network.console_node_security_groups', return_value=[GROUP]) as discover:
            selected = self.wizard.discover_console_efs_node_group({})
        self.assertEqual(selected, GROUP['GroupId'])
        self.assertEqual(discover.call_count, 2)
        self.assertIn('eks-workers | ' + GROUP['GroupId'] + ' (recommended)', '\n'.join(self.output))

    def test_multiple_matches_do_not_recommend_the_cluster_security_group(self):
        cluster_group = dict(GROUP, GroupId='sg-0123456789abcdef1', GroupName='eks-cluster')
        self.wizard.state['console_eks']['resourcesVpcConfig']['clusterSecurityGroupId'] = cluster_group['GroupId']
        self.wizard.ui.read = Mock(return_value='1')
        with patch('console_node_network.console_node_security_groups', return_value=[GROUP, cluster_group]):
            self.assertEqual(self.wizard.discover_console_efs_node_group({}), GROUP['GroupId'])
        output = '\n'.join(self.output)
        self.assertIn('Choose the group dedicated to your Console nodes', output)
        self.assertNotIn('(recommended)', output)

    def test_recheck_blocks_a_group_that_no_longer_covers_nodes(self):
        self.wizard.ui.read = Mock(return_value='1')
        with patch('console_node_network.console_node_security_groups', side_effect=[[GROUP], []]):
            with self.assertRaisesRegex(SetupError, 'no longer covers'):
                self.wizard.discover_console_efs_node_group({})

    def test_manual_shortcut_keeps_explicit_verification_in_automatic_mode(self):
        answers = iter(['m', GROUP['GroupId'], 'yes'])
        self.wizard.ui.read = lambda _: next(answers)
        with patch('console_node_network.console_node_security_groups', return_value=[GROUP]):
            value = self.wizard.resource('network', lambda: self.wizard.discover_console_efs_node_group({}),
                                        lambda: self.wizard.manual_console_efs_node_group({}))
        self.assertEqual(value, GROUP['GroupId'])
        self.assertIn('manual_confirmations', self.wizard.state)
        self.wizard.aws.read.assert_not_called()

    def test_manual_entry_records_vpc_and_node_attachment_checks_without_cloud_reads(self):
        self.wizard.state['configuration_mode'] = 'manual'
        answers = iter([GROUP['GroupId'], 'yes'])
        self.wizard.ui.read = lambda _: next(answers)
        self.assertEqual(self.wizard.manual_console_efs_node_group({}), GROUP['GroupId'])
        self.wizard.aws.read.assert_not_called()
        record = self.wizard.state['manual_confirmations']['EKS node security group for Console EFS']
        self.assertIn('attached to every eligible Console node', '\n'.join(record['requirements']))
        self.assertEqual(len(record['commands']), 3)
        self.assertIn('VpcId vpc-123', record['commands'][0].expected)
        self.assertIn('spec.providerID', record['commands'][1].expected)
        self.assertIn('Name=instance.group-id,Values=' + GROUP['GroupId'], record['commands'][2].command)
        self.assertIn('Every eligible Console node', record['commands'][2].expected)
        command = record['commands'][1].command
        self.assertIn('--context ' + cluster()['arn'], command)
        self.assertEqual(subprocess.run(['bash', '-n'], input=command, text=True,
                                        capture_output=True).returncode, 0)

    def test_handoff_uses_node_results_without_requiring_a_local_kubernetes_read(self):
        nodes = [{'spec': {'providerID': 'aws:///us-east-1a/i-0123456789abcdef0'}}]
        self.wizard.state.update(eks_access_handoff=cluster()['arn'],
                                 **{'console-eks_evidence': {'clusterArn': cluster()['arn'], 'nodes': {'items': nodes}}})
        self.wizard.ui.read = Mock(return_value='1')
        with patch('console_node_network.console_node_security_groups', return_value=[GROUP]) as discover:
            self.wizard.discover_console_efs_node_group({})
        self.assertEqual(discover.call_args.kwargs['nodes'], nodes)

    def test_manual_eks_group_keeps_storage_selection_offline(self):
        self.wizard.state.update(console_deploy='K8S', manual_groups=['eks'])
        self.wizard.option = Mock(return_value='create')
        self.wizard.manual_console_efs_node_group = Mock(return_value=GROUP['GroupId'])
        self.wizard.discover_console_efs_node_group = Mock(side_effect=AssertionError('Manual EKS must stay offline'))
        self.wizard.console_storage()
        self.wizard.manual_console_efs_node_group.assert_called_once()
        self.assertEqual(self.wizard.state['console_efs']['securityGroup'], GROUP['GroupId'])
        self.wizard.aws.read.assert_not_called()


if __name__ == '__main__':
    unittest.main()
