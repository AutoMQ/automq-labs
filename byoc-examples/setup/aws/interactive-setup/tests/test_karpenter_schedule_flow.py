"""Default scheduling needs no file and keeps Kafka inside the selected pool."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

import yaml

from core import SetupError
from flows import AWSWizard
from setup import UI
from test_complete import cluster


class KarpenterScheduleFlowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.wizard = AWSWizard(Path(directory.name) / 'deployment', UI(show=lambda _: None))
        self.wizard.state.update(configuration_mode='automatic', capacity_mode='karpenter',
                                 karpenter_nodepool='kafka-pool', eks=cluster(), instance_type='m7g.xlarge',
                                 home={'region': 'us-east-1'}, account='123456789012',
                                 instance_spec={'type': 'm7g.xlarge', 'architecture': 'arm', 'cpu': 4, 'memoryGiB': 16})
        self.evidence = {'clusterArn': cluster()['arn'], 'nodepools': {'items': [{
            'metadata': {'name': 'kafka-pool'},
            'spec': {'template': {'spec': {'taints': [
                {'key': 'dedicated', 'value': 'automq', 'effect': 'NoSchedule'},
            ], 'requirements': []}}},
        }]}}
        self.wizard.state['automq-eks_evidence'] = self.evidence
        self.wizard.ui.read = Mock(return_value='')
        self.wizard.file = Mock(side_effect=AssertionError('Default scheduling must not ask for a file'))

    def test_default_uses_pool_taints_without_requesting_a_file(self):
        self.wizard.eks_schedule()
        self.wizard.file.assert_not_called()
        schedule = json.loads(self.wizard.state['schedule'])
        terms = schedule['affinity']['nodeAffinity']['requiredDuringSchedulingIgnoredDuringExecution']['nodeSelectorTerms']
        self.assertEqual(terms[0]['matchExpressions'], [
            {'key': 'karpenter.sh/nodepool', 'operator': 'In', 'values': ['kafka-pool']},
        ])
        self.assertEqual(schedule['tolerations'], [
            {'key': 'dedicated', 'operator': 'Equal', 'value': 'automq', 'effect': 'NoSchedule'},
        ])

    def test_preview_shows_the_configuration_without_requesting_a_file(self):
        lines = []
        self.wizard.ui.show = lines.append
        from step_info import summary_lines
        self.wizard.ui.read.side_effect = AssertionError('No second decision about the selected pool')
        self.wizard.eks_schedule()

        self.wizard.file.assert_not_called()
        self.assertTrue(any('summary to review the Kafka scheduling YAML' in line for line in lines))
        self.assertTrue(self.wizard._fixed_step)
        summary = summary_lines(self.wizard.state, include_schedule=True)
        preview = '\n'.join(summary[summary.index('Kafka scheduling YAML') + 1:])
        self.assertEqual(yaml.safe_load(preview), json.loads(self.wizard.state['schedule']))
        self.assertTrue(any(str(self.wizard.directory / 'kafka-scheduling.yaml') in line for line in lines))
        self.assertFalse((self.wizard.directory / 'kafka-scheduling.yaml').exists())

    def test_manual_karpenter_uses_administrator_results_without_cloud_calls(self):
        self.wizard.state['configuration_mode'] = 'manual'
        self.wizard.state.pop('automq-eks_evidence')
        self.wizard.aws = Mock()
        self.wizard.file.side_effect = None
        self.wizard.file.return_value = (Path('automq-eks-evidence.json'), json.dumps(self.evidence))
        self.wizard.eks_schedule()

        self.wizard.file.assert_called_once_with('EKS check results file path')
        self.wizard.aws.read.assert_not_called()
        self.assertTrue((self.wizard.directory / 'collect-automq-eks-evidence.sh').is_file())
        self.assertEqual(json.loads(self.wizard.state['schedule'])['tolerations'][0]['key'], 'dedicated')

    def test_uses_taints_from_the_selected_managed_node_group(self):
        self.wizard.state.pop('automq-eks_evidence')
        self.wizard.state.update(capacity_mode='managed', nodegroup={
            'nodegroupName': 'brokers',
            'taints': [{'key': 'dedicated', 'value': 'automq', 'effect': 'NO_SCHEDULE'}],
        })
        self.wizard.eks_schedule()

        self.wizard.file.assert_not_called()
        config = json.loads(self.wizard.state['schedule'])
        self.assertEqual(config['tolerations'][0]['effect'], 'NoSchedule')
        self.assertIn('eks.amazonaws.com/nodegroup', json.dumps(config['affinity']))

    def test_manual_managed_node_group_uses_results_from_verified_target(self):
        self.wizard.state.pop('automq-eks_evidence')
        self.wizard.state.update(configuration_mode='manual', capacity_mode='managed',
                                 nodegroup={'nodegroupName': 'brokers'})
        self.wizard.aws = Mock()
        group = {'nodegroupName': 'brokers',
                 'nodegroupArn': 'arn:aws:eks:us-east-1:123456789012:nodegroup/test-eks/brokers/group-id',
                 'taints': [{'key': 'dedicated', 'value': 'automq', 'effect': 'NO_EXECUTE'}]}
        self.wizard.file.side_effect = None
        self.wizard.file.return_value = (Path('automq-nodegroup.json'), json.dumps({'nodegroup': group}))
        self.wizard.eks_schedule()

        self.wizard.file.assert_called_once_with('Node group results file path')
        self.wizard.aws.read.assert_not_called()
        self.assertEqual(json.loads(self.wizard.state['schedule'])['tolerations'][0]['effect'], 'NoExecute')

    def test_default_rejects_evidence_from_a_different_cluster(self):
        self.evidence['clusterArn'] = 'another-cluster'
        with self.assertRaisesRegex(SetupError, 'current EKS results'):
            self.wizard.eks_schedule()
        self.assertNotIn('schedule', self.wizard.state)

    def test_manual_default_requires_confirmation_without_evidence(self):
        self.wizard.state['configuration_mode'] = 'manual'
        self.wizard.state.pop('automq-eks_evidence')
        self.wizard.ui.confirm = Mock()
        self.wizard.ui.read.side_effect = ['none', '']
        self.wizard.eks_schedule()
        self.wizard.ui.confirm.assert_called_once()
        self.wizard.file.assert_not_called()
        checks = self.wizard.state['manual_confirmations']['Scheduling checks for NodePool kafka-pool']['commands']
        self.assertIn('get nodepool kafka-pool -o yaml', checks[0].command)
        self.assertIn('spec.template.spec.taints', checks[0].expected)
        self.assertIn('kafka-pool', self.wizard.state['schedule'])


if __name__ == '__main__':
    unittest.main()
