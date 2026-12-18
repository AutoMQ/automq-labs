"""Offline Console SSH readiness and deployment boundary regressions."""
import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from i18n import use_language
from native_console_ssh import classify, problem, probe, ConsoleSSHError
from native_terraform_ec2_bootstrap import LAUNCH
from native_terraform_lifecycle import KafkaCreateUnconfirmed
from setup import main
from test_native_terraform_lifecycle import private
from test_verification_local import export_tls


class SSHDiagnostics(unittest.TestCase):
    def test_endpoint_route_is_scoped_and_keeps_original_host_pin(self):
        from console import reviewed_console_endpoint, public_console_tunnel, _endpoint_options
        from contextlib import contextmanager
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            receipt = base / LAUNCH
            launch = dict(InstanceId='i-' + '1' * 17, PrivateIp='10.1.1.10', PublicIp='192.0.2.1')
            private(receipt, json.dumps(launch).encode())
            key = base / 'fixture'
            private(key, b'fixture')
            commands = []

            @contextmanager
            def fake_forward(directory, command, env, **kwargs):
                commands.append(command)
                yield 'fixture'

            with patch('final_deployment.forward_console_process', fake_forward), \
                    patch('console.section_directory', return_value=base), \
                    reviewed_console_endpoint(receipt, launch['InstanceId'], launch['PrivateIp'],
                                              'eice-' + '2' * 17, 'us-east-1'):
                with public_console_tunnel(base, native_receipt=receipt, native_key=key):
                    command, = commands
                    self.assertEqual(command[-1], 'ec2-user@192.0.2.1')
                    self.assertIn('StrictHostKeyChecking=yes', command)
                    self.assertIn('UserKnownHostsFile=.console-known-hosts', command)
                    self.assertIn(str(key), command)
                    proxy, = [v for v in command if v.startswith('ProxyCommand=')]
                    self.assertIn('--private-ip-address 10.1.1.10 --remote-port 22', proxy)
                    self.assertNotIn('--local-port', proxy)
                for path, value in [(receipt, dict(launch, PrivateIp='10.1.2.3')),
                                    (receipt, dict(launch, InstanceId='i-other')), (base, launch)]:
                    with self.assertRaises(ValueError):
                        _endpoint_options(path, value)
            self.assertEqual(_endpoint_options(receipt, launch), [])
            with self.assertRaises(ValueError), reviewed_console_endpoint(
                    receipt, launch['InstanceId'], launch['PrivateIp'], 'eice-invalid;echo', 'us-east-1'):
                self.fail('unexpected route')

    def test_phase_and_redaction(self):
        for line, reason in (
            (b'kex_exchange_identification: Connection closed by remote host', 'banner'),
            (b'Connection reset by peer', 'closed'), (b'Connection refused', 'refused'),
            (b'Host key verification failed.', 'host'),
            (b'Permission denied (publickey).', 'identity'), (b'Address already in use', 'port'),
            (b'operation timed out', 'timeout'), (b'No route to host', 'route'),
            (b'ssh exited 255', 'unknown'),
        ):
            raw = line + b' private-marker'
            self.assertEqual(classify(raw), reason)
            for lang in ('en', 'zh-CN'):
                with use_language(lang), patch('subprocess.run', return_value=Mock(returncode=255, stderr=raw)) as call:
                    with self.assertRaises(ConsoleSSHError) as err:
                        probe(['ssh', 'fixture'])
                    self.assertEqual(str(err.exception), str(problem(reason)))
                    self.assertNotIn('private-marker', str(err.exception))
                    call.assert_called_once()
                    self.assertEqual(call.call_args.args[0][-1], 'true')
        with patch('subprocess.run', side_effect=subprocess.TimeoutExpired('ssh', 16)):
            with self.assertRaisesRegex(ConsoleSSHError, 'timed out'):
                probe(['ssh', 'fixture'])

    def test_uninstall_distinguishes_preflight_and_server_readback(self):
        from native_console_ssh import explain_removal_failure
        from setup import UI
        for lang, before, after in [('zh-CN', '尚未提交 Kafka 删除请求', '仍需通过 Console 核实'),
                                    ('en', 'Kafka removal did not start', 'Console could not confirm')]:
            with use_language(lang):
                for known in [False, True, None]:
                    lines = []
                    explain_removal_failure(UI(show=lines.append), problem('banner'), kafka_removed=known)
                    text = '\n'.join(lines)
                    self.assertIn('VPN', text)
                    self.assertEqual(before in text, known is False)
                    self.assertEqual(after in text, known is True)
                    self.assertNotIn('ConsoleSSHError', text)

    def test_cli_checks_original_host_even_during_uncertain_create(self):
        with TemporaryDirectory() as folder:
            out = Path(folder).resolve() / 'out'
            root = export_tls(out)
            ordinary = json.loads((root / 'console/ordinary.auto.tfvars.json').read_bytes())['ordinary']
            record = dict(PublicIp='8.8.8.8', InstanceId='i-0123456789abcdef0')
            private(root / 'console' / LAUNCH, json.dumps(record).encode())
            instance = dict(InstanceId=record['InstanceId'], PublicIpAddress=record['PublicIp'],
                            State={'Name': 'running'}, KeyName=ordinary['key_name'],
                            VpcId=ordinary['vpc'], SubnetId=ordinary['subnet'])
            response = dict(Reservations=[dict(Instances=[instance])])
            flags = ['--lang', 'zh-CN', '--check-console-ssh', str(out)]
            ui = Mock()
            with patch('setup.UI', return_value=ui), patch('verification_runners.account'), \
                    patch('verification_local.ssh_route', return_value=['ssh', 'fixture']), \
                    patch('native_terraform_bundle._status', side_effect=KafkaCreateUnconfirmed('uncertain')), \
                    patch('verification_runners.read', return_value=response) as aws, \
                    patch('native_terraform_lifecycle._runner', side_effect=AssertionError), \
                    patch('eks_endpoint_access.current_public_ipv4', side_effect=AssertionError), \
                    patch('subprocess.run', return_value=Mock(returncode=0)) as ssh:
                self.assertEqual(main(flags), 0)
                self.assertIn('不要重复提交', str(ui.mock_calls))
                self.assertIn('认证均已通过', str(ui.mock_calls))
                self.assertIn('describe-instances', aws.call_args.args[0])
                ssh.assert_called_once()
                instance['PublicIpAddress'] = '8.8.4.4'
                self.assertEqual(main(flags), 1)
                ssh.assert_called_once()
                self.assertFalse((root / 'verification-runs').exists())
                self.assertNotIn('8.8.8.8', str(ui.mock_calls))

    def test_recorded_port_can_reopen_after_close_but_rejects_a_live_listener(self):
        from contextlib import nullcontext
        from console import public_console_tunnel
        from deployment_preparation import PreparationError
        import socket
        with TemporaryDirectory() as folder:
            folder = Path(folder)
            receipt = folder / 'launch'
            key = folder / 'fake'
            private(receipt, b'{"PublicIp":"8.8.8.8"}')
            private(key, b'fixture')
            with socket.socket() as first:
                first.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                first.bind(('127.0.0.1', 0))
                first.listen(1)
                addr = first.getsockname()
                def reopen():
                    return public_console_tunnel(folder, native_receipt=receipt, native_key=key, local_port=addr[1])
                with patch('final_deployment.forward_console_process') as forward:
                    with self.assertRaises(PreparationError) as failure, reopen():
                        self.fail('must not use someone else’s listener')
                    self.assertEqual(failure.exception.category, 'port')
                    forward.assert_not_called()
                with socket.create_connection(addr, timeout=2) as client:
                    peer, _ = first.accept()
                    peer.close()
                    self.assertEqual(client.recv(1), b'')
            url = 'http://127.0.0.1:' + str(addr[1])
            with patch('final_deployment.forward_console_process', return_value=nullcontext(url)) as start:
                with reopen() as actual:
                    self.assertEqual(actual, url)
                command = start.call_args.args[1]
                self.assertIn('StrictHostKeyChecking=yes', command)
                self.assertIn('ExitOnForwardFailure=yes', command)
                self.assertIn('127.0.0.1:%s:127.0.0.1:8080' % addr[1], command)
