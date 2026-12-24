"""Pin the SSH server key via the recorded EC2 instance, never via first contact."""
import base64
import ipaddress
import os
import re
import subprocess

from core import SetupError
from i18n import tr
from readiness_wait import Observation, Policy, State, wait

# Only the public half. Instance console output is returned by the authenticated
# EC2 API. The SSH handshake must independently prove possession of its key.
PUBLISH = """if test -s /etc/ssh/ssh_host_ed25519_key.pub; then
  awk '$1 == "ssh-ed25519" {print "AUTOMQ_CONSOLE_HOST_V1 " $2}' /etc/ssh/ssh_host_ed25519_key.pub > /dev/console
fi
"""


def published_key(response, instance):
    if not isinstance(response, dict) or response.get('InstanceId') != instance:
        raise ValueError('Unexpected instance')
    body = response.get('Output') or ''
    if not isinstance(body, str):
        raise ValueError('Invalid console output')
    if body and re.fullmatch(r'[A-Za-z0-9+/=]+', body.strip()):
        body = base64.b64decode(body.strip(), validate=True).decode('utf-8', 'replace')
    rows = re.findall(r'AUTOMQ_CONSOLE_HOST_V1 ([^\s]+)', body)
    if not rows:
        return None
    if len(set(rows)) != 1:
        raise ValueError('Conflicting keys')
    raw = base64.b64decode(rows[0], validate=True)
    if len(raw) != 51 or not raw.startswith(b'\0\0\0\x0bssh-ed25519\0\0\0\x20'):
        raise ValueError('Malformed key')
    return rows[0]


def pin(ui, directory, launch, info, *, call=None):
    from console import CONSOLE_KNOWN_HOSTS
    from native_terraform_lifecycle import _private_regular
    from verification_runners import aws, read, account
    call = call or read
    host = directory / CONSOLE_KNOWN_HOSTS
    instance = launch['InstanceId']
    public = 'PublicIp' in launch
    address = ipaddress.IPv4Address(launch['PublicIp' if public else 'PrivateIp'])
    if (not re.fullmatch('i-[0-9a-f]+', instance) or address.is_multicast or address.is_loopback
            or address.is_link_local or address.is_unspecified or address.is_reserved
            or (public and not address.is_global)
            or (not public and (info.get('runtime_delivery') != 'admin-stdin-v1' or not address.is_private))):
        raise ValueError('Invalid launch')
    try:
        account(info, call)
        ui.explain(tr('Checking the SSH host key published by EC2 instance {0}. Allow up to five minutes. Ctrl+C stops the wait.', instance))

        def check(budget):
            try:
                result = call(aws(info['region'], 'ec2', 'get-console-output',
                                  '--instance-id', instance, '--latest'), budget.timeout())
            except subprocess.TimeoutExpired:
                return Observation(State.RETRYABLE)
            key = published_key(result, instance)
            return Observation(State.READY, key) if key else Observation(State.PENDING)

        result = wait(check, Policy(300, 5, 12))
        if result.state != State.READY:
            raise ValueError('Host key unavailable')
        expected = f'{address} ssh-ed25519 {result.last.value}\n'
        if not os.path.lexists(host):
            fd = os.open(host, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'w') as stream:
                stream.write(expected)
        _private_regular(host)
        if host.read_text() != expected:
            raise SetupError(tr('The saved Console host key differs from EC2. SSH was stopped. Verify the instance and key with your administrator.'))
        return expected
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        raise SetupError(tr('Could not verify the SSH key for instance {0}. Check ec2:GetConsoleOutput and first boot, then resume from this folder. No SSH connection was attempted.', instance)) from None


def deliver(directory, launch, payload, expected_digest, pinned):
    """Send only the approved file to the cloud-init receiver on the pinned host."""
    from hashlib import sha256
    from console import CONSOLE_KNOWN_HOSTS
    from native_terraform_ec2_console import key_path
    from native_terraform_cloud_init import RECEIVER
    from native_terraform_lifecycle import _private_regular
    hosts = payload.parent / CONSOLE_KNOWN_HOSTS
    _private_regular(hosts)
    _private_regular(payload)
    data = payload.read_bytes()
    if (not 0 < len(data) <= 49152 or sha256(data).hexdigest() != expected_digest
            or hosts.read_text() != pinned or not pinned.startswith(launch['PublicIp'] + ' ssh-ed25519 ')
            or any(c in str(hosts) for c in ('%', '$', '"', '\\', '\n', '\r'))):
        raise SetupError(tr('The approved Console file or host key changed. Restore the original files before resuming.'))
    args = ['ssh', '-F', '/dev/null', '-T', '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes',
            '-o', 'IdentityAgent=none', '-o', 'ConnectTimeout=15', '-o', 'StrictHostKeyChecking=yes',
            '-o', 'VerifyHostKeyDNS=no', '-o', 'GlobalKnownHostsFile=/dev/null', '-o', 'UpdateHostKeys=no', '-o', 'HostKeyAlgorithms=ssh-ed25519',
            '-o', f'UserKnownHostsFile="{hosts}"', '-i', str(key_path(directory)),
            'ec2-user@' + launch['PublicIp'], 'sudo', '-n', RECEIVER]
    try:
        subprocess.run(args, input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       check=True, timeout=45)
    except (OSError, subprocess.SubprocessError):
        raise SetupError(tr('Could not confirm delivery over SSH. Check the instance host key, approved SSH access and first boot. Resume with the same folder. A different file will never replace the original.')) from None
