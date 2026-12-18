"""Synthetic controller tests, no cloud, Terraform process or kubeconfig."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import yaml
from native_terraform_lifecycle import _package, lifecycle
from test_native_terraform_lifecycle import FakeTerraform, private
from verification import run, load_run, success
from verification_runners import (ManagedClient, JobRunner, document, job, ec2_files,
                                  validate_config, adapter)

BASE = dict(account='123456789012', region='us-east-1', vpc='vpc-12345678', subnets=['subnet-12345678'],
            platform='eks', mode='existing_console', listeners=['SSL', 'SASL_SSL'],
            context='arn:aws:eks:us-east-1:123456789012:cluster/fake')
IMAGE = 'offline.invalid/client@sha256:' + 'b' * 64
CFG = dict(namespace='test', image=IMAGE, secret='authorized-client')
EC2 = dict(BASE, platform='ec2')
DOC = dict(document_version='1', document_sha256='e' * 64)
MACHINE = dict(DOC, ami='ami-12345678', profile='Approved', group='sg-12345678',
               subnet='subnet-12345678')
INSTANCE = 'i-0123456789abcdef0'
UID = '12345678-1234-1234-1234-123456789abc'


def resolve(cfg, token):
    return dict(run_id=token, cluster_id='kafka-id', endpoints={
        'SSL': 'test.invalid:9122', 'SASL_SSL': 'test.invalid:9112'})


def report(token, **updates):
    rows = {p: dict(status='passed', phase='complete', count=100, cleanup='clean', topic_id='x' * 22)
            for p in BASE['listeners']}
    rows.update(updates)
    return json.dumps(dict(run_id=token, done=True, listeners=rows))


class VerificationTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.client = Mock()
        self.client.submit.side_effect = lambda log, cleanup: log.capture(report(log.data['run_id']))
        self.ui = Mock()

    def execute(self, **kwargs):
        return run(self.ui, self.root, BASE, CFG, resolve, factory=lambda *a: self.client, **kwargs)

    def test_restart_only_cleanup_and_retry_rebinds(self):
        self.client.cleanup.side_effect = [RuntimeError('private-marker'), None, None]
        log = self.execute()
        self.assertFalse(success(log.data))
        self.assertNotIn('private-marker', (log.path / 'report.json').read_text())
        run_id = log.path.name
        with self.assertRaises(ValueError):
            self.execute(previous=run_id)
        with self.assertRaises(ValueError):
            load_run(log.path, dict(BASE, account='222222222222'))
        for _ in range(2):
            self.assertTrue(success(self.execute(cleanup=True, previous=run_id).data))
        self.assertEqual(self.client.cleanup.call_count, 2)
        self.assertEqual(self.client.submit.call_count, 1)
        again = self.execute(previous=run_id)
        self.assertNotEqual(again.path, log.path)
        self.assertTrue(success(again.data))

    def test_interrupted_shutdown_does_not_mark_success_or_issue_second_submit(self):
        self.client.submit.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.execute()
        self.client.cleanup.assert_called_once()
        log = load_run(next((self.root / 'verification-runs').iterdir()), BASE)
        self.assertEqual(log.data['cleanup'], 'incomplete')
        self.assertFalse(success(log.data))
        self.assertEqual(self.client.submit.call_count, 1)

    def test_topic_retry_uses_recorded_ids_before_environment(self):
        events = []
        def submit(log, cleanup):
            events.append(cleanup)
            if not cleanup:
                log.capture(report(log.path.name, SSL=dict(phase='integrity', status='failed', count=0,
                                                           cleanup='incomplete', topic_id='y' * 22)))
            else:
                log.capture(json.dumps(dict(run_id=log.path.name, done=True, listeners={
                    'SSL': dict(phase='cleanup', status='unverified', count=0, topic_id='y' * 22, cleanup='clean')})))
        self.client.submit.side_effect = submit
        self.client.cleanup.side_effect = lambda log: events.append('environment')
        log = self.execute()
        self.assertEqual(events, [None, {'SSL': 'y' * 22}, 'environment'])
        self.assertEqual(log.data['cleanup'], 'clean')
        self.assertFalse(success(log.data))

    def test_malformed_report_never_saved(self):
        self.client.submit.side_effect = lambda log, cleanup: log.capture(report(log.path.name, SSL={
            'phase': 'identity', 'status': 'passed', 'count': 0, 'cleanup': 'not_needed', 'secret': 'marker'}))
        log = self.execute()
        self.assertFalse(success(log.data))
        self.assertNotIn('marker', (log.path / 'report.json').read_text())

    def test_job_yaml_and_foreign_uid(self):
        for invalid in (dict(CFG, image='repo:latest'), dict(CFG, command='other')):
            with self.assertRaises(ValueError):
                validate_config(BASE, invalid)
        obj = yaml.safe_load(yaml.safe_dump(job(CFG, 'test', 'abc')))
        spec = obj['spec']
        self.assertEqual(spec['backoffLimit'], 0)
        self.assertTrue(spec['ttlSecondsAfterFinished'] > spec['activeDeadlineSeconds'])
        pod = spec['template']['spec']
        self.assertFalse(pod['automountServiceAccountToken'])
        self.assertTrue(pod['containers'][0]['volumeMounts'][0]['readOnly'])
        def call(args, timeout, data=None, **kwargs):
            if 'get-caller-identity' in args:
                return {'Account': BASE['account']}
            if 'create' in args:
                return {'metadata': dict(data['metadata'], uid=UID)}
            if 'get' in args:
                return {'metadata': {'uid': 'other'}}
            self.fail('Unexpected operation')
        with patch('verification_runners.context', return_value=(['kubectl'], UID)):
            log = run(self.ui, self.root, BASE, CFG, resolve, factory=lambda *a: JobRunner(*a, call=call))
        self.assertFalse(success(log.data))
        self.assertEqual(log.data['environment'], 'incomplete')

    def test_full_job_owner_confirmed_before_delete(self):
        deleted = []
        def call(args, timeout, data=None, **kwargs):
            if 'get-caller-identity' in args:
                return {'Account': BASE['account']}
            if 'create' in args:
                return {'metadata': dict(data['metadata'], uid=UID)}
            if 'get' in args:
                return None if deleted else {'metadata': {'uid': UID}, 'status': {'succeeded': 1}}
            if 'logs' in args:
                return report(next((self.root / 'verification-runs').iterdir()).name)
            if 'delete' in args:
                deleted.append(data['preconditions']['uid'])
                return {}
            self.fail('Unexpected operation')
        with patch('verification_runners.context', return_value=(['kubectl'], UID)):
            log = run(self.ui, self.root, BASE, CFG, resolve, factory=lambda *a: JobRunner(*a, call=call))
        self.assertTrue(success(log.data))
        self.assertEqual(deleted, [UID])

    def test_ec2_isolated_exact_graph_no_public_access(self):
        root = self.root / ('b' * 32) / 'client'
        root.mkdir(parents=True, mode=0o700)
        for name, text in ec2_files(EC2, MACHINE, root.parent.name).items():
            private(root / name, text.encode())
        addr, _ = _package(root)
        self.assertEqual(addr, 'aws_instance.verifier')
        definition = json.loads((root / 'main.tf.json').read_text())['resource']['aws_instance']['verifier']
        self.assertFalse(definition['associate_public_ip_address'])
        self.assertFalse({'key_name', 'provisioner', 'user_data'} & set(definition))
        fake = FakeTerraform(root, addr)
        private(root / '.terraform.lock.hcl', b'fixture')
        kwargs = dict(runner=fake, dependency_check=lambda d: ('metadata_matches', {}))
        self.assertEqual(lifecycle(self.ui, root, 'deploy', **kwargs), 1)
        self.assertFalse(fake.applied)
        for action in ('deploy', 'uninstall'):
            self.assertEqual(lifecycle(self.ui, root, action, verification_owner=root.parent, **kwargs), 0)
        self.assertEqual(fake.applied, ['create', 'delete'])
        self.assertFalse((self.root / 'terraform.tfstate').exists())

    def test_reuse_dedicated_managed_client_no_terraform(self):
        def call(args, timeout):
            action = args[2]
            if action == 'get-caller-identity':
                return {'Account': BASE['account']}
            if action == 'get-document':
                return dict(DocumentVersion='1', Status='Active', Content=json.dumps(document()))
            if action == 'describe-instances':
                return [dict(id=INSTANCE, vpc=BASE['vpc'], state='running',
                             tags=[{'Key': 'AutoMQVerificationClient', 'Value': 'dedicated'}])]
            if action == 'describe-instance-information':
                return {'InstanceInformationList': [dict(InstanceId=INSTANCE, PingStatus='Online')]}
            if action == 'send-command':
                self.assertIn('--document-hash', args)
                self.assertNotIn('AWS-RunShellScript', args)
                return {'Command': dict(InstanceIds=[INSTANCE], CommandId=UID)}
            if action == 'list-command-invocations':
                return {'CommandInvocations': [dict(CommandId=UID, InstanceId=INSTANCE,
                                                    DocumentName='AutoMQ-VerifyKafka-v1', Status='Success')]}
            if action == 'get-command-invocation':
                return dict(CommandId=UID, InstanceId=INSTANCE, ResponseCode=0,
                            StandardOutputContent=report(next((self.root / 'verification-runs').iterdir()).name))
            self.fail('Unexpected operation')
        with patch('verification_runners.lifecycle') as invoke:
            log = run(self.ui, self.root, EC2, dict(DOC, instance=INSTANCE), resolve,
                      factory=lambda *a: ManagedClient(*a, call=call))
        invoke.assert_not_called()
        self.assertTrue(success(log.data))

    def test_isolated_client_lifecycle_has_no_second_prompt_or_scope_expansion(self):
        from native_terraform_lifecycle import CONTROL
        from verification import Journal
        import verification_runners as adapters
        path = self.root / ('d' * 32)
        path.mkdir(mode=0o700)
        log = Journal(path, {})
        log.update(run_id=path.name, config=MACHINE, root_reserved=True)
        client = ManagedClient(EC2, MACHINE, path, self.ui)
        directory = client.root(log, True)
        spec = json.loads((directory / 'main.tf.json').read_text())['resource']['aws_instance']['verifier']
        private(directory / '.terraform.lock.hcl', b'fixture')
        fake = FakeTerraform(directory, 'aws_instance.verifier')
        def change(args, timeout):
            data = fake(args, timeout)
            if args[0] == 'show':
                plan = json.loads(data)
                body = plan['resource_changes'][0]['change']
                if body['actions'] == ['create']:
                    body['after'] = spec
                else:
                    body['before'] = dict(spec, id=INSTANCE)
                return json.dumps(plan).encode()
            return data
        def invoke(ui, root, operation, **kwargs):
            return lifecycle(ui, root, operation, runner=change,
                             dependency_check=lambda _: ('metadata_matches', {}), **kwargs)
        self.ui.confirm_dialog.side_effect = AssertionError('duplicate prompt')
        with patch.object(adapters, 'lifecycle', side_effect=invoke):
            original = spec['subnet_id']
            spec['subnet_id'] = 'subnet-00000000'
            with self.assertRaises(ValueError):
                client.apply(log, 'deploy')
            self.assertFalse(fake.applied)
            spec['subnet_id'] = original
            client.apply(log, 'deploy')
            log.update(instance='i-00000000')
            with self.assertRaises(ValueError):
                client.apply(log, 'uninstall')
            log.update(instance=INSTANCE)
            client.apply(log, 'uninstall')
        self.assertEqual(fake.applied, ['create', 'delete'])
        self.assertTrue((directory / CONTROL).is_dir())
        self.assertFalse((self.root / 'terraform.tfstate').exists())
