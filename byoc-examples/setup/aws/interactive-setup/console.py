"""Generate the EC2 Console installation and operator handoff commands."""
from deployment_layout import section_directory
from pathlib import Path
from contextlib import contextmanager
from contextvars import ContextVar
import ipaddress
import re
import shlex
import socket
import json
from core import TEMPLATES, aws_command, tags, write_private
from i18n import tr

CONSOLE_SSH_KEY = '.console-ssh-key'
PREPARE_SSH_KEY = 'prepare-console-ssh-key.sh'
PREPARE_CONSOLE_GROUP = 'prepare-console-security-group.sh'
CONSOLE_KNOWN_HOSTS = '.console-known-hosts'
CONSOLE_HTTPS_FILES = ('install-console-https.sh', 'console-https.conf', 'console-https-chain.pem', 'console-https-key.pem')
PUBLIC_EC2_MODES = ('public-ssh', 'public-https', 'public-http')
CONSOLE_EC2_INSTANCE_TYPE = 't3.large'

# A native EC2 bundle claims the original review before planning. These legacy
# helpers must not create another Console from the same reviewed directory.
LEGACY_NATIVE_GUARD = """if [[ -e .automq-native-ec2-claim.json || -L .automq-native-ec2-claim.json || -e ../records/.automq-native-ec2-claim.json || -L ../records/.automq-native-ec2-claim.json ]]; then
  echo "This review belongs to a native Terraform bundle. Use the native bundle lifecycle instead." >&2
  exit 1
fi"""


def console_launch_query(public=False):
    address = ',PublicIp:PublicIpAddress' if public else ''
    return ("Reservations[0].Instances[0].{InstanceId:InstanceId,PrivateIp:PrivateIpAddress,"
            "DataVolumeId:BlockDeviceMappings[?DeviceName=='/dev/sdf'].Ebs.VolumeId | [0]" + address + '}')


def write_console_group_preparation(directory, region, account, group, deployment):
    name = group['GroupName']
    spec = [{'ResourceType': 'security-group', 'Tags': [{'Key': 'Name', 'Value': name}]
             + tags(deployment, 'console-sg')}]
    public = any(group.get(flag) for flag in ('PublicSSH', 'PublicHTTPS', 'PublicHTTP'))
    ports = [22]
    if group.get('PublicHTTPS'):
        ports.append(443)
    elif group.get('PublicHTTP') or not public:
        ports.append(8080)
    arguments = shlex.join([region, account, group['VpcId'], name, group['SourceCidr'], str(int(public)),
                            json.dumps(spec), *(str(port) for port in ports)])
    script = '''#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
python3 - ARGUMENTS <<'PY'
import ipaddress
import json
import re
import subprocess
import sys
import time

READINESS_WAIT_SOURCE

region, account, vpc, name, cidr, public, tag_spec, *port_values = sys.argv[1:]
ports = set(map(int, port_values))


def aws(service, action, *args, timeout=None):
    kwargs = {'timeout': timeout} if timeout is not None else {}
    result = subprocess.run(['aws', service, action, '--region', region, '--no-cli-pager',
                             '--output', 'json', *args], capture_output=True, text=True, check=True, **kwargs)
    return json.loads(result.stdout or '{}')


def lookup(timeout=None):
    matches = aws('ec2', 'describe-security-groups', '--filters', f'Name=vpc-id,Values={vpc}',
                  f'Name=group-name,Values={name}', timeout=timeout)['SecurityGroups']
    if len(matches) > 1:
        raise ValueError('More than one security group matched the deployment plan.')
    return matches[0] if matches else None


def rules(group):
    expected = {tag['Key']: tag['Value'] for tag in json.loads(tag_spec)[0]['Tags']}
    observed = {tag['Key']: tag['Value'] for tag in group.get('Tags', [])}
    if (group['VpcId'] != vpc or group['GroupName'] != name
            or not re.fullmatch(r'sg-[0-9a-f]+', group['GroupId'])
            or any(observed.get(key) != value for key, value in expected.items())):
        raise ValueError('An existing security group does not match this deployment’s name, VPC and ownership tags.')
    present = set()
    for rule in group['IpPermissions']:
        port = rule.get('FromPort')
        if (rule.get('IpProtocol') != 'tcp' or port != rule.get('ToPort') or port not in ports
                or {item['CidrIp'] for item in rule.get('IpRanges', [])} != {cidr}
                or any(rule.get(field) for field in ('Ipv6Ranges', 'UserIdGroupPairs', 'PrefixListIds'))):
            raise ValueError('The planned security group has unexpected inbound rules. Review the group before retrying.')
        present.add(port)
    return present


try:
    source = ipaddress.IPv4Network(cidr)
    if (not source.prefixlen or ports not in ({22}, {22, 443}, {22, 8080})
            or (public == '1' and (source.prefixlen != 32 or not source.network_address.is_global
                                   or source.network_address.is_multicast))):
        raise ValueError('The security group plan does not contain a valid management source and port set.')
    if aws('sts', 'get-caller-identity')['Account'] != account:
        raise ValueError('Use the AWS profile for the reviewed account.')
    group = lookup()
    if group is None:
        try:
            aws('ec2', 'create-security-group', '--group-name', name, '--vpc-id', vpc,
                '--description', 'AutoMQ Console management access', '--tag-specifications', tag_spec)
        except subprocess.CalledProcessError as error:
            if 'InvalidGroup.Duplicate' not in error.stderr:
                raise
        def observe_group(budget):
            current = lookup(budget.timeout())
            return Observation(State.READY, current) if current else Observation(State.PENDING)
        result = wait(observe_group, Policy(60, 2, 15),
                      on_progress=lambda value: stderr_progress('Console security group visibility', value))
        if result.state is not State.READY:
            raise ValueError('AWS has not returned the security group yet. Retry from the same folder.')
        group = result.last.value
    for port in sorted(ports - rules(group)):
        try:
            aws('ec2', 'authorize-security-group-ingress', '--group-id', group['GroupId'],
                '--protocol', 'tcp', '--port', str(port), '--cidr', cidr)
        except subprocess.CalledProcessError as error:
            if 'InvalidPermission.Duplicate' not in error.stderr:
                raise
    def observe_rules(budget):
        current = lookup(budget.timeout())
        if current and rules(current) == ports and current['GroupId'] == group['GroupId']:
            return Observation(State.READY, current['GroupId'])
        return Observation(State.PENDING)

    result = wait(observe_rules, Policy(60, 2, 15),
                  on_progress=lambda value: stderr_progress('Console security group rule propagation', value))
    if result.state is not State.READY:
        raise ValueError('AWS has not confirmed the planned inbound rules yet. Retry from the same folder.')
    print(result.last.value)
except subprocess.TimeoutExpired:
    sys.exit('Could not prepare the Console security group. The read-only status check timed out. Retry from the same folder after checking AWS access.')
except subprocess.CalledProcessError as error:
    sys.exit('Could not prepare the Console security group. ' + error.stderr.strip())
except (OSError, ValueError, TypeError, KeyError) as error:
    sys.exit('Could not prepare the Console security group. ' + str(error))
PY
'''
    # The generated helper remains self-contained for handoff. Reuse the exact
    # pure polling implementation, without adding a runtime SDK dependency.
    wait_source = Path(__file__).with_name('readiness_wait.py').read_text()
    script = script.replace('python3 - ARGUMENTS', LEGACY_NATIVE_GUARD + '\npython3 - ARGUMENTS', 1)
    write_private(directory / PREPARE_CONSOLE_GROUP,
                  script.replace('READINESS_WAIT_SOURCE', wait_source).replace('ARGUMENTS', arguments))


def write_ssh_key_preparation(directory, region, account, name):
    account_command = aws_command(region, 'sts', 'get-caller-identity', '--query', 'Account', '--output', 'text')
    describe = aws_command(region, 'ec2', 'describe-key-pairs', '--filters', f'Name=key-name,Values={name}',
                           '--include-public-key', '--query', 'KeyPairs[0].PublicKey', '--output', 'text')
    import_key = aws_command(region, 'ec2', 'import-key-pair', '--key-name', name)
    script = r'''#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
fail() { printf '%s\n' "$1" >&2; exit 1; }
actual_account=$(ACCOUNT_COMMAND)
[[ "$actual_account" == EXPECTED_ACCOUNT ]] || fail "Use the AWS profile for the reviewed account."
command -v ssh-keygen >/dev/null || fail "ssh-keygen is missing. Install OpenSSH and retry."
key=PRIVATE_KEY_FILE
if [[ -L "$key" || ( -e "$key" && ( ! -f "$key" || ! -O "$key" ) ) ]]; then
  fail "The Console SSH private key is unusable. Restore the original key as an owner-only file in this folder."
fi
read_public_key() {
  DESCRIBE_COMMAND | awk '$1 == "ssh-ed25519" { print $1 " " $2 } $1 != "ssh-ed25519" && $1 != "None" && NF { print "unexpected-key" }'
}
remote=$(read_public_key) || fail "Could not read the Console EC2 key pair. Check ec2:DescribeKeyPairs for the installation AWS identity and retry."
if [[ -z "$remote" && ! -e console-launch.json && ! -L console-launch.json && ! -e "$key" ]]; then
  temporary=$(mktemp -d .console-key.XXXXXXXX)
  trap 'rm -rf -- "$temporary"' EXIT
  ssh-keygen -q -t ed25519 -N '' -C '' -f "$temporary/key" ||
    fail "Could not generate the Console SSH private key. Check write access to this folder and retry."
  # Publish one private key without overwriting another installer attempt.
  ln -- "$temporary/key" "$key" 2>/dev/null || [[ -f "$key" && ! -L "$key" ]] ||
    fail "Could not save the Console SSH private key. Check write access to this folder and retry."
fi
[[ -f "$key" && ! -L "$key" && -O "$key" ]] ||
  fail "The original Console SSH private key is missing. Retry from the original installation folder or restore its key there."
chmod 600 "$key" || fail "Could not restrict access to the Console SSH private key. Check the file owner and permissions before retrying."
public=$(ssh-keygen -y -P '' -f "$key" | awk '$1 == "ssh-ed25519" { print $1 " " $2 }') && [[ -n "$public" ]] ||
  fail "The Console SSH private key is unusable. Restore the original key and retry."
if [[ -z "$remote" ]]; then
  if [[ -z "${temporary:-}" ]]; then
    temporary=$(mktemp -d .console-key.XXXXXXXX)
    trap 'rm -rf -- "$temporary"' EXIT
  fi
  printf '%s\n' "$public" > "$temporary/key.pub"
  if IMPORT_COMMAND --public-key-material "fileb://$temporary/key.pub" >/dev/null; then
    remote="$public"
  else
    remote=$(read_public_key) || remote=
    [[ -n "$remote" ]] ||
      fail "Could not import the Console SSH public key. Check ec2:ImportKeyPair for the installation AWS identity and retry from this folder."
  fi
fi
[[ "$public" == "$remote" ]] ||
  fail "The EC2 key pair name is already registered with a different public key. Resume from the installation folder that owns that key, or review the key pair in the target Region."
'''
    script = script.replace('actual_account=$(ACCOUNT_COMMAND)', LEGACY_NATIVE_GUARD + '\nactual_account=$(ACCOUNT_COMMAND)', 1)
    write_private(directory / PREPARE_SSH_KEY, script.replace('ACCOUNT_COMMAND', account_command)
                  .replace('EXPECTED_ACCOUNT', shlex.quote(account)).replace('PRIVATE_KEY_FILE', shlex.quote(CONSOLE_SSH_KEY))
                  .replace('DESCRIBE_COMMAND', describe).replace('IMPORT_COMMAND', import_key))


def write_console_https(directory, tls):
    host = tls['host']
    if not re.fullmatch(r'[a-z0-9.-]+', host):
        raise ValueError('Invalid Console HTTPS hostname.')
    script, configuration, chain, key = CONSOLE_HTTPS_FILES
    write_private(directory / chain, tls['chain'])
    write_private(directory / key, tls['key'])
    write_private(directory / configuration, '''map $http_upgrade $console_connection {
    default upgrade;
    '' close;
}

server {
    listen 443 ssl;
    server_name CONSOLE_HOST;
    ssl_certificate /etc/automq-console/console-https-chain.pem;
    ssl_certificate_key /etc/automq-console/console-https-key.pem;
    ssl_protocols TLSv1.2 TLSv1.3;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $console_connection;
        proxy_buffering off;
    }
}
'''.replace('CONSOLE_HOST', host))
    write_private(directory / script, '''#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
sudo dnf install -y nginx
sudo install -d -m 0700 /etc/automq-console
sudo install -m 0600 console-https-chain.pem console-https-key.pem /etc/automq-console/
sudo install -m 0644 console-https.conf /etc/nginx/conf.d/automq-console-https.conf
sudo nginx -t
sudo systemctl enable --now nginx
sudo systemctl reload nginx
''')


def generate_console(directory, state, *, native_only=False):
    from templates.console_efs import PLAN, SCRIPT, SQLITE_JOURNAL, standalone_source

    directory = Path(directory)
    config = state['console_config']
    region = state['home']['region']
    efs = state.get('console_efs')
    generated_key = bool(state.get('console_key_pair', {}).get('CreateAtInstall'))
    access = state.get('console_web_access', {})
    https = access.get('mode') == 'public-https'
    http = access.get('mode') == 'public-http'
    public = access.get('mode') in PUBLIC_EC2_MODES
    generated_group = config['security_group'].get('CreateAtInstall')
    if native_only and (https or (http and not (generated_group and generated_key and config['security_group'].get('PublicHTTP')))):
        raise ValueError('Unsupported native EC2 access or storage')
    if not native_only:
        if generated_key:
            write_ssh_key_preparation(directory, region, state['account'], config['key_name'])
        name = f'automq-setup-{state["name"]}-console'
        group = config['security_group']
        if public and not (generated_group and group.get('PublicSSH') and generated_key):
            raise ValueError('Public Console access needs the dedicated SSH key and security group.')
        if http and (not group.get('PublicHTTP') or group.get('PublicHTTPS')):
            raise ValueError('Public HTTP needs the reviewed HTTP security group.')
        if https:
            if not group.get('PublicHTTPS'):
                raise ValueError('Public HTTPS needs the reviewed HTTPS security group.')
            write_console_https(directory, state['console_https_tls'])
        if generated_group:
            write_console_group_preparation(directory, region, state['account'], group, state['name'])
        groups = ['AUTOMQ_CONSOLE_SECURITY_GROUP_ID' if generated_group else group['GroupId']]
        # All identifiers are actual selected values. No host shell expansion is used to serialize JSON.
        devices = [
            {'DeviceName': config['ami']['RootDeviceName'], 'Ebs': {'VolumeSize': 20, 'VolumeType': 'gp3', 'Encrypted': True, 'DeleteOnTermination': True}},
            {'DeviceName': '/dev/sdf', 'Ebs': {'VolumeSize': 20, 'VolumeType': 'gp3', 'Encrypted': True, 'DeleteOnTermination': False}},
        ]
        if efs:
            devices.pop()
            write_private(directory / PLAN, efs)
            write_private(directory / SCRIPT, standalone_source())
        else:
            for filename in (PLAN, SCRIPT):
                (directory / filename).unlink(missing_ok=True)
        spec = []
        for resource in ['instance', 'volume']:
            purpose = 'console' if resource == 'instance' else 'console-volume'
            spec.append({'ResourceType': resource, 'Tags': [{'Key': 'Name', 'Value': name}] + tags(state['name'], purpose)})
        write_private(directory / 'console-devices.json', devices)
        write_private(directory / 'console-tags.json', spec)
        cmd = aws_command(region, 'ec2', 'run-instances', '--image-id', config['ami']['ImageId'], '--instance-type', CONSOLE_EC2_INSTANCE_TYPE,
            '--subnet-id', state['subnet']['SubnetId'], '--security-group-ids', *groups,
            '--iam-instance-profile', 'Arn=' + state['console_role_profile']['Arn'],
            '--key-name', config['key_name'], '--associate-public-ip-address' if public else '--no-associate-public-ip-address',
            '--block-device-mappings', 'file://console-devices.json', '--tag-specifications', 'file://console-tags.json',
            '--metadata-options', 'HttpTokens=required,HttpEndpoint=enabled', '--client-token', state['name'] + '-console',
            '--count', '1', '--query', 'Instances[0].InstanceId', '--output', 'text')
        if generated_group:
            cmd = cmd.replace('AUTOMQ_CONSOLE_SECURITY_GROUP_ID', '"$SETUP_SG_ID"')
        wait = aws_command(region, 'ec2', 'wait', 'instance-running') + ' --instance-ids "$SETUP_INSTANCE_ID"'
        launch_result = console_launch_query(public)
        query = aws_command(region, 'ec2', 'describe-instances', '--query', launch_result, '--output', 'json') + ' --instance-ids "$SETUP_INSTANCE_ID"'
        write_private(directory / 'prepare-console-ec2.sh', '\n'.join([
            '#!/usr/bin/env bash', 'set -euo pipefail', 'umask 077', 'cd -- "$(dirname -- "$0")"',
            LEGACY_NATIVE_GUARD,
            *([f'SETUP_SG_ID=$(bash {PREPARE_CONSOLE_GROUP})'] if generated_group else []),
            *([f'bash {PREPARE_SSH_KEY}'] if generated_key else []),
            *([f'python3 {SCRIPT} {PLAN}' +
               (' --client-security-group "$SETUP_SG_ID"' if generated_group and efs['source'] == 'create' else '')] if efs else []),
            'SETUP_INSTANCE_ID=$(' + cmd + ') || { status=$?; echo "EC2 instance launch was not confirmed. Check the AWS error and this deployment’s instances in the reviewed account and Region. Reuse this directory and its original launch command after verifying the target." >&2; exit "$status"; }',
            '[[ "$SETUP_INSTANCE_ID" =~ ^i-[a-f0-9]+$ ]] || { echo "AWS did not return a usable instance ID. Verify the launch in the reviewed account and Region before retrying from this directory." >&2; exit 1; }',
            """printf '{"InstanceId":"%s"}\\n' "$SETUP_INSTANCE_ID" > console-launch.json.tmp""",
            'mv console-launch.json.tmp console-launch.json',
            wait + ' || { status=$?; echo "EC2 has not confirmed that the recorded Console instance is running. Keep console-launch.json. Check the instance by ID in EC2, then resume with deploy-console-ec2.sh." >&2; exit "$status"; }',
            query + ' > console-launch.json.tmp || { status=$?; echo "The instance ID is saved but its private IP and EBS volume could not be verified. Use the same AWS identity to check the recorded instance, then resume with deploy-console-ec2.sh." >&2; exit "$status"; }',
            'mv console-launch.json.tmp console-launch.json',
            'cat console-launch.json', '',
        ]))
        ec2_install_entry(directory, region, state['account'], generated_key=generated_key, public=public, http=http,
                          https_host=state['console_https_tls']['host'] if https else None, efs=bool(efs))
    if not native_only and not (generated_key or generated_group or public or efs):
        ec2_install_entry(directory, region, state['account'], native_bootstrap=True)
    elif not native_only and access.get('mode') == 'public-ssh' and generated_key and generated_group and not efs:
        ec2_install_entry(directory, region, state['account'], generated_key=True, public=True, native_bootstrap=True)
    disk = (TEMPLATES / ('console-data-efs.sh' if efs else 'console-data-disk.sh')).read_text()
    check_mount = (TEMPLATES / ('automq-console-check-efs' if efs else 'automq-console-check-mount')).read_text()
    unit = (TEMPLATES / 'automq-console.service').read_text()
    unit = unit.replace('<home-console-image>', state['home']['image'])
    write_private(directory / 'automq-console-check-mount', check_mount)
    write_private(directory / 'automq-console.service', unit)
    write_private(directory / 'runtime.env', '\n'.join([
        'CONFIG=' + state['home']['config'], 'CLOUD_PROVIDER=aws', 'CONSOLE_INITIAL_USER=admin',
        'CONSOLE_INITIAL_PASSWORD=' + config['password'],
        'CONSOLE_INITIAL_ACCESS_KEY=' + state['api_credentials']['accessKey'],
        'CONSOLE_INITIAL_SECRET_KEY=' + state['api_credentials']['secretKey'],
        *(['SPRING_DATASOURCE_URL=jdbc:sqlite:/root/.cmp/data/sqlite.db?' + SQLITE_JOURNAL] if efs else []),
    ]) + '\n')
    if native_only:
        return
    preamble = '''#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
# Run on the new AL2023 Console EC2, after securely copying this bundle there.
[ "$#" -eq 1 ] || { echo 'On the recorded Console EC2 instance, pass the DataVolumeId from console-launch.json. Usage: bash install-console.sh vol-DATA_VOLUME_ID' >&2; exit 1; }
[[ "$1" =~ ^vol-[a-f0-9]+$ ]] || { echo 'Use the EBS volume ID from the DataVolumeId field of console-launch.json. The installer stopped before checking the disk.' >&2; exit 1; }
[ ! -e /etc/automq-console/runtime.env ] || { echo 'Console configuration already exists on this instance. Check sudo systemctl status automq-console --no-pager and the /data volume. If this deployment is running, open Console. Otherwise ask the instance owner to finish recovery before reinstalling.' >&2; exit 1; }
sudo dnf install -y docker xfsprogs
sudo systemctl enable --now docker
if sudo docker container inspect automq-console >/dev/null 2>&1; then
  echo 'An automq-console container already exists on this instance. Check its deployment ownership with the instance owner before proceeding. Installation stopped before mounting or changing the data volume.' >&2
  exit 1
fi
'''
    if efs:
        preamble = '\n'.join(line for line in preamble.split('\n')
                             if not line.startswith(('[ "$#" -eq 1 ]', '[[ "$1" =~ ^vol-')))
        preamble = preamble.replace('docker xfsprogs', 'docker amazon-efs-utils')
    post = '''
sudo install -d -m 0700 /etc/automq-console
sudo install -d -m 0755 /usr/local/libexec
printf '%s\\n' "$SETUP_UUID" > console-data.uuid
chmod 0600 console-data.uuid runtime.env
sudo install -m 0600 console-data.uuid /etc/automq-console/data.uuid
sudo install -m 0600 runtime.env /etc/automq-console/runtime.env
sudo install -m 0755 automq-console-check-mount /usr/local/libexec/automq-console-check-mount
sudo install -m 0644 automq-console.service /etc/systemd/system/automq-console.service
sudo systemctl daemon-reload
sudo systemctl enable --now automq-console
sudo /usr/local/libexec/automq-console-check-mount
sudo systemctl status automq-console --no-pager
'''
    write_private(directory / 'install-console.sh', preamble + disk + '\n' + post)
    guide = tr('''Install AutoMQ Console on EC2

1. Run steps 2 and 3 from the machine with AWS CLI and SSH access. Run step 4 on the EC2 instance where Console will run.
2. Run bash prepare-console-ec2.sh from the same directory. Read the instance private IP (PrivateIp) and data volume ID (DataVolumeId) from console-launch.json.
3. Connect to the instance's private IP using SSH and the selected key pair {0}. Copy install-console.sh, runtime.env, automq-console-check-mount and automq-console.service to a private directory on that instance. Keep runtime.env private.
4. On the instance, run bash install-console.sh with the DataVolumeId from step 2. Check that the Console service is running and that the data volume is mounted at /data.
5. Open the Console on TCP 8080 using the private network route or an SSH tunnel. Complete Console initialization.

Wait until AutoMQ Cloud shows the environment as ACTIVE and confirms an available UsageBased subscription or trial. The environment status and subscription refresh independently.

Back in the output directory, run bash generate-curl.sh CONSOLE_URL signed-create. Use an address the submitting machine can reach. To submit from another machine, transfer the signed-create folder and run its create-cluster.sh there. Keep cmp-credentials.json on the signing machine.
''', config['key_name'])
    if efs:
        guide = tr('Run bash deploy-console-ec2.sh using a machine with AWS CLI, Python 3 and SSH access to the Console instance. The installer checks or creates the reviewed EFS resources and mounts the Access Point at /data using TLS. Save console-efs-result.json with your other installation records.') + '\n'
    if https:
        guide = tr('Run bash deploy-console-ec2.sh from the approved source address {0}. Use the reported public IPv4 address for the DNS A record of {1}. Then open {2}. Keep the installation bundle private because it contains the Console TLS private key.',
                   group['SourceCidr'], state['console_https_tls']['host'], access['origin']) + '\n'
    elif http:
        guide = tr('Run bash deploy-console-ec2.sh from the approved source address {0}. After installation, open the HTTP address printed by the installer from that same source. HTTP sends the Console login and session without TLS encryption.',
                   group['SourceCidr']) + '\n'
    elif public:
        guide = tr('Install EC2 Console for a public-IP test. Run bash deploy-console-ec2.sh from the approved source address {0}. The installer assigns a public IPv4 address and opens only SSH from that source. Use the wizard’s --open-console-from command on the installation machine to open the browser connection.', group['SourceCidr']) + '\n'
    if efs and public:
        guide += tr('The installer uses the reviewed Console EFS Access Point for /data. Keep console-efs-result.json for recovery.') + '\n'
    if efs:
        guide += tr('Reuse the EFS file system and Access Point IDs from console-efs-result.json when recovering Console. Stop the original Console first.') + '\n'
    if generated_key:
        guide += tr('\nRun deploy-console-ec2.sh to create and use the SSH key automatically. The installer needs ssh-keygen, ec2:DescribeKeyPairs and ec2:ImportKeyPair. Retry from the same installation folder and keep {0} private.', CONSOLE_SSH_KEY) + '\n'
    if generated_group:
        guide += '\n' + tr('The installation AWS identity needs ec2:DescribeSecurityGroups, ec2:CreateSecurityGroup, ec2:CreateTags and ec2:AuthorizeSecurityGroupIngress.') + '\n'
    write_private(directory / 'CONSOLE-INSTALL.txt', guide)


def ec2_install_entry(directory, region, account, *, generated_key=False, public=False, http=False, https_host=None,
                      efs=False, native_bootstrap=False):
    """Run the instance-side installer over SSH or hand the same entry to an operator."""
    query = console_launch_query(public)
    wait = aws_command(region, 'ec2', 'wait', 'instance-running')
    describe = aws_command(region, 'ec2', 'describe-instances', '--query', query, '--output', 'json')
    commands = r'''#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
actual_account=$(ACCOUNT_COMMAND)
[ "$actual_account" = EXPECTED_ACCOUNT ] || { echo "Use the AWS profile for the reviewed account." >&2; exit 1; }
ssh_args=(-o ConnectTimeout=10)
SSH_OPTIONS
if [[ -e console-launch.json || -L console-launch.json ]]; then
  # Complete a partial launch from its recorded instance ID.
  instance_id=$(python3 -c 'import json; print(json.load(open("console-launch.json"))["InstanceId"])' 2>/dev/null) || instance_id=
  [[ "$instance_id" =~ ^i-[a-f0-9]+$ ]] || { echo "The existing console-launch.json has no usable instance ID. Restore the launch receipt from this deployment before retrying." >&2; exit 1; }
  SSH_RESUME
  WAIT_COMMAND --instance-ids "$instance_id" || { status=$?; echo "EC2 has not confirmed that the Console instance is running. Check the saved instance ID in EC2, then rerun this command from the same directory once it is running." >&2; exit "$status"; }
  DESCRIBE_COMMAND --instance-ids "$instance_id" > console-launch.json.tmp || { status=$?; echo "Could not read the Console instance address and data volume. Check ec2:DescribeInstances for the current identity and the instance ID in console-launch.json, then retry from this directory." >&2; exit "$status"; }
  mv console-launch.json.tmp console-launch.json
else
  bash prepare-console-ec2.sh
fi
target=$(python3 -c 'import ipaddress,json; print(ipaddress.IPv4Address(json.load(open("console-launch.json"))["IP_FIELD"]))' 2>/dev/null) || {
  echo "The launch receipt has no valid ADDRESS_TYPE IPv4 address. Check the recorded instance and rerun from the same directory once EC2 reports the address." >&2
  exit 1
}
volume=$(python3 -c 'import json; print(json.load(open("console-launch.json"))["DataVolumeId"])' 2>/dev/null) || volume=
[[ "$volume" =~ ^vol-[a-f0-9]+$ ]] || { echo "The launch receipt has no valid EBS data volume ID. Check the /dev/sdf attachment of the recorded EC2 instance before retrying." >&2; exit 1; }
target="ec2-user@$target"
# Wait only on this exact existing SSH configuration. No installer command is retried.
python3 - "$target" "${ssh_args[@]}" <<'AUTOMQ_SSH_READINESS'
SSH_READINESS_SOURCE
raise SystemExit(main(sys.argv[1], sys.argv[2:]))
AUTOMQ_SSH_READINESS
remote_dir=$(ssh "${ssh_args[@]}" "$target" 'umask 077; mktemp -d automq-install.XXXXXXXX') || {
  status=$?
  echo "The SSH step could not prepare a private installation directory on $target. Verify TCP 22 and the ec2-user key from this machine, then retry from the same deployment directory." >&2
  exit "$status"
}
[[ "$remote_dir" =~ ^automq-install\.[a-zA-Z0-9]+$ ]] || { echo "SSH did not return the installation directory in the expected format. Check the remote shell before retrying." >&2; exit 1; }
scp "${ssh_args[@]}" install-console.sh runtime.env automq-console-check-mount automq-console.service HTTPS_FILES "$target:$remote_dir/" || {
  status=$?
  HTTPS_COPY_CLEANUP
  echo "Copying the installation files did not complete. Verify that ec2-user can write to $target:$remote_dir and keep the partially copied files private before retrying." >&2
  exit "$status"
}
ssh "${ssh_args[@]}" "$target" "cd '$remote_dir' && trap 'rm -f runtime.env HTTPS_KEY' EXIT && HTTPS_INSTALL bash install-console.sh '$volume'" || {
  status=$?
  echo "Console installation on $target did not finish. Keep console-launch.json. On that instance, check the automq-console service and which EBS volume is mounted at /data before resuming." >&2
  exit "$status"
}
cp console-launch.json console-installed.json
ACCESS_RESULT
'''
    if native_bootstrap:
        if generated_key != public or http or https_host or efs:
            raise ValueError("Native bootstrap requires the reviewed private or public-SSH EBS Console target")
        # Bootstrap only: the Terraform-owned receipt is required, and this
        # entry can never fall through to the legacy EC2 launch or preparation.
        start = commands.index('ssh_args=(-o ConnectTimeout=10)')
        end = commands.index('target="ec2-user@$target"', start)
        commands = commands[:start] + r'''[ "$#" -ge 1 ] || { echo "A verified native Console launch receipt is required." >&2; exit 1; }
native_launch="$1"
shift
[ -f "$native_launch" ] && [ ! -L "$native_launch" ] || { echo "Restore the verified native launch receipt." >&2; exit 1; }
ssh_args=(-o ConnectTimeout=10)
SSH_OPTIONS
instance_id=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["InstanceId"])' "$native_launch")
[[ "$instance_id" =~ ^i-[a-f0-9]+$ ]] || { echo "Invalid native instance receipt." >&2; exit 1; }
WAIT_COMMAND --instance-ids "$instance_id"
actual=$(DESCRIBE_COMMAND --instance-ids "$instance_id")
python3 - "$native_launch" "$actual" <<'AUTOMQ_NATIVE_VERIFY'
import json,sys
expected=json.load(open(sys.argv[1]))
actual=json.loads(sys.argv[2])
if expected != actual:
    sys.exit("The current instance or attachment differs from the native Terraform receipt.")
AUTOMQ_NATIVE_VERIFY
target=$(python3 -c 'import ipaddress,json,sys; print(ipaddress.IPv4Address(json.load(open(sys.argv[1]))["IP_FIELD"]))' "$native_launch")
volume=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["DataVolumeId"])' "$native_launch")
[[ "$volume" =~ ^vol-[a-f0-9]+$ ]] || { echo "Invalid native data volume receipt." >&2; exit 1; }
''' + commands[end:]
        commands = commands.replace('cp console-launch.json console-installed.json', 'echo "The native Console application initialization completed."')
        commands = commands.replace('Keep console-launch.json.', 'Keep the native launch receipt.')
        commands = commands.replace('The launch receipt', 'The native launch receipt')
    if not native_bootstrap:
        marker = 'actual_account=$(ACCOUNT_COMMAND)'
        commands = commands.replace(marker, LEGACY_NATIVE_GUARD + '\n' + marker, 1)
    path = Path(directory) / ('bootstrap-console-ec2-native.sh' if native_bootstrap else 'deploy-console-ec2.sh')
    account_command = aws_command(region, 'sts', 'get-caller-identity', '--query', 'Account', '--output', 'text')
    commands = commands.replace('ACCOUNT_COMMAND', account_command).replace('EXPECTED_ACCOUNT', shlex.quote(account))
    if native_bootstrap and generated_key:
        ssh_options = '[ "$#" -eq 1 ] && [ -f "$1" ] && [ ! -L "$1" ] || { echo "Restore the original native SSH key." >&2; exit 1; }\nssh_args+=(-o IdentitiesOnly=yes -i "$1")'
    else:
        ssh_options = (f'ssh_args+=(-o IdentitiesOnly=yes -i {shlex.quote(CONSOLE_SSH_KEY)})' if generated_key
                       else 'if [[ $# -gt 0 ]]; then ssh_args+=(-i "$1"); fi')
    if public:
        ssh_options += f'\nssh_args+=(-o StrictHostKeyChecking=accept-new -o UserKnownHostsFile={CONSOLE_KNOWN_HOSTS})'
    commands = commands.replace('SSH_OPTIONS', ssh_options)
    resume = f'  bash {PREPARE_SSH_KEY}\n' if generated_key else ''
    if http:
        resume += f'  bash {PREPARE_CONSOLE_GROUP} > /dev/null\n'
    commands = commands.replace('  SSH_RESUME\n', resume)
    commands = commands.replace('IP_FIELD', 'PublicIp' if public else 'PrivateIp')
    commands = commands.replace('ADDRESS_TYPE', 'public' if public else 'private')
    commands = commands.replace(' HTTPS_FILES', ' ' + shlex.join(CONSOLE_HTTPS_FILES) if https_host else '')
    cleanup = '''  ssh "${ssh_args[@]}" "$target" "cd '$remote_dir' && rm -f runtime.env console-https-key.pem" || true\n'''
    commands = commands.replace('  HTTPS_COPY_CLEANUP\n', cleanup if https_host else '')
    commands = commands.replace(' HTTPS_KEY', ' console-https-key.pem' if https_host else '')
    commands = commands.replace('HTTPS_INSTALL ', 'bash install-console-https.sh && ' if https_host else '')
    if efs:
        from templates.console_efs import RECEIPT

        commands = '\n'.join(line for line in commands.split('\n')
                             if not line.startswith(('volume=$(', '[[ "$volume" =~')))
        commands = commands.replace('target="ec2-user@$target"',
            f'test -s {RECEIPT} || {{ echo "Restore the Console EFS preparation receipt before resuming." >&2; exit 1; }}\n'
            'target="ec2-user@$target"')
        commands = commands.replace('automq-console.service ', f'automq-console.service {RECEIPT} ', 1)
        commands = commands.replace("bash install-console.sh '$volume'", 'bash install-console.sh')
        commands = commands.replace('which EBS volume is mounted at /data', 'which EFS Access Point is mounted at /data')
    result = ''
    if https_host:
        result = shlex.join(['printf', 'Configure DNS A record %s -> %s\\n', https_host]) + ' "${target#ec2-user@}"'
    elif http:
        result = shlex.join(['printf', 'http://%s:8080/auth/login\\n']) + ' "${target#ec2-user@}"'
    commands = commands.replace('ACCESS_RESULT', result)
    # Self-contained for operator handoff, using the same bounded wait implementation.
    source = Path(__file__).with_name('ssh_readiness.py').read_text()
    wait_source = Path(__file__).with_name('readiness_wait.py').read_text()
    source = source.replace('from readiness_wait import Observation, Policy, State, wait', wait_source, 1)
    commands = commands.replace('SSH_READINESS_SOURCE', source)
    write_private(path, commands.replace('WAIT_COMMAND', wait).replace('DESCRIBE_COMMAND', describe))
    return path


_endpoint_route = ContextVar('reviewed_console_endpoint', default=None)


@contextmanager
def reviewed_console_endpoint(native_receipt, instance, private_ip, endpoint, region):
    """Scope an operator-verified Instance Connect endpoint to one native launch."""
    ip = ipaddress.IPv4Address(private_ip)
    if (not ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified
            or not re.fullmatch(r'i-[0-9a-f]{17}', instance)
            or not re.fullmatch(r'eice-[0-9a-f]{17}', endpoint)
            or not re.fullmatch(r'[a-z]{2}-[a-z]+-[0-9]+', region)):
        raise ValueError('Invalid Console endpoint binding')
    token = _endpoint_route.set((native_receipt, instance, str(ip), endpoint, region))
    try:
        yield
    finally:
        _endpoint_route.reset(token)


def _endpoint_options(native_receipt, receipt):
    route = _endpoint_route.get()
    if route is None:
        return []
    path, instance, private_ip, endpoint, region = route
    if (not native_receipt or native_receipt != path or receipt['InstanceId'] != instance
            or receipt['PrivateIp'] != private_ip):
        raise ValueError('Console endpoint target changed')
    command = ['aws', 'ec2-instance-connect', 'open-tunnel', '--region', region,
               '--instance-connect-endpoint-id', endpoint, '--private-ip-address', private_ip,
               '--remote-port', '22', '--max-tunnel-duration', '900', '--no-cli-pager']
    return ['-o', 'ProxyCommand=' + shlex.join(command)]


@contextmanager
def public_console_tunnel(directory, *, native_receipt=None, native_key=None, local_port=None):
    directory = section_directory(directory, 'console')
    from deployment_preparation import PreparationError
    from final_deployment import forward_console_process

    try:
        receipt = json.loads((native_receipt or directory / 'console-launch.json').read_text())
        address = ipaddress.IPv4Address(receipt['PublicIp'])
    except (OSError, ValueError, TypeError, KeyError):
        raise PreparationError(tr('The Console launch receipt has no usable public IPv4 address. Resume the EC2 installation to recover it.')) from None
    key = native_key or directory / CONSOLE_SSH_KEY
    if not key.is_file() or key.is_symlink():
        raise PreparationError(tr('The Console SSH key is missing. Run this command in the original installation folder or restore the original key.'))
    with socket.socket() as listener:
        try:
            # Match OpenSSH when reopening the recorded loopback port after a
            # completed request. Never attach to an existing listener.
            if native_receipt is not None and local_port:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(('127.0.0.1', local_port or 0))
            if native_receipt is not None and local_port:
                listener.listen(1)
        except OSError as error:
            import errno
            if error.errno != errno.EADDRINUSE:
                raise
            raise PreparationError(tr('The local Console tunnel port is in use.'), category='port') from None
        port = listener.getsockname()[1]
    command = ['ssh', '-NTv', '-o', 'ExitOnForwardFailure=yes', '-o', 'BatchMode=yes',
               '-o', 'ConnectTimeout=10', '-o', 'IdentitiesOnly=yes', '-o', 'StrictHostKeyChecking=yes',
               '-o', f'UserKnownHostsFile={CONSOLE_KNOWN_HOSTS}', '-i', str(key),
               '-L', f'127.0.0.1:{port}:127.0.0.1:8080', f'ec2-user@{address}']
    if native_receipt is not None:
        command[2:2] = _endpoint_options(native_receipt, receipt)
        command[2:2] = ['-F', '/dev/null', '-o', 'GlobalKnownHostsFile=/dev/null',
                        '-o', 'IdentityAgent=none', '-o', 'HostKeyAlgorithms=ssh-ed25519',
                        '-o', 'UpdateHostKeys=no', '-o', 'VerifyHostKeyDNS=no']
    with forward_console_process(
        directory, command, None, ready=rb'Local forwarding listening on 127[.]0[.]0[.]1 port (\d+)[.]',
        failure=tr('The SSH tunnel could not start. Check the Console public IP, power state, SSH key and permitted source IPv4, then retry.'),
    ) as origin:
        yield origin
