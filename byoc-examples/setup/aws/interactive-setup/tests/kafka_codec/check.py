"""Optional isolated codec check. From interactive-setup, use JDK 17 and run

PYTHONPATH=tests:. python3 tests/kafka_codec/check.py /path/kafka-clients-3.9.1.jar /path/slf4j-api-1.7.36.jar

Uses only supplied local JARs. No broker or network listener.
"""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
from unittest.mock import Mock, patch

from certificates import test_client_directory
from test_native_delivery import unexpected
from test_verification_local import export_tls, inputs, load, main, ready


def check(root, classpath, method):
    folder = test_client_directory(root.parent, load(root)['test_mtls']['id'])
    lock = threading.Lock()
    seen, errors, workers = set(), [], []

    def serve(sock, host, port):
        try:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(folder / 'server.pem', folder / 'server.key')
            context.load_verify_locations(folder / 'ca.pem')
            if port == '9122':
                context.verify_mode = ssl.CERT_REQUIRED

            def sni(conn, name, ctx):
                assert name == host
                seen.add((name, port))

            context.sni_callback = sni
            with context.wrap_socket(sock, server_side=True) as connection:
                if port == '9122':
                    assert connection.getpeercert()

                def read(n):
                    buf = bytearray()
                    while len(buf) < n:
                        data = connection.recv(n - len(buf))
                        if not data:
                            raise EOFError()
                        buf.extend(data)
                    return buf

                while True:
                    try:
                        header = read(4)
                    except (EOFError, BrokenPipeError):
                        break
                    data = read(struct.unpack('>i', header)[0])
                    with lock:
                        codec.stdin.write(struct.pack('>i', int(port)) + header + data)
                        codec.stdin.flush()
                        header = codec.stdout.read(4)
                        connection.sendall(header + codec.stdout.read(struct.unpack('>i', header)[0]))
        except Exception as exc:
            errors.append(exc)

    class Tunnel:
        def __init__(self, args, stdin, stdout, **kwargs):
            assert stdin is stdout and args[-3] == '-W'
            thread = threading.Thread(target=serve, args=(stdin.dup(), *args[-2].split(':')), daemon=True)
            workers.append(thread)
            thread.start()

        def poll(self):
            return 0

    def resolve(*args):
        return dict(ready(*args), cluster_id='fixture-ID')

    ui = Mock()
    ui.confirm_dialog.return_value = True
    ui.prompt.return_value = 'test'
    ui.choose.side_effect = lambda title, fetch, *args, **kwargs: next(m for m in fetch() if m == method)
    ui.secret.return_value = 'synthetic'
    with subprocess.Popen(['java', '-cp', classpath, 'Oracle'],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as codec:
        try:
            with ExitStack() as stack:
                for target, mock in [('subprocess.Popen', Tunnel), ('setup.UI', lambda **kw: ui),
                                     ('verification_flow.ready', resolve),
                                     ('verification_local.ssh_route', lambda root: ['ssh', 'fixture']),
                                     ('native_terraform_delivery.bundle_lifecycle', unexpected),
                                     ('socket.create_connection', unexpected)]:
                    stack.enter_context(patch(target, mock))
                assert main(['--verify-from', str(root.parent), '--lang', 'zh-CN']) == 0
            for worker in workers:
                worker.join(timeout=3)
                assert not worker.is_alive()
            assert not errors, errors
            assert seen == {(host + '.trial.internal', port) for port in ('9112', '9122')
                            for host in ('bootstrap', 'broker1', 'broker2', 'broker3')}
        finally:
            codec.stdin.close()
        assert codec.wait(timeout=5) == 0
    print(method, 'and mTLS passed, SNI:', sorted(seen))


if __name__ == '__main__':
    if not __debug__ or len(sys.argv) != 3:
        sys.exit(__doc__)
    jars = [str(Path(p).resolve(strict=True)) for p in sys.argv[1:]]
    with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
        subprocess.run(['javac', '-proc:none', '-d', home, '-cp', os.pathsep.join(jars),
                        str(Path(__file__).with_name('Oracle.java'))], check=True, timeout=30)
        root = export_tls(Path(home).resolve() / 'case')
        inputs(root)
        for method in ['PLAIN', 'SCRAM-SHA-256', 'SCRAM-SHA-512']:
            check(root, os.pathsep.join([home, *jars]), method)
        for report in (root / 'verification-runs').glob('*/report.json'):
            listeners = json.loads(report.read_bytes())['listeners']
            assert set(listeners) == {'SSL', 'SASL_SSL'}
            assert all(row['status'] == 'passed' and row['count'] == 100 and row['cleanup'] == 'clean'
                       for row in listeners.values())
