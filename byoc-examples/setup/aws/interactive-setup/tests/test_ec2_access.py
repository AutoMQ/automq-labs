"""Exercise ordinary wizard choices and generated roots without AWS access."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from flows import AWSWizard
from i18n import use_language
from setup import UI
from test_terminal import TerminalSession
from huh_ui import HELPER
from test_configuration_modes import unexpected
from test_native_delivery import journey, ManualJourneyUI


def wizard(folder, answers, manual=True):
    inputs = iter(answers)
    lines = []
    w = AWSWizard(folder / 'out', UI(lambda _: next(inputs), lines.append))
    w.delivery = unexpected
    w.ui.native_delivery = True
    w.ui.step_inputs = {}
    w.state.update(name='fixture', account='123456789012', console_mode='new',
                   console_deploy='IAAS', deploy_type='IAAS', console_source='10.20.0.0/24',
                   vpc={'VpcId': 'vpc-01234567'})
    w.manual_enabled = lambda _: manual
    w.resource = Mock(side_effect=unexpected)
    return w, lines


def read(path):
    return json.loads(path.read_text())


class GroupTests(unittest.TestCase):
    def test_enter_and_restore_without_inventory(self):
        for lang in ('en', 'zh-CN'):
            for manual in (True, False):
                with TemporaryDirectory() as tmp, use_language(lang), patch('subprocess.Popen', side_effect=unexpected):
                    w, lines = wizard(Path(tmp), ['', '', '2', ''], manual)
                    w.state['_choices'] = {'How will you prepare the Console security group?': 'existing'}
                    w.console_sg()
                    group = w.state['console_security_group']
                    self.assertTrue(group['CreateAtInstall'])
                    self.assertEqual(group['SourceCidr'], '10.20.0.0/24')
                    self.assertIn('推荐' if lang == 'zh-CN' else 'recommended', '\n'.join(lines))
                    w.console_sg()
                    self.assertEqual(w.state['console_security_group'], group)
                    w.resource.side_effect = None
                    w.console_sg()
                    w.console_sg()
                    self.assertEqual(w.resource.call_count, 2)

    def test_only_final_group_in_bundle(self):
        from native_terraform_delivery import load
        from native_terraform_ec2_bootstrap import _public_console
        from native_terraform_ec2_console import validate_ec2_review
        from native_terraform_lifecycle import _package
        for key, public in [('existing', False), ('create', False), ('create', True)]:
            with TemporaryDirectory() as tmp, patch('eks_endpoint_access.current_public_ipv4', return_value='8.8.8.8'):
                ui = ManualJourneyUI('IAAS', 'new')
                ui.selections['How should Console get its security group?'] = 'create'
                ui.selections['How should Console get its SSH key pair?'] = key
                ui.confirm = lambda *a, **kw: None
                ui.selections['How will you open Console?'] = 'public-ssh' if public else 'private'
                out = Path(tmp).resolve() / 'delivery'
                with patch('subprocess.Popen', side_effect=unexpected), patch('core.AWS._run', side_effect=unexpected):
                    self.assertEqual(journey(out, 'IAAS', 'new', ui)[0], 0)
                root = out / 'terraform'
                stage = root / 'console'
                self.assertEqual(_public_console(stage, _package(stage)[0]), public)
                review = read(stage / 'ordinary.auto.tfvars.json')['ordinary']
                review.pop('name')
                validate_ec2_review(review)
                self.assertEqual(review['group_plan']['name'], load(root)['console_group'])
                resources = read(stage / 'main.tf.json')['resource']
                self.assertEqual(list(resources['aws_security_group']), ['console'])
                rules = resources['aws_security_group']['console']['ingress']
                self.assertEqual([r['from_port'] for r in rules], [22] if public else [22, 8080])
                self.assertTrue(all(r['cidr_blocks'] == ['${var.ordinary.group_plan.source}'] for r in rules))
                instance = resources['aws_instance']['console']
                self.assertEqual(instance['vpc_security_group_ids'], ['${aws_security_group.console.id}'])
                self.assertIs(instance['associate_public_ip_address'], public)
                self.assertEqual('aws_key_pair' in resources, key == 'create')
                for change in ({'source': '0.0.0.0/0'}, {'vpc': 'vpc-eeeeeeee'}, {'http': True}):
                    with self.assertRaises(ValueError):
                        validate_ec2_review(dict(review, group_plan=dict(review['group_plan'], **change)))


def legacy_iam(root):
    # Reconstruct the previous, variable-bound IAM contract for historical tests.
    from hashlib import sha256
    from native_runtime_iam import render
    info = read(root / 'delivery.json')
    stage = root / 'runtime-iam'
    target = read(stage / 'ordinary.auto.tfvars.json')['ordinary']
    assert target.pop('group_output') and info['runtime_iam'].pop('group_output')
    files = render(target)
    for name, text in files.items():
        (stage / name).write_text(text)
    (stage / 'inputs.example.json').write_text(json.dumps(dict.fromkeys(
        json.loads(files['manifest.json'])['required_external_inputs']), sort_keys=True, indent=2) + '\n')
    info['runtime_iam']['digest'] = sha256(files['manifest.json'].encode()).hexdigest()
    raw = json.dumps(info).encode()
    (root / 'delivery.json').write_bytes(raw)
    (root.parent / 'state/records/delivery.sha256').write_text(sha256(raw).hexdigest())


def group_lookup():
    return dict(mode='data', type='terraform_remote_state', name='cluster',
                provider='provider["terraform.io/builtin/terraform"]',
                instances=[dict(attributes=dict(backend='local', outputs={
                    'type': ['object', {'group_id': 'string'}], 'value': {'group_id': 'sg-12345678'}}))])


def iam_fixture(stage, inputs, action):
    from core import ec2_role_trust
    target = read(stage / 'ordinary.auto.tfvars.json')['ordinary']
    attributes = {}
    for part, spec in target['roles'].items():
        base = dict(name=spec['name'], tags=spec['tags'], path='/')
        attributes['aws_iam_role.' + part] = dict(**base, unique_id='role-' + part,
                                                    assume_role_policy=json.dumps(ec2_role_trust()))
        attributes['aws_iam_instance_profile.' + part] = dict(**base, role=spec['name'], unique_id='profile-' + part)
        policy = spec['policy']
        if part == 'console':
            if not target.get('runtime_delivery'):
                policy['Statement'].append(dict(Effect='Allow', Action='secretsmanager:GetSecretValue',
                    Resource=inputs['runtime_secret_arn'],
                    Condition={'StringEquals': {'secretsmanager:VersionId': inputs['runtime_secret_version']}}))
            if target['deferred_group']:
                policy['Statement'].append(dict(Effect='Allow', Action='ec2:RunInstances',
                    Resource='arn:aws:ec2:us-east-1:123456789012:security-group/' + (
                        'sg-12345678' if target.get('group_output') else inputs['cluster_group_id'])))
            attributes['aws_iam_policy.console_compute'] = dict(base, name=spec['name'] + '-compute',
                policy_id='policy-fixture', policy=json.dumps(spec['compute']))
            attributes['aws_iam_role_policy_attachment.console_compute'] = dict(
                role=spec['name'], id='attachment', policy_arn=spec['compute_arn'])
        if target.get('private_zone'):
            policy['Statement'].append(dict(Sid='TlsDns' if part == 'cluster' else 'ManagePrivateDNS',
                Effect='Allow', Action=['route53:GetHostedZone', 'route53:ListResourceRecordSets',
                                         'route53:ChangeResourceRecordSets'],
                Resource=['arn:aws:route53:::hostedzone/' + inputs['zone_id']]))
        attributes['aws_iam_role_policy.' + part] = dict(name='automq-runtime', role=spec['name'],
                                                          policy=json.dumps(policy), id='policy-' + part)
    values = dict(inputs, ordinary=read(stage / 'ordinary.auto.tfvars.json')['ordinary'])
    plan = dict(applyable=True, variables={k: {'value': v} for k, v in values.items()}, resource_changes=[
        dict(address=k, mode='managed', change={'actions': [action], 'after' if action == 'create' else 'before': v})
        for k, v in attributes.items()])
    state = dict(version=4, resources=[dict(mode='managed', type=k.split('.')[0], name=k.split('.')[1],
                                          instances=[dict(attributes=v)]) for k, v in attributes.items()])
    if target.get('group_output'):
        plan['checks'] = [dict(status='pass', address=dict(kind='var', name=k, to_display='var.' + k))
                          for k in values]
        state['resources'].append(group_lookup())
    return plan, state


class IdentityTests(unittest.TestCase):
    def test_fresh_export_with_defaults_only(self):
        from native_terraform_delivery import load
        for mode in ('private', 'public-ssh'):
            with TemporaryDirectory() as tmp, patch('core.AWS._run', side_effect=unexpected), \
                    patch('subprocess.Popen', side_effect=unexpected), \
                    patch('eks_endpoint_access.current_public_ipv4', return_value='8.8.8.8'):
                out = Path(tmp).resolve() / 'out'
                ui = ManualJourneyUI('IAAS', 'new')
                if mode == 'public-ssh':
                    ui.selections['How will you open Console?'] = mode
                    ui.confirm = lambda *a, **kw: None
                self.assertEqual(journey(out, 'IAAS', 'new', ui, references=False)[0], 0)
                root = out / 'terraform'
                info = load(root)
                self.assertFalse(list(out.rglob('*.tfstate')))
                self.assertFalse(list(out.rglob('*.pub')))
                names = info['runtime_iam']['names']
                self.assertEqual(set(names), {'console', 'cluster'})
                self.assertNotEqual(names['cluster'], names['console'])
                self.assertIn('cluster-sg', info['terraform_groups'])
                self.assertIn('operator_key', info)
                self.assertIn('console_group', info)
                self.assertIn('retained_data_bucket', info)
                instance = read(root / 'console/main.tf.json')['resource']['aws_instance']['console']
                self.assertEqual(instance['iam_instance_profile'], names['console'])
                self.assertEqual(instance['associate_public_ip_address'], mode == 'public-ssh')
                kafka = read(root / 'kafka/inputs.example.json')['prepared_compute_specs']
                self.assertEqual(kafka['instance_role'], names['cluster'])
                target = read(root / 'runtime-iam/ordinary.auto.tfvars.json')['ordinary']
                self.assertIn(info['retained_data_bucket']['name'], json.dumps(target['roles']['cluster']))
                for p in (out / 'iam/create-runtime-roles.json', out / 'iam/console-permissions.json'):
                    grants = [s for s in read(p)['Statement'] if s['Action'] == 'iam:PassRole']
                    self.assertEqual(len(grants), 2 if p.name.startswith('create') else 1)
                    for item in grants:
                        self.assertIn(item['Resource'], [spec['arn'] for spec in target['roles'].values()])
                        self.assertEqual(item['Condition'], {'StringEquals': {'iam:PassedToService': 'ec2.amazonaws.com'}})
                self.assertNotIn('Ask the IAM administrator to allow', (root / 'README.md').read_text())
                (out / 'iam/console-permissions.json').write_text('{}')
                with self.assertRaises(ValueError):
                    load(root)

    def test_mixed_and_existing_console(self):
        from native_terraform_delivery import load
        for mode, cluster, console, owners in [
                ('new', 'terraform', 'existing', ['cluster']), ('new', 'existing', 'terraform', ['console']),
                ('new', 'new', 'terraform', ['console']), ('existing', 'terraform', None, ['cluster'])]:
            with TemporaryDirectory() as tmp:
                ui = ManualJourneyUI('IAAS', mode)
                ui.selections.update({'How should Kafka get its IAM role?': cluster,
                                      'How should AutoMQ Console get its IAM role?': console})
                root = Path(tmp).resolve() / 'out'
                self.assertEqual(journey(root, 'IAAS', mode, ui)[0], 0)
                root = root / 'terraform'
                self.assertEqual(list(load(root)['runtime_iam']['names']), owners)
                resources = read(root / 'runtime-iam/main.tf.json')['resource']
                self.assertEqual(list(resources['aws_iam_role']), owners)
                self.assertEqual(list(resources['aws_iam_instance_profile']), owners)

    def test_bilingual_defaults_reuse_and_legacy(self):
        for manual in (False, True):
            for lang in ('en', 'zh-CN'):
                with TemporaryDirectory() as tmp, use_language(lang):
                    w, lines = wizard(Path(tmp), ['', '', '', '3', ''], manual)
                    w.state['home'] = {'region': 'us-east-1'}
                    w.cluster_identity()
                    w.console_identity()
                    self.assertIn('推荐' if lang == 'zh-CN' else 'recommended', '\n'.join(lines))
                    first = w.state['cluster_role']
                    w.cluster_identity()
                    self.assertEqual(first, w.state['cluster_role'])
                    self.assertTrue(w.state['console_role']['terraform_managed'])
                    w.resource.side_effect = None
                    w.cluster_identity()
                    w.cluster_identity()
                    self.assertEqual(w.resource.call_count, 2)
                    w, _ = wizard(Path(tmp) / 'legacy', [''], manual)
                    w.state['_choices'] = {'How should Kafka get its IAM role?': 'new'}
                    w.cluster_identity()
                    self.assertTrue(w.state['cluster_role']['create_on_prepare'])

    def test_delete_requires_same_immutable_id_and_no_external_policy(self):
        from native_terraform_lifecycle import validate_plan, NativeError
        with TemporaryDirectory() as tmp:
            out = Path(tmp).resolve() / 'out'
            ui = ManualJourneyUI('IAAS', 'existing')
            ui.selections['How should Kafka get its IAM role?'] = 'terraform'
            self.assertEqual(journey(out, 'IAAS', 'existing', ui)[0], 0)
            stage = out / 'terraform/runtime-iam'
            addresses = read(stage / 'manifest.json')['owned_resource']
            plan, state = iam_fixture(stage, {}, 'delete')
            (stage / 'terraform.tfstate').write_text(json.dumps(state))
            validate_plan(json.dumps(plan), addresses, 'delete', directory=stage)
            for address, field, value in (
                    ('aws_iam_role.cluster', 'unique_id', 'another-role'),
                    ('aws_iam_instance_profile.cluster', 'unique_id', 'another-profile'),
                    ('aws_iam_role.cluster', 'managed_policy_arns', ['unrelated']),
                    ('aws_iam_role.cluster', 'inline_policy', [{'name': 'unrelated'}])):
                changes, _ = iam_fixture(stage, {}, 'delete')
                row = next(r for r in changes['resource_changes'] if r['address'] == address)
                row['change']['before'][field] = value
                with self.subTest(field=field), self.assertRaises(NativeError):
                    validate_plan(json.dumps(changes), addresses, 'delete', directory=stage)

    def test_reject_mismatched_iam_plan(self):
        from native_terraform_lifecycle import validate_plan, NativeError
        with TemporaryDirectory() as tmp:
            out = Path(tmp).resolve() / 'out'
            ui = ManualJourneyUI('IAAS', 'existing')
            ui.selections['How should Kafka get its IAM role?'] = 'terraform'
            self.assertEqual(journey(out, 'IAAS', 'existing', ui)[0], 0)
            stage = out / 'terraform/runtime-iam'
            addresses = read(stage / 'manifest.json')['owned_resource']
            def verify(plan):
                validate_plan(json.dumps(plan), addresses, 'create', directory=stage)
            verify(iam_fixture(stage, {}, 'create')[0])
            for key, field, value in [('aws_iam_role.cluster','assume_role_policy','{}'),
                ('aws_iam_role.cluster','name','unrelated'), ('aws_iam_instance_profile.cluster','role','other'),
                ('aws_iam_role_policy.cluster','policy','{}')]:
                plan, _ = iam_fixture(stage, {}, 'create')
                row = next(item for item in plan['resource_changes'] if item['address'] == key)
                row['change']['after'][field] = value
                with self.assertRaises(NativeError):
                    verify(plan)
            plan, _ = iam_fixture(stage, {}, 'create')
            plan['variables']['ordinary']['value']['account'] = '999999999999'
            with self.assertRaises(NativeError):
                verify(plan)
            for change in ({'resource_drift': [{}]}, {'checks': [{'status': 'unknown'}]}):
                with self.assertRaises(NativeError):
                    verify(dict(iam_fixture(stage, {}, 'create')[0], **change))


class AccessTerminal(TerminalSession):
    @unittest.skipUnless(HELPER.is_file(), 'Build the Huh frontend first')
    def test_chinese_enter_plans_three_dedicated_resources(self):
        code = """
from pathlib import Path
from tempfile import TemporaryDirectory
from i18n import use_language
from flows import AWSWizard
from setup import UI
from huh_ui import HuhForms
import sys
with TemporaryDirectory() as tmp, use_language('zh-CN'):
    w = AWSWizard(Path(tmp) / 'out', UI(forms=HuhForms.for_terminal(sys.argv[1])))
    w.delivery = w.ui.native_delivery = True
    w.manual_enabled = lambda _: True
    w.state.update(name='fixture', account='123456789012', console_mode='new',
                   console_deploy='IAAS', deploy_type='IAAS', console_source='10.20.0.0/24',
                   home={'region':'us-east-1'}, vpc={'VpcId': 'vpc-01234567'})
    w.console_sg()
    w.cluster_identity()
    w.console_identity()
    print('REVIEW', w.state['console_security_group']['CreateAtInstall'],
          w.state['cluster_role']['terraform_managed'], w.state['console_role']['terraform_managed'], flush=True)
"""
        for mode in ('huh', 'plain'):
            process, expect, send, output = self.terminal(['-c', code, mode], columns=80, rows=24, no_color=True)
            for label in ['部署时创建专用安全组（推荐）'] + ['部署时创建专用 IAM 角色和实例配置文件（推荐）'] * 2:
                expect(('> ' if mode == 'huh' else '') + label)
                expect('[F3]' if mode == 'huh' else '当前值或默认值')
                send(b'\r')
            expect('REVIEW True True True')
            self.assertEqual(process.wait(timeout=4), 0)
