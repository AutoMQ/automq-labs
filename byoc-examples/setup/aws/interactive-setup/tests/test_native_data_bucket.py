"""Synthetic delivery journeys, no AWS clients or Terraform subprocesses."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from native_terraform_delivery import load
from test_configuration_modes import ManualJourneyUI, unexpected
from test_native_delivery import journey
from test_native_terraform_lifecycle import FakeTerraform, private, plan_json


def generate(folder, platform='IAAS', mode='new'):
    ui = ManualJourneyUI(platform, mode)
    ui.selections['Data Bucket'] = 'terraform'
    result, messages = journey(folder, platform, mode, ui)
    if result:
        raise AssertionError(messages[-600:])
    return folder.resolve() / 'terraform'


def read(path):
    return json.loads(path.read_bytes())


class BucketTests(unittest.TestCase):
    def test_export_without_existing_kafka_bucket(self):
        names = set()
        for platform in ('IAAS', 'K8S'):
            for mode in ('new', 'existing'):
                with self.subTest(platform=platform, mode=mode), TemporaryDirectory() as tmp:
                    root = generate(Path(tmp) / 'out', platform, mode)
                    info = load(root)
                    name = info['retained_data_bucket']['name']
                    self.assertRegex(name, '^automq-data-[0-9a-f]{32}$')
                    names.add(name)
                    from native_terraform_check import inspect_package
                    self.assertEqual(inspect_package(root / 'data'), ('hashicorp/aws', '6.13.0', []))
                    data = read(root / 'data/main.tf.json')['resource']
                    self.assertFalse(data['aws_s3_bucket']['data']['force_destroy'])
                    self.assertTrue(all(r['data']['lifecycle']['prevent_destroy'] for r in data.values()))
                    block = data['aws_s3_bucket_public_access_block']['data']
                    for key in ('block_public_acls', 'ignore_public_acls', 'block_public_policy', 'restrict_public_buckets'):
                        self.assertIs(block[key], True)
                    self.assertIn('AES256', str(data['aws_s3_bucket_server_side_encryption_configuration']))
                    kafka = read(root / 'kafka/main.tf.json')['resource']['automq_kafka_instance']['kafka']
                    self.assertEqual(kafka['compute_specs']['data_buckets'], [{'bucket_name': name}])
                    iam = root.parent / 'iam'
                    policy = read(iam / 'create-data-bucket.json')['Statement'][0]
                    self.assertEqual(policy['Resource'], 'arn:aws:s3:::' + name)
                    self.assertNotIn('s3:DeleteBucket', policy['Action'])
                    self.assertNotIn('*', str(policy))
                    self.assertIn(name, (iam / 'cluster-permissions.json').read_text())
                    guide = (root / 'README.md').read_text()
                    self.assertLess(guide.index('terraform/data apply'), guide.index('terraform/kafka apply'))
                    self.assertIn(name, guide)
        self.assertEqual(len(names), 4)

    def test_explicit_menu_and_stable_name_until_switch(self):
        from setup import UI
        from flows import AWSWizard
        from i18n import use_language
        from step_info import summary_lines
        for language in ('en', 'zh-CN'):
            with self.subTest(language=language), use_language(language), TemporaryDirectory() as tmp:
                answers = iter(['', '1', '1', '2'])
                lines = []
                w = AWSWizard(Path(tmp) / 'fixture', UI(lambda _: next(answers), lines.append))
                w.delivery = Mock()
                w.ui.native_delivery = True
                w.ui.step_inputs = {('option', 'kafka.bucket.source'): 'managed'}
                w.state.update(console_mode='new', deploy_type='IAAS')
                w.resource = Mock()
                w.data_bucket()
                name = w.state['data_bucket']
                self.assertIn(name, str(summary_lines(w.state)))
                self.assertIn('Terraform', str(lines))
                self.assertNotIn('当前 Terraform 配置不支持', str(lines))
                w.state.clear()
                w.data_bucket()
                self.assertEqual(w.state['data_bucket'], name)
                w.resource.assert_not_called()
                w.data_bucket()
                w.resource.assert_called_once()
                self.assertNotIn('terraform_data_bucket', w.state)
                self.assertNotIn('data_bucket', w.state)

    def test_no_bucket_state_or_creator_permissions_for_existing(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'out'
            self.assertEqual(journey(path, 'IAAS', 'new')[0], 0)
            self.assertNotIn('retained_data_bucket', load(path.resolve() / 'terraform'))
            self.assertFalse((path / 'terraform/data').exists())
            self.assertFalse((path / 'iam/create-data-bucket.json').exists())

    def test_preview_cancel_retry_and_uninstall_keep_data(self):
        from native_data_bucket import ADDRESSES
        from native_terraform_lifecycle import lifecycle
        from native_terraform_bundle import bundle_lifecycle
        from setup import main
        with TemporaryDirectory() as tmp:
            root = generate(Path(tmp) / 'out', mode='existing')
            name = load(root)['retained_data_bucket']['name']
            data = root / 'data'
            kafka = root / 'kafka'
            variables = root.parent / 'state/records/kafka.inputs.json'
            private(variables, json.dumps(dict(read(variables), console_endpoint='https://fixture.invalid')).encode())
            for stage in [data, kafka]:
                private(stage / '.terraform.lock.hcl', b'fixture')
            store = FakeTerraform(data, '\n'.join(ADDRESSES))
            store.bad_plan = plan_json('', 'create', resource_changes=[
                dict(mode='managed', address=a, change=dict(actions=['create'])) for a in ADDRESSES])
            def apply(args, timeout):
                result = store(args, timeout)
                if args[0] == 'apply':
                    private(data / 'terraform.tfstate', json.dumps(
                        {'outputs': {'bucket_name': {'value': name}}}).encode())
                return result
            broker = FakeTerraform(kafka, 'automq_kafka_instance.kafka')
            def invoke(ui, directory, action, path=None, **kwargs):
                if directory == kafka:
                    self.assertEqual(store.applied, ['create'])
                return lifecycle(ui, directory, action, path,
                                 runner=apply if directory == data else broker,
                                 dependency_check=lambda d: ('metadata_matches', {}), **kwargs)
            ui = Mock()
            ui.choose.return_value = ('skip', '')
            cmd = ['--deploy-from', str(root.parent)]
            clean = ['--cleanup-from', str(root.parent)]
            with patch('setup.UI', return_value=ui), patch('native_terraform_delivery.prerequisites') as deps, \
                    patch('verification_flow.ready'), patch('subprocess.run', side_effect=unexpected), \
                    patch('native_terraform_lifecycle.lifecycle', side_effect=invoke), \
                    patch('native_terraform_delivery.bundle_lifecycle',
                          side_effect=lambda *a, **kw: bundle_lifecycle(*a, invoke=invoke, **kw)):
                self.assertEqual(main(cmd + ['--preview']), 0)
                self.assertEqual(deps.call_args.args[2]['stages'][0]['name'], 'data')
                ui.confirm_dialog.return_value = False
                self.assertEqual(main(cmd), 0)
                self.assertFalse(store.applied or broker.calls)
                ui.confirm_dialog.return_value = True
                self.assertEqual(main(cmd), 0)
                self.assertEqual(main(cmd), 0)
                self.assertEqual(broker.applied, ['create'])
                self.assertEqual(main(['--terraform-native-status', str(root)]), 0)
                ui.explain.assert_any_call('Native stage data: installed')
                with patch('native_terraform_check.run_check', return_value=0) as inspect:
                    self.assertEqual(main(['--terraform-native-check', str(root)]), 0)
                    self.assertEqual([c.args[0].name for c in inspect.call_args_list], ['data', 'kafka'])
                self.assertEqual(sum(call[0] == 'plan' for call in store.calls), 1)
                self.assertEqual(lifecycle(ui, data, 'uninstall', bundle_root=root, runner=apply), 1)
                before = list(store.calls)
                # Even losing access to the retained root must not block normal removal.
                data.rename(root / 'retained')
                self.assertEqual(main(clean + ['--preview']), 0)
                self.assertEqual(main(clean), 0)
                self.assertEqual(deps.call_args.args[2]['stages'][0]['name'], 'kafka')
                self.assertEqual(broker.applied, ['create', 'delete'])
                self.assertEqual(store.applied, ['create'])
                self.assertEqual(store.calls, before)

    def test_new_vm_stops_on_ambiguous_bucket_creation_before_console(self):
        from setup import main
        from native_data_bucket import ADDRESSES
        from native_terraform_lifecycle import lifecycle
        with TemporaryDirectory() as tmp:
            root = generate(Path(tmp) / 'out')
            stage = root / 'data'
            private(stage / '.terraform.lock.hcl', b'fixture')
            fake = FakeTerraform(stage, '\n'.join(ADDRESSES))
            fake.bad_plan = plan_json('', 'create', resource_changes=[
                dict(mode='managed', address=a, change=dict(actions=['create'])) for a in ADDRESSES])
            fake.fail_apply = True
            ui = Mock()
            ui.choose.return_value = ('skip', '')
            ui.confirm_dialog.return_value = True
            cmd = ['--deploy-from', str(root.parent)]
            def invoke(*args, **kwargs):
                return lifecycle(*args, runner=fake, dependency_check=lambda d: ('metadata_matches', {}), **kwargs)
            with patch('setup.UI', return_value=ui), patch('native_terraform_delivery.prerequisites'), \
                    patch('native_terraform_lifecycle.lifecycle', side_effect=invoke), \
                    patch('subprocess.run', side_effect=unexpected), \
                    patch('native_terraform_delivery.bundle_lifecycle', side_effect=unexpected):
                self.assertEqual(main(cmd), 1)
                self.assertEqual(fake.applied, ['create'])
                self.assertEqual(main(cmd), 1)
                self.assertEqual(fake.applied, ['create'])

    def test_changed_or_unowned_data_stage_cannot_start_kafka(self):
        from native_data_bucket import installed
        with TemporaryDirectory() as tmp:
            root = generate(Path(tmp) / 'out')
            info = load(root)
            data = root / 'data'
            self.assertFalse(installed(root, info))
            private(data / 'terraform.tfstate', b'{}')
            with self.assertRaisesRegex(ValueError, 'Unowned'):
                installed(root, info)
            (data / 'terraform.tfstate').unlink()
            (data / 'manifest.json').write_text((data / 'manifest.json').read_text() + ' ')
            with self.assertRaisesRegex(ValueError, 'changed'):
                installed(root, info)
