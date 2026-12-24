"""Real ordinary menu journeys with synthetic selections and no cloud clients."""
import base64
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from setup import main
from test_configuration_modes import ManualJourneyUI, REGION, unexpected


def legacy_reader():
    from native_terraform_cloud_init import configure
    return patch('native_terraform_cloud_init.configure',
                 new=lambda *args: configure(*args, legacy=True))


def journey(folder, platform, console, ui=None, *, references=True):
    ui = ui or ManualJourneyUI(platform, console)
    from setup import UI
    ui.show = UI().show
    # Preserve the exact mixed ownership of older lifecycle fixtures. New strategy
    # tests choose via the actual menu and do not preload per-resource choices.
    from resource_strategy import select_strategy
    unified = 'How should the deployment resources be prepared?' in ui.selections
    if not unified and platform == 'K8S':
        # Legacy port-forward and lifecycle fixtures have pre-existing roles and accounts.
        ui.selections['How should the deployment resources be prepared?'] = 'reuse'

    def selection(wizard):
        select_strategy(wizard)
        # Exercise the persisted choice for legacy SSH-only fixtures. New
        # sessions offer direct HTTP for trials, never the legacy option.
        if ui.selections.get('How will you open Console?') == 'public-ssh':
            wizard.state.setdefault('_choices', {})['console.web'] = 'public-ssh'
        titles = {
            'dns': 'How should Kafka get a private hosted zone?', 'data_bucket': 'Data Bucket',
            'cluster_sg': 'Security group preparation', 'fs_sg': 'Security group preparation',
            'cluster_identity': 'How should Kafka get its IAM role?',
            'console_identity': 'How should AutoMQ Console get its IAM role?',
            'console_sg': 'How should Console get its security group?',
            'console_key': 'How should Console get its SSH key pair?',
        }
        wizard.state['resource_overrides'] = {
            key: ui.selections[title] for key, title in titles.items() if title in ui.selections}
        if ui.selections.get('TLS server certificate') == 'test' and ui.selections.get(titles['dns']) == 'terraform':
            wizard.state['private_zone_override'] = 'trial.internal'

    ui.selections.setdefault('How should Kafka get a private hosted zone?', 'reuse')
    # Keep these reference-only lifecycle fixtures independent of menu defaults.
    if references:
        ui.selections.setdefault('Data Bucket', 'existing')
        if platform == 'IAAS':
            ui.selections.setdefault('How should Kafka get its IAM role?', 'new')
            ui.selections.setdefault('How should AutoMQ Console get its IAM role?', 'new')
        if platform == 'IAAS' and not unified:
            ui.selections.setdefault('Security group preparation', 'existing')
        if platform == 'IAAS' and console == 'new':
            ui.selections.setdefault('How should Console get its security group?', 'existing')
            ui.selections.setdefault('How should Console get its SSH key pair?', 'existing')
    roles = iter(('kafka', 'console'))
    prompt = ui.prompt
    def values(title, *args, **kwargs):
        if not references and title in ('Existing Kafka data bucket name', 'Security group IDs separated by commas',
                                         'Console security group ID', 'IAM role ARN', 'EC2 instance profile ARN'):
            raise AssertionError('Unexpected inventory requirement: ' + title)
        if title == 'IAM role ARN' and platform == 'K8S' and not unified:
            return 'arn:aws:iam::123456789012:role/fixture-' + next(roles)
        if title == 'Existing Kafka data bucket name':
            if not unified and ui.selections['Data Bucket'] == 'terraform':
                raise AssertionError('A generated bucket must not prompt for an existing name')
            return 'fixture-kafka-data'
        if title == 'Security group IDs separated by commas':
            return 'sg-0123456789abcdef0'
        return prompt(title, *args, **kwargs)
    ui.prompt = values
    def fail(title, error, **kwargs):
        raise AssertionError((title, out.getvalue()[-630:])) from error
    ui.show_error = fail
    if console == 'software':
        ui.selections.setdefault('Kafka WAL storage', 's3')
        ui.selections.update({
                              'How should Kafka’s metadata disk be configured?': 'manual'})
    cfg = base64.b64encode(json.dumps(dict(environmentId='env-fixture', clientId='id',
                                            clientSecret='fixture-only', region=REGION,
                                            opsBucket=dict(bucketName='fixture-ops'))).encode()).decode()
    tags = vars(ui).get('home_tags', ['8.4.7-aws'])
    commands = [f'docker run -e CONFIG={cfg} -e CLOUD_PROVIDER=aws automq.azurecr.io/automq/automq-byoc-console:{tag}'
                for tag in tags]
    # These pre-strategy fixtures exercise the historical inline data disk,
    # its six/seven-stage journals and the original uninstall contract.
    from native_terraform_delivery import prepare
    def legacy_layout(wizard, version):
        if not unified:
            wizard.state.pop('retain_console_volume', None)
        return prepare(wizard, version)
    from contextlib import nullcontext
    layout = patch('native_terraform_delivery.prepare', legacy_layout) if not unified and platform == 'IAAS' else nullcontext()
    with layout, patch('resource_strategy.select_strategy', select_strategy if unified else selection), \
            patch('setup.UI', return_value=ui), patch('setup.read_home_command', side_effect=commands), \
            patch('subprocess.run', side_effect=unexpected), patch('socket.create_connection', side_effect=unexpected), \
            patch('final_deployment.finish_deployment', side_effect=unexpected), \
            patch.object(ui, 'confirm_dialog', return_value=True), redirect_stdout(StringIO()) as out:
        result = main(['--output', str(folder), '--ui', 'plain'])
    return result, out.getvalue() + '\n'.join(ui.messages)


class MenuTests(unittest.TestCase):
    def test_five_manual_paths_one_native_delivery(self):
        for platform, mode in [('K8S', 'software'), ('IAAS', 'existing'), ('K8S', 'existing'),
                               ('K8S', 'new'), ('IAAS', 'new')]:
            with self.subTest(platform=platform, mode=mode), TemporaryDirectory() as tmp:
                root = Path(tmp) / 'delivery'
                result, messages = journey(root, platform, mode)
                self.assertEqual(result, 0, messages[-650:])
                bundle = root / 'terraform'
                contract = json.loads((bundle / 'delivery.json').read_text())
                self.assertEqual(contract['platform'], 'ec2' if platform == 'IAAS' else 'eks')
                self.assertEqual([stage['name'] for stage in contract['stages']],
                                 ['console', 'kafka'] if mode == 'new' else ['kafka'])
                self.assertFalse(list(root.rglob('deploy.sh')))
                self.assertFalse(list(root.rglob('generate-curl.sh')))
                self.assertFalse(list(root.rglob('prepare-console-ec2.sh')))
                for path in bundle.rglob('*'):
                    if path.is_file():
                        self.assertNotRegex(path.read_text(), 'fixture-only|fixture-password|local-exec|remote-exec|null_resource')
                self.assertTrue((bundle / 'kafka' / 'main.tf.json').exists())
                self.assertIn('OPTIONAL.md', messages)
                self.assertNotIn('--deploy-from', messages)
                from native_terraform_delivery import load
                moved = (Path(tmp) / 'operator').resolve()
                root.rename(moved)
                self.assertEqual(load(moved / 'terraform'), contract)
                guide = (moved / 'terraform/README.md').read_text()
                self.assertNotRegex(guide, r'prepare\.py|setup\.py|--deploy-from|--verify-from|--with-verification')
                self.assertEqual(guide.count('verification/README.md'), 1)
                if platform != 'IAAS' or mode != 'new':
                    self.assertIn('state/records', guide)
                    self.assertIn('inputs.example.json', guide)
                    self.assertNotIn('console-init', guide)
                    self.assertIn('--deploy-from', (moved / 'terraform/OPTIONAL.md').read_text())
                    if platform == 'K8S':
                        self.assertIn('kubeconfig_path', guide)
                    if mode != 'software':
                        self.assertIn('AUTOMQ_BYOC_ACCESS_KEY', guide)
                for row in contract['stages']:
                    stage = moved / 'terraform' / row['name']
                    self.assertNotRegex((stage / 'README.md').read_text(), r'prepare\.py|setup\.py|--terraform-native-check|--verify-from')
                    self.assertIn('terraform -chdir=terraform/' + row['name'] + ' apply review.tfplan', guide)
                    base = 'terraform -chdir=terraform/' + row['name']
                    self.assertIn(base + ' plan -destroy', guide)
                    self.assertIn(base + ' show destroy.tfplan', guide)
                    self.assertIn(base + ' apply destroy.tfplan', guide)
                    if (platform != 'IAAS' or mode != 'new') and row['required_inputs']:
                        self.assertIn(base + ' plan -destroy -var-file=../../state/records/' +
                                      row['name'] + '.inputs.json', guide)
                    self.assertNotIn(str(root.resolve()), (stage / 'main.tf.json').read_text())
                    if row['owns'] == 'automq_kafka_instance.kafka':
                        instance = json.loads((stage / 'main.tf.json').read_text())['resource']['automq_kafka_instance']['kafka']
                        # AutoMQ 0.4.10 rejects unknown parent objects at validate time.
                        self.assertIsInstance(instance['features']['security'], dict)
                        self.assertIsInstance(instance['compute_specs']['networks'][0], dict)
                        self.assertEqual(instance['compute_specs']['data_buckets'], [{'bucket_name': 'fixture-kafka-data'}])
                        self.assertIn('var.prepared_compute_specs.data_buckets', str(instance['lifecycle']))
                    self.assertEqual(set(json.loads((stage / 'inputs.example.json').read_text())),
                                     set(row['required_inputs']))
                if platform == 'IAAS' and mode == 'new':
                    from native_terraform_ec2_bootstrap import verify_source
                    binding = json.loads((moved / 'terraform/bundle.json').read_text())['bootstrap']
                    self.assertEqual(binding['source'], '..')
                    verify_source(dict(binding, source=str(moved)))
                    self.assertNotIn('SecretBinary', guide)
                    self.assertIn('/usr/local/sbin/automq-receive-runtime', guide)
                    self.assertNotIn('bootstrap-console-ec2-native.sh', guide)

    def test_no_legacy_mutation_through_cli(self):
        with TemporaryDirectory() as tmp, patch('deployment_cleanup.uninstall_deployment', side_effect=unexpected), \
                patch('final_deployment.finish_deployment', side_effect=unexpected):
            path = Path(tmp)
            (path / 'review.json').write_text('{}')
            for flag in ['--deploy-from', '--cleanup-from']:
                with redirect_stdout(StringIO()):
                    self.assertEqual(main([flag, tmp, '--ui', 'plain']), 1)

    def test_same_export_plan_and_state_reached_by_cli_with_skip_and_uninstall(self):
        from test_native_terraform_lifecycle import FakeTerraform, private
        from native_terraform_lifecycle import lifecycle
        from unittest.mock import Mock
        with TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / 'out'
            self.assertEqual(journey(folder, 'IAAS', 'existing')[0], 0)
            root = folder / 'terraform'
            stage = root / 'kafka'
            package = (root / 'bundle.json').read_bytes()
            variables = folder / 'state' / 'records' / 'kafka.inputs.json'
            cfg = json.loads(variables.read_bytes())
            cfg['console_endpoint'] = 'https://fixture.invalid'
            private(variables, json.dumps(cfg).encode())
            private(stage / '.terraform.lock.hcl', b'fixture')
            fake = FakeTerraform(stage.resolve(), 'automq_kafka_instance.kafka')
            def invoke(ui, directory, action, path, **kwargs):
                self.assertEqual(path, variables.resolve())
                return lifecycle(ui, directory, action, path, runner=fake,
                                 dependency_check=lambda d: ('metadata_matches', {}), **kwargs)
            from native_terraform_bundle import bundle_lifecycle
            ui = Mock()
            ui.choose.return_value = ('skip', '')
            ui.confirm_dialog.return_value = True
            with patch('setup.UI', return_value=ui), patch('native_terraform_delivery.prerequisites'), \
                    patch('verification_flow.ready') as ready, patch('verification_flow.runner_config', side_effect=unexpected), \
                    patch('verification_flow.verify', side_effect=unexpected), patch('subprocess.run', side_effect=unexpected), \
                    patch('native_terraform_delivery.bundle_lifecycle',
                          side_effect=lambda *a, **kw: bundle_lifecycle(*a, invoke=invoke, **kw)):
                self.assertEqual(main(['--deploy-from', str(folder)]), 0)
                self.assertEqual(fake.applied, ['create'])
                ready.assert_called_once()
                self.assertFalse((root / 'verification-runs').exists())
                self.assertEqual(main(['--deploy-from', str(folder)]), 0)
                self.assertEqual(fake.applied, ['create'])
                self.assertEqual(main(['--cleanup-from', str(folder), '--preview']), 0)
                self.assertEqual(fake.applied, ['create'])
                self.assertEqual(main(['--cleanup-from', str(folder)]), 0)
                self.assertEqual(fake.applied, ['create', 'delete'])
                self.assertEqual(package, (root / 'bundle.json').read_bytes())

    def test_repeat_eks_uninstall_requires_all_bound_empty_stages(self):
        from test_eks_efs_policy import ThreeZones
        from test_native_storage import generate
        from test_native_terraform_lifecycle import private
        from native_terraform_lifecycle import _control, _digest, _package, _write_journal
        from unittest.mock import Mock

        with TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / 'out'
            answers = ThreeZones('new')
            answers.home_tags = ['8.4.19-aws']
            answers.selections['How will you open Console?'] = 'local'
            root = generate(folder, answers)
            cmd = ['--cleanup-from', str(folder)]
            ui = Mock()
            with patch('setup.UI', return_value=ui), patch('subprocess.Popen', side_effect=unexpected), \
                    patch('native_terraform_delivery.prerequisites', side_effect=ValueError) as deps, \
                    patch('native_terraform_delivery.bundle_lifecycle', side_effect=unexpected):
                self.assertEqual(main(cmd), 1)  # A fresh export is not a completed removal.
                self.assertNotIn('already been uninstalled', str(ui.section.call_args_list))
                for name in ('kafka', 'console', 'fs-sg', 'accounts', 'workload-iam', 'dns'):
                    child = root / name
                    address, digest = _package(child)
                    private(child / '.terraform.lock.hcl', b'fixture')
                    state = child / 'terraform.tfstate'
                    private(state, b'{"version":4,"resources":[]}')
                    record = dict(stage='destroyed', address=address, package_sha256=digest,
                                  lock_sha256=_digest(child / '.terraform.lock.hcl'),
                                  state_sha256=_digest(state), variables_sha256='a' * 64)
                    _write_journal(_control(child), record)
                deps.reset_mock()
                ui.reset_mock()
                for flags, message in [([], 'already been uninstalled'),
                                       (['--lang', 'zh-CN', '--preview'], '该部署已卸载，无需重复操作')]:
                    self.assertEqual(main(cmd + flags), 0)
                    self.assertIn(message, str(ui.section.call_args_list))
                    self.assertIn('S3', str(ui.explain.call_args_list))
                deps.assert_not_called()
                ui.confirm_dialog.assert_not_called()
                ui.reset_mock()
                control = _control(child)
                (control / 'journal.json').unlink()
                self.assertEqual(main(cmd), 1)
                _write_journal(control, dict(record, stage='uncertain', plan_file='plan-' + 'a' * 32 + '.tfplan',
                                             plan_sha256='b' * 64))
                self.assertEqual(main(cmd), 1)
                _write_journal(control, dict(record, stage='installed'))
                self.assertEqual(main(cmd), 1)
                deps.assert_called_once()
                self.assertEqual([s['name'] for s in deps.call_args.args[2]['stages']], ['dns'])
                _write_journal(control, record)
                private(state, b'{"version":4,"resources":[{}]}')
                self.assertEqual(main(cmd), 1)
                _write_journal(control, dict(record, state_sha256=_digest(state)))
                self.assertEqual(main(cmd), 1)
                self.assertNotIn('already been uninstalled', str(ui.section.call_args_list))

    def test_independent_status_retry_cleanup_cannot_run_formal_root(self):
        from test_native_terraform_lifecycle import private
        from unittest.mock import Mock
        from test_verification import CFG
        from verification import run
        from verification_client import verify
        from test_verification_client import Probe
        with TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / 'out'
            self.assertEqual(journey(folder, 'K8S', 'software')[0], 0)
            root = folder / 'terraform'
            private(root / 'verification' / 'runner.json', json.dumps(dict(CFG, cluster_id='cluster-1')).encode())
            ui, client = Mock(), Mock()
            def submit(log, cleanup):
                rows = verify(log.data['target'], lambda *args: Probe())
                log.capture(json.dumps(dict(run_id=log.path.name, listeners=rows, done=True)))
            client.submit.side_effect = submit
            def ready(ui, directory, info, config, token):
                return dict(run_id=token, cluster_id=config['cluster_id'], endpoints={'PLAINTEXT': 'a.invalid:9092'})
            def local(*a, **kw):
                return run(*a, factory=lambda *args: client, **kw)
            cmd = ['--verify-from', str(folder)]
            with patch('setup.UI', return_value=ui), patch('verification_flow.ready', side_effect=ready), \
                    patch('verification_flow.run', side_effect=local), patch('subprocess.run', side_effect=unexpected), \
                    patch('native_terraform_delivery.bundle_lifecycle', side_effect=unexpected):
                self.assertEqual(main(cmd), 0)
                token = next((root / 'verification-runs').iterdir()).name
                for action in ('status', 'cleanup', 'retry'):
                    self.assertEqual(main(cmd + ['--verification-action', action, '--run-id', token]), 0)
                self.assertEqual(client.submit.call_count, 2)
                self.assertFalse((root / 'kafka' / 'terraform.tfstate').exists())
                self.assertEqual(main(cmd + ['--verification-action', 'cleanup', '--run-id', '../bad']), 1)

    def test_rejected_selection_and_changed_references_fail_before_plan(self):
        from unittest.mock import Mock
        ui = ManualJourneyUI('IAAS', 'new')
        ui.selections['Data Bucket'] = 'managed'  # old, no longer offered
        ui.selections['How should the deployment resources be prepared?'] = 'reuse'
        options = []
        choose = ui.choose
        def observe(title, fetch, label, identity, *args, **kwargs):
            if title == 'Data Bucket':
                keys = [identity(row) for row in fetch()]
                options.extend(keys)
                self.assertNotIn('managed', keys)
                ui.selections[title] = 'existing'
            return choose(title, fetch, label, identity, *args, **kwargs)
        ui.choose = observe
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            self.assertEqual(journey(path / 'filtered', 'IAAS', 'new', ui)[0], 0)
            self.assertEqual(options, [])  # no second source prompt
            self.assertNotIn('managed', options)
            self.assertFalse((path / 'filtered/terraform/data').exists())
            self.assertNotIn('managed_bucket', (path / 'filtered/terraform/bundle.json').read_text())
            folder = path / 'existing'
            self.assertEqual(journey(folder, 'IAAS', 'existing')[0], 0)
            cfg = folder / 'state' / 'records' / 'kafka.inputs.json'
            values = json.loads(cfg.read_bytes())
            values['console_endpoint'] = 'https://fixture.invalid'
            values['prepared_compute_specs']['instance_role'] = 'other'
            cfg.write_text(json.dumps(values))
            with patch('setup.UI', return_value=Mock()), patch('subprocess.run', side_effect=unexpected), \
                    patch('native_terraform_delivery.bundle_lifecycle', side_effect=unexpected):
                self.assertEqual(main(['--deploy-from', str(folder)]), 1)

    @legacy_reader()
    def test_legacy_console_boots_from_native_root_without_private_installer(self):
        import yaml
        with TemporaryDirectory() as tmp:
            folder = Path(tmp) / 'export'
            self.assertEqual(journey(folder, 'IAAS', 'new')[0], 0)
            self.assertFalse(list(folder.rglob('bootstrap-console-ec2-native.sh')))
            self.assertFalse(list(folder.rglob('install-console.sh')))
            stage = folder / 'terraform' / 'console'
            root = json.loads((stage / 'main.tf.json').read_text())
            spec = root['resource']['aws_instance']['console']
            cloud = yaml.safe_load(spec['user_data'])
            self.assertIn('aws_ebs_volume.console_data.id', spec['user_data'])
            self.assertIn('var.runtime_secret_arn', spec['user_data'])
            self.assertIn('var.runtime_secret_version', spec['user_data'])
            self.assertLess(len(spec['user_data'].encode()), 14500)
            self.assertNotRegex(spec['user_data'], 'fixture-only|fixture-password|CONSOLE_INITIAL|ssh |scp |remote-exec')
            self.assertIn('get-secret-value', cloud['runcmd'][0][-1])
            self.assertIn('sha256sum', cloud['runcmd'][0][-1])
            self.assertIn('systemctl enable --now automq-console', cloud['runcmd'][0][-1])
            self.assertNotIn('prepare-console-ec2.sh', spec['user_data'])
            # Parse the shell after Terraform template expansion. Never run it.
            import subprocess
            boot = cloud['runcmd'][0][-1].replace('$' + '${', '${')
            parsed = subprocess.run(['/bin/bash', '--noprofile', '--norc', '-n'], input=boot,
                                    text=True, capture_output=True, env={}, timeout=4)
            self.assertEqual(parsed.returncode, 0, parsed.stderr)
            self.assertEqual(set(root['variable']), {'ordinary', 'runtime_secret_arn', 'runtime_secret_version'})
            self.assertNotIn(str(folder), (stage / 'main.tf.json').read_text())
            self.assertNotIn(str(folder), (folder / 'terraform' / 'bundle.json').read_text())

    @legacy_reader()
    def test_new_console_read_only_readiness_resumes_then_deletes_in_reverse(self):
        from unittest.mock import Mock
        from core import SetupError
        from native_terraform_ec2_console import ADDRESSES
        from native_terraform_lifecycle import lifecycle
        from native_terraform_bundle import bundle_lifecycle
        from test_native_terraform_ec2_console import plan, private
        from test_native_terraform_lifecycle import FakeTerraform
        with TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / 'out'
            self.assertEqual(journey(folder, 'IAAS', 'new')[0], 0)
            root = folder / 'terraform'
            refs = dict(runtime_secret_arn='arn:aws:secretsmanager:us-east-1:123456789012:secret:fixture-abcdef',
                        runtime_secret_version='f' * 32)
            private(folder / 'state/records/console.inputs.json', json.dumps(refs).encode())
            for child in ('console', 'kafka'):
                private(root / child / '.terraform.lock.hcl', b'fixture')
            actions = []
            def invoke(ui, directory, action, variables, **kwargs):
                name = directory.name
                targets = ADDRESSES if name == 'console' else ('automq_kafka_instance.kafka',)
                fake = FakeTerraform(directory, targets[0])
                def execute(args, timeout):
                    if args[0] == 'show':
                        return plan(Path(args[-1]).read_text(), targets)
                    if args[:2] == ['state', 'list']:
                        return '\n'.join(targets).encode() if action == 'deploy' else b''
                    if args[0] == 'apply':
                        actions.append((name, action))
                    return fake(args, timeout)
                return lifecycle(ui, directory, action, variables, runner=execute,
                                 dependency_check=lambda _: ('metadata_matches', {}), **kwargs)
            def outputs(args, timeout):
                self.assertEqual(args, ['output', '-json'])
                return json.dumps({k: dict(value=v, sensitive=False) for k, v in dict(
                    instance_id='i-12345678', data_volume_id='vol-12345678', private_ip='10.0.0.8').items()}).encode()
            ui = Mock()
            ui.choose.return_value = ('skip', '')
            ui.confirm_dialog.return_value = True
            cmd = ['--deploy-from', str(folder)]
            with patch('setup.UI', return_value=ui), patch('native_terraform_delivery.prerequisites'), \
                    patch('subprocess.run', side_effect=unexpected), patch('socket.create_connection', side_effect=unexpected), \
                    patch('native_terraform_ec2_bootstrap.bootstrap_console', side_effect=unexpected), \
                    patch('native_terraform_ec2_bootstrap._runner', return_value=outputs), \
                    patch('final_deployment.wait_for_console_metadata', side_effect=[SetupError('pending'), None]) as wait, \
                    patch('verification_flow.ready') as ready, \
                    patch('native_terraform_delivery.bundle_lifecycle',
                          side_effect=lambda *a, **kw: bundle_lifecycle(*a, invoke=invoke, **kw)):
                self.assertEqual(main(cmd), 1)
                self.assertEqual(actions, [('console', 'deploy')])
                self.assertEqual(main(cmd), 0)
                self.assertEqual(wait.call_count, 2)
                ready.assert_called_once()
                ui.show = lambda message: None
                with patch('console_access.verify_console_page') as page, patch('webbrowser.open') as browser:
                    self.assertEqual(main(['--open-console-from', str(folder)]), 0)
                    self.assertEqual(page.call_args.args[0], 'http://10.0.0.8:8080')
                    browser.assert_called_once_with('http://10.0.0.8:8080/auth/login')
                    receipt = root / 'console/native-console-launch.json'
                    original = receipt.read_bytes()
                    receipt.write_bytes(original.replace(b'10.0.0.8', b'10.0.0.9'))
                    self.assertEqual(main(['--open-console-from', str(folder)]), 1)
                    receipt.write_bytes(original)
                    self.assertEqual(page.call_count, 1)
                    self.assertEqual(browser.call_count, 1)
                    self.assertEqual(actions, [('console', 'deploy'), ('kafka', 'deploy')])
                self.assertEqual(main(['--cleanup-from', str(folder)]), 0)
                self.assertEqual(actions, [('console', 'deploy'), ('kafka', 'deploy'),
                                           ('kafka', 'uninstall'), ('console', 'uninstall')])

    def test_approved_eks_bundle_checks_client_and_retry_does_not_reapply(self):
        from unittest.mock import Mock
        from native_terraform_bundle import bundle_lifecycle
        from native_terraform_lifecycle import lifecycle
        from test_native_terraform_lifecycle import FakeTerraform, private
        from test_verification import CFG
        from test_verification_client import Probe
        from verification import run
        from verification_client import verify
        for mode in ('software', 'existing', 'new'):
            with self.subTest(mode=mode), TemporaryDirectory() as tmp:
                out = Path(tmp).resolve() / 'out'
                choices = ManualJourneyUI('K8S', mode)
                if mode == 'new':
                    choices.selections['How will you open Console?'] = 'url'
                self.assertEqual(journey(out, 'K8S', mode, choices)[0], 0)
                root = out / 'terraform'
                records = out / 'state/records'
                cfg = dict(CFG)
                if mode == 'software':
                    cfg['cluster_id'] = 'cluster-1'
                private(root / 'verification/runner.json', json.dumps(cfg).encode())
                info = json.loads((root / 'delivery.json').read_text())
                self.assertNotIn('eks_forward', info)
                fake = {}
                for row in info['stages']:
                    stage = root / row['name']
                    path = records / (stage.name + '.inputs.json')
                    if path.is_file():
                        fields = json.loads(path.read_text())
                        fields['console_endpoint'] = info.get('console_origin') or 'https://fixture.invalid'
                    else:
                        kube = out / 'fixture-kube'
                        private(kube, b'synthetic')
                        fields = dict(kubeconfig_path=str(kube))
                    private(path, json.dumps(fields).encode())
                    private(stage / '.terraform.lock.hcl', b'fixture')
                    fake[stage.name] = FakeTerraform(stage, row['owns'])
                def invoke(ui, directory, action, path, **kwargs):
                    return lifecycle(ui, directory, action, path, runner=fake[directory.name],
                                     dependency_check=lambda d: ('metadata_matches', {}), **kwargs)
                def ready(ui, base, contract, config, token):
                    self.assertEqual(contract, info)
                    self.assertTrue(all(item.applied == ['create'] for item in fake.values()))
                    return dict(run_id=token, cluster_id='cluster-1',
                                endpoints={p: 'test.invalid:9092' for p in info['listeners']})
                ui, adapter = Mock(), Mock()
                ui.choose.return_value = ('verify', '')
                ui.confirm_dialog.return_value = True
                def submit(log, cleanup):
                    probe = Probe()
                    if adapter.submit.call_count == 1:
                        probe.exchange = Mock(side_effect=ValueError('private-sentinel'))
                    results = verify(log.data['target'], lambda *args: probe)
                    log.capture(json.dumps(dict(run_id=log.path.name, listeners=results, done=True)))
                adapter.submit.side_effect = submit
                with patch('setup.UI', return_value=ui), patch('native_terraform_delivery.prerequisites', return_value=None), \
                        patch('verification_flow.ready', side_effect=ready), patch('subprocess.run', side_effect=unexpected), \
                        patch('verification_flow.run', side_effect=lambda *a, **kw: run(*a, factory=lambda *x: adapter, **kw)), \
                        patch('native_terraform_delivery.bundle_lifecycle',
                              side_effect=lambda *a, **kw: bundle_lifecycle(*a, invoke=invoke, **kw)):
                    self.assertEqual(main(['--deploy-from', str(out), '--with-verification']), 1)
                    adapter.submit.assert_called_once()
                    self.assertEqual(ui.confirm_dialog.call_count, len(fake))
                    token = next((root / 'verification-runs').iterdir())
                    report = (token / 'report.json').read_text()
                    self.assertNotIn('private-sentinel', report)
                    self.assertEqual(json.loads(report)['cleanup'], 'clean')
                    self.assertEqual(main(['--verify-from', str(out), '--verification-action', 'retry',
                                           '--run-id', token.name]), 0)
                    self.assertEqual(adapter.submit.call_count, 2)
                    self.assertTrue(all(item.applied == ['create'] for item in fake.values()))
                    self.assertEqual(main(['--cleanup-from', str(out)]), 0)
                    self.assertTrue(all(item.applied == ['create', 'delete'] for item in fake.values()))

    def test_native_console_forwarding_requires_a_trusted_host_and_stops_on_exit(self):
        from contextlib import contextmanager
        from unittest.mock import Mock
        from console_access import open_native_ec2
        from core import SetupError
        from deployment_preparation import PreparationError
        from native_terraform_ec2_bootstrap import LAUNCH
        from native_terraform_ec2_console import PUBLIC_ADDRESSES, key_path
        from test_native_terraform_lifecycle import private
        with TemporaryDirectory() as tmp:
            out = Path(tmp).resolve() / 'out'
            self.assertEqual(journey(out, 'IAAS', 'new')[0], 0)
            root = out / 'terraform'
            stage = root / 'console'
            private(stage / LAUNCH, b'{"PublicIp":"192.0.2.20","InstanceId":"i-12345678"}')
            private(stage / 'native-console-port.json', b'{"port":28080}')
            private(key_path(stage), b'SYNTHETIC')
            info = json.loads((root / 'delivery.json').read_text())
            ui = Mock()
            ui.show = lambda message: None
            events = []
            @contextmanager
            def forward(directory, command, env, **options):
                self.assertEqual(directory, out / 'state/console')
                self.assertEqual(command[:2], ['ssh', '-NTv'])
                self.assertIn('StrictHostKeyChecking=yes', command)
                self.assertIn('UserKnownHostsFile=.console-known-hosts', command)
                self.assertEqual(command[-1], 'ec2-user@192.0.2.20')
                events.append('start')
                try:
                    yield 'http://127.0.0.1:28080'
                finally:
                    events.append('closed')
            ui.read.side_effect = lambda _: events.append('hold')
            with patch('native_terraform_bundle._status', return_value='installed'), \
                    patch('native_terraform_ec2_bootstrap._package', return_value=(list(PUBLIC_ADDRESSES), 'x')), \
                    patch('native_terraform_ec2_bootstrap._public_console', return_value=True), \
                    patch('native_terraform_ec2_bootstrap.bootstrap_status', return_value='completed'), \
                    patch('console.socket.socket') as local, patch('subprocess.Popen', side_effect=unexpected), \
                    patch('console_access.verify_console_page') as page, patch('webbrowser.open') as browser:
                local.return_value.__enter__.return_value.getsockname.return_value = ('127.0.0.1', 28080)
                with patch('final_deployment.forward_console_process', side_effect=PreparationError('private-marker')):
                    with self.assertRaises(SetupError) as error:
                        open_native_ec2(ui, root, info, True, None)
                    self.assertIn('.console-known-hosts', str(error.exception))
                    self.assertNotIn('private-marker', str(error.exception))
                    page.assert_not_called()
                    browser.assert_not_called()
                with patch('final_deployment.forward_console_process', side_effect=forward):
                    self.assertEqual(open_native_ec2(ui, root, info, True, None), 0)
                page.assert_called_once_with('http://127.0.0.1:28080', direct=True)
                browser.assert_called_once_with('http://127.0.0.1:28080/auth/login')
                self.assertEqual(events, ['start', 'hold', 'closed'])
