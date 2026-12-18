"""Installed EC2 package, synthetic local receipts. Never run Terraform or AWS."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from native_data_bucket import retirement_template
from native_terraform_delivery import load
from native_terraform_lifecycle import (NativeError, _control, _digest, _package, _write_journal,
                                        validate_plan)
from test_native_terraform_lifecycle import private
from test_verification_local import export_tls


class RemovalTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = export_tls(Path(cls.tmp.name).resolve() / 'trial')
        cls.info = load(cls.root)

    def test_retirement_is_separate_and_only_after_removal(self):
        data = self.root / 'data'
        main = data / 'main.tf.json'
        original = main.read_bytes()
        with patch('native_data_bucket.installed', return_value=True), \
                patch('native_terraform_bundle._status', return_value='installed') as status:
            with self.assertRaises(ValueError):
                retirement_template(self.root, self.info)
            status.return_value = 'destroyed'
            config = retirement_template(self.root, self.info)
            self.assertEqual(set(config), {'terraform', 'provider'})
            self.assertEqual(config['terraform']['backend'], {'local': {'path': str(data / 'terraform.tfstate')}})
            self.assertEqual(original, main.read_bytes())
            self.assertTrue(all(r['data']['lifecycle']['prevent_destroy']
                                for r in json.loads(original)['resource'].values()))
            with self.assertRaises(ValueError):
                retirement_template(self.root, dict(self.info, name='other'))

    def test_dedicated_web_console_removal(self):
        root = export_tls(Path(self.tmp.name).resolve() / 'web', web=True)
        self.check_removal(root, [('console', 'aws_instance'), ('kafka', 'automq_kafka_instance')])

    def test_installed_check_proof_and_tampering(self):
        self.check_removal(self.root, [('console', 'aws_instance'), ('kafka', 'automq_kafka_instance')])

    def test_endpoint_rule_is_removed_only_with_matching_console_and_lookups(self):
        from test_endpoint_rule import Inventory, bind_endpoint
        from native_endpoint_rule import RULE
        from flows import AWSWizard
        from core import AWS
        from native_terraform_ec2_bootstrap import _public_console
        aws = Inventory()

        with patch.object(AWSWizard, 'service_access', bind_endpoint(aws)):
            root = export_tls(Path(self.tmp.name).resolve() / 'endpoint')
        info = load(root)
        self.assertEqual(info['route53_ingress']['group'], aws.group['GroupId'])
        self.assertIn(RULE, _package(root / 'console')[0])
        self.assertTrue(_public_console(root / 'console', _package(root / 'console')[0]))
        self.assertIn(RULE, (root / 'README.md').read_text())
        self.assertIn('inline ingress', (root / 'console/README.md').read_text())
        self.assertIn('endpoint_rule', json.loads((root / 'permissions.json').read_bytes())['deployment'])
        with patch.object(AWS, 'read', aws.read):
            self.check_removal(root, [('console', 'aws_instance')], endpoint=True)

    def check_removal(self, root, stages, endpoint=False):
        from native_endpoint_rule import RULE, READS
        for stage, kind in stages:
            d = root / stage
            address, package = _package(d)
            control = _control(d)
            main = d / 'main.tf.json'
            variables = json.loads((d / 'ordinary.auto.tfvars.json').read_bytes())
            external = {k: {'example': True} for k in json.loads(main.read_bytes())['variable'] if k not in variables}
            if kind == 'helm_release':
                external = {'kubeconfig_path': '/offline'}
            elif stage == 'kafka':
                from terraform_operator import TLS_FILES
                external['prepared_features'] = {'security': {
                    key: (root.parent / 'secrets/kafka' / name).read_text()
                    for key, name in TLS_FILES.items()}}
            ext = root.parent / 'state/records/native-kafka-inputs.json' if stage == 'kafka' else control / 'empty-input.json'
            if kind == 'helm_release':
                ext = root.parent / 'state/records' / (stage + '.inputs.json')
            private(ext, json.dumps(external).encode())
            variables.update(external)
            lock = d / '.terraform.lock.hcl'
            private(lock, b'example')
            archive = control / ('plan-' + 'c'*32 + '.tfplan')
            with ZipFile(archive, 'w') as out:
                for name in ['tfplan', 'tfstate', 'tfstate-prev']:
                    out.writestr(name, b'')
                out.writestr('tfconfig/modules.json', '[{"Key":"","Dir":"."}]')
                out.writestr('tfconfig/m-/main.tf.json', main.read_bytes())
                out.writestr(lock.name, lock.read_bytes())
            checked = kind + '.' + stage
            check = dict(address=dict(kind='resource', mode='managed', type=kind, name=stage, to_display=checked),
                         status='unknown')
            state = dict(version=4, terraform_version='1.11.4', resources=[], check_results=[dict(
                object_kind='resource', config_addr=checked, status='pass',
                objects=[dict(object_addr=checked, status='pass')])])
            plan = dict(format_version='1.2', terraform_version='1.11.4', applyable=True, complete=True,
                        errored=False, checks=[check], planned_values={'root_module': {}}, resource_changes=[],
                        variables={k: dict(value=v) for k, v in variables.items()})
            for addr in ([address] if isinstance(address, str) else address):
                t, n = addr.split('.')
                provider = 'registry.terraform.io/' + ('automq/automq' if stage == 'kafka' else 'hashicorp/aws')
                if kind == 'helm_release':
                    provider = 'registry.terraform.io/hashicorp/helm'
                    if n == 'volume':
                        plan['checks'].append(dict(address=dict(kind='resource', mode='managed', type=t, name=n,
                                                               to_display=addr), status='unknown'))
                        state['check_results'].append(dict(object_kind='resource', config_addr=addr, status='pass',
                            objects=[dict(object_addr=addr, status='pass')]))
                base = dict(type=t, name=n, mode='managed')
                attrs = dict(id=addr)
                if endpoint and t == 'aws_security_group':
                    attrs['id'] = 'sg-aaaabbbb'
                if endpoint and addr == RULE:
                    attrs = json.loads(main.read_bytes())['resource'][t][n]
                    attrs.pop('lifecycle')
                    attrs.update(id='sgr-ccccdddd', referenced_security_group_id='sg-aaaabbbb')
                    plan['checks'].append(dict(address=dict(kind='resource', mode='managed', type=t, name=n,
                                                           to_display=RULE), status='unknown'))
                    state['check_results'].append(dict(object_kind='resource', config_addr=RULE, status='pass',
                                                       objects=[dict(object_addr=RULE, status='pass')]))
                if t in ('aws_key_pair', 'aws_instance'):
                    attrs['key_name'] = variables['ordinary']['key_name']
                if t == 'aws_key_pair':
                    attrs['key_pair_id'] = 'key-12345678'
                state['resources'].append(dict(base, provider='provider["'+provider+'"]',
                                               instances=[dict(attributes=attrs)]))
                plan['resource_changes'].append(dict(base, address=addr, provider_name=provider,
                     change=dict(actions=['delete'], before=attrs, after=None, after_unknown={})))
            plan['prior_state'] = dict(values=dict(root_module=dict(resources=[
                dict(address=r['address'], mode='managed', provider_name=r['provider_name'],
                     values=deepcopy(r['change']['before'])) for r in plan['resource_changes']])))
            if (stage == 'console' or kind == 'helm_release') and load(root).get('storage_roots'):
                state['resources'].append(dict(mode='data', type='terraform_remote_state', name='storage',
                    instances=[{}], provider='provider["terraform.io/builtin/terraform"]'))
            if endpoint:
                for read in READS:
                    _, resource, name = read.split('.')
                    state['resources'].append(dict(mode='data', type=resource, name=name, instances=[{}],
                                                   provider='provider["'+provider+'"]'))
            private(d / 'terraform.tfstate', json.dumps(state).encode())
            _write_journal(control, dict(stage='installed', address=address, package_sha256=package,
                                         variables_sha256=_digest(ext), lock_sha256=_digest(lock),
                                         state_sha256=_digest(d / 'terraform.tfstate')))

            def check_plan(data):
                validate_plan(json.dumps(data).encode(), address, 'delete', directory=d, saved_plan=archive)
            check_plan(plan)
            for mutator in [lambda p: p['checks'][0].update(status='fail'),
                            lambda p: p['checks'][0].update(instances=[{}]),
                            lambda p: p['checks'][0].update(diagnostics=[]),
                            lambda p: p['variables'].update(ordinary={'value': {}}),
                            lambda p: p['resource_changes'][0]['change'].update(before={'id': 'other'}),
                            lambda p: p.update(resource_drift=[{}])]:
                changed = deepcopy(plan)
                mutator(changed)
                with self.assertRaises(NativeError):
                    check_plan(changed)
            with self.assertRaises(NativeError):
                validate_plan(json.dumps(plan).encode(), address, 'delete')
            if kind == 'helm_release':
                chart = d / 'volume' if stage == 'kafka' else root.parent / 'state/console/console-chart'
                (chart / 'Chart.yaml').write_text('name: changed\n')
                with self.assertRaises(NativeError):
                    check_plan(plan)

    def test_storage_helm_delete_proof_requires_original_chart(self):
        from test_native_storage import generate, StorageAnswers
        for direct in (True, False):
            with self.subTest(direct=direct), TemporaryDirectory() as tmp:
                root = generate(Path(tmp).resolve() / 'trial', StorageAnswers(direct=direct))
                self.check_removal(root, [('kafka' if direct else 'console', 'helm_release')])

    def test_ec2_storage_delete_proof_excludes_retained_data(self):
        from test_native_storage import generate, StorageAnswers
        for storage in ('ebs', 'efs'):
            with self.subTest(storage=storage), TemporaryDirectory() as tmp:
                root = generate(Path(tmp).resolve() / 'trial', StorageAnswers('IAAS', storage=storage))
                self.check_removal(root, [('console', 'aws_instance')])

    def test_only_typed_original_local_group_output_is_trusted(self):
        from native_runtime_iam import _owned
        from test_ec2_access import group_lookup
        with TemporaryDirectory() as tmp, patch('native_terraform_foundation.installed_group', return_value='sg-12345678'):
            stage = Path(tmp)
            for override in ({}, {'backend': 's3'}, {'outputs': {'group_id': 'sg-12345678'}},
                             {'outputs': {'type': ['object', {'group_id': 'string'}], 'value': {'group_id': 'sg-ffffffff'}}}):
                row = group_lookup()
                row['instances'][0]['attributes'].update(override)
                (stage / 'terraform.tfstate').write_text(json.dumps(dict(resources=[row])))
                if override:
                    with self.assertRaises(ValueError):
                        _owned(stage, {'group_output': True})
                else:
                    self.assertEqual(_owned(stage, {'group_output': True}), {})

    def test_iam_destroy_requires_original_checks_inputs_and_policy_ids(self):
        self.check_iam_removal(self.root, False)
        from test_ec2_access import legacy_iam
        with TemporaryDirectory() as tmp:
            old = export_tls(Path(tmp).resolve() / 'old')
            legacy_iam(old)
            self.check_iam_removal(old, False)

    def test_private_dns_iam_requires_exact_zone(self):
        with TemporaryDirectory() as tmp:
            root = export_tls(Path(tmp).resolve() / 'zone', public=False, new_zone=True)
            with patch('native_private_zone.installed', return_value='ZTEST123') as zone:
                self.check_iam_removal(root, True)
                zone.assert_called()

    def check_iam_removal(self, root, dns):
        from test_ec2_access import iam_fixture
        d = root / 'runtime-iam'
        address, package = _package(d)
        control = _control(d)
        native = load(root)['runtime_iam'].get('group_output')
        inputs = {} if native else {'cluster_group_id': 'sg-12345678'}
        if dns:
            inputs['zone_id'] = 'ZTEST123'
        ext = root.parent / 'state/records/runtime-iam.inputs.json'
        private(ext, json.dumps(inputs).encode())
        lock = d / '.terraform.lock.hcl'
        private(lock, b'example')
        archive = control / ('plan-' + 'd'*32 + '.tfplan')
        with ZipFile(archive, 'w') as out:
            for name in ['tfplan', 'tfstate', 'tfstate-prev']:
                out.writestr(name, b'')
            out.writestr('tfconfig/modules.json', '[{"Key":"","Dir":"."}]')
            out.writestr('tfconfig/m-/main.tf.json', (d / 'main.tf.json').read_bytes())
            out.writestr(lock.name, lock.read_bytes())
        plan, state = iam_fixture(d, inputs, 'delete')
        provider = 'registry.terraform.io/hashicorp/aws'
        prior = []
        for row, resource in zip(plan['resource_changes'], state['resources']):
            resource['provider'] = 'provider["' + provider + '"]'
            row.update(provider_name=provider, type=resource['type'], name=resource['name'])
            row['change'].update(after=None, after_unknown={})
            values = row['change']['before']
            values.setdefault('id', row['address'])
            prior.append(dict(address=row['address'], mode='managed', provider_name=provider,
                              values=deepcopy(values)))
        if native:
            prior.append(dict(address='data.terraform_remote_state.cluster', mode='data',
                              type='terraform_remote_state', name='cluster', provider_name='terraform.io/builtin/terraform'))
        keys = sorted([*inputs, 'ordinary'])
        state.update(terraform_version='1.11.4', check_results=[
            dict(object_kind='var', config_addr='var.'+k, status='pass',
                 objects=[dict(object_addr='var.'+k, status='pass')]) for k in keys])
        plan.update(format_version='1.2', terraform_version='1.11.4', complete=True, errored=False,
                    prior_state=dict(values=dict(root_module=dict(resources=prior))),
                    planned_values={'root_module': {}}, checks=[
                        dict(address=dict(kind='var', name=k, to_display='var.'+k), status='unknown')
                        for k in keys])
        state['check_results'].insert(0, state['check_results'].pop())
        private(d / 'terraform.tfstate', json.dumps(state).encode())
        _write_journal(control, dict(stage='installed', address=address, package_sha256=package,
                                    variables_sha256=_digest(ext), lock_sha256=_digest(lock),
                                    state_sha256=_digest(d / 'terraform.tfstate')))

        def verify(value):
            validate_plan(json.dumps(value), address, 'delete', directory=d, saved_plan=archive)

        with patch('native_terraform_foundation.installed_group', return_value='sg-12345678') as group:
            verify(plan)
            verify(dict(plan, checks=plan['checks'][::-1]))
            with self.assertRaises(NativeError):
                verify(dict(plan, checks=[plan['checks'][0]] * max(2, len(keys))))
            if native:
                changed = deepcopy(plan)
                changed['prior_state']['values']['root_module']['resources'][-1]['mode'] = 'managed'
                with self.assertRaises(NativeError):
                    verify(changed)
            if dns:
                with patch('native_private_zone.installed', return_value='ZOTHER'), self.assertRaises(NativeError):
                    verify(plan)
            for mutate in [lambda p: p['checks'][0].update(status='fail'),
                           lambda p: p['checks'][-1].update(instances=[{}]),
                           lambda p: p['checks'].pop(), lambda p: p.update(diagnostics=[{}]),
                           lambda p: p['variables'].update(cluster_group_id=dict(value='sg-11111111')),
                           lambda p: p['resource_changes'][0]['change']['before'].update(unique_id='other')]:
                changed = deepcopy(plan)
                mutate(changed)
                with self.assertRaises(NativeError):
                    verify(changed)
            group.return_value = 'sg-11111111'
            with self.assertRaises(NativeError):
                verify(plan)
