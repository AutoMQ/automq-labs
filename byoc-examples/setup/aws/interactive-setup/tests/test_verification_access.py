"""CLI through the real local journal, client, verification and cleanup paths."""
from contextlib import ExitStack, nullcontext, redirect_stdout
from io import StringIO
import json
import unittest
from unittest.mock import patch, Mock, MagicMock

from cleanup import CMP, CMPRequestError
from setup import main
from test_verification_local import LocalFixture, inputs, ready
from verification import success
from verification_runners import TEMPORARY


class Console:
    def __init__(self, case):
        self.case = case
        self.users, self.grants, self.topics, self.changes = {}, {}, {}, []
        self.cluster = 'k' * 22
        self.conflict = self.wrong_id = self.timeout = self.unknown = False
        self.user_error = self.extra = self.partial = False
        self.shared_describe = self.interrupt_revoke = False
        self.sequence = 0
        self.deny = False

    def broker(self, servers, cluster_id, dial, created, owned):
        index = int(servers.endswith('9122'))
        probe = self.case.probes[index]
        probe.metadata = lambda timeout: 'k' * 22
        probe.denied = False

        def create(name, timeout):
            created(None)
            self.sequence += 1
            tid = str(self.sequence) * 22
            self.topics[tid] = dict(topicId=tid, name=name, system=False)
            probe.live[name] = tid
            if self.unknown:
                raise TimeoutError()
            created(tid)

        probe.create = create
        probe.delete = Mock(side_effect=PermissionError())
        return probe

    def request(self, method, path, *, timeout, payload=None, missing_ok=False):
        def page(rows):
            return dict(pageNum=1, total=len(rows), list=rows)

        base = '/api/v1/instances/kf-test'
        assert path.startswith(base)
        key = path[len(base):]
        if method == 'GET':
            if not key:
                return dict(instanceId='kf-test', name=self.case.info['name'],
                            state='Running', kafkaClusterId=self.cluster)
            if key == '/endpoints':
                return page([dict(protocol=k, bootstrapServers=v)
                             for k, v in getattr(self.case, 'endpoints', ready(None, None, None, None, None)['endpoints']).items()])
            if key.startswith('/users?userNames='):
                name = key.split('=')[1]
                if self.conflict:
                    return page([dict(name=name)])
                return page([self.users[name]] if name in self.users else [])
            if key.startswith('/acls?exactUser='):
                user = key.split('=')[1]
                rows = list(self.grants.get(user, []))
                if self.extra and user in self.users and rows:
                    rows.append(dict(unrelated=True))
                return page(rows)
            if key.startswith('/topics?name='):
                name = key.split('=')[1]
                return page([v for v in self.topics.values() if v['name'] == name])
            if key.startswith('/topics/'):
                value = self.topics.get(key.split('/')[-1])
                if value and self.wrong_id:
                    return dict(value, topicId='x' * 22)
                return value
        self.changes.append((method, key.split('/')[1]))
        if method == 'POST' and key == '/users':
            name = payload['name']
            assert name.startswith('amqtest') and name not in self.users
            self.marker = payload['password']
            self.users[name] = dict(name=name, supportedSaslMechanisms=['SCRAM_SHA_512'])
            if self.user_error:
                raise TimeoutError(self.marker)
            return dict(self.users[name], password=self.marker)
        if method == 'POST' and key in ('/acls', '/acls/batch:delete'):
            rows = []
            for rule in payload['params']:
                a, r = rule['accessControlParam'], rule['resourcePatternParam']
                user = a['user']
                assert a['operationGroup'] in ('PRODUCE', 'CONSUME')
                assert a['host'] == ('127.0.0.1' if self.case.info['platform'] == 'eks' else '10.2.3.4') and a['permissionType'] == 'ALLOW'
                assert r['resourceType'] == 'TOPIC' and r['patternType'] == 'LITERAL'
                assert r['name'].startswith('automq-verify-')
                expected = 'sasl_plaintext' if user.endswith('p') and self.case.info['platform'] == 'eks' else 'sasl_ssl'
                assert r['name'].endswith('-' + expected if user in self.users else '-ssl')
                rows.append(dict(accessControl=dict(a, operationGroup=dict(name=a['operationGroup'])),
                                 resourcePattern=r))
            if key == '/acls':
                if self.deny and user in self.users:
                    raise CMPRequestError('synthetic-denial', status=403)
                assert user not in self.grants
                self.grants[user] = rows[:1] if self.partial else rows
                return page(self.grants[user])
            if self.shared_describe and len(rows) == 2:
                assert self.grants[user] == rows
                residual = rows[0]
                residual['accessControl']['operationGroup'] = dict(
                    name='DESCRIBE', hitOperations=['DESCRIBE'], missOperations=['DESCRIBE_CONFIGS'])
                self.grants[user] = [residual]
                if self.interrupt_revoke:
                    raise TimeoutError()
                return {}
            if self.shared_describe:
                assert len(rows) == 1 and a['operationGroup'] == 'CONSUME'
                assert self.grants[user][0]['resourcePattern'] == r
            else:
                assert self.grants[user] == rows
            del self.grants[user]
            return {}
        if method == 'DELETE' and key.startswith('/topics/'):
            if self.timeout:
                raise TimeoutError()
            del self.topics[key.split('/')[-1]]
            return {}
        if method == 'DELETE' and key.startswith('/users/'):
            name = key.split('/')[-1]
            assert name not in self.grants
            del self.users[name]
            return {}
        raise AssertionError(method)


class AccessTests(LocalFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.cmp = c = Console(self)
        self.temporary = True
        self.ui.choose.side_effect = lambda title, fetch, *a, **kw: next(
            (v for v in fetch() if self.temporary and v[0] == 'temporary'), fetch()[0])
        stack = ExitStack()
        self.addCleanup(stack.close)
        def resolve(*args):
            return dict(ready(*args), cluster_id='k' * 22)
        stack.enter_context(patch('verification_flow.ready', side_effect=resolve))
        stack.enter_context(patch('verification_flow.checked_output', return_value='kf-test'))
        stack.enter_context(patch('verification_flow.console_client', side_effect=lambda *a: nullcontext(c)))
        stack.enter_context(patch('verification_access.source', return_value='10.2.3.4'))
        stack.enter_context(patch('verification_local.BrokerCheck', side_effect=c.broker))

    def cleanup(self):
        return self.command('--verification-action', 'cleanup', '--run-id', self.reports()[0]['run_id'])

    def assert_clean(self):
        self.assertFalse(self.cmp.topics or self.cmp.users or self.cmp.grants)
        self.assertEqual(self.reports()[0]['cleanup'], 'clean')
        self.ui.secret.assert_not_called()
        self.ui.prompt.assert_not_called()

    def test_dual_and_compensation(self):
        inputs(self.root)
        self.ui.confirm_dialog.return_value = False
        self.assertEqual(self.command(), 0)
        self.assertFalse(self.cmp.changes or self.reports())
        self.ui.confirm_dialog.return_value = True
        self.assertEqual(self.command(), 0)
        self.assert_clean()
        report, = self.reports()
        self.assertTrue(success(report))
        self.assertEqual(report['config'], TEMPORARY)
        self.assertEqual([len(p.sent[0]) for p in self.probes], [100, 100])
        self.assertNotEqual(self.probes[0].sent, self.probes[1].sent)
        self.assertEqual(self.cmp.changes.count(('DELETE', 'topics')), 2)
        for path in [*self.root.rglob('verification-runs/*/*.json'), *self.out.glob('*diagnostics*.jsonl')]:
            self.assertNotIn(self.cmp.marker, path.read_text())
            self.assertNotIn('PRIVATE KEY', path.read_text())
        self.assertNotIn(self.cmp.marker, str(self.ui.mock_calls))
        changes = list(self.cmp.changes)
        self.assertEqual(self.cleanup(), 0)
        self.assertEqual(self.cmp.changes, changes)

    def test_deploy_with_access_declined_and_confirmed(self):
        from native_terraform_bundle import _status
        done = False
        def apply(ui, root, operation, *args, **kwargs):
            nonlocal done
            if not kwargs['preview'] and kwargs['review_delivery'](root / 'kafka', 'create', 'a' * 64):
                inputs(root)
                done = True
            return 0
        def status(path):
            return 'installed' if done and path.name == 'kafka' else _status(path)
        cmd = ['--deploy-from', str(self.out), '--with-verification']
        with patch('native_terraform_delivery.prerequisites'), patch('native_data_bucket.installed', return_value=True), \
                patch('native_terraform_delivery.prepare_operator_key', return_value=True), \
                patch('native_terraform_bundle._status', side_effect=status), redirect_stdout(StringIO()), \
                patch('native_terraform_delivery.bundle_lifecycle', side_effect=apply):
            self.assertEqual(main(cmd + ['--preview']), 0)
            self.ui.confirm_dialog.return_value = False
            self.assertEqual(main(cmd), 0)
            self.assertFalse(done or self.cmp.changes)
            self.assertIn('temporary SASL', self.ui.confirm_dialog.call_args.args[1])
            self.ui.confirm_dialog.return_value = True
            self.assertEqual(main(cmd), 0)
            self.assertTrue(done and success(self.reports()[0]))
            self.assert_clean()

    def test_delete_failure_then_only_cleanup_and_verify_binding(self):
        inputs(self.root)
        self.cmp.timeout = True
        self.assertEqual(self.command(), 1)
        report, = self.reports()
        self.assertFalse(success(report))
        self.assertEqual(len(self.cmp.topics), 2)
        self.assertFalse(self.cmp.users or self.cmp.grants)
        self.cmp.timeout = False
        writes = list(self.cmp.changes)
        self.cmp.cluster = 'x' * 22
        self.assertEqual(self.cleanup(), 1)
        self.cmp.cluster = 'k' * 22
        self.cmp.wrong_id = True
        self.assertEqual(self.cleanup(), 1)
        self.assertEqual(self.cmp.changes, writes)
        self.cmp.wrong_id = False
        self.assertEqual(self.cleanup(), 0)
        self.assert_clean()
        self.assertTrue(success(self.reports()[0]))
        self.assertEqual([len(p.sent) for p in self.probes], [1, 1])

    def test_interrupt_after_create(self):
        inputs(self.root)
        self.probes[0].exchange = Mock(side_effect=KeyboardInterrupt())
        self.assertEqual(self.command(), 130)
        self.assert_clean()
        self.assertFalse(success(self.reports()[0]))
        self.assertFalse(self.probes[1].sent)

    def test_name_collision_does_not_touch_user_or_skip_mtls(self):
        inputs(self.root)
        self.cmp.conflict = True
        self.assertEqual(self.command(), 1)
        self.assertFalse(any(k == 'users' for m, k in self.cmp.changes))
        self.assertEqual(self.reports()[0]['listeners']['SASL_SSL']['status'], 'unverified')
        self.assertEqual(self.reports()[0]['listeners']['SSL']['count'], 100)
        self.assert_clean()

    def test_uncertain_user_is_never_adopted(self):
        inputs(self.root)
        self.cmp.user_error = True
        self.assertEqual(self.command(), 1)
        self.assertEqual(self.cleanup(), 1)
        self.assertEqual(self.reports()[0]['access']['user'], 'pending')
        self.assertEqual(len(self.cmp.users), 1)
        self.assertNotIn(('DELETE', 'users'), self.cmp.changes)
        self.assertNotIn(self.cmp.marker, str(self.ui.mock_calls))

    def test_unconfirmed_topic_id_never_deleted(self):
        inputs(self.root)
        self.cmp.unknown = True
        self.assertEqual(self.command(), 1)
        self.assertEqual(self.cleanup(), 1)
        self.assertNotIn(('DELETE', 'topics'), self.cmp.changes)
        self.assertFalse(self.cmp.grants or self.cmp.users)
        self.assertEqual(self.reports()[0]['cleanup'], 'incomplete')

    def test_foreign_acl_prevents_cascading_user_delete(self):
        inputs(self.root)
        self.cmp.extra = True
        self.assertEqual(self.command(), 1)
        self.assertEqual(len(self.cmp.users), 1)
        self.assertEqual(len(self.cmp.grants), 1)
        self.assertNotIn(('DELETE', 'users'), self.cmp.changes)
        self.cmp.extra = False
        self.assertEqual(self.cleanup(), 0)
        self.assert_clean()

    def test_denied_grant_compensates_confirmed_user_and_checks_other_listener(self):
        inputs(self.root)
        self.cmp.deny = True
        self.assertEqual(self.command(), 1)
        self.assert_clean()
        report, = self.reports()
        self.assertEqual(report['access']['SASL_SSL'], 'denied')
        self.assertEqual(report['listeners']['SSL']['status'], 'passed')
        self.assertFalse(success(report))

    def test_missing_receipt_and_changed_host_cannot_authorize_deletion(self):
        inputs(self.root)
        self.cmp.timeout = True
        self.assertEqual(self.command(), 1)
        self.cmp.timeout = False
        writes = list(self.cmp.changes)
        with patch('verification_access.source', return_value='10.2.3.99'):
            self.assertEqual(self.cleanup(), 1)
        self.assertEqual(self.cmp.changes, writes)
        for p in self.root.glob('verification-runs/*/owned-topic-*.json'):
            p.unlink()
        self.assertEqual(self.cleanup(), 1)
        self.assertEqual(self.cmp.changes, writes)

    def test_compensate_shared_describe_after_batch_delete(self):
        inputs(self.root)
        self.cmp.shared_describe = True
        self.assertEqual(self.command(), 0)
        self.assert_clean()

    def test_resume_only_exact_describe_overlap(self):
        inputs(self.root)
        self.cmp.shared_describe = self.cmp.interrupt_revoke = True
        self.assertEqual(self.command(), 1)
        self.assertEqual(len(self.cmp.grants), 2)
        writes = list(self.cmp.changes)
        for row, in self.cmp.grants.values():
            row['accessControl']['operationGroup']['hitOperations'].append('DESCRIBE_CONFIGS')
        self.assertEqual(self.cleanup(), 1)
        self.assertEqual(self.cmp.changes, writes)
        for row, in self.cmp.grants.values():
            row['accessControl']['operationGroup']['hitOperations'].pop()
        self.assertEqual(self.cleanup(), 0)
        self.assert_clean()

    def test_partial_acl_not_replaced_or_deleted(self):
        inputs(self.root)
        self.cmp.partial = True
        self.assertEqual(self.command(), 1)
        self.assertEqual(len(self.cmp.grants), 2)
        self.assertEqual(self.reports()[0]['cleanup'], 'incomplete')
        self.assertEqual(self.cleanup(), 1)
        self.assertNotIn(('DELETE', 'users'), self.cmp.changes)

    def test_runner_file_cannot_opt_in_and_retry_needs_new_choice(self):
        inputs(self.root)
        runner = self.root / 'verification/runner.json'
        runner.write_text(json.dumps(TEMPORARY))
        runner.chmod(0o600)
        self.ui.confirm_dialog.return_value = False
        self.assertEqual(self.command(), 1)
        self.assertFalse(self.cmp.changes)
        runner.unlink()
        self.ui.confirm_dialog.return_value = True
        self.assertEqual(self.command(), 0)
        previous = self.reports()[0]['run_id']
        self.temporary = False
        self.ui.prompt.return_value = 'admin'
        writes = list(self.cmp.changes)
        self.assertEqual(self.command('--verification-action', 'retry', '--run-id', previous), 1)
        self.assertEqual(self.cmp.changes, writes)
        self.ui.secret.assert_not_called()

    def test_signed_post_and_no_redirect(self):
        c = CMP('http://127.0.0.1:18080', ('fixture', 'synthetic'))
        stream = MagicMock(status=201)
        stream.read.return_value = b'{}'
        stream.__enter__.return_value = stream
        c.client.open = Mock(return_value=stream)
        path = '/api/v1/instances/kf-test/users'
        with patch('cleanup.signature', return_value=('stamp', 'auth')) as sign:
            c.request('POST', path, payload=dict(name='fixture'))
            req = c.client.open.call_args.args[0]
            self.assertEqual(req.data, sign.call_args.args[0])
            self.assertEqual(sign.call_args.args[4:6], ('POST', path))
            self.assertEqual(req.get_header('Content-type'), 'application/json')
