"""Default scheduling needs no file and keeps Kafka inside the selected pool."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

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
                                 instance_spec={'type': 'm7g.xlarge', 'architecture': 'arm', 'cpu': 4, 'memoryGiB': 16})
        self.evidence = {'clusterArn': cluster()['arn'], 'nodepools': {'items': [{
            'metadata': {'name': 'kafka-pool'},
            'spec': {'template': {'spec': {'taints': [
                {'key': 'dedicated', 'value': 'automq', 'effect': 'NoSchedule'},
            ], 'requirements': []}}},
        }]}}
        self.wizard.state['automq-eks_evidence'] = self.evidence
        self.wizard.option = Mock(return_value='default')
        self.wizard.file = Mock(side_effect=AssertionError('Default scheduling must not ask for a file'))

    def test_default_uses_pool_taints_without_requesting_a_file(self):
        self.wizard.eks_schedule()
        self.wizard.file.assert_not_called()
        options = self.wizard.option.call_args.args[1]
        self.assertEqual([option[0] for option in options], ['default', 'file'])
        schedule = json.loads(self.wizard.state['schedule'])
        terms = schedule['affinity']['nodeAffinity']['requiredDuringSchedulingIgnoredDuringExecution']['nodeSelectorTerms']
        self.assertEqual(terms[0]['matchExpressions'], [
            {'key': 'karpenter.sh/nodepool', 'operator': 'In', 'values': ['kafka-pool']},
        ])
        self.assertEqual(schedule['tolerations'], [
            {'key': 'dedicated', 'operator': 'Equal', 'value': 'automq', 'effect': 'NoSchedule'},
        ])

    def test_custom_import_remains_an_explicit_choice(self):
        self.wizard.option.return_value = 'file'
        self.wizard.custom_eks_schedule = Mock()
        self.wizard.eks_schedule()
        self.wizard.custom_eks_schedule.assert_called_once_with(nodepool='kafka-pool')

    def test_default_rejects_evidence_from_a_different_cluster(self):
        self.evidence['clusterArn'] = 'another-cluster'
        with self.assertRaisesRegex(SetupError, 'current EKS results'):
            self.wizard.eks_schedule()
        self.assertNotIn('schedule', self.wizard.state)

    def test_manual_default_requires_confirmation_without_evidence(self):
        self.wizard.state['configuration_mode'] = 'manual'
        self.wizard.state.pop('automq-eks_evidence')
        self.wizard.ui.confirm = Mock()
        self.wizard.eks_schedule()
        self.wizard.ui.confirm.assert_called_once()
        self.wizard.file.assert_not_called()
        self.assertIn('kafka-pool', self.wizard.state['schedule'])


if __name__ == '__main__':
    unittest.main()
