"""Synthetic CLI journeys. No external clients or cloud processes."""
from contextlib import ExitStack, redirect_stdout, nullcontext
from io import StringIO
import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from native_endpoint_rule import READS, RULE
from native_terraform_check import inspect_package, preflight
from native_terraform_lifecycle import lifecycle, CONTROL, NativeError
from setup import UI, main
from test_ec2_access import iam_fixture, read
from test_local_console_runtime import KEY
from test_native_delivery import unexpected
from test_native_terraform_check import lock, version
from test_native_terraform_lifecycle import private
from test_verification_local import export_tls
from verification_runners import LOCAL
from verification_flow import verify as verify_client


def synthetic_plan(stage, inputs):
    """Model provider JSON independently of main.tf.json, including computed fields."""
    if stage.name == 'runtime-iam':
        return iam_fixture(stage, inputs, 'create')[0]
    values = dict(read(stage / 'ordinary.auto.tfvars.json'), **inputs)
    v = values['ordinary']
    deployment = read(stage.parent / 'delivery.json')['name']
    changes = []

    def tags(purpose, name=None):
        result = {'automq-product': 'automq', 'automq-origin': 'setup-command',
                  'automq-deployment': deployment, 'automq-purpose': purpose}
        if name:
            result['Name'] = name
        return result

    def add(address, after, **unknown):
        changes.append(dict(address=address, mode='managed', change=dict(
            actions=['create'], before=None, after=after, after_unknown=dict(id=True, **unknown))))

    def group(key, name, purpose, rules):
        ingress = [dict(row, description=None, self=False, security_groups=[],
                        ipv6_cidr_blocks=[], prefix_list_ids=[]) for row in reversed(rules)]
        outbound = dict(protocol='-1', from_port=0, to_port=0, cidr_blocks=['0.0.0.0/0'])
        add('aws_security_group.' + key, dict(name=name, vpc_id=v['vpc'], tags=tags(purpose, name),
            ingress=ingress, egress=[outbound], region=v['region']), owner_id=True, arn=True)

    if stage.name == 'data':
        add('aws_s3_bucket.data', dict(bucket=v['name'], force_destroy=False), arn=True)
        add('aws_s3_bucket_public_access_block.data', dict(block_public_acls=True, block_public_policy=True,
            ignore_public_acls=True, restrict_public_buckets=True), bucket=True)
        encryption = dict(sse_algorithm='AES256', kms_master_key_id=None)
        add('aws_s3_bucket_server_side_encryption_configuration.data',
            dict(rule=[dict(apply_server_side_encryption_by_default=[encryption], bucket_key_enabled=False)]),
            bucket=True, rule=[dict(apply_server_side_encryption_by_default=[{}])])
    elif stage.name == 'dns':
        target = read(stage.parent / 'delivery.json')
        add('aws_route53_zone.kafka', dict(name=v['name'], force_destroy=False, delegation_set_id=None,
            tags={'AutoMQDeployment': v['owner']}, vpc=[dict(vpc_id=target['vpc'], vpc_region=target['region'])]),
            zone_id=True, arn=True, name_servers=True)
    elif stage.name == 'cluster-sg':
        group('group', v['name'], 'cluster-sg', v['rules'])
    elif stage.name == 'console':
        if 'route53_ingress' in v:
            ingress = v['route53_ingress']
            add(RULE, dict(ip_protocol='tcp', from_port=443, to_port=443, security_group_id=ingress['group'],
                           description='AutoMQ Console to Route 53 ' + ingress['endpoint'],
                           tags=dict(AutoMQDeployment=deployment, Route53Endpoint=ingress['endpoint'])),
                referenced_security_group_id=True, security_group_rule_id=True)
        g = v['group_plan']
        group('console', g['name'], 'console-sg',
              [dict(protocol='tcp', from_port=p, to_port=p, cidr_blocks=[g['source']])
               for p in ([22, 8080] if v['access_mode'] == 'public-http' else [22])])
        add('aws_key_pair.console', dict(key_name=v['key_name'], public_key='ssh-ed25519 ' + KEY,
            tags=tags('console-key')), key_pair_id=True, fingerprint=True)
        volume_tags = tags('console-volume', v['name'])
        add('aws_instance.console', dict(ami=v['ami'], availability_zone=v['availability_zone'],
            subnet_id=v['subnet'], instance_type=v['instance_type'], associate_public_ip_address=True,
            iam_instance_profile=v['profile_arn'].split('/')[-1], tags=tags('console', v['name']),
            key_name=v['key_name'], vpc_security_group_ids=[None],
            metadata_options=[dict(http_endpoint='enabled', http_tokens='required')],
            root_block_device=[dict(volume_type='gp3', volume_size=20, encrypted=True, tags=volume_tags,
                                    delete_on_termination=True)]), vpc_security_group_ids=[True],
            user_data=True, public_ip=True, root_block_device=[dict(volume_id=True)])
        add('aws_ebs_volume.console_data', dict(availability_zone=v['availability_zone'],
            encrypted=True, type='gp3', size=20, tags=volume_tags))
        add('aws_volume_attachment.console_data', dict(device_name='/dev/sdf', force_detach=False),
            instance_id=True, volume_id=True)
    else:
        compute = dict(v['compute_specs'], **inputs['prepared_compute_specs'])
        compute['file_system_param'] = None
        features = json.loads(json.dumps(dict(v['features'], **inputs['prepared_features'])))
        features['metrics_exporter'] = None
        add('automq_kafka_instance.kafka', dict(name=v['name'], version=v['version'],
            environment_id=values['environment_id'], compute_specs=compute, features=features),
            compute_specs=dict(networks=[dict(subnets=[False])]))
    return dict(format_version='1.2', applyable=True, complete=True, resource_changes=changes,
                variables={k: dict(value=v) for k, v in values.items()})


class DeploymentTests(unittest.TestCase):
    providers = ['data', 'cluster-sg', 'runtime-iam', 'console', 'kafka']
    stages = [*providers[:-1], 'console-init', 'kafka']

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        temp = stack.enter_context(TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ, HOME=temp))
        self.folder = Path(temp).resolve() / 'fixture'
        self.endpoint = None
        if self._testMethodName.startswith('test_web_'):
            self.root = export_tls(self.folder, new_zone=True, web=True)
        elif self._testMethodName.startswith('test_endpoint_'):
            from flows import AWSWizard
            from test_endpoint_rule import Inventory, bind_endpoint
            self.endpoint = Inventory()
            with patch.object(AWSWizard, 'service_access', bind_endpoint(self.endpoint)):
                self.root = export_tls(self.folder)
            stack.enter_context(patch('core.AWS.read', self.endpoint.read))
        else:
            self.root = export_tls(self.folder, new_zone=self._testMethodName in ('test_new_private_zone', 'test_reconcile_new_private_zone',
                    'test_recover_pinned_legacy_transfer', 'test_remove_failed_first_transfer',
                    'test_seven_stage_reverse', 'test_previous_six_stage_receipts'))
        if self._testMethodName == 'test_previous_six_stage_receipts':
            # Prior exports also contained an administrator-only console-init
            # directory. Its presence must never authorize a new delivery.
            from hashlib import sha256
            from test_ec2_access import legacy_iam
            legacy_iam(self.root)
            contract = self.root / 'delivery.json'
            previous = read(contract)
            del previous['console_init_sha256']
            del previous['removal_sha256']
            (self.folder / 'state/records/TERRAFORM-REMOVAL.md').unlink()
            contract.write_text(json.dumps(previous))
            (self.folder / 'state/records/delivery.sha256').write_text(sha256(contract.read_bytes()).hexdigest())
        self.ui = Mock()
        self.ui.confirm_dialog.return_value = True
        self.ui.choose.side_effect = lambda title, fetch, *a, **kw: fetch()[0]
        self.init, self.applied, self.plans = [], [], {}
        self.mutate = lambda stage, plan: None
        self.pause = None
        for name in ['socket.create_connection', 'subprocess.Popen'] + ([] if self.endpoint else ['core.AWS.read']):
            stack.enter_context(patch(name, side_effect=unexpected))
        stack.enter_context(patch('setup.UI', return_value=self.ui))
        stack.enter_context(patch('shutil.which', return_value='/fixture'))
        stack.enter_context(patch('native_terraform_lifecycle._runner', side_effect=self.runner))
        def check(d):
            return preflight(d, query=lambda x: (True, version(*inspect_package(x)[:2])))
        stack.enter_context(patch('native_terraform_check.preflight', side_effect=check))
        stack.enter_context(patch.dict(lifecycle.__kwdefaults__, dependency_check=check))
        self.account = stack.enter_context(patch('verification_runners.account'))
        self.key = stack.enter_context(patch('native_console_key.prepare'))
        stack.enter_context(patch('native_console_key.public_value', return_value='ssh-ed25519 ' + KEY))
        stack.enter_context(patch('native_runtime_iam.ready'))
        stack.enter_context(patch('native_terraform_foundation.installed_group', return_value='sg-12345678'))
        self.app = 'new'
        actual_receipt = self._testMethodName in ('test_seven_stage_reverse', 'test_web_seven_stage_reverse')
        if not actual_receipt:
            stack.enter_context(patch('native_terraform_ec2_bootstrap.bootstrap_status', side_effect=lambda _: self.app))
        def observe(*a, **kw):
            self.app = 'completed'
            return 0
        if actual_receipt:
            self.check_api = stack.enter_context(patch('final_deployment.wait_for_console_metadata'))
        else:
            stack.enter_context(patch('native_terraform_ec2_bootstrap.observe_console', side_effect=observe))
        stack.enter_context(patch('native_terraform_ec2_bootstrap._runner', side_effect=self.runner))
        stack.enter_context(patch('native_console_host.deliver', side_effect=unexpected))
        def pin(ui, path, launch, info):
            line = launch['PublicIp'] + ' ssh-ed25519 ' + KEY + '\n'
            private(path / '.console-known-hosts', line.encode())
            return line
        stack.enter_context(patch('native_console_host.pin', side_effect=pin))
        self.transfer = stack.enter_context(patch('native_transfer_pin.connection_pin', return_value=None))
        stack.enter_context(patch('native_console_init.delivery_agent', side_effect=lambda _: nullcontext('fake')))
        stack.enter_context(patch('native_terraform_ec2_bootstrap.console_connection',
                                  return_value=nullcontext('http://127.0.0.1:18080')))
        self.verify = stack.enter_context(patch('verification_flow.verify', return_value=0))
        stack.enter_context(patch('verification_flow.ready'))

    def runner(self, stage, control, *args):
        name = stage.name
        ingress = name == 'console' and self.endpoint

        def run(args, timeout):
            self.assertNotIn('-auto-approve', args)
            if args[0] == 'output' and name == 'console':
                return json.dumps(read(stage / 'terraform.tfstate')['outputs']).encode()
            if args[0] == 'init' and name == 'console-init':
                self.assertIn('-backend=false', args)
                return b''
            if args[0] == 'init':
                self.init.append(name)
                pin = inspect_package(stage)[:2]
                (stage / '.terraform.lock.hcl').write_text(lock(*pin))
                (stage / '.terraform/providers/registry.terraform.io' / pin[0] / pin[1]).mkdir(parents=True)
            elif args[0] == 'plan':
                self.assertNotIn('-destroy', args)
                if self.pause == name:
                    raise NativeError('Unavailable')
                path = Path(next(a[5:] for a in args if a.startswith('-out=')))
                inputs = Path(next(a.split('=', 1)[1] for a in args if a.startswith('-var-file=')))
                if name == 'console-init':
                    from hashlib import sha256
                    host = dict(host='8.8.8.8', instance='i-abcdef', host_key='ssh-ed25519 ' + KEY,
                                digest=sha256((stage.parent.parent / 'secrets/console/runtime.env').read_bytes()).hexdigest())
                    if 'transfer_host_key' in read(inputs):
                        host['transfer_host_key'] = read(inputs)['transfer_host_key']
                    row = dict(mode='managed', address='terraform_data.delivery', provider_name='terraform.io/builtin/terraform',
                               change=dict(actions=['create'], before=None, after=dict(triggers_replace=host)))
                    addr = dict(kind='resource', mode='managed', type='terraform_data', name='delivery',
                                to_display='terraform_data.delivery')
                    checks = [dict(address=addr, status='pass', instances=[dict(
                        address={'to_display': 'terraform_data.delivery'}, status='pass')])]
                    self.plans[name] = dict(applyable=True, resource_changes=[row], checks=checks,
                                            variables={k: dict(value=v) for k, v in read(inputs).items()})
                else:
                    self.plans[name] = synthetic_plan(stage, read(inputs))
                private(path, name.encode())
                if ingress or name == 'console-init':
                    from zipfile import ZipFile
                    with ZipFile(path, 'w') as archive:
                        for member in ('tfstate', 'tfplan', 'tfstate-prev'):
                            archive.writestr(member, b'')
                        archive.writestr('tfconfig/modules.json', '[{"Key":"","Dir":"."}]')
                        archive.write(stage / 'main.tf.json', 'tfconfig/m-/main.tf.json')
                        if ingress:
                            archive.write(stage / '.terraform.lock.hcl', '.terraform.lock.hcl')
                        else:
                            archive.writestr('.terraform.lock.hcl', b'')
                    if ingress:
                        self.saved_console = path.read_bytes()
                    else:
                        self.saved_init = path.read_bytes()
            elif args[0] == 'show':
                plan = self.plans[name]
                self.mutate(name, plan)
                return json.dumps(plan).encode()
            elif args[0] == 'apply':
                self.assertEqual(Path(args[-1]).read_bytes(), self.saved_console if ingress else self.saved_init if name == 'console-init' else name.encode())
                self.assertEqual(Path(args[-1]).parent, stage / CONTROL)
                self.applied.append(name)
                state = {}
                if name == 'console':
                    state = dict(outputs={k: dict(value=v, sensitive=False) for k, v in dict(
                        instance_id='i-abcdef', private_ip='10.0.0.2', public_ip='8.8.8.8', data_volume_id='vol-ab').items()})
                if name == 'runtime-iam':
                    info = read(stage.parent / 'delivery.json')
                    state = dict(outputs={k + '_profile': dict(value='arn:aws:iam::' + info['account'] +
                                  ':instance-profile/' + v) for k, v in info['runtime_iam']['names'].items()})
                if name == 'cluster-sg':
                    state = dict(outputs={'group_id': dict(value='sg-12345678')})
                if name == 'console-init':
                    state = dict(resources=[dict(mode='managed', type='terraform_data', name='delivery',
                                                 instances=[dict(attributes=dict(id='receipt'))])])
                if name == 'dns':
                    from test_native_private_zone import state_for
                    state = state_for(read(stage.parent / 'delivery.json'))
                if name == 'data':
                    bucket = read(stage / 'ordinary.auto.tfvars.json')['ordinary']['name']
                    state = dict(outputs=dict(bucket_name=dict(value=bucket)))
                if name in ('console', 'runtime-iam'):
                    resources = []
                    for row in self.plans[name]['resource_changes']:
                        kind, label = row['address'].split('.')
                        attrs = dict(row['change']['after'], id=row['address'], unique_id=row['address'],
                                     policy_id=row['address'], key_pair_id='key-abcd1234')
                        resources.append(dict(mode='managed', type=kind, name=label,
                                              instances=[dict(attributes=attrs)]))
                    if name == 'runtime-iam' and info['runtime_iam'].get('group_output'):
                        from test_ec2_access import group_lookup
                        resources.append(group_lookup())
                    state['resources'] = resources
                private(stage / 'terraform.tfstate', json.dumps(state).encode())
            elif args[:2] == ['state', 'list']:
                if name == 'console-init':
                    return '\n'.join(['terraform_data.delivery'] + ['data.terraform_remote_state.' + item
                                for item in ('data', 'cluster-sg', 'runtime-iam', 'console', 'dns')
                                if (stage.parent / item).exists()]).encode()
                return '\n'.join([r['address'] for r in self.plans[name]['resource_changes']] +
                                 (sorted(READS) if ingress else []) +
                                 (['data.terraform_remote_state.cluster'] if name == 'runtime-iam'
                                  and 'data' in read(stage / 'main.tf.json') else [])).encode()
            else:
                self.fail('Unexpected operation')
        return run

    def deploy(self, *options):
        with redirect_stdout(StringIO()):
            return main(['--deploy-from', str(self.folder), '--with-verification', *options])

    def _failed_legacy_transfer(self):
        from hashlib import sha256
        from native_operator_init import render
        from native_console_init import reads
        from native_terraform_lifecycle import _read_journal
        stage = self.root / 'console-init'
        info = read(self.root / 'delivery.json')
        digest = sha256((self.folder / 'secrets/console/runtime.env').read_bytes()).hexdigest()
        old = render(self.root, info, digest, legacy=True).encode()
        (stage / 'main.tf.json').write_bytes(old)
        info['console_init_sha256'] = sha256(old).hexdigest()
        content = json.dumps(info).encode()
        (self.root / 'delivery.json').write_bytes(content)
        (self.folder / 'state/records/delivery.sha256').write_text(sha256(content).hexdigest())
        run = self.runner
        def failed(child, *args):
            execute = run(child, *args)
            def inject(cmd, timeout):
                if cmd[0] == 'apply' and child == stage:
                    target = self.plans['console-init']['resource_changes'][0]['change']['after']['triggers_replace']
                    rows = [dict(mode='data', type='terraform_remote_state', name=x.split('.')[-1])
                            for x in reads(stage)]
                    rows.append(dict(mode='managed', type='terraform_data', name='delivery',
                                     provider='provider["terraform.io/builtin/terraform"]',
                                     instances=[dict(status='tainted', attributes=dict(
                                         id='12345678-abcd-abcd-1234-123456789abc', triggers_replace=dict(value=target)))]))
                    private(stage / 'terraform.tfstate', json.dumps(dict(version=4, resources=rows)).encode())
                    raise NativeError('SSH host key mismatch')
                return execute(cmd, timeout)
            return inject
        with patch('native_terraform_lifecycle._runner', side_effect=failed):
            self.assertEqual(self.deploy(), 1)
        self.assertIn('SSH host key mismatch', str(self.ui.explain.call_args_list))
        self.assertEqual(self.applied, self.stages[:-2])
        record = _read_journal(stage / CONTROL)
        self.assertEqual(record['stage'], 'uncertain')
        self.transfer.return_value = 'ecdsa-sha2-nistp256 ' + 'A' * 139 + '='
        return stage, record

    def test_recover_pinned_legacy_transfer(self):
        from native_transfer_pin import OVERRIDE
        from zipfile import ZipFile
        from native_terraform_bundle import _status
        from test_native_private_zone import inventory
        self.stages = ['data', 'dns', *self.stages[1:]]
        with patch('core.AWS.read', side_effect=inventory(read(self.root / 'delivery.json'))):
            stage, record = self._failed_legacy_transfer()
        original = stage / CONTROL / record['plan_file']
        before = original.read_bytes()
        runner = self.runner
        def retry(child, *args):
            execute = runner(child, *args)
            def inject(cmd, timeout):
                result = execute(cmd, timeout)
                if child == stage and cmd[0] == 'plan':
                    self.assertTrue((stage / OVERRIDE).exists())
                    path = Path(next(a[5:] for a in cmd if a.startswith('-out=')))
                    with ZipFile(path, 'a') as archive:
                        archive.write(stage / OVERRIDE, 'tfconfig/m-/' + OVERRIDE)
                    self.saved_init = path.read_bytes()
                    plan = self.plans['console-init']
                    plan.update(complete=True, errored=False)
                    row, = plan['resource_changes']
                    row.update(action_reason='replace_because_tainted')
                    row['change'].update(actions=['delete', 'create'], before=dict(
                        row['change']['after'], id='12345678-abcd-abcd-1234-123456789abc'))
                return result
            return inject
        self.ui.confirm_dialog.reset_mock()
        with patch('native_terraform_lifecycle._runner', side_effect=retry), redirect_stdout(StringIO()), \
                patch('core.AWS.read', side_effect=inventory(read(self.root / 'delivery.json'))):
            code = main(['--lang', 'zh-CN', '--deploy-from', str(self.folder)])
        self.assertEqual(code, 0, str(self.ui.explain.call_args_list)[-500:])
        self.assertEqual(self.applied, self.stages)
        self.ui.confirm_dialog.assert_called_once()
        self.assertIn('失败的本地回执', str(self.ui.confirm_dialog.call_args_list))
        self.verify.assert_not_called()
        self.assertEqual(_status(stage), 'installed')
        self.assertEqual(original.read_bytes(), before)
        self.assertEqual(read(stage / CONTROL / 'failed-first-delivery.json')['journal'], record)
        self.assertFalse((stage / OVERRIDE).exists())
        self.assertEqual([c.kwargs['retry'] for c in self.transfer.call_args_list], [False, True, True])

    def test_remove_failed_first_transfer(self):
        from test_native_private_zone import inventory
        from native_terraform_bundle import _status
        self.stages = ['data', 'dns', *self.stages[1:]]
        with patch('core.AWS.read', side_effect=inventory(read(self.root / 'delivery.json'))), redirect_stdout(StringIO()):
            stage, failed = self._failed_legacy_transfer()
            first = stage / CONTROL / failed['plan_file']
            original = first.read_bytes()
            self.transfer.side_effect = unexpected
            with patch('native_console_init.delivery_agent', side_effect=unexpected):
                self._run_cleanup(list(reversed(self.stages[1:-1])), partial=False, failed=failed)
            self.assertEqual(read(stage / CONTROL / 'failed-first-delivery.json')['journal'], failed)
            self.assertEqual(first.read_bytes(), original)
            self.assertEqual(_status(self.root / 'kafka'), 'new')
            self.assertEqual(self.applied, self.stages[:-2])

    def test_web_new_transfer_pin_persisted_and_tamper_rejected(self):
        from test_native_private_zone import inventory
        transfer = 'ecdsa-sha2-nistp256 ' + 'A' * 139 + '='
        self.transfer.return_value = transfer
        def mutate(name, plan):
            if name == 'console-init':
                plan['resource_changes'][0]['change']['after']['triggers_replace']['transfer_host_key'] = 'other'
        self.mutate = mutate
        with patch('core.AWS.read', side_effect=inventory(read(self.root / 'delivery.json'))):
            self.assertEqual(self.deploy(), 1)
        values = read(self.folder / 'state/records/console.public.json')
        self.assertEqual(values['transfer_host_key'], transfer)
        self.assertEqual(values['host_key'], 'ssh-ed25519 ' + KEY)
        self.assertEqual(self.applied, ['data', 'dns', 'cluster-sg', 'runtime-iam', 'console'])
        self.verify.assert_not_called()

    def test_no_resend_after_consumption_or_changed_receipt(self):
        from native_transfer_pin import UNSAFE
        stage, record = self._failed_legacy_transfer()
        self.transfer.side_effect = NativeError(UNSAFE)
        self.assertEqual(self.deploy(), 1)
        self.assertIn(UNSAFE, str(self.ui.explain.call_args_list))
        self.transfer.side_effect = unexpected
        (stage / CONTROL / record['plan_file']).write_bytes(b'changed')
        self.assertEqual(self.deploy(), 1)
        self.assertEqual(self.applied, self.stages[:-2])

    def test_changed_host_in_saved_receipt_never_applies(self):
        def change(name, plan):
            if name == 'console-init':
                plan['resource_changes'][0]['change']['after']['triggers_replace']['host'] = '1.1.1.1'
        self.mutate = change
        self.assertEqual(self.deploy(), 1)
        self.assertEqual(self.applied, self.stages[:-2])
        self.verify.assert_not_called()

    def test_initialization_template_is_pinned_before_approval(self):
        path = self.root / 'console-init/main.tf.json'
        path.write_text(path.read_text().replace('ec2-user', 'someone-else'))
        self.assertEqual(self.deploy(), 1)
        self.assertFalse(self.applied or self.init)
        self.ui.confirm_dialog.assert_not_called()

    def test_resume_after_delivery_does_not_repeat_it(self):
        self.pause = 'kafka'
        self.assertEqual(self.deploy(), 1)
        self.assertEqual(self.applied, self.stages[:-1])
        self.pause = None
        with patch('native_console_init.delivery_agent', side_effect=unexpected):
            self.assertEqual(self.deploy(), 0)
        self.assertEqual(self.applied, self.stages)

    def test_web_rejects_broader_browser_access(self):
        from test_native_private_zone import inventory
        def widen(name, plan):
            if name == 'console':
                row, = [r for r in plan['resource_changes'] if r['address'] == 'aws_security_group.console']
                web, = [r for r in row['change']['after']['ingress'] if r['from_port'] == 8080]
                web['cidr_blocks'] = ['0.0.0.0/0']
        self.mutate = widen
        with patch('core.AWS.read', side_effect=inventory(read(self.root / 'delivery.json'))):
            self.assertEqual(self.deploy(), 1)
        self.assertIn('console', self.plans)
        self.assertEqual(self.applied, ['data', 'dns', 'cluster-sg', 'runtime-iam'])
        self.verify.assert_not_called()

    def test_web_seven_stage_reverse(self):
        with patch('console_access.verified_web_origin', return_value='http://8.8.8.8:8080'):
            self._reverse(True)
        self.assertIn('http://8.8.8.8:8080/auth/login', str(self.ui.show.call_args_list))
        self.assertIn('TCP 22 and 8080', str(self.ui.confirm_dialog.call_args_list))
        self.assertEqual(self.plans['kafka']['variables']['console_endpoint']['value'], 'http://127.0.0.1:18080')

    def test_seven_stage_reverse(self):
        self._reverse(True)

    def test_previous_six_stage_receipts(self):
        self._reverse(False)

    def _reverse(self, modern):
        from native_terraform_bundle import bundle_lifecycle, _status
        from test_native_private_zone import inventory
        from native_terraform_lifecycle import validate_plan
        from copy import deepcopy
        from native_console_init import ADDRESS
        order = ['data', 'dns', 'cluster-sg', 'runtime-iam', 'console']
        if modern:
            order.append('console-init')
        order.append('kafka')
        removed = []
        def status(child):
            return 'destroyed' if child.name in removed else _status(child)

        def remove(ui, child, operation, *args, **kwargs):
            self.assertEqual(operation, 'uninstall')
            self.assertEqual(status(child), 'installed')
            if child.name == 'console-init':
                self.assertEqual(args[0], self.folder / 'state/records/console.public.json')
                plan = deepcopy(self.plans['console-init'])
                plan.update(format_version='1.2', complete=True, errored=False, planned_values={'root_module': {}},
                            configuration={'root_module': {}})
                change = plan['resource_changes'][0]['change']
                change.update(actions=['delete'], before=dict(change['after'], id='receipt'), after=None)
                plan['checks'][0].pop('instances')
                plan['checks'][0]['status'] = 'unknown'
                path = next((child / CONTROL).glob('*.tfplan'))
                validate_plan(json.dumps(plan), ADDRESS, 'delete', directory=child, saved_plan=path)
                plan['checks'][0]['instances'] = [{}]
                with self.assertRaises(NativeError):
                    validate_plan(json.dumps(plan), ADDRESS, 'delete', directory=child, saved_plan=path)
            removed.append(child.name)
            return 0

        def bundle(*a, **kw):
            return bundle_lifecycle(*a, invoke=remove, **kw)
        with patch('core.AWS.read', side_effect=inventory(read(self.root / 'delivery.json'))), redirect_stdout(StringIO()):
            self.assertEqual(main(['--deploy-from', str(self.folder)]), 0, self.ui.explain.call_args_list[-3:])
            self.assertEqual(self.applied, order)
            if modern:
                self.check_api.assert_called_once()
            with patch('native_terraform_delivery.bundle_lifecycle', side_effect=unexpected):
                self.assertEqual(main(['--check-ready-from', str(self.folder)]), 0)
            self.assertEqual(self.applied, order)
            if not modern:
                self.assertNotIn('TERRAFORM-REMOVAL.md', str(self.ui.mock_calls))
            with patch('native_terraform_bundle._status', side_effect=status), \
                    patch('native_terraform_lifecycle.lifecycle', side_effect=remove), \
                    patch('native_terraform_delivery.bundle_lifecycle', side_effect=bundle), \
                    patch('native_console_init.delivery_agent', side_effect=unexpected):
                self.assertEqual(main(['--cleanup-from', str(self.folder)]), 0, self.ui.explain.call_args_list[-3:])
            self.assertEqual(removed, list(reversed(order[1:])))
            self.assertEqual(_status(self.root / 'data'), 'installed')
            if not modern:
                self.assertFalse((self.root / 'console-init' / CONTROL).exists())

            self._run_cleanup(list(reversed(order[1:])), partial=not modern)

    def test_combined_cleanup_reviews_receipts_before_any_delete(self):
        from test_verification_access import Console
        from test_verification_local import ready
        from verification import Journal, fingerprint, private_folder
        from verification_access import Access
        from verification_client import topic_name
        from verification_runners import TEMPORARY
        from native_terraform_delivery import load
        self.assertEqual(self.deploy(), 0)
        self.info = load(self.root)
        client = Console(self)
        token = 'b' * 32
        path = private_folder(private_folder(self.root / 'verification-runs') / token)
        log = Journal(path, {})
        delivery = fingerprint(self.info)
        target = dict(ready(None, None, None, None, token), cluster_id=client.cluster)
        log.update(schema=1, run_id=token, delivery=delivery, config=TEMPORARY, ready=True, target=target,
                   binding=fingerprint([TEMPORARY, target, delivery]), phase='finished', pending=[],
                   listeners={}, cleanup='incomplete', environment='incomplete')
        access = Access(log, self.info, client, '/api/v1/instances/kf-test', '10.2.3.4')
        access.prepare('SASL_SSL', {})
        tid = 'z' * 22
        client.topics[tid] = dict(topicId=tid, name=topic_name(token, 'SASL_SSL'), system=False)
        access.receipt('topic-SASL_SSL', tid, create=True)
        log.update(listeners={'SASL_SSL': dict(phase='cleanup', status='failed', count=0,
                                               cleanup='incomplete', topic_id=tid)})
        client.changes.clear()
        self.verify.side_effect = verify_client
        with patch('verification_local.ssh_route'), patch('verification_flow.checked_output', return_value='kf-test'), \
                patch('verification_flow.console_client', side_effect=lambda *a: nullcontext(client)), \
                patch('verification_access.source', return_value='10.2.3.4'), \
                patch('verification_flow.ready', return_value=target), redirect_stdout(StringIO()):
            self._run_cleanup(list(reversed(self.stages[1:])), partial=False, client=client)
        self.assertFalse(client.users or client.grants or client.topics)
        self.assertEqual(read(path / 'report.json')['cleanup'], 'clean')

    def _run_cleanup(self, expected, *, partial, failed=None, client=None):
        # Use the CLI and real journal, saved plan, IAM, DNS and key checks.
        # Only replace Terraform's process. DNS cannot be planned until later.
        from copy import deepcopy
        from native_terraform_bundle import _status
        plans, files, deleted = {}, {}, []
        self.ui.forms = None
        def runner(child, control, *unused):
            name = child.name
            self.assertIn(name, expected)
            def run(args, timeout):
                if args[0] == 'plan':
                    self.assertIn('-destroy', args)
                    if name == 'dns':
                        self.assertEqual(deleted, expected[:-1])
                    path = Path(next(a[5:] for a in args if a.startswith('-out=')))
                    files[name] = path
                    private(path, self.saved_init if name == 'console-init' else ('remove-' + name).encode())
                    plan = plans[name] = deepcopy(self.plans[name])
                    plan.update(format_version='1.2', complete=True, errored=False,
                                planned_values={'root_module': {}}, configuration={'root_module': {}})
                    plan.setdefault('checks', [dict(status='pass')])
                    saved = {r['type'] + '.' + r['name']: r['instances'][0]['attributes']
                             for r in read(child / 'terraform.tfstate').get('resources', []) if r['mode'] == 'managed'}
                    if failed and name == 'console-init':
                        saved['terraform_data.delivery']['triggers_replace'] = saved['terraform_data.delivery']['triggers_replace']['value']
                    for row in plan['resource_changes']:
                        before = dict(row['change']['after'], **saved.get(row['address'], {}))
                        row['change'] = dict(actions=['delete'], before=before, after=None)
                elif args[0] == 'show':
                    if failed and name == 'console-init' and Path(args[-1]).name == failed['plan_file']:
                        return json.dumps(self.plans[name]).encode()
                    return json.dumps(plans[name]).encode()
                elif args[0] == 'apply':
                    self.assertEqual(Path(args[-1]), files[name])
                    self.assertEqual(name, expected[len(deleted)])
                    if client:
                        self.assertFalse(client.users or client.grants or client.topics)
                    private(child / 'terraform.tfstate', b'{"resources":[]}')
                    deleted.append(name)
                    if partial and name == 'kafka':
                        files['console'].write_bytes(b'changed after first apply')
                elif args[:2] != ['state', 'list']:
                    self.fail('Unexpected Terraform operation ' + args[0])
                return b''
            return run

        def cleanup(*options, code=0):
            start = len(self.ui.mock_calls)
            confirmations = self.ui.confirm_dialog.call_count
            self.ui.choose.side_effect = unexpected
            self.assertEqual(main(['--cleanup-from', str(self.folder), *options]), code,
                             self.ui.explain.call_args_list[-5:])
            self.assertEqual(self.ui.confirm_dialog.call_count - confirmations, 0 if options else 1)
            return str(self.ui.mock_calls[start:])

        with patch('native_terraform_lifecycle._runner', side_effect=runner):
            scope = cleanup('--preview')
            self.assertEqual(list(plans), [n for n in expected if n != 'dns'])
            if client:
                self.assertIn('First clean verification run', scope)
                self.assertFalse(client.changes)
                self.assertEqual(_status(self.root / 'kafka'), 'installed')
            else:
                self.assertIn('Private hosted zone', scope)
            self.assertIn('S3 bucket', scope)
            self.ui.confirm_dialog.return_value = False
            scope = cleanup()
            if failed:
                self.assertIn('Failed Console delivery receipt', scope)
                self.assertEqual(read(self.root / 'console-init' / CONTROL / 'journal.json'), failed)
            self.assertNotIn('iam/create-runtime-roles.json', scope)
            self.assertEqual(deleted, [])
            self.ui.confirm_dialog.return_value = True
            def change_plan(*a, **kw):
                files['cluster-sg'].write_bytes(b'changed at confirmation')
                return True
            self.ui.confirm_dialog.side_effect = change_plan
            cleanup(code=1)
            self.assertEqual(deleted, [])
            self.ui.confirm_dialog.side_effect = None
            if client:
                self.assertFalse(client.changes)
                def changed(*args, **kwargs):
                    client.wrong_id = True
                    return True
                self.ui.confirm_dialog.side_effect = changed
                cleanup(code=1)
                self.assertFalse(client.changes or deleted)
                self.ui.confirm_dialog.side_effect = None
                client.wrong_id = False
                client.timeout = True
                cleanup(code=1)
                self.assertFalse(deleted)
                self.assertEqual(_status(self.root / 'kafka'), 'installed')
                client.timeout = False
            if partial:
                cleanup(code=1)
                self.assertEqual(deleted, ['kafka'])
                self.assertEqual(_status(self.root / 'console'), 'installed')
            if self._testMethodName == 'test_web_seven_stage_reverse':
                scope = self._cleanup_with_dns_records(cleanup, deleted, expected)
            else:
                scope = cleanup()
            self.assertIn('Uninstall complete', scope)
            self.assertNotIn('no longer tracks', scope)
            self.assertEqual('Kafka cluster ' in scope, 'kafka' in expected and not partial)
            self.assertEqual(deleted, expected)
            self.assertTrue(all(_status(self.root / name) == 'destroyed' for name in expected))
            self.assertEqual(_status(self.root / 'data'), 'installed')

    def _cleanup_with_dns_records(self, cleanup, deleted, expected):
        # A running cluster has both numbered Console nodes and broker records.
        # Only a reviewed subset of the latter may outlive the Kafka root.
        from test_native_private_zone import inventory
        info = read(self.root / 'delivery.json')
        live = inventory(info)
        domain = info['private_zone']['name']
        cluster = 'kf-12345678'
        broker = '10-0-1-8-abc-' + cluster + '.' + domain
        console = '0-' + cluster + '.' + domain
        active = [broker, console]

        def lookup(service, action, *args):
            if service == 'ec2':
                self.assertEqual(action, 'describe-network-interfaces')
                return dict(NetworkInterfaces=[])
            data = live(service, action, *args)
            if 'kafka' in deleted and console in active:
                active.remove(console)
            if action == 'get-hosted-zone':
                data['HostedZone']['ResourceRecordSetCount'] += len(active)
            if action == 'list-resource-record-sets':
                data['ResourceRecordSets'].extend(dict(Name=n + '.', Type='A', TTL=60,
                         ResourceRecords=[dict(Value='10.0.1.8')]) for n in active)
            return data

        def retire(root, target, zone, rows, recheck, ui):
            self.assertEqual(deleted, expected[:-1])
            self.assertEqual(list(rows), [broker])
            recheck()
            active.clear()

        with patch('core.AWS.read', side_effect=lookup), \
                patch('native_dns_cleanup.identity', return_value=(cluster, {})), \
                patch('native_dns_cleanup._audit', return_value={broker: [('event', 'CREATE')]}), \
                patch('native_dns_cleanup._apply_records', side_effect=retire) as retire_tf:
            self.assertIn(broker, cleanup('--preview'))
            self.assertFalse(deleted)
            retire_tf.assert_not_called()
            self.ui.forms = Mock()
            def change(*a, **kw):
                active.append('unexpected.' + domain)
                return True
            self.ui.confirm_dialog.side_effect = change
            self.assertIn('DNS records changed', cleanup(code=1))
            self.assertFalse(deleted)
            retire_tf.assert_not_called()
            active.pop()
            self.ui.confirm_dialog.side_effect = None
            scope = cleanup()
            retire_tf.assert_called_once()
            self.assertIn(broker, scope)
            self.assertNotIn(console, scope)
            self.assertIn('listed above', self.ui.confirm_dialog.call_args.args[1])
            return scope

    def test_expired_login_precedes_review_and_initialization(self):
        self.account.side_effect = subprocess.CalledProcessError(
            255, ['aws'], stderr=b'Error when retrieving token from sso: Token has expired and refresh failed OPAQUE')
        self.assertEqual(self.deploy('--lang', 'zh-CN'), 1)
        self.ui.confirm_dialog.assert_not_called()
        self.key.assert_not_called()
        self.verify.assert_not_called()
        self.assertFalse(self.init or self.plans or self.applied)
        error = self.ui.show_error.call_args.args[1]
        self.assertIn('SSO', str(error))
        self.assertIn('aws sso login', str(error.recovery))
        self.assertIn('--deploy-from', str(error.recovery))
        log = (self.folder / 'automq-diagnostics.jsonl').read_text()
        self.assertIn('sso-expired', log)
        self.assertNotIn('OPAQUE', log + str(self.ui.mock_calls))

    def test_255_is_not_evidence_of_expired_sso(self):
        from native_terraform_delivery import identity_problem
        for message, code in [(b'unknown', 'identity-unknown'), (b'AccessDenied', 'denied'),
                              (b'ExpiredToken', 'session-expired'), (b'Unable to locate credentials', 'credentials'),
                              (b'Could not connect to the endpoint URL', 'sts-connection')]:
            error = subprocess.CalledProcessError(255, ['aws'], stderr=message + b' OPAQUE')
            result = identity_problem(error)
            self.assertEqual(result[0], code)
            self.assertNotIn('OPAQUE', str(result))
            self.assertNotIn('sso login', str(result))

    def test_identity_changed_after_approval_stops_before_plan(self):
        from verification_runners import AccountMismatch
        self.account.side_effect = [None, AccountMismatch()]
        self.assertEqual(self.deploy(), 1)
        self.ui.confirm_dialog.assert_called_once()
        self.assertEqual(self.init, self.providers)
        self.assertFalse(self.plans or self.applied)
        self.key.assert_not_called()
        self.assertIn('target-mismatch', (self.folder / 'automq-diagnostics.jsonl').read_text())

    def test_real_summary_in_both_languages_fits_narrow_terminal(self):
        from display import Display
        from rich.console import Console
        from rich.text import Text
        from rich.cells import cell_len
        for lang, width, tty in [('zh-CN', 54, True), ('en', 80, False)]:
            with self.subTest(lang=lang):
                stream = StringIO()
                terminal = Console(file=stream, width=width, force_terminal=tty, markup=False, highlight=False)
                keys = iter(['1', '1', 'b'])
                ui = UI(read=lambda *_: next(keys), show=Display(terminal))
                with patch('setup.UI', return_value=ui):
                    self.assertEqual(self.deploy('--lang', lang), 0)
                raw = stream.getvalue()
                self.assertEqual('\x1b' in raw, tty)
                rows = Text.from_ansi(raw).plain.splitlines()
                self.assertTrue(all(cell_len(line) <= width for line in rows))
                screen = ''.join(''.join(rows).split())
                for value in ('SASL_SSL', '9102–9103', 'S3', 'IAM', 'EBSWAL', '100', 'mTLS', ':summary'):
                    self.assertIn(value, screen)
                self.assertIn('aws_security_group.group', str(ui.step_views['summary']))
                self.assertNotIn('aws_security_group.group', screen)
        self.assertFalse(self.init or self.plans or self.applied)

    def test_port_ranges_preserve_source_protocol_and_gaps(self):
        from native_deployment_review import grouped_ports
        rules = [dict(protocol=proto, cidr_blocks=[source], from_port=p, to_port=p)
                 for proto, source, p in [('tcp', 'a', 12), ('tcp', 'a', 11), ('tcp', 'a', 9),
                                          ('udp', 'a', 10), ('tcp', 'b', 10)]]
        self.assertEqual(list(grouped_ports(rules)),
                         [('TCP', 'a', '9, 11–12'), ('UDP', 'a', '10'), ('TCP', 'b', '10')])

    def test_new_private_zone(self):
        from test_native_private_zone import inventory
        info = read(self.root / 'delivery.json')
        with patch('core.AWS.read', side_effect=inventory(info)), redirect_stdout(StringIO()):
            self.ui.confirm_dialog.return_value = False
            self.assertEqual(main(['--deploy-from', str(self.folder)]), 0)
            self.assertFalse(self.init or self.applied)
            self.ui.confirm_dialog.return_value = True
            self.ui.confirm_dialog.reset_mock()
            self.assertEqual(main(['--deploy-from', str(self.folder)]), 0, self.ui.explain.call_args_list[-4:])
            self.ui.confirm_dialog.assert_called_once()
            self.assertEqual(self.applied, ['data', 'dns', *self.stages[1:]])
            self.assertEqual(self.plans['runtime-iam']['variables']['zone_id']['value'], 'ZTEST123')
            self.assertEqual(self.plans['kafka']['variables']['prepared_compute_specs']['value']['dns_zone'], 'ZTEST123')
            self.verify.assert_not_called()

    def test_interactive_deploy_offers_verification_once_after_ready(self):
        # Use the plain terminal selector. Enter recommends verification but
        # the test identity and independent authorization still follow.
        choices = iter(['', '1'])
        lines = []
        self.ui.choose.side_effect = UI(read=lambda _: next(choices), show=lines.append).choose
        self.ui.section.side_effect = lines.append
        self.ui.confirm_dialog.side_effect = [True, True]
        output = StringIO()
        with redirect_stdout(output), patch('sys.stdin.isatty', return_value=True), \
                patch.object(output, 'isatty', return_value=True):
            self.assertEqual(main(['--lang', 'zh-CN', '--deploy-from', str(self.folder)]), 0)
            self.assertEqual(main(['--lang', 'zh-CN', '--check-ready-from', str(self.folder)]), 0)
            self.assertEqual(main(['--lang', 'zh-CN', '--deploy-from', str(self.folder)]), 0)
        question = '是否立即验证 Kafka 消息收发？'
        self.assertEqual(lines.count(question), 1)
        self.assertLess(next(i for i, line in enumerate(lines) if '部署成功' in line), lines.index(question))
        self.assertIn('立即验证（推荐）', str(lines))
        self.assertEqual(self.ui.confirm_dialog.call_count, 2)
        self.assertEqual(self.applied, self.stages)
        self.verify.assert_called_once()
        self.assertEqual(self.verify.call_args.args[3], LOCAL)
        self.assertEqual(self.verify.call_args.kwargs, dict(action='run', previous=None))

    def test_interactive_skip_does_not_read_client(self):
        import shlex
        self.ui.choose.side_effect = UI(read=lambda _: '2', show=lambda _: None).choose
        output = StringIO()
        with redirect_stdout(output), patch('sys.stdin.isatty', return_value=True), \
                patch.object(output, 'isatty', return_value=True), patch('verification_flow.local_runner') as runner:
            self.assertEqual(main(['--deploy-from', str(self.folder)]), 0)
        self.assertEqual(self.applied, self.stages)
        self.ui.confirm_dialog.assert_called_once()
        self.ui.choose.assert_called_once()
        runner.assert_not_called()
        self.verify.assert_not_called()
        command = shlex.split(self.ui.show.call_args.args[0])
        self.assertEqual(command[-4:], ['--lang', 'en', '--verify-from', str(self.folder)])
        self.assertFalse((self.root / 'verification-runs').exists())

    def test_interactive_check_failure_does_not_report_deployment_failure(self):
        self.verify.return_value = 1
        output = StringIO()
        with redirect_stdout(output), patch('sys.stdin.isatty', return_value=True), \
                patch.object(output, 'isatty', return_value=True):
            self.assertEqual(main(['--deploy-from', str(self.folder)]), 1)
        self.assertIn('Deployment succeeded.', output.getvalue())
        self.assertNotIn('Session result: Failed', output.getvalue())
        events = [json.loads(row) for row in (self.folder / 'automq-diagnostics.jsonl').read_text().splitlines()]
        self.assertEqual([e['outcome'] for e in events if e['event'] == 'post_deployment_verification'],
                         ['requested', 'failed'])
        self.assertEqual(self.applied, self.stages)
        self.verify.assert_called_once()

    def test_no_offer_until_kafka_is_ready(self):
        output = StringIO()
        with redirect_stdout(output), patch('sys.stdin.isatty', return_value=True), \
                patch.object(output, 'isatty', return_value=True), patch('verification_flow.ready', side_effect=TimeoutError):
            self.assertEqual(main(['--deploy-from', str(self.folder)]), 1)
        self.ui.choose.assert_not_called()
        self.assertIn('--check-ready-from', self.ui.show.call_args.args[0])
        self.assertNotIn('--deploy-from', str(self.ui.show.call_args_list))
        self.verify.assert_not_called()

    def test_default_deploy_never_consults_client(self):
        self.ui.choose.side_effect = unexpected
        (self.root / 'verification/runner.json').write_text('not a valid runner')
        with patch('verification_flow.deployment_choice', side_effect=unexpected), \
                patch('verification_flow.runner_config', side_effect=unexpected), \
                patch('verification_flow.review_client', side_effect=unexpected), \
                patch('verification_local.generated', side_effect=unexpected), \
                patch('verification_flow.ready') as ready, redirect_stdout(StringIO()):
            self.assertEqual(main(['--deploy-from', str(self.folder)]), 0)
        ready.assert_called_once()
        self.assertEqual(self.applied, self.stages)
        self.ui.confirm_dialog.assert_called_once()
        self.verify.assert_not_called()
        self.assertFalse((self.root / 'verification-runs').exists())

    def test_incomplete_client_cleanup_still_blocks_uninstall(self):
        run_id = 'a' * 32
        (self.root / 'verification-runs' / run_id).mkdir(parents=True)
        pending = Mock(data={'cleanup': 'pending'})
        with patch('verification.load_run', return_value=pending) as load_run, \
                patch('native_terraform_delivery.prerequisites', side_effect=unexpected), redirect_stdout(StringIO()):
            self.assertEqual(main(['--cleanup-from', str(self.folder)]), 1)
        load_run.assert_called_once()
        self.assertIn(run_id, str(self.ui.show.call_args))
        self.assertFalse(self.init or self.plans or self.applied)

    def test_endpoint_deploy_and_recheck_before_any_stage(self):
        self.endpoint.enis.append(dict(self.endpoint.enis[0], NetworkInterfaceId='eni-abcdef01'))
        self.assertEqual(self.deploy(), 1)
        self.assertFalse(self.init or self.applied)
        self.endpoint.enis.pop()
        self.assertEqual(self.deploy(), 0)
        self.assertEqual(self.applied, self.stages)
        self.ui.confirm_dialog.assert_called_once()
        note = self.ui.confirm_dialog.call_args.args[1]
        for text in (self.endpoint.group['GroupId'], self.endpoint.endpoint['VpcEndpointId'],
                     'TCP 443', 'new Console group', 'owner permits a separate rule', 'only this rule'):
            self.assertIn(text, note)

    def test_endpoint_decline_before_dependencies_or_cloud(self):
        rule = json.loads((self.root / 'permissions.json').read_text())['deployment']['endpoint_rule']
        self.assertTrue(rule['requires_separate_rule_authorization'])
        self.assertEqual(rule['endpoint'], self.endpoint.endpoint['VpcEndpointId'])
        self.assertEqual(rule['target'], self.endpoint.group['GroupId'])
        self.assertEqual(rule['tcp'], 443)
        # Check the exported graph independently of configure() and synthetic_plan().
        resources = read(self.root / 'console/main.tf.json')['resource']
        group = resources['aws_security_group']['console']
        self.assertEqual(group['name'], '${var.ordinary.group_plan.name}')
        variables = read(self.root / 'console/ordinary.auto.tfvars.json')['ordinary']
        self.assertEqual(variables['group_plan']['name'], rule['source'])
        self.assertEqual(resources['aws_instance']['console']['vpc_security_group_ids'],
                         ['${aws_security_group.console.id}'])
        rules = resources['aws_vpc_security_group_ingress_rule']
        self.assertEqual(set(rules), {'console_https'})
        ingress = rules['console_https']
        self.assertEqual(ingress['security_group_id'], self.endpoint.group['GroupId'])
        self.assertEqual(ingress['referenced_security_group_id'], '${aws_security_group.console.id}')
        self.assertEqual((ingress['ip_protocol'], ingress['from_port'], ingress['to_port']), ('tcp', 443, 443))
        self.assertFalse({'cidr_ipv4', 'cidr_ipv6', 'prefix_list_id'} & ingress.keys())
        self.assertEqual(set(resources['aws_security_group']), {'console'})
        self.assertNotIn('aws_vpc_endpoint', resources)
        self.assertEqual(resources['aws_instance']['console']['depends_on'],
                         ['aws_vpc_security_group_ingress_rule.console_https'])
        self.ui.confirm_dialog.return_value = False
        self.assertEqual(self.deploy('--lang', 'zh-CN'), 0)
        self.ui.confirm_dialog.assert_called_once()
        note = self.ui.confirm_dialog.call_args.args[1]
        for text in (rule['source'], rule['target'], 'TCP 443', '管理方允许单独维护', '仅从端点组撤销'):
            self.assertIn(text, note)
        self.assertFalse(self.init or self.plans or self.applied)
        self.key.assert_not_called()

    def test_endpoint_changes_after_plan_stop_before_apply(self):
        seen = []
        def change(stage, plan):
            if stage == 'console':
                seen.append(True)
                if len(seen) == 2:
                    self.endpoint.endpoint['PrivateDnsEnabled'] = False
        self.mutate = change
        self.assertEqual(self.deploy(), 1)
        self.assertEqual(len(seen), 2)
        self.assertEqual(self.applied, self.stages[:3])

    def test_shared_roots_one_decision_and_local_check(self):
        self.assertEqual(self.deploy(), 0)
        self.assertEqual(self.account.call_count, 2)
        self.assertEqual(self.init, self.providers)
        self.assertEqual(self.applied, self.stages)
        self.ui.confirm_dialog.assert_called_once()
        note = self.ui.confirm_dialog.call_args.args[1]
        summary = self.ui.set_step_info.call_args.args[0]
        for name in self.stages:
            self.assertTrue(any(line.startswith(name + ' × ') for line in summary))
        self.assertNotIn(' × ', note)
        self.assertIn('1 Console instance', note)
        self.assertIn('Kafka cluster (3 reserved nodes)', note)
        self.assertIn('Dedicated S3 bucket', note)
        self.verify.assert_called_once()
        self.assertEqual(self.verify.call_args.args[3], LOCAL)
        messages = str(self.ui.explain.call_args_list)
        self.assertEqual(messages.count('.tfplan'), 0)
        self.assertIn('--terraform-native-status', messages)
        with redirect_stdout(StringIO()):
            self.assertEqual(main(['--terraform-native-status', str(self.root)]), 0)
        artifacts = [str(path) for path in self.root.glob('*/' + CONTROL + '/plan-*.tfplan')]
        self.assertEqual(len(artifacts), len(self.stages))
        for path in artifacts:
            self.ui.show.assert_any_call(path)
        self.assertNotIn('PRIVATE KEY', messages)

    def test_shared_roots_temporary_access_is_part_of_final_authorization(self):
        from verification_runners import TEMPORARY
        self.ui.choose.side_effect = lambda title, fetch, *a, **kw: next(
            (r for r in fetch() if r[0] == 'temporary'), fetch()[0])
        self.ui.confirm_dialog.return_value = False
        self.assertEqual(self.deploy(), 0)
        self.assertFalse(self.applied or self.init)
        self.verify.assert_not_called()
        self.ui.confirm_dialog.return_value = True
        self.assertEqual(self.deploy(), 0)
        self.assertEqual(self.ui.confirm_dialog.call_count, 2)
        self.assertIn('temporary SASL user', self.ui.confirm_dialog.call_args.args[1])
        self.assertEqual(self.applied, self.stages)
        self.assertEqual(self.verify.call_args.args[3], TEMPORARY)

    def test_decline_before_dependencies_or_cloud(self):
        self.ui.confirm_dialog.return_value = False
        self.assertEqual(self.deploy(), 0)
        self.ui.confirm_dialog.assert_called_once()
        self.account.assert_called_once()  # Read-only early check only.
        self.key.assert_not_called()
        self.assertFalse(self.init or self.plans or self.applied)
        self.verify.assert_not_called()

    def test_wider_network_stops_then_fresh_review_only_remaining(self):
        def widen(name, plan):
            if name == 'cluster-sg':
                plan['resource_changes'][0]['change']['after']['ingress'][0]['cidr_blocks'] = ['0.0.0.0/0']
        self.mutate = widen
        self.assertEqual(self.deploy(), 1)
        self.assertEqual(self.applied, ['data'])
        self.verify.assert_not_called()
        self.ui.confirm_dialog.return_value = False
        self.assertEqual(self.deploy(), 0)
        self.assertEqual(self.ui.confirm_dialog.call_count, 2)
        self.assertNotIn('Dedicated S3 bucket', self.ui.confirm_dialog.call_args.args[1])
        self.assertNotIn('data ×', str(self.ui.set_step_info.call_args.args[0]))
        self.assertEqual(self.applied, ['data'])

    def test_second_read_changed_stops_before_apply(self):
        calls = []
        def drift(name, plan):
            calls.append(name)
            if len(calls) == 3:
                plan['resource_drift'] = [dict(address='aws_s3_bucket.data')]
        self.mutate = drift
        self.assertEqual(self.deploy(), 1)
        self.assertEqual(calls, ['data'] * 3)
        self.assertEqual(self.applied, [])
        self.verify.assert_not_called()


    def test_resume_after_interruption_rechecks_remaining_stages_in_chinese(self):
        self.pause = 'runtime-iam'
        self.assertEqual(self.deploy('--lang', 'zh-CN'), 1)
        self.assertEqual(self.applied, self.stages[:2])
        self.pause = None
        self.assertEqual(self.deploy('--lang', 'zh-CN'), 0)
        self.assertEqual(self.applied, self.stages)
        self.assertEqual(self.init, self.providers)
        self.assertEqual(self.ui.confirm_dialog.call_count, 2)
        last = self.ui.confirm_dialog.call_args
        self.assertEqual(last.kwargs['accept'], '确认部署并验收')
        summary = self.ui.set_step_info.call_args.args[0]
        self.assertNotIn('cluster-sg ×', str(summary))
        self.assertIn('runtime-iam × 8', summary)
        self.assertNotIn(' × ', last.args[1])
        self.assertNotIn('Kafka 安全组', last.args[1])
        self.assertNotIn('S3', last.args[1])
        self.assertIn('1 台 Console', last.args[1])
        self.assertIn('预留 3 个节点', last.args[1])
        self.assertIn('2 套', last.args[1])
        self.verify.assert_called_once()

    def test_deploy_only_does_not_authorize_verification_or_a_second_deployment(self):
        self.ui.choose.side_effect = lambda title, fetch, *a, **kw: fetch()[1]
        output = StringIO()
        with patch('verification_flow.offer_after_deployment') as offer, patch('sys.stdin.isatty', return_value=True), \
                redirect_stdout(output), patch.object(output, 'isatty', return_value=True):
            command = ['--deploy-from', str(self.folder)]
            self.assertEqual(main([*command, '--with-verification']), 0)
            self.verify.assert_not_called()
            self.assertEqual(main(command), 0)
        offer.assert_not_called()
        self.assertEqual(self.applied, self.stages)
        self.ui.confirm_dialog.assert_called_once()
        self.assertEqual(self.ui.confirm_dialog.call_args.kwargs['accept'], 'Deploy')
        self.verify.assert_not_called()

        # Explicitly requesting verification again on an installed deployment
        # requires its own consent. Declining must not reapply or start a client.
        self.ui.confirm_dialog.return_value = False
        self.assertEqual(main([*command, '--with-verification']), 0)
        self.assertEqual(self.ui.confirm_dialog.call_count, 2)
        self.assertEqual(self.ui.confirm_dialog.call_args.args[0], 'Start an independent client check?')
        self.assertEqual(self.applied, self.stages)
        self.verify.assert_not_called()

    def test_no_permission_for_an_unexpected_resource(self):
        def extra(name, plan):
            plan['resource_changes'].append(dict(address='aws_security_group.extra', mode='managed',
                                                  change={'actions': ['create']}))
        self.mutate = extra
        self.assertEqual(self.deploy(), 1)
        self.assertFalse(self.applied)
        self.verify.assert_not_called()

    def test_route53_timeout_and_uncertain_restart_never_repeat_apply(self):
        from native_terraform_lifecycle import Route53ConnectTimeout, JOURNAL
        runner = self.runner
        attempts = []

        def fail_kafka(stage, control, *args):
            run = runner(stage, control, *args)

            def checked(command, timeout):
                if stage.name == 'kafka' and command[0] == 'apply':
                    attempts.append('apply')
                    raise Route53ConnectTimeout('OPAQUE')
                return run(command, timeout)
            return checked

        journal = self.root / 'kafka' / CONTROL / JOURNAL
        with patch('native_terraform_lifecycle._runner', side_effect=fail_kafka):
            self.assertEqual(self.deploy('--lang', 'zh-CN'), 1)
            self.assertEqual(read(journal)['stage'], 'uncertain')
            saved = journal.read_bytes()
            screen = str(self.ui.mock_calls)
            self.assertIn('TCP 443 端口超时', screen)
            self.assertIn('来自 Console', screen)
            self.assertNotIn('OPAQUE', screen)
            self.ui.reset_mock()
            self.assertEqual(self.deploy(), 1)
            screen = str(self.ui.mock_calls)
            self.assertIn('GetHostedZone', screen)
            self.assertIn('Do not resubmit', screen)
            self.assertNotIn('The connection to the Route 53 API timed out', screen)
            self.ui.confirm_dialog.assert_not_called()
            self.assertEqual(journal.read_bytes(), saved)
            self.assertEqual(attempts, ['apply'])
            self.assertEqual(self.applied, self.stages[:-1])
            self.verify.assert_not_called()
        log = (self.folder / 'automq-diagnostics.jsonl').read_text()
        self.assertIn('route53-connect-timeout', log)
        self.assertNotIn('OPAQUE', log)

    def test_uncertain_first_create_read_only_review_and_tamper_guards(self):
        from native_terraform_lifecycle import JOURNAL
        from native_kafka_recovery import inspect_attempt
        stage = self.root / 'kafka'
        runner = self.runner
        calls = []

        def failed(stage, control, *args):
            run = runner(stage, control, *args)

            def checked(command, timeout):
                if stage.name == 'kafka' and command[0] == 'apply':
                    calls.append('apply')
                    private(stage / 'terraform.tfstate', b'{"version":4,"resources":[],"outputs":{}}')
                    raise NativeError('connection timeout')
                return run(command, timeout)
            return checked

        with patch('native_terraform_lifecycle._runner', side_effect=failed):
            self.assertEqual(self.deploy(), 1)
        journal = stage / CONTROL / JOURNAL
        saved = journal.read_bytes()
        plan = stage / CONTROL / read(journal)['plan_file']
        original = inspect_attempt(self.root)
        self.ui.reset_mock()
        with patch('native_terraform_lifecycle._runner', side_effect=unexpected), redirect_stdout(StringIO()):
            self.assertEqual(main(['--terraform-native-status', str(self.root)]), 1)
            self.assertIn(original, str(self.ui.mock_calls))
            # Restarting, even after a local review, never resubmits.
            self.assertEqual(self.deploy(), 1)
            self.assertEqual(inspect_attempt(self.root), original)
            log = self.folder / 'automq-diagnostics.jsonl'
            events = log.read_bytes()
            apply, = [line for line in events.splitlines(keepends=True)
                      if json.loads(line).get('stage') == 'kafka' and json.loads(line).get('action') == 'apply']
            for ambiguous in (events.replace(apply, b''), events + apply):
                private(log, ambiguous)
                with self.assertRaises(ValueError):
                    inspect_attempt(self.root)
            private(log, events)
            self.ui.confirm_dialog.assert_not_called()
            for path, replacement in (
                    (plan, b'changed'),
                    (self.folder / 'state/records/native-kafka-inputs.json', b'{}'),
                    (stage / '.terraform.lock.hcl', b'changed'),
                    (self.root / 'runtime-iam/terraform.tfstate', b'changed'),
                    (stage / 'terraform.tfstate', b'{"version":4,"resources":[{}],"outputs":{}}')):
                with self.subTest(field=path.name):
                    old = path.read_bytes()
                    private(path, replacement)
                    with self.assertRaises((ValueError, NativeError)):
                        inspect_attempt(self.root)
                    private(path, old)
            private(stage / CONTROL / 'plan-00000000000000000000000000000000.tfplan', b'other')
            with self.assertRaises(ValueError):
                inspect_attempt(self.root)
            self.assertEqual(journal.read_bytes(), saved)
            self.assertEqual(calls, ['apply'])
            self.verify.assert_not_called()

    def test_reconcile_new_private_zone(self):
        from test_native_private_zone import inventory
        self.stages = ['data', 'dns', *self.stages[1:]]
        info = read(self.root / 'delivery.json')
        with patch('core.AWS.read', side_effect=inventory(info)):
            self._reconcile(info)

    def test_reconcile_one_prewrite_rejection_then_only_kafka(self):
        self._reconcile()

    def _reconcile(self, zone_info=None):
        from native_kafka_recovery import inspect_attempt, prepare_after_rejection
        from native_terraform_lifecycle import JOURNAL
        import time
        stage = self.root / 'kafka'
        control = stage / CONTROL

        def fail(stage, control, *args):
            run = self.runner(stage, control, *args)
            def checked(command, timeout):
                if stage.name == 'kafka' and command[0] == 'apply':
                    private(stage / 'terraform.tfstate', b'{"version":4,"resources":[],"outputs":{}}')
                    raise NativeError('unconfirmed')
                return run(command, timeout)
            return checked

        with patch('native_terraform_lifecycle._runner', side_effect=fail):
            self.assertEqual(self.deploy(), 1)
        self.assertEqual(self.applied, self.stages[:-1])
        pin = inspect_attempt(self.root)
        original = (control / JOURNAL).read_bytes()
        proof = dict(version='8.4.13', fingerprint=pin, posts=1, stack=[1]*6, trace_sha256='b'*64,
                     request=dict(trace='b'*64, http=500, path=True, handler=True, name=True,
                                  ec2=True, nodes=True, dns_matched=True, sg_matched=True,
                                  region_absent=True, vpc_absent=True, time=int(time.time()*1000), ms=120))
        client = Mock(credentials=('fixture', 'fixture'))
        client.request.return_value = dict(pageNum=1, total=0, list=[])
        def read_cloud(args, *a):
            if 'describe-network-interfaces' in args:
                return dict(NetworkInterfaces=[])
            if 'describe-instances' in args:
                return dict(Reservations=[])
            self.fail('unexpected request')
        def recover(data):
            return prepare_after_rejection(self.root, fingerprint=pin, inspect_server=lambda: data)
        with patch('verification_flow.console_client', return_value=nullcontext(client)), \
                patch('native_terraform_lifecycle.preflight', return_value=('metadata_matches', {})), \
                patch('verification_runners.read', side_effect=read_cloud), patch('cleanup.CMP', return_value=client):
            for change in (dict(posts=2), dict(version='unknown'), dict(trace_sha256='c'*64),
                           dict(stack=[1]*5), dict(fingerprint='d'*64),
                           dict(request=dict(proof['request'], sg_matched=False))):
                with self.assertRaises(ValueError):
                    recover(dict(proof, **change))
            for page in (dict(total=0, list=[]), dict(pageNum=1, total=1, list=[{}])):
                client.request.return_value = page
                with self.assertRaises(ValueError):
                    recover(proof)
            client.request.return_value = dict(pageNum=1, total=0, list=[])
            self.assertEqual((control / JOURNAL).read_bytes(), original)
            if zone_info:
                from test_native_private_zone import inventory
                from native_private_zone import ZoneConflict
                with patch('core.AWS.read', side_effect=inventory(zone_info, owner='elsewhere')):
                    with self.assertRaises(ZoneConflict):
                        recover(proof)
                self.assertEqual((control / JOURNAL).read_bytes(), original)
            recover(proof)
            self.assertEqual(read(control / 'rejected-create.json')['original'].encode(), original)
            self.assertEqual(self.applied, self.stages[:-1])
            with self.assertRaises(ValueError):
                recover(proof)
            private(self.root / 'console/native-console-port.json', b'{"port":18080}')
            from native_terraform_lifecycle import _read_journal
            from wizard_diagnostics import FILENAME
            log = self.root.parent / FILENAME
            events = log.read_bytes()
            self.assertEqual(_read_journal(control)['stage'], 'planned_create')
            with log.open('ab') as out:
                out.write(b'{"event":"terraform_step","stage":"kafka","action":"apply"}\n')
            with self.assertRaises(ValueError):
                _read_journal(control)
            log.write_bytes(events)
            client.request.return_value = dict(pageNum=1, total=1, list=[{}])
            self.assertEqual(self.deploy(), 1)
            self.assertEqual(self.applied, self.stages[:-1])
            client.request.return_value = dict(pageNum=1, total=0, list=[])
            self.assertEqual(self.deploy(), 0)
            self.assertEqual(self.applied, self.stages)
            self.assertEqual(self.deploy(), 0)
            self.assertEqual(self.applied, self.stages)

    def test_vm_provider_computed_outputs_and_authentication_set(self):
        def provider(name, plan):
            if name == 'kafka':
                delta = plan['resource_changes'][0]['change']
                delta['after_unknown']['compute_specs'].update(
                    key_pair=True, kubernetes_namespace=True, kubernetes_service_account=True)
                methods = delta['after']['features']['security']['authentication_methods']
                self.assertEqual(len(methods), 2)
                methods[:] = reversed(plan['variables']['prepared_features']['value']['security']['authentication_methods'])
        self.mutate = provider
        self.assertEqual(self.deploy(), 0)
        self.assertEqual(self.applied, self.stages)
        self.verify.assert_called_once()

    def test_vm_provider_may_not_hide_configured_security_group(self):
        def change(name, plan):
            if name == 'kafka':
                delta = plan['resource_changes'][0]['change']
                delta['after_unknown']['compute_specs']['security_groups'] = True
        self.mutate = change
        self.assertEqual(self.deploy(), 1)
        self.assertEqual(self.applied, self.stages[:-1])

    def test_authentication_set_may_not_lose_a_method(self):
        def change(name, plan):
            if name == 'kafka':
                delta = plan['resource_changes'][0]['change']
                auth = delta['after']['features']['security']['authentication_methods']
                auth[1] = auth[0]
        self.mutate = change
        self.assertEqual(self.deploy(), 1)
        self.assertEqual(self.applied, self.stages[:-1])

    def test_kafka_nested_security_change_is_not_authorized(self):
        def extra(name, plan):
            if name == 'kafka':
                after = plan['resource_changes'][0]['change']['after']
                after['compute_specs']['security_groups'] = ['sg-ffffffff']
        self.mutate = extra
        self.assertEqual(self.deploy(), 1)
        self.assertEqual(self.applied, self.stages[:-1])
        self.verify.assert_not_called()
        self.assertIn('Stopped at kafka', str(self.ui.explain.call_args_list))

    def test_injected_iam_policy_cannot_reach_console(self):
        def change(name, plan):
            if name == 'runtime-iam':
                row = next(r for r in plan['resource_changes'] if r['address'] == 'aws_iam_role_policy.console')
                row['change']['after']['policy'] = '{}'
        self.mutate = change
        self.assertEqual(self.deploy(), 1)
        self.assertEqual(self.applied, self.stages[:2])
        self.verify.assert_not_called()

    def test_wrong_remote_group_cannot_grant_run_instances(self):
        def change(name, plan):
            if name == 'runtime-iam':
                self.assertNotIn('cluster_group_id', plan['variables'])
                row = next(r for r in plan['resource_changes'] if r['address'] == 'aws_iam_role_policy.console')
                after = row['change']['after']
                self.assertIn('security-group/sg-12345678', after['policy'])
                after['policy'] = after['policy'].replace('sg-12345678', 'sg-ffffffff')
        self.mutate = change
        self.assertEqual(self.deploy(), 1)
        self.assertEqual(self.applied, self.stages[:2])
        self.verify.assert_not_called()

    def test_changed_group_cannot_start_console(self):
        def replace(name, plan):
            if name == 'console':
                row = next(r for r in plan['resource_changes'] if r['address'] == 'aws_instance.console')
                row['change']['after']['vpc_security_group_ids'] = ['sg-ffffffff']
        self.mutate = replace
        self.assertEqual(self.deploy(), 1)
        self.assertEqual(self.applied, self.stages[:3])
        self.verify.assert_not_called()

    def test_s3_encryption_mismatch_stops_before_first_apply(self):
        def replace(name, plan):
            if name == 'data':
                rule = plan['resource_changes'][2]['change']['after']['rule'][0]
                rule['apply_server_side_encryption_by_default'][0]['sse_algorithm'] = 'aws:kms'
        self.mutate = replace
        self.assertEqual(self.deploy(), 1)
        self.assertFalse(self.applied)
        self.verify.assert_not_called()
