"""End-to-end local delivery with fixture-only providers and no network."""
import base64
from contextlib import redirect_stdout, contextmanager
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from core import SetupError
from native_console_host import pin, published_key, PUBLISH
from native_terraform_bundle import bundle_lifecycle, _status
from native_terraform_delivery import load, inputs_for
from native_terraform_lifecycle import lifecycle, NativeError, validate_plan
import native_runtime_secret as secret
from setup import main
from test_native_delivery import journey, ManualJourneyUI, unexpected, legacy_reader
from test_native_terraform_lifecycle import private, FakeTerraform
from test_ec2_access import read, iam_fixture
import test_local_mtls
from verification_flow import local_runner

KEY = base64.b64encode(b'\0\0\0\x0bssh-ed25519\0\0\0\x20' + b'x' * 32).decode()
LAUNCH = dict(InstanceId='i-12345678', PublicIp='8.8.8.8')
PUBLIC = dict(InstanceId=LAUNCH['InstanceId'], Output='AUTOMQ_CONSOLE_HOST_V1 ' + KEY)


@legacy_reader()
def pristine(folder, test):
    ui = ManualJourneyUI('IAAS', 'new')
    ui.selections['How will you open Console?'] = 'public-ssh'
    ui.confirm = lambda *a, **kw: None
    multi = ui.multi
    ui.multi = lambda title, *a, **kw: {'Kafka transport': '2', 'Kafka authentication': '1,2'}.get(title, multi(title, *a, **kw))
    tls = test_local_mtls.MutualTLS()
    tls.setUp()
    test.addCleanup(tls.doCleanups)
    w = tls.wizard(['sasl', 'mtls'])
    w.certificate()

    ui.selections['TLS server certificate'] = 'test'
    with patch('certificates.local_test_tls', return_value=(Path(w.state['certificate_path']).parent, w.state['tls_material'])), \
            patch('eks_endpoint_access.current_public_ipv4', return_value=LAUNCH['PublicIp']):
        test.assertEqual(journey(folder, 'IAAS', 'new', ui, references=False)[0], 0)
    root = folder / 'terraform'
    test.assertEqual(load(root)['listeners'], ['SASL_SSL', 'SSL'])
    # Reconstruct the binary-only reader and its original digest chain.
    main_file = root / 'console/main.tf.json'
    raw = main_file.read_text().replace(secret.NEW, secret.OLD).replace(json.dumps(json.dumps(PUBLISH)[1:-1])[1:-1], '')
    main_file.write_text(raw)
    def update(file, modify):
        value = read(file)
        modify(value)
        file.write_text(json.dumps(value, sort_keys=True, indent=2) + '\n')
        return sha256(file.read_bytes()).hexdigest()
    h = update(root / 'console/manifest.json', lambda v: v['file_sha256'].update({'main.tf.json': sha256(raw.encode()).hexdigest()}))
    h = update(root / 'bundle.json', lambda v: v['stages'][0].update(manifest_sha256=h))
    h = update(root / 'delivery.json', lambda v: v.update(bundle_sha256=h))
    (folder / 'state/records/delivery.sha256').write_text(h)
    return root


def fixture(stage, action):
    spec = read(stage / 'ordinary.auto.tfvars.json')['ordinary']
    arn = 'arn:aws:secretsmanager:us-east-1:123456789012:secret:' + spec['name'] + '-abcdef'
    attrs = [dict(name=spec['name'], tags={'AutoMQBundle': spec['bundle']}, recovery_window_in_days=7, arn=arn, id=arn),
             dict(secret_id=arn, secret_string_wo_version=1, has_secret_string_wo=True, version_id='a' * 32)]
    state = dict(resources=[dict(type=k.split('.')[0], name='console', mode='managed',
                 instances=[dict(attributes=v)]) for k, v in zip(secret.ADDRESSES, attrs)])
    rows = [dict(address=k, mode='managed', change=dict(actions=[action])) for k in secret.ADDRESSES]
    if action == 'create':
        rows[0]['change']['after'] = {k:attrs[0][k] for k in ('name', 'tags', 'recovery_window_in_days')}
        rows[1]['change'].update(after=dict(secret_string_wo_version=1), after_unknown=dict(secret_id=True))
    else:
        for row, fields in zip(rows, attrs):
            row['change']['before'] = fields
    return dict(applyable=True, resource_changes=rows), state


class LocalDelivery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve() / 'out'
        self.ui = Mock()
        self.ui.choose.return_value = ('skip', '')

    def test_pin_requires_recorded_instance_and_unique_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            def call(args, timeout):
                if 'sts' in args:
                    return {'Account': '123456789012'}
                self.assertIn(LAUNCH['InstanceId'], args)
                self.assertIn('get-console-output', args)
                return PUBLIC
            info = dict(region='us-east-1', account='123456789012')
            with patch('subprocess.Popen', side_effect=unexpected):
                pin(self.ui, directory, LAUNCH, info, call=call)
                host = directory / '.console-known-hosts'
                self.assertEqual(host.read_text(), LAUNCH['PublicIp'] + ' ssh-ed25519 ' + KEY + '\n')
                host.write_text('different')
                with self.assertRaises(SetupError):
                    pin(self.ui, directory, LAUNCH, info, call=call)
                self.assertEqual(host.read_text(), 'different')
            for item in (dict(PUBLIC, InstanceId='i-other'), dict(PUBLIC, Output=PUBLIC['Output'] + '\nAUTOMQ_CONSOLE_HOST_V1 wrong')):
                with self.assertRaises(ValueError):
                    published_key(item, LAUNCH['InstanceId'])
            self.assertIsNone(published_key(dict(PUBLIC, Output='not ready'), LAUNCH['InstanceId']))

    def test_inputs_and_runner_are_prepared_from_approved_references(self):
        for mode in ('new', 'software'):
            folder = self.folder.parent / mode
            self.assertEqual(journey(folder, 'K8S', mode)[0], 0)
            root = folder / 'terraform'
            info = load(root)
            kube = folder / 'test-kube'
            private(kube, b'fixture')
            self.ui.prompt.return_value = str(kube)
            files = inputs_for(self.ui, root, info, object(), local=True)
            self.assertEqual(read(files['console' if mode == 'new' else 'kafka'])['kubeconfig_path'], str(kube))
            answers = ['fixture', 'test.invalid/client@sha256:' + '1' * 64]
            if set(info['listeners']) - {'PLAINTEXT'}:
                answers.append('test-only')
            if mode == 'software':
                answers.append('fixture')
            self.ui.prompt.side_effect = answers
            config = local_runner(self.ui, root, info)
            self.assertEqual(config['namespace'], 'fixture')
            if mode == 'software':
                self.assertEqual(config['cluster_id'], 'fixture')
            if set(info['listeners']) == {'PLAINTEXT'}:
                self.assertEqual(config['secret'], '')
            self.ui.prompt.side_effect = None

    def test_no_runner_explicit_skip_needs_no_verification_permissions_or_prompts(self):
        from verification_flow import deployment_choice
        self.assertEqual(journey(self.folder, 'IAAS', 'new')[0], 0)
        root = self.folder / 'terraform'
        with patch('subprocess.Popen', side_effect=unexpected):
            self.assertIsNone(deployment_choice(self.ui, root, load(root)))
            self.ui.prompt.assert_not_called()
            self.ui.choose.assert_called_once()
            self.assertEqual(self.ui.choose.call_args.args[4][0], 'skip')
            self.assertIn('--verify-from', self.ui.show.call_args.args[0])
            self.assertFalse((root / 'verification/runner.json').exists())

    def test_no_init_or_lock_bootstraps_without_manual_command(self):
        from native_terraform_delivery import prerequisites
        from core import Back
        from native_terraform_check import inspect_package
        self.assertEqual(journey(self.folder, 'IAAS', 'new')[0], 0)
        root = self.folder / 'terraform'
        info = load(root)
        calls = []
        def query(child):
            provider, version, _ = inspect_package(child)
            report = dict(provider=provider, required=version)
            return ('metadata_matches' if (child / '.terraform.lock.hcl').exists()
                    else 'dependency_unprepared'), report
        def runner(child, _):
            def run(args, timeout):
                self.assertEqual(args[0], 'init')
                self.assertIn('-backend=false', args)
                self.assertEqual('-lockfile=readonly' in args, (child / '.terraform.lock.hcl').exists())
                calls.append(child.name)
                provider, version, _ = inspect_package(child)
                (child / '.terraform/providers/registry.terraform.io' / provider / version).mkdir(parents=True)
                private(child / '.terraform.lock.hcl', b'fixture')
            return run
        private(root / 'kafka/.terraform.lock.hcl', b'fixture')
        with patch('shutil.which', return_value='/mock'), patch('verification_runners.account'), \
                patch('native_terraform_check.preflight', side_effect=query), \
                patch('native_terraform_lifecycle._runner', side_effect=runner):
            self.ui.confirm_dialog.return_value = False
            with self.assertRaises(Back):
                prerequisites(self.ui, root, info, {})
            self.assertFalse(calls)
            self.ui.confirm_dialog.return_value = True
            prerequisites(self.ui, root, info, {})
            prerequisites(self.ui, root, info, {})
            self.assertEqual(calls, ['console', 'kafka'])

    def test_no_document_does_not_block_deployment(self):
        self.assertEqual(journey(self.folder, 'IAAS', 'existing')[0], 0)
        root = self.folder / 'terraform'
        path = self.folder / 'state/records/kafka.inputs.json'
        private(path, json.dumps(dict(read(path), console_endpoint='https://fixture.invalid')).encode())
        private(root / 'verification/runner.json', json.dumps(dict(document_version='1',
            document_sha256='a' * 64, instance='i-12345678')).encode())
        self.ui.choose.return_value = ('verify', '')
        self.ui.confirm_dialog.return_value = True
        with patch('setup.UI', return_value=self.ui), patch('native_terraform_delivery.prerequisites'), \
                patch('subprocess.Popen', side_effect=unexpected), \
                patch('verification_runners.ManagedClient.check_document', side_effect=ValueError()) as doc, \
                patch('native_terraform_delivery.bundle_lifecycle', return_value=0) as deploy, \
                patch('verification_flow.verify', side_effect=unexpected):
            self.assertEqual(main(['--deploy-from', str(self.folder), '--with-verification']), 0)
            doc.assert_called_once()
            deploy.assert_called_once()
            self.ui.prompt.assert_not_called()

    def test_tampered_source_and_unowned_state(self):
        root = pristine(self.folder, self)
        path = self.folder / 'state/console/runtime.env'
        original = path.read_bytes()
        path.write_bytes(b'changed')
        with self.assertRaises(ValueError):
            secret.prepare(self.ui, root, load(root), ['console'])
        path.write_bytes(original)
        private(root / 'console/terraform.tfstate', b'{}')
        with self.assertRaises(ValueError):
            secret.prepare(self.ui, root, load(root), ['console'])
        self.assertFalse((root / secret.STAGE).exists())

    def test_legacy_cli_confirm_retry_and_reverse_removal(self):
        root = pristine(self.folder, self)
        before = load(root)
        saved = (root / 'console/main.tf.json').read_bytes()
        cmd = ['--deploy-from', str(self.folder)]
        ui = self.ui
        applied = []
        def deps(ui, root, info, inputs, *, authorize=None, deploying=False, removing=False, before_review=None):
            if before_review:
                before_review()
            for stage in info['stages']:
                private(root / stage['name'] / '.terraform.lock.hcl', b'fixture')
            return None
        group = 'sg-12345678'

        def invoke(ui, stage, operation, variables=None, **kw):
            name = stage.name
            targets = read(stage / 'manifest.json')['owned_resource']
            if isinstance(targets, str):
                targets = [targets]
            fake = FakeTerraform(stage, targets[0])
            ordinary = read(stage / 'ordinary.auto.tfvars.json')['ordinary']
            action = 'delete' if operation == 'uninstall' else 'create'
            key = dict(key_name=load(root)['operator_key'], public_key='ssh-ed25519 ' + KEY, key_pair_id='key-12345678')
            self.assertNotEqual(name, secret.STAGE)
            if name == 'runtime-iam':
                plan, state = iam_fixture(stage, read(variables), action)
                self.assertEqual(read(variables), {'cluster_group_id': group})
            else:
                values = {'aws_key_pair.console': key, 'aws_instance.console': dict(key_name=key['key_name'])}
                plan = dict(applyable=True, resource_changes=[dict(address=k, mode='managed',
                    change={'actions': [action], 'before' if action == 'delete' else 'after': values.get(k,{})}) for k in targets])
                state = {}
                if name == 'data':
                    state = dict(outputs=dict(bucket_name=dict(value=ordinary['name'])))
                if name == 'console':
                    self.assertIsNone(variables)
                    state = dict(resources=[dict(type='aws_key_pair', name='console', mode='managed', instances=[dict(attributes=key)])])
                if name == 'cluster-sg':
                    plan['checks'] = [dict(status='pass')]
                    attrs = dict(id=group, owner_id=ordinary['account'], vpc_id=ordinary['vpc'], name=ordinary['name'],
                                 tags={'automq-purpose': name})
                    state = dict(outputs=dict(group_id=dict(value=group, type='string')), resources=[
                        dict(type='aws_security_group', name='group', mode='managed', instances=[dict(attributes=attrs)])])
                if name == 'kafka':
                    self.assertEqual(read(variables)['prepared_compute_specs']['security_groups'], [group])
                    self.assertTrue(read(variables)['prepared_features']['security']['private_key'])
            def run(args, timeout):
                if args[0] == 'show':
                    return json.dumps(plan).encode()
                if args[:2] == ['state','list']:
                    return b'' if action == 'delete' else '\n'.join(targets).encode()
                result = fake(args, timeout)
                if args[0] == 'apply':
                    applied.append((name, action))
                    private(stage / 'terraform.tfstate', json.dumps(state if action == 'create' else {}).encode())
                return result
            return lifecycle(ui, stage, operation, variables, dependency_check=lambda _: ('metadata_matches', {}), runner=run, **kw)

        def outputs(args, timeout):
            return json.dumps({k:dict(value=v, sensitive=False) for k,v in dict(instance_id=LAUNCH['InstanceId'],
                public_ip=LAUNCH['PublicIp'], private_ip='10.0.0.3', data_volume_id='vol-1234').items()}).encode()

        @contextmanager
        def tunnel(*args, **kw):
            yield 'http://127.0.0.1:18080'

        def key(stage, **kw):
            return stage / 'test-key'
        with patch('setup.UI', return_value=ui), patch('subprocess.Popen', side_effect=unexpected), \
                patch('socket.create_connection', side_effect=unexpected), redirect_stdout(StringIO()) as screen, \
                patch('native_terraform_delivery.prerequisites', side_effect=deps), \
                patch('native_terraform_lifecycle.lifecycle', side_effect=invoke), \
                patch('native_terraform_delivery.bundle_lifecycle', side_effect=lambda *a, **kw: bundle_lifecycle(*a, invoke=invoke, **kw)), \
                patch('native_console_key.prepare', side_effect=key), patch('native_console_key.public_value', return_value='ssh-ed25519 ' + KEY), \
                patch('native_runtime_iam.ready'), patch('native_terraform_foundation.installed_group', return_value=group), \
                patch('native_terraform_ec2_bootstrap._runner', return_value=outputs), \
                patch('native_terraform_ec2_bootstrap.console_connection', side_effect=tunnel), \
                patch('native_console_host.deliver') as send, \
                patch('verification_runners.read', side_effect=[{'Account': before['account']}, PUBLIC]), \
                patch('final_deployment.wait_for_console_metadata'), patch('verification_flow.ready'):
            ui.confirm_dialog.return_value = False
            self.assertEqual(main(cmd), 0)
            self.assertEqual(main(cmd + ['--preview']), 0)
            self.assertEqual(load(root), before)
            self.assertEqual(applied, [])
            ui.confirm_dialog.side_effect = lambda title, *a, **kw: 'saved changes' not in title
            self.assertEqual(main(cmd), 0, ui.explain.call_args_list[-3:])
            self.assertEqual(_status(root / 'data'), 'planned_create')
            self.assertEqual(applied, [])
            backup = read(self.folder / 'state/records/console-before-stdin.json')
            self.assertEqual(backup['terraform/console/main.tf.json'].encode(), saved)
            ui.confirm_dialog.side_effect = None
            ui.confirm_dialog.return_value = True
            self.assertEqual(main(cmd), 0, ui.explain.call_args_list[-4:])
            self.assertEqual(main(cmd), 0)
            names = ['data', 'cluster-sg', 'runtime-iam', 'console', 'kafka']
            self.assertEqual(applied, [(k,'create') for k in names])
            send.assert_called_once()
            self.assertFalse((root / secret.STAGE).exists())
            clean = ['--cleanup-from', str(self.folder)]
            self.assertEqual(main(clean + ['--preview']), 0)
            self.assertEqual(len(applied), 5)
            self.assertEqual(main(clean), 0, ui.explain.call_args_list[-3:])
            self.assertEqual(applied[5:], [(k, 'delete') for k in reversed(names) if k != 'data'])
            payload = (self.folder / 'state/console/runtime.env').read_bytes()
            for blob in [screen.getvalue().encode(), str(ui.method_calls).encode(),
                         *(path.read_bytes() for path in root.rglob('*') if path.is_file())]:
                self.assertFalse(payload in blob or base64.b64encode(payload) in blob)
