"""Rebuild F2 from the current deployment plan, including older reviewed folders."""
from deployment_layout import section_directory
import json

from i18n import tr
from step_info import summary_lines


def extra_summary_settings(state):
    """Choices not fully represented in the exported Kafka request and permission plan."""
    extras = {
        'opsBucket': state['home'].get('opsBucket', {}).get('bucketName'),
        'vpcCidr': state['vpc'].get('CidrBlock'),
        'dnsName': state['zone'].get('Name'),
        'nodeGroup': state.get('nodegroup', {}).get('nodegroupName'),
        'nodePool': state.get('karpenter_nodepool'),
        'consoleSubnet': state.get('console_subnet', {}).get('SubnetId'),
        'consoleSecurityGroup': state.get('console_security_group', {}).get('GroupId'),
        'consoleSecurityGroupPlan': state.get('console_security_group', {}).get('GroupName')
        if state.get('console_security_group', {}).get('CreateAtInstall') else None,
        'consoleKeyPair': state.get('console_key_pair', {}).get('KeyName'),
        'consoleKeyPairGenerated': state.get('console_key_pair', {}).get('CreateAtInstall'),
        'consoleSource': state.get('console_source'),
        'consoleEksSubnets': [item['SubnetId'] for item in state.get('console_eks_subnets', [])],
        'clientCidrs': state.get('client_cidrs'),
        'passwordProvided': bool(state.get('console_password') or state.get('console_config', {}).get('password')),
        'metricsAuth': state.get('metrics_auth'),
        'terraformGroups': list(state.get('terraform_groups', {})),
    }
    return {key: value for key, value in extras.items() if value not in (None, '', [], False)}


def _legacy_console_subnets(directory, review):
    if review.get('consoleDeploy') != 'K8S':
        return []
    try:
        values = json.loads((section_directory(directory, 'console') / 'console-values.json').read_bytes())
        network = values['aws']['network']
        if network.get('vpcId') == review.get('vpc') and isinstance(network.get('subnetIds'), list):
            return [value for value in network['subnetIds'] if isinstance(value, str)]
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return []


def deployment_summary_lines(directory, review, request, plan):
    try:
        return summary_lines(_state_from_plan(directory, review, request, plan))
    except (AttributeError, KeyError, TypeError, ValueError):
        # A display-only field from an older bundle must not block its deployment.
        rows = summary_lines({
            'name': review['name'], 'account': review['account'], 'console_mode': review.get('consoleMode'),
            'home': {'region': review['region'], 'environmentId': review.get('environmentId')},
            'vpc': {'VpcId': review.get('vpc')},
        })
        rows.extend(['', tr('Some saved settings could not be displayed. The deployment continues to use the reviewed files in this folder.')])
        return rows


def _state_from_plan(directory, review, request, plan):
    spec = request['spec']
    features = request.get('features', {})
    security = features.get('security', {})
    node = spec.get('nodeConfig', {})
    extra = review.get('configurationSummary')
    if not isinstance(extra, dict):
        extra = {}
    zones = spec.get('networks', [])
    dns_mode = 'public' if spec.get('dnsZoneType') == 'PUBLIC' else 'private' if spec.get('dnsZone') or spec.get('dnsZoneName') else None
    state = {
        'name': request['name'], 'description': request.get('description'), 'account': review['account'],
        'home': {'region': review['region'], 'environmentId': review.get('environmentId'),
                 'opsBucket': {'bucketName': extra.get('opsBucket')}},
        'vpc': {'VpcId': review.get('vpc'), 'CidrBlock': extra.get('vpcCidr')},
        'configuration_mode': review.get('configurationMode'), 'deploy_type': spec.get('deployType'),
        'subnets': [{'AvailabilityZone': net.get('zone'), 'SubnetId': net.get('subnet')} for net in zones],
        'lb_subnets': [{'SubnetId': value} for value in spec.get('kubernetesLoadBalancerSubnets', [])],
        'eks': {'name': spec.get('kubernetesClusterId') or review.get('eks')},
        'namespace': spec.get('kubernetesNamespace'), 'service_account': spec.get('kubernetesServiceAccount'),
        'sizing_mode': review.get('sizingMode'), 'node_count': spec.get('reservedNodeCount', review.get('nodeCount')),
        'instance_type': ', '.join(node.get('instanceTypes', [])), 'payment': node,
        'nodegroup': {'nodegroupName': extra.get('nodeGroup')}, 'karpenter_nodepool': extra.get('nodePool'),
        'schedule': bool(spec.get('scheduleSpec')), 'wal': features.get('walMode') or review.get('wal'),
        'filesystem': spec.get('fileSystemForFsWal') or review.get('filesystem') or {},
        'dns_mode': dns_mode, 'zone': {'Id': review.get('dnsZone') or spec.get('dnsZone'), 'Name': extra.get('dnsName')},
        'listeners': review.get('listeners') or [], 'auth': security.get('authenticationMethods', []),
        'transport': security.get('transitEncryptionModes', []),
        'tls_material': {key: bool(security.get(key)) for key in ('privateKey', 'certificateChain', 'certificateAuthority')},
        'console_mode': review.get('consoleMode'), 'console_deploy': review.get('consoleDeploy'),
        'console_eks': {'name': (review.get('consoleEksArn') or '').rsplit('/', 1)[-1]},
        'console_namespace': review.get('consoleNamespace'), 'console_web_access': review.get('consoleAccess'),
        'console_eks_subnets': [{'SubnetId': value} for value in (
            extra.get('consoleEksSubnets') or _legacy_console_subnets(directory, review))],
        'console_subnet': {'SubnetId': extra.get('consoleSubnet')}, 'console_source': extra.get('consoleSource'),
        'console_security_group': {'GroupId': extra.get('consoleSecurityGroup'),
                                   'GroupName': extra.get('consoleSecurityGroupPlan'),
                                   'CreateAtInstall': bool(extra.get('consoleSecurityGroupPlan'))},
        'console_key_pair': {'KeyName': extra.get('consoleKeyPair')}, 'console_password': extra.get('passwordProvided'),
        'cluster_role': {'Arn': review.get('clusterRole')}, 'console_role': {'Arn': review.get('consoleRole')},
        'service_access': review.get('vpcServiceAccess') or {},
        'terraform_groups': extra.get('terraformGroups', []),
    }
    for field, key in [('peak', 'peakBytesInMiBps'), ('read_peak', 'peakBytesOutMiBps'),
                       ('replay_peak', 'peakReplayBytesOutMiBps')]:
        if review.get(key) is not None:
            state[field] = review[key]
    if 'dataBuckets' in spec:
        state['data_bucket'] = ', '.join(bucket['bucketName'] for bucket in spec['dataBuckets'])
    if 'securityGroups' in spec or spec.get('deployType') == 'IAAS':
        state['cluster_security_groups'] = [{'GroupId': value} for value in spec.get('securityGroups', [])]
    cidrs = extra.get('clientCidrs') or [value for rule in features.get('inboundRules', []) for value in rule.get('cidrs', [])]
    state['client_cidrs'] = list(dict.fromkeys(cidrs))
    if 'schemaRegistryEnabled' in features:
        state['schema'] = features['schemaRegistryEnabled']
    metrics = (features.get('metricsExporter') or {}).get('prometheus', {})
    state['metrics_auth'] = extra.get('metricsAuth') or metrics.get('authType') or ('off' if 'features' in request else None)
    if metrics:
        state['metrics'] = {'prometheusArn': metrics.get('prometheusArn')}
    if 'features' in request:
        state['tags'] = request.get('tags', [])
    recovery = review.get('identityRecovery') or {}
    if recovery:
        state['previous_manual_resources'] = recovery.get('originalManualResources', [])
    else:
        state['manual_confirmations'] = (review.get('manualVerification') or {}).get('resources', [])
    for role in plan.get('roles', []):
        binding = role.get('binding') or {}
        if role.get('arn') and role['arn'] == review.get('clusterRole'):
            state['cluster_binding'] = binding.get('method')
        if role.get('arn') and role['arn'] == review.get('consoleRole'):
            state['console_binding'] = binding.get('method')
            if binding.get('namespace'):
                state['console_namespace'] = binding['namespace']
            if binding.get('serviceAccount'):
                state['console_service_account'] = binding['serviceAccount']
    if not (extra.get('nodeGroup') or extra.get('nodePool')) and spec.get('scheduleSpec'):
        # Earlier bundles recorded the selected capacity in Kubernetes node affinity.
        try:
            schedule = json.loads(spec['scheduleSpec'])
            terms = schedule['affinity']['nodeAffinity']['requiredDuringSchedulingIgnoredDuringExecution']['nodeSelectorTerms']
            if len(terms) == 1:
                for rule in terms[0].get('matchExpressions', []):
                    if rule.get('operator') == 'In' and len(rule.get('values', [])) == 1:
                        if rule.get('key') == 'eks.amazonaws.com/nodegroup':
                            state['nodegroup']['nodegroupName'] = rule['values'][0]
                        elif rule.get('key') == 'karpenter.sh/nodepool':
                            state['karpenter_nodepool'] = rule['values'][0]
        except (TypeError, KeyError, AttributeError, ValueError):
            pass
    return state
