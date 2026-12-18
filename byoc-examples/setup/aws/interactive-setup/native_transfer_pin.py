"""Authenticate the SCP host key via the existing EC2-pinned SSH channel."""
import base64
import json
import re
import subprocess
from contextlib import contextmanager

from native_terraform_lifecycle import NativeError, _digest, _json, _private_regular

OVERRIDE = 'transfer_override.tf.json'
PIN_ERROR = 'Cannot verify the SSH transfer key. Check the original instance, SSH access and published host key. No settings were sent.'
UNSAFE = 'Console delivery is unresolved. Check the receiver and both Console services on the original instance. Do not resend the file or replace the instance.'
# Only the public key. Never trust a network scan or a key from another host.
PROBE = """set -eu
if test -f /etc/ssh/ssh_host_ecdsa_key.pub; then
  awk '{print $1, $2}' /etc/ssh/ssh_host_ecdsa_key.pub
else
  echo ed25519-only
fi"""
PENDING = """
f=/var/lib/automq-transfer/runtime.env
test -f "$f" && test ! -L "$f" && test -w "$f" && test "$(stat -c '%a:%U:%G:%h:%s' "$f")" = 620:root:ec2-user:1:0 || exit 42
for unit in automq-transfer automq-console; do
  test "$(systemctl show --value -p SubState "$unit.path")" = waiting || exit 42
  test "$(systemctl show --value -p SubState "$unit.service")" = dead || exit 42
  test "$(systemctl show --value -p ExecMainStartTimestampMonotonic "$unit.service")" = 0 || exit 42
done
echo pending
"""


def connection_pin(known, pinned, sock, *, retry):
    """Terraform 1.11's SSH negotiates P256 before Ed25519 even with host_key set."""
    _private_regular(known)
    if (known.read_text() != pinned or any(c in str(known) for c in ('%', '$', '"', '\\', '\n', '\r'))):
        raise NativeError(PIN_ERROR)
    host = pinned.split(' ', 1)[0]
    command = ['ssh', '-F', '/dev/null', '-T', '-o', 'BatchMode=yes', '-o', 'IdentityFile=none', '-o', 'ForwardAgent=no',
               '-o', 'ConnectTimeout=12', '-o', 'StrictHostKeyChecking=yes', '-o', 'VerifyHostKeyDNS=no',
               '-o', 'GlobalKnownHostsFile=/dev/null', '-o', 'UpdateHostKeys=no', '-o', 'HostKeyAlgorithms=ssh-ed25519',
               '-o', f'UserKnownHostsFile="{known}"', 'ec2-user@' + host, PROBE + (PENDING if retry else '')]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=25,
                                env={'SSH_AUTH_SOCK': sock, 'SSH_ASKPASS_REQUIRE': 'never'})
        rows = result.stdout.decode('ascii').splitlines()
        if retry and (result.returncode == 42 or not result.returncode and (not rows or rows.pop() != 'pending')):
            raise NativeError(UNSAFE)
        if result.returncode or len(rows) != 1 or known.read_text() != pinned:
            raise NativeError(PIN_ERROR)
        if rows[0] == 'ed25519-only':
            return None
        prefix = 'ecdsa-sha2-nistp256 '
        if not rows[0].startswith(prefix):
            raise NativeError(PIN_ERROR)
        raw = base64.b64decode(rows[0][len(prefix):], validate=True)
        if (len(raw) != 104 or not raw.startswith(b'\0\0\0\x13ecdsa-sha2-nistp256\0\0\0\x08nistp256\0\0\0A\x04')):
            raise NativeError(PIN_ERROR)
        return prefix + base64.b64encode(raw).decode('ascii')
    except (OSError, ValueError, subprocess.SubprocessError):
        raise NativeError(PIN_ERROR) from None


def overlay(stage, pin):
    if pin is None:
        return None
    if not re.fullmatch('ecdsa-sha2-nistp256 [A-Za-z0-9+/]{139}=', pin):
        raise NativeError(PIN_ERROR)
    resource = _json((stage / 'main.tf.json').read_bytes())['resource']['terraform_data']['delivery']
    connection = dict(resource['connection'], host_key=pin)
    return json.dumps({'resource': {'terraform_data': {'delivery': {'connection': connection}}}},
                      sort_keys=True, indent=2).encode() + b'\n'


@contextmanager
def planning(stage, pin):
    """Only the saved plan retains this connection block. Never edit the pinned main file."""
    from native_terraform_bundle import _write
    data = overlay(stage, pin)
    if data is None:
        yield
        return
    path = stage / OVERRIDE
    _write(path, data.decode())
    try:
        yield
    finally:
        from hashlib import sha256
        if _digest(path, private=True) != sha256(data).hexdigest():
            raise NativeError(PIN_ERROR)
        path.unlink()
