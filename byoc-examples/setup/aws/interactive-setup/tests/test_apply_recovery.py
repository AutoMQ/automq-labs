"""Original CLI and recovery decisions, isolated Terraform/Kubernetes boundaries."""
from contextlib import ExitStack, redirect_stdout, nullcontext
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import native_apply_recovery as repair
from native_terraform_lifecycle import (CONTROL, JOURNAL, _digest, _package, _write_journal, _read_journal)
from native_terraform_delivery import load
from setup import main
from test_eks_efs_policy import ThreeZones
from test_native_storage import generate
from test_native_terraform_lifecycle import private


def change(address, action, before, after):
    return dict(address=address, mode='managed', provider_name='fixture',
                change=dict(actions=[action], before=before, after=after, after_unknown={}))


def plan(*changes):
    return dict(resource_changes=list(changes), variables={}, complete=True, errored=False,
                applyable=any(c['change']['actions'] != ['no-op'] for c in changes))


class Boundaries(TestCase):
    def test_noop_and_exclusive_missing_binding_only(self):
        role, binding = 'aws_iam_role.console', 'aws_eks_pod_identity_association.console'
        original = plan(change(role, 'create', None, {}), change(binding, 'create', None, dict(role_arn='a')))
        state = {role: dict(attributes=dict(id='a'))}
        value = dict(id='a')
        draft = plan(change(role, 'no-op', value, value), original['resource_changes'][1])
        self.assertEqual(repair.check_refresh(draft, original, state), [binding])
        for key in ('role_arn', 'namespace'):
            invalid = deepcopy(draft)
            invalid['resource_changes'][1]['change']['after'][key] = 'other'
            with self.assertRaises(ValueError):
                repair.check_refresh(invalid, original, state)
        sg = 'aws_security_group.group'
        creation = change(sg, 'create', None, {})
        with self.assertRaises(ValueError):
            repair.check_refresh(plan(draft['resource_changes'][0], creation),
                                 plan(original['resource_changes'][0], creation), state)
        self.assertEqual(repair.check_refresh(plan(change(sg, 'no-op', value, value)), plan(creation),
                                              {sg: dict(attributes=value)}), [])

    def test_never_repeat_kafka_or_adopt_drift(self):
        key = 'automq_kafka_instance.kafka'
        initial = plan(change(key, 'create', None, {}))
        attrs = dict(id='one')
        instances = {key: dict(attributes=attrs)}
        for p in [initial, plan(change(key, 'delete', attrs, None)),
                  plan(change(key, 'no-op', dict(id='other'), dict(id='other'))),
                  dict(plan(change(key, 'no-op', attrs, attrs)), resource_drift=[{}]),
                  dict(plan(change(key, 'no-op', attrs, attrs)), diagnostics=[{}]),
                  plan(dict(change(key, 'no-op', attrs, attrs), previous_address='other')),
                  plan(dict(change(key, 'no-op', attrs, attrs), mode='data')),
                  dict(plan(change(key, 'no-op', attrs, attrs)), checks=[dict(status='unknown')])]:
            with self.assertRaises(ValueError):
                repair.check_refresh(p, initial, instances)
        with self.assertRaises(ValueError):
            repair.inventory(dict(version=4, serial=1, lineage='local', resources=[]), [key])


class ResumeConsole(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.folder = Path(stack.enter_context(TemporaryDirectory())).resolve() / 'copy'
        menu = ThreeZones('new')
        menu.home_tags = ['8.4.19-aws']
        self.root = generate(self.folder, menu)
        info = load(self.root)
        self.stage = self.root / 'console'
        self.control = self.stage / CONTROL
        self.records = self.folder / 'state/records'
        config = self.folder / 'fixture'
        private(config, b'no-credentials')
        self.config = dict(kubeconfig_path=str(config))
        for name in ('console', 'accounts'):
            private(self.records / (name + '.inputs.json'), json.dumps(self.config).encode())
        for name in repair.sequence(info):
            stage = self.root / name
            private(stage / '.terraform.lock.hcl', b'lock')
            if name == 'kafka':
                continue
            (stage / CONTROL).mkdir(mode=0o700)
            address, digest = _package(stage)
            data = {}
            if name == 'data':
                data = dict(outputs=dict(bucket_name=dict(value=info['retained_data_bucket']['name'])))
            private(stage / 'terraform.tfstate', json.dumps(data).encode())
            record = dict(stage='installed', address=address, package_sha256=digest,
                          state_sha256=_digest(stage / 'terraform.tfstate'), lock_sha256=_digest(stage / '.terraform.lock.hcl'),
                          variables_sha256='5' * 64)
            if name == 'console':
                self.plan_file = self.control / ('plan-' + 'a' * 32 + '.tfplan')
                private(self.plan_file, b'original')
                record.update(stage='uncertain', state_sha256=None, plan_file=self.plan_file.name,
                              plan_sha256=_digest(self.plan_file), variables_sha256=_digest(self.records / 'console.inputs.json'))
            _write_journal(stage / CONTROL, record)
        self.auto = repair.document(self.stage / 'ordinary.auto.tfvars.json')
        self.release = dict(name='automq-console', namespace='automq-console',
                            chart=self.auto['reviewed_chart_path'], create_namespace=False, wait=True, timeout=600,
                            values=[(self.stage / self.auto['reviewed_values_path']).read_text()])
        self.file = self.stage / 'terraform.tfstate'
        instance = dict(status='tainted', attributes=dict(self.release, id='automq-console', status='failed'))
        private(self.file, json.dumps(dict(serial=2, lineage='fixture', version=4,
                resources=[dict(type='helm_release', name='console', mode='managed', instances=[instance])])).encode())
        self.ui = Mock()
        self.ui.confirm_dialog.return_value = True
        self.applies = []
        self.stop = self.drift = False
        for target, value in [('setup.UI', self.ui), ('native_terraform_delivery.check_identity', None),
                              ('native_apply_recovery.preflight', ('metadata_matches', {})),
                              ('native_apply_recovery.context', ([], 'ns')), ('native_apply_recovery._check_helm', 'uid'),
                              ('native_apply_recovery._runner', self.run_tf),
                              ('native_terraform_delivery.prerequisites', lambda *a: {'provider': 'synthetic'}),
                              ('native_private_zone.installed', 'zone'), ('native_private_zone.verify_live', None),
                              ('native_terraform_foundation.installed_group', 'sg-12345678'),
                              ('eks_console_rbac.check_installed', None), ('native_eks_forward.connection', nullcontext()),
                              ('native_terraform_delivery._check_ready', 0)]:
            stack.enter_context(patch(target, return_value=value))
        stack.enter_context(patch('subprocess.Popen', side_effect=AssertionError('unmocked process')))
        from native_terraform_bundle import bundle_lifecycle
        def invoke(ui, stage, operation, variables, **kwargs):
            self.assertEqual(stage.name, 'kafka')
            self.assertEqual(repair.document(variables)['prepared_filesystem']['security_groups'], ['sg-12345678'])
            self.assertTrue(kwargs['review_delivery'].confirmed)
            self.applies.append('kafka')
            return 1  # Stop at the normal Kafka lifecycle boundary.
        stack.enter_context(patch('native_terraform_delivery.bundle_lifecycle',
                            side_effect=lambda *a, **kw: bundle_lifecycle(*a, invoke=invoke, **kw)))

    def run_tf(self, args, timeout):
        path = next((Path(a.split('=', 1)[1]) for a in args if a.startswith('-state=')), self.file)
        state = repair.document(path)
        instance = state['resources'][0]['instances'][0]
        if args[0] in ('untaint', 'apply'):
            if args[0] == 'untaint':
                instance.pop('status')
            else:
                self.assertNotIn('status', instance)
                instance['attributes']['status'] = 'deployed'
            if path == self.file:
                self.applies.append(args[0])
            state['serial'] += 1
            private(path, json.dumps(state).encode())
            if path == self.file and self.stop == args[0]:
                raise KeyboardInterrupt()
        elif args[0] == 'plan':
            self.assertNotIn('status', instance)
            dest = Path(next(a[5:] for a in args if a.startswith('-out=')))
            before = instance['attributes']
            action = 'update' if before['status'] == 'failed' else 'no-op'
            row = change('helm_release.console', action, before, dict(before, status='deployed'))
            if self.drift and path == self.file:
                row['change']['after']['namespace'] = 'other'
            private(dest, json.dumps(plan(row)).encode())
        elif args[0] == 'show':
            p = Path(args[-1])
            obj = plan(change('helm_release.console', 'create', None, self.release)) if p == self.plan_file else repair.document(p)
            obj['variables'] = {k: dict(value=v) for k, v in {**self.config, **self.auto}.items()}
            return json.dumps(obj).encode()
        elif args[:2] == ['state', 'list']:
            return b'helm_release.console\n'
        else:
            self.fail(args[0])

    def cli(self, *args):
        with redirect_stdout(StringIO()):
            return main(['--lang', 'zh-CN', '--deploy-from', str(self.folder), *args])

    def test_review_once_and_resume_to_bound_kafka(self):
        self.cli()
        self.assertEqual(self.applies, ['untaint', 'apply', 'kafka'])
        self.ui.confirm_dialog.assert_called_once()
        self.assertEqual(_read_journal(self.control)['stage'], 'installed')
        archive, = self.control.glob('recovery-*')
        self.assertEqual(_read_journal(archive)['stage'], 'uncertain')
        self.assertEqual(repair.document(archive / 'terraform.tfstate')['serial'], 2)

    def test_preview_cancel_and_plan_tamper(self):
        before = self.file.read_bytes(), (self.control / JOURNAL).read_bytes()
        self.assertEqual(self.cli('--preview'), 0)
        self.ui.confirm_dialog.assert_not_called()
        self.ui.confirm_dialog.return_value = False
        self.assertEqual(self.cli(), 0)
        self.ui.confirm_dialog.assert_called_once()
        self.plan_file.write_bytes(b'changed')
        self.assertEqual(self.cli(), 1)
        self.ui.confirm_dialog.assert_called_once()
        self.assertEqual(before, (self.file.read_bytes(), (self.control / JOURNAL).read_bytes()))
        self.assertEqual(self.applies, [])

    def test_interrupt_after_untaint_requires_fresh_review(self):
        self.stop = 'untaint'
        self.assertEqual(self.cli(), 130)
        self.assertEqual(self.applies, ['untaint'])
        self.stop = False
        self.cli()
        self.assertEqual(self.applies, ['untaint', 'apply', 'kafka'])
        self.assertEqual(self.ui.confirm_dialog.call_count, 2)

    def test_apply_completed_before_interruption_refreshes_without_second_update(self):
        self.stop = 'apply'
        self.assertEqual(self.cli(), 130)
        self.assertEqual(_read_journal(self.control)['stage'], 'uncertain')
        self.stop = False
        self.cli()
        self.assertEqual(self.applies, ['untaint', 'apply', 'kafka'])
        self.assertEqual(_read_journal(self.control)['stage'], 'installed')

    def test_changed_state_before_consent_never_untaints(self):
        def change_state(*args, **kwargs):
            self.file.write_bytes(self.file.read_bytes() + b' ')
            return True
        self.ui.confirm_dialog.side_effect = change_state
        self.assertEqual(self.cli(), 1)
        self.assertEqual(self.applies, [])

    def test_recheck_refuses_changed_release(self):
        self.drift = True
        self.assertEqual(self.cli(), 1)
        self.assertEqual(self.applies, ['untaint'])
        self.assertEqual(_read_journal(self.control)['stage'], 'uncertain')
