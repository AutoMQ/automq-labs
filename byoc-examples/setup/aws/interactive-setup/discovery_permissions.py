"""Read-only AWS discovery policy and probes for the selected wizard route."""
from __future__ import annotations

from dataclasses import dataclass
import re

from core import AWSReadError, SetupError, aws_command
from i18n import tr

CONSOLE_AMI_PARAMETER = '/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64'


@dataclass(frozen=True)
class DiscoveryRead:
    group: str
    service: str
    operation: str
    action: str
    scope: str = 'regional'
    field: str | None = None
    args: tuple[str, ...] = ()


NETWORK = (
    DiscoveryRead('network', 'ec2', 'describe-vpcs', 'ec2:DescribeVpcs', field='Vpcs',
                  args=('--no-paginate',)),
    DiscoveryRead('network', 'ec2', 'describe-vpc-attribute', 'ec2:DescribeVpcAttribute', 'vpc'),
    DiscoveryRead('network', 'ec2', 'describe-subnets', 'ec2:DescribeSubnets', field='Subnets',
                  args=('--no-paginate',)),
    DiscoveryRead('network', 'ec2', 'describe-route-tables', 'ec2:DescribeRouteTables', field='RouteTables',
                  args=('--no-paginate',)),
    DiscoveryRead('network', 'ec2', 'describe-vpc-endpoints', 'ec2:DescribeVpcEndpoints', field='VpcEndpoints',
                  args=('--no-paginate',)),
    DiscoveryRead('network', 'ec2', 'describe-security-groups', 'ec2:DescribeSecurityGroups', field='SecurityGroups',
                  args=('--no-paginate',)),
    DiscoveryRead('network', 'ec2', 'describe-availability-zones', 'ec2:DescribeAvailabilityZones',
                  field='AvailabilityZones', args=('--filters', 'Name=state,Values=available')),
)
IAM = (
    DiscoveryRead('iam', 'iam', 'list-roles', 'iam:ListRoles', 'global', 'Roles', ('--max-items', '1')),
    DiscoveryRead('iam', 'iam', 'get-role', 'iam:GetRole', 'role'),
    DiscoveryRead('iam', 'iam', 'list-attached-role-policies', 'iam:ListAttachedRolePolicies', 'role'),
)
EC2 = (
    DiscoveryRead('ec2', 'ec2', 'describe-instance-type-offerings', 'ec2:DescribeInstanceTypeOfferings',
                  field='InstanceTypeOfferings', args=('--location-type', 'availability-zone', '--max-items', '1')),
    DiscoveryRead('ec2', 'ec2', 'describe-images', 'ec2:DescribeImages', field='Images',
                  args=('--filters', 'Name=name,Values=AutoMQ-*', 'Name=state,Values=available')),
    DiscoveryRead('iam', 'iam', 'list-instance-profiles-for-role', 'iam:ListInstanceProfilesForRole', 'role'),
)
NEW_EC2_CONSOLE = (
    DiscoveryRead('ec2', 'ec2', 'describe-key-pairs', 'ec2:DescribeKeyPairs'),
    DiscoveryRead('ec2', 'ssm', 'get-parameter', 'ssm:GetParameter', 'public-ami', 'Parameter',
                  ('--name', CONSOLE_AMI_PARAMETER)),
)
EKS = (
    DiscoveryRead('network', 'ec2', 'describe-nat-gateways', 'ec2:DescribeNatGateways', field='NatGateways',
                  args=('--no-paginate',)),
    DiscoveryRead('eks', 'eks', 'list-clusters', 'eks:ListClusters', field='clusters', args=('--max-items', '1')),
    DiscoveryRead('eks', 'eks', 'describe-cluster', 'eks:DescribeCluster', 'cluster'),
    DiscoveryRead('eks', 'eks', 'list-nodegroups', 'eks:ListNodegroups', 'cluster'),
    DiscoveryRead('eks', 'eks', 'describe-nodegroup', 'eks:DescribeNodegroup', 'nodegroup'),
    DiscoveryRead('eks', 'ec2', 'describe-launch-template-versions', 'ec2:DescribeLaunchTemplateVersions'),
)
NEW_EKS_CONSOLE = (
    DiscoveryRead('network', 'ec2', 'describe-instances', 'ec2:DescribeInstances'),
)
OPTIONAL = {
    'dns': (
        DiscoveryRead('dns', 'route53', 'list-hosted-zones-by-vpc', 'route53:ListHostedZonesByVPC', 'list-vpc-zones'),
        DiscoveryRead('dns', 'route53', 'get-hosted-zone', 'route53:GetHostedZone', 'hosted-zone'),
        DiscoveryRead('dns', 'route53', 'list-tags-for-resource', 'route53:ListTagsForResource', 'hosted-zone'),
        DiscoveryRead('dns', 'route53', 'list-tags-for-resources', 'route53:ListTagsForResources', 'hosted-zone'),
    ),
    'buckets': (
        DiscoveryRead('buckets', 's3api', 'list-buckets', 's3:ListAllMyBuckets', 'global', 'Buckets'),
        DiscoveryRead('buckets', 's3api', 'get-bucket-location', 's3:GetBucketLocation', 'bucket'),
        DiscoveryRead('buckets', 's3api', 'get-bucket-tagging', 's3:GetBucketTagging', 'bucket'),
        DiscoveryRead('buckets', 's3api', 'get-bucket-lifecycle-configuration', 's3:GetLifecycleConfiguration', 'bucket'),
    ),
    'metrics': (
        DiscoveryRead('metrics', 'amp', 'list-workspaces', 'aps:ListWorkspaces', field='workspaces',
                      args=('--max-items', '1')),
        DiscoveryRead('metrics', 'amp', 'describe-workspace', 'aps:DescribeWorkspace', 'workspace'),
    ),
    'acm': (
        DiscoveryRead('acm', 'acm', 'describe-certificate', 'acm:DescribeCertificate', 'certificate'),
    ),
}


def _reads(platform, console_mode, features):
    # The default private DNS route needs to list and verify zones in the chosen VPC.
    feature_groups = set(features) if console_mode == 'software' else {'dns', *features}
    if 'bucket' in feature_groups:
        feature_groups.remove('bucket')
        feature_groups.add('buckets')
    if platform not in ('IAAS', 'K8S') or console_mode not in ('new', 'existing', 'software'):
        raise ValueError('Select a supported platform and Console mode before preparing discovery permissions.')
    if feature_groups - OPTIONAL.keys():
        raise ValueError('Select supported optional discovery groups.')
    if platform != 'K8S' or console_mode != 'new':
        feature_groups.discard('acm')
    platform_reads = (EKS + (NEW_EKS_CONSOLE if console_mode == 'new' else ()) if platform == 'K8S'
                      else EC2 + (NEW_EC2_CONSOLE if console_mode == 'new' else ()))
    iam_reads = IAM[:2] if console_mode == 'software' else IAM
    return (*NETWORK, *iam_reads, *platform_reads,
            *(read for feature, reads in OPTIONAL.items() if feature in feature_groups for read in reads))


def discovery_policy(region, platform, console_mode, *, account=None, features=()):
    """An IAM policy for config-time AWS reads. Kubernetes RBAC and deployment are separate."""
    if not isinstance(region, str) or not re.fullmatch(r'[a-z]{2}-[a-z]+-[0-9]+', region):
        raise ValueError('Use the AWS Region from the Console installation command.')
    if account is not None and (not isinstance(account, str) or not re.fullmatch(r'[0-9]{12}', account)):
        raise ValueError('Use a 12-digit AWS account ID.')
    owner = account or '*'
    resources = {
        'regional': '*',
        'global': '*',
        'vpc': f'arn:aws:ec2:{region}:{owner}:vpc/*',
        'role': f'arn:aws:iam::{owner}:role/*',
        'public-ami': f'arn:aws:ssm:{region}::parameter{CONSOLE_AMI_PARAMETER}',
        'cluster': f'arn:aws:eks:{region}:{owner}:cluster/*',
        'nodegroup': f'arn:aws:eks:{region}:{owner}:nodegroup/*',
        'hosted-zone': 'arn:aws:route53:::hostedzone/*',
        'list-vpc-zones': '*',
        'bucket': 'arn:aws:s3:::*',
        'workspace': f'arn:aws:aps:{region}:{owner}:workspace/*',
        'certificate': f'arn:aws:acm:{region}:{owner}:certificate/*',
    }
    by_scope = {}
    for read in _reads(platform, console_mode, features):
        # AWS actions with different resource types or conditions must stay separate.
        by_scope.setdefault((read.action.split(':')[0], read.scope), []).append(read.action)
    statements = []
    for (_, scope), actions in by_scope.items():
        statement = {'Effect': 'Allow', 'Action': sorted(actions), 'Resource': resources[scope]}
        if scope == 'regional':
            statement['Condition'] = {'StringEquals': {'aws:RequestedRegion': region}}
        if scope == 'list-vpc-zones':
            statement['Condition'] = {'ForAnyValue:StringLike': {'route53:VPCs': f'VPCId=vpc-*,VPCRegion={region}'}}
        if scope == 'bucket' and account:
            # The wizard discovers buckets the caller owns. Bucket locations may span Regions.
            statement['Condition'] = {'StringEquals': {'s3:ResourceAccount': account}}
        statements.append(statement)
    return {'Version': '2012-10-17', 'Statement': statements}


def discovery_policy_groups(policy, platform, console_mode, *, features=()):
    """Show the same grants as the exported JSON, grouped by what users configure."""
    purposes = {
        'network': ('VPC and networking', 'Find VPCs, subnets, routes, endpoints and security groups. Check VPC DNS settings.'),
        'ec2': ('EC2 instance types and images', 'Find supported instance types and images. For a new EC2 Console, look up the Amazon Linux image. List SSH key pairs only if you choose reuse.'),
        'eks': ('EKS clusters and compute', 'Find EKS clusters and node groups. Read their configuration and EC2 launch template versions to check Kafka node placement.'),
        'iam': ('IAM roles and instance profiles', 'Find IAM roles and read their trust settings, attached policies and EC2 instance profiles.'),
        'dns': ('Route 53 private DNS', 'Find private hosted zones for the deployment VPC and check their associations and tags.'),
        'buckets': ('Existing S3 buckets', 'Find available buckets and read their location, tags and lifecycle rules.'),
        'metrics': ('Amazon Managed Service for Prometheus', 'Find Prometheus workspaces and read their configuration.'),
        'acm': ('ACM certificates', 'Read the certificate to check its name and status for the Console HTTPS entry.'),
    }
    by_group = {}
    for read in _reads(platform, console_mode, features):
        group = 'iam' if read.service == 'iam' else read.group
        by_group.setdefault(group, set()).add(read.action)
    for group, (title, purpose) in purposes.items():
        if group not in by_group:
            continue
        grants = []
        for statement in policy['Statement']:
            actions = [action for action in statement['Action'] if action in by_group[group]]
            if actions:
                grants.append((actions, statement['Resource'], statement.get('Condition', {})))
        yield title, purpose, grants


def read_discovery_identity(aws):
    identity = aws.read('sts', 'get-caller-identity')
    if (not isinstance(identity, dict)
            or not isinstance(identity.get('Account'), str)
            or not re.fullmatch(r'[0-9]{12}', identity['Account'])
            or not isinstance(identity.get('Arn'), str)
            or not re.fullmatch(r'arn:aws:(?:iam|sts)::' + identity['Account'] + r':[^\s]+', identity['Arn'])):
        command = aws_command(aws.region, 'sts', 'get-caller-identity', '--output', 'json')
        raise AWSReadError('sts', 'get-caller-identity', 'UnexpectedResponse', command)
    return {field: identity[field] for field in ('Account', 'Arn')}


def run_discovery_preflight(aws, account, platform, console_mode, *, features=()):
    """Test effective non-resource-specific reads and list checks that need a selected resource."""
    reads = _reads(platform, console_mode, features)
    result = {'identity': None, 'identity_error': None, 'checks': [], 'failed_groups': []}
    try:
        identity = read_discovery_identity(aws)
        result['identity'] = identity
    except SetupError as error:
        result['identity_error'] = error.message
        result['identity_recovery'] = error.recovery
        result['identity_category'] = getattr(error, 'reason', 'other')
        return result
    if account is not None and identity['Account'] != account:
        result['identity_category'] = 'account_mismatch'
        result['identity_error'] = tr('The AWS CLI is using account {0}, but this deployment targets account {1}.',
                                      identity['Account'], account)
        return result

    for read in reads:
        check = {'group': read.group, 'action': read.action, 'status': 'deferred', 'reason': None}
        if read.field is not None:
            check['command'] = aws_command(aws.region, read.service, read.operation, *read.args,
                                           '--output', 'json')
            try:
                response = aws.read(read.service, read.operation, *read.args)
                value = response.get(read.field) if isinstance(response, dict) else None
                if read.scope == 'public-ami':
                    usable = isinstance(value, dict) and bool(re.fullmatch(r'ami-[0-9a-f]+', str(value.get('Value'))))
                else:
                    usable = isinstance(value, list)
                if not usable:
                    raise AWSReadError(read.service, read.operation, 'UnexpectedResponse')
                check['status'] = 'ready'
            except SetupError as error:
                check.update(status='failed', reason=error.message, code=getattr(error, 'code', None),
                             category=getattr(error, 'reason', 'other'), recovery=error.recovery)
                if read.group not in result['failed_groups']:
                    result['failed_groups'].append(read.group)
        result['checks'].append(check)
    return result
