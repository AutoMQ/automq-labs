"""Synthetic propagation tests. All AWS reads and writes are fixtures."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from console import PREPARE_CONSOLE_GROUP, write_console_group_preparation
from core import Back
from deployment_preparation import PreparationError, instance_profile_ready, prepare_workload_identity
from setup import UI, Wizard
from software_deployment import software_plan, workload_preparation_plan
from test_software_deployment import software_fixture
from test_endpoints import FakeAWS, gateway
from test_readiness_wait import FakeClock
from templates import console_efs


class PropagationTests(unittest.TestCase):
    def test_profile_propagation_bounded_and_never_repeats_binding(self):
        role = {'name': 'fixture', 'arn': 'arn:fixture', 'tags': [],
                'instanceProfile': {'name': 'profile', 'arn': 'profile-arn'}}
        for case in ('delayed', 'timeout', 'conflict', 'cancel'):
            with self.subTest(case=case):
                clock = FakeClock()
                calls = []
                def call(service, operation, *args, **kwargs):
                    calls.append((operation, kwargs))
                    if operation == 'add-role-to-instance-profile':
                        return {}
                    self.assertEqual(operation, 'get-instance-profile')
                    roles = []
                    if len(calls) > 2 and case == 'conflict':
                        roles = [{'Arn': 'conflicting'}]
                    elif case == 'delayed' and clock.now >= 24:
                        roles = [{'Arn': role['arn']}]
                    return {'InstanceProfile': {'Arn': 'profile-arn', 'Tags': [], 'Roles': roles}}
                sleeper = Mock(side_effect=KeyboardInterrupt()) if case == 'cancel' else clock.sleep
                with patch('readiness_wait.time.monotonic', clock.clock), patch('readiness_wait.time.sleep', sleeper):
                    if case == 'delayed':
                        instance_profile_ready(call, role)
                        self.assertEqual(clock.now, 24)
                    else:
                        expected = KeyboardInterrupt if case == 'cancel' else PreparationError
                        with self.assertRaises(expected):
                            instance_profile_ready(call, role)
                self.assertEqual([op for op, _ in calls].count('add-role-to-instance-profile'), 1)
                self.assertTrue(all(kw['timeout'] <= 15 for op, kw in calls[2:] if op == 'get-instance-profile'))
                if case == 'timeout':
                    self.assertEqual(clock.now, 90)
                if case == 'conflict':
                    self.assertEqual(len(calls), 3)

    def test_pod_association_visibility_preserves_reviewed_id_and_one_creation(self):
        for case in ('delayed', 'timeout', 'conflict', 'cancel'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                clock = FakeClock()
                state = software_fixture()
                state.update(software_identity_reviewed=True, software_create_role=False,
                             software_role='arn:aws:iam::123456789012:role/existing-fixture')
                plan = software_plan(state)
                reviewed = workload_preparation_plan(plan)
                role = reviewed['roles'][0]
                binding = role['binding']
                self.assertEqual(binding['method'], 'pod')
                association = {
                    'clusterName': binding['cluster']['name'], 'namespace': binding['namespace'],
                    'serviceAccount': binding['serviceAccount'], 'roleArn': role['arn'],
                    'associationId': 'a-fixture',
                }
                calls = []
                created = False
                def aws(region, service, operation, *args, **kwargs):
                    nonlocal created
                    calls.append((operation, kwargs))
                    if operation == 'get-role':
                        return {'Role': {'Arn': role['arn']}}
                    if operation == 'create-pod-identity-association':
                        created = True
                        return {'association': association}
                    if operation == 'list-pod-identity-associations':
                        visible = created and ((case == 'delayed' and clock.now >= 40) or case == 'conflict')
                        row = dict(association, associationId='a-other') if case == 'conflict' else association
                        return {'associations': [row] if visible else []}
                    if operation == 'describe-pod-identity-association':
                        return {'association': dict(association, associationId='a-other') if case == 'conflict' else association}
                    self.fail(operation)
                sleeper = Mock(side_effect=KeyboardInterrupt()) if case == 'cancel' else clock.sleep
                with patch('deployment_preparation.verify_preparation_account'), \
                     patch('deployment_preparation.verify_cluster', return_value={}), \
                     patch('deployment_preparation.aws', side_effect=aws), \
                     patch('readiness_wait.time.monotonic', clock.clock), patch('readiness_wait.time.sleep', sleeper):
                    if case == 'delayed':
                        prepare_workload_identity(reviewed, Path(tmp))
                        self.assertEqual(clock.now, 40)
                    else:
                        with self.assertRaises(KeyboardInterrupt if case == 'cancel' else PreparationError):
                            prepare_workload_identity(reviewed, Path(tmp))
                self.assertEqual([op for op, _ in calls].count('create-pod-identity-association'), 1)
                if case == 'timeout':
                    self.assertEqual(clock.now, 90)
                if case == 'conflict':
                    self.assertEqual(clock.now, 0)

    def test_standalone_security_group_wait_observes_without_replaying_writes(self):
        for case in ('delayed', 'timeout', 'conflict', 'cancel', 'rules-timeout', 'rules-conflict', 'rules-cancel'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                group = {'GroupName': 'fixture', 'VpcId': 'vpc-fixture', 'SourceCidr': '10.0.0.0/24'}
                write_console_group_preparation(root, 'us-east-1', '123456789012', group, 'fixture')
                shell = (root / PREPARE_CONSOLE_GROUP).read_text()
                line, body = shell.split("<<'PY'\n", 1)
                argv = shlex.split(line.splitlines()[-1])[2:]
                tagged = json.loads(argv[6])[0]['Tags']
                program = body.rsplit('\nPY\n', 1)[0]
                clock = FakeClock()
                calls = []
                def aws(command, **kwargs):
                    action = command[2]
                    calls.append((action, kwargs))
                    if action == 'get-caller-identity':
                        output = {'Account': '123456789012'}
                    elif action == 'describe-security-groups':
                        rules = [{'IpProtocol': 'tcp', 'FromPort': port, 'ToPort': port,
                                  'IpRanges': [{'CidrIp': group['SourceCidr']}]} for port in (22, 8080)]
                        row = {'GroupName': group['GroupName'], 'VpcId': group['VpcId'],
                               'GroupId': 'sg-fixture'.replace('fixture', 'abc123'), 'Tags': tagged,
                               'IpPermissions': rules if clock.now >= 40 and case != 'rules-timeout' else []}
                        if (case == 'conflict' and clock.now >= 20) or (case == 'rules-conflict' and clock.now >= 22):
                            row['IpPermissions'] = [{'IpProtocol': 'udp'}]
                        output = {'SecurityGroups': [row] if case != 'timeout' and clock.now >= 20 else []}
                    elif action in ('create-security-group', 'authorize-security-group-ingress'):
                        output = {}
                    else:
                        self.fail(action)
                    return subprocess.CompletedProcess(command, 0, json.dumps(output), '')
                def sleeper(seconds):
                    if case == 'cancel' or (case == 'rules-cancel' and clock.now >= 20):
                        raise KeyboardInterrupt()
                    clock.sleep(seconds)
                with patch('sys.argv', ['-'] + argv), patch('subprocess.run', side_effect=aws), \
                     patch('readiness_wait.time.monotonic', clock.clock), patch('readiness_wait.time.sleep', sleeper), \
                     redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()):
                    if case == 'delayed':
                        exec(compile(program, 'fixture-generated', 'exec'), {'__name__': '__main__'})
                        self.assertEqual(clock.now, 40)
                        self.assertEqual(out.getvalue().strip(), 'sg-abc123')
                    else:
                        with self.assertRaises(KeyboardInterrupt if case in ('cancel', 'rules-cancel') else SystemExit):
                            exec(compile(program, 'fixture-generated', 'exec'), {'__name__': '__main__'})
                self.assertEqual([x for x, _ in calls].count('create-security-group'), 1)
                self.assertEqual([x for x, _ in calls].count('authorize-security-group-ingress'), 2 if case == 'delayed' or case.startswith('rules-') else 0)
                self.assertTrue(all(kwargs['timeout'] <= 15 for action, kwargs in calls
                                    if action == 'describe-security-groups' and 'timeout' in kwargs))
                if case == 'timeout':
                    self.assertEqual(clock.now, 60)
                if case == 'rules-timeout':
                    self.assertEqual(clock.now, 80)
                if case == 'rules-conflict':
                    self.assertEqual(clock.now, 22)
                if case == 'rules-cancel':
                    self.assertEqual(clock.now, 20)

    def test_s3_route_propagation_delayed_timeout_and_cancel_preserve_one_repair(self):
        for case in ('delayed', 'timeout', 'terminal', 'cancel'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                clock = FakeClock()
                def sleeper(seconds):
                    if case == 'cancel':
                        raise KeyboardInterrupt()
                    clock.sleep(seconds)
                    if case == 'delayed' and clock.now >= 24:
                        aws.endpoints[0]['RouteTableIds'] = ['rtb-main']
                        aws.tables[0]['Routes'] = [
                            {'DestinationPrefixListId': 'pl-s3', 'GatewayId': 'vpce-test', 'State': 'active'}]
                ec2 = gateway(VpcEndpointId='vpce-ec2', VpcEndpointType='Interface', ServiceName='com.amazonaws.us-east-1.ec2',
                              PrivateDnsEnabled=True, SubnetIds=['subnet-b'], Groups=[{'GroupId': 'sg-ec2'}])
                timeouts = []
                class TrackingAWS(FakeAWS):
                    def read(self, service, operation, *args, timeout=None):
                        if timeout is not None:
                            timeouts.append(timeout)
                        return super().read(service, operation, *args, timeout=timeout)
                aws = TrackingAWS([gateway(RouteTableIds=[]), ec2])
                answers = iter(['local', 'yes' if case == 'delayed' else 'b'])
                ui = UI(lambda _: next(answers), lambda _: None)
                ui.preparation_target = {'account': '123456789012', 'region': 'us-east-1'}
                wizard = Wizard(Path(tmp) / 'out', ui)
                wizard.aws = aws
                wizard.state.update(home={'region': aws.region}, name='test', vpc={'VpcId': 'vpc-test'}, deploy_type='IAAS')
                def execute(*args):
                    if case == 'terminal':
                        aws.endpoints[0]['State'] = 'failed'
                    return True
                with patch.object(ui, 'run_preparation_here', side_effect=execute) as repair, \
                     patch('readiness_wait.time.monotonic', clock.clock), patch('readiness_wait.time.sleep', sleeper):
                    if case == 'delayed':
                        wizard.check_service_access(['subnet-b'])
                        self.assertEqual(wizard.state['service_access']['verification'], 'configuration-checked')
                    else:
                        with self.assertRaises(KeyboardInterrupt if case == 'cancel' else Back):
                            wizard.check_service_access(['subnet-b'])
                repair.assert_called_once()
                self.assertTrue(timeouts)
                self.assertTrue(all(0 < value <= 15 for value in timeouts))
                self.assertEqual(clock.now, {'delayed': 24, 'timeout': 90, 'terminal': 0, 'cancel': 0}[case])

    def test_efs_same_readiness_observations_are_bounded(self):
        for case in ('delayed', 'timeout', 'failure', 'cancel'):
            with self.subTest(case=case):
                clock = FakeClock()
                def call(service, action, *args, **kwargs):
                    self.assertLessEqual(kwargs['timeout'], 30)
                    if case == 'failure':
                        raise console_efs.EFSError('fixture mismatch')
                    return 'ready' if case == 'delayed' and clock.now >= 60 else None
                reader = lambda read: read('efs', 'describe-file-systems', '--file-system-id', 'fixture')
                sleeper = Mock(side_effect=KeyboardInterrupt()) if case == 'cancel' else clock.sleep
                with patch('readiness_wait.time.monotonic', clock.clock), patch('readiness_wait.time.sleep', sleeper):
                    if case == 'delayed':
                        self.assertEqual(console_efs.wait_for(call, reader, 'timeout'), 'ready')
                    else:
                        with self.assertRaises(KeyboardInterrupt if case == 'cancel' else console_efs.EFSError):
                            console_efs.wait_for(call, reader, 'timeout')
                self.assertEqual(clock.now, {'delayed': 60, 'timeout': 480, 'failure': 0, 'cancel': 0}[case])

    def test_efs_export_standalone_helper_without_wizard_import_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'console-efs.py'
            path.write_text(console_efs.standalone_source())
            result = subprocess.run([sys.executable, '-I', str(path), '--help'], cwd=tmp,
                                    text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('--client-security-group', result.stdout)
