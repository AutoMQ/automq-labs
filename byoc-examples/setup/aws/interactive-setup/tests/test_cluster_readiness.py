"""Verify progress, timeout, and Kafka connectivity independently of provisioning."""
from contextlib import contextmanager
from contextvars import Context
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from cleanup import CMPRequestError
from cluster_readiness import follow_cluster, probe_kafka, verify_endpoints, wait_for_endpoints
from display import Display
from i18n import use_language
from rich.console import Console


class ReadinessTests(unittest.TestCase):
    receipt = {'name': 'demo', 'instanceId': 'kf-test'}
    endpoint = {'protocol': 'PLAINTEXT', 'bootstrapServers': 'kafka.private:9092'}

    def setUp(self):
        self.ui = Mock()
        self.client = Mock()
        self.now = 0
        for name, method in [('monotonic', lambda: self.now), ('sleep', self.advance)]:
            clock = patch('cluster_readiness.time.' + name, method)
            clock.start()
            self.addCleanup(clock.stop)

    def advance(self, seconds):
        self.now += seconds

    def test_deployment_deadline_includes_listener_read_and_last_sleep(self):
        from cluster_readiness import WAIT_SECONDS
        self.assertEqual(WAIT_SECONDS, 600)
        def slow(method, path, *, timeout, **kwargs):
            self.assertLessEqual(timeout, min(30, 600 - self.now))
            if path.endswith('/endpoints'):
                self.advance(timeout)
                return {'list': [self.endpoint]}
            if self.now < 590:
                return dict(self.receipt, state='Creating')
            self.advance(9)
            return dict(self.receipt, state='Running')
        self.client.request.side_effect = slow
        self.assertIsNone(wait_for_endpoints(self.ui, self.client, self.receipt, WAIT_SECONDS))
        self.assertEqual(self.now, 600)
        self.assertEqual(self.client.request.call_args.kwargs['timeout'], 1)

    def test_late_second_listener_required_before_success(self):
        self.client.request.side_effect = [dict(self.receipt, state='Running'), {'list': [self.endpoint]},
                                           dict(self.receipt, state='Running'),
                                           {'list': [self.endpoint, dict(self.endpoint, protocol='SSL')]}]
        result = wait_for_endpoints(self.ui, self.client, self.receipt, 600, expected_protocols={'SSL', 'PLAINTEXT'})
        self.assertEqual(len(result[1]), 2)
        self.assertEqual(self.now, 10)

    def test_eventual_status_and_listener_publication(self):
        ready = dict(self.receipt, state='Running')
        self.client.request.side_effect = [None, CMPRequestError('HTTP 503', True),
                                           dict(self.receipt, state='Creating'), ready, {'list': []},
                                           ready, {'list': [self.endpoint]}]
        self.assertEqual(wait_for_endpoints(self.ui, self.client, self.receipt, 60), (ready, [self.endpoint]))
        self.assertTrue(all(c.args[0] == 'GET' for c in self.client.request.call_args_list))

    def test_timeout_is_bounded_even_when_requests_fail(self):
        self.client.request.side_effect = CMPRequestError('HTTP 503', True)
        self.assertIsNone(wait_for_endpoints(self.ui, self.client, self.receipt, 12))
        self.assertEqual(self.now, 12)
        self.assertEqual(self.client.request.call_args.kwargs['timeout'], 2)
        self.assertIn('timed out', self.ui.explain.call_args.args[0])

    @patch.dict('os.environ', {'TERM': 'xterm-256color'})
    def test_repeated_creating_polls_share_one_live_clock(self):
        self.ui.show = Display(Console(file=StringIO(), force_terminal=True))
        ready = dict(self.receipt, state='Running')
        self.client.request.side_effect = [dict(self.receipt, state='Creating')] * 2 + [
            ready, {'list': [self.endpoint]}]
        frames = []
        lifetimes = []

        @contextmanager
        def capture_line(render):
            lifetimes.append('opened')

            def sample_during_poll_delay(seconds):
                self.advance(1)
                # Automatic terminal refresh runs outside the command's language context.
                frames.append(Context().run(render))
                self.advance(seconds - 1)

            try:
                with patch('cluster_readiness.time.sleep', sample_during_poll_delay):
                    yield
            finally:
                lifetimes.append('closed')

        with patch.object(self.ui.show, 'live_line', capture_line), use_language('zh-CN'):
            self.assertEqual(wait_for_endpoints(self.ui, self.client, self.receipt, 1200),
                             (ready, [self.endpoint]))
        self.assertEqual(lifetimes, ['opened', 'closed'])
        self.assertEqual(len(frames), 2)
        for check, (frame, elapsed) in enumerate(zip(frames, ['00:01', '00:11']), start=1):
            self.assertIn(elapsed, frame)
            self.assertIn('20:00', frame)
            self.assertIn('已等', frame)
            self.assertIn('上限', frame)
            self.assertIn(f'已查 {check} 次', frame)
            self.assertIn('Creating', frame)
            self.assertNotIn('\n', frame)
        self.assertEqual(self.client.request.call_count, 4)

    @patch.dict('os.environ', {'TERM': 'xterm-256color'})
    def test_terminal_restores_cursor_on_timeout_and_interrupt(self):
        for outcome in ('timeout', 'interrupt'):
            with self.subTest(outcome=outcome):
                stream = StringIO()
                self.ui.show = Display(Console(file=stream, force_terminal=True, width=80))
                if outcome == 'interrupt':
                    self.client.request.side_effect = KeyboardInterrupt()
                    with self.assertRaises(KeyboardInterrupt):
                        wait_for_endpoints(self.ui, self.client, self.receipt, 12)
                else:
                    self.client.request.return_value = dict(self.receipt, state='Creating')
                    self.assertIsNone(wait_for_endpoints(self.ui, self.client, self.receipt, 12))
                self.assertIn('\x1b[?25h', stream.getvalue())

    def test_quiet_plain_output_for_unchanged_state_beyond_one_minute(self):
        stream = StringIO()
        self.ui.show = Display(Console(file=stream, force_terminal=False, width=120))
        self.client.request.return_value = dict(self.receipt, state='Creating')
        self.assertIsNone(wait_for_endpoints(self.ui, self.client, self.receipt, 75))
        output = stream.getvalue()
        self.assertEqual(output.count('Creating'), 1)
        self.assertNotIn('\x1b', output)
        self.assertNotIn('\r', output)
        self.assertIn('timed out', self.ui.explain.call_args.args[0])

    def test_malformed_listener_list_keeps_the_cluster_receipt_for_resume(self):
        ready = dict(self.receipt, state='Running')
        for rows in ('private-fixture-data', {}, [dict(self.endpoint, protocol='private-fixture-data')]):
            with self.subTest(rows=rows):
                self.client.request.side_effect = [ready, {'list': rows}]
                self.assertIsNone(wait_for_endpoints(self.ui, self.client, self.receipt, 60))
                text = self.ui.explain.call_args.args[0]
                self.assertIn('Keep the creation receipt', text)
                self.assertNotIn('private-fixture-data', text)

    def test_terminal_failure_denied_or_mismatched_receipt_stops_polling(self):
        for row in [dict(self.receipt, state='Abnormal'), dict(self.receipt, name='other'), CMPRequestError('HTTP 403')]:
            with self.subTest(row=row):
                self.client.request.reset_mock()
                self.client.request.side_effect = [row]
                self.assertIsNone(wait_for_endpoints(self.ui, self.client, self.receipt, 60))
                self.client.request.assert_called_once()

    def test_read_only_kafka_metadata_matches_expected_cluster(self):
        with patch('confluent_kafka.admin.AdminClient') as admin:
            metadata = admin.return_value.list_topics.return_value
            metadata.brokers = {1: 'broker'}
            metadata.cluster_id = 'kafka-id'
            self.assertEqual(probe_kafka(self.endpoint, {}, 'kafka-id'), 1)
            admin.return_value.list_topics.assert_called_once_with(timeout=8)
            self.assertFalse(admin.call_args.args[0]['allow.auto.create.topics'])
            with self.assertRaises(ValueError):
                probe_kafka(self.endpoint, {}, 'different-id')

    def test_private_or_protected_endpoint_is_reported_without_false_success(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict('os.environ', AUTOMQ_KAFKA_CLIENT_CONFIG=''):
            root = Path(tmp)
            with patch('cluster_readiness.probe_kafka', side_effect=ValueError) as client:
                verify_endpoints(self.ui, root, self.receipt, [dict(self.endpoint), dict(self.endpoint, protocol='SSL')])
                client.assert_called_once()
            result = json.loads((root / 'kafka-connection.json').read_text())
            self.assertEqual([r['verified'] for r in result['endpoints']], [False, False])

    def test_running_cluster_still_delivers_saved_addresses_when_local_client_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('cluster_readiness.CMP'), patch('cluster_readiness.service_credentials'), \
                    patch('cluster_readiness.wait_for_endpoints', return_value=(self.receipt, [dict(self.endpoint)])), \
                    patch('cluster_readiness.probe_kafka', side_effect=ImportError):
                self.assertTrue(follow_cluster(self.ui, root, 'http://127.0.0.1:8080', self.receipt))
            report = json.loads((root / 'kafka-connection.json').read_text())
            self.assertFalse(report['endpoints'][0]['verified'])
            self.assertIn('Python environment', report['checkNotes'][0])

    def test_authenticated_success_does_not_write_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            auth = root / 'client.json'
            auth.write_text(json.dumps({'security.protocol': 'SASL_SSL', 'sasl.password': 'test-secret'}))
            with patch.dict('os.environ', AUTOMQ_KAFKA_CLIENT_CONFIG=str(auth)), patch('cluster_readiness.probe_kafka', return_value=3):
                verify_endpoints(self.ui, root, self.receipt, [dict(self.endpoint, protocol='SASL_SSL')])
            report = (root / 'kafka-connection.json').read_text()
            self.assertTrue(json.loads(report)['endpoints'][0]['verified'])
            self.assertNotIn('test-secret', report)

    def test_unwritable_connection_report_names_the_failed_stage(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict('os.environ', AUTOMQ_KAFKA_CLIENT_CONFIG=''):
            root = Path(tmp)
            with patch('cluster_readiness.probe_kafka', return_value=1), \
                    patch('cluster_readiness.tempfile.NamedTemporaryFile', side_effect=PermissionError('private-fixture-data')):
                self.assertFalse(verify_endpoints(self.ui, root, self.receipt, [dict(self.endpoint)]))
        text = self.ui.explain.call_args.args[0]
        self.assertIn('could not save kafka-connection.json', text)
        self.assertIn('Restore write access', text)
        self.assertNotIn('private-fixture-data', text)

    def test_eks_verification_marks_its_network_and_never_claims_local_access(self):
        cases = [(True, None, True), (True, None, False), (False, 'check', True), (False, 'save', False)]
        for automatic, choice, verified in cases:
            with self.subTest(automatic=automatic, choice=choice, verified=verified), tempfile.TemporaryDirectory() as tmp, \
                    patch.dict('os.environ', AUTOMQ_KAFKA_CLIENT_CONFIG=''):
                root = Path(tmp)
                (root / 'automq-eks-evidence.json').touch()
                self.ui.choose.reset_mock()
                self.ui.choose.return_value = (choice, choice)
                self.ui.show = Mock(spec=lambda _: None)
                with patch('cluster_readiness.probe_kafka', side_effect=ValueError), \
                        patch('cluster_readiness.check_from_eks', return_value=verified) as check:
                    result = verify_endpoints(self.ui, root, dict(self.receipt, kafkaClusterId='id'), [dict(self.endpoint)],
                                              automatic_eks_check=automatic)
                report = json.loads((root / 'kafka-connection.json').read_text())
                row = report['endpoints'][0]
                self.assertEqual(result, verified)
                self.assertEqual(row.get('verifiedFromEks', False), verified)
                self.assertFalse(row['verifiedFromThisMachine'])
                self.assertEqual(self.ui.choose.call_count, 0 if automatic else 1)
                self.assertEqual(check.call_count, 0 if choice == 'save' else 1)

    def test_private_client_job_uses_exact_listener_and_rejects_wrong_cluster(self):
        import subprocess
        from eks_kafka_probe import check_from_eks
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            arn = 'arn:aws:eks:us-east-1:123456789012:cluster/eks1'
            (root / 'automq-eks-evidence.json').write_text(json.dumps({'clusterArn': arn}))
            spec = dict(deployType='K8S', region='us-east-1', scope='123456789012',
                        kubernetesClusterId='eks1', kubernetesNamespace='demo')
            (root / 'cluster-request.json').write_text(json.dumps({'spec': spec}))
            for expected in ['correct', 'wrong']:
                outputs = ['image:1', '{"metadata":{"uid":"probe-uid"}}', '{"succeeded":1}',
                           'Cluster ID: correct\nbroker:9092 (id: 1 rack: null) -> (', '{}', '']
                env = {'NO_PROXY': 'selected.fixture'}
                with patch('eks_kafka_probe.local_eks_route', return_value=env), patch('eks_kafka_probe.subprocess.run', side_effect=[subprocess.CompletedProcess([], 0, o) for o in outputs]) as run:
                    result = check_from_eks(root, dict(self.receipt, kafkaClusterId=expected), self.endpoint)
                    self.assertEqual(result, expected == 'correct')
                    self.assertTrue(all(command.kwargs['env'] is env for command in run.call_args_list))
                    manifest = json.loads(run.call_args_list[1].kwargs['input'])
                    self.assertTrue(manifest['spec']['ttlSecondsAfterFinished'])
                    self.assertEqual(json.loads(run.call_args_list[4].kwargs['input'])['preconditions'],
                                     {'uid': 'probe-uid'})
                    self.assertEqual(json.loads(run.call_args_list[4].kwargs['input'])['propagationPolicy'],
                                     'Foreground')
                    pod = manifest['spec']['template']['spec']
                    self.assertFalse(pod['automountServiceAccountToken'])
                    self.assertEqual(pod['containers'][0]['command'][-1], self.endpoint['bootstrapServers'])
            (root / 'automq-eks-evidence.json').write_text(json.dumps({'clusterArn': arn.replace('123456789012', '111111111111')}))
            with patch('eks_kafka_probe.subprocess.run') as run:
                with self.assertRaisesRegex(ValueError, 'EKS context or listener mismatch'):
                    check_from_eks(root, dict(self.receipt, kafkaClusterId='correct'), self.endpoint)
                run.assert_not_called()

    def test_manual_eks_probe_uses_matching_review_and_local_kubeconfig(self):
        from eks_kafka_probe import saved_kafka_eks_target
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            arn = 'arn:aws:eks:us-east-1:123456789012:cluster/test-eks'
            review = {'consoleEksArn': arn, 'consoleDeploy': 'K8S', 'region': 'us-east-1', 'account': '123456789012'}
            spec = {'kubernetesClusterId': 'test-eks', 'deployType': 'K8S', 'region': 'us-east-1', 'scope': review['account']}
            (root / 'review.json').write_text(json.dumps(review))
            (root / 'cluster-request.json').write_text(json.dumps({'spec': spec}))
            self.assertIsNone(saved_kafka_eks_target(root))
            (root / 'eks-test-eks.kubeconfig').touch()
            self.assertEqual(saved_kafka_eks_target(root), arn)
            spec['scope'] = '111111111111'
            (root / 'cluster-request.json').write_text(json.dumps({'spec': spec}))
            self.assertIsNone(saved_kafka_eks_target(root))
