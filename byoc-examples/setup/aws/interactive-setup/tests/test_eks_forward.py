"""Exercise the real delivery CLI with synthetic Helm, kubectl and Terraform boundaries."""
from contextlib import contextmanager, ExitStack
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from cleanup import CMP
from final_deployment import forward_console_process
import native_eks_forward as forward
from native_terraform_bundle import bundle_lifecycle
from native_terraform_delivery import load
from native_terraform_lifecycle import lifecycle
from setup import main
from test_native_delivery import journey, unexpected
from test_native_terraform_lifecycle import FakeTerraform, private

SERVER = """
from http.server import BaseHTTPRequestHandler
from socketserver import TCPServer
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/auth/login':
            kind, body = 'text/html', b'<script src="/static/main.js"></script>'
        elif self.path == '/static/main.js':
            kind, body = 'application/javascript', b'void 0;'
        elif self.headers.get('Authorization'):
            kind, body = 'application/json', b'{"ok":true}'
        else:
            return self.send_error(403)
        self.send_response(200)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass
# HTTPServer resolves the hostname before reporting readiness. The kubectl
# stand-in only needs a bound loopback socket and the real HTTP handler.
server = TCPServer(('127.0.0.1', 0), Handler)
print(f'Forwarding from 127.0.0.1:{server.server_address[1]} -> 8080', flush=True)
server.serve_forever()
"""


class ForwardTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.out = Path(stack.enter_context(TemporaryDirectory())).resolve() / 'export'
        self.assertEqual(journey(self.out, 'K8S', 'new')[0], 0)
        self.root = self.out / 'terraform'
        self.info = load(self.root)
        self.target = self.info['eks_forward']
        self.port = self.target['port']
        self.ui = MagicMock()
        self.ui.confirm_dialog.return_value = True
        self.children, self.actions = [], []
        self.fake = {}
        for item in self.info['stages']:
            path = self.root / item['name']
            private(path / '.terraform.lock.hcl', b'fixture')
            self.fake[path.name] = FakeTerraform(path, item['owns'])
        self.config = self.out / 'test-config'
        private(self.config, b'fixture')
        private(self.out / 'state/records/console.inputs.json',
                json.dumps(dict(kubeconfig_path=str(self.config))).encode())
        stack.enter_context(patch('setup.UI', return_value=self.ui))
        stack.enter_context(patch('subprocess.run', side_effect=unexpected))
        stack.enter_context(patch('shutil.which', return_value='fixture'))
        stack.enter_context(patch('native_terraform_delivery.check_identity'))
        stack.enter_context(patch('native_terraform_delivery._prepare_providers'))
        stack.enter_context(patch('verification_runners.context', return_value=(['kubectl'], 'ns')))
        self.permission = stack.enter_context(patch('verification_runners.read', return_value='yes'))
        stack.enter_context(patch('deployment_preparation.verify_eks_api', return_value={}))
        self.query = stack.enter_context(patch('deployment_preparation.run', side_effect=self.query_cluster))
        stack.enter_context(patch('final_deployment.forward_console_process', self.start))
        stack.enter_context(patch('verification_flow._runner', return_value=self.outputs))
        stack.enter_context(patch('final_deployment.wait_for_console_metadata', self.metadata))
        stack.enter_context(patch('verification_flow.wait_for_endpoints', self.endpoints))
        stack.enter_context(patch('native_terraform_delivery.bundle_lifecycle',
                                  side_effect=lambda *a, **kw: bundle_lifecycle(*a, invoke=self.invoke, **kw)))

    def outputs(self, args, timeout):
        self.assertEqual(args[:2], ['output', '-json'])
        return json.dumps(dict(release_name='automq-console', release_status='deployed',
                               instance_id='kf-123')[args[-1]]).encode()

    def query_cluster(self, command, **kw):
        ns = self.target['namespace']
        self.assertIn(self.info['context'], command)
        self.assertIn(ns, command)
        if 'service' in command:
            annotations = {'meta.helm.sh/release-name': 'automq-console', 'meta.helm.sh/release-namespace': ns}
            labels = {'app.kubernetes.io/name': 'automq-byoc-console-chart',
                      'app.kubernetes.io/instance': 'automq-console'}
            return json.dumps(dict(metadata=dict(name='automq-console-web-loadbalancer', namespace=ns,
                                                  annotations=annotations),
                                   spec=dict(type='ClusterIP', selector=labels,
                                             ports=[dict(port=80, protocol='TCP', targetPort='web')])))
        self.assertIn('automq-console-0', command)
        return ns + '|StatefulSet|automq-console|automq-console|automq-console|automq-byoc-console-chart|8080|True'

    @contextmanager
    def start(self, directory, command, env, **kw):
        self.assertEqual(command[-5:], ['port-forward', 'pod/automq-console-0', '0:8080', '--address', '127.0.0.1'])
        with forward_console_process(directory, [sys.executable, '-IBu', '-c', SERVER], env, **kw) as pair:
            self.children.append(pair[1])
            yield pair

    def metadata(self, ui, url, identity, expected, **kwargs):
        self.assertEqual(url, f'http://127.0.0.1:{self.port}')
        self.assertTrue(CMP(url, identity).request('GET', '/probe', timeout=2)['ok'])
        connection = HTTPConnection('127.0.0.1', self.port, timeout=2)
        self.addCleanup(connection.close)
        connection.request('GET', '/unsigned')
        self.assertEqual(connection.getresponse().status, 403)

    def endpoints(self, ui, client, target, *a, **kw):
        self.assertTrue(client.request('GET', '/probe', timeout=2)['ok'])
        return dict(kafkaClusterId='cluster-1'), [dict(protocol=p, bootstrapServers='test.invalid:9092')
                                                 for p in self.info['listeners']]

    def invoke(self, ui, directory, action, path, **kwargs):
        def execute(args, timeout):
            if args[0] == 'apply':
                self.actions.append(directory.name)
                self.assertEqual(any(p.poll() is None for p in self.children), directory.name == 'kafka')
            if directory.name == 'kafka':
                self.assertIsNone(self.children[-1].poll())
                self.assertEqual(set(kwargs['provider_env']), {'AUTOMQ_BYOC_ACCESS_KEY', 'AUTOMQ_BYOC_SECRET_KEY'})
            return self.fake[directory.name](args, timeout)
        return lifecycle(ui, directory, action, path, runner=execute,
                         dependency_check=lambda d: ('metadata_matches', {}), **kwargs)

    def cli(self, option, *extra):
        status = main([option, str(self.out), *extra])
        self.assertTrue(all(p.poll() is not None for p in self.children))
        return status

    def test_helm_timeout_suppresses_provider_output(self):
        from native_terraform_lifecycle import _runner, _control, NativeError
        stage = self.root / 'console'
        execute = _runner(stage, _control(stage))
        with patch('subprocess.run', return_value=MagicMock(returncode=1, stderr=b'context deadline exceeded PRIVATE')):
            with self.assertRaisesRegex(NativeError, 'Helm timed out') as caught:
                execute(['apply'], 1)
        self.assertNotIn('PRIVATE', str(caught.exception))

    def test_uncertain_console_describes_checks_without_retry_or_kafka(self):
        self.fake['console'].fail_apply = True
        for _ in range(2):
            self.ui.reset_mock()
            self.assertNotEqual(self.cli('--deploy-from'), 0)
            self.assertEqual(self.actions, ['console'])
            text = '\n'.join(str(call.args[0]) for call in
                             self.ui.explain.call_args_list + self.ui.show.call_args_list if call.args)
            for part in ('FailedScheduling', 'Pending PVC', 'Kafka creation has not started',
                         str(self.config), 'pod/automq-console-0', str(self.root / 'console'),
                         'state list', 'Do not repeat creation'):
                self.assertIn(part, text)
            self.assertNotIn('terraform apply', text)

    def test_create_reconnect_browser_and_reverse_destroy(self):
        doc = (self.root / 'README.md').read_text()
        self.assertEqual(doc.count(f'pod/automq-console-0 {self.port}:8080'), 2)
        self.assertNotIn('Confirm its HTTPS address', doc)
        secret = json.loads((self.out / 'state/console/console-secret.json').read_text())['stringData']
        identity = forward.credentials(self.root, self.info)
        self.assertTrue(identity == (secret['accessKey'], secret['secretKey']))
        self.assertFalse(any(value in doc for value in identity))
        self.assertEqual(self.cli('--deploy-from'), 0)
        self.assertEqual(self.actions, ['console', 'kafka'])
        self.assertEqual(self.ui.confirm_dialog.call_count, 2)
        self.assertEqual(self.cli('--check-ready-from'), 0)
        with patch('webbrowser.open') as browser:
            self.assertEqual(self.cli('--open-console-from'), 0)
            browser.assert_called_once()
            self.assertRegex(browser.call_args.args[0], r'^http://127\.0\.0\.1:\d+/auth/login$')
            self.assertNotEqual(browser.call_args.args[0], forward.endpoint(self.info) + '/auth/login')
        from test_verification import CFG
        from test_verification_client import Probe
        from verification import run
        from verification_client import verify
        private(self.root / 'verification/runner.json', json.dumps(CFG).encode())
        adapter = MagicMock()

        def submit(log, cleanup):
            results = verify(log.data['target'], lambda *args: Probe())
            log.capture(json.dumps(dict(run_id=log.path.name, listeners=results, done=True)))

        adapter.submit.side_effect = submit
        with patch('verification_flow.run', side_effect=lambda *a, **kw: run(*a, factory=lambda *x: adapter, **kw)):
            self.assertEqual(self.cli('--verify-from'), 0)
            adapter.submit.assert_called_once()
        self.assertEqual(self.cli('--cleanup-from', '--preview'), 0)
        self.assertEqual(self.actions, ['console', 'kafka'])
        self.assertEqual(self.cli('--cleanup-from'), 0)
        self.assertEqual(self.actions, ['console', 'kafka', 'kafka', 'console'])

    def test_busy_port_never_used_then_resume_console_not_recreated(self):
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(('127.0.0.1', self.port))
            listener.listen()
            self.assertEqual(self.cli('--deploy-from'), 1)
            self.assertEqual(self.actions, ['console'])
            self.query.assert_not_called()
            self.assertIn('busy', str(self.ui.explain.call_args_list))
        self.assertEqual(self.cli('--deploy-from'), 0)
        self.assertEqual(self.actions, ['console', 'kafka'])

    def test_cancel_kafka_and_reuse_saved_plan_on_same_origin(self):
        self.ui.confirm_dialog.side_effect = [True, False]
        self.assertEqual(self.cli('--deploy-from'), 0)
        self.assertEqual(self.actions, ['console'])
        self.ui.confirm_dialog.side_effect = None
        self.assertEqual(self.cli('--deploy-from'), 0)
        self.assertEqual(self.actions, ['console', 'kafka'])
        self.assertEqual(sum(c[0] == 'plan' for c in self.fake['kafka'].calls), 1)

    def test_no_permission_wrong_service_and_partial_removal(self):
        self.permission.return_value = 'no'
        self.assertEqual(self.cli('--deploy-from'), 1)
        self.assertFalse(self.actions)
        self.permission.return_value = 'yes'
        self.query.side_effect = lambda cmd, **kw: self.query_cluster(cmd).replace('ClusterIP', 'NodePort')
        self.assertEqual(self.cli('--deploy-from'), 1)
        self.assertEqual(self.actions, ['console'])
        self.permission.return_value = 'no'
        self.assertEqual(self.cli('--cleanup-from'), 0)
        self.assertEqual(self.actions, ['console', 'console'])
        self.assertFalse(self.children)

    def test_changed_endpoint_and_changed_credentials_fail_closed(self):
        path = self.out / 'state/records/kafka.inputs.json'
        original = path.read_bytes()
        private(path, json.dumps(dict(json.loads(original), console_endpoint='http://127.0.0.1:8080')).encode())
        self.assertEqual(self.cli('--deploy-from'), 1)
        private(path, original)
        private(self.out / 'state/credentials/cmp-credentials.json', b'{}')
        self.assertEqual(self.cli('--deploy-from'), 1)
        self.assertFalse(self.actions)
