"""Authenticated, single-target diagnostics. No deploy, key generation or rule edits."""
import ipaddress
import re
import subprocess

from configuration_checkpoint import locked
from core import SetupError
from i18n import tr


class ConsoleSSHError(SetupError):
    """Only fixed diagnostic messages may reach the terminal."""


def classify(stderr, *, timed_out=False):
    data = (stderr or b'')[:65536].lower()
    if any(s in data for s in (b'host key verification failed', b'host identification has changed',
                               b'no matching host key', b'host key is known for')):
        return 'host'
    if any(s in data for s in (b'permission denied (publickey', b'load key ', b'no more authentication methods')):
        return 'identity'
    if b'address already in use' in data or b'cannot listen to port' in data:
        return 'port'
    if b'connection refused' in data:
        return 'refused'
    if b'connection closed' in data or b'connection reset' in data:
        if b'kex_exchange_identification:' in data and b'remote protocol version' not in data:
            return 'banner'
        return 'closed'
    if timed_out or b'timed out' in data:
        return 'timeout'
    if b'no route to host' in data or b'network is unreachable' in data:
        return 'route'
    return 'unknown'


def problem(reason):
    if reason == 'host':
        return ConsoleSSHError(tr('Console SSH host verification failed.'),
            recovery=(tr('Verify the original instance and its published host key. Keep the saved key and strict host checking.'),))
    if reason == 'identity':
        return ConsoleSSHError(tr('SSH could not authenticate with the Console key.'),
            recovery=(tr('Check the original deployment key and its file permissions. Do not generate a replacement.'),))
    if reason == 'port':
        return ConsoleSSHError(tr('The local Console tunnel port is in use.'),
            recovery=(tr('Check for another open Console tunnel. Close it before retrying from the original folder.'),))
    if reason == 'missing':
        return ConsoleSSHError(tr('OpenSSH is unavailable. Check that ssh is installed and on PATH.'))
    if reason == 'banner':
        return ConsoleSSHError(tr('The connection closed before SSH received the server version. Host verification and sign-in did not start.'),
            recovery=(tr('Use the network or VPN that worked during deployment. Check that the SSH source is allowed on TCP port 22. An HTTPS address check alone cannot confirm the SSH source.'),))
    messages = {
        'closed': tr('The SSH connection closed before the Console tunnel was ready.'),
        'refused': tr('The SSH connection to Console was refused.'),
        'timeout': tr('The SSH connection to Console timed out.'),
        'route': tr('This computer has no route to the Console SSH address.'),
    }
    return ConsoleSSHError(messages.get(reason, tr('The Console SSH connection could not be verified. Check the original .console-known-hosts file and SSH key.')),
        recovery=(tr('Check the instance, TCP port 22 and the approved SSH source. HTTPS and SSH can use different network paths.'),
                  tr('Retry the connection check from the original network. Keep the deployment folder and access rules unchanged.')))


def probe(route):
    # Use the exact same pinned identity and host as the verification client.
    # Do not run an installer or copy settings to the instance.
    try:
        result = subprocess.run([route[0], '-v', *route[1:], 'true'], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=16)
    except FileNotFoundError:
        raise problem('missing') from None
    except subprocess.TimeoutExpired as error:
        raise problem(classify(error.stderr, timed_out=True)) from None
    except OSError:
        raise problem('unknown') from None
    if result.returncode:
        raise problem(classify(result.stderr))


def explain_removal_failure(ui, error, *, kafka_removed=None):
    """Only report completed stages known to the caller, never raw SSH logs."""
    ui.show_error(tr('Console SSH check failed'), error, expand=False)
    if kafka_removed is False:
        ui.explain(tr('Kafka removal did not start. Keep Console and the deployment folder. Restore SSH access and retry the same uninstall command.'))
    elif kafka_removed is True:
        ui.explain(tr('Terraform recorded Kafka removal. Console could not confirm the result. Keep Console and its network access until the check succeeds.'))
    else:
        ui.explain(tr('No further stage started. Check the original stage records before continuing.'))


def check(ui, source):
    from native_terraform_bundle import _status
    from native_terraform_delivery import folder, load
    from native_terraform_ec2_bootstrap import LAUNCH, _read_private
    from native_terraform_lifecycle import KafkaCreateUnconfirmed, NativeError, _json
    from verification_local import ssh_route
    from verification_runners import account, aws, read, require

    phase = 'folder'
    try:
        root = folder(source)
        with locked(root.parent), locked(root):
            info = load(root)
            require(info['platform'] == 'ec2' and info['mode'] == 'new_console'
                    and info.get('runtime_delivery') == 'ssh-stdin-v1')
            route = ssh_route(root)
            launch = _read_private(root / 'console' / LAUNCH)
            instance = launch['InstanceId']
            require(re.fullmatch('i-[0-9a-f]{8,17}', instance))
            config = _json((root / 'console/ordinary.auto.tfvars.json').read_bytes())['ordinary']
            require(config['access_mode'] in ('public-ssh', 'public-http') and config['generated_group'] is True
                    and config['account'] == info['account'] and config['region'] == info['region'])
            approved = ipaddress.IPv4Network(config['group_plan']['source'])
            require(approved.prefixlen == 32)
            try:
                stage = _status(root / 'kafka')
            except KafkaCreateUnconfirmed:
                stage = 'uncertain'
            ui.section(tr('Check Console SSH access'))
            ui.explain(tr('Console installation is recorded. This check does not deploy Kafka or change access.'))
            if stage == 'uncertain':
                ui.explain(tr('Kafka creation is unconfirmed. Reconcile the original request in Console before submitting anything.'))
            phase = 'target'
            account(info, read)
            reservation, = read(aws(info['region'], 'ec2', 'describe-instances',
                                    '--instance-ids', instance), 15)['Reservations']
            target, = reservation['Instances']
            require(target['InstanceId'] == instance and target['State']['Name'] == 'running'
                    and target['PublicIpAddress'] == launch['PublicIp'] and target['KeyName'] == config['key_name']
                    and target['VpcId'] == config['vpc'] and target['SubnetId'] == config['subnet'])
            require(route == ssh_route(root))
            try:
                probe(route)
            except ConsoleSSHError as error:
                ui.show_error(tr('Console SSH check failed'), error)
                return 1
            ui.explain(tr('SSH verified the original Console host and authenticated successfully. This does not confirm Kafka readiness.'))
            return 0
    except (SetupError, NativeError, KeyError, TypeError, ValueError, IndexError, AttributeError, OSError, subprocess.SubprocessError):
        ui.explain(tr('Could not verify the AWS account or running Console instance. Check your session, Region and read access. SSH was not attempted.')
                   if phase == 'target' else
                   tr('Check the original EC2 deployment folder, installation records and SSH keys. Close any other wizard using this folder. SSH was not attempted.'))
        return 1
