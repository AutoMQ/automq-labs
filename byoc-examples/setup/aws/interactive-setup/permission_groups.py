"""Partition reviewed IAM grants by lifecycle without changing their union."""

from collections import Counter, defaultdict
from hashlib import sha256
import json

from i18n import tr


PHASES = ('provision', 'runtime', 'deprovision')

# Keep grants with shared or uncertain callers in runtime. These two grants
# have separate, documented CMP create and delete call paths. In particular,
# the Ops bucket's CreateBucket grant is also used by Console initialization.
KAFKA_DATA_BUCKET_PATTERN = 'arn:aws:s3:::automq-data-*'
ACTION_LABELS = {
    'iam:PassRole': 'PassKafkaRoleToEc2',
    'route53:ChangeResourceRecordSets': 'ChangeKafkaDnsRecords',
    's3:PutBucketPolicy': 'WriteOpsBucketPolicy',
    's3:PutLifecycleConfiguration': 'WriteOpsBucketLifecycle',
    'ssm:GetParameters': 'ReadParameterStoreParameters',
    'ec2:DeleteKeyPair': 'DeleteKafkaKeyPair',
}


def phase_title(phase):
    return {
        'provision': tr('Configure and create'),
        'runtime': tr('Run and maintain'),
        'deprovision': tr('Delete and uninstall'),
    }[phase]


def _group(action, resource):
    if action == 's3:CreateBucket' and resource == KAFKA_DATA_BUCKET_PATTERN:
        return 'provision', 'CreateKafkaDataBucket'
    if action == 'ec2:DeleteKeyPair':
        return 'deprovision', ACTION_LABELS[action]
    if action in ACTION_LABELS:
        return 'runtime', ACTION_LABELS[action]
    service, verb = action.split(':', 1)
    if service == 's3':
        service = 's3Object' if '/' in resource else 's3Bucket'
    if verb.startswith(('Get', 'List', 'Describe')):
        operation = 'Read'
    elif verb.startswith(('Delete', 'Terminate', 'Remove', 'Untag')):
        operation = 'Delete'
    elif verb.startswith(('Create', 'Run')):
        operation = 'Create'
    else:
        operation = 'Manage'
    return 'runtime', service[0].upper() + service[1:] + operation


def policy_parts(policy, *, phased):
    """Return (phase, document) pairs in stable attachment order."""
    from core import group_policy_by_service, iam_values, split_policy

    if not phased:
        return [(None, part) for part in split_policy(policy)]

    grants = defaultdict(list)
    for statement in policy['Statement']:
        scope = {key: value for key, value in statement.items() if key not in ('Sid', 'Action', 'Resource')}
        for action in iam_values(statement['Action']):
            for resource in iam_values(statement['Resource']):
                grants[_group(action, resource)].append({**scope, 'Action': action, 'Resource': resource})

    parts = []
    for phase in PHASES:
        named = []
        for (stage, label), statements in sorted(grants.items()):
            if stage == phase:
                grouped = group_policy_by_service({**policy, 'Statement': statements})
                named.extend((label, statement) for statement in grouped['Statement'])
        counts = Counter(label for label, _ in named)
        staged = []
        for label, statement in named:
            # Stable suffixes disambiguate different resource or condition
            # scopes without making the SID depend on the file or row number.
            if counts[label] > 1:
                digest = sha256(json.dumps(statement, sort_keys=True).encode()).hexdigest()[:12]
                label += digest.upper()
            staged.append({'Sid': label, **statement})
        parts.extend((phase, part) for part in split_policy({**policy, 'Statement': staged}))
    return parts
