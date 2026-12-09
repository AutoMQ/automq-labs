"""Offline evidence for bounded read-only readiness observations."""
from dataclasses import asdict
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from cleanup import CMPRequestError
from core import SetupError
from deployment_preparation import PreparationError
from final_deployment import wait_for_console_metadata
from readiness_wait import Observation, Policy, State, wait
from setup import UI
from software_deployment import SoftwareExecution, software_plan
from test_software_deployment import software_fixture
from wizard_diagnostics import diagnostic_session, record_wait_progress


class FakeClock:
    def __init__(self):
        self.now = 0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class WaitTests(unittest.TestCase):
    def test_composite_probe_recalculates_shared_request_budget(self):
        clock = FakeClock()
        timeouts = []
        progress = []

        def probe(budget):
            timeouts.append(budget.timeout())
            clock.now += 4
            timeouts.append(budget.timeout())
            # The read uses the remaining budget; no later request can start.
            clock.now += 3
            return Observation(State.PENDING, 'SYNTHETIC_PRIVATE_PAYLOAD')

        result = wait(probe, Policy(7, 2, 5), clock=clock.clock, sleep=clock.sleep,
                      on_progress=progress.append)
        self.assertEqual(timeouts, [5, 3])
        self.assertEqual(result.state, State.TIMED_OUT)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(result.attempts, 1)
        self.assertEqual(progress[-1].remaining, 0)
        self.assertNotIn('SYNTHETIC_PRIVATE_PAYLOAD', repr([asdict(row) for row in progress]))

    def test_all_terminal_states_and_retryable_only_continue(self):
        for terminal in (State.READY, State.FAILED, State.UNKNOWN):
            with self.subTest(terminal=terminal):
                clock = FakeClock()
                probe = Mock(side_effect=[Observation(State.PENDING), Observation(State.RETRYABLE),
                                          Observation(terminal, 'result')])
                result = wait(probe, Policy(30, 3, 8), clock=clock.clock, sleep=clock.sleep)
                self.assertEqual(result.state, terminal)
                self.assertEqual(result.last.value, 'result')
                self.assertEqual(clock.sleeps, [3, 3])
                self.assertEqual(probe.call_count, 3)

    def test_deadline_cancel_and_unclassified_exception_do_not_retry(self):
        clock = FakeClock()
        probe = Mock(return_value=Observation(State.PENDING))
        self.assertEqual(wait(probe, Policy(10, 3, 4), clock=clock.clock, sleep=clock.sleep,
                              cancelled=lambda: True).state, State.CANCELLED)
        probe.assert_not_called()
        result = wait(probe, Policy(10, 3, 4), clock=clock.clock, sleep=clock.sleep)
        self.assertEqual(clock.sleeps, [3, 3, 3, 1])
        self.assertEqual(result.state, State.TIMED_OUT)
        for error in (KeyboardInterrupt(), PreparationError('synthetic unknown')):
            probe = Mock(side_effect=error)
            with self.assertRaises(type(error)):
                wait(probe, Policy(10, 2, 4), clock=clock.clock, sleep=clock.sleep)
            probe.assert_called_once()
        for duration in (0, float('inf'), float('nan')):
            with self.assertRaises(ValueError):
                Policy(duration, 2, 4)

    def test_console_metadata_keeps_existing_retry_and_terminal_auth_policy(self):
        for new, response, expected in [
            (True, CMPRequestError('HTTP 401'), 2),
            (False, CMPRequestError('HTTP 401'), 1),
            (True, CMPRequestError('HTTP 403'), 1),
            (True, {'region': 'different'}, 1),
            (True, CMPRequestError('HTTP 503', True), 2),
        ]:
            with self.subTest(new=new, response=response), patch('cleanup.CMP') as cmp:
                clock = FakeClock()
                client = cmp.return_value
                client.request.side_effect = [response, {'region': 'expected'}]
                with patch('readiness_wait.time.monotonic', clock.clock), patch('readiness_wait.time.sleep', clock.sleep):
                    if expected == 1:
                        with self.assertRaises(SetupError):
                            wait_for_console_metadata(UI(show=lambda _: None), 'fixture', ('x', 'y'),
                                                      {'region': 'expected'}, new_console=new)
                    else:
                        wait_for_console_metadata(UI(show=lambda _: None), 'fixture', ('x', 'y'),
                                                  {'region': 'expected'}, new_console=new)
                self.assertEqual(client.request.call_count, expected)
                self.assertTrue(all(call.args[0] == 'GET' and call.kwargs['timeout'] <= 10
                                    for call in client.request.call_args_list))

    def test_nlb_pending_beyond_old_three_minute_window_uses_one_preparation(self):
        state = software_fixture()
        state.update(software_access_mode='nlb', lb_subnets=state['subnets'],
                     software_client_cidrs=['10.0.0.0/16'])
        execution = SoftwareExecution.__new__(SoftwareExecution)
        execution.plan = software_plan(state)
        execution.create_once = Mock()
        clock = FakeClock()
        pending = {'status': {'loadBalancer': {}}}
        ready = {'status': {'loadBalancer': {'ingress': [{'hostname': 'synthetic.example'}]}}}
        execution.get = Mock(side_effect=lambda *args, **kwargs: ready if clock.now >= 240 else pending)
        with patch('readiness_wait.time.monotonic', clock.clock), patch('readiness_wait.time.sleep', clock.sleep):
            self.assertEqual(execution.bootstrap(create_access=False), 'synthetic.example:9092')
        execution.create_once.assert_called_once()
        self.assertFalse(execution.create_once.call_args.kwargs['create_missing'])
        self.assertGreater(clock.now, 180)
        self.assertTrue(all(call.kwargs['timeout'] <= 30 for call in execution.get.call_args_list))

        clock = FakeClock()
        execution.get.reset_mock()
        execution.get.side_effect = lambda *args, **kwargs: pending
        with patch('readiness_wait.time.monotonic', clock.clock), patch('readiness_wait.time.sleep', clock.sleep):
            with self.assertRaisesRegex(SetupError, 'has no assigned address'):
                execution.bootstrap(create_access=False)
        self.assertEqual(clock.now, 600)
        self.assertEqual(execution.get.call_args.kwargs['timeout'], 5)

    def test_nlb_read_timeout_is_distinct_from_pending_and_denial(self):
        state = software_fixture()
        state.update(software_access_mode='nlb', lb_subnets=state['subnets'],
                     software_client_cidrs=['10.0.0.0/16'])
        execution = SoftwareExecution.__new__(SoftwareExecution)
        execution.plan = software_plan(state)
        execution.create_once = Mock()
        clock = FakeClock()
        execution.get = Mock(side_effect=PreparationError('private fixture timeout', timed_out=True))
        with patch('readiness_wait.time.monotonic', clock.clock), patch('readiness_wait.time.sleep', clock.sleep):
            with self.assertRaisesRegex(SetupError, 'address is unknown') as caught:
                execution.bootstrap(create_access=False)
        self.assertEqual(clock.now, 600)
        self.assertNotIn('private fixture timeout', str(caught.exception))
        execution.create_once.assert_called_once()
        execution.get.reset_mock()
        execution.get.side_effect = PreparationError('Forbidden')
        with self.assertRaises(PreparationError):
            execution.bootstrap(create_access=False)
        execution.get.assert_called_once()

    def test_job_observation_uses_existing_job_and_preserves_verification_result(self):
        from eks_kafka_probe import check_probe_result
        from software_smoke import check_traffic_result, JOB_DEADLINE_SECONDS

        clock = FakeClock()
        invoke = Mock(side_effect=['{}', '{"succeeded":1}',
                                   'Cluster ID: fixture\nbroker:9092 (id: 1 rack: null) -> ('])
        with patch('readiness_wait.time.monotonic', clock.clock), patch('readiness_wait.time.sleep', clock.sleep):
            self.assertTrue(check_probe_result(invoke, 'job/fixture', 'fixture'))
        self.assertEqual(clock.now, 3)
        self.assertEqual([c.args[0] for c in invoke.call_args_list], ['get', 'get', 'logs'])
        self.assertTrue(all(c.kwargs['timeout'] <= 20 for c in invoke.call_args_list[:2]))
        clock = FakeClock()
        execution = Mock(namespace='fixture', kube=['kubectl'], env={})
        execution.get.return_value = {'status': {}}
        with patch('readiness_wait.time.monotonic', clock.clock), patch('readiness_wait.time.sleep', clock.sleep), \
             patch('software_smoke.run', return_value='') as logs:
            with self.assertRaises(SetupError):
                check_traffic_result(execution, 'synthetic.example:9092', 'fixture', 'job/fixture')
        self.assertEqual(clock.now, JOB_DEADLINE_SECONDS + 15)
        self.assertLessEqual(execution.get.call_args.kwargs['timeout'], 3)
        logs.assert_called_once()

    def test_diagnostic_progress_contains_only_safe_fields(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with diagnostic_session() as report:
                report.start(root, 'fixture')
                wait(lambda _: Observation(State.READY, 'PRIVATE_FAKE_PAYLOAD'), Policy(5, 1, 2),
                     on_progress=lambda value: record_wait_progress('console_metadata', value))
            lines = (root / 'automq-diagnostics.jsonl').read_text()
            row = next(x for x in map(json.loads, lines.splitlines()) if x['event'] == 'readiness_wait')
            self.assertEqual(row['outcome'], 'ready')
            self.assertEqual(row['attempts'], 1)
            self.assertNotIn('PRIVATE_FAKE_PAYLOAD', lines)
