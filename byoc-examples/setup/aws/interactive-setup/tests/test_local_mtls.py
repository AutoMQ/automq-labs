"""Real, network-free OpenSSL issuance and client/server TLS handshake."""
from copy import deepcopy
import json
from pathlib import Path
import ssl
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import certificates
from configuration_checkpoint import ConfigurationCheckpoint
from core import SetupError
from flows import AWSWizard
from i18n import use_language
from model import listeners, request
from native_terraform_delivery import load, prepare
from setup import UI
from test_native_delivery import journey
from test_setup import fixture
import verification_client
from verification_flow import test_identity_hint as identity_hint


def handshake(folder, identity, server_name):
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(folder / 'server.pem', folder / 'server.key')
    server.load_verify_locations(cafile=folder / 'ca.pem')
    server.verify_mode = ssl.CERT_REQUIRED
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.load_verify_locations(cadata=identity['ca'])
    with TemporaryDirectory() as tmp:
        for field in ('key', 'certificate'):
            file = Path(tmp) / field
            file.touch(mode=0o600)
            file.write_text(identity[field])
        client.load_cert_chain(Path(tmp) / 'certificate', Path(tmp) / 'key')
    downstream, upstream = ssl.MemoryBIO(), ssl.MemoryBIO()
    ends = [client.wrap_bio(downstream, upstream, server_hostname=server_name),
            server.wrap_bio(upstream, downstream, server_side=True)]
    for _ in range(12):
        for end in ends[:]:
            try:
                end.do_handshake()
            except ssl.SSLWantReadError:
                continue
            assert end.getpeercert()
            ends.remove(end)
        if not ends:
            return
    raise AssertionError('incomplete handshake')


class MutualTLS(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.out = self.base / 'out'
        self.messages = []

    def wizard(self, auth):
        wizard = AWSWizard(self.out, UI(lambda _: '3', self.messages.append), organized=True)
        wizard.enable_configuration_modes()
        wizard.state = dict(fixture(), configuration_mode='manual', console_mode='new', deploy_type='IAAS',
                            az_count=1, sizing_mode='quick', dns_mode='private', transport=['tls'], auth=auth)
        wizard.state['zone']['Name'] = 'kafka.example.internal.'
        return wizard

    def test_resume_after_csr_preserves_history_and_skips_file_inputs(self):
        with use_language('zh-CN'):
            wizard = self.wizard(['sasl', 'mtls'])
            index = wizard.nodes.index('certificate')
            wizard.snapshots = [deepcopy(wizard.state) for _ in range(index)]
            checkpoint = ConfigurationCheckpoint(wizard.directory)
            checkpoint.save(wizard, wizard.state, index)
            wizard.ui.read = lambda _: '2'

            def prepare_csr(script, *args, **kwargs):
                subprocess.run(['/bin/bash', str(script)], capture_output=True, check=True)
                return 'r'

            wizard.ui.preparation = prepare_csr
            wizard.ui.file = Mock(side_effect=KeyboardInterrupt)
            with self.assertRaises(KeyboardInterrupt):
                wizard.run(persist=True, resume=True)
            key = certificates.prepared_private_key_path(wizard.directory, 'kafka.example.internal')
            csr = key.with_suffix('.csr')
            original = (key.read_bytes(), csr.read_bytes())
            resumed = AWSWizard(wizard.directory, UI(lambda _: '3', self.messages.append), resume=True)
            resumed.enable_configuration_modes()
            resumed.ui.file = Mock(side_effect=AssertionError('unexpected file prompt'))
            resumed.schema = Mock(side_effect=KeyboardInterrupt)
            with self.assertRaises(KeyboardInterrupt):
                resumed.run(persist=True, resume=True)
            resumed.schema.assert_called_once()
            resumed.ui.file.assert_not_called()
            self.assertTrue(original == (key.read_bytes(), csr.read_bytes()))
            self.assertEqual(resumed.state['auth'], ['sasl', 'mtls'])
            self.assertEqual(resumed.snapshots[:index], wizard.snapshots)
            self.assertIn('由向导自动生成测试证书', '\n'.join(self.messages))
            path = Path(resumed.state['certificate_path']).parent
            identity = json.loads((path / 'SSL.json').read_text())
            self.assertNotIn(identity['key'], checkpoint.path.read_text())
            self.assertNotIn(identity['key'], '\n'.join(self.messages))
            other = AWSWizard(wizard.directory, UI(), resume=True)
            other.enable_configuration_modes()
            _, position = checkpoint.restore(other)
            self.assertEqual(other.nodes[position], 'schema')
            self.assertTrue(certificates.using_test_tls(other.state))
            for changes in ({'auth': ['mtls']}, {'zone': {'Name': 'other.internal.'}}, {'auth': ['sasl']}):
                self.assertFalse(certificates.using_test_tls(dict(other.state, **changes)))

    def test_real_client_and_server_auth_only_on_correct_domain(self):
        w = self.wizard(['mtls'])
        w.certificate()
        self.assertFalse(w.node_enabled('private_key'))
        self.assertFalse(w.node_enabled('client_ca'))
        folder = Path(w.state['certificate_path']).parent
        self.assertNotIn(self.out, folder.parents)
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual({p.name for p in folder.iterdir()}, {'SSL.json', 'server.key', 'server.pem', 'ca.pem'})
        for p in folder.iterdir():
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        identity = json.loads((folder / 'SSL.json').read_text())
        self.assertTrue(identity['key'] != w.state['tls_material']['privateKey'])
        self.assertTrue(certificates.using_test_tls(w.state))
        self.assertEqual(identity['ca'], request(w.state)['features']['security']['certificateAuthority'])
        handshake(folder, identity, 'broker.kafka.example.internal')
        with self.assertRaises(ssl.SSLCertVerificationError):
            handshake(folder, identity, 'broker.other.internal')
        with self.assertRaises(SetupError):
            certificates.local_test_tls(w.directory, 'kafka.example.internal', client_id=w.state['test_mtls']['id'])
        w.ui.read = lambda _: '1'
        w.ui.file = lambda *a: (folder / 'server.pem', (folder / 'server.pem').read_text())
        w.certificate()
        self.assertNotIn('test_mtls', w.state)
        self.assertTrue(w.node_enabled('private_key'))
        self.assertTrue(w.node_enabled('client_ca'))

    def test_delivery_and_independent_runner_use_distinct_material(self):
        w = self.wizard(['sasl', 'mtls'])
        w.certificate()
        folder = Path(w.state['certificate_path']).parent
        identity = json.loads((folder / 'SSL.json').read_text())
        with patch.object(verification_client, 'IDENTITIES', folder), patch.object(verification_client, 'Kafka', side_effect=lambda cfg: cfg):
            cfg = verification_client.connect('SSL', 'broker.kafka.example.internal:9122')
            self.assertTrue(cfg['ssl.key.pem'] == identity['key'])
            self.assertTrue(cfg['enable.ssl.certificate.verification'])
            self.assertEqual(cfg['ssl.endpoint.identification.algorithm'], 'https')
            with self.assertRaises(verification_client.MissingIdentity):
                verification_client.connect('SASL_SSL', 'broker.kafka.example.internal:9112')

        def configured(wizard, version):
            for key in ('transport', 'auth', 'tls_material', 'test_mtls', 'test_tls_binding', 'local_test_tls'):
                wizard.state[key] = w.state[key]
            wizard.state['listeners'] = listeners(['tls'], w.state['auth'])
            return prepare(wizard, version)

        for mode in ('new', 'existing'):
            out = self.base / mode
            with patch('native_terraform_delivery.prepare', side_effect=configured):
                result, text = journey(out, 'IAAS', mode)
            self.assertEqual(result, 0)
            root = out / 'terraform'
            info = load(root)
            self.assertEqual(info['listeners'], ['SASL_SSL', 'SSL'])
            self.assertIn(str(folder / 'SSL.json'), identity_hint(root, info))
            self.assertNotIn(identity['key'], text)
            security = json.loads((out / 'state/cluster/cluster-request.json').read_text())['features']['security']
            self.assertTrue(security['privateKey'] == w.state['tls_material']['privateKey'])
            self.assertEqual(security['certificateAuthority'], identity['ca'])
            self.assertEqual(security['certificateChain'], (folder / 'server.pem').read_text())
            if mode == 'existing':
                inputs = json.loads((out / 'state/records/kafka.inputs.json').read_text())
                self.assertTrue(inputs['prepared_features']['security']['private_key'] == security['privateKey'])
            for path in out.rglob('*'):
                if mode == 'new' and path == out / 'secrets/verification/SSL.json':
                    self.assertTrue(json.loads(path.read_bytes()) == identity)
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                elif path.is_file():
                    self.assertFalse(identity['key'].splitlines()[1].encode() in path.read_bytes(), path.name)
        (folder / 'SSL.json').chmod(0o644)
        self.assertNotIn(str(folder), identity_hint(root, info))
