"""Exercise EKS EFS planning with synthetic evidence only."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from core import SetupError
from flows import AWSWizard
from model import filesystem
from native_terraform_delivery import prepare, load, _kafka_digest, _bind_output
from native_terraform_bundle import bundle_lifecycle
from native_terraform_foundation import check_efs_plan
from setup import UI
from test_native_delivery import journey
from test_resource_strategy import Answers


SOURCE = 'sg-0123456789abcdef0'
POOL = 'automq-demo-nodegroup'


def evidence(w):
    s = w.state
    rows = [dict(SubnetId='subnet-0000000' + str(i), State='available', AvailableIpAddressCount=10,
                 AvailabilityZone='us-east-1' + az, AvailabilityZoneId='use1-az' + str(i),
                 VpcId=s['vpc']['VpcId'], CidrBlock='10.20.%d.0/24' % i) for i, az in enumerate('abc', 1)]
    s.update(configuration_mode='automatic', capacity_mode='karpenter', karpenter_nodepool=POOL,
             resource_strategy='create', az_count=3, wal='FSWAL', node_count=3, subnets=rows, subnet=rows[0],
             lb_subnets=rows, filesystem=filesystem(10, 'EFS_PROVISIONED'))
    s['automq-eks_evidence'] = dict(clusterArn=s['eks']['arn'], nodes=dict(items=[]),
        nodepools=dict(items=[dict(metadata=dict(name=POOL),
                                  spec=dict(template=dict(spec=dict(nodeClassRef=dict(name='workers')))))]),
        nodeclasses=dict(items=[dict(metadata=dict(name='workers'), status=dict(securityGroups=[dict(id=SOURCE)]))]))

    def read(service, operation, *args):
        assert (service, operation, args) == ('ec2', 'describe-security-groups', ('--group-ids', SOURCE))
        return {'SecurityGroups': [dict(GroupId=SOURCE, GroupName='shared', VpcId=s['vpc']['VpcId'])]}
    w.aws = Mock(read=read)


def export(folder, console):
    def fixture(w, version):
        evidence(w)
        w.fs_subnets()
        w.fs_sg()
        return prepare(w, version)

    with patch('native_terraform_delivery.prepare', fixture):
        result, screen = journey(folder, 'K8S', console, Answers('K8S', console))
    assert result == 0, screen[-480:]
    return folder / 'terraform'


class EFSPolicy(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()

    def test_zero_ready_new_and_existing_and_reviewed_output(self):
        for mode in ('new', 'existing'):
            with self.subTest(mode=mode):
                root = export(self.base / mode, mode)
                info = load(root)
                self.assertEqual(info['efs_node_source'], SOURCE)
                self.assertEqual(list(info['terraform_groups']), ['fs-sg'])
                stage = root / 'fs-sg'
                resource = json.loads((stage / 'main.tf.json').read_text())['resource']
                self.assertEqual(list(resource), ['aws_security_group'])
                group = resource['aws_security_group']['group']
                rule, = group['ingress']
                self.assertEqual((rule['security_groups'], rule['cidr_blocks'], rule['from_port'], rule['to_port']),
                                 ([SOURCE], [], 2049, 2049))
                self.assertEqual(group['egress'], [])
                spec = json.loads((stage / 'ordinary.auto.tfvars.json').read_text())['ordinary']
                planned = dict(group, name=spec['name'], vpc_id=spec['vpc'])
                plan = dict(variables=dict(ordinary=dict(value=spec)), resource_changes=[dict(change=dict(after=planned))])
                check_efs_plan(stage, plan, 'create')
                planned['ingress'][0]['cidr_blocks'] = ['0.0.0.0/0']
                with self.assertRaises(ValueError):
                    check_efs_plan(stage, plan, 'create')
                path = root.parent / 'state/records/kafka.inputs.json'
                values = json.loads(path.read_text())
                fs = values['prepared_filesystem']
                self.assertIsNone(fs['security_groups'])
                self.assertEqual(len(fs['subnet_ids']), 3)
                with patch('native_terraform_foundation.installed_group', return_value='sg-11111111'):
                    _bind_output(root, info, path, 'prepared_filesystem', 'security_groups', ['sg-11111111'])
                    bound = json.loads(path.read_text())
                    bound.pop('console_endpoint')
                    self.assertEqual(_kafka_digest(root, info, bound, pending=True), info['input_sha256'])
                    bound['prepared_filesystem']['security_groups'] = [SOURCE]
                    with self.assertRaises(ValueError):
                        _kafka_digest(root, info, bound, pending=True)

    def test_bundle_orders_verified_group_before_kafka_and_removes_it_last(self):
        root = export(self.base / 'bundle', 'new')
        states = dict.fromkeys(('console', 'fs-sg', 'kafka'), 'new')
        calls = []
        path = root.parent / 'state/records/kafka.inputs.json'

        def invoke(ui, child, operation, variables, **kw):
            self.assertIsNotNone(kw['review_delivery'])
            if child.name == 'kafka':
                self.assertEqual(json.loads(variables.read_text())['prepared_filesystem']['security_groups'],
                                 ['sg-11111111'])
            calls.append(child.name)
            states[child.name] = 'installed' if operation == 'deploy' else 'destroyed'
            return 0

        with patch('native_eks_forward.connection'), patch('native_terraform_bundle._status', side_effect=lambda p: states[p.name]), \
                patch('native_terraform_foundation.installed_group', return_value='sg-11111111') as output:
            for action in ('deploy', 'uninstall'):
                self.assertEqual(bundle_lifecycle(UI(show=lambda _: None), root, action, path,
                                                  console_variables=root / 'console.inputs.json',
                                                  review_delivery=Mock(), invoke=invoke,
                                      stage_check=lambda stage, _: {} if stage.name == 'kafka' else True), 0)
            output.assert_called_once_with(root / 'fs-sg', verify=True)
        self.assertEqual(calls, ['fs-sg', 'console', 'kafka', 'kafka', 'console', 'fs-sg'])

    def test_resume_before_fs_group_preserves_earlier_subnets_and_explicit_reuse(self):
        from configuration_checkpoint import ConfigurationCheckpoint
        from resource_strategy import source

        w = AWSWizard(self.base / 'resume', UI(read=Mock(side_effect=AssertionError), show=lambda _: None))
        w.delivery = True
        w.configure_aws = Mock()
        w.state.update(name='demo', home=dict(region='us-east-1'), account='123456789012', vpc=dict(VpcId='vpc-00000000', CidrBlock='10.20.0.0/16'),
                       eks=dict(arn='cluster'), console_mode='new', deploy_type='K8S', console_deploy='K8S',
                       data_bucket='demo-bucket', dns_mode='private')
        evidence(w)
        # Before automatic placement, the user had to pick all three subnets.
        w.state['filesystem']['subnetIds'] = ids = [r['SubnetId'] for r in w.state['subnets']]
        w.nodes = ['fs_subnets', 'fs_sg', 'review']
        w.snapshots, w.artifact_owners, w.input_drafts = [w.state], {}, {}
        check = ConfigurationCheckpoint(w.directory)
        check.save(w, {}, 1)
        w.state = {}
        with patch('core.AWS._run', side_effect=AssertionError):
            self.assertEqual(check.restore(w)[1], 1)
            self.assertEqual(w.state['filesystem']['subnetIds'], ids)
            w.fs_sg()
        self.assertTrue(w._fixed_step)
        self.assertIn('fs-sg', w.state['terraform_groups'])
        saved = w.snapshots[0]
        saved['filesystem']['securityGroups'] = ['sg-12345678']
        self.assertEqual(source(saved, 'kafka.sg.fs-sg'), 'existing')

    def test_budget_and_ambiguous_source(self):
        w = AWSWizard(self.base / 'draft', UI(show=lambda text: None))
        w.state.update(vpc=dict(VpcId='vpc-00000000'), eks=dict(arn='cluster'))
        evidence(w)
        self.assertEqual(w.efs_default_subnets(), w.state['subnets'])
        w.state['subnets'][1]['AvailableIpAddressCount'] = 9
        self.assertIsNone(w.efs_default_subnets())
        w.state['automq-eks_evidence']['clusterArn'] = 'other'
        with self.assertRaises(SetupError):
            w.verified_software_efs_source_groups('vpc-00000000')


class ThreeZones(Answers):
    def __init__(self, mode, edits=()):
        super().__init__('K8S', mode, edits=edits)
        self.selections.update({'How many availability zones should the Kafka cluster run in?': '3',
                                'WAL storage': 'FSWAL', 'File system': 'EFS_PROVISIONED'})

    def prompt(self, title, *args, **kwargs):
        if title == 'Kafka node security group ID':
            return SOURCE
        if title == 'Peak Kafka write rate in MiB/s':
            return '10'
        for i in (2, 3):
            if title.startswith(f'Subnet {i} '):
                return {'ID': 'subnet-' + str(i).zfill(17), 'availability zone name': 'us-east-1' + 'abc'[i - 1],
                        'availability zone ID': f'use1-az{i}', 'IPv4 CIDR': f'10.20.{i}.0/24',
                        'available IPv4 address count': '200'}[title[9:]]
        return super().prompt(title, *args, **kwargs)


class ManualEFS(unittest.TestCase):
    def test_from_menu_through_export_with_manual_attestation_and_override(self):
        for mode, edits in [('new', ()), ('existing', ('fs_sg', 'existing'))]:
            with self.subTest(mode=mode), TemporaryDirectory() as temp:
                folder = Path(temp).resolve() / 'out'
                ui = ThreeZones(mode, edits)
                with patch('core.AWS._run', side_effect=AssertionError('unexpected AWS')):
                    result, text = journey(folder, 'K8S', mode, ui)
                self.assertEqual(result, 0, text[-400:])
                self.assertNotIn('EFS mount-target subnets', ui.prompts)
                self.assertFalse(ui.edits)
                root = folder / 'terraform'
                info = load(root)
                self.assertEqual((root / 'fs-sg').exists(), not edits)
                self.assertEqual(info.get('efs_node_source'), None if edits else SOURCE)
                fs = json.loads((root / 'kafka/inputs.example.json').read_text())['prepared_filesystem']
                self.assertEqual(len(set(fs['subnet_ids'])), 3)
                self.assertEqual(fs['security_groups'], [SOURCE] if edits else None)
