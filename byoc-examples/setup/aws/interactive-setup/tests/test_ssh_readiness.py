"""Offline timing and failure classification for the single EC2 SSH probe."""
import subprocess
import unittest
from unittest.mock import Mock, patch

from readiness_wait import State
from ssh_readiness import SSH_POLICY, check_ssh, main
from test_readiness_wait import FakeClock


class SSHReadinessTests(unittest.TestCase):
    def test_delayed_connection_and_timeout_same_target_and_options(self):
        for address in ('10.1.2.3', '192.0.2.44'):
            for ready_at in (40, None):
                with self.subTest(address=address, ready_at=ready_at):
                    clock = FakeClock()
                    target = 'ec2-user@' + address
                    args = ['-o', 'ConnectTimeout=10', '-o', 'IdentitiesOnly=yes', '-i', 'synthetic-key-name']
                    calls = []
                    progress = []
                    def run(command, **kwargs):
                        self.assertEqual(command, ['ssh', *args, target, 'true'])
                        self.assertLessEqual(kwargs['timeout'], min(25, 180 - clock.now))
                        calls.append(command)
                        if ready_at is not None and clock.now >= ready_at:
                            return subprocess.CompletedProcess(command, 0, stderr='')
                        return subprocess.CompletedProcess(command, 255, stderr=f'ssh: connect to host {address} port 22: Connection refused\n')
                    outcome = check_ssh(target, args, run=run, clock=clock.clock, sleep=clock.sleep,
                                        on_progress=progress.append)
                    self.assertEqual(outcome.state, State.READY if ready_at else State.TIMED_OUT)
                    self.assertEqual(clock.now, ready_at or SSH_POLICY.seconds)
                    self.assertEqual(len(calls), 9 if ready_at else 36)
                    self.assertEqual(progress[-1].state, outcome.state)
                    self.assertNotIn('synthetic-key-name', repr(progress))

    def test_only_exact_preconnection_errors_can_retry(self):
        address = '192.0.2.44'
        refused = f'ssh: connect to host {address} port 22: Connection timed out'
        cases = [(refused, State.READY, 2),
                 ('Permission denied (publickey).', State.FAILED, 1),
                 ('Host key verification failed.', State.FAILED, 1),
                 ('WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!', State.FAILED, 1),
                 (refused + '\nPRIVATE_SYNTHETIC_DATA', State.UNKNOWN, 1),
                 ('ssh: connect to host 192.0.2.45 port 22: Connection refused', State.UNKNOWN, 1),
                 ('Connection closed by remote host', State.UNKNOWN, 1)]
        for detail, expected, count in cases:
            with self.subTest(detail=detail):
                clock = FakeClock()
                client = Mock(side_effect=[subprocess.CompletedProcess([], 255, stderr=detail),
                                           subprocess.CompletedProcess([], 0, stderr='')])
                result = check_ssh('ec2-user@' + address, [], run=client, clock=clock.clock, sleep=clock.sleep)
                self.assertEqual(result.state, expected)
                self.assertEqual(client.call_count, count)
                self.assertNotIn('PRIVATE_SYNTHETIC_DATA', repr(result))
                self.assertEqual(clock.now, 5 if count == 2 else 0)

    def test_ambiguous_process_timeout_is_terminal_and_cancel_stops_before_next_probe(self):
        target = 'ec2-user@192.0.2.44'
        clock = FakeClock()
        client = Mock(side_effect=subprocess.TimeoutExpired('synthetic', 25))
        self.assertEqual(check_ssh(target, [], run=client, clock=clock.clock, sleep=clock.sleep).state, State.UNKNOWN)
        client.assert_called_once()
        client = Mock(return_value=subprocess.CompletedProcess([], 255, stderr='ssh: connect to host 192.0.2.44 port 22: Connection refused'))
        result = check_ssh(target, [], run=client, clock=clock.clock, sleep=clock.sleep,
                           cancelled=lambda: clock.now >= 5)
        self.assertEqual(result.state, State.CANCELLED)
        client.assert_called_once()
        client = Mock(side_effect=KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            check_ssh(target, [], run=client, clock=clock.clock, sleep=clock.sleep)
        client.assert_called_once()

    def test_invalid_target_is_rejected_and_interrupt_exit_is_130(self):
        client = Mock()
        for target in ('other@192.0.2.44', 'ec2-user@hostname', 'ec2-user@192.0.2.44,192.0.2.45'):
            with self.subTest(target=target), self.assertRaises(ValueError):
                check_ssh(target, [], run=client)
        client.assert_not_called()
        with patch('ssh_readiness.check_ssh', side_effect=KeyboardInterrupt()), patch('sys.stderr'):
            self.assertEqual(main('ec2-user@192.0.2.44', []), 130)
