"""Exercise optional Console storage using the same bundles the wizard installs."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml

from console import generate_console
from core import SetupError
from eks_console import efs_volume_name, generate_eks_console
from final_deployment import has_console_install_receipt
from flows import AWSWizard
from templates import console_efs
from test_setup import fixture


FS = 'fs-0123456789abcdef0'
POINT = 'fsap-0123456789abcdef0'
GROUP = 'sg-0123456789abcdef0'


def deployment():
    state = fixture()
    state['home'].update(config='fixture', image='example.test/automq-console:8.4.7-aws')
    state.update(
        console_password='fixture-password',
        console_namespace='test-console',
        console_eks={'name': 'test-eks', 'arn': 'arn:aws:eks:us-east-1:123456789012:cluster/test-eks'},
        console_eks_subnets=[state['subnet'], {'SubnetId': 'subnet-456', 'AvailabilityZone': 'us-east-1b'}],
        console_subnet=state['subnet'],
        console_config={'ami': {'ImageId': 'ami-123', 'RootDeviceName': '/dev/xvda'}, 'password': 'fixture-password',
                        'security_group': {'GroupId': GROUP}, 'key_name': 'test-key'},
        console_role_profile={'Arn': 'arn:aws:iam::123456789012:instance-profile/test-profile'},
        api_credentials={'accessKey': 'fixture', 'secretKey': 'fixture-secret'},
    )
    return state


def efs_plan(state, *, source='existing'):
    plan = {'source': source, 'name': state['name'], 'region': state['home']['region'],
            'vpc': state['vpc']['VpcId'], 'account': state['account'],
            'subnets': [{'zone': subnet['AvailabilityZone'], 'id': subnet['SubnetId']}
                        for subnet in state['console_eks_subnets']]}
    if source == 'existing':
        plan.update(fileSystemId=FS, accessPointId=POINT)
    else:
        plan['securityGroup'] = GROUP
    return plan


class ConsoleStorageTests(unittest.TestCase):
    def test_wizard_defaults_to_ebs_without_looking_up_efs(self):
        state = deployment()
        with tempfile.TemporaryDirectory() as temp:
            wizard = AWSWizard(Path(temp) / 'deployment', None)
            wizard.state = state
            with patch.object(wizard, 'option', return_value='ebs') as option:
                wizard.console_storage()
            self.assertEqual(option.call_args.args[2], 'ebs')
            self.assertNotIn('console_efs', wizard.state)

    def test_ec2_bundle_efs_mount_and_receipt(self):
        state = deployment()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            generate_console(root, state)
            devices = json.loads((root / 'console-devices.json').read_text())
            self.assertIn('/dev/sdf', {device['DeviceName'] for device in devices})
            self.assertNotIn('SPRING_DATASOURCE_URL=', (root / 'runtime.env').read_text())
            state['console_efs'] = efs_plan(state)
            generate_console(root, state)
            devices = json.loads((root / 'console-devices.json').read_text())
            self.assertEqual([device['DeviceName'] for device in devices], ['/dev/xvda'])
            self.assertIn('journal_mode=delete', (root / 'runtime.env').read_text())
            self.assertIn('amazon-efs-utils', (root / 'install-console.sh').read_text())
            self.assertIn('tls,accesspoint=', (root / 'install-console.sh').read_text())
            self.assertIn(console_efs.RECEIPT, (root / 'deploy-console-ec2.sh').read_text())
            for script in root.glob('*.sh'):
                subprocess.run(['bash', '-n', str(script)], check=True)
            launch = {'InstanceId': 'i-0123456789abcdef0', 'PrivateIp': '10.0.0.10', 'DataVolumeId': None}
            for file in ('console-launch.json', 'console-installed.json'):
                (root / file).write_text(json.dumps(launch))
            with self.assertRaisesRegex(SetupError, 'installation record'):
                has_console_install_receipt(root, False)
            with patch.object(console_efs, 'cli', return_value=self.aws(state['console_efs'])):
                console_efs.prepare(root / console_efs.PLAN)
            self.assertTrue(has_console_install_receipt(root, False))

    @unittest.skipUnless(shutil.which('helm'), 'Helm is required to render the chart')
    def test_eks_efs_retains_single_writer_and_all_selected_zones(self):
        state = deployment()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for source in ('default', 'existing', 'create'):
                with self.subTest(source=source):
                    if source != 'default':
                        state['console_efs'] = efs_plan(state, source=source)
                    generate_eks_console(root, state)
                    chart = subprocess.check_output(
                        ['helm', 'template', 'automq-console', './console-chart', '--values', 'console-values.json'],
                        cwd=root, text=True)
                    docs = {doc['kind']: doc for doc in yaml.safe_load_all(chart) if doc}
                    sts = docs['StatefulSet']['spec']
                    self.assertEqual(sts['replicas'], 1)
                    pod = sts['template']['spec']
                    zones = pod['affinity']['nodeAffinity']['requiredDuringSchedulingIgnoredDuringExecution']
                    self.assertEqual(zones['nodeSelectorTerms'][0]['matchExpressions'][0]['values'],
                                     ['us-east-1a', 'us-east-1b'])
                    env = {value['name']: value.get('value') for value in pod['containers'][0]['env']}
                    pvc = docs['PersistentVolumeClaim']['spec']
                    installer = root / 'install-console-eks.sh'
                    subprocess.run(['bash', '-n', str(installer)], check=True)
                    if source == 'default':
                        self.assertEqual(pvc['accessModes'], ['ReadWriteOnce'])
                        self.assertNotIn('SPRING_DATASOURCE_URL', env)
                        self.assertIn('ebs.csi.aws.com', installer.read_text())
                        continue
                    self.assertEqual(pvc['storageClassName'], '')
                    self.assertEqual(pvc['accessModes'], ['ReadWriteMany'])
                    volume = efs_volume_name(state['console_namespace'], state['name'])
                    self.assertEqual(pvc['volumeName'], volume)
                    self.assertIn('sqlite:/data/.cmp/data/sqlite.db?journal_mode=delete', env['SPRING_DATASOURCE_URL'])
                    self.assertIn('efs.csi.aws.com', installer.read_text())
                    self.assertIn('console-eks.pending.uid', installer.read_text())
                    pv = console_efs.persistent_volume(volume, state['console_namespace'], FS, POINT)
                    self.assertEqual(pv['spec']['csi']['volumeHandle'], f'{FS}::{POINT}')
                    self.assertEqual(pv['spec']['claimRef']['namespace'], state['console_namespace'])
                    self.assertEqual(pv['spec']['persistentVolumeReclaimPolicy'], 'Retain')

    def test_eks_mount_timeout_resumes_the_same_statefulset(self):
        state = deployment()
        state['console_efs'] = efs_plan(state)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            generate_eks_console(root, state)
            tools = root / 'bin'
            tools.mkdir()
            uid = '00000000-1234-4321-5432-123456789012'

            def tool(name, commands):
                path = tools / name
                path.write_text('#!/bin/bash\nset -euo pipefail\n' + commands + '\n')
                path.chmod(0o700)

            tool('aws', f'''case " $* " in
              *" describe-cluster "*) echo '{state['console_eks']['arn']}' ;;
            esac''')
            tool('python3', 'touch console-efs-pv.json')
            tool('kubectl', f'''case " $* " in
              *" rollout "*) test -f mount-ready ;;
              *"jsonpath="*) printf %s {uid} ;;
            esac''')
            tool('helm', '''case " $* " in
              *" install "*) test ! -e helm-installed; touch helm-installed ;;
            esac''')
            env = {**os.environ, 'PATH': f'{tools}:{os.environ["PATH"]}'}
            command = ['bash', 'install-console-eks.sh']
            first = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True)
            self.assertNotEqual(first.returncode, 0)
            self.assertIn('rollout did not finish', first.stderr)
            self.assertEqual((root / 'console-eks.pending.uid').read_text(), uid)
            self.assertFalse((root / 'console-eks.uid').exists())
            (root / 'mount-ready').touch()
            subprocess.run(command, cwd=root, env=env, capture_output=True, check=True)
            self.assertEqual((root / 'console-eks.uid').read_text(), uid)

    def aws(self, plan, *, zones=None, point_fs=FS, one_zone=False):
        mounts = zones if zones is not None else ['us-east-1a', 'us-east-1b']
        info = {'FileSystemId': FS, 'OwnerId': plan['account'], 'Encrypted': True, 'LifeCycleState': 'available'}
        if one_zone:
            info['AvailabilityZoneName'] = 'us-east-1a'
        point = {'FileSystemId': point_fs, 'AccessPointId': POINT, 'LifeCycleState': 'available',
                 'RootDirectory': {'Path': '/console'}, 'PosixUser': {'Uid': 1000, 'Gid': 1000}}
        results = {
            ('sts', 'get-caller-identity'): {'Account': plan['account']},
            ('efs', 'describe-file-systems'): {'FileSystems': [info]},
            ('efs', 'describe-access-points'): {'AccessPoints': [point]},
            ('efs', 'describe-mount-targets'): {
                'MountTargets': [{'VpcId': plan['vpc'], 'AvailabilityZoneName': az, 'LifeCycleState': 'available'}
                                 for az in mounts]},
        }
        return lambda service, operation, *args: results[service, operation]

    def test_validate_existing_mount_targets_access_point_and_regional_storage(self):
        plan = efs_plan(deployment())
        console_efs.check_existing(plan, self.aws(plan))
        for options, error in (
                ({'zones': ['us-east-1a']}, 'Missing: us-east-1b'),
                ({'point_fs': 'fs-ffff0000'}, 'different file system'),
                ({'one_zone': True}, 'Regional EFS')):
            with self.subTest(options=options), self.assertRaisesRegex(console_efs.EFSError, error):
                console_efs.check_existing(plan, self.aws(plan, **options))

    def test_create_can_resume_existing_mount_targets_and_access_point(self):
        plan = efs_plan(deployment(), source='create')
        target_group = 'sg-abcdef01234567890'
        groups = [{'GroupId': target_group, 'VpcId': plan['vpc'], 'Tags': console_efs.tags(plan)}]
        targets = []
        filesystem, access_point = {}, {}
        count = {'mounts': 0}

        def aws(service, operation, *args, acceptable=(), timeout=None):
            if operation == 'describe-security-groups':
                return {'SecurityGroups': groups}
            if operation in ('create-security-group', 'authorize-security-group-ingress'):
                return {}
            if operation == 'create-file-system':
                if filesystem:
                    self.assertIn('FileSystemAlreadyExists', acceptable)
                    return {}
                filesystem.update(FileSystemId=FS, OwnerId=plan['account'], Encrypted=True, LifeCycleState='available',
                                  CreationToken=args[1], Tags=console_efs.tags(plan))
                return filesystem
            if operation == 'describe-file-systems':
                return {'FileSystems': [filesystem]}
            if operation == 'describe-mount-targets':
                return {'MountTargets': targets}
            if operation == 'create-mount-target':
                subnet = next(subnet for subnet in plan['subnets'] if subnet['id'] == args[3])
                targets.append({'AvailabilityZoneName': subnet['zone'], 'SubnetId': subnet['id'],
                                'VpcId': plan['vpc'], 'MountTargetId': 'fsmt-' + subnet['id'],
                                'LifeCycleState': 'available'})
                count['mounts'] += 1
                return {}
            if operation == 'describe-mount-target-security-groups':
                return {'SecurityGroups': [target_group]}
            if operation == 'create-access-point':
                if access_point:
                    self.assertIn('AccessPointAlreadyExists', acceptable)
                    return {}
                access_point.update(FileSystemId=FS, AccessPointId=POINT, ClientToken=args[3],
                                    LifeCycleState='available', Tags=console_efs.tags(plan),
                                    RootDirectory=json.loads(args[7]), PosixUser={'Uid': 1000, 'Gid': 1000})
                return access_point
            if operation == 'describe-access-points':
                return {'AccessPoints': [access_point]}
            self.fail(f'Unexpected {service} {operation}')

        digest = 'f' * 64
        for _ in range(2):
            self.assertEqual(console_efs.create(plan, aws, digest, GROUP), (FS, POINT))
        self.assertEqual(count['mounts'], 2)
