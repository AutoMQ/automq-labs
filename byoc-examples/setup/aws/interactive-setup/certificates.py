"""Local PEM validation and user-run certificate preparation."""
from functools import lru_cache
import json
import os
from hashlib import sha256
import re
import shlex
import shutil
import subprocess
import ssl
import stat
import sys
import time
import tempfile
from pathlib import Path
from i18n import tr
from core import SetupError, write_private


@lru_cache(maxsize=1)
def openssl_binary():
    candidates = [shutil.which('openssl')]
    if sys.platform == 'darwin':
        candidates.extend(('/opt/homebrew/opt/openssl@3/bin/openssl', '/usr/local/opt/openssl@3/bin/openssl'))
    for binary in candidates:
        if not binary or not Path(binary).is_file():
            continue
        try:
            result = subprocess.run([binary, 'version'], text=True, capture_output=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            continue
        version = re.match(r'OpenSSL (\d+)\.(\d+)\.(\d+)', result.stdout)
        if result.returncode == 0 and version and tuple(map(int, version.groups())) >= (1, 1, 1):
            return binary
    raise SetupError(tr('Certificate preparation and validation require OpenSSL 1.1.1 or later. Add it to PATH and retry. On macOS, install OpenSSL 3 with brew install openssl@3.'))


def supports_wildcard_zone(domain):
    name = domain.rstrip('.')
    labels = name.split('.')
    return len(name) <= 251 and len(labels) >= 2 and all(
        re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?', label) for label in labels)


def openssl(args, content, *, failure):
    try:
        result = subprocess.run([openssl_binary(), *args], input=content, text=True, capture_output=True, timeout=20)
    except OSError:
        raise SetupError(tr('This machine could not start OpenSSL. Verify that a supported OpenSSL binary is installed and executable, then try the file again.')) from None
    except subprocess.TimeoutExpired:
        raise SetupError(tr('OpenSSL did not finish checking the file within 20 seconds. Verify that the path points to a readable local PEM file, then try again.')) from None
    if result.returncode:
        raise SetupError(failure)
    return result.stdout


def certificate_info(pem, domain=None, ca=False):
    if re.search(r'-----BEGIN (?:NEW )?CERTIFICATE REQUEST-----', pem):
        raise SetupError(tr('This file is a certificate signing request (CSR). Submit it to your CA and enter the path to the issued PEM certificate chain.'))
    pem_error = tr('Enter a PEM CA bundle containing issued CA certificates.') if ca else tr(
        'Enter the issued server certificate in PEM format, followed by any intermediate certificates.')
    dates = openssl(['x509', '-noout', '-startdate', '-enddate'], pem, failure=pem_error).splitlines()
    try:
        start, end = (ssl.cert_time_to_seconds(line.partition('=')[2]) for line in dates)
    except ValueError:
        raise SetupError(pem_error) from None
    now = time.time()
    if start > now:
        raise SetupError(tr('The first certificate is not valid yet. Verify this machine’s clock and select a currently valid PEM file.'))
    if end <= now:
        raise SetupError(tr('The first certificate has expired. Request a renewed certificate and select the current PEM file.'))
    if domain:
        if not supports_wildcard_zone(domain):
            raise SetupError(tr('For TLS, choose a private DNS zone with at least two labels, such as kafka.example.internal.'))
        names = openssl(['x509','-noout','-ext','subjectAltName'], pem, failure=pem_error)
        domain = domain.rstrip('.').lower()
        if '*.' + domain not in re.findall(r'dns:([^,\s]+)', names.lower()):
            raise SetupError(tr('The server certificate does not cover the generated broker names. Ask your CA for a PEM certificate with DNS SAN *.{0}, then select the new chain.', domain))
    if ca:
        info = openssl(['x509','-noout','-ext','basicConstraints'], pem, failure=pem_error)
        if 'CA:TRUE' not in info:
            raise SetupError(tr('The first certificate in this bundle is not a CA certificate. Select the issuing CA’s PEM certificate, which must have basicConstraints CA:TRUE.'))


def validate_key(cert, key):
    public = openssl(['x509', '-pubkey', '-noout'], cert,
                     failure=tr('The server certificate could not be read. Go back to Server certificate and select the issued PEM chain.'))
    key_public = openssl(['pkey', '-pubout', '-passin', 'pass:'], key,
                         failure=tr('The wizard could not read this as an unencrypted PEM private key. Select the key used to generate the server certificate’s CSR. Keep the key file private.'))
    if public.strip() != key_public.strip():
        raise SetupError(tr('The private key does not match the server certificate. Select the key used to generate its CSR, or go back to Server certificate to use the matching chain.'))


def validate_console_certificate(chain, key, host):
    certificate_info(chain)
    failure = tr('The Console certificate does not cover {0}. Select a PEM certificate chain for this hostname.', host)
    checked = openssl(['x509', '-noout', '-checkhost', host], chain, failure=failure)
    if checked.strip() != f'Hostname {host} does match certificate':
        raise SetupError(failure)
    validate_key(chain, key)


def verify_server_chain(chain, trust, domain):
    """Validate the private-zone certificate as CMP does, 30 days ahead."""
    certificate_info(chain, domain)
    certificate_info(trust, ca=True)
    entries = re.findall(r'-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----', chain, re.S)
    if not entries:
        raise SetupError(tr('Go back to Server certificate and select the issued PEM chain.'))
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp)
        leaf, intermediates, authorities = (directory / name for name in ('server.pem', 'intermediate.pem', 'ca.pem'))
        leaf.write_text(entries[0] + '\n')
        authorities.write_text(trust)
        args = ['verify', '-trusted', str(authorities), '-partial_chain', '-purpose', 'sslserver',
                '-verify_hostname', 'broker.' + domain.rstrip('.'), '-attime', str(int(time.time()) + 30 * 86400)]
        if len(entries) > 1:
            intermediates.write_text('\n'.join(entries[1:]) + '\n')
            args += ['-untrusted', str(intermediates)]
        openssl([*args, str(leaf)], '', failure=tr(
            'This CA bundle could not verify the server certificate chain for {0} through the next 30 days. Include the issuing CA and any required intermediates. Renew certificates that expire within that period, then select the corrected files.',
            domain.rstrip('.')))


def prepared_private_key_path(directory, domain):
    directory = Path(directory).resolve()
    return directory.with_name(directory.name + '-tls') / domain.rstrip('.') / 'server.key'


LOCAL_TEST_CA_FILE = 'kafka-test-ca.pem'


def test_client_directory(directory, client_id):
    from deployment_layout import bundle_root
    if not re.fullmatch('[a-f0-9]{32}', client_id):
        raise ValueError('test client id')
    # A sibling of the export, never transferred as part of the deployment.
    return bundle_root(Path(directory).resolve()).parent / ('.automq-test-mtls-' + client_id)


def _issue_test_client(workspace, bundle, ca, ca_key, client_id, failure):
    key, csr, leaf, ext = (workspace / name for name in ('client.key', 'client.csr', 'client.pem', 'client.ext'))
    openssl(['req', '-new', '-newkey', 'rsa:3072', '-nodes',
             '-subj', '/CN=automq-test-' + client_id, '-keyout', str(key), '-out', str(csr)], '', failure=failure)
    ext.write_text('basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n'
                   'extendedKeyUsage=clientAuth\n')
    openssl(['x509', '-req', '-in', str(csr), '-CA', str(ca), '-CAkey', str(ca_key),
             '-CAserial', str(workspace / 'serial'), '-days', '90', '-sha256',
             '-extfile', str(ext), '-out', str(leaf)], '', failure=failure)
    openssl(['verify', '-trusted', str(ca), '-purpose', 'sslclient',
             '-attime', str(int(time.time()) + 30 * 86400), str(leaf)], '', failure=failure)
    identity = dict(certificate=leaf.read_text(), key=key.read_text(), ca=ca.read_text())
    validate_key(identity['certificate'], identity['key'])
    with os.fdopen(os.open(bundle / 'SSL.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as out:
        json.dump(identity, out)


def test_binding(state):
    """Bind generated material to the original selection, including on resume."""
    material = state.get('tls_material', {})
    payload = [state.get('zone', {}).get('Name', '').rstrip('.'), sorted(state.get('auth', [])),
               sorted(state.get('transport', [])), state.get('dns_mode'), state.get('test_mtls'), material]
    return sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def using_test_tls(state):
    if not state.get('local_test_tls'):
        return False
    mutual = 'mtls' in state.get('auth', [])
    if mutual != bool(state.get('test_mtls')):
        return False
    if not mutual and 'test_tls_binding' not in state:
        return True  # Earlier certificates covered server-only TLS.
    return state.get('test_tls_binding') == test_binding(state)


def local_test_tls(directory, domain, *, client_id=None):
    """Create a temporary signing CA. Persist only public trust and leaf identities."""
    domain = domain.rstrip('.')
    if not supports_wildcard_zone(domain):
        raise SetupError(tr('For TLS, choose a private DNS zone with at least two labels, such as kafka.example.internal.'))
    directory = Path(directory).resolve()
    parent = directory.with_name(directory.name + '-test-tls')
    target = parent / domain
    if client_id:
        target = test_client_directory(directory, client_id)
        parent = target.parent
    failure = tr('Could not prepare the local test certificates. Check OpenSSL and the local output directory, then retry.')
    unsafe = tr('The local test certificate directory is incomplete, invalid or not private: {0}. Move it aside before retrying, or choose existing certificate files.', target)

    def private_directory(path):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise SetupError(unsafe)

    def material(path):
        private_directory(path)
        result = {}
        for field, name in (('certificateChain', 'server.pem'), ('privateKey', 'server.key'),
                            ('certificateAuthority', 'ca.pem')):
            file = path / name
            fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'r', encoding='utf-8') as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_mode & 0o077 or info.st_size > 1024 * 1024):
                    raise SetupError(unsafe)
                result[field] = stream.read()
        validate_key(result['certificateChain'], result['privateKey'])
        verify_server_chain(result['certificateChain'], result['certificateAuthority'], domain)
        return result

    try:
        if not client_id:
            parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            private_directory(parent)
        if target.exists() or target.is_symlink():
            if client_id:
                raise SetupError(unsafe)
            try:
                return target, material(target)
            except (OSError, UnicodeError, SetupError):
                raise SetupError(unsafe) from None
        with tempfile.TemporaryDirectory(dir=parent) as temp:
            workspace = Path(temp)
            bundle = workspace / 'bundle'
            bundle.mkdir(mode=0o700)
            ca_key, csr, ext = (workspace / name for name in ('ca.key', 'server.csr', 'server.ext'))
            ca, key, leaf = (bundle / name for name in ('ca.pem', 'server.key', 'server.pem'))
            openssl(['req', '-x509', '-newkey', 'rsa:3072', '-nodes', '-days', '90', '-sha256',
                     '-subj', '/CN=AutoMQ local test CA',
                     '-addext', 'basicConstraints=critical,CA:TRUE',
                     '-addext', 'keyUsage=critical,keyCertSign,cRLSign',
                     '-keyout', str(ca_key), '-out', str(ca)], '', failure=failure)
            openssl(['req', '-new', '-newkey', 'rsa:3072', '-nodes',
                     '-subj', '/CN=AutoMQ local test server',
                     '-keyout', str(key), '-out', str(csr)], '', failure=failure)
            ext.write_text('basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n'
                           'extendedKeyUsage=serverAuth\nsubjectAltName=DNS:*.' + domain + '\n')
            openssl(['x509', '-req', '-in', str(csr), '-CA', str(ca), '-CAkey', str(ca_key),
                     '-CAcreateserial', '-CAserial', str(workspace / 'serial'), '-days', '90', '-sha256',
                     '-extfile', str(ext), '-out', str(leaf)], '', failure=failure)
            for file in (ca, key, leaf):
                file.chmod(0o600)
            result = material(bundle)
            if client_id:
                _issue_test_client(workspace, bundle, ca, ca_key, client_id, failure)
            # Reserve the final directory without overwriting an existing one.
            target.mkdir(mode=0o700)
            bundle.rename(target)
        return target, result
    except (OSError, UnicodeError):
        raise SetupError(failure) from None


def preparation(directory, domain):
    domain = domain.rstrip('.')
    if not supports_wildcard_zone(domain):
        raise SetupError(tr('For TLS, choose a private DNS zone with at least two labels, such as kafka.example.internal.'))
    path = directory / 'prepare-certificate.sh'
    run_as_user = shlex.quote(tr('Run this script as the same user who started the guide, without sudo.'))
    incomplete = shlex.quote(tr('The certificate directory already exists but its key or CSR is unreadable or missing. Move the directory aside before retrying.'))
    next_step = shlex.quote(tr('Send only server.csr to your CA. Keep server.key local. After signing, return to the guide with the issued PEM chain and server.key.'))
    write_private(path, f'''#!/usr/bin/env bash
set -euo pipefail
umask 077
if [[ ! -O "$0" ]]; then
  printf '%s\\n' {run_as_user} >&2
  exit 1
fi
script_dir="$(cd -- "$(dirname -- "$0")" && pwd -P)"
tls_dir="${{script_dir}}-tls/{domain}"
if [[ ! -e "$tls_dir" ]]; then
  mkdir -p -- "$(dirname -- "$tls_dir")"
  mkdir -m 700 -- "$tls_dir"
  {shlex.quote(openssl_binary())} req -new -newkey rsa:3072 -nodes \\
    -keyout "$tls_dir/server.key" -out "$tls_dir/server.csr" \\
    -subj {shlex.quote('/CN=*.' + domain)} -addext {shlex.quote('subjectAltName=DNS:*.' + domain)}
elif [[ ! -r "$tls_dir/server.key" || ! -r "$tls_dir/server.csr" ]]; then
  printf '%s\\n' {incomplete} >&2
  exit 1
fi
printf '%s\\n' "$tls_dir/server.csr" "$tls_dir/server.key" {next_step}
''')
    return path
