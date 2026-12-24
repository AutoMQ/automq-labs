"""Configuration has no cloud writer. Exercise the real delivery and journal interfaces."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from unittest.mock import Mock, patch

from flows import AWSWizard
from i18n import use_language
from test_configuration_modes import ManualJourneyUI, unexpected
from test_native_delivery import journey
from test_resource_strategy import Answers
from test_native_terraform_foundation import state


class DeferredGroups(unittest.TestCase):
    def test_localized_group_rules_keep_sources_and_port_purposes(self):
        for lang in ('en', 'zh-CN'):
            with self.subTest(lang=lang), TemporaryDirectory() as tmp, use_language(lang):
                ui = ManualJourneyUI('IAAS', 'new')
                wizard = AWSWizard(Path(tmp) / 'output', ui)
                wizard.state = dict(state(), console_mode='new', console_deploy='IAAS', deploy_type='IAAS',
                                    data_bucket='fixture-data', dns_mode='private', wal='FSWAL',
                                    configuration_mode='manual')
                wizard.delivery = unexpected
                with patch.object(ui, 'choose', side_effect=KeyboardInterrupt):
                    for method in (wizard.cluster_sg, wizard.fs_sg):
                        with self.assertRaises(KeyboardInterrupt):
                            method()
                text = '\n'.join(ui.messages)
                self.assertLess(text.index('10.0.10.0/24'), text.index('TCP 9102 · SASL_PLAINTEXT'))
                self.assertLess(text.index('10.0.0.0/16'), text.index('TCP 9102 · ' + (
                    'Broker 内部通信' if lang == 'zh-CN' else 'Internal broker communication')))
                self.assertIn('TCP 2049 · ' + ('Kafka 访问 WAL 文件系统' if lang == 'zh-CN'
                                               else 'AutoMQ to file system'), text)

    def test_selection_only_records_intent(self):
        for manual in (True, False):
            with self.subTest(manual=manual), TemporaryDirectory() as tmp:
                w = object.__new__(AWSWizard)
                w.directory = Path(tmp)
                w.state = dict(state(), console_mode='new', console_deploy='IAAS', deploy_type='IAAS',
                               data_bucket='fixture-data', dns_mode='private', wal='FSWAL')
                w.delivery = unexpected
                w.ui = ManualJourneyUI('IAAS', 'new')
                w.ui.selections['Security group preparation'] = 'terraform'
                w.manual_enabled = lambda _: manual
                w.aws = Mock()
                with patch('subprocess.Popen', side_effect=unexpected), patch('native_terraform_lifecycle.lifecycle', side_effect=unexpected):
                    w.cluster_sg()
                    w.fs_sg()
                    w.cluster_sg()
                self.assertEqual(set(w.state['terraform_groups']), {'cluster-sg', 'fs-sg'})
                self.assertFalse(w.state.get('cluster_security_groups'))
                self.assertNotIn('securityGroups', w.state['filesystem'])
                self.assertEqual(w.aws.mock_calls, [])
                self.assertEqual(list(w.directory.iterdir()), [])

    def test_offline_delivery(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / 'delivery'
            ui = ManualJourneyUI('IAAS', 'new')
            ui.selections.update({'Security group preparation': 'terraform', 'Data Bucket': 'terraform'})
            with patch('subprocess.Popen', side_effect=unexpected):
                self.assertEqual(journey(folder, 'IAAS', 'new', ui)[0], 0)
            root = folder / 'terraform'
            self.assertTrue((root / 'cluster-sg/main.tf.json').is_file())
            self.assertFalse(list(root.rglob('*.tfstate')))
            self.assertFalse(list(root.rglob('*.tfplan')))
            self.assertTrue((root / 'data/main.tf.json').is_file())
            self.assertNotIn('CreateSecurityGroup', (folder / 'iam/console-permissions.json').read_text())
            self.assertIn('group_id', (root / 'README.md').read_text())
            template = json.loads((root / 'kafka/inputs.example.json').read_text())
            self.assertIsNone(template['prepared_compute_specs']['security_groups'])
            from native_terraform_delivery import load
            from native_terraform_lifecycle import NativeError
            # A stale rule file must not pass as a reviewed dependency.
            load(root)
            with (root / 'cluster-sg/ordinary.auto.tfvars.json').open('a') as stream:
                stream.write(' ')
            with self.assertRaises((ValueError, NativeError)):
                load(root)


class GroupsUI(Answers):
    def __init__(self, choices, *, strategy='reuse', managed=False):
        default = 'existing' if strategy == 'reuse' else 'terraform'
        edits = []
        for node, mode in zip(('cluster_sg', 'fs_sg'), choices):
            if mode != default:
                edits.extend((node, mode))
        if managed:
            edits.extend(('cluster_identity', 'terraform', 'console_identity', 'terraform',
                          'console_sg', 'create'))
        super().__init__(mode=strategy, edits=edits)
        self.selections.update({'How many availability zones should the Kafka cluster run in?': '3',
                                'WAL storage': 'FSWAL', 'File system': 'ONTAP_V2'})

    def prompt(self, title, *args, **kwargs):
        if title == 'Peak Kafka write rate in MiB/s':
            return '10'
        for i in (2, 3):
            if title.startswith(f'Subnet {i} '):
                return {'ID': 'subnet-' + str(i).zfill(17), 'availability zone name': 'us-east-1' + 'abc'[i - 1],
                        'availability zone ID': f'use1-az{i}', 'IPv4 CIDR': f'10.20.{i}.0/24',
                        'available IPv4 address count': '200'}[title[9:]]
        return super().prompt(title, *args, **kwargs)


class MixedGroups(unittest.TestCase):
    def test_mixed_and_reused_groups(self):
        from itertools import product
        cases = product(('create', 'reuse'), product(['existing', 'terraform'], repeat=2))
        for strategy, modes in cases:
            with self.subTest(strategy=strategy, modes=modes), TemporaryDirectory() as tmp:
                folder = Path(tmp) / 'out'
                ui = GroupsUI(modes, strategy=strategy)
                self.assertEqual(journey(folder, 'IAAS', 'new', ui)[0], 0)
                self.assertFalse(ui.edits)
                self.assertEqual(ui.saved, 1 + modes.count('existing' if strategy == 'create' else 'terraform'))
                root = folder / 'terraform'
                resource = json.loads((root / 'kafka/main.tf.json').read_text())['resource']['automq_kafka_instance']['kafka']
                self.assertEqual(resource['features']['wal_mode'], 'FSWAL')
                self.assertEqual([n['zone'] for n in resource['compute_specs']['networks']],
                                 ['us-east-1a', 'us-east-1b', 'us-east-1c'])
                variables = json.loads((root / 'kafka/inputs.example.json').read_text())
                for mode, purpose, field in zip(modes, ['cluster-sg','fs-sg'], ['prepared_compute_specs','prepared_filesystem']):
                    self.assertEqual((root / purpose).exists(), mode == 'terraform')
                    self.assertEqual(variables[field]['security_groups'],
                                     None if mode == 'terraform' else ['sg-0123456789abcdef0'])

    def test_deploy_confirm_retry_bind_and_uninstall(self):
        self.exercise_lifecycle(False)

    def test_runtime_iam_after_groups_and_before_console(self):
        self.exercise_lifecycle(True)

    def exercise_lifecycle(self, managed):
        from test_ec2_access import iam_fixture, read
        from contextlib import redirect_stdout
        from io import StringIO
        from setup import main
        from native_terraform_ec2_console import ADDRESSES
        from native_terraform_lifecycle import lifecycle
        from native_terraform_bundle import bundle_lifecycle, _status
        from test_native_terraform_ec2_console import plan, private
        from test_native_terraform_lifecycle import FakeTerraform
        ids = {'cluster-sg': 'sg-01234567', 'fs-sg': 'sg-89abcdef'}
        with TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
            folder = Path(tmp).resolve() / 'out'
            choices = GroupsUI(['terraform'] * 2, managed=managed)
            from native_terraform_delivery import prepare
            def old_layout(wizard, version):
                wizard.state.pop('retain_console_volume', None)
                return prepare(wizard, version)
            with patch('native_terraform_delivery.prepare', old_layout):
                self.assertEqual(journey(folder, 'IAAS', 'new', choices)[0], 0)
            root = folder / 'terraform'
            # This fixture exercises the earlier six-stage group lifecycle. The
            # current console-init plan has separate seven-stage coverage.
            from hashlib import sha256
            if managed:
                from test_ec2_access import legacy_iam
                legacy_iam(root)
            contract = root / 'delivery.json'
            previous = read(contract)
            del previous['console_init_sha256'], previous['removal_sha256']
            (folder / 'state/records/TERRAFORM-REMOVAL.md').unlink()
            contract.write_text(json.dumps(previous))
            (folder / 'state/records/delivery.sha256').write_text(sha256(contract.read_bytes()).hexdigest())
            refs = {}
            self.assertFalse((folder / 'state/records/console.inputs.json').exists())
            for child in ('console', 'kafka', *ids, *(['runtime-iam'] if managed else [])):
                private(root / child / '.terraform.lock.hcl', b'fixture')
            applied, groups = [], {}

            def invoke(ui, directory, action, variables, **kwargs):
                name = directory.name
                targets = (ADDRESSES if name == 'console' else ('aws_security_group.group',) if name in ids
                           else ('automq_kafka_instance.kafka',))
                if managed:
                    targets = read(directory / 'manifest.json')['owned_resource']
                    if isinstance(targets, str):
                        targets = [targets]
                    if name == 'runtime-iam':
                        self.assertEqual(read(variables), dict(refs, cluster_group_id=ids['cluster-sg']))
                fake = FakeTerraform(directory, targets[0])

                def execute(args, timeout):
                    if args[0] == 'show':
                        op = Path(args[-1]).read_text()
                        if name == 'runtime-iam':
                            return json.dumps(iam_fixture(directory, read(variables), op)[0]).encode()
                        return plan(op, tuple(targets))
                    if args[:2] == ['state', 'list']:
                        return '\n'.join(targets).encode() if action == 'deploy' else b''
                    response = fake(args, timeout)
                    if args[0] != 'apply':
                        return response
                    applied.append((name, action))
                    if name == 'runtime-iam' and action == 'deploy':
                        state = iam_fixture(directory, read(variables), 'create')[1]
                        private(directory / 'terraform.tfstate', json.dumps(state).encode())
                    if name == 'kafka':
                        payload = json.loads(variables.read_text())
                        self.assertEqual(payload['prepared_compute_specs']['security_groups'], [ids['cluster-sg']])
                        self.assertEqual(payload['prepared_filesystem']['security_groups'], [ids['fs-sg']])
                    if name in ids and action == 'deploy':
                        item = json.loads((directory / 'ordinary.auto.tfvars.json').read_text())['ordinary']
                        attrs = dict(id=ids[name], owner_id=item['account'], vpc_id=item['vpc'],
                                     name=item['name'], tags={'automq-purpose': name})
                        resource = dict(type='aws_security_group', name='group', mode='managed',
                                        instances=[dict(attributes=attrs)])
                        value = dict(version=4, outputs=dict(group_id=dict(type='string', value=ids[name])),
                                     resources=[resource])
                        private(directory / 'terraform.tfstate', json.dumps(value).encode())
                        groups[ids[name]] = dict(GroupId=ids[name], VpcId=item['vpc'], IpPermissions=[
                            dict(IpProtocol='tcp', FromPort=r['from_port'], ToPort=r['to_port'],
                                 IpRanges=[dict(CidrIp=r['cidr_blocks'][0])]) for r in item['rules']])
                    return response
                return lifecycle(ui, directory, action, variables, runner=execute,
                                 dependency_check=lambda _: ('metadata_matches', {}), **kwargs)

            def inventory(service, op, flag, identifier, **options):
                if service == 'iam':
                    self.assertEqual((op, flag), ('get-instance-profile', '--instance-profile-name'))
                    self.assertLessEqual(options['timeout'], 15)
                    specs = read(root / 'runtime-iam/ordinary.auto.tfvars.json')['ordinary']['roles']
                    part = next(k for k, spec in specs.items() if spec['name'] == identifier)
                    spec = specs[part]
                    return dict(InstanceProfile=dict(Arn=spec['profile'], InstanceProfileId='profile-' + part,
                                                     Roles=[dict(Arn=spec['arn'], RoleId='role-' + part)]))
                self.assertEqual((service, op, flag), ('ec2', 'describe-security-groups', '--group-ids'))
                return {'SecurityGroups': [groups[identifier]]}

            def outputs(args, timeout):
                self.assertEqual(args, ['output', '-json'])
                return json.dumps({k: dict(value=v, sensitive=False) for k, v in dict(
                    instance_id='i-12345678', data_volume_id='vol-12345678', private_ip='10.0.0.8').items()}).encode()

            ui = Mock()
            ui.choose.return_value = ('skip', '')
            cmd = ['--deploy-from', str(folder)]
            with patch('setup.UI', return_value=ui), patch('native_terraform_delivery.prerequisites'), \
                    patch('core.AWS._run', side_effect=unexpected), patch('subprocess.Popen', side_effect=unexpected), \
                    patch('socket.create_connection', side_effect=unexpected), \
                    patch('native_terraform_ec2_bootstrap._runner', return_value=outputs), \
                    patch('final_deployment.wait_for_console_metadata'), patch('verification_flow.ready'), \
                    patch('core.AWS.read', side_effect=inventory), patch('native_terraform_delivery.bundle_lifecycle',
                          side_effect=lambda *a, **kw: bundle_lifecycle(*a, invoke=invoke, **kw)):
                ui.confirm_dialog.return_value = False
                self.assertEqual(main(cmd), 0)
                self.assertFalse(applied)
                ui.confirm_dialog.side_effect = lambda title, *a, **kw: 'saved changes' not in title
                self.assertEqual(main(cmd), 0)
                self.assertEqual(_status(root / 'cluster-sg'), 'planned_create')
                self.assertFalse(applied)
                self.assertFalse((folder / 'iam/console-cluster-sg.json').exists())
                ui.confirm_dialog.side_effect = None
                ui.confirm_dialog.return_value = True
                with patch('core.AWS.read', return_value={'SecurityGroups': []}):
                    self.assertEqual(main(cmd), 1)
                self.assertEqual(applied, [('cluster-sg', 'deploy')])
                self.assertFalse((folder / 'iam/console-cluster-sg.json').exists())
                if managed:
                    ui.confirm_dialog.side_effect = lambda title, message, **kw: 'grant the reviewed' not in message
                    self.assertEqual(main(cmd), 0, ui.explain.call_args_list[-3:])
                    self.assertEqual(applied, [('cluster-sg', 'deploy'), ('fs-sg', 'deploy')])
                    self.assertEqual(_status(root / 'runtime-iam'), 'planned_create')
                    ui.confirm_dialog.side_effect = None
                    with patch('core.AWS.read', side_effect=lambda *a, **kw: dict(InstanceProfile={
                            'Arn':'wrong'}) if a[0] == 'iam' else inventory(*a, **kw)):
                        self.assertEqual(main(cmd), 1)
                    self.assertEqual(_status(root / 'runtime-iam'), 'installed')
                    self.assertEqual(_status(root / 'console'), 'new')
                    from core import AWSReadError
                    from readiness_wait import wait
                    from native_runtime_iam import ready
                    from native_terraform_delivery import load
                    def delayed(*args, **kw):
                        profile = inventory(*args, **kw)
                        if clock[0] == 0:
                            raise AWSReadError('iam', 'get-instance-profile', 'NoSuchEntity')
                        if clock[0] == 2:
                            profile['InstanceProfile']['Roles'] = []
                        return profile

                    def fake_wait(probe, policy):
                        return wait(probe, policy, clock=lambda: clock[0],
                                    sleep=lambda duration: clock.__setitem__(0, clock[0] + duration))

                    clock = [0]
                    with patch('native_runtime_iam.wait', side_effect=fake_wait), patch('core.AWS.read', side_effect=delayed):
                        ready(ui, root, load(root))
                        self.assertEqual(clock[0], 4)
                        clock[0] = 0
                        with patch('core.AWS.read', side_effect=AWSReadError('iam', 'get-instance-profile', 'NoSuchEntity')):
                            with self.assertRaises(ValueError):
                                ready(ui, root, load(root))
                        self.assertEqual(clock[0], 90)
                    self.assertEqual(_status(root / 'console'), 'new')
                self.assertEqual(main(cmd), 0, ui.explain.call_args_list[-3:])
                expected = ['cluster-sg', 'fs-sg', *(['runtime-iam'] if managed else []), 'console', 'kafka']
                self.assertEqual(applied, [(n, 'deploy') for n in expected])
                policy = json.loads((folder / 'iam/console-cluster-sg.json').read_text())
                self.assertEqual(policy['Statement'], [dict(Effect='Allow', Action='ec2:RunInstances',
                    Resource='arn:aws:ec2:us-east-1:123456789012:security-group/' + ids['cluster-sg'])])
                self.assertEqual(main(['--cleanup-from', str(folder)]), 0)
                self.assertEqual(applied[len(expected):], [(n, 'uninstall') for n in reversed(expected)])


class ConfigurationBoundary(unittest.TestCase):
    def test_all_five_paths_no_cloud_writer_or_terraform(self):
        from setup import UI
        from core import AWS, SetupError
        with patch('core.AWS._run', side_effect=unexpected), patch('subprocess.Popen', side_effect=unexpected), \
                patch('deployment_preparation.run', side_effect=unexpected), \
                patch('native_terraform_lifecycle._runner', side_effect=unexpected):
            ui = UI(show=lambda _: None)
            ui.native_delivery = True
            with self.assertRaises(SetupError):
                ui.preparation(Path('blocked.sh'))
            with self.assertRaises(SetupError):
                ui.run_preparation_here(Path('blocked.sh'), {'account': 'fixture'})
            with self.assertRaises(SetupError):
                AWS('us-east-1').read('ec2', 'create-security-group')
            for mode, platform in [('new', 'IAAS'), ('existing', 'IAAS'), ('new', 'K8S'),
                                   ('existing', 'K8S'), ('software', 'K8S')]:
                with self.subTest(mode=mode, platform=platform), TemporaryDirectory() as tmp:
                    folder = Path(tmp) / 'out'
                    self.assertEqual(journey(folder, platform, mode)[0], 0)
                    self.assertFalse((folder / 'terraform/cluster-sg').exists())
                    self.assertFalse((folder / 'terraform/fs-sg').exists())
                    self.assertFalse(list(folder.rglob('terraform.tfstate')))

    def test_old_destroyed_reopens_selection_without_touching_state(self):
        from native_terraform_foundation import (ADDRESS, DIRECTORY, legacy_status, render_security_group,
                                                 reviewed_foundation, bound_foundation)
        from native_terraform_lifecycle import lifecycle
        from test_native_terraform_lifecycle import FakeTerraform, private
        from configuration_checkpoint import ConfigurationCheckpoint
        from resources import sg_rules
        with TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            child = folder / DIRECTORY / 'cluster-sg'
            child.mkdir(mode=0o700, parents=True)
            initial = dict(state(), console_mode='new', console_deploy='IAAS', deploy_type='IAAS',
                           data_bucket='fixture-data', dns_mode='private')
            for name, content in render_security_group(initial, 'cluster-sg', sg_rules(initial)).items():
                private(child / name, content.encode())
            private(child / '.terraform.lock.hcl', b'fixture')
            fake = FakeTerraform(child, ADDRESS)

            def execute(args, timeout):
                result = fake(args, timeout)
                if args[0] == 'apply':
                    value = {'version': 4, 'resources': [], 'outputs': {}}
                    if fake.applied[-1] == 'create':
                        value['outputs']['group_id'] = dict(type='string', value='sg-12345678')
                    private(child / 'terraform.tfstate', json.dumps(value).encode())
                return result

            ui = Mock()
            ui.confirm_dialog.return_value = True
            for op in ('deploy', 'uninstall'):
                self.assertEqual(lifecycle(ui, child, op, runner=execute,
                                           dependency_check=lambda _: ('metadata_matches', {})), 0)
            self.assertEqual(legacy_status(folder, 'cluster-sg'), 'destroyed')
            original = {p: p.read_bytes() for p in child.rglob('*') if p.is_file()}
            w = object.__new__(AWSWizard)
            w.directory, w.delivery = folder, unexpected
            w.nodes = ['data_bucket', 'cluster_sg', 'review']
            w.state = dict(initial, cluster_security_groups=[{'GroupId': 'sg-12345678'}])
            w.snapshots, w.artifact_owners, w.input_drafts = [initial, w.state], {}, {}
            w.ui = ManualJourneyUI('IAAS', 'new')
            w.manual_enabled = lambda _: False
            w.configure_aws = Mock()
            checkpoint = ConfigurationCheckpoint(folder)
            with patch('configuration_checkpoint.STEP_REVISIONS', {}):
                checkpoint.save(w, {}, 2)
            with patch('subprocess.Popen', side_effect=unexpected), patch('core.AWS._run', side_effect=unexpected):
                self.assertEqual(checkpoint.restore(w)[1], 1)
                w.ui.selections['Security group preparation'] = 'terraform'
                w.cluster_sg()
                self.assertFalse(w.state['cluster_security_groups'])
                self.assertIn('cluster-sg', w.state['terraform_groups'])
                self.assertEqual(reviewed_foundation(folder, w.state), [])
                self.assertEqual(bound_foundation(folder, {}, {}), {})
                w.ui.selections['Security group preparation'] = 'existing'
                w.resource = Mock(return_value=[{'GroupId': 'sg-87654321'}])
                w.cluster_sg()
                self.assertNotIn('cluster-sg', w.state['terraform_groups'])
                self.assertEqual(w.state['cluster_security_groups'][0]['GroupId'], 'sg-87654321')
            self.assertEqual(original, {p: p.read_bytes() for p in child.rglob('*') if p.is_file()})
            self.assertEqual(fake.applied, ['create', 'delete'])
