from contextlib import contextmanager, nullcontext
from http.client import HTTPConnection, RemoteDisconnected
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import shutil
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import yaml

from console_access import ConsoleAcceptance, ConsoleProbeError, accepted_cluster, console_read, open_console, private_ingress, show_console_access, verify_console_page
from console_browser_tunnel import ConsoleGateway, ConsoleRequest
from core import SetupError
from deployment_preparation import EKSPreparationCheckError, PreparationError, receipt_for
from cleanup import CMPRequestError, EKSConsole
from eks_console import generate_eks_console, rebuild_console_namespace, submission_port_forward
from setup import UI
from test_complete import cluster
from test_setup import fixture


@contextmanager
def login_page(assets):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            content_type, body = assets.get(self.path, ('text/plain', b''))
            self.send_response(200 if body else 502)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body) + ('truncated' in self.path)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}'
        finally:
            server.shutdown()
            worker.join()


class ConsoleAccessTests(unittest.TestCase):
    def test_response_can_keep_making_progress_beyond_connect_timeout(self):
        class Stream(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Length', '6')
                self.end_headers()
                for _ in range(6):
                    self.wfile.write(b'x')
                    self.wfile.flush()
                    time.sleep(.035)

            def log_message(self, *_args):
                pass

        with ThreadingHTTPServer(('127.0.0.1', 0), Stream) as backend:
            thread = Thread(target=backend.serve_forever)
            thread.start()
            origin = f'http://127.0.0.1:{backend.server_port}'
            try:
                with patch('console_access.HTTP_CONNECT_TIMEOUT', .1), patch('console_access.HTTP_IDLE_TIMEOUT', .12):
                    self.assertEqual(console_read(origin, origin)[1], b'xxxxxx')
            finally:
                backend.shutdown()
                thread.join()

    def test_gateway_reopens_a_failed_asset_connection_without_replaying_a_write(self):
        files = b'01234567' * (96 * 1024)
        requests = []

        class Backend(BaseHTTPRequestHandler):
            def reply(self, status, data, *, span=None):
                self.send_response(status)
                self.send_header('Content-Type', 'text/javascript')
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Accept-Ranges', 'bytes')
                self.send_header('ETag', '"version"')
                if span:
                    self.send_header('Content-Range', span)
                self.end_headers()

            def do_HEAD(self):
                self.reply(200, files)

            def do_GET(self):
                left, right = map(int, self.headers['Range'].removeprefix('bytes=').split('-'))
                first = left not in requests
                requests.append(left)
                part = files[left:right + 1]
                self.reply(206, part, span=f'bytes {left}-{right}/{len(files)}')
                self.wfile.write(part[:100] if left == 0 and first else part)

            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                requests.append(('write', body))
                if self.path == '/api/auth':
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Set-Cookie', 'access=fixture; HttpOnly')
                    self.send_header('Set-Cookie', 'refresh=fixture; HttpOnly')
                    self.end_headers()
                    self.wfile.write(b'{}')
                    return
                self.close_connection = True

            def log_message(self, *_args):
                pass

        with ThreadingHTTPServer(('127.0.0.1', 0), Backend) as backend:
            thread = Thread(target=backend.serve_forever)
            thread.start()
            starts = []

            @contextmanager
            def forward():
                starts.append(True)
                yield f'http://127.0.0.1:{backend.server_port}'

            gateway = ConsoleGateway(forward)
            worker = Thread(target=gateway.serve_forever)
            worker.start()
            opener = build_opener(ProxyHandler({}))
            path = gateway.origin + '/static/assets/main-ABCDEFGH.js'
            try:
                with opener.open(path, timeout=8) as response:
                    self.assertEqual(response.read(), files)
                self.assertEqual(requests.count(0), 2)
                self.assertEqual(len(requests), 5)
                with opener.open(path, timeout=8) as response:
                    self.assertEqual(response.read(), files)
                self.assertEqual(len(requests), 5, 'browser receives the verified bytes from cache')
                with opener.open(Request(gateway.origin + '/api/auth', data=b'login'), timeout=8) as response:
                    self.assertEqual(response.read(), b'{}')
                    self.assertEqual(response.headers.get_all('Set-Cookie'),
                                     ['access=fixture; HttpOnly', 'refresh=fixture; HttpOnly'])
                self.assertEqual(requests.count(('write', b'login')), 1)
                with self.assertRaises(HTTPError) as error:
                    opener.open(Request(gateway.origin + '/api/login', data=b'test'), timeout=8)
                self.assertEqual(error.exception.code, 502)
                self.assertEqual(requests.count(('write', b'test')), 1)
                with self.assertRaises(HTTPError) as blocked:
                    opener.open(Request(gateway.origin + '/api/login', data=b'test',
                                        headers={'Origin': 'https://unrelated.example'}), timeout=8)
                self.assertEqual(blocked.exception.code, 403)
                self.assertEqual(requests.count(('write', b'test')), 1)
                self.assertGreaterEqual(len(starts), 2)
            finally:
                gateway.finish()
                worker.join()
                backend.shutdown()
                thread.join()

    def test_fetches_runtime_scripts_and_styles_after_login_html(self):
        assets = {
            '/auth/login': ('text/html', b'<script src="/static/main.js"></script>'),
            '/static/main.js': ('text/javascript', b'load("/static/chunk.js", "/static/theme.css");'),
            '/static/chunk.js': ('text/javascript', b'init();'),
            '/static/theme.css': ('text/css', b'body {}'),
        }
        with login_page(assets) as origin:
            verify_console_page(origin)
            # A 200 from the login page and entry script must not hide a failed runtime asset.
            del assets['/static/chunk.js']
            with self.assertRaisesRegex(ConsoleProbeError, '502 for /static/chunk.js'):
                verify_console_page(origin)

    def test_browser_keeps_its_address_when_forwarding_restarts_or_a_request_is_cancelled(self):
        with login_page({'/api/instances': ('application/json', b'[]')}) as upstream:
            starts = iter(['fail', 'fail', 'ok', 'fail', 'ok'])

            @contextmanager
            def forward():
                if next(starts) == 'fail':
                    raise PreparationError('The temporary EKS route stopped.', category='kube_network')
                yield upstream

            gateway = ConsoleGateway(forward)
            worker = Thread(target=gateway.serve_forever)
            worker.start()
            opener = build_opener(ProxyHandler({}))
            origin = gateway.origin
            try:
                with patch('console_browser_tunnel.RETRY_DELAY', 0):
                    with self.assertRaises(HTTPError) as error:
                        opener.open(origin + '/api/instances', timeout=5)
                    self.assertEqual(error.exception.code, 502)
                    with opener.open(origin + '/api/instances', timeout=5) as response:
                        self.assertEqual(response.read(), b'[]')
                    gateway.browser.reset()
                    with opener.open(origin + '/api/instances', timeout=5) as response:
                        self.assertEqual(response.read(), b'[]')
                connection = HTTPConnection('127.0.0.1', gateway.server_port, timeout=5)
                try:
                    with patch.object(ConsoleRequest, 'send_error', side_effect=BrokenPipeError), \
                            patch.object(gateway, 'handle_error') as traceback:
                        connection.request('GET', '/', headers={'Host': 'unrelated.example'})
                        with self.assertRaises(RemoteDisconnected):
                            connection.getresponse()
                        traceback.assert_not_called()
                finally:
                    connection.close()
                with opener.open(origin + '/api/instances', timeout=5) as response:
                    self.assertEqual(response.read(), b'[]')
            finally:
                gateway.finish()
                worker.join()

    def test_saved_tunnel_requires_explicit_browser_confirmation_and_reconnects(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            review = dict(name='demo', consoleMode='new', consoleDeploy='K8S',
                          consoleEksArn=cluster()['arn'], consoleAccess={'mode': 'local'})
            (directory / 'review.json').write_text(json.dumps(review))
            signed = directory / 'signed-create'
            signed.mkdir()
            (directory / 'cluster-request.json').write_text('{"name":"demo"}')
            (signed / 'request.json').write_text('{"name":"demo"}')
            (signed / 'create-response.json').write_text('{"name":"demo","instanceId":"kf-demo"}')
            (signed / 'create-target.json').write_text('{"consoleUrl":"http://127.0.0.1:64239"}')
            messages = []
            reopen = show_console_access(UI(show=messages.append), directory, review)
            self.assertEqual(reopen, 'Run this command to open Console on this computer.')
            self.assertNotIn('64239', '\n'.join(messages))
            self.assertFalse((directory / 'console-web-result.json').exists())

            connections = []

            @contextmanager
            def tunnel(path, configuration):
                connections.append((path, configuration))
                yield f'http://127.0.0.1:{19624 + len(connections)}'

            choices = iter(['retry', 'seen', ''])
            with patch('console_access.browser_connection', tunnel), \
                    patch('console_access.verify_console_page'), patch('console_access.webbrowser.open') as browser:
                self.assertEqual(open_console(UI(lambda _: next(choices), messages.append), directory), 0)
                self.assertEqual([call.args[0] for call in browser.call_args_list],
                                 ['http://127.0.0.1:19625/auth/login', 'http://127.0.0.1:19626/auth/login'])
            self.assertEqual(connections, [(directory.resolve(), review)] * 2)
            self.assertEqual(json.loads((directory / 'console-web-result.json').read_text()),
                             {'clusterId': 'kf-demo', 'origin': None})
            self.assertIn('Browser check confirmed for Kafka cluster kf-demo.', messages)

    def deploy_receipts(self, directory, *, delegated=False):
        target = cluster()
        region, account = target['arn'].split(':')[3:5]
        review = dict(name='demo', account=account, region=region, consoleMode='new', consoleDeploy='K8S',
                      consoleEksArn=target['arn'], consoleAccess={'mode': 'local'})
        request = {'name': 'demo'}
        signed = directory / 'signed-create'
        signed.mkdir()
        plan = {'region': region, 'account': account}
        preparation = directory / 'deployment-preparation'
        preparation.mkdir()
        for path, content in {
            directory / 'review.json': review,
            directory / 'cluster-request.json': request,
            directory / 'cmp-credentials.json': {'accessKey': 'testAK', 'secretKey': 'testSK'},
            preparation / 'preparation-plan.json': plan,
            signed / 'request.json': request,
            signed / 'create-response.json': {'name': 'demo', 'instanceId': 'kf-demo'},
        }.items():
            path.write_text(json.dumps(content))
        if delegated:
            from final_deployment import execution_digest

            (directory / 'deployment-execution.json').write_text(json.dumps({
                'mode': 'local', 'allowEksConsoleRecovery': True,
                'reviewedPlanSha256': execution_digest(review, request, receipt_for(plan)),
            }))
        return target, region

    def test_page_can_pass_while_instance_list_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.deploy_receipts(directory)
            for response, error, expected in (
                ({'list': [{'instanceId': 'kf-demo', 'name': 'demo'}]}, None, None),
                ({'list': [{'instanceId': 'kf-demo', 'name': 'other'}]}, None, 'did not list Kafka cluster'),
                (None, CMPRequestError('CMP GET /api/v1/instances returned HTTP 502.'), 'HTTP 502'),
            ):
                with self.subTest(expected=expected):
                    result = ConsoleAcceptance()
                    address = 'http://127.0.0.1:19625'
                    with patch('console_access.browser_connection', return_value=nullcontext(address)), \
                            patch('console_access.verify_console_page') as page, \
                            patch('cleanup.CMP.request', return_value=response, side_effect=error) as api:
                        code = open_console(UI(show=lambda _: None), directory, interactive=False, acceptance=result)
                    page.assert_called_once_with(address, direct=False)
                    api.assert_called_once_with('GET', '/api/v1/instances?instanceId=kf-demo', timeout=15)
                    self.assertTrue(result.page_ready)
                    self.assertEqual(result.instance_list_ready, expected is None)
                    self.assertEqual(code, int(expected is not None))
                    if expected:
                        self.assertIn(expected, result.notes[0])

    def test_reopen_retries_only_an_authorized_repair_for_a_restricted_public_endpoint(self):
        cases = ((True, True, False), (True, False, False), (False, True, False), (False, True, True))
        for delegated, public, explicit in cases:
            with self.subTest(delegated=delegated, public=public, explicit=explicit), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                target, region = self.deploy_receipts(directory, delegated=delegated)
                failure = EKSPreparationCheckError(region, target, 'kube_network', {
                    'endpointPublicAccess': public, 'publicAccessCidrs': ['192.0.2.1/32'],
                })
                next_connection = nullcontext('http://127.0.0.1:19625')
                proposal = Mock(cidr='192.0.2.2/32', cluster_name=target['name'])
                messages = []
                with patch('console_access.browser_connection', side_effect=[failure, next_connection]) as connect, \
                        patch('eks_endpoint_access.propose_endpoint_access', return_value=proposal) as propose, \
                        patch('eks_endpoint_access.apply_endpoint_access') as apply, \
                        patch('console_access.verify_console_page'), patch('console_access.verify_console_instance'):
                    code = open_console(UI(show=messages.append), directory, interactive=False, diagnostics=[],
                                        repair_eks_access=explicit)
                if public and (delegated or explicit):
                    self.assertEqual(code, 0)
                    self.assertEqual(connect.call_count, 2)
                    self.assertEqual(propose.call_args.args[1], target['name'])
                    apply.assert_called_once_with(propose.call_args.args[0], proposal)
                else:
                    self.assertEqual(code, 1)
                    connect.assert_called_once()
                    propose.assert_not_called()
                    apply.assert_not_called()

    def test_partial_download_of_a_referenced_stylesheet_fails(self):
        assets = {
            '/auth/login': ('text/html', b'<link rel="stylesheet" href="/static/truncated.css">'),
            '/static/truncated.css': ('text/css', b'body {}'),
        }
        with login_page(assets) as origin, self.assertRaisesRegex(ConsoleProbeError, 'incomplete'):
            verify_console_page(origin)

    def test_malformed_asset_address_is_reported_without_leaking_the_value(self):
        page = b'<script src="http://[private-fixture-data"></script>'
        with patch('console_access.console_read', return_value=('text/html', page)), \
                self.assertRaisesRegex(ConsoleProbeError, 'invalid asset address') as error:
            verify_console_page('https://console.example.com')
        self.assertNotIn('private-fixture-data', str(error.exception))

    def test_console_browser_ignores_receipts_from_a_different_signed_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            signed = directory / 'signed-create'
            signed.mkdir()
            (directory / 'cluster-request.json').write_text('{"name":"demo","spec":{"vpc":"vpc-test"}}')
            (signed / 'request.json').write_text('{"name":"demo","spec":{"vpc":"vpc-other"}}')
            (signed / 'create-response.json').write_text('{"name":"demo","instanceId":"kf-demo"}')
            self.assertEqual(accepted_cluster(directory, 'demo'), (None, None))

    def test_unreachable_ingress_shows_the_dns_recovery_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            review = dict(name='demo', consoleMode='new', consoleDeploy='K8S', consoleEksArn=cluster()['arn'],
                          consoleAccess={'mode': 'ingress', 'origin': 'https://console.example.com',
                                         'host': 'console.example.com'})
            (directory / 'review.json').write_text(json.dumps(review))
            messages = []
            with patch('console_access.verify_console_page', side_effect=ConsoleProbeError('DNS lookup failed')), \
                    patch('console_access.webbrowser.open') as browser:
                self.assertEqual(open_console(UI(lambda _: 'leave', messages.append), directory), 1)
                browser.assert_not_called()
            output = '\n'.join(messages)
            self.assertIn('company network or VPN', output)
            self.assertIn('get ingress automq-console', output)
            self.assertFalse((directory / 'console-web-result.json').exists())

    def test_denied_tunnel_shows_separate_connectivity_and_permission_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            review = dict(name='demo', consoleMode='new', consoleDeploy='K8S', consoleEksArn=cluster()['arn'])
            (directory / 'review.json').write_text(json.dumps(review))
            messages = []
            with patch('console_access.browser_connection', side_effect=PreparationError('private-fixture-detail')):
                self.assertEqual(open_console(UI(lambda _: 'leave', messages.append), directory), 1)
            output = '\n'.join(messages)
            self.assertIn('--request-timeout=8s get --raw=/version', output)
            self.assertIn('auth can-i create pods --subresource=portforward', output)
            self.assertIn('permission check returns yes', output)
            self.assertNotIn('private-fixture-detail', output)

    def test_invalid_replacement_address_stays_at_browser_address_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            review = dict(name='demo', consoleMode='existing',
                          consoleAccess={'mode': 'url', 'origin': 'https://console.example.com'})
            (directory / 'review.json').write_text(json.dumps(review))
            choices = iter(['url', 'https://bad.example.com/auth/login', 'https://replacement.example.com', 'leave'])
            messages = []
            initial = ConsoleProbeError('DNS lookup failed')
            with patch('console_access.verify_console_page', side_effect=[initial, None]), \
                    patch('console_access.webbrowser.open') as browser:
                self.assertEqual(open_console(UI(lambda _: next(choices), messages.append), directory), 0)
                browser.assert_called_once_with('https://replacement.example.com/auth/login')
            self.assertIn('Enter a fixed HTTPS address without a path', '\n'.join(messages))


    def test_recovery_copy_uses_its_namespace_for_install_access_readiness_and_cleanup(self):
        state = fixture()
        state.update(console_eks=cluster(), console_password='TEST_PASSWORD',
                     api_credentials={'accessKey': 'TEST_AK', 'secretKey': 'TEST_SK'})
        state['home'].update(config='ENCODED_CONFIG', image='example.test/console:1.2.3')
        namespace = 'automq-console-recovery'
        arn = state['console_eks']['arn']
        review = {'consoleMode': 'new', 'consoleDeploy': 'K8S', 'consoleNamespace': namespace,
                  'consoleEksArn': arn, 'region': state['home']['region']}
        with tempfile.TemporaryDirectory() as tmp:
            original, recovered = Path(tmp) / 'original', Path(tmp) / 'recovered'
            original.mkdir()
            generate_eks_console(original, state)
            shutil.copytree(original, recovered)
            old_secret = json.loads((original / 'console-secret.json').read_text())
            rebuild_console_namespace(recovered, review)
            secret = json.loads((recovered / 'console-secret.json').read_text())
            self.assertEqual(secret['metadata']['namespace'], namespace)
            self.assertEqual(secret['stringData'], old_secret['stringData'])
            self.assertEqual(old_secret['metadata']['namespace'], 'automq-console')
            self.assertEqual(json.loads((recovered / 'console-values.json').read_text())['serviceAccount']['name'],
                             'automq-console')
            self.assertEqual((recovered / 'console-storageclass.json').read_bytes(),
                             (original / 'console-storageclass.json').read_bytes())
            install = (recovered / 'install-console-eks.sh').read_text()
            for expected in (f'--namespace {namespace} --values', f'-n {namespace} get serviceaccount automq-console',
                             f'-n {namespace} rollout status statefulset/automq-console',
                             f'-n {namespace} get statefulset automq-console'):
                self.assertIn(expected, install)
            for forward in ((recovered / 'access-console.sh').read_text(),
                            submission_port_forward(review['region'], arn, namespace)):
                self.assertIn(f'-n {namespace} port-forward service/automq-console-web-loadbalancer', forward)
            cleanup = EKSConsole(arn, 'a' * 36, namespace=namespace)
            self.assertEqual(cleanup.helm[-2:], ['--namespace', namespace])
            self.assertEqual(cleanup.kubectl[-2:], ['--namespace', namespace])
            self.assertEqual(cleanup.identity['namespace'], namespace)

    def test_private_ingress_uses_explicit_subnets_and_https_allowlist(self):
        state = fixture()
        state.update(console_eks=cluster(), console_password='TEST_PASSWORD',
                     api_credentials={'accessKey': 'TEST_AK', 'secretKey': 'TEST_SK'})
        state['home'].update(config='ENCODED_CONFIG', image='automq.azurecr.io/automq/automq-byoc-console:8.4.13-aws')
        aws = Mock()
        aws.read.return_value = {'Certificate': {'Status': 'ISSUED', 'DomainName': '*.example.com'}}
        certificate = 'arn:aws:acm:us-east-1:123456789012:certificate/example'
        aws.read.return_value['Certificate']['SubjectAlternativeNames'] = {'unreadable': 'private-fixture-data'}
        with self.assertRaisesRegex(SetupError, 'readable ACM certificate record') as error:
            private_ingress('console.example.com', certificate, '10.20.0.0/16', state, aws)
        self.assertNotIn('private-fixture-data', str(error.exception))
        aws.read.return_value['Certificate'].pop('SubjectAlternativeNames')
        with self.assertRaisesRegex(SetupError, 'specific IPv4 CIDRs'):
            private_ingress('console.example.com', certificate, '0.0.0.0/1,128.0.0.0/1', state, aws)
        with self.assertRaisesRegex(SetupError, 'covers'):
            private_ingress('console.dev.example.com', certificate, '10.0.0.0/16', state, aws)
        access = private_ingress('console.example.com', certificate, '10.20.0.0/16', state, aws)
        state['console_web_access'] = dict(access, subnets=['subnet-alba', 'subnet-albb'])
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            generate_eks_console(output, state)
            rendered = subprocess.check_output(['helm', 'template', 'automq-console', str(output / 'console-chart'),
                                                '--values', str(output / 'console-values.json')], text=True)
            ingress = next(doc for doc in yaml.safe_load_all(rendered) if doc and doc['kind'] == 'Ingress')
            self.assertEqual(ingress['spec']['rules'][0]['host'], 'console.example.com')
            annotations = ingress['metadata']['annotations']
            self.assertEqual(annotations['alb.ingress.kubernetes.io/scheme'], 'internal')
            self.assertEqual(annotations['alb.ingress.kubernetes.io/listen-ports'], '[{"HTTPS":443}]')
            self.assertEqual(annotations['alb.ingress.kubernetes.io/inbound-cidrs'], '10.20.0.0/16')
            self.assertEqual(annotations['alb.ingress.kubernetes.io/subnets'], 'subnet-alba,subnet-albb')
            self.assertEqual(annotations['alb.ingress.kubernetes.io/certificate-arn'], certificate)
