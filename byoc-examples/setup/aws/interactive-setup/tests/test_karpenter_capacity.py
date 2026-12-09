"""Karpenter capacity snapshots and direct Helm recovery are exercised offline."""
from pathlib import Path
import tempfile
import unittest
from typing import Optional, get_type_hints
from unittest.mock import Mock, patch

from core import SetupError
from deployment_preparation import PreparationError
from eks import KarpenterCPUStatus, karpenter_cpu_status, check_karpenter_cpu_capacity
from flows import AWSWizard
from setup import UI
from software_deployment import SoftwareExecution, deploy_software, export_software, read_plan
from test_software_deployment import automatic_security_fixture, software_fixture


POOL = 'kafka-pool'
ZONES = ['us-east-1a', 'us-east-1b', 'us-east-1c']
TYPE = 'm7g.xlarge'


def node(zone, index):
    return {'metadata': {'name': f'node-{index}', 'labels': {
        'karpenter.sh/nodepool': POOL, 'node.kubernetes.io/instance-type': TYPE,
        'topology.kubernetes.io/zone': zone}},
        'status': {'capacity': {'cpu': '4'}, 'conditions': [{'type': 'Ready', 'status': 'True'}]},
        'spec': {'taints': [], 'unschedulable': False}}


def inventory(limit='12', used='12'):
    pool = {'metadata': {'name': POOL}, 'spec': {
        'limits': {'cpu': limit}, 'template': {'spec': {
            'nodeClassRef': {'name': 'nodes'},
            'requirements': [{'key': 'node.kubernetes.io/instance-type', 'operator': 'In',
                              'values': [TYPE]}],
        }}}, 'status': {'resources': {'cpu': used}}}
    nodes = [node(zone, i) for i, zone in enumerate(ZONES)]
    return pool, nodes


class KarpenterCapacityTests(unittest.TestCase):
    def test_cpu_status_nullable_type_annotations_are_runtime_compatible(self):
        hints = get_type_hints(KarpenterCPUStatus)
        self.assertEqual(hints['used'], Optional[float])
        self.assertEqual(hints['additional_nodes'], Optional[int])
        self.assertEqual(hints['required_cpu'], Optional[float])
        self.assertEqual(KarpenterCPUStatus(4.0, None, {}, None, None),
                         (4.0, None, {}, None, None))

    def test_existing_allocations_in_other_zones_consume_global_pool_limit(self):
        pool, nodes = inventory()
        status = karpenter_cpu_status(pool, nodes, [ZONES[2]], TYPE, 4, 3)
        self.assertEqual((status.limit, status.used, status.matching, status.additional_nodes, status.required_cpu),
                         (12, 12, {ZONES[2]: 1}, 2, 8))
        with self.assertRaisesRegex(SetupError, 'CPU limit 12 vCPU, allocated 12 vCPU') as error:
            check_karpenter_cpu_capacity(pool, status, TYPE)
        self.assertEqual(error.exception.diagnostic_code, 'karpenter-cpu-capacity')
        self.assertIn('at least 20 vCPU', error.exception.recovery[0])
        pool['spec']['limits']['cpu'] = '20'
        status = karpenter_cpu_status(pool, nodes, [ZONES[2]], TYPE, 4, 3)
        self.assertIn('does not guarantee scheduling', check_karpenter_cpu_capacity(pool, status, TYPE))

    def test_multi_zone_and_snapshot_unknown_or_changing(self):
        pool, nodes = inventory()
        status = karpenter_cpu_status(pool, nodes, ZONES, TYPE, 4, 3)
        self.assertEqual(status.additional_nodes, 0)
        self.assertIn('At least 0 additional nodes', check_karpenter_cpu_capacity(pool, status, TYPE))
        # Four nodes in three zones need one extra node, not one in every zone.
        status = karpenter_cpu_status(pool, nodes, ZONES, TYPE, 4, 4)
        self.assertEqual(status.additional_nodes, 1)
        pool['status']['resources']['cpu'] = '16'
        self.assertIsNone(karpenter_cpu_status(pool, nodes, [ZONES[2]], TYPE, 4, 3).required_cpu)
        pool.pop('status')
        status = karpenter_cpu_status(pool, nodes, [ZONES[2]], TYPE, 4, 3)
        self.assertIn('could not be verified', check_karpenter_cpu_capacity(pool, status, TYPE))

    def test_three_deployment_modes_share_capacity_rejection(self):
        pool, nodes = inventory()
        data = {'nodes': {'items': nodes},
                'nodeclasses': {'items': [{'metadata': {'name': 'nodes'},
                                          'status': {'subnets': [{'id': 'subnet-c'}]}}]}}
        for mode in ('new', 'existing', 'software'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temp:
                wizard = AWSWizard(Path(temp) / 'bundle', UI(show=lambda _: None))
                wizard.state.update(software_fixture(), console_mode=mode, capacity_mode='karpenter',
                                    subnets=[{'SubnetId': 'subnet-c', 'AvailabilityZone': ZONES[2]}],
                                    wal='S3WAL', sizing_mode='quick', az_count=1, node_count=3)
                with patch.object(wizard, 'offered_instance_types',
                                  return_value=[r for r in wizard.instance_catalog() if r['type'] == TYPE]):
                    with self.assertRaisesRegex(SetupError, 'At least 2 additional nodes') as e:
                        wizard.karpenter_compute_options(pool, data)
                self.assertIn('get nodepool kafka-pool', e.exception.recovery[1])

    def test_direct_preflight_checks_previously_saved_helm_affinities(self):
        pool, nodes = inventory()
        state = software_fixture()
        state.update(capacity_mode='karpenter', karpenter_nodepool=POOL,
                     subnets=[{'SubnetId': 'subnet-c', 'AvailabilityZone': ZONES[2]}], node_count=3)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            export_software(root, state)
            execution = object.__new__(SoftwareExecution)
            execution.plan = read_plan(root)
            execution.chart_dir = root / 'helm'
            execution.get = Mock(side_effect=lambda resource, *_, **__: pool if resource == 'nodepool' else {'items': nodes})
            with self.assertRaisesRegex(SetupError, 'At least 2 additional nodes'):
                execution.check_karpenter_capacity()
            execution.get.side_effect = PreparationError('Forbidden')
            self.assertIn('could not be verified', execution.check_karpenter_capacity())

    def test_helm_timeout_shows_pod_and_event_checks_not_unrelated_credential_steps(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            export_software(root, automatic_security_fixture())
            ui = Mock(show=lambda _: None)
            ui.choose.return_value = ('install', '')
            ui.confirm_dialog.return_value = True
            with patch('software_deployment.SoftwareExecution') as factory:
                execution = factory.return_value
                execution.release_status.return_value = None
                execution.install.side_effect = PreparationError('INSTALLATION FAILED: context deadline exceeded')
                self.assertEqual(deploy_software(ui, root), 1)
            args, kwargs = ui.show_error.call_args
            self.assertEqual(args[0], 'Kafka installation readiness check timed out')
            self.assertIn('installation and message verification are not confirmed', args[1].message)
            recovery = '\n'.join(kwargs['recovery'])
            self.assertIn('get pods', recovery)
            self.assertIn('get events', recovery)
            self.assertNotIn('kafka-client-security.md', recovery)
            self.assertNotIn('prepare-kafka-identity', recovery)
