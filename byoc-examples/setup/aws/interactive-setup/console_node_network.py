"""Resolve security groups actually shared by eligible EKS nodes."""
import re

from core import SetupError
from deployment_preparation import PreparationError, missing_tolerations, ready_schedulable_node
from i18n import tr


_INSTANCE_ID = r'i-(?:[0-9a-f]{8}|[0-9a-f]{17})'
_GROUP_ID = r'sg-(?:[0-9a-f]{8}|[0-9a-f]{17})'
_PROVIDER_ID = re.compile(r'aws:///([a-z0-9-]+)/(' + _INSTANCE_ID + r')')


def _incomplete():
    return SetupError(tr('The Console node network data is incomplete. Collect fresh EKS results and retry the security group selection.'))


def console_node_security_groups(region, cluster, subnets, read, *, nodes=None):
    """Return existing VPC groups attached to every currently eligible Console node.

    Console's affinity allows any untainted, schedulable Ready node in its selected
    zones. A source group attached to only one of those nodes cannot cover failover.
    """
    try:
        vpc = cluster['resourcesVpcConfig']['vpcId']
        zones = {subnet['AvailabilityZone'] for subnet in subnets}
        if (not isinstance(vpc, str) or not vpc or not zones
                or any(not isinstance(zone, str) or not zone for zone in zones)):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise _incomplete() from None

    if nodes is None:
        from eks import read_eks_nodes

        selector = 'topology.kubernetes.io/zone in (' + ','.join(sorted(zones)) + ')'
        try:
            nodes = read_eks_nodes(region, cluster, selector)['nodes']['items']
        except PreparationError:
            raise SetupError(tr('Could not read EKS nodes to verify the Console EFS security groups. Check Kubernetes API access and node read permissions, then retry.')) from None
        except (KeyError, TypeError):
            raise _incomplete() from None
    if not isinstance(nodes, list):
        raise _incomplete()

    expected = {}
    for node in nodes:
        try:
            zone = node['metadata']['labels']['topology.kubernetes.io/zone']
            if not isinstance(zone, str):
                raise ValueError
            if zone not in zones:
                continue
            spec = node.get('spec', {})
            conditions = node['status']['conditions']
            taints = spec.get('taints', [])
            if (not isinstance(spec, dict) or not isinstance(conditions, list)
                    or not all(isinstance(row, dict) and isinstance(row.get('type'), str)
                               and isinstance(row.get('status'), str) for row in conditions)
                    or type(spec.get('unschedulable', False)) is not bool
                    or not isinstance(taints, list)
                    or any(not isinstance(row, dict) or not isinstance(row.get('key'), str)
                           or not row['key'] or not isinstance(row.get('value', ''), str)
                           or row.get('effect') not in ('NoSchedule', 'NoExecute', 'PreferNoSchedule')
                           for row in taints)):
                raise ValueError
            if not ready_schedulable_node(node) or missing_tolerations(taints, ()):
                continue
            identifier = node_instance_id(node, zone)
            if identifier in expected:
                raise ValueError
            expected[identifier] = zone
        except (AttributeError, KeyError, TypeError, ValueError):
            raise _incomplete() from None
    if not expected:
        raise SetupError(tr('No Ready node in the selected Console availability zones can accept the Console Pod. Choose zones with eligible nodes or ask the EKS administrator to prepare them.'))

    common = shared_instance_security_group_ids(vpc, expected, read, incomplete=_incomplete)
    if not common:
        raise SetupError(tr('The selected Console nodes have no security group in common. Ask the EKS administrator to provide a shared node security group, or select a different set of Console availability zones.'))

    response = read('ec2', 'describe-security-groups', '--group-ids', *sorted(common))
    try:
        groups = response['SecurityGroups']
        if (not isinstance(groups, list) or len(groups) != len(common)
                or {group['GroupId'] for group in groups} != common
                or any(group['VpcId'] != vpc or not isinstance(group['GroupName'], str)
                       or not group['GroupName'] for group in groups)):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise SetupError(tr('The Console EFS source security groups could not be verified in VPC {0}. Refresh the AWS resources and retry.', vpc)) from None
    return sorted(groups, key=lambda group: (group['GroupName'], group['GroupId']))



def node_instance_id(node, zone):
    provider = node.get('spec', {}).get('providerID')
    match = _PROVIDER_ID.fullmatch(provider) if isinstance(provider, str) else None
    if not match or match[1] != zone:
        raise SetupError(tr('EKS node {0} has no usable EC2 provider ID. Collect fresh EKS results with node provider IDs, then retry.',
                            node['metadata'].get('name', '-')))
    return match[2]


def shared_instance_security_group_ids(vpc, expected, read, *, incomplete):
    """Intersect the AWS groups attached to the given running instances and verify their VPC and zones."""
    instances = {}
    identifiers = sorted(expected)
    for offset in range(0, len(identifiers), 100):
        response = read('ec2', 'describe-instances', '--instance-ids', *identifiers[offset:offset + 100])
        try:
            reservations = response['Reservations']
            if not isinstance(reservations, list):
                raise ValueError
            for reservation in reservations:
                rows = reservation['Instances']
                if not isinstance(rows, list):
                    raise ValueError
                for instance in rows:
                    identifier = instance['InstanceId']
                    if identifier not in expected or identifier in instances:
                        raise ValueError
                    instances[identifier] = instance
        except (KeyError, TypeError, ValueError):
            raise incomplete() from None
    if set(instances) != set(expected):
        raise incomplete()

    common = None
    for identifier, instance in instances.items():
        try:
            if (instance['VpcId'] != vpc
                    or instance['Placement']['AvailabilityZone'] != expected[identifier]):
                raise SetupError(tr('EC2 instance {0} for an EKS node is outside the deployment VPC or selected availability zone. Verify the cluster and node results, then retry.', identifier))
            if instance['State']['Name'] != 'running':
                raise SetupError(tr('EC2 instance {0} for an EKS node is not running. Collect fresh EKS results and retry.', identifier))
            groups = instance['SecurityGroups']
            if (not isinstance(groups, list) or not groups
                    or any(not isinstance(group, dict) or not isinstance(group.get('GroupId'), str)
                           or not re.fullmatch(_GROUP_ID, group['GroupId']) for group in groups)):
                raise ValueError
            attached = {group['GroupId'] for group in groups}
            common = attached if common is None else common & attached
        except (KeyError, TypeError, ValueError):
            raise incomplete() from None
    return common or set()
