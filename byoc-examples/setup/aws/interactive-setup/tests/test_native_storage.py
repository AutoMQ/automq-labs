"""Real offline menu exports. Only synthetic, non-secret identifiers."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import yaml

from native_storage import check_access, mounts
from native_terraform_delivery import load
from native_terraform_lifecycle import _package
from templates.console_efs import EFSError
from test_configuration_modes import REGION, unexpected
from test_native_delivery import journey
from test_resource_strategy import Answers


class StorageAnswers(Answers):
    def __init__(self, platform='K8S', mode='create', storage='efs', *, direct=False, edits=()):
        super().__init__(platform, 'software' if direct else 'new', mode, edits)
        if direct:
            self.selections.update({'Kafka WAL storage': storage,
                                    'How many availability zones should the Kafka cluster run in?': '3',
                                    'EFS source for the Kafka WAL': mode if mode == 'create' else 'existing'})
        else:
            self.selections['Where should Console store its data?'] = storage

    def prompt(self, title, current=None, **kwargs):
        for i, zone in enumerate('abc', 1):
            fields = {f'Subnet {i} ID': 'subnet-' + str(i).zfill(17),
                      f'Subnet {i} availability zone name': REGION + zone,
                      f'Subnet {i} availability zone ID': f'use1-az{i}',
                      f'Subnet {i} IPv4 CIDR': f'10.20.{i}.0/24',
                      f'Subnet {i} available IPv4 address count': '200'}
            if title in fields:
                return fields[title]
        if title in ('EKS node security group for Console EFS', 'Kafka node security group for EFS'):
            return 'sg-12345678'
        if title in ('Console EFS file system ID', 'Kafka EFS file system ID'):
            return 'fs-0123456789abcdef0'
        if title in ('Console EFS Access Point ID', 'Kafka EFS Access Point ID'):
            return 'fsap-0123456789abcdef0'
        if title == 'Kafka FSx for NetApp ONTAP volume claim':
            return 'kafka-fsx-wal'
        if title == 'Peak Kafka write rate in MiB/s':
            return '5'
        return super().prompt(title, current, **kwargs)


def generate(folder, ui):
    with patch('core.AWS._run', side_effect=unexpected), patch('subprocess.Popen', side_effect=unexpected):
        result, screen = journey(folder, ui.selections['Choose the deployment platform for Kafka'],
                                 ui.selections['How do you want to deploy AutoMQ?'], ui)
    assert result == 0, screen[-500:]
    return folder / 'terraform'


def spec(root, name):
    return json.loads((root / name / 'main.tf.json').read_text())


class StorageTests(unittest.TestCase):
    def export(self, *args, **kwargs):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = generate(Path(temp.name).resolve() / 'new', StorageAnswers(*args, **kwargs))
        load(root)
        return root

    def test_eks_efs_creation_no_duplicate_placement(self):
        root = self.export()
        self.assertEqual(_package(root / 'mounts')[0], mounts(1))
        sg = spec(root, 'mounts')['resource']['aws_security_group']['mount']['ingress']
        self.assertEqual(len(sg), 1)
        self.assertEqual(sg[0]['security_groups'], ['sg-12345678'])
        self.assertEqual((sg[0]['from_port'], sg[0]['to_port'], sg[0]['cidr_blocks']), (2049, 2049, []))
        data = spec(root, 'storage')['resource']
        self.assertTrue(data['aws_efs_file_system']['data']['encrypted'])
        for rows in data.values():
            self.assertTrue(rows['data']['lifecycle']['prevent_destroy'])
        values = spec(root, 'console')['resource']['helm_release']['console']['values'][1]
        self.assertIn('data.terraform_remote_state.storage.outputs.access_point_id', values)
        self.assertIn('data.terraform_remote_state.storage.outputs.file_system_id', values)

    def test_override_from_ebs_and_back(self):
        root = self.export(storage='ebs', edits=['console_storage', 'create'])
        self.assertEqual(load(root)['storage']['source'], 'create')
        root = self.export(edits=['console_storage', 'ebs'])
        self.assertNotIn('storage', load(root))
        self.assertFalse((root / 'mounts').exists())

    def test_ebs_class_selected_by_claim(self):
        root = self.export(storage='ebs')
        path = root.parent / 'state/console'
        values = json.loads((path / 'console-values.json').read_text())
        sc = yaml.safe_load((path / 'console-chart/templates/console-storage.yaml').read_text())
        self.assertEqual(sc['metadata']['name'], values['persistence']['storageClass'])
        self.assertEqual(sc['reclaimPolicy'], 'Retain')
        self.assertEqual(sc['provisioner'], 'ebs.csi.aws.com')
        self.assertEqual(sc['volumeBindingMode'], 'WaitForFirstConsumer')

    def test_reuse_no_efs_or_sg_ownership(self):
        for platform in ('IAAS', 'K8S'):
            root = self.export(platform, 'reuse')
            self.assertEqual(load(root)['storage_roots'], {})
            self.assertNotIn('aws_efs_mount_target', spec(root, 'console')['resource'])
            source = (root.parent / 'state/console/console-chart/templates/console-storage.yaml'
                      if platform == 'K8S' else root / 'console/main.tf.json')
            self.assertIn('fsap-0123456789abcdef0', source.read_text())

    def test_ec2_mount_must_succeed_before_startup(self):
        root = self.export('IAAS')
        objects = spec(root, 'console')['resource']
        self.assertNotIn('aws_volume_attachment', objects)
        self.assertIn('console', objects['aws_security_group'])
        self.assertEqual(objects['aws_security_group']['mount']['ingress'][0]['security_groups'],
                         ['${aws_security_group.console.id}'])
        instance = objects['aws_instance']['console']
        self.assertIn('aws_efs_mount_target.az0', instance['depends_on'])
        data = instance['user_data']
        self.assertIn('amazon-efs-utils', data)
        self.assertIn('nfs4', data)
        self.assertIn('BindsTo=data.mount', data)
        self.assertNotIn('console-efs-result', data)
        self.assertNotIn('mkfs', data)

    def test_direct_helm_bound_volume_and_fsxn(self):
        for mode in ('create', 'reuse'):
            root = self.export(mode=mode, direct=True)
            self.assertEqual((root / 'storage').exists(), mode == 'create')
            self.assertEqual((root / 'mounts').exists(), mode == 'create')
            releases = spec(root, 'kafka')['resource']['helm_release']
            self.assertEqual(releases['kafka']['depends_on'], ['helm_release.volume'])
            self.assertIn(load(root)['references']['pvc'], (root / 'kafka/volume/templates/wal.yaml').read_text())
        root = self.export(storage='fsx', direct=True)
        self.assertEqual(load(root)['references']['pvc'], 'kafka-fsx-wal')
        self.assertFalse((root / 'storage').exists())

    def test_direct_cli_removes_only_workload_and_mounts(self):
        from unittest.mock import Mock
        from setup import main
        from native_terraform_lifecycle import lifecycle
        from native_terraform_bundle import _status, bundle_lifecycle
        from test_native_terraform_lifecycle import FakeTerraform, private
        root = self.export(direct=True)
        kube = root.parent / 'offline'
        private(kube, b'fixture')
        private(root.parent / 'state/records/kafka.inputs.json', json.dumps(dict(kubeconfig_path=str(kube))).encode())
        actions = []
        stages = ('storage', 'mounts', 'buckets', 'workload-iam', 'accounts', 'kafka')
        for name in stages:
            private(root / name / '.terraform.lock.hcl', b'fixture')
        fs, point = 'fs-0123456789abcdef0', 'fsap-0123456789abcdef0'

        def invoke(ui, directory, operation, variables=None, **kwargs):
            addresses = _package(directory)[0]
            fake = FakeTerraform(directory, '\n'.join(addresses))

            def run(args, timeout):
                if args[0] == 'show':
                    action = Path(args[-1]).read_text()
                    return json.dumps(dict(applyable=True, errored=False, complete=True, resource_changes=[
                        dict(address=a, mode='managed', change=dict(actions=[action])) for a in addresses])).encode()
                output = fake(args, timeout)
                if args[0] == 'apply':
                    actions.append((directory.name, fake.applied[-1]))
                    if directory.name == 'storage':
                        data = dict(outputs=dict(file_system_id=dict(value=fs), access_point_id=dict(value=point)),
                                    resources=[dict(type='aws_efs_' + t, instances=[dict(attributes=dict(id=i))])
                                               for t, i in [('file_system', fs), ('access_point', point)]])
                        private(directory / 'terraform.tfstate', json.dumps(data).encode())
                    elif fake.applied[-1] == 'create' and directory.name in ('mounts', 'kafka'):
                        fake.state_list += '\ndata.terraform_remote_state.storage'
                return output
            return lifecycle(ui, directory, operation, variables, runner=run,
                             dependency_check=lambda d: ('metadata_matches', {}), **kwargs)

        ui = Mock()
        ui.confirm_dialog.return_value = True
        with patch('setup.UI', return_value=ui), patch('native_terraform_delivery.prerequisites'), \
                patch('native_terraform_delivery.bundle_lifecycle',
                      side_effect=lambda *a, **kw: bundle_lifecycle(*a, invoke=invoke, **kw)), \
                patch('native_terraform_lifecycle.lifecycle', invoke), patch('subprocess.Popen', side_effect=unexpected), \
                patch('native_terraform_delivery._check_ready', return_value=0):
            self.assertEqual(main(['--deploy-from', str(root.parent)]), 0, ui.explain.call_args_list[-4:])
            self.assertEqual(actions, [(n, 'create') for n in stages])
            delete = ['--cleanup-from', str(root.parent)]
            ui.confirm_dialog.reset_mock()
            self.assertEqual(main(delete + ['--preview']), 0, ui.explain.call_args_list[-4:])
            ui.confirm_dialog.assert_not_called()
            ui.confirm_dialog.return_value = False
            main(delete)
            self.assertEqual(len(actions), len(stages))
            ui.confirm_dialog.assert_called_once()
            ui.confirm_dialog.reset_mock()
            ui.confirm_dialog.return_value = True
            self.assertEqual(main(delete), 0, ui.explain.call_args_list[-4:])
            ui.confirm_dialog.assert_called_once()
            self.assertEqual(actions[len(stages):], [(n, 'delete') for n in ('kafka', 'accounts', 'workload-iam', 'mounts')])
            self.assertEqual(_status(root / 'buckets'), 'installed')
            self.assertEqual(_status(root / 'storage'), 'installed')

    def test_reuse_requires_verified_network_in_every_zone(self):
        from core import AWS
        from types import SimpleNamespace
        plan = dict(vpc='vpc-12345678', securityGroup='sg-12345678', subnets=[dict(id='subnet-abc', zone='a')])
        rules = [dict(IpProtocol='tcp', FromPort=2049, ToPort=2049, UserIdGroupPairs=[dict(GroupId='sg-12345678')])]
        replies = {'describe-mount-targets': dict(MountTargets=[dict(AvailabilityZoneName='a',
                   LifeCycleState='available', MountTargetId='fsmt-abcd', VpcId=plan['vpc'])]),
                   'describe-mount-target-security-groups': dict(SecurityGroups=['sg-23456789']),
                   'describe-security-groups': dict(SecurityGroups=[dict(VpcId=plan['vpc'], IpPermissions=rules)])}

        def runner(cmd, **kwargs):
            return SimpleNamespace(returncode=0, stdout=json.dumps(replies[cmd[2]]), stderr='')
        aws = AWS(REGION, runner=runner)
        check_access(plan, aws.read, 'fs-12345678')
        rules[0]['FromPort'] = 2050
        with self.assertRaises(EFSError):
            check_access(plan, aws.read, 'fs-12345678')
        plan['subnets'].append(dict(id='subnet-def', zone='b'))
        with self.assertRaises(EFSError):
            check_access(plan, aws.read, 'fs-12345678')
