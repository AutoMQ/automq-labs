"""AWS discovery, scoped resource operations and deployment artifacts."""
from __future__ import annotations
import base64
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
import copy
from hashlib import sha256
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import secrets
import string
import subprocess
from urllib.parse import unquote

from i18n import tr

TEMPLATES = Path(__file__).resolve().parent / 'templates'
HOME_IMAGE_PATTERN = r'automq\.azurecr\.io/automq/automq-byoc-console:[A-Za-z0-9_.-]+'

class SetupError(Exception):
    def __init__(self, message, *, details=(), impact=None, recovery=(), diagnostic_code=None):
        super().__init__('\n\n'.join(part for part in (message, impact, '\n'.join(recovery)) if part))
        self.message = message
        self.details = details
        self.diagnostic_code = diagnostic_code
        self.impact = impact
        self.recovery = recovery


class ManualEntry(Exception):
    """Switch an active resource selection to manual entry."""


class AWSReadError(SetupError):
    def __init__(self, service, operation, code, command=None):
        self.code = code
        self.command = command
        self.action = {
            ('iam', 'get-open-id-connect-provider'): 'iam:GetOpenIDConnectProvider',
            ('route53', 'list-hosted-zones-by-vpc'): 'route53:ListHostedZonesByVPC',
            ('s3api', 'list-buckets'): 's3:ListAllMyBuckets',
            ('s3api', 'get-bucket-location'): 's3:GetBucketLocation',
            ('s3api', 'get-bucket-lifecycle-configuration'): 's3:GetLifecycleConfiguration',
            ('s3api', 'get-bucket-tagging'): 's3:GetBucketTagging',
        }.get((service, operation))
        if self.action is None and service == 'efs':
            self.action = 'elasticfilesystem:' + ''.join(part.capitalize() for part in operation.split('-'))
        if self.action is None and service in ('acm', 'ec2', 'eks', 'iam', 'route53', 'ssm'):
            self.action = service + ':' + ''.join(part.capitalize() for part in operation.split('-'))
        if code in ('AccessDenied', 'AccessDeniedException', 'UnauthorizedOperation'):
            self.reason = 'denied'
            message = tr('AWS denied the read request from the identity running the wizard.')
            recovery = [tr('Verify the AWS CLI identity with aws sts get-caller-identity. If the identity is correct, ask an AWS administrator to check the denied action.')]
            if self.action:
                recovery.append(tr('Ask the AWS administrator for {0} on the applicable resources.', self.action))
        elif code in ('ExpiredToken', 'ExpiredTokenException', 'SSOSessionExpired'):
            self.reason = 'expired'
            message = tr('The AWS session used by the wizard has expired.')
            recovery = [tr('Sign in using your usual AWS CLI method. Restart the wizard if the credentials or AWS profile supplied at launch have changed.')]
        elif code in ('NoCredentials', 'InvalidClientTokenId', 'UnrecognizedClientException'):
            self.reason = 'credentials'
            message = tr('The AWS CLI could not authenticate the current identity.')
            recovery = [tr('Sign in using your usual AWS CLI method, then verify the identity with aws sts get-caller-identity.')]
        elif code == tr('timed out'):
            self.reason = 'timeout'
            message = tr('The AWS read request timed out.')
            recovery = [tr('Check that the machine running the wizard can reach the AWS service, then run the read-only command again.')]
        elif code == 'EndpointConnectionError':
            self.reason = 'connection'
            message = tr('AWS CLI could not connect to the AWS service endpoint.')
            recovery = [tr('On the machine running the wizard, check the network or proxy for AWS API access, then verify with the read-only command.')]
        elif code == 'UnexpectedResponse':
            self.reason = 'response'
            message = tr('The AWS response did not contain the fields needed for this check.')
            recovery = [tr('Run the read-only command with the same AWS CLI configuration. If the response is still incomplete, give the operation and Region to your AWS administrator.')]
        else:
            self.reason = 'other'
            message = tr('The AWS CLI did not return the requested data.')
            recovery = [tr('Run the read-only command with the same AWS CLI configuration to see the failure before retrying.')]
        details = [tr('{0}:{1} failed ({2}).', service, operation, code or tr('AWS CLI error'))]
        if command:
            details.extend((tr('Run this read-only command with your AWS credentials, or share it with an administrator who has access.'), command))
        self.summary = '\n'.join((message, *recovery))
        super().__init__(message, details=tuple(details), recovery=tuple(recovery))
        self.args = ('\n'.join((self.summary, *details)),)


class AWSWriteError(SetupError):
    def __init__(self, service, operation, code, command=None):
        self.code = code
        super().__init__(tr('{0}:{1} failed ({2}).', service, operation, code or tr('AWS CLI error')))


class Back(Exception):
    def __init__(self, *, target=None):
        super().__init__()
        self.target = target


class RetryNode(Exception):
    pass


_generated_paths = ContextVar('generated_paths', default=None)


@contextmanager
def track_generated_files():
    paths = set()
    token = _generated_paths.set(paths)
    try:
        yield paths
    finally:
        _generated_paths.reset(token)


def _home_command_parts(command):
    # Parse the published Docker template as data. The two template
    # placeholders contain spaces and are never used by the wizard.
    command = re.sub(r'\\\r?\n', '', command.strip())
    if not re.match(r'(?:sudo\s+)?docker\s+run(?:\s|$)', command):
        raise SetupError(tr('The paste is not a Docker installation command.'))
    command = command.replace('${Replace with your actual host dir}', 'automq-host-directory')
    command = command.replace('${Your initial password}', 'automq-password-placeholder')
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=';&|<>()\x60')
        lexer.whitespace_split = True
        lexer.commenters = ''
        words = list(lexer)
    except ValueError:
        raise SetupError(tr('The pasted command has an unfinished quote or continuation.')) from None
    if words[:1] == ['sudo']:
        words = words[1:]
    if any(word and all(char in ';&|<>()\x60' for char in word) for word in words):
        raise SetupError(tr('The paste contains an extra shell action.'))
    args = deque(words[2:])
    env = {}
    flags = {'-d', '--detach', '--rm', '-i', '--interactive', '-t', '--tty', '-it'}
    valued = {'-v', '--volume', '--mount', '--restart', '--name', '--net', '--network',
              '-p', '--publish', '--platform', '--pull', '-l', '--label', '-w', '--workdir'}
    while args and args[0].startswith('-'):
        flag, equals, value = args.popleft().partition('=')
        if flag in flags:
            continue
        if flag not in valued and flag not in ('-e', '--env'):
            raise SetupError(tr('The pasted Docker options do not match the installation command.'))
        if not equals:
            if not args or args[0].startswith('-'):
                raise SetupError(tr('A Docker option is missing its value.'))
            value = args.popleft()
        if flag in ('-e', '--env'):
            key, separator, content = value.partition('=')
            if key in ('CONFIG', 'CLOUD_PROVIDER') and key in env:
                raise SetupError(tr('The paste defines CONFIG or CLOUD_PROVIDER more than once.'))
            env[key] = content if separator else ''
    return env, list(args)


def _home_config_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError()
    return result


def parse_home(command):
    if not command.strip():
        raise SetupError(tr('No command received. Paste the full Docker command.'))
    if len(command) > 1024 * 1024:
        raise SetupError(tr('The paste is too large for an installation command.'))
    if any((ord(char) < 32 and char not in '\r\n\t') or ord(char) == 127 for char in command):
        raise SetupError(tr('The paste contains hidden control characters.'))
    env, args = _home_command_parts(command)
    provider = env.get('CLOUD_PROVIDER', '')
    if provider and provider.lower() != 'aws':
        raise SetupError(tr('This installation command is for a cloud provider other than AWS.'))
    if not provider:
        raise SetupError(tr('The Docker command is missing CLOUD_PROVIDER.'))
    if len(args) != 1 or not re.fullmatch(HOME_IMAGE_PATTERN, args[0]):
        raise SetupError(tr('The complete AutoMQ Console image line is missing or is followed by extra text.'))
    config = env.get('CONFIG', '')
    if not config:
        if {'ENVIRONMENT_ID', 'CLIENT_ID', 'CLIENT_SECRET'} <= env.keys():
            raise SetupError(tr('This is a legacy installation command with separate environment and credential settings.'),
                             recovery=(tr('The wizard needs an installation command containing CONFIG. If the target environment only offers a legacy command, follow the installation instructions for that Console version.'),))
        raise SetupError(tr('The Docker command is missing CONFIG.'))
    try:
        decoded = json.loads(base64.b64decode(config, validate=True).decode('utf-8'),
                             object_pairs_hook=_home_config_object)
    except (ValueError, RecursionError):
        raise SetupError(tr('The CONFIG data is damaged or cut off.')) from None
    if not isinstance(decoded, dict) or {'config', 'image'} & decoded.keys():
        raise SetupError(tr('The CONFIG data does not match the AutoMQ installation format.'),
                         recovery=(tr('If a fresh copy fails again, ask AutoMQ support to check the environment using its environment ID.'),))
    keys = ('environmentId', 'clientId', 'clientSecret')
    if any(not isinstance(decoded.get(key), str) or not decoded[key].strip()
           or not decoded[key].isprintable() for key in keys):
        raise SetupError(tr('The CONFIG data is missing the environment ID or valid Console credentials.'),
                         recovery=(tr('If a fresh copy fails again, ask the environment administrator to check the installation settings.'),))
    region = decoded.get('region')
    if not isinstance(region, str) or not re.fullmatch(r'(?:af|ap|ca|eu|il|me|mx|sa|us)-[a-z]+-[0-9]+', region):
        raise SetupError(tr('The CONFIG data does not contain an AWS Region in the expected format.'),
                         recovery=(tr('Verify the AWS Region in Environment Details before copying the command again.'),))
    bucket_settings = decoded.get('opsBucket')
    bucket = bucket_settings.get('bucketName') if isinstance(bucket_settings, dict) else None
    if not isinstance(bucket, str) or not re.fullmatch(r'[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]', bucket) or '..' in bucket:
        raise SetupError(tr('The CONFIG data does not contain a usable Ops Bucket name for metrics and logs.'),
                         recovery=(tr('Verify the Ops Bucket in Environment Details before copying the command again.'),))
    return {**decoded, 'config': config, 'image': args[0]}


class AWS:
    ALLOWED = {
        'sts': {'get-caller-identity'},
        'cloudtrail': {'lookup-events'},
        'ec2': {'describe-vpcs', 'describe-vpc-attribute', 'describe-subnets',
                'describe-route-tables', 'describe-vpc-endpoints', 'describe-nat-gateways', 'describe-availability-zones',
                'describe-security-groups', 'describe-network-interfaces', 'describe-images',
                'describe-instance-types', 'describe-launch-template-versions', 'describe-instance-type-offerings', 'describe-instances', 'describe-key-pairs'},
        'iam': {'list-roles', 'get-role', 'get-instance-profile', 'list-instance-profiles-for-role',
                'list-attached-role-policies', 'get-open-id-connect-provider'},
        'route53': {'list-hosted-zones-by-vpc', 'get-hosted-zone', 'list-tags-for-resource', 'list-tags-for-resources', 'list-resource-record-sets'},
        'ssm': {'get-parameter'},
        's3api': {'list-buckets', 'get-bucket-location', 'get-bucket-lifecycle-configuration', 'get-bucket-tagging'},
        'eks': {'list-clusters', 'describe-cluster', 'list-nodegroups', 'describe-nodegroup', 'list-addons', 'describe-addon', 'list-pod-identity-associations', 'describe-pod-identity-association', 'list-access-entries', 'describe-access-entry', 'list-associated-access-policies'},
        'amp': {'list-workspaces', 'describe-workspace'},
        'acm': {'describe-certificate'},
        'efs': {'describe-file-systems', 'describe-access-points', 'describe-mount-targets',
                'describe-mount-target-security-groups'},
    }
    def __init__(self, region, runner=subprocess.run):
        self.region, self.runner = region, runner

    def read(self, service, operation, *args, timeout=120):
        if operation not in self.ALLOWED.get(service, set()):
            raise SetupError(tr('Use a read-only operation for AWS resource discovery.'))
        return self._run(service, operation, *args, error_type=AWSReadError, timeout=timeout)

    def create_hosted_zone(self, state):
        return self._run('route53', 'create-hosted-zone', *private_zone_create_args(self.region, state),
                         error_type=AWSWriteError)['HostedZone']['Id']

    def tag_hosted_zone(self, name, zone_id):
        self._run('route53', 'change-tags-for-resource', '--resource-type', 'hostedzone',
                  '--resource-id', zone_id, '--add-tags', *private_zone_tags(name), error_type=AWSWriteError)

    def _run(self, service, operation, *args, error_type, timeout=120):
        # AWS CLI aggregates all service pages by default. UI paging is separate.
        cmd = ['aws', service, operation, '--region', self.region, '--output', 'json',
               '--no-cli-pager', '--cli-connect-timeout', '10', '--cli-read-timeout', '30', *args]
        try:
            result = self.runner(cmd, capture_output=True, text=True, timeout=timeout,
                                 env={**os.environ, 'AWS_PAGER': '', 'AWS_CLI_AUTO_PROMPT': 'off'})
        except OSError:
            raise SetupError(tr('{0}:{1} could not start. Run aws --version to check that the AWS CLI is on PATH, then retry.', service, operation)) from None
        except subprocess.TimeoutExpired:
            raise error_type(service, operation, tr('timed out'), shlex.join(cmd)) from None
        if result.returncode:
            if operation == 'get-bucket-lifecycle-configuration' and '(NoSuchLifecycleConfiguration)' in result.stderr:
                return {'Rules': []}
            if operation == 'get-bucket-tagging' and '(NoSuchTagSet)' in result.stderr:
                return {'TagSet': []}
            stderr = result.stderr or ''
            code = re.search(r'\(([A-Za-z][A-Za-z0-9._-]{0,79})\) when calling', stderr)
            error_code = code[1] if code else None
            if error_type is AWSReadError and error_code is None:
                if stderr.strip().startswith('Unable to locate credentials.'):
                    error_code = 'NoCredentials'
                elif re.search(r'\bsso\b.*\b(?:token|session)\b.*\bexpired\b', stderr, re.IGNORECASE):
                    error_code = 'SSOSessionExpired'
                elif stderr.strip().startswith('Could not connect to the endpoint URL:'):
                    error_code = 'EndpointConnectionError'
            raise error_type(service, operation, error_code, shlex.join(cmd))
        if not result.stdout.strip() and operation == 'change-tags-for-resource':
            return None
        try:
            output = json.loads(result.stdout)
        except (ValueError, RecursionError):
            raise error_type(service, operation, tr('invalid JSON response'), shlex.join(cmd)) from None
        if error_type is AWSReadError and not isinstance(output, dict):
            raise AWSReadError(service, operation, 'UnexpectedResponse', shlex.join(cmd))
        return output


def name_of(resource, default='-'):
    tags = resource.get('Tags')
    if not isinstance(tags, list):
        return default
    return next((tag['Value'] for tag in tags if isinstance(tag, dict) and tag.get('Key') == 'Name'
                 and isinstance(tag.get('Value'), str)), default)


def validate_vpc(aws, vpc, *, retry_hint=None):
    vpc_id = vpc['VpcId']
    status = vpc.get('State')
    if status != 'available':
        command = aws_command(aws.region, 'ec2', 'describe-vpcs', '--vpc-ids', vpc_id)
        message = tr('VPC {0} in {1} has state {2}. Deployment requires an available VPC.',
                     vpc_id, aws.region, status or tr('unknown'))
        recovery = tr('Retry the selection with an available VPC.')
        if status == 'pending':
            recovery = tr('Choose another VPC, or wait until AWS reports this VPC as available and retry the selection.')
        raise SetupError(message, recovery=(retry_hint or recovery,),
                         details=(tr('Verify the VPC state with this read-only command.'), command))

    disabled = []
    unknown = []
    commands = []
    for attr, field in [('enableDnsSupport', 'EnableDnsSupport'), ('enableDnsHostnames', 'EnableDnsHostnames')]:
        args = ('--vpc-id', vpc_id, '--attribute', attr)
        response = aws.read('ec2', 'describe-vpc-attribute', *args)
        attribute = response.get(field) if isinstance(response, dict) else None
        value = attribute.get('Value') if isinstance(attribute, dict) else None
        if value is not True:
            (disabled if value is False else unknown).append(attr)
            commands.append(aws_command(aws.region, 'ec2', 'describe-vpc-attribute', *args))
    if commands:
        lines = [tr('VPC {0} in {1} needs DNS resolution and DNS hostnames so Kafka clients can resolve broker addresses.',
                    vpc_id, aws.region)]
        if disabled:
            lines.append(tr('AWS reports these DNS settings as disabled: {0}.', ', '.join(disabled)))
        if unknown:
            lines.append(tr('AWS did not report the value of these DNS settings: {0}.', ', '.join(unknown)))
        raise SetupError('\n'.join(lines), recovery=(
            tr('In the AWS VPC settings, enable DNS resolution and DNS hostnames, or ask your network administrator to verify both settings.'),
            retry_hint or tr('When both settings are enabled, retry the selection and choose this VPC again. You can also choose a different VPC that meets the requirements.'),
        ), details=(tr('Use these read-only commands to check the DNS settings.'), *commands))


def validate_network(aws, vpc, subnet, min_ips=4):
    if subnet.get('State') != 'available':
        raise SetupError(tr('Subnet {0} has state {1}. Choose a subnet in the available state, or refresh the list after AWS reports it as available.',
                            subnet['SubnetId'], subnet.get('State') or tr('unknown')))
    if subnet['VpcId'] != vpc['VpcId']:
        raise SetupError(tr('Subnet {0} belongs to VPC {1}. Choose a subnet in the deployment VPC {2}.',
                            subnet['SubnetId'], subnet['VpcId'], vpc['VpcId']))
    validate_vpc(aws, vpc)
    if subnet['AvailableIpAddressCount'] < min_ips:
        raise SetupError(tr('Subnet {0} has {1} free IP addresses. The selected resources need at least {2}. Choose another subnet with enough free addresses.',
                            subnet['SubnetId'], subnet['AvailableIpAddressCount'], min_ips))
    return {'dns': 'passed', 'freeIPs': subnet['AvailableIpAddressCount'],
            'connectivity': 'not checked; requirements require user confirmation'}


def validate_console_sg(group, vpc_id, source):
    group_id = group['GroupId']
    if group['VpcId'] != vpc_id:
        raise SetupError(tr('Console security group {0} belongs to VPC {1}. Select a security group in the Console VPC {2}.',
                            group_id, group['VpcId'], vpc_id))
    from candidate_filter import coverage
    missing = [str(port) for port in (22, 8080) if not coverage(group['IpPermissions'], port, source)[1]]
    if missing:
        raise SetupError(tr('Console security group {0} lacks an IPv4 inbound rule from {1} for TCP ports {2}. Console access could fail. Select another group with those rules, or ask your network administrator to add the rules and select this group again.',
                            group_id, source, ', '.join(missing)))
    return {'ingress': 'selected source covers TCP 22 and 8080', 'egress': 'requirements require user confirmation', 'connectivity': 'not verified'}


def ec2_trust(role):
    if not isinstance(role.get('AssumeRolePolicyDocument'), dict):
        return None
    statements = role['AssumeRolePolicyDocument'].get('Statement')
    if isinstance(statements, dict):
        statements = [statements]
    if not isinstance(statements, list) or not all(isinstance(s, dict) for s in statements):
        return None

    def allows(s):
        principal = s.get('Principal', {})
        services = principal.get('Service', []) if isinstance(principal, dict) else []
        actions = s.get('Action', [])
        return (isinstance(services, (str, list)) and isinstance(actions, (str, list))
                and s.get('Effect') == 'Allow' and
                'ec2.amazonaws.com' in ([services] if isinstance(services, str) else services) and
                'sts:AssumeRole' in ([actions] if isinstance(actions, str) else actions))
    return any(allows(s) for s in statements)


def validate_role(aws, role, show=None):
    name = role['RoleName']
    profiles = aws.read('iam', 'list-instance-profiles-for-role', '--role-name', name)['InstanceProfiles']
    if not profiles:
        raise SetupError(
            tr('IAM role {0} has no Instance Profile. EC2 uses the profile to load the role. Select a role with a profile, or ask your IAM administrator to add this role to an instance profile. When AWS lists the profile for the role, retry this step.', name),
            details=(aws_command(aws.region, 'iam', 'list-instance-profiles-for-role', '--role-name', name),),
        )
    if show and len(profiles) > 1:
        show(tr('AWS returned {0} instance profiles. CMP uses the first returned profile for this role ({1}). A new EC2 Console also uses this ARN.',
                len(profiles), profiles[0]['Arn']))
    if not ec2_trust(role):
        raise SetupError(
            tr('The trust policy of IAM role {0} needs an explicit Allow for ec2.amazonaws.com to use sts:AssumeRole. Select an EC2-compatible role, or ask your IAM administrator to review the trust policy before retrying.', name),
            details=(aws_command(aws.region, 'iam', 'get-role', '--role-name', name, '--query', 'Role.AssumeRolePolicyDocument'),),
        )
    # Conditions, explicit deny, SCP, boundaries remain manual review, not an effective-permission test.
    return profiles[0]


def write_private(path, value, *, track=True):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(value if isinstance(value, str) else json.dumps(value, indent=2) + '\n')
    paths = _generated_paths.get()
    if paths is not None and track:
        paths.add(path.absolute())


def received_script_command(name):
    """Build a copyable command for a script moved to an unknown directory."""
    runner = (
        'printf "%s\\n" "$2" >&2; IFS= read -r path || exit 1; '
        'if [[ $path != /* || ${path##*/} != "$1" || ! -f $path ]]; then '
        'printf "%s\\n" "$3" >&2; exit 1; fi; exec bash "$path"'
    )
    return shlex.join([
        'bash', '-c', runner, 'bash', name,
        tr('Paste the full path to {0} and press Enter.', name),
        tr('Script not found. Copy the absolute path to {0} and run the command again.', name),
    ])


def render(value, bindings):
    if isinstance(value, str):
        if value in bindings:
            return bindings[value]
        for key, replacement in bindings.items():
            if isinstance(replacement, str):
                value = value.replace(key, replacement)
        if re.search(r'<[^>]+>', value):
            raise SetupError(tr('The wizard could not finish building the IAM policy because a required resource setting is missing. Review earlier resource selections, then regenerate. If it repeats, share this parameter with AutoMQ support: {0}', value))
        return value
    if isinstance(value, list):
        result = []
        for v in value:
            r = render(v, bindings)
            result.extend(r if isinstance(r, list) else [r])
        return result
    if isinstance(value, dict):
        return {k: render(v, bindings) for k, v in value.items()}
    return value


def combine(modules, selected, bindings):
    result = {'Version': '2012-10-17', 'Statement': []}
    for key in selected:
        result['Statement'].extend(render(copy.deepcopy(modules[key]['Statement']), bindings))
    sids = [s['Sid'] for s in result['Statement']]
    if len(sids) != len(set(sids)) or any(not s['Resource'] for s in result['Statement']):
        raise SetupError(tr('The wizard stopped generating IAM files because the policy has duplicate statements or an empty resource scope. Review your resource selections. If it repeats, ask AutoMQ support to review the policy template before applying any generated files.'))
    return result


def iam_values(value):
    return value if isinstance(value, list) else [value]


def single_or_list(values):
    return values[0] if len(values) == 1 else values


def group_policy_by_service(policy):
    """Merge along one dimension at a time, preserving each action/resource grant."""
    def merge_field(statements, field):
        groups = {}
        for statement in statements:
            fixed = {k: v for k, v in statement.items() if k != field}
            key = json.dumps(fixed, sort_keys=True)
            groups.setdefault(key, set()).update(iam_values(statement[field]))
        return [{**json.loads(key), field: single_or_list(sorted(groups[key]))} for key in sorted(groups)]

    by_service = {}
    for statement in policy['Statement']:
        scope = {k: v for k, v in statement.items() if k not in ('Sid', 'Action')}
        scope['Resource'] = single_or_list(sorted(set(iam_values(scope['Resource']))))
        if 'Condition' in scope:
            scope['Condition'] = {
                operator: {key: single_or_list(sorted(iam_values(value), key=json.dumps))
                           for key, value in operands.items()}
                for operator, operands in scope['Condition'].items()
            }
        for action in iam_values(statement['Action']):
            service = action.split(':', 1)[0]
            by_service.setdefault(service, []).append({**scope, 'Action': action})

    result = []
    for service in sorted(by_service):
        statements = by_service[service]
        while True:
            by_scope = merge_field(statements, 'Action')
            by_actions = merge_field(by_scope, 'Resource')
            if len(by_actions) == len(by_scope):
                break
            statements = by_actions
        for statement in by_scope:
            result.append({'Effect': statement.pop('Effect'), 'Action': statement.pop('Action'),
                           'Resource': statement.pop('Resource'), **statement})
    return {**policy, 'Statement': result}


def split_policy(policy, limit=6144):
    def fits(statements):
        return len(json.dumps({**policy, 'Statement': statements}, separators=(',', ':'))) <= limit

    def split_oversized(statement):
        if fits([statement]):
            yield statement
            return
        # A grouped statement may itself exceed the quota. Each half retains
        # exactly the same conditions and the other dimension of the grant.
        for field in ('Action', 'Resource'):
            values = iam_values(statement[field])
            if len(values) > 1:
                middle = len(values) // 2
                for half in (values[:middle], values[middle:]):
                    yield from split_oversized({**statement, field: single_or_list(half)})
                return
        raise SetupError(tr('The wizard could not generate an IAM policy within the managed policy size limit. Review the selected resources with your IAM administrator and ask AutoMQ support to check the generated permission scope.'))

    parts, current = [], []
    for statement in policy['Statement']:
        for piece in split_oversized(statement):
            if current and not fits([*current, piece]):
                parts.append({**policy, 'Statement': current})
                current = []
            current.append(piece)
    if current:
        parts.append({**policy, 'Statement': current})
    return parts


def policies(state, *, phased=False):
    from permission_groups import policy_parts

    account, region = state['account'], state['home']['region']
    prefix = f'arn:aws:ec2:{region}:{account}:'
    public_dns = state.get('dns_mode') == 'public'
    tls_enabled = 'tls' in state.get('transport', [])
    ec2_brokers = state.get('deploy_type') != 'K8S'
    deferred = state.get('terraform_groups', {})
    managed_broker_sg = ec2_brokers and not state.get('cluster_security_groups') and 'cluster-sg' not in deferred
    filesystem = state.get('filesystem') or {}
    managed_sg = managed_broker_sg or (bool(filesystem) and not filesystem.get('securityGroups') and 'fs-sg' not in deferred)
    managed_resource_types = ['instance', 'volume', 'key-pair', 'launch-template']
    if managed_sg:
        managed_resource_types.append('security-group')
    pending_zone = bool(state['zone'].get('terraform_owner'))
    zone_id = None if pending_zone else state['zone']['Id'].split('/')[-1]
    bindings = {
        '<account-id>': account, '<region>': region,
        '<ops-bucket>': state['home']['opsBucket']['bucketName'],
        '<data-bucket>': state.get('data_bucket') or 'automq-data-*', '<zone-id>': zone_id,
        '<private-zone-id>': zone_id,
        '<vpc-arn>': prefix + 'vpc/' + state['vpc']['VpcId'],
        '<compute-subnet-arn>': [prefix + 'subnet/' + x['SubnetId'] for x in state.get('subnets', [state['subnet']])],
        '<user-security-group-arn>': [prefix + 'security-group/' + x['GroupId'] for x in state.get('cluster_security_groups', [])],
        '<cluster-role-arn>': state['cluster_role']['Arn'],
        '<tls-assume-role-arn>': state['cluster_role']['Arn'],
        '<managed-ec2-resource-arn>': [prefix + k + '/*' for k in managed_resource_types],
        '<attached-policy-arn>': state.get('attached_policies', []),
    }
    if state.get('eks'):
        bindings.update({'<eks-cluster-arn>': state['eks']['arn'], '<eks-name>': state['eks']['name']})
    if public_dns and state.get('public_dns'):
        bindings.update({'<home-dns-role-arn>': state['public_dns']['crossAccountRole'], '<tls-assume-role-arn>': state['public_dns']['crossAccountRole']})
    if state.get('metrics', {}).get('prometheusArn'):
        bindings['<amp-workspace-arn>'] = state['metrics']['prometheusArn']
    cluster_modules = json.loads((TEMPLATES / 'cluster-policy-modules.json').read_text())
    cluster_keys = ['base', 'eks-volumes' if state.get('deploy_type') == 'K8S' else 'ec2-volumes']
    # CMP checks for AssumeRole on TLS clusters, including Private DNS. Scope
    # Private DNS to the selected role and keep its existing trust policy.
    if public_dns or tls_enabled:
        cluster_keys.append('TlsAssumeRole')
    # CMP requires these actions on the cluster role when validating TLS.
    if not pending_zone and (not public_dns or tls_enabled):
        cluster_keys.append('TlsDns')
    if state.get('metrics', {}).get('prometheusArn'): cluster_keys.append('amp')
    cluster = combine(cluster_modules, cluster_keys, bindings)
    for statement in cluster['Statement']:
        if not state.get('data_bucket') and statement['Sid'] in ['DataBucketList', 'DataObjects']:
            statement['Condition'] = {'StringEquals': {'s3:ResourceAccount': account}}
    cluster = group_policy_by_service(cluster)
    policy_prefix = f'arn:aws:iam::{account}:policy/automq-setup-{state["name"]}'
    generated = [f'{policy_prefix}-cluster-role-{i}'
                 for i, _ in enumerate(policy_parts(cluster, phased=phased), 1)]
    # CMP reads every managed policy attached to Console Role during browser initialization.
    generated.append(f'{policy_prefix}-console-role-*')
    bindings['<attached-policy-arn>'] = sorted(set(bindings['<attached-policy-arn>'] + generated))
    console_modules = json.loads((TEMPLATES / 'console-policy-modules.json').read_text())
    console_keys = ['base', 'ops-cross-account', 'discovery',
                    'data-existing' if state.get('data_bucket') else 'data-managed',
                    'dns-public' if state.get('dns_mode') == 'public' else 'dns-private', 'pricing']
    if state.get('deploy_type') == 'K8S':
        console_keys.append('eks')
    else:
        console_keys += ['ec2', 'asg', 'ec2-tags']
        if not managed_broker_sg:
            ec2 = console_modules['ec2']
            ec2['Statement'] = [s for s in ec2['Statement'] if s['Sid'] != 'UseManagedSecurityGroups']
        if not managed_sg:
            for statement in console_modules['ec2-tags']['Statement']:
                if statement['Sid'] == 'TagEC2DuringCreate':
                    statement['Condition']['StringEquals']['ec2:CreateAction'].remove('CreateSecurityGroup')
    if managed_sg:
        console_keys.append('managed-sg')
    if state.get('filesystem'):
        console_keys.append('efs' if state['filesystem']['fileSystemType'] == 'EFS_PROVISIONED' else 'fsx')
    if state.get('deploy_type') == 'K8S' and 'managed-sg' in console_keys:
        sg_tags = copy.deepcopy(console_modules['ec2-tags'])
        sg_tags['Statement'] = [x for x in sg_tags['Statement'] if x['Sid'] != 'TagNetworkInterfaceDuringRun']
        for statement in sg_tags['Statement']:
            statement['Resource'] = [prefix + 'security-group/*']
            if statement['Sid'] == 'TagEC2DuringCreate':
                statement['Condition']['StringEquals']['ec2:CreateAction'] = 'CreateSecurityGroup'
        console_modules['eks-sg-tags'] = sg_tags
        console_keys.append('eks-sg-tags')
    if pending_zone:
        # The dns root emits the exact supplemental statements once AWS assigns the ID.
        console_keys.remove('dns-private')
    role = state.get('console_role', {})
    if 'efs' in console_keys and (role.get('eks_managed') or role.get('terraform_managed')):
        # CreateMountTarget passes no ENI tags. Check the VPC on the subnet at
        # creation and on the ENI at deletion. Shared subnets and SGs may have another owner.
        eni = prefix + 'network-interface/*'
        network = f'arn:aws:ec2:{region}:*:'
        vpc = {'ArnLike': {'ec2:Vpc': network + 'vpc/' + state['vpc']['VpcId']}}
        rules = console_modules['efs']['Statement']
        # CreateFileSystem does not support a resource ARN. Keep the required vendor tag.
        filesystem_create = next(rule for rule in rules if rule['Sid'] == 'CreateEFS')
        filesystem_create['Condition']['StringEquals']['aws:RequestedRegion'] = region
        create = next(rule for rule in rules if rule['Sid'] == 'EFSMountTargetENI')
        create.update(Action=['ec2:CreateNetworkInterface'], Resource=[eni, network + 'security-group/*'])
        rules.extend([
            dict(Sid='EFSMountTargetSubnet', Effect='Allow', Action=['ec2:CreateNetworkInterface'],
                 Resource=[network + 'subnet/*'], Condition=vpc),
            dict(Sid='EFSRemoveMountTargetENI', Effect='Allow', Action=['ec2:DeleteNetworkInterface'],
                 Resource=[eni], Condition=vpc),
        ])
    console = combine(console_modules, console_keys, bindings)
    from eks_console_rbac import local_console
    if local_console(state):
        for item in console['Statement']:
            if isinstance(item['Action'], list):
                item['Action'] = [a for a in item['Action'] if a not in
                                  ('eks:ListAccessEntries', 'eks:DescribeAccessEntry', 'eks:ListAssociatedAccessPolicies')]
        console['Statement'] = [item for item in console['Statement'] if item['Action']]
    console = group_policy_by_service(console)
    if role.get('eks_managed'):
        roles = [state[k + '_role']['Arn'] for k in ('cluster', 'console')]
        kept = []
        for statement in console['Statement']:
            actions = statement['Action']
            if actions == 'iam:GetInstanceProfile' or 'iam:GetPolicy' in actions:
                continue
            if 'iam:GetRole' in actions:
                statement['Resource'] = roles
            if actions == 'iam:GetOpenIDConnectProvider':
                if 'irsa' not in (state.get('cluster_binding'), state.get('console_binding')):
                    continue
                issuer = state['eks']['identity']['oidc']['issuer'].removeprefix('https://')
                statement['Resource'] = f'arn:aws:iam::{account}:oidc-provider/{issuer}'
            kept.append(statement)
        # CMP 8.4.19 checks both action names at sign-in, even with inline
        # policies and no EC2 profile. Scope each read to the dedicated name.
        for action, kind in (('iam:GetPolicy', 'policy'), ('iam:GetInstanceProfile', 'instance-profile')):
            kept.append(dict(Effect='Allow', Action=action,
                             Resource=f"arn:aws:iam::{account}:{kind}/{role['RoleName']}"))
        console['Statement'] = kept
    if state.get('console_role', {}).get('terraform_managed'):
        # Grant policy inspection only for the selected roles and their exact policies.
        statements = []
        for statement in console['Statement']:
            actions = statement['Action']
            if actions == 'iam:GetInstanceProfile':
                statement['Resource'] = [state[k + '_role_profile']['Arn'] for k in ('cluster', 'console')]
            elif 'iam:GetRole' in actions:
                statement['Resource'] = [state[k + '_role']['Arn'] for k in ('cluster', 'console')]
            elif 'iam:GetPolicy' in actions:
                if not state.get('attached_policies'):
                    continue
                statement['Resource'] = sorted(set(state['attached_policies']))
            statements.append(statement)
        policy_name = state['console_role']['RoleName'] + '-compute'
        statements.append(dict(Effect='Allow', Action=['iam:GetPolicy', 'iam:GetPolicyVersion'],
                               Resource=f'arn:aws:iam::{account}:policy/{policy_name}'))
        console['Statement'] = statements
    return cluster, console


def request_body(state):
    from model import request
    return request(state)


def aws_command(region, service, op, *args):
    return shlex.join(['aws', service, op, '--region', region, '--no-cli-pager', *args])


def tags(deployment, purpose):
    return [{'Key': k, 'Value': v} for k, v in {
        'automq-product': 'automq', 'automq-origin': 'setup-command',
        'automq-deployment': deployment, 'automq-purpose': purpose}.items()]


def ec2_role_trust():
    return {'Version': '2012-10-17', 'Statement': [{'Effect': 'Allow', 'Principal': {'Service': 'ec2.amazonaws.com'},
                                                  'Action': 'sts:AssumeRole'}]}


def role_commands(directory, region, deployment, purpose):
    name = f'automq-setup-{deployment}-{purpose}'
    write_private(directory / f'{purpose}-trust.json', ec2_role_trust())
    write_private(directory / f'{purpose}-tags.json', tags(deployment, purpose))
    lines = ['#!/usr/bin/env bash', 'set -euo pipefail', 'cd -- "$(dirname -- "$0")"',
             '# Create an IAM role that EC2 can assume, then wait for IAM to return it.',
             aws_command(region, 'iam', 'create-role', '--role-name', name, '--assume-role-policy-document', f'file://{purpose}-trust.json', '--tags', f'file://{purpose}-tags.json'),
             aws_command(region, 'iam', 'wait', 'role-exists', '--role-name', name),
             '# Create the instance profile through which EC2 uses the role.',
             aws_command(region, 'iam', 'create-instance-profile', '--instance-profile-name', name, '--tags', f'file://{purpose}-tags.json'),
             aws_command(region, 'iam', 'add-role-to-instance-profile', '--instance-profile-name', name, '--role-name', name)]
    path = directory / f'prepare-{purpose}.sh'
    write_private(path, '\n'.join(lines) + '\n')
    return path


def private_zone_name(state):
    return f'{state["name"]}.automq.internal'


def private_zone_reference(region, state):
    return f'automq-setup-{state["account"]}-{region}-{state["vpc"]["VpcId"]}-{state["name"]}'


def private_zone_create_args(region, state):
    return ('--name', private_zone_name(state), '--vpc', f'VPCRegion={region},VPCId={state["vpc"]["VpcId"]}',
            '--caller-reference', private_zone_reference(region, state), '--hosted-zone-config', 'PrivateZone=true')


def private_zone_tags(name):
    return [f'Key={tag["Key"]},Value={tag["Value"]}' for tag in tags(name, 'private-dns')]


def zone_execution_policy(state, *, zone_id=None):
    region, vpc = state['home']['region'], state['vpc']['VpcId']
    zone_arn = f'arn:aws:route53:::hostedzone/{zone_id or "*"}'
    statements = [{'Effect': 'Allow', 'Action': ['route53:ChangeTagsForResource'], 'Resource': zone_arn}]
    if zone_id is None:
        vpc_condition = {'ForAnyValue:StringEquals': {'route53:VPCs': f'VPCId={vpc},VPCRegion={region}'}}
        statements[:0] = [
            {'Effect': 'Allow', 'Action': ['route53:CreateHostedZone'], 'Resource': '*',
             'Condition': vpc_condition},
            {'Effect': 'Allow', 'Action': ['route53:AssociateVPCWithHostedZone'], 'Resource': zone_arn,
             'Condition': vpc_condition},
            {'Effect': 'Allow', 'Action': ['ec2:DescribeVpcs', 'ec2:DescribeRegions'], 'Resource': '*',
             'Condition': {'StringEquals': {'aws:RequestedRegion': region}}},
        ]
    return {'Version': '2012-10-17', 'Statement': statements}


def zone_commands(directory, state, *, zone_id=None):
    region = state['home']['region']
    account_command = aws_command(region, 'sts', 'get-caller-identity', '--query', 'Account', '--output', 'text')
    lines = ['#!/usr/bin/env bash', 'set -euo pipefail', f'ACCOUNT=$({account_command})',
             f'if [ "$ACCOUNT" != {shlex.quote(state["account"])} ]; then',
             '  printf "Expected AWS account %s, got %s. Switch AWS credentials and retry.\\n" '
             + shlex.quote(state['account']) + ' "$ACCOUNT" >&2', '  exit 1', 'fi']
    if zone_id:
        lines.append(f'SETUP_ZONE_ID={shlex.quote(zone_id)}')
    else:
        cmd = aws_command(region, 'route53', 'create-hosted-zone', *private_zone_create_args(region, state),
                          '--query', 'HostedZone.Id', '--output', 'text')
        lines.append(f'SETUP_ZONE_ID=$({cmd})')
    lines.append('printf "%s\\n" "$SETUP_ZONE_ID"')
    tag = aws_command(region, 'route53', 'change-tags-for-resource', '--resource-type', 'hostedzone')
    lines.append(tag + ' --resource-id "${SETUP_ZONE_ID##*/}" --add-tags ' + shlex.join(private_zone_tags(state['name'])))
    path = directory / 'prepare-private-zone.sh'
    write_private(path, '\n'.join(lines) + '\n')
    return path


def new_api_credentials():
    alphabet = string.ascii_letters + string.digits
    return {'accessKey': ''.join(secrets.choice(alphabet) for _ in range(16)),
            'secretKey': ''.join(secrets.choice(alphabet) for _ in range(32))}


def create_command(directory, state):
    from cleanup import CLEANUP_ENTRY
    from deployment_files import wizard_command
    from deployment_layout import section_directory
    from i18n import current_language

    cluster = section_directory(directory, 'cluster')
    credentials_directory = section_directory(directory, 'credentials')
    credentials = state.get('api_credentials') or {'accessKey': 'REPLACE_CMP_ACCESS_KEY', 'secretKey': 'REPLACE_CMP_SECRET_KEY'}
    write_private(credentials_directory / 'cmp-credentials.json', credentials)
    signer = (Path(__file__).parent / 'cmp_sign.py').read_text()
    write_private(directory / 'cmp_sign.py', signer)
    if cluster == directory:
        write_private(directory / 'cmp-sign.py', signer)
    write_private(directory / 'cleanup.py', (Path(__file__).parent / 'cleanup.py').read_text())
    write_private(directory / 'deployment_operation.py', (Path(__file__).parent / 'deployment_operation.py').read_text())
    write_private(directory / CLEANUP_ENTRY, {'command': wizard_command(), 'language': current_language()})
    write_private(directory / 'cleanup.sh', '#!/usr/bin/env bash\nset -euo pipefail\numask 077\ncd -- "$(dirname -- "$0")"\nexec python3 cleanup.py "$@"\n')
    signer_path = 'cmp-sign.py' if cluster == directory else '../records/cmp_sign.py'
    credentials_path = 'cmp-credentials.json' if cluster == directory else '../credentials/cmp-credentials.json'
    write_private(cluster / 'generate-curl.sh', '\n'.join([
        '#!/usr/bin/env bash', 'set -euo pipefail', 'umask 077',
        'bundle=$(cd -- "$(dirname -- "$0")" && pwd -P)',
        *(['cd -- "$bundle"'] if cluster == directory else []),
        '[ "$#" -eq 2 ] || { echo "Usage: bash generate-curl.sh CONSOLE_URL NEW_OUTPUT_DIRECTORY"; exit 1; }',
        f'exec python3 "$bundle/{signer_path}" "$1" --request "$bundle/cluster-request.json" '
        f'--credentials "$bundle/{credentials_path}" --output "$2"', '',
    ]))


def export(directory, state, *, native_only=False):
    from deployment_layout import bundle_root, section_directory
    from saved_summary import extra_summary_settings
    cluster, console = policies(state)
    request = request_body(state)
    security = request['features']['security']
    test_ca_file = None
    from certificates import using_test_tls
    if state.get('local_test_tls') and not using_test_tls(state):
        raise SetupError(tr('The test certificates no longer match your selection. Return to Server certificate and choose again.'))
    if state.get('local_test_tls') and state.get('dns_mode') == 'private' and 'tls' in state.get('transport', []):
        from certificates import LOCAL_TEST_CA_FILE

        test_ca_file = LOCAL_TEST_CA_FILE
        write_private(bundle_root(directory) / test_ca_file, security['certificateAuthority'])
    write_private(section_directory(directory, 'cluster') / 'cluster-request.json', request)
    if request['spec'].get('scheduleSpec'):
        from eks import kafka_scheduling_artifact

        kafka_scheduling_artifact(state, schedule_spec=request['spec']['scheduleSpec']).write(directory)
    console_kubeconfig = {}
    if state.get('console_eks'):
        from eks import kubeconfig_name
        console_kubeconfig['consoleKubeconfig'] = kubeconfig_name(state['console_eks'])
        if state.get('console_namespace'):
            console_kubeconfig['consoleNamespace'] = state['console_namespace']
    write_private(directory / 'review.json', {
        'name': state['name'], 'environmentId': state['home']['environmentId'], 'account': state['account'],
        'region': state['home']['region'], 'vpc': state['vpc']['VpcId'], 'subnet': state['subnet']['SubnetId'],
        'deployType': state.get('deploy_type', 'IAAS'), 'wal': state.get('wal', 'EBSWAL'),
        'nodeCount': state.get('node_count', 3), 'filesystem': state.get('filesystem'),
        'listeners': state.get('listeners'), 'eks': state.get('eks', {}).get('name'),
        'sizingMode': state.get('sizing_mode'), 'peakBytesInMiBps': state.get('peak'),
        'peakBytesOutMiBps': state.get('read_peak'), 'peakReplayBytesOutMiBps': state.get('replay_peak'),
        'dnsZone': state['zone'].get('Id'),
        'clusterRole': state['cluster_role']['Arn'], 'consoleRole': state['console_role']['Arn'],
        'consoleMode': state.get('console_mode'), 'consoleDeploy': state.get('console_deploy'),
        'configurationSummary': extra_summary_settings(state),
        **({'localTestCaFile': test_ca_file} if test_ca_file else {}),
        'consoleEksArn': state.get('console_eks', {}).get('arn'),
        **({'consoleAccess': state['console_web_access']} if 'console_web_access' in state else {}),
        **({'consoleStorage': state['console_efs']} if 'console_efs' in state else {}),
        **console_kubeconfig,
        'network': state['network'], 'vpcServiceAccess': state.get('service_access'), 'policyReview': 'user-confirmed',
        **({'configurationMode': state['configuration_mode']} if 'configuration_mode' in state else {}),
        **({'manualVerification': {'status': 'operator-attested', 'checklist': 'manual-verification/README.md',
                                    'resources': list(state['manual_confirmations'])}}
           if state.get('manual_confirmations') else {}),
        'cloudDeployment': 'snapshot before deployment', 'submission': 'Terraform' if native_only else 'sign locally, then submit from the wizard or transfer the signed bundle to a machine that reaches Console',
    })
    if native_only:
        if state.get('api_credentials'):
            write_private(section_directory(directory, 'credentials') / 'cmp-credentials.json', state['api_credentials'])
        for name, policy in (('cluster', cluster), ('console', console)):
            write_private(bundle_root(directory) / 'iam' / (name + '-permissions.json'), policy)
        return ()
    scripts = write_role_authorizations(directory, state, (cluster, console)) if bundle_root(directory) == directory else ()
    create_command(directory, state)
    return scripts


def write_role_authorizations(directory, state, documents, *, policy_prefix=None):
    policy_prefix = policy_prefix or f'automq-setup-{state["name"]}'
    scripts = []
    for purpose, policy in zip(('cluster-role', 'console-role'), documents):
        write_private(directory / f'{purpose}-policy.json', policy)
        commands = ['#!/usr/bin/env bash', 'set -euo pipefail', 'cd -- "$(dirname -- "$0")"',
                    '# Create each generated managed policy and attach it to the selected IAM role.']
        role = state['cluster_role' if purpose == 'cluster-role' else 'console_role']['RoleName']
        for index, part in enumerate(split_policy(policy), 1):
            file = f'{purpose}-policy-{index}.json'
            write_private(directory / file, part)
            # Per-run names avoid overwriting or detaching historical policies.
            pname = f'{policy_prefix}-{purpose}-{index}'
            commands += ['SETUP_POLICY_ARN=$(' + aws_command(state['home']['region'], 'iam', 'create-policy',
                '--policy-name', pname, '--policy-document', f'file://{file}', '--tags', json.dumps(tags(state['name'], purpose)),
                '--query', 'Policy.Arn', '--output', 'text') + ')',
                aws_command(state['home']['region'], 'iam', 'attach-role-policy', '--role-name', role) + ' --policy-arn "$SETUP_POLICY_ARN"']
        path = directory / f'authorize-{purpose}.sh'
        write_private(path, '\n'.join(commands) + '\n')
        scripts.append(path)
    return scripts


def identity_prerequisite_notes(methods):
    if 'pod' in methods:
        yield tr('If needed, install the EKS Pod Identity Agent for the selected service accounts.')
    if 'irsa' in methods:
        yield tr('If needed, configure the IAM OIDC provider for the selected EKS clusters.')


def export_preparation(directory, state, *, reviewed_policies=None, policy_prefix=None, checked_scheduling=None,
                       phased=None):
    from deployment_layout import bundle_root
    from permission_groups import policy_parts
    from deployment_preparation import (ADMIN_POLICY, PLAN_FILE, PLAN_VERSION, RESULT_FILE, dns_check_command,
                                        private_dns_target, receipt_for, scheduling_inputs)
    from eks import SERVICE_ACCOUNT_YAML, binding_commands, service_account_yaml
    from policy_review import role_review
    from resources import script

    bundle = directory / 'deployment-preparation'
    region, account = state['home']['region'], state['account']
    eks = state.get('eks') if state.get('deploy_type') == 'K8S' else None
    access_cluster = {'name': eks['name'], 'arn': eks['arn'], 'policyArn': ADMIN_POLICY,
                      'accessScope': 'type=cluster'} if eks else None

    def policy_file(purpose, filename, document):
        path = bundle / purpose / filename
        write_private(path, document)
        return {'file': path.relative_to(bundle).as_posix(), 'sha256': sha256(path.read_bytes()).hexdigest()}

    policy_prefix = policy_prefix or f'automq-setup-{state["name"]}'
    if phased is None:
        phased = bundle_root(directory) != directory
    documents = policies(state, phased=phased) if reviewed_policies is None else reviewed_policies
    roles = []
    review_links = []
    for purpose, key, policy in zip(('cluster-role', 'console-role'), ('cluster_role', 'console_role'), documents):
        role = state[key]
        name, arn = role['RoleName'], role['Arn']
        trust_policy = role['AssumeRolePolicyDocument']
        if isinstance(trust_policy, str):
            trust_policy = json.loads(trust_policy if trust_policy.lstrip().startswith('{') else unquote(trust_policy))
        trust_file = policy_file(purpose, 'trust-policy.json', trust_policy)
        prepared_policies = []
        for index, (phase, part) in enumerate(policy_parts(policy, phased=phased), 1):
            policy_name = f'{policy_prefix}-{purpose}-{index}'
            entry = {'name': policy_name, 'arn': f'arn:aws:iam::{account}:policy/{policy_name}',
                     'document': policy_file(purpose, f'policy-{index}.json', part)}
            if phase:
                entry['phase'] = phase
            prepared_policies.append(entry)
        row = {'name': name, 'arn': arn, 'trust': trust_file,
               'create': role.get('create_on_prepare', False), 'policies': prepared_policies,
               'tags': tags(state['name'], purpose)}
        if key + '_profile' in state:
            profile = state[key + '_profile']
            field = 'instanceProfile' if row['create'] else 'existingInstanceProfile'
            arn_profile = profile['Arn']
            row[field] = {'name': profile.get('InstanceProfileName') or arn_profile.rsplit('/', 1)[-1], 'arn': arn_profile}
        binding = state.get('workload_bindings', {}).get(purpose)
        if binding:
            cluster, namespace, service_account, method = binding
            path = binding_commands(bundle, state, cluster, namespace, service_account, method, role, purpose)
            manifest = service_account_yaml(namespace, service_account, arn if method == 'irsa' else None)
            write_private(bundle / purpose / SERVICE_ACCOUNT_YAML, manifest + '\n')
            row['binding'] = {'cluster': {'name': cluster['name'], 'arn': cluster['arn']}, 'script': path.name,
                              'target': f'{cluster["name"]} · {namespace}/{service_account}', 'method': method,
                              'namespace': namespace, 'serviceAccount': service_account}
            if method == 'irsa':
                row['binding']['issuer'] = cluster['identity']['oidc']['issuer']
            else:
                evidence = state.get(('automq-eks' if purpose == 'cluster-role' else 'console-eks') + '_evidence', {})
                agent = next((item['status'] for item in evidence.get('daemonsets', {}).get('items', [])
                              if item['metadata']['name'] == 'eks-pod-identity-agent'), None)
                if agent is not None:
                    row['binding']['observedAgentReady'] = (agent.get('numberReady', 0) > 0 and
                                                            agent.get('numberReady') == agent.get('desiredNumberScheduled'))
        roles.append(row)
        is_console = purpose == 'console-role'
        label = 'AutoMQ Console' if is_console else 'AutoMQ Cluster'
        write_private(bundle / purpose / 'README.md', role_review(
            label, row, access_cluster if is_console else None))
        links = [f'[{label}]({purpose}/README.md) · `{arn}`']
        links.extend(f'[`{Path(entry["document"]["file"]).name}`]({entry["document"]["file"]})'
                     for entry in prepared_policies)
        review_links.append('- ' + ' · '.join(links))
    plan = {'version': PLAN_VERSION, 'account': account, 'region': region, 'roles': roles,
            'accessCluster': access_cluster}
    zone_id = (state.get('zone') or {}).get('Id')
    if zone_id and state.get('dns_mode') != 'public':
        plan['privateDns'] = private_dns_target({'dnsZone': zone_id, 'vpc': state['vpc']['VpcId']})
    if eks and state.get('capacity_mode') == 'managed':
        checked_scheduling = scheduling_inputs(request_body(state)['spec'], state['nodegroup']['nodegroupName'])
    if checked_scheduling:
        plan['eksScheduling'] = checked_scheduling
    write_private(bundle / PLAN_FILE, plan)
    write_private(bundle / 'deployment_preparation.py',
                  (Path(__file__).parent / 'deployment_preparation.py').read_text())
    write_private(bundle / 'deployment_operation.py',
                  (Path(__file__).parent / 'deployment_operation.py').read_text())
    write_private(bundle / 'readiness_wait.py', (Path(__file__).parent / 'readiness_wait.py').read_text())
    command = script(bundle, 'prepare-deployment.sh', [
        '# Review README.md and the role policy files before running this command.',
        '# The runner verifies the policy files and checks the AWS account first.',
        '# It prepares missing IAM and EKS permissions, then writes the preparation result.',
        'exec python3 deployment_preparation.py',
    ])
    script(bundle, 'verify-deployment.sh', ['exec python3 deployment_preparation.py --verify-only'])
    instructions = [
        '# ' + tr('Prepare the AutoMQ deployment'),
        '',
        tr('AWS account: {0} · Region: {1}', account, region),
        '',
        '## ' + tr('Review permissions'),
        '',
        tr('Each permissions JSON file can be copied directly into the IAM policy editor. The preparation script uses these same files.'),
        '',
        *review_links,
        '',
    ]
    if roles[0]['arn'] == roles[1]['arn']:
        instructions.extend([tr('Both components use the same IAM role. Review both sets of policies together for that role.'), ''])
    instructions += [
        tr('{0} records the execution targets, policy file paths and checksums.', f'[{PLAN_FILE}]({PLAN_FILE})'),
        '',
        '## ' + tr('Deployment changes'),
        '',
        tr('The preparation script performs the IAM and EKS changes listed below.'),
        '',
    ]
    bindings = [row['binding'] for row in roles if 'binding' in row]
    for binding in bindings:
        method = 'EKS Pod Identity' if binding['method'] == 'pod' else 'IRSA'
        instructions.append('- ' + tr('Bind {0} using {1}.', binding['target'], method))
    instructions.extend('- ' + note for note in identity_prerequisite_notes({binding['method'] for binding in bindings}))
    instructions.append('- ' + tr('Verify both IAM roles, create the roles marked for creation, and apply the listed policies.'))
    if any('instanceProfile' in row for row in roles):
        instructions.append('- ' + tr('Create any missing EC2 instance profiles listed above, then attach the corresponding roles. The executor needs iam:GetInstanceProfile, iam:CreateInstanceProfile, iam:TagInstanceProfile, iam:AddRoleToInstanceProfile and iam:PassRole for these changes.'))
    if access_cluster:
        instructions.append('- ' + tr('The preparation script grants {0} cluster-wide Kubernetes administration on {1} so Console can deploy and manage Kafka.',
                                     roles[1]['arn'], access_cluster['name']))
    instructions += [
        '',
        '## ' + tr('Run deployment preparation'),
        '',
        tr('Use an AWS CLI identity with deployment permissions in the AWS account shown in this guide.'),
    ]
    if 'privateDns' in plan:
        zone = plan['privateDns']
        instructions.extend((
            '', tr('Before changing IAM or Kubernetes resources, the script uses route53:GetHostedZone to verify that private hosted zone {0} is directly associated with VPC {1} in {2}.', zone['zoneId'], zone['vpcId'], region),
            '', '```bash', shlex.join(dns_check_command(region, zone['zoneId'])), '```', '',
            tr('In the output, HostedZone.Config.PrivateZone must be true. Under VPCs, look for the target VPC ID and Region in the same entry.'),
        ))
    if bindings:
        instructions.append(tr('Run from a machine with kubectl and access to the listed EKS clusters.'))
    if checked_scheduling:
        instructions.append(tr('The script needs eks:DescribeNodegroup and Kubernetes permission to list nodes. It checks Kafka scheduling in the selected availability zones before preparing permissions.'))
    instructions += [
        '',
        tr('Run this command from any directory. When prompted, paste the full path to the script on the machine running it.'),
        '',
        '```sh',
        received_script_command(command.name),
        '```',
        '',
        tr('The command checks each item and skips matching resources. After a failure, resolve the reported item and rerun the same command.'),
        tr('If you ran this command for a colleague, send them {0} to import into the wizard.', RESULT_FILE),
    ]
    write_private(bundle / 'README.md', '\n'.join(instructions) + '\n')
    return command, receipt_for(plan)
