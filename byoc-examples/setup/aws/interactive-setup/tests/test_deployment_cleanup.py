"""Verify the public uninstall entry point against saved deployment receipts."""
from contextlib import contextmanager, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from cleanup import CMPRequestError
from cleanup_eks_access import RECORD
from deployment_preparation import PreparationError, receipt_for
from eks_endpoint_access import EndpointAccessProposal
from setup import UI, main


class DeploymentCleanupTests(unittest.TestCase):
    cluster_id = 'kf-cleanup-test'
    name = 'cleanup-test'
    context = 'arn:aws:eks:us-east-1:123456789012:cluster/test'
    uid = '01234567-89ab-cdef-0123-456789abcdef'
    kubeconfig = 'eks-test.kubeconfig'
    saved_origin = 'http://127.0.0.1:64123'
    forwarded_origin = 'http://127.0.0.1:51000'

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix='uninstall bundle ')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.review = dict(name=self.name, account='123456789012', region='us-east-1', vpc='vpc-test',
                           environmentId='env-test', consoleMode='new', consoleDeploy='K8S',
                           consoleEksArn=self.context, consoleKubeconfig=self.kubeconfig)
        self.write_json('review.json', self.review)
        self.write_json('cluster-request.json', {'name': self.name})
        self.write_json('cmp-credentials.json', {'accessKey': 'TestAccess', 'secretKey': 'TestSecret'})
        self.write_json('signed-create/request.json', {'name': self.name})
        self.write_json('signed-create-2/request.json', {'name': self.name})
        self.write_json('signed-create-2/create-response.json', {'name': self.name, 'instanceId': self.cluster_id})
        self.write_json('signed-create-2/create-target.json', {'consoleUrl': self.saved_origin})
        plan = {key: self.review[key] for key in ('account', 'region')}
        plan['roles'] = [{'create': False}, {'create': False}]
        self.write_json('deployment-preparation/preparation-plan.json', plan)
        self.write_json('deployment-preparation/preparation-result.json', receipt_for(plan))
        (self.root / 'console-eks.uid').write_text(self.uid)
        (self.root / self.kubeconfig).write_text(
            'apiVersion: v1\n'
            'clusters:\n'
            '- cluster:\n    server: https://api.test.example\n  name: test\n'
            'contexts:\n'
            f'- context:\n    cluster: test\n    user: test\n  name: {self.context}\n'
            f'current-context: {self.context}\n'
            'kind: Config\n'
            'users:\n- name: test\n  user:\n    exec:\n      env:\n      - name: AWS_PROFILE\n        value: saved-profile\n'
        )
        self.events = []
        self.messages = []
        self.kafka_running = self.console_installed = True
        self.probe = self.setUpProbe()

    def write_json(self, path, data):
        path = self.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def cmp_request(self, method, path, **kwargs):
        self.events.append((method, path))
        if path == '/api/v1/system/metadata':
            return dict(provider='aws', scope=self.review['account'], region=self.review['region'],
                        vpc=self.review['vpc'], environmentId=self.review['environmentId'], instancePlatform='K8S')
        if path == '/api/v1/instances':
            rows = [{'instanceId': self.cluster_id}] if self.kafka_running else []
            return {'list': rows, 'total': len(rows)}
        if path == '/api/v1/instances/' + self.cluster_id:
            if method == 'DELETE':
                self.kafka_running = False
                return {}
            if self.kafka_running:
                return {'name': self.name, 'instanceId': self.cluster_id, 'state': 'Running'}
            return None
        self.fail(f'Unexpected CMP request: {method} {path}')

    def run_command(self, args, **kwargs):
        if args[:3] == ['aws', 'sts', 'get-caller-identity']:
            return {'Account': self.review['account']}
        if args[0] == 'helm' and 'list' in args:
            return [{'name': 'automq-console'}] if self.console_installed else []
        if args[0] == 'kubectl' and 'get' in args:
            if 'pv' in args:
                return {'items': [{'metadata': {'name': 'console-data'},
                                   'spec': {'persistentVolumeReclaimPolicy': 'Retain',
                                            'claimRef': {'namespace': 'automq-console'}}}]}
            return {'metadata': {'uid': self.uid}} if self.console_installed and 'statefulset' in args else None
        if args[0] == 'helm' and 'uninstall' in args:
            self.assertFalse(self.kafka_running)
            self.assertIn(self.context, args)
            self.assertIn(str(self.root / self.kubeconfig), args)
            self.events.append(('helm', 'uninstall'))
            self.console_installed = False
            return None
        self.fail(f'Unexpected command: {args}')

    @contextmanager
    def tunnel(self, directory, command=None, *, env=None):
        self.assertEqual(directory, self.root.resolve())
        self.assertIn('kubectl', command[0])
        self.assertIn(self.context, command)
        self.assertEqual((directory / command[command.index('--kubeconfig') + 1]).resolve(),
                         self.root / self.kubeconfig)
        self.events.append(('tunnel', 'start'))
        try:
            yield self.forwarded_origin
        finally:
            self.events.append(('tunnel', 'stop'))

    def invoke(self, *args, answers=()):
        responses = iter(answers)

        def read(prompt):
            answer = next(responses, None)
            self.assertIsNotNone(answer, f'Unexpected prompt: {prompt}')
            self.events.append(('confirm', answer))
            return answer

        def fake_ui(*a, **kw):
            return UI(read, self.messages.append)

        with patch('setup.UI', side_effect=fake_ui), patch('deployment_cleanup.console_tunnel', self.tunnel), \
             patch('cleanup.CMP') as cls, patch('cleanup.run_command', side_effect=self.run_command), \
             patch('cleanup_owned_resources.run_command', side_effect=self.run_command):
            cls.return_value.request.side_effect = self.cmp_request
            if '--preview' in args:
                result = main(['--ui', 'plain', '--cleanup-from', str(self.root), *args])
            else:
                # Historical mutation engine still has regression coverage, but
                # the new public entry must never invoke it for an old folder.
                from deployment_cleanup import uninstall_deployment
                from i18n import use_language
                with use_language('zh-CN' if 'zh-CN' in args else 'en'):
                    result = uninstall_deployment(fake_ui(), self.root, cluster_only='--cluster-only' in args)
            return result, cls.call_args.args[0] if cls.called else None

    def setUpProbe(self):
        patcher = patch('cleanup_eks_access._probe')
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_preview_reports_missing_public_ip_and_does_not_ask_or_write(self):
        proposal = EndpointAccessProposal('test', self.context, 'us-east-1', '1.1.1.1/32',
                                          ('8.8.8.8/32',), True, 'add-token')
        self.probe.side_effect = PreparationError('context deadline exceeded', timed_out=True)
        with patch('cleanup_eks_access.propose_endpoint_access', return_value=proposal) as propose, \
             patch('cleanup_eks_access.apply_endpoint_access') as apply:
            code, origin = self.invoke('--preview', '--lang', 'zh-CN')
        self.assertEqual((code, origin), (1, None))
        apply.assert_not_called()
        self.assertFalse((self.root / RECORD).exists())
        self.assertEqual(propose.call_args.kwargs['call'].keywords['env']['AWS_PROFILE'], 'saved-profile')
        output = '\n'.join(self.messages)
        self.assertIn('本机公网出口 1.1.1.1/32 不在', output)
        self.assertIn('尚未提交 Kafka 或 Console 的删除请求', output)

    def test_preview_reuses_direct_route_when_the_proxy_times_out(self):
        def probe(_args, env):
            if 'api.test.example' not in env.get('NO_PROXY', ''):
                raise PreparationError('context deadline exceeded', timed_out=True)
            self.assertEqual(env['AWS_PROFILE'], 'saved-profile')

        original = self.run_command

        def read(args, *, env, **kwargs):
            self.assertIn('api.test.example', env['NO_PROXY'])
            return original(args, **kwargs)

        self.probe.side_effect = probe
        with patch.dict(os.environ, {'HTTPS_PROXY': 'http://127.0.0.1:7890', 'NO_PROXY': '', 'no_proxy': ''}), \
             patch.object(self, 'run_command', side_effect=read), \
             patch('cleanup_eks_access.propose_endpoint_access') as propose:
            code, _ = self.invoke('--preview')
        self.assertEqual(code, 0)
        self.assertEqual(self.probe.call_count, 2)
        propose.assert_not_called()

    def test_temporary_public_access_is_revoked_when_operator_cancels_deletion(self):
        proposal = EndpointAccessProposal('test', self.context, 'us-east-1', '1.1.1.1/32',
                                          ('8.8.8.8/32',), True, 'add-token')

        def probe(_args, env):
            if not any(event[0] == 'add' for event in self.events):
                raise PreparationError('context deadline exceeded', timed_out=True)

        def apply(_plan, item, *, call, on_submitted):
            self.assertEqual(item, proposal)
            self.assertIn(('confirm', 'yes'), self.events)
            self.assertEqual(call.keywords['env']['AWS_PROFILE'], 'saved-profile')
            self.events.append(('add', item.cidr))
            on_submitted('update-a')
            return True

        def revoke(_plan, item, _token, *, call, on_submitted):
            self.events.append(('revoke', item.cidr))
            on_submitted('update-b')

        self.probe.side_effect = probe
        with patch('cleanup_eks_access.propose_endpoint_access', return_value=proposal), \
             patch('cleanup_eks_access.apply_endpoint_access', side_effect=apply), \
             patch('cleanup_eks_access.revoke_endpoint_access', side_effect=revoke):
            code, _ = self.invoke(answers=('yes', 'kf-wrong'))
        self.assertEqual(code, 0)
        self.assertLess(self.events.index(('add', proposal.cidr)), self.events.index(('revoke', proposal.cidr)))
        self.assertFalse((self.root / RECORD).exists())
        self.assertFalse(any(event[0] == 'DELETE' for event in self.events))

    def test_lookup_timeout_reports_exact_command_and_no_deletion(self):
        def timeout(command, **kwargs):
            raise subprocess.TimeoutExpired(command, 45)

        with patch.object(self, 'run_command', side_effect=timeout):
            code, _ = self.invoke('--preview')
        self.assertEqual(code, 1)
        output = '\n'.join(self.messages)
        self.assertIn('45 seconds', output)
        self.assertIn('list --all --filter', output)
        self.assertIn('No Kafka or Console deletion was submitted', output)

    def test_interrupted_deletion_points_to_preview_from_the_original_folder(self):
        with patch('deployment_cleanup.run_cleanup', side_effect=KeyboardInterrupt):
            code, _origin = self.invoke()
        self.assertEqual(code, 130)
        output = '\n'.join(self.messages)
        self.assertIn('deletion already submitted may still be running', output)
        self.assertIn('--preview', output)

    def test_preview_reconnects_to_saved_eks_and_never_writes(self):
        code, origin = self.invoke('--preview')
        self.assertEqual(code, 0)
        self.assertEqual(origin, self.forwarded_origin)
        self.assertIn(self.cluster_id, '\n'.join(self.messages))
        self.assertIn(self.context, '\n'.join(self.messages))
        self.assertFalse(any(event[0] in ('DELETE', 'helm') for event in self.events))
        self.assertEqual(self.events[-1], ('tunnel', 'stop'))

    def test_delete_status_retry_is_localized_and_not_a_second_delete(self):
        path = '/api/v1/instances/' + self.cluster_id
        original = self.cmp_request
        failed = False

        def request(method, target, **kwargs):
            nonlocal failed
            if method == 'GET' and target == path and not self.kafka_running and not failed:
                failed = True
                self.events.append((method, target))
                raise CMPRequestError('temporary no response', retryable=True)
            return original(method, target, **kwargs)

        with patch.object(self, 'cmp_request', side_effect=request), patch('cleanup.time.sleep'):
            code, _ = self.invoke('--lang', 'zh-CN', answers=(self.cluster_id,))
        self.assertEqual(code, 0)
        self.assertTrue(failed)
        self.assertIn('本次 Console 状态查询未完成，正在重新执行只读查询。', '\n'.join(self.messages))
        self.assertEqual(self.events.count(('DELETE', path)), 1)

    def test_no_console_response_preview_message_is_localized(self):
        error = CMPRequestError(
            "Cleanup received no response from Console. Verify that this machine can reach this "
            "deployment's Console URL, then run the read-only preview again.\n"
            "Technical details: CMP GET /api/v1/system/metadata did not complete.",
            retryable=True)
        with patch.object(self, 'cmp_request', side_effect=error):
            code, _ = self.invoke('--preview', '--lang', 'zh-CN')
        self.assertEqual(code, 1)
        output = '\n'.join(self.messages)
        self.assertIn('未收到 Console 的响应。确认本机能连接此次部署的 Console 地址，然后重新运行只读卸载预览。', output)
        self.assertNotIn('Cleanup received no response from Console', output)
        self.assertFalse(any(event[0] == 'DELETE' for event in self.events))

    def test_correct_confirmation_deletes_kafka_before_helm_and_can_resume(self):
        code, origin = self.invoke(answers=(self.cluster_id,))
        self.assertEqual(code, 0)
        self.assertEqual(origin, self.forwarded_origin)
        path = '/api/v1/instances/' + self.cluster_id
        delete = self.events.index(('DELETE', path))
        self.assertLess(self.events.index(('confirm', self.cluster_id)), delete)
        uninstall = self.events.index(('helm', 'uninstall'))
        self.assertIn(('GET', path), self.events[delete + 1:uninstall])
        self.assertIn('Additional resources created by this deployment', '\n'.join(self.messages))
        self.events.clear()
        code, origin = self.invoke('--preview')
        self.assertEqual(code, 0)
        self.assertIsNone(origin)
        self.assertEqual(self.events, [])

    def test_a_different_cluster_id_cannot_confirm_deletion(self):
        self.invoke(answers=('kf-other',))
        self.assertTrue(self.kafka_running)
        self.assertTrue(self.console_installed)
        self.assertFalse(any(event[0] in ('DELETE', 'helm') for event in self.events))

    def test_cluster_only_uses_saved_reused_console_without_tunnel(self):
        self.review.update(consoleMode='existing')
        self.write_json('review.json', self.review)
        self.write_json('signed-create-2/create-target.json', {'consoleUrl': 'https://console.example'})
        code, origin = self.invoke('--cluster-only', answers=(self.cluster_id,))
        self.assertEqual(code, 0)
        self.assertEqual(origin, 'https://console.example')
        self.assertFalse(any(event[0] in ('tunnel', 'helm') for event in self.events))
        self.assertFalse(self.kafka_running)
        self.assertTrue(self.console_installed)

    def test_explicit_console_url_takes_precedence_over_old_port_forward(self):
        code, origin = self.invoke('--preview', '--console-url', 'https://console.example')
        self.assertEqual(code, 0)
        self.assertEqual(origin, 'https://console.example')
        self.assertFalse(any(event[0] == 'tunnel' for event in self.events))

    def test_explicit_receipt_binds_to_a_successful_matching_request(self):
        extra = 'another-signed-request'
        self.write_json(extra + '/request.json', {'name': self.name})
        self.write_json(extra + '/create-response.json', {'name': self.name, 'instanceId': 'kf-other'})
        code, origin = self.invoke('--preview')
        self.assertEqual((code, origin), (1, None))
        self.assertIn('Multiple cluster IDs', '\n'.join(self.messages))
        code, origin = self.invoke('--preview', '--receipt', 'signed-create-2')
        self.assertEqual((code, origin), (0, self.forwarded_origin))

    def test_help_lists_cleanup_mode(self):
        with redirect_stdout(StringIO()) as output:
            with self.assertRaises(SystemExit) as exit_code:
                main(['--help'])
        self.assertEqual(exit_code.exception.code, 0)
        self.assertIn('--cleanup-from', output.getvalue())
