"""Run generated EKS preparation scripts against local AWS and kubectl fixtures."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from test_complete import cluster, evidence
from test_setup import fixture
from core import AWSReadError, Back, SetupError
from deployment_preparation import PreparationError
from eks import (binding_commands, check_evidence, evidence_command, kubeconfig_name, run_evidence_check,
                 trust, workload_trust_matches)
from eks_console import check_console_capacity
from flows import AWSWizard
from i18n import use_language
from manual_verification import export_manual_verification
from setup import UI


class ConsoleCapacityTests(unittest.TestCase):
    @staticmethod
    def node(name, zone, allocatable, **spec):
        return {
            'metadata': {'name': name, 'labels': {'topology.kubernetes.io/zone': zone}},
            'spec': spec,
            'status': {'conditions': [{'type': 'Ready', 'status': 'True'}], 'allocatable': allocatable},
        }

    def test_console_needs_cpu_memory_and_a_pod_slot_on_the_same_node(self):
        target = cluster()
        zones = [{'AvailabilityZone': zone} for zone in ('us-east-1a', 'us-east-1b')]
        nodes = [
            self.node('first', 'us-east-1a', {'cpu': '2', 'memory': '5Gi', 'pods': '2'}),
            self.node('second', 'us-east-1b', {'cpu': '500m', 'memory': '32Gi', 'pods': '2'}),
        ]
        pod = {'spec': {'nodeName': 'first', 'containers': [
            {'name': 'worker', 'resources': {'requests': {'cpu': '500m', 'memory': '1Gi'}}}
        ]}, 'status': {'phase': 'Running'}}
        for reason, change in (
                ('enough', {}),
                ('memory in use', {'overhead': {'memory': '1Mi'}}),
                ('init requests', {'initContainers': [
                    {'name': 'sidecar', 'restartPolicy': 'Always', 'resources': {'requests': {'memory': '128Mi'}}},
                    {'name': 'init', 'resources': {'requests': {'memory': '1Gi'}}},
                ]}),
                ('pod-level requests', {'resources': {'requests': {'memory': '2Gi'}}})):
            with self.subTest(reason=reason), patch('deployment_preparation.verify_eks_api', return_value={}) as verify, patch(
                    'deployment_preparation.run', side_effect=[
                        json.dumps({'items': nodes}),
                        json.dumps({'items': [{**pod, 'spec': {**pod['spec'], **change}},
                                              {**pod, 'status': {'phase': 'Succeeded'}}]}),
                    ]) as run:
                if reason == 'enough':
                    check_console_capacity('us-east-1', target, zones)
                else:
                    with self.assertRaisesRegex(SetupError, '1000m CPU, 4Gi memory and a Pod slot'):
                        check_console_capacity('us-east-1', target, zones)
                verify.assert_called_once()
                self.assertIn(target['arn'], run.call_args_list[0].args[0])
                self.assertIn('--all-namespaces', run.call_args_list[1].args[0])

        nodes[0]['status']['allocatable']['pods'] = '1'
        with patch('deployment_preparation.verify_eks_api', return_value={}), patch(
                'deployment_preparation.run', side_effect=[
                    json.dumps({'items': nodes}), json.dumps({'items': [pod]}),
                ]), self.assertRaisesRegex(SetupError, 'a Pod slot'):
            check_console_capacity('us-east-1', target, zones)

    def test_console_rejects_nodes_outside_the_selection_or_that_cannot_accept_pods(self):
        allocatable = {'cpu': '4', 'memory': '8Gi', 'pods': '20'}
        nodes = [
            self.node('elsewhere', 'us-east-1b', allocatable),
            self.node('cordoned', 'us-east-1a', allocatable, unschedulable=True),
            self.node('dedicated', 'us-east-1a', allocatable,
                      taints=[{'key': 'dedicated', 'value': 'kafka', 'effect': 'NoSchedule'}]),
        ]
        with patch('deployment_preparation.verify_eks_api', return_value={}), patch(
                'deployment_preparation.run', return_value=json.dumps({'items': nodes})) as run:
            with self.assertRaisesRegex(SetupError, 'No Ready node.*us-east-1a'):
                check_console_capacity('us-east-1', cluster(), [{'AvailabilityZone': 'us-east-1a'}])
            run.assert_called_once()

    def test_console_reports_unavailable_inventory_without_claiming_a_shortage(self):
        node = self.node('first', 'us-east-1a', {'cpu': '4', 'memory': '8Gi', 'pods': '20'})
        for response, message in (
                (PreparationError('Forbidden'), 'Could not read nodes and Pods in EKS cluster test-eks'),
                (json.dumps({'items': {}}), 'did not return usable node and Pod resource data')):
            with self.subTest(message=message), patch('deployment_preparation.verify_eks_api', return_value={}), patch(
                    'deployment_preparation.run', side_effect=[json.dumps({'items': [node]}), response]):
                with self.assertRaisesRegex(SetupError, message):
                    check_console_capacity('us-east-1', cluster(), [{'AvailabilityZone': 'us-east-1a'}])


class ConsolePlacementTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.lines = []
        self.answers = iter(())
        self.w = AWSWizard(Path(temp.name) / 'draft', UI(lambda _: next(self.answers), self.lines.append))
        self.w.delivery = True
        rows = [dict(SubnetId=f'subnet-{kind}-{z}', AvailabilityZone='us-east-1' + z,
                     State='available', AvailableIpAddressCount=20, VpcId='vpc-123', CidrBlock='10.0.0.0/24')
                for kind in ('public', 'private') for z in 'abc']
        self.w.state.update(configuration_mode='automatic', name='demo', account='123456789012',
                            console_eks=cluster(), console_deploy='K8S', deploy_type='K8S', console_mode='new',
                            home=dict(region='us-east-1'), vpc=dict(VpcId='vpc-123'), subnets=[rows[4]])
        self.w.aws = MagicMock(region='us-east-1')
        self.w.aws.read.return_value = dict(Subnets=rows)
        def nat(aws, vpc, ids):
            return [dict(subnetIds=[sid]) for sid in ids if 'public' in sid]
        for guard in (patch('flows.validate_network'), patch('endpoints.inspect_eks_subnet_nat', side_effect=nat),
                      patch('deployment_preparation.verify_eks_api', return_value={}),
                      patch('subprocess.Popen', side_effect=AssertionError('unexpected subprocess'))):
            guard.start()
            self.addCleanup(guard.stop)
        self.nodes = [ConsoleCapacityTests.node(z, 'us-east-1' + z, dict(cpu='2', memory='5Gi', pods='2'))
                      for z in 'abc']
        self.pods = [dict(spec=dict(nodeName='c', containers=[
            dict(name='work', resources=dict(requests=dict(memory='2Gi')))]))]
        def query(cmd, **kwargs):
            if 'nodes' in cmd:
                return json.dumps(dict(items=self.nodes))
            self.assertIn('pods', cmd)
            return json.dumps(dict(items=self.pods))
        probe = patch('deployment_preparation.run', side_effect=query)
        self.query = probe.start()
        self.addCleanup(probe.stop)

    def test_one_snapshot_then_final_check_and_default_ebs(self):
        self.answers = iter(['', ''])
        with use_language('zh-CN'):
            self.w.console_eks_subnets()
            self.w.console_storage()
        self.assertEqual(self.w.state['console_eks_subnets'], self.w.state['subnets'])
        self.assertNotIn('console_efs', self.w.state)
        self.assertEqual(self.query.call_count, 4)
        self.assertIn('topology.kubernetes.io/zone in (us-east-1a,us-east-1b,us-east-1c)', self.query.call_args_list[0].args[0])
        self.assertIn('topology.kubernetes.io/zone in (us-east-1b)', self.query.call_args_list[2].args[0])
        text = '\n'.join(self.lines)
        self.assertIn('本次检查 6 项 · 可选 3 项 · 排除 3 项', text)
        self.assertIn('us-east-1c · 单节点余量不足（需 4Gi 内存）', text)
        self.assertIn('subnet-private-c', text)
        self.assertNotIn('subnet-public-', text)

    def test_all_zones_short_keep_private_subnets_and_recheck_selected_zone(self):
        for node in self.nodes:
            node['status']['allocatable']['memory'] = '3Gi'
        self.nodes[2]['status']['allocatable']['pods'] = '1'
        self.answers = iter([''])
        with use_language('zh-CN'):
            self.w.console_eks_subnets()
        text = '\n'.join(self.lines)
        self.assertIn('本次检查 6 项 · 可选 3 项 · 排除 3 项', text)
        self.assertIn('1 个空闲 Pod 名额', text)
        self.assertIn('扩容能力待确认', text)
        self.assertIn('向导不会增加节点', text)
        self.assertNotIn('Karpenter', text)
        self.assertEqual(self.w.state['console_eks_subnets'], self.w.state['subnets'])
        self.assertEqual(self.query.call_count, 4)

    def _managed_capacity(self, size):
        self.w.state['console-eks_evidence'] = dict(clusterArn=cluster()['arn'], collectedAt='fixture',
                                                      nodepools=dict(items=[]))
        for node in self.nodes:
            node['status']['allocatable']['memory'] = '3Gi'
        original = self.query.side_effect
        def query(cmd, **kw):
            if 'nodepools.karpenter.sh' in cmd:
                taint = dict(key='dedicated', effect='NoSchedule')
                pool = dict(spec=dict(template=dict(spec=dict(taints=[taint]))))
                return json.dumps(dict(items=[pool]))
            return original(cmd, **kw)
        self.query.side_effect = query
        inventory = self.w.aws.read.return_value
        def read(service, op, *args):
            if op == 'describe-subnets':
                return inventory
            if op == 'list-nodegroups':
                return dict(nodegroups=['small', 'dedicated'])
            if op == 'describe-nodegroup':
                name = args[-1]
                return dict(nodegroup=dict(clusterName=cluster()['name'], nodegroupName=name, status='ACTIVE',
                                           taints=[dict(effect='NO_SCHEDULE')] if name == 'dedicated' else [],
                                           subnets=['subnet-private-' + z for z in 'abc'],
                                           instanceTypes=['large' if name == 'dedicated' else 'small']))
            self.assertEqual(op, 'describe-instance-types')
            self.assertNotIn('large', args)
            if size is None:
                raise SetupError('AccessDenied')
            return dict(InstanceTypes=[dict(InstanceType='small', VCpuInfo=dict(DefaultVCpus=2),
                                            MemoryInfo=dict(SizeInMiB=size))])
        self.w.aws.read.side_effect = read

    def test_tainted_pools_and_four_gib_nodes_block_until_refresh(self):
        self._managed_capacity(4096)
        with self.assertRaisesRegex(SetupError, 'No capacity'):
            self.w.console_zone_priority(self.w.state['subnets'], recheck=True)
        def answers():
            self.assertIn('Checked 6 · Selectable 0 · Excluded 6', self.lines)
            self.assertIn('No suitable Console node', '\n'.join(self.lines))
            self.nodes[2]['status']['allocatable']['memory'] = '7Gi'
            yield 'r'
            yield ''
        self.answers = answers()
        self.w.console_eks_subnets()
        self.assertEqual(self.w.state['console_eks_subnets'][0]['AvailabilityZone'], 'us-east-1c')

    def test_unknown_or_large_managed_shape_is_not_a_proven_blocker(self):
        for size in (None, 8192):
            with self.subTest(size=size):
                self.lines.clear()
                self._managed_capacity(size)
                self.answers = iter([''])
                self.w.console_eks_subnets()
                self.assertIn('Confirm scaling capacity', '\n'.join(self.lines))

    def test_possible_scale_out_uses_console_taints_zone_and_cluster_not_kafka_pool(self):
        spec = dict(nodeClassRef=dict(name='workers'), requirements=[
            dict(key='topology.kubernetes.io/zone', operator='In', values=['us-east-1a', 'us-east-1c'])])
        pool = dict(spec=dict(template=dict(spec=spec)))
        evidence = dict(clusterArn=cluster()['arn'], nodepools=dict(items=[pool]),
                        nodeclasses=dict(items=[dict(metadata=dict(name='workers'), status=dict(
                            subnets=[dict(id='subnet-1', zone='us-east-1a'), dict(id='subnet-2', zone='us-east-1b')]))]))
        self.w.state['console-eks_evidence'] = evidence
        for node in self.nodes:
            node['status']['allocatable']['memory'] = '3Gi'
        self.answers = iter([''])
        self.w.console_eks_subnets()
        self.assertEqual(self.w.state['console_eks_subnets'][0]['AvailabilityZone'], 'us-east-1a')
        self.assertIn('Karpenter may scale out', '\n'.join(self.lines))
        from eks import console_scale_zones
        self.assertEqual(console_scale_zones(evidence, cluster()), {'us-east-1a'})
        self.assertFalse(console_scale_zones(evidence, {'arn': 'other'}))
        pool['spec']['limits'] = {'cpu': '8'}
        pool['status'] = {'resources': {'cpu': '8000m'}}
        self.assertFalse(console_scale_zones(evidence, cluster()))
        pool['spec'].pop('limits')
        spec['taints'] = [dict(key='dedicated', value='kafka', effect='NoSchedule')]
        self.assertFalse(console_scale_zones(evidence, cluster()))

    def test_ready_capacity_beats_preferred_kafka_subnet(self):
        self.nodes[1]['status']['allocatable']['memory'] = '3Gi'
        self.answers = iter([''])
        self.w.console_eks_subnets()
        self.assertEqual(self.w.state['console_eks_subnets'][0]['AvailabilityZone'], 'us-east-1a')

    def test_empty_refresh_efs_and_return_to_ebs(self):
        private = self.w.aws.read.return_value['Subnets'][3:]
        for row in private:
            row['AvailableIpAddressCount'] = 0
        def answers():
            self.assertIn('Checked 6 · Selectable 0 · Excluded 6', self.lines)
            self.assertIn('Too few free IPv4 addresses', '\n'.join(self.lines))
            self.query.assert_not_called()
            for row in private:
                row['AvailableIpAddressCount'] = 20
            for node in self.nodes:
                node['status']['allocatable']['memory'] = '3Gi'
            yield 'r'
            yield ''
        self.answers = answers()
        self.w.console_eks_subnets()
        # Native storage reuses the first selection. Additional zones are opt-in.
        self.w.state.update(resource_strategy='create')
        self.answers = iter(['2', '1,2', '1', ''])
        with patch('eks_console.check_efs_driver'), patch.object(
                self.w, 'discover_console_efs_node_group', return_value='sg-12345678'):
            probes = self.query.call_count
            self.w.console_storage()
            self.assertEqual(self.w.state['console_eks_subnets'], self.w.state['subnets'])
            self.assertEqual(probes, self.query.call_count)
            self.w.state['console_eks_subnets'] = self.w.select_console_subnets(efs=True)
            self.w.console_storage(edit='create')
        self.assertEqual(len(self.w.state['console_eks_subnets']), 2)
        self.assertEqual({s['zone'] for s in self.w.state['console_efs']['subnets']}, {'us-east-1a', 'us-east-1b'})
        self.w.console_storage()
        self.assertEqual(self.w.state['console_eks_subnets'], self.w.state['subnets'])
        self.assertNotIn('console_efs', self.w.state)

    def test_capacity_changes_after_selection_do_not_silently_move_console(self):
        def answers():
            self.nodes[1]['status']['allocatable']['cpu'] = '500m'
            yield ''  # Capacity fell while the menu was open.
        self.answers = answers()
        self.w.console_eks_subnets()
        text = '\n'.join(self.lines)
        self.assertIn('us-east-1b · No single node', text)
        self.assertIn('Console may wait for capacity', text)
        self.assertEqual(self.w.state['console_eks_subnets'][0]['AvailabilityZone'], 'us-east-1b')
        self.assertEqual(next(self.answers, None), None)

    def test_previous_subnet_losing_its_ips_requires_a_fresh_choice(self):
        self.w.state['console_eks_subnets'] = self.w.state['subnets']
        self.w.state['subnets'][0]['AvailableIpAddressCount'] = 0
        self.answers = iter(['', '1'])
        self.w.console_eks_subnets()
        self.assertIn('The previous selection is no longer available', '\n'.join(self.lines))
        self.assertEqual(next(self.answers, None), None)
        self.assertEqual(self.w.state['console_eks_subnets'][0]['AvailabilityZone'], 'us-east-1a')

    def test_denied_capacity_read_offers_back_without_claiming_shortage(self):
        self.answers = iter(['b'])
        self.query.side_effect = PreparationError('Forbidden')
        with self.assertRaises(Back):
            self.w.console_eks_subnets()
        text = '\n'.join(self.lines)
        self.assertIn('Could not read nodes and Pods', text)
        self.assertNotIn('No single node', text)
        self.assertNotIn('Selectable', text)
        self.assertNotIn('console_eks_subnets', self.w.state)


class EKSPreparations(unittest.TestCase):
    def setUp(self):
        # Access preflight has dedicated tests; these fixtures exercise the collector.
        access = patch.object(AWSWizard, 'precheck_eks_access', return_value=True)
        access.start()
        self.addCleanup(access.stop)
        route = patch.object(AWSWizard, '_eks_access_env', None, create=True)
        route.start()
        self.addCleanup(route.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        tools = self.root / 'bin'
        tools.mkdir()
        self.log = self.root / 'commands.jsonl'
        self.env = {**os.environ, 'PATH': str(tools) + os.pathsep + os.environ['PATH'],
                    'SETUP_TEST_LOG': str(self.log), 'SETUP_TEST_ROLE': fixture()['cluster_role']['Arn']}
        executable = '''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

program = Path(sys.argv[0]).name
args = sys.argv[1:]
with Path(os.environ['SETUP_TEST_LOG']).open('a') as log:
    log.write(json.dumps([program, *args]) + '\\n')
if program == 'aws':
    if 'get-caller-identity' in args:
        print('123456789012')
    if 'update-kubeconfig' in args and os.environ.get('SETUP_TEST_AWS_ERROR'):
        print(os.environ['SETUP_TEST_AWS_ERROR'], file=sys.stderr)
        raise SystemExit(1)
    if 'list-pod-identity-associations' in args:
        print(os.environ.get('SETUP_TEST_ASSOCIATION', 'None'))
    elif 'create-pod-identity-association' in args:
        print('a-created')
    elif 'describe-pod-identity-association' in args:
        print(os.environ['SETUP_TEST_ROLE'])
elif 'create' in args and 'jsonpath={.metadata.uid}' in args:
    print('01234567-89ab-cdef-0123-456789abcdef')
elif 'get' in args and 'name' in args and os.environ.get('SETUP_TEST_KUBE_OBJECTS_EXIST'):
    print('existing-object')
elif 'json' in args:
    if os.environ.get('SETUP_TEST_KUBECTL_ERROR'):
        print(os.environ['SETUP_TEST_KUBECTL_ERROR'], file=sys.stderr)
        raise SystemExit(1)
    name, status = {
        'nodes': ('worker-a', {'conditions': [{'type': 'Ready', 'status': 'True'}],
                               'capacity': {'cpu': '4', 'memory': 'fixture-secret'}}),
        'nodepools.karpenter.sh': ('test-pool', {'resources': {'cpu': '4000m', 'memory': 'fixture-secret'}}),
        'ec2nodeclasses.karpenter.k8s.aws': ('test-class', {'subnets': []}),
        'daemonsets': ('aws-node', {'numberReady': 1, 'desiredNumberScheduled': 1}),
        'deployments': ('aws-load-balancer-controller', {'availableReplicas': 1}),
        'csidrivers': ('ebs.csi.aws.com', {}),
    }[args[args.index('get') + 1]]
    items = [{'metadata': {'name': name, 'annotations': {'test-value': 'fixture-secret'}},
              'status': status, 'spec': {'unneeded': 'fixture-secret'}}]
    if 'nodes' in args:
        items[0]['metadata']['labels'] = {'node.kubernetes.io/instance-type': 'm7g.xlarge'}
        items[0]['spec'].update(taints=[{'key': 'dedicated', 'value': 'kafka', 'effect': 'NoSchedule'}],
                                unschedulable=True)
    if 'nodepools.karpenter.sh' in args:
        items[0]['spec'].update(limits={'cpu': '12'}, template={'spec': {
            'nodeClassRef': {'name': 'test-class'}, 'requirements': []}})
    if 'deployments' in args:
        items.append({'metadata': {'name': 'ebs-csi-controller'}, 'status': {'availableReplicas': 1}})
    print(json.dumps({'items': items}))
elif 'jsonpath={.metadata.annotations.eks\\\\.amazonaws\\\\.com/role-arn}' in args:
    print(os.environ.get('SETUP_TEST_IRSA_ANNOTATION', ''))
'''
        for name in ('aws', 'kubectl'):
            path = tools / name
            path.write_text(executable)
            path.chmod(0o700)

    def run_script(self, script, **overrides):
        self.log.unlink(missing_ok=True)
        return subprocess.run(['bash', str(script)], env={**self.env, **overrides}, text=True, capture_output=True)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_pod_identity_preparation_creates_reuses_and_rejects_conflicts(self):
        state, target = fixture(), cluster()
        script = binding_commands(self.root, state, target, 'automq', 'broker', 'pod',
                                  state['cluster_role'], 'cluster-role')
        self.assertEqual(self.run_script(script).returncode, 0)
        self.assertEqual(sum('create-pod-identity-association' in call for call in self.calls()), 1)
        receipt = self.root / '.binding-receipts' / 'cluster-role-namespace.uid'
        self.assertEqual(receipt.read_text().strip(), '01234567-89ab-cdef-0123-456789abcdef')
        receipt.unlink()
        self.assertEqual(self.run_script(script, SETUP_TEST_ASSOCIATION='a-existing',
                                         SETUP_TEST_KUBE_OBJECTS_EXIST='1').returncode, 0)
        self.assertFalse(receipt.exists())
        self.assertFalse(any('create-pod-identity-association' in call for call in self.calls()))
        failed = self.run_script(script, SETUP_TEST_ASSOCIATION='a-existing',
                                 SETUP_TEST_ROLE='arn:aws:iam::123456789012:role/other')
        self.assertEqual(failed.returncode, 1)
        self.assertIn('different IAM role', failed.stderr)
        self.assertFalse(any('update-pod-identity-association' in call for call in self.calls()))
        for call in self.calls():
            if call[0] == 'kubectl' or 'update-kubeconfig' in call:
                index = call.index('--kubeconfig')
                self.assertEqual(call[index + 1], kubeconfig_name(target))

    def test_evidence_limits_output_to_fields_needed_by_preflight(self):
        target = cluster()
        self.assertEqual(self.run_script(evidence_command(self.root, fixture(), target, 'automq-eks')).returncode, 0)
        output = (self.root / 'automq-eks-evidence.json').read_text()
        self.assertNotIn('fixture-secret', output)
        data = json.loads(output)
        self.assertEqual(check_evidence(data, target, 'EBSWAL')['readyNodes'], 1)
        node = data['nodes']['items'][0]
        self.assertEqual(node['metadata']['labels'], {'node.kubernetes.io/instance-type': 'm7g.xlarge'})
        self.assertTrue(node['spec']['unschedulable'])
        self.assertEqual(node['spec']['taints'][0]['effect'], 'NoSchedule')
        self.assertEqual(len(list(self.root.glob('*-evidence.json'))), 1)

    def test_karpenter_evidence_includes_only_cpu_accounting_fields(self):
        state = dict(fixture(), capacity_mode='karpenter')
        self.assertEqual(self.run_script(evidence_command(self.root, state, cluster(), 'automq-eks')).returncode, 0)
        output = (self.root / 'automq-eks-evidence.json').read_text()
        data = json.loads(output)
        self.assertEqual(data['nodepools']['items'][0]['status'], {'resources': {'cpu': '4000m'}})
        self.assertEqual(data['nodes']['items'][0]['status']['capacity'], {'cpu': '4'})
        self.assertNotIn('fixture-secret', output)

    def test_role_filter_checks_service_principal_and_service_account(self):
        state, target = fixture(), cluster()
        for method in ('pod', 'irsa'):
            with self.subTest(method=method):
                expected = trust(state, target, 'automq', 'broker', method)
                role = {'AssumeRolePolicyDocument': expected}
                self.assertTrue(workload_trust_matches(role, expected))
                other = {'AssumeRolePolicyDocument': trust(state, target, 'automq', 'other', method)}
                self.assertFalse(workload_trust_matches(other, expected))
                node = {'AssumeRolePolicyDocument': {'Statement': [{'Effect': 'Allow',
                        'Principal': {'Service': 'ec2.amazonaws.com'}, 'Action': 'sts:AssumeRole'}]}}
                self.assertFalse(workload_trust_matches(node, expected))
                self.assertIsNone(workload_trust_matches({}, expected))

    def test_selects_a_new_dedicated_role_without_writing_to_aws(self):
        for denied in (False, True):
            with self.subTest(denied=denied):
                target = cluster()
                messages = []
                wizard = AWSWizard(self.root / str(denied), UI(lambda _: '1', messages.append))
                wizard.state.update(fixture(), deploy_type='K8S', eks=target, namespace='automq',
                                    service_account='broker', cluster_binding='pod')
                node_role = {'RoleName': 'node-group-role', 'Arn': 'arn:aws:iam::123456789012:role/node-group-role',
                             'AssumeRolePolicyDocument': {'Statement': [{'Effect': 'Allow', 'Action': 'sts:AssumeRole',
                                  'Principal': {'Service': 'ec2.amazonaws.com'}}]}}
                aws = MagicMock(region='us-east-1')
                if denied:
                    aws.read.side_effect = AWSReadError('iam', 'list-roles', 'AccessDenied')
                else:
                    aws.read.return_value = {'Roles': [node_role]}
                wizard.aws = aws
                wizard.identity('cluster_role', 'cluster-role')
                self.assertTrue(wizard.state['cluster_role']['create_on_prepare'])
                self.assertEqual(wizard.state['cluster_role']['RoleName'], 'automq-setup-test-123-cluster-role')
                aws.read.assert_called_once_with('iam', 'list-roles')
                self.assertFalse(list(wizard.directory.iterdir()))
                self.assertNotIn('node-group-role', '\n'.join(messages))

    def test_manual_eks_uses_one_collector_and_attests_without_cloud_calls(self):
        target = cluster()
        issuer = 'https://oidc-eks.us-east-1.api.aws/id/EXAMPLEID'
        messages = []
        answers = iter([
            target['arn'].replace('us-east-1', 'us-west-2'), target['arn'], 'yes',
            'karpenter', 'kafka-workers', 'm7g.xlarge', 'yes', 'yes', 'none', 'yes', 'yes', 'reuse', 'yes',
            'irsa', issuer, 'yes', 'new', 'later', 'pod', 'new', 'verified',
        ])
        wizard = AWSWizard(self.root / 'manual eks', UI(lambda _: next(answers), messages.append))
        wizard.state.update(fixture(), configuration_mode='manual', deploy_type='K8S',
                            console_mode='new', console_deploy='K8S', wal='S3WAL', node_count=3)
        # Exercise the original access-entry path, including its authentication-mode check.
        wizard.state['home']['image'] = 'automq.azurecr.io/automq/automq-byoc-console:8.4.13-aws'
        wizard.state['subnets'] = [wizard.state['subnet']]
        wizard.aws = MagicMock()
        with patch('eks.run_evidence_check') as run:
            wizard.eks_target()
            wizard.eks_capacity()
            wizard.eks_prerequisites()
            wizard.eks_schedule()
            wizard.console_eks()
            wizard.console_eks_subnets()
            wizard.cluster_binding()
            wizard.cluster_identity()
            wizard.console_binding()
            wizard.console_identity()
        run.assert_not_called()
        self.assertEqual(wizard.aws.mock_calls, [])
        self.assertEqual(wizard.state['eks']['arn'], target['arn'])
        self.assertIs(wizard.state['console_eks'], wizard.state['eks'])
        self.assertEqual(wizard.state['console_eks_subnets'], wizard.state['subnets'])
        self.assertEqual(wizard.state['eks']['identity'], {'oidc': {'issuer': issuer}})
        self.assertEqual(wizard.state['eks_checks'], {'userConfirmed': True})
        self.assertEqual(wizard.state['console_eks_checks'], {'userConfirmed': True})
        self.assertEqual(wizard.state['instance_type'], 'm7g.xlarge')
        self.assertEqual(wizard.state['instance_spec']['type'], 'm7g.xlarge')
        self.assertNotIn('automq-eks_evidence', wizard.state)
        self.assertNotIn('console-eks_evidence', wizard.state)
        self.assertEqual([path.name for path in wizard.directory.glob('*evidence.sh')], ['collect-automq-eks-evidence.sh'])
        self.assertIn('kafka-workers', wizard.state['schedule'])
        self.assertTrue(wizard.state['cluster_role']['create_on_prepare'])
        self.assertTrue(wizard.state['console_role']['create_on_prepare'])
        self.assertNotIn('Kafka cluster IAM role', wizard.state['manual_confirmations'])
        self.assertIn('[]', wizard.state['manual_confirmations']['Console IAM role']['commands'][0].expected)
        self.assertEqual(wizard.state['attached_policies'], [])
        transcript = '\n'.join(messages)
        self.assertIn('1000m CPU, 4Gi memory and one Pod slot left', transcript)
        self.assertIn('Copy the full EKS cluster ARN', transcript)
        self.assertLess(messages.index('In Amazon EKS → Clusters, select the cluster. Copy ARN from its Cluster info panel.'),
                        messages.index('EKS cluster ARN'))
        self.assertLess(messages.index('kubectl get nodepools.karpenter.sh'), messages.index('Karpenter NodePool'))
        self.assertIn('Authentication must be API or API_AND_CONFIG_MAP', transcript)
        self.assertIn('status.availableReplicas must be at least 1', transcript)
        self.assertIn('An empty list ([]) means the name is available', transcript)
        collector = wizard.directory / 'collect-automq-eks-evidence.sh'
        self.assertIn(f"bash '{collector}'", messages)
        self.assertIn('automq-eks-evidence.json and saves it next to the script', transcript)
        self.assertIn('bash collect-automq-eks-evidence.sh, and return automq-eks-evidence.json', transcript)
        checklist, script = export_manual_verification(wizard.directory, wizard.state)
        self.assertEqual(collector.read_text(), (script.parent / collector.name).read_text())
        self.assertIn('bash collect-automq-eks-evidence.sh || failed=1', script.read_text())
        self.assertIn('   bash collect-automq-eks-evidence.sh', checklist.read_text())
        self.assertNotIn(str(wizard.directory), checklist.read_text())

    def test_manual_node_group_offers_workload_sized_instance_choices_offline(self):
        messages = []
        answers = iter(['managed', 'brokers', '', 'yes'])
        wizard = AWSWizard(self.root / 'manual-node-group', UI(lambda _: next(answers), messages.append))
        wizard.state.update(fixture(), configuration_mode='manual', deploy_type='K8S',
                            eks=cluster(), sizing_mode='plan', wal='S3WAL', az_count=3,
                            subnets=[{'AvailabilityZone': f'us-east-1{az}'} for az in 'abc'],
                            peak=420, read_peak=800, replay_peak=200, instance_type='no-longer-supported')
        wizard.aws = MagicMock()

        recommended, count = wizard.compute_options(wizard.instance_catalog())[0]
        wizard.eks_capacity()

        self.assertEqual(wizard.aws.mock_calls, [])
        self.assertEqual(wizard.state['nodegroup']['nodegroupName'], 'brokers')
        self.assertEqual(wizard.state['instance_type'], recommended['type'])
        self.assertEqual(wizard.state['node_count'], count)
        self.assertIn('modeled utilization', '\n'.join(messages))
        self.assertTrue(any(line.startswith(f'1. {count} nodes × {recommended["type"]} ·')
                            and line.endswith('· Recommended by sizing model (verify availability)') for line in messages))
        verification, nodes = wizard.state['manual_confirmations']['Managed node group']['commands']
        self.assertIn(f'scalingConfig.maxSize must be at least {count}', verification.expected)
        self.assertIn(f'instanceTypes includes {recommended["type"]}', verification.expected)
        self.assertIn(f'count at least {(count + 2) // 3} Ready nodes', nodes.expected)
        self.assertIn('us-east-1a, us-east-1b, us-east-1c', nodes.expected)
        self.assertIn('get nodes -l eks.amazonaws.com/nodegroup=brokers', nodes.command)

    def test_manual_existing_ec2_role_keeps_exact_trust_and_policy_scope(self):
        trust_path = self.root / 'Example trust.json'
        document = {'Version': '2012-10-17', 'Statement': [{
            'Effect': 'Allow', 'Action': 'sts:AssumeRole', 'Principal': {'Service': 'ec2.amazonaws.com'},
        }]}
        trust_path.write_text(json.dumps(document, indent=2))
        policy_arn = 'arn:aws:iam::123456789012:policy/platform/example'
        role_arn = 'arn:aws:iam::123456789012:role/platform/example'
        profile = 'arn:aws:iam::123456789012:instance-profile/platform/example'
        answers = iter(['existing', role_arn, str(trust_path), policy_arn, profile, 'yes',
                        'existing', role_arn, str(trust_path), '', profile, 'yes'])
        messages = []
        wizard = AWSWizard(self.root / 'manual-iam', UI(lambda _: next(answers), messages.append))
        wizard.state.update(fixture(), configuration_mode='manual', deploy_type='EC2',
                            console_mode='new', console_deploy='EC2')
        wizard.aws = MagicMock()
        wizard.cluster_identity()
        wizard.console_identity()
        self.assertEqual(wizard.aws.mock_calls, [])
        self.assertEqual(wizard.state['cluster_role']['AssumeRolePolicyDocument'], document)
        self.assertEqual(wizard.state['cluster_role_profile']['Arn'], profile)
        self.assertEqual(wizard.state['attached_policies'], [policy_arn])
        commands = wizard.state['manual_confirmations']['Kafka cluster IAM role']['commands']
        self.assertIn('list-instance-profiles-for-role', commands[-1].command)
        self.assertIn(f'The first ARN in the list must match {profile}', commands[-1].expected)
        self.assertIn('If the query succeeds with no output, leave the field blank.', commands[1].expected)
        self.assertLess(messages.index('In IAM → Roles, open the role for this workload. Copy its ARN from Summary.'),
                        messages.index('IAM role ARN'))

    def test_eks_discovery_denial_requires_read_access_before_continuing(self):
        answers = iter(['m', 'b'])
        messages = []
        wizard = AWSWizard(self.root / 'mixed-eks', UI(lambda _: next(answers), messages.append))
        wizard.state.update(fixture(), configuration_mode='automatic', deploy_type='K8S')
        wizard.enable_configuration_modes()
        wizard.aws = MagicMock(region='us-east-1')
        wizard.aws.read.side_effect = AWSReadError('eks', 'list-clusters', 'AccessDeniedException')
        with self.assertRaises(Back):
            wizard.eks_target()
        wizard.aws.read.assert_called_once_with('eks', 'list-clusters')
        self.assertNotIn('eks', wizard.state)
        self.assertIn('eks:ListClusters', '\n'.join(messages))

    def test_handoff_import_rejects_a_different_plan_then_accepts_a_matching_result(self):
        wrong = self.root / 'wrong.json'
        wrong.write_text('{"planSha256":"wrong","status":"prepared"}')
        right = self.root / 'right.json'
        receipt = {'planSha256': 'approved', 'status': 'prepared'}
        right.write_text(json.dumps(receipt))
        messages = []
        answers = iter(['handoff', 'import', str(wrong), 'import', str(right)])
        wizard = AWSWizard(self.root / 'handoff', UI(lambda _: next(answers), messages.append))
        from final_deployment import prepare_permissions
        self.assertTrue(prepare_permissions(wizard.ui, wizard.directory / 'prepare-deployment.sh', receipt))
        output = '\n'.join(messages)
        self.assertEqual(json.loads((wizard.directory / 'preparation-result.json').read_text()), receipt)
        self.assertIn('send only the preparation directory and the following command', output)
        self.assertIn('does not match this plan', output)
        self.assertIn('result matches', output)

    def test_evidence_failures_explain_permissions_or_network_and_preserve_prior_file(self):
        script = evidence_command(self.root, fixture(), cluster(), 'automq-eks')
        output = self.root / 'automq-eks-evidence.json'
        output.write_text('existing evidence')
        cases = [
            ({'SETUP_TEST_AWS_ERROR': 'AccessDeniedException'}, 'eks:DescribeCluster', 'get-caller-identity'),
            ({'SETUP_TEST_AWS_ERROR': 'ExpiredToken'}, 'AWS credentials for the EKS check', 'get-caller-identity'),
            ({'SETUP_TEST_AWS_ERROR': 'connect timeout'}, 'AWS EKS service API in us-east-1', 'eks describe-cluster'),
            ({'SETUP_TEST_KUBECTL_ERROR': 'Error (Forbidden): cannot list nodes'}, 'Kubernetes denied permission to list nodes', 'get-caller-identity'),
            ({'SETUP_TEST_KUBECTL_ERROR': 'must be logged in (Unauthorized)'}, 'Kubernetes did not authenticate', 'get-caller-identity'),
            ({'SETUP_TEST_KUBECTL_ERROR': 'context deadline exceeded: EOF'}, 'could not connect to the Kubernetes API', 'get --raw=/version'),
        ]
        for env, expected, diagnostic in cases:
            with self.subTest(env=env):
                env = {key: value + ' private-fixture-data' for key, value in env.items()}
                result = self.run_script(script, **env)
                self.assertEqual(result.returncode, 1)
                self.assertIn(expected, result.stderr)
                self.assertNotIn('Traceback', result.stderr)
                self.assertNotIn('private-fixture-data', result.stderr)
                self.assertIn('This check did not produce a new results file.', result.stderr)
                with patch.dict(os.environ, {**self.env, **env}):
                    with self.assertRaises(SetupError) as failure:
                        run_evidence_check(script, output)
                self.assertIn(expected, str(failure.exception))
                details = '\n'.join(failure.exception.details)
                self.assertIn(diagnostic, details)
                self.assertNotIn(diagnostic, str(failure.exception))
                self.assertEqual(output.read_text(), 'existing evidence')

    def test_collects_and_loads_local_results_for_kafka_and_console(self):
        for purpose, console in [('automq-eks', False), ('console-eks', True)]:
            with self.subTest(purpose=purpose), patch.dict(os.environ, self.env):
                messages = []
                answers = iter([''])
                wizard = AWSWizard(self.root / purpose, UI(lambda _: next(answers), messages.append))
                wizard.state.update(fixture(), wal='EBSWAL')
                result = wizard.collect_evidence(cluster(), purpose, console=console)
                self.assertEqual(result['readyNodes'], 1)
                self.assertNotIn('EKS check results file path', '\n'.join(messages))
                self.assertTrue((wizard.directory / f'{purpose}-evidence.json').is_file())
                self.assertIn('collectedAt', wizard.state[f'{purpose}_evidence'])

    def test_local_timeout_offers_handoff_and_import_instead_of_loading_previous_results(self):
        messages = []
        imported = self.root / 'from-admin.json'
        imported.write_text(json.dumps(evidence()))
        answers = iter(['1', '2', 'r', str(imported)])
        wizard = AWSWizard(self.root / 'bundle', UI(lambda _: next(answers), messages.append))
        wizard.state.update(fixture(), wal='FSWAL')
        current = wizard.directory / 'automq-eks-evidence.json'
        current.write_text(json.dumps(evidence()))
        with patch.dict(os.environ, {**self.env, 'SETUP_TEST_KUBECTL_ERROR': 'context deadline exceeded: EOF'}):
            result = wizard.collect_evidence(cluster(), 'automq-eks')
        self.assertEqual(result['readyNodes'], 1)
        output = '\n'.join(messages)
        self.assertIn('This machine could not connect to the Kubernetes API for EKS cluster test-eks', output)
        self.assertIn('This check did not produce a new results file.', output)
        self.assertIn('r. Import the results file', output)
        self.assertIn('The imported file has no valid collection time.', output)
        self.assertIn('bash ' + str(wizard.directory / 'collect-automq-eks-evidence.sh'), output)
        self.assertNotIn('get --raw=/version', output)

    def test_local_timeout_can_show_read_only_version_check_before_import(self):
        messages = []
        imported = self.root / 'from-admin.json'
        imported.write_text(json.dumps(evidence()))
        answers = iter(['1', 'd', '3', str(imported)])
        wizard = AWSWizard(self.root / 'bundle', UI(lambda _: next(answers), messages.append))
        wizard.state.update(fixture(), wal='FSWAL')
        with patch.dict(os.environ, {**self.env, 'SETUP_TEST_KUBECTL_ERROR': 'context deadline exceeded: EOF'}):
            result = wizard.collect_evidence(cluster(), 'automq-eks')
        self.assertEqual(result['readyNodes'], 1)
        output = '\n'.join(messages)
        self.assertIn('d. View the read-only EKS diagnostic', output)
        self.assertNotIn('4. View the read-only EKS diagnostic', output)
        self.assertIn('get --raw=/version', output)

    def test_unready_workers_keep_the_check_open_without_an_addon_script(self):
        messages = []
        imported = self.root / 'from-admin.json'
        report = evidence()
        report['nodes'] = {'items': []}
        imported.write_text(json.dumps(report))
        answers = iter(['3', str(imported), 'b'])
        wizard = AWSWizard(self.root / 'bundle', UI(lambda _: next(answers), messages.append))
        wizard.state.update(fixture(), wal='FSWAL')
        with self.assertRaises(Back):
            wizard.collect_evidence(cluster(), 'automq-eks')
        self.assertIn('show no Ready worker nodes', '\n'.join(messages))
        self.assertNotIn('automq-eks_evidence', wizard.state)
        self.assertFalse((wizard.directory / 'prepare-automq-eks-components.sh').exists())

    def test_import_retries_after_malformed_resource_section(self):
        messages = []
        malformed = self.root / 'invalid-evidence.json'
        malformed_pool = self.root / 'invalid-pool-evidence.json'
        valid = self.root / 'new-evidence.json'
        malformed.write_text(json.dumps(dict(evidence(), nodes={'items': [{'metadata': {'name': 'n'}, 'status': None}]})))
        nodepool = {'metadata': {'name': 'pool'}, 'spec': {'template': {'spec': {'requirements': None}}}}
        malformed_pool.write_text(json.dumps(dict(evidence(), nodepools={'items': [nodepool]})))
        valid.write_text(json.dumps(evidence()))
        answers = iter(['3', str(malformed), '3', str(malformed_pool), '3', str(valid)])
        wizard = AWSWizard(self.root / 'bundle', UI(lambda _: next(answers), messages.append))
        wizard.state.update(fixture(), wal='FSWAL')
        result = wizard.collect_evidence(cluster(), 'automq-eks')
        self.assertEqual(result['readyNodes'], 1)
        self.assertIn('contain invalid nodes data', '\n'.join(messages))
        self.assertIn('contain invalid nodepools data', '\n'.join(messages))

    def test_irsa_preparation_preserves_the_existing_role(self):
        state, target = fixture(), cluster()
        script = binding_commands(self.root, state, target, 'automq', 'broker', 'irsa',
                                  state['cluster_role'], 'cluster-role')
        self.assertEqual(self.run_script(script).returncode, 0)
        self.assertTrue(any('annotate' in call for call in self.calls()))
        result = self.run_script(script, SETUP_TEST_IRSA_ANNOTATION=state['cluster_role']['Arn'])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any('annotate' in call for call in self.calls()))
        conflict = self.run_script(script, SETUP_TEST_IRSA_ANNOTATION='arn:aws:iam::123456789012:role/other')
        self.assertEqual(conflict.returncode, 1)
        self.assertFalse(any('annotate' in call for call in self.calls()))

    def test_irsa_selection_defers_the_provider_check_in_chinese(self):
        with use_language('zh-CN'):
            ui = MagicMock()
            wizard = AWSWizard(self.root / 'irsa', ui=ui)
            wizard.state = dict(fixture(), eks=cluster(), deploy_type='K8S', console_mode='existing')
            wizard.option = MagicMock(return_value='irsa')
            wizard.aws = MagicMock(region='us-east-1')
            wizard.cluster_binding()
            self.assertEqual(wizard.state['cluster_binding'], 'irsa')
            wizard.aws.read.assert_not_called()
            self.assertTrue(any('检查所选方案的依赖' in c.args[0] for c in ui.explain.call_args_list))
