"""Local Kafka checks over pinned SSH or the original EKS API."""
from contextlib import ExitStack
from hashlib import sha256
import ipaddress
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import tempfile

from i18n import tr
from native_terraform_lifecycle import _private_regular, _json
from verification_client import MissingIdentity, settings, verify
from verification_runners import POD, MANAGED_ACCESS, require
from verification_wire import BrokerCheck, Channel


def ssh_route(root):
    from native_terraform_bundle import _status
    from native_terraform_ec2_bootstrap import BOOTSTRAP, LAUNCH, _read_private, bootstrap_status
    from native_terraform_ec2_console import key_path
    from console import CONSOLE_KNOWN_HOSTS
    stage = root / 'console'
    hosts = root.parent / 'state/console' / CONSOLE_KNOWN_HOSTS
    require(_status(stage) == 'installed' and bootstrap_status(stage) == 'completed')
    require(_read_private(stage / BOOTSTRAP).get('host_sha256') == sha256(hosts.read_bytes()).hexdigest())
    address = ipaddress.IPv4Address(_read_private(stage / LAUNCH)['PublicIp'])
    require(address.is_global and not address.is_multicast)
    require(hosts.resolve() == hosts and re.fullmatch(
        re.escape(str(address)) + r' ssh-ed25519 [A-Za-z0-9+/=]+\n', hosts.read_text()))
    key = key_path(stage)
    _private_regular(key)
    require(not any(c in str(hosts) for c in ('%', '$', '"', '\\', '\n', '\r')))
    return ['ssh', '-F', '/dev/null', '-T', '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes',
            '-o', 'IdentityAgent=none', '-o', 'ConnectTimeout=8', '-o', 'StrictHostKeyChecking=yes',
            '-o', 'VerifyHostKeyDNS=no', '-o', 'GlobalKnownHostsFile=/dev/null',
            '-o', 'UpdateHostKeys=no', '-o', 'HostKeyAlgorithms=ssh-ed25519',
            '-o', f'UserKnownHostsFile="{hosts}"', '-i', str(key), 'ec2-user@' + str(address)]


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)


def tls_context(identity):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_verify_locations(cadata=identity['ca'])
    if 'certificate' in identity:
        # SSLContext needs file paths. Unlink the private temporary copy before dialing.
        with tempfile.TemporaryDirectory() as folder:
            for key in ('certificate', 'key'):
                path = Path(folder) / key
                with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w') as stream:
                    stream.write(identity[key])
            context.load_cert_chain(Path(folder) / 'certificate', Path(folder) / 'key', password=b'')
    return context


def connections(stack, route, servers, identity):
    context = tls_context(identity)
    channels = {}
    bootstrap = servers.split(',')[0]
    host, port = bootstrap.split(':')
    zone = host.partition('.')[2].lower()
    require('.' in zone and not zone.endswith('.') and not zone[-1].isdigit())

    def dial(endpoint, left):
        if endpoint in channels:
            return channels[endpoint]
        name, number = endpoint.split(':')
        require(number == port and name.partition('.')[2].lower() == zone
                and len(name) <= 253 and all(re.fullmatch('[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', part)
                                             for part in name.split('.')))
        # No listening port, local resolution, SOCKS proxy, remote command or
        # change to hosts. Only the broker hostname goes to the pinned peer.
        client, peer = socket.socketpair()
        stack.callback(client.close)
        with peer:
            process = subprocess.Popen([*route[:-1], '-W', endpoint, route[-1]],
                                       stdin=peer, stdout=peer, stderr=subprocess.DEVNULL)
            stack.callback(stop, process)
        client.settimeout(left())
        stream = stack.enter_context(context.wrap_socket(client, server_hostname=name))
        channel = Channel(stream)
        if 'mechanism' in identity:
            channel.authenticate(identity, left)
        channels[endpoint] = channel
        return channel

    return dial


def generated(root, reference):
    from certificates import test_client_directory
    folder = test_client_directory(root.parent, reference['id'])
    meta = folder.lstat()
    require(folder.resolve() == folder and folder.is_dir() and meta.st_uid == os.getuid()
            and not meta.st_mode & 0o077)
    path = folder / 'SSL.json'
    require(_private_regular(path).st_size <= 1024 * 1024)
    raw = path.read_bytes()
    require(sha256(raw).hexdigest() == reference['sha256'])
    result = _json(raw)
    settings('SSL', '', result)
    return result


def identity_for(ui, root, info, protocol, ca):
    if protocol == 'SSL' and info.get('test_mtls'):
        return generated(root, info['test_mtls'])
    if not ca:
        file = ui.prompt(tr('Trusted Kafka server CA bundle (PEM path, blank to leave unverified)'), remember=False)
        if not file:
            raise MissingIdentity()
        ca = Path(file).expanduser().read_text()
    if protocol == 'SSL':
        file = ui.prompt(tr('Authorized mTLS client certificate (PEM path, blank to leave unverified)'), remember=False)
        if not file:
            raise MissingIdentity()
        key = Path(ui.prompt(tr('Matching client private key path'), remember=False)).expanduser()
        require(_private_regular(key).st_size <= 1024 * 1024)
        return dict(ca=ca, certificate=Path(file).expanduser().read_text(), key=key.read_text())
    user = ui.prompt(tr('Kafka SASL test username (blank to leave SASL unverified)'), remember=False)
    if user and user.strip().casefold() == 'admin':
        ui.explain(tr('Use a dedicated Kafka test user. The admin account cannot be used.'))
        raise MissingIdentity()
    if not user:
        raise MissingIdentity()
    methods = ['SCRAM-SHA-512', 'SCRAM-SHA-256', 'PLAIN']
    mechanism = ui.choose(tr('SASL mechanism for this Kafka user'), lambda: methods, str, str,
                          current=None, refresh=False, require_selection=True)
    return dict(ca=ca, mechanism=mechanism, username=user, password=ui.secret(tr('Kafka SASL test password')))


class LocalClient:
    def __init__(self, info, path, ui):
        self.info, self.root, self.ui = info, path.parents[1], ui
        self.identities = {}

    def start(self, journal):
        if journal.data['config'] == POD:
            from verification_eks import PodRoute
            try:
                self.route = PodRoute(self.root, self.info, journal.data['target'])
            except Exception:
                self.ui.explain(tr('Cannot bind Kafka to its Ready Pods. Check the saved EKS context, Pod forwarding, Service ports and private DNS records. No test access was created.'))
                raise
            return
        if not shutil.which('ssh'):
            self.ui.explain(tr('Install OpenSSH locally and retry verification. No Kafka request was sent.'))
            raise ValueError('ssh')
        self.route = ssh_route(self.root)

    def submit(self, journal, cleanup):
        from verification import safe_row
        from native_terraform_ec2_bootstrap import KAFKA_VARS
        from native_terraform_lifecycle import _read_journal, CONTROL, _digest
        target = journal.data['target']
        protocols = list(cleanup or target['endpoints'])
        try:
            pod = journal.data['config'] == POD
            source = self.root.parent / 'state/records' / ('kafka.inputs.json' if pod else KAFKA_VARS)
            record = _read_journal(self.root / 'kafka' / CONTROL)
            require(_digest(source, private=True) == record['variables_sha256'])
            security = _json(source.read_bytes())['prepared_features']['security']
            ca = security.get('certificate_authority')
            from contextlib import nullcontext
            from verification_access import session
            temporary = journal.data['config'] in MANAGED_ACCESS
            with session(self.root, self.info, journal) if temporary else nullcontext() as access:
                for protocol in protocols:
                    if protocol in self.identities:
                        continue
                    try:
                        if temporary:
                            identity = (generated(self.root, self.info['test_mtls']) if protocol == 'SSL'
                                        else dict(ca=ca) if protocol == 'SASL_SSL' else {})
                            if protocol == 'SASL_SSL' and not ca:
                                raise MissingIdentity()
                            if protocol.endswith('SSL'):
                                tls_context(identity)
                            identity = access.prepare(protocol, identity)
                        else:
                            identity = identity_for(self.ui, self.root, self.info, protocol, ca)
                        settings(protocol, '', identity)
                        self.identities[protocol] = identity
                    except Exception:
                        # Never log a credential, raw HTTP error or client exception.
                        self.ui.explain(tr('{0} needs an approved Kafka test identity. Other listeners will still be checked.', protocol))

            for protocol in protocols:
                servers = target['endpoints'][protocol]
                self.ui.explain(tr('{0} · Checking Kafka through the EKS API and broker Pods.', protocol) if pod else
                                tr('{0} · Checking Kafka through the verified Console SSH connection.', protocol))
                owned = cleanup.get(protocol) if cleanup else None
                probe = None

                def update(row):
                    row = dict(row)
                    if owned:
                        row['topic_id'] = owned
                    if probe and probe.denied and not owned:
                        row['cleanup'] = 'not_needed'
                        self.ui.explain(tr('{0} · Kafka denied topic creation. Check the test identity and its topic permissions.', protocol))
                    safe_row(row)
                    rows = dict(journal.data['listeners'])
                    if cleanup:
                        rows[protocol] = dict(rows[protocol], cleanup=row['cleanup'])
                    else:
                        rows[protocol] = row
                    journal.update(listeners=rows, pending=[])

                def created(topic_id):
                    nonlocal owned
                    if temporary and topic_id is not None:
                        access.receipt('topic-' + protocol, topic_id, create=True)
                    owned = topic_id
                    update(dict(phase='create', count=0, status='failed', cleanup='incomplete'))

                with ExitStack() as stack:
                    def factory(method, addresses):
                        nonlocal probe
                        if method not in self.identities:
                            raise MissingIdentity()
                        dial = (self.route.connections(stack, method, self.identities[method]) if pod else
                                connections(stack, self.route, addresses, self.identities[method]))
                        probe = BrokerCheck(addresses, target['cluster_id'], dial, created, owned)
                        return probe

                    verify(dict(target, endpoints={protocol: servers}), factory,
                           cleanup={protocol: owned} if cleanup else None,
                           emit=lambda rows: update(rows[protocol]))
        finally:
            # All sockets and children are scoped to this process. No remote
            # submission remains in flight when a synchronous run returns.
            journal.update(pending=[])

    def cleanup(self, journal):
        self.identities.clear()
        if journal.data['config'] in MANAGED_ACCESS and journal.data.get('access'):
            from verification_access import session
            with session(self.root, self.info, journal) as access:
                access.cleanup()
