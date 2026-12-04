"""Verify Kafka's default NodePool scheduling keeps isolation and startup gates."""
import copy
import json
import unittest

from core import SetupError
from eks import default_karpenter_scheduling


class DefaultKarpenterSchedulingTests(unittest.TestCase):
    @staticmethod
    def evidence(**settings):
        return {'nodepools': {'items': [{'metadata': {'name': 'kafka'},
                                       'spec': {'template': {'spec': settings}}}]}}

    def test_default_without_taints_still_requires_the_selected_nodepool(self):
        result = json.loads(default_karpenter_scheduling('kafka', self.evidence()))
        expressions = result['affinity']['nodeAffinity']['requiredDuringSchedulingIgnoredDuringExecution']['nodeSelectorTerms'][0]['matchExpressions']
        self.assertEqual(expressions, [{'key': 'karpenter.sh/nodepool', 'operator': 'In', 'values': ['kafka']}])
        self.assertEqual(result['tolerations'], [])

    def test_persistent_taints_get_exact_deduplicated_tolerations(self):
        first = {'key': 'dedicated', 'value': 'automq', 'effect': 'NoSchedule'}
        data = self.evidence(taints=[first, dict(first),
                                    {'key': 'kafka-only', 'effect': 'NoExecute'},
                                    {'key': 'preferred', 'value': 'kafka', 'effect': 'PreferNoSchedule'}])
        before = copy.deepcopy(data)
        result = json.loads(default_karpenter_scheduling('kafka', data))
        self.assertEqual(result['tolerations'], [
            {'key': 'dedicated', 'value': 'automq', 'operator': 'Equal', 'effect': 'NoSchedule'},
            {'key': 'kafka-only', 'value': '', 'operator': 'Equal', 'effect': 'NoExecute'},
            {'key': 'preferred', 'value': 'kafka', 'operator': 'Equal', 'effect': 'PreferNoSchedule'},
        ])
        self.assertEqual(data, before)

    def test_startup_taints_do_not_bypass_node_initialization(self):
        data = self.evidence(startupTaints=[{'key': 'node.initializing', 'effect': 'NoSchedule'}],
                             taints=[{'key': 'dedicated', 'value': 'automq', 'effect': 'NoSchedule'}])
        result = json.loads(default_karpenter_scheduling('kafka', data))
        self.assertEqual([row['key'] for row in result['tolerations']], ['dedicated'])
        self.assertNotIn('Exists', json.dumps(result))

    def test_missing_and_ambiguous_pool_results_cannot_generate_a_default(self):
        duplicate = self.evidence()
        duplicate['nodepools']['items'] *= 2
        for data in (None, {}, {'nodepools': None}, {'nodepools': {'items': {}}},
                     {'nodepools': {'items': []}}, self.evidence(), duplicate):
            name = 'other' if data == self.evidence() else 'kafka'
            with self.subTest(data=data), self.assertRaisesRegex(SetupError, 'exactly one NodePool'):
                default_karpenter_scheduling(name, data)

    def test_malformed_taints_stop_default_generation(self):
        invalid = (None, {}, ['invalid'], [{'value': 'automq', 'effect': 'NoSchedule'}],
                   [{'key': '', 'effect': 'NoSchedule'}], [{'key': ' ', 'effect': 'NoSchedule'}],
                   [{'key': 'dedicated', 'value': None, 'effect': 'NoSchedule'}],
                   [{'key': 'dedicated', 'effect': 'NO_SCHEDULE'}],
                   [{'key': 'dedicated', 'effect': ''}], [{'key': 'dedicated'}],
                   [{'key': 1, 'effect': 'NoSchedule'}])
        for taints in invalid:
            with self.subTest(taints=taints), self.assertRaisesRegex(SetupError, 'invalid scheduling settings'):
                default_karpenter_scheduling('kafka', self.evidence(taints=taints))

    def test_missing_template_settings_stop_default_generation(self):
        for spec in (None, {}, {'template': None}, {'template': {'spec': []}}):
            data = self.evidence()
            data['nodepools']['items'][0]['spec'] = spec
            with self.subTest(spec=spec), self.assertRaisesRegex(SetupError, 'invalid scheduling settings'):
                default_karpenter_scheduling('kafka', data)
