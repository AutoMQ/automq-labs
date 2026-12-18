"""SSH key selection, strict host proof and redacted Terraform diagnostics."""
import base64
from pathlib import Path
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch

from native_terraform_lifecycle import NativeError, _runner
from native_transfer_pin import connection_pin, PIN_ERROR, UNSAFE


class TransferTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.hosts = self.folder / 'hosts'
        self.line = '192.0.2.1 ssh-ed25519 synthetic\n'
        self.hosts.write_text(self.line)
        self.hosts.chmod(0o600)
        self.pub = 'ecdsa-sha2-nistp256 ' + base64.b64encode(
            b'\0\0\0\x13ecdsa-sha2-nistp256\0\0\0\x08nistp256\0\0\0A\x04' + bytes(64)).decode()

    def probe(self, result, retry=True):
        with patch('subprocess.run', return_value=result) as call:
            pin = connection_pin(self.hosts, self.line, '/test/agent', retry=retry)
        args = call.call_args.args[0]
        for option in ('StrictHostKeyChecking=yes', 'HostKeyAlgorithms=ssh-ed25519', 'ForwardAgent=no',
                       'GlobalKnownHostsFile=/dev/null', 'IdentityFile=none'):
            self.assertIn(option, args)
        self.assertIn('ssh_host_ecdsa_key.pub', args[-1])
        self.assertEqual('ExecMainStartTimestampMonotonic' in args[-1], retry)
        return pin

    def test_two_host_keys_and_ed_only(self):
        self.assertEqual(self.probe(CompletedProcess([], 0, (self.pub + '\npending\n').encode())), self.pub)
        self.assertIsNone(self.probe(CompletedProcess([], 0, b'ed25519-only\n'), False))

    def test_unknown_receiver_or_host(self):
        for code, reply, expected in [(42, '', UNSAFE), (0, self.pub, UNSAFE), (255, '', PIN_ERROR),
                                      (0, 'ecdsa-sha2-nistp256 bad\npending', PIN_ERROR),
                                      (0, self.pub + '\nextra\npending', PIN_ERROR)]:
            with self.subTest(code=code), self.assertRaisesRegex(NativeError, expected):
                self.probe(CompletedProcess([], code, reply.encode()))
        self.hosts.write_text('different')
        with self.assertRaisesRegex(NativeError, PIN_ERROR):
            self.probe(CompletedProcess([], 0, b'ed25519-only\n'), False)

    def test_error_is_specific_without_raw_output(self):
        stderr = b'SSH authentication failed fixture-secret handshake failed: knownhosts: key mismatch'
        with patch('shutil.which', return_value='/fake'), patch('subprocess.run', return_value=CompletedProcess(
                [], 1, b'', stderr)), self.assertRaisesRegex(NativeError, 'rejected the SSH host key') as failure:
            _runner(self.folder / 'console-init', self.folder)(['apply'], 30)
        self.assertNotIn('fixture-secret', str(failure.exception))
