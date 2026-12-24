"""Real configuration UI with a regional inventory and no external processes except Huh."""
import json
import os
from pathlib import Path
import tempfile
import unittest

from unittest.mock import Mock, patch

from configuration_checkpoint import ConfigurationCheckpoint
from core import AWSReadError, Back, SetupError, write_private
from flows import AWSWizard
from huh_ui import HELPER
from setup import UI
from test_discovery_terminal import FIXTURE
from test_terminal import SCRIPT, TerminalSession


EKS = FIXTURE + r'''
import deployment_preparation as prep
prep.verify_eks_api = lambda region, cluster, **kw: record('api-' + cluster['name']) or {}
prep.run = lambda command, **kw: record('rbac') or 'yes'
def query(self, service, op, *args, **kwargs):
    assert op in AWS.ALLOWED[service]
    if op == 'get-caller-identity':
        return read(self, service, op, *args, **kwargs)
    record(op)
    if op == 'describe-vpcs':
        a = dict(VpcId='vpc-11111111', CidrBlock='10.1.0.0/16', State='available')
        b = dict(VpcId='vpc-22222222', CidrBlock='10.2.0.0/16', State='available')
        if '--vpc-ids' in args:
            assert args[-1] == b['VpcId']
            return {'Vpcs':[b]}
        return {'Vpcs':[a,b]}
    if op == 'describe-vpc-attribute':
        assert args[1] == 'vpc-22222222'
        return {args[-1][0].upper()+args[-1][1:]: {'Value':True}}
    if op == 'list-clusters':
        return {'clusters':['unavailable', 'workload']}
    if op == 'describe-cluster':
        name = args[-1]
        ok = name == 'workload'
        return {'cluster':dict(name=name, version='1.33', status='ACTIVE' if ok else 'UPDATING',
            arn='arn:aws:eks:us-east-1:123456789012:cluster/'+name,
            resourcesVpcConfig=dict(vpcId='vpc-22222222' if ok else 'vpc-11111111'),
            accessConfig=dict(authenticationMode='CONFIG_MAP' if os.environ['DISCOVERY_CASE']=='software' else 'API'))}
    check = next(r for r in _reads('K8S', os.environ['DISCOVERY_CASE'], ('buckets',))
                 if r.field and (r.service, r.operation)==(service,op))
    return {check.field: []}
AWS.read=query
'''


class LocationTerminal(TerminalSession):
    def journey(self, kind, mode, language):
        zh = language == 'zh-CN'
        plain = mode == 'plain'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            trace = root / 'calls'
            (root / 'sitecustomize.py').write_text(EKS)
            process, expect, send, output = self.terminal([
                str(SCRIPT / 'setup.py'), '--lang', language, '--ui', mode, '--output', str(root / 'out'),
            ], no_color=True, columns=90, extra_env={
                'PYTHONPATH': os.pathsep.join((folder, str(SCRIPT))),
                'DISCOVERY_TRACE': str(trace), 'DISCOVERY_CASE': kind, 'HOME': folder,
                'AWS_EC2_METADATA_DISABLED': 'true',
            })
            try:
                def answer(key=b''):
                    expect('> ' if plain else ('官方文档' if zh else 'Official docs'))
                    send(key + b'\r')
                expect('按 Enter 开始配置' if zh else 'Press Enter to start setup')
                send(b'\r')
                answer()
                answer({'existing': b'2', 'software': b'3', 'new': b''}[kind])
                if kind == 'software':
                    expect('Deploy Kafka without Console?')
                    answer(b'yes')
                    expect('AWS Region for Kafka')
                    answer()
                    expect('Helm Chart and image version')
                    answer()
                else:
                    expect('部署在哪里' if zh else 'Choose the deployment platform')
                    answer(b'2' if plain else b'\x1b[B')
                expect('已有 EKS 集群' if zh else 'Existing EKS cluster')
                expect('workload')
                expect('vpc-22222222')
                self.assertNotIn(b'vpc-11111111', output)
                self.assertNotIn(b'unavailable', output)
                if zh:
                    expect('查看资源未列出的原因')
                    expect('官方文档')
                    send(b'd')
                    expect('unavailable · 当前状态为 UPDATING')
                    expect('返回选择列表')
                    send(b'\r')
                    expect('workload')
                answer(b'1' if plain else b'')
                if kind == 'existing':
                    expect('Confirm the existing Console manages this VPC')
                    answer(b'yes')
                expect('输入集群名称' if zh else 'Enter cluster name')
                send(b'\r')
                if kind != 'software':
                    expect('集群描述（可选）' if zh else 'Optional cluster description')
                    send(b'\r')
                expect('将 Kafka 集群部署到几个可用区' if zh else 'How many availability zones')
                calls = trace.read_text().splitlines()
                self.assertEqual(calls.count('describe-vpc-attribute'), 2)
                self.assertEqual(calls.count('describe-cluster'), 3)
                self.assertEqual(calls.count('api-workload'), 1)
                self.assertEqual(calls.count('rbac'), 5 if kind == 'new' else 4)
                self.assertNotIn('unexpected', calls)
                self.assertNotIn(('选择 VPC' if zh else 'Select VPC').encode(), output)
            finally:
                self.stop(process)

    def test_existing_and_direct(self):
        for kind in ('existing', 'software'):
            with self.subTest(kind=kind):
                self.journey(kind, 'plain', 'en')

    @unittest.skipUnless(os.access(HELPER, os.X_OK), 'Build the optional Huh executable first')
    def test_new_console_zh(self):
        self.journey('new', 'huh', 'zh-CN')


class LocationChecks(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.lines = []
        self.answers = []
        self.aws = Mock(region='us-east-1')
        self.wizard = AWSWizard(Path(root.name) / 'out', UI(lambda _: self.answers.pop(0), self.lines.append),
                                aws_factory=lambda region: self.aws)
        self.wizard.state.update(configuration_mode='automatic', deploy_type='K8S', console_mode='new',
                                 home={'region': self.aws.region}, account='123456789012')
        self.wizard.configure_aws()

    @staticmethod
    def cluster(name, vpc='vpc-11111111', mode='API'):
        return dict(name=name, arn=f'arn:aws:eks:us-east-1:123456789012:cluster/{name}', version='1.33',
                    status='ACTIVE', resourcesVpcConfig={'vpcId': vpc}, accessConfig={'authenticationMode': mode})

    def test_verified_local_image_discovers_config_map_cluster(self):
        self.wizard.state['console_deploy'] = 'K8S'
        self.wizard.state['home']['image'] = 'automq.azurecr.io/automq/automq-byoc-console:8.4.17-aws'
        ready = self.cluster('workload', mode='CONFIG_MAP')
        self.aws.read.side_effect = [{'clusters': ['workload']}, {'cluster': ready}, {'cluster': ready}]
        self.answers.append('1')
        self.assertEqual(self.wizard.discover_eks(regional=True), ready)
        self.assertNotIn('API_AND_CONFIG_MAP', '\n'.join(self.lines))

    def test_empty_failed_excluded_and_eligible_are_distinct_on_refresh(self):
        denied = AWSReadError('eks', 'describe-cluster', 'AccessDenied')
        failed = AWSReadError('eks', 'list-clusters', 'EndpointConnectionError')
        legacy = self.cluster('legacy', mode='CONFIG_MAP')
        ready = self.cluster('workload')
        self.aws.read.side_effect = [
            {'clusters': []}, failed, {'clusters': ['legacy']}, {'cluster': legacy},
            {'clusters': ['restricted']}, denied,
            {'clusters': ['legacy', 'workload']}, {'cluster': legacy}, {'cluster': ready}, {'cluster': ready},
        ]
        self.answers.extend(['r', 'r', 'r', 'r', 'd', '', '1'])
        self.assertEqual(self.wizard.discover_eks(regional=True), ready)
        output = '\n'.join(self.lines)
        for fragment in ('AWS listed no EKS clusters', 'could not connect', 'No eligible EKS clusters',
                         'restricted · AWS denied', 'eks:DescribeCluster', 'Check details'):
            self.assertIn(fragment, output)
        self.assertIn('legacy · Authentication CONFIG_MAP', output.split('Check details')[-1])
        self.assertNotIn('restricted', output.split('Check details')[-1])
        self.assertNotIn('legacy · Kubernetes', output)

    def test_target_changes_between_list_and_selection_and_wrong_region_fail_closed(self):
        self.aws.read.side_effect = [
            {'clusters': ['workload']}, {'cluster': self.cluster('workload')},
            {'cluster': self.cluster('workload', 'vpc-22222222')},
            {'clusters': ['other']}, {'cluster': dict(self.cluster('other'), arn='arn:aws:eks:us-west-2:123456789012:cluster/other')},
        ]
        self.answers.extend(['1', 'b'])
        with self.assertRaises(Back):
            self.wizard.discover_eks(regional=True)
        output = '\n'.join(self.lines)
        self.assertIn('VPC changed', output)
        self.assertIn('does not match the target account or Region', output)
        self.assertNotIn('eks', self.wizard.state)
        self.assertNotIn('vpc', self.wizard.state)

    def test_back_switches_cluster_and_invalidates_downstream_network(self):
        def query(service, op, *args):
            if op == 'get-caller-identity':
                return {'Account': '123456789012'}
            if op == 'list-clusters':
                return {'clusters': ['east', 'west']}
            if op == 'describe-cluster':
                return {'cluster': self.cluster(args[-1], 'vpc-11111111' if args[-1] == 'east' else 'vpc-22222222')}
            if op == 'describe-vpcs':
                return {'Vpcs': [dict(VpcId=args[-1], CidrBlock='10.0.0.0/16', State='available')]}
            self.assertEqual(op, 'describe-vpc-attribute')
            return {args[-1][0].upper() + args[-1][1:]: {'Value': True}}

        self.aws.read.side_effect = query
        self.answers.extend(['1', 'first-name', '2', 'second-name'])
        wizard = self.wizard
        wizard.nodes = ['context', 'cluster_name', 'eks_target', 'network', 'review']
        visits = []

        def network():
            self.assertNotIn('subnets', wizard.state)
            self.assertNotIn('eks_access_handoff', wizard.state)
            vpc = wizard.state['vpc']['VpcId']
            visits.append((wizard.state['eks']['name'], vpc, wizard.state['name']))
            wizard.state['subnets'] = [{'VpcId': vpc}]

        wizard.network = network
        wizard.review = Mock(side_effect=[Back(target='context'), None])
        with patch.object(wizard, 'precheck_eks_access', return_value=True), patch.object(
                wizard, 'eks_target', side_effect=AssertionError('duplicate target selection')):
            wizard.run(persist=True)
        self.assertEqual(visits, [('east', 'vpc-11111111', 'first-name'), ('west', 'vpc-22222222', 'second-name')])

    def test_partial_read_access_keeps_cluster_vpc_and_drops_old_cidr(self):
        wizard = self.wizard
        wizard.state.update(manual_vpc=True, vpc={'VpcId': 'vpc-11111111', 'CidrBlock': '10.1.0.0/16'},
                            manual_confirmations={'VPC': {'entered': {'CidrBlock': '10.1.0.0/16'}}})
        wizard.ui.step_inputs = {('manual', 'VPC'): {'CidrBlock': '10.1.0.0/16'}}
        target = self.cluster('second', 'vpc-22222222')
        self.aws.read.side_effect = [{'Account': '123456789012'}, {'clusters': ['second']},
                                     {'cluster': target}, {'cluster': target}]
        self.answers.extend(['1', '10.2.0.0/16', 'yes'])
        with patch.object(wizard, 'precheck_eks_access', return_value=True):
            wizard.context()
        self.assertEqual(wizard.state['vpc'], {'VpcId': 'vpc-22222222', 'CidrBlock': '10.2.0.0/16'})
        self.assertNotIn('10.1.0.0/16', '\n'.join(self.lines))
        self.assertIn('--vpc-ids vpc-22222222', '\n'.join(self.lines))

    def test_selected_vpc_must_match_and_pass_both_dns_checks(self):
        vpc = dict(VpcId='vpc-11111111', State='available', CidrBlock='10.0.0.0/16')
        self.aws.read.side_effect = [{'Vpcs': [vpc]}, {'Vpcs': [vpc]}, {'EnableDnsSupport': {'Value': True}},
                                     {'EnableDnsHostnames': {'Value': False}}]
        with self.assertRaisesRegex(SetupError, 'Could not verify VPC'):
            self.wizard._use_eks_vpc('vpc-22222222')
        with self.assertRaisesRegex(SetupError, 'DNS') as error:
            self.wizard._use_eks_vpc('vpc-11111111')
        self.assertIn('select an EKS cluster in another VPC', str(error.exception))
        self.assertNotIn('vpc', self.wizard.state)

    def test_vpc_first_checkpoint_reopens_only_automatic_eks_location(self):
        wizard = self.wizard
        wizard.nodes = ['deployment', 'context', 'cluster_name', 'eks_target', 'network']
        cp = ConfigurationCheckpoint(wizard.directory)
        for mode, platform, restart in [('automatic', 'K8S', True), ('manual', 'K8S', False), ('automatic', 'IAAS', False)]:
            with self.subTest(mode=mode, platform=platform):
                state = dict(wizard.state, configuration_mode=mode, deploy_type=platform)
                target = dict(state, vpc={'VpcId': 'vpc-11111111'})
                wizard.snapshots = [state, target, dict(target, name='old-name')]
                wizard.input_drafts = {('context',): {('resource', 'VPC'): 'vpc-11111111'}}
                cp.save(wizard, {}, 3)
                record = json.loads(cp.path.read_text())
                record['stepRevisions'].pop('context', None)
                write_private(cp.path, record)
                restored = AWSWizard(wizard.directory, wizard.ui, resume=True, aws_factory=lambda region: self.aws)
                restored.nodes = wizard.nodes
                _, index = cp.restore(restored)
                self.assertEqual(index, 1 if restart else 3)
                self.assertEqual(restored.state['account'], state['account'])
                self.assertEqual('vpc' in restored.state, not restart)
                self.assertEqual(bool(restored.input_drafts), not restart)
        self.aws.read.assert_not_called()

    def test_subnet_hint_uses_worker_coverage_and_nat_without_selecting_control_plane(self):
        self.wizard.state.update(eks=self.cluster('workload'), vpc={'VpcId': 'vpc-11111111'})
        self.wizard.state['eks']['resourcesVpcConfig']['subnetIds'] = ['control']
        rows = [dict(SubnetId=name, AvailabilityZone=zone, AvailableIpAddressCount=ips)
                for name, zone, ips in [('control', 'a', 100), ('isolated', 'a', 90), ('small', 'a', 2),
                                        ('workers', 'a', 20), ('second', 'b', 20), ('third', 'c', 20)]]
        group = dict(nodegroupName='kafka', clusterName='workload', status='ACTIVE', scalingConfig={'maxSize': 3},
                     subnets=[row['SubnetId'] for row in rows[1:]])
        self.aws.read.side_effect = [{'nodegroup': group}, AWSReadError('eks', 'describe-nodegroup', 'AccessDenied')]
        nodes = [dict(metadata={'labels': {'eks.amazonaws.com/nodegroup': 'kafka',
                                           'node.kubernetes.io/instance-type': 'm7g.xlarge',
                                           'topology.kubernetes.io/zone': zone}},
                      spec={'taints': [], 'unschedulable': False},
                      status={'conditions': [{'type': 'Ready', 'status': 'True'}]}) for zone in 'abc']
        with patch('eks.read_eks_nodes', return_value={'nodes': {'items': nodes}}), patch(
                'endpoints.inspect_eks_subnet_nat', return_value=[{'subnetIds': ['isolated']}]):
            self.wizard._suggest_eks_subnets(rows, 3)
            self.wizard._suggest_eks_subnets(rows, 3)
        output = '\n'.join(self.lines)
        self.assertIn('a · workers, b · second, c · third', output)
        nodes[0]['spec']['unschedulable'] = True
        with patch('eks.read_eks_nodes', return_value={'nodes': {'items': nodes}}):
            self.wizard._suggest_eks_subnets(rows, 3)
        self.assertIn('No verified managed node group', self.lines[-1])
        self.assertIn('No subnet recommendation', output)
        self.assertNotIn('subnets', self.wizard.state)
