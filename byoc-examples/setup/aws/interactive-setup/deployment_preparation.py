"""Standalone runner for the deployment preparation directory."""

import hashlib
import ipaddress
from itertools import product
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import unquote, urlsplit

from deployment_operation import DeploymentBusy, LOCK_NAME, operation_lock
from readiness_wait import Observation, Policy, State, stderr_progress, wait

ADMIN_POLICY = 'arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy'
PLAN_FILE = 'preparation-plan.json'
PLAN_VERSION = 2
RESULT_FILE = 'preparation-result.json'
WORKLOAD_PLAN = 'kafka-identity-plan.json'
WORKLOAD_RECEIPT = 'kafka-identity-result.json'
WORKLOAD_INLINE_POLICY = 'automq-kafka-buckets'
EKS_CHECK_PREFIX = 'AUTOMQ_PREPARATION_EKS_CHECK '
DNS_CHECK_PREFIX = 'AUTOMQ_PREPARATION_DNS_CHECK '
SCHEDULING_CHECK_PREFIX = 'AUTOMQ_PREPARATION_SCHEDULING_CHECK '
AWS_CHECK_TIMEOUTS = ('--cli-connect-timeout', '5', '--cli-read-timeout', '10')
KUBECTL_CHECK_TIMEOUT = '--request-timeout=8s'
CHECK_PROCESS_TIMEOUT = 15


class PreparationError(Exception):
    def __init__(self, message, *, timed_out=False, unavailable=False, exit_code=None, category=None):
        super().__init__(message)
        match = re.search(r'An error occurred \(([^)]+)\)', message)
        self.code = match.group(1) if match else None
        self.timed_out = timed_out
        self.unavailable = unavailable
        self.exit_code = exit_code
        self.category = category


class ExistingRoleCheckError(PreparationError):
    def __init__(self, template, *values):
        super().__init__(template.format(*values))
        self.template = template
        self.values = values


class EKSPreparationCheckError(PreparationError):
    def __init__(self, region, cluster, category, access=None):
        super().__init__(EKS_CHECK_REASONS[category].format(cluster['name'], region), category=category)
        self.region = region
        self.cluster = cluster
        self.diagnostic = {'category': category, 'cluster': cluster['name'], 'region': region}
        for key in ('Public', 'Private'):
            enabled = (access or {}).get(f'endpoint{key}Access')
            if isinstance(enabled, bool):
                self.diagnostic[key.lower() + 'Access'] = enabled
        if restricted_public_endpoint(access):
            self.diagnostic['publicRestricted'] = True


DNS_CHECK_REASONS = {
    'missing_zone': 'The AWS identity could not find hosted zone {0}.',
    'public_zone': 'Hosted zone {0} is public. This Kafka deployment requires a private hosted zone.',
    'vpc_not_associated': 'Private hosted zone {0} is not directly associated with VPC {1} in {2}.',
    'aws_access': 'AWS denied the request to read hosted zone {0}.',
    'aws_credentials': 'The AWS CLI session could not authenticate the request to read hosted zone {0}.',
    'aws_network': 'The request to read hosted zone {0} could not reach Route 53.',
    'missing_aws': 'The AWS CLI could not start to read hosted zone {0}.',
    'aws_error': 'Route 53 did not return usable details for hosted zone {0}.',
}

DNS_CHECK_RECOVERY = {
    'missing_zone': 'Check that the hosted zone ID is correct and that the AWS CLI uses the account that owns the zone.',
    'public_zone': 'Return to configuration and select a private hosted zone associated with the target VPC.',
    'vpc_not_associated': 'In Route 53 → Hosted zones, open the private zone and edit its VPC associations. Ask the DNS administrator to add the target VPC, or select an already associated zone in the wizard.',
    'aws_access': 'Ask the AWS administrator to grant route53:GetHostedZone on this zone, or give the preparation directory to an administrator who can read it.',
    'aws_credentials': 'Renew the AWS CLI session for the deployment account and retry.',
    'aws_network': 'Check connectivity to the Route 53 API from the machine running preparation and retry.',
    'missing_aws': 'Check that aws --version works on the machine running preparation.',
    'aws_error': 'Run the read-only command below and verify the hosted zone in Route 53.',
}


class DNSPreparationCheckError(PreparationError):
    def __init__(self, zone_id, vpc_id, region, category):
        super().__init__(DNS_CHECK_REASONS[category].format(zone_id, vpc_id, region), category=category)


def private_dns_target(spec):
    zone_id = spec.get('dnsZone')
    if zone_id and spec.get('dnsZoneType') != 'PUBLIC':
        return {'zoneId': zone_id.removeprefix('/hostedzone/'), 'vpcId': spec['vpc']}
    return None


def dns_check_command(region, zone_id):
    return ['aws', 'route53', 'get-hosted-zone', '--id', zone_id, '--region', region,
            '--no-cli-pager', '--output', 'json']


class SchedulingPreparationError(PreparationError):
    pass


def scheduling_inputs(spec, group):
    return {
        'nodeGroup': group,
        'networks': [{key: row[key] for key in ('zone', 'subnet')} for row in spec['networks']],
        'instanceType': spec['nodeConfig']['instanceTypes'][0],
        'minimumNodes': max(3, spec['reservedNodeCount']),
        'schedule': json.loads(spec.get('scheduleSpec') or '{}'),
    }


def tolerates(taint, toleration):
    effect = toleration.get('effect', '')
    if effect and effect != taint['effect']:
        return False
    key = toleration.get('key', '')
    if toleration.get('operator') == 'Exists':
        return not key or key == taint['key']
    return key == taint['key'] and toleration.get('value', '') == taint.get('value', '')


def missing_tolerations(taints, tolerations):
    return [taint for taint in taints if taint['effect'] in ('NoSchedule', 'NoExecute')
            and not any(tolerates(taint, tolerance) for tolerance in tolerations)]


def ready_schedulable_node(node):
    return not node.get('spec', {}).get('unschedulable') and any(
        row['type'] == 'Ready' and row['status'] == 'True' for row in node.get('status', {}).get('conditions', []))


def eligible_node_counts(settings, nodes, *, check_taints=True):
    counts = dict.fromkeys(sorted({row['zone'] for row in settings['networks']}), 0)
    for node in eligible_managed_nodes(settings, nodes, check_taints=check_taints):
        counts[node['metadata']['labels']['topology.kubernetes.io/zone']] += 1
    return counts


def eligible_managed_nodes(settings, nodes, *, check_taints=True):
    schedule = settings['schedule']
    terms = schedule.get('affinity', {}).get('nodeAffinity', {}).get(
        'requiredDuringSchedulingIgnoredDuringExecution', {}).get('nodeSelectorTerms', [])
    expressions = terms[0].get('matchExpressions', []) if terms else []
    zones = {row['zone'] for row in settings['networks']}
    for node in nodes:
        labels = node.get('metadata', {}).get('labels', {})
        spec = node.get('spec', {})
        zone = labels.get('topology.kubernetes.io/zone')
        if (zone in zones
                and labels.get('eks.amazonaws.com/nodegroup') == settings['nodeGroup']
                and labels.get('node.kubernetes.io/instance-type') == settings['instanceType']
                and ready_schedulable_node(node)
                and all(labels.get(rule['key']) in rule['values'] for rule in expressions)
                and (not check_taints or not missing_tolerations(spec.get('taints', []), schedule.get('tolerations', [])))):
            yield node


def nodes_per_zone(total, zones):
    return (total + zones - 1) // zones


def verify_managed_scheduling(plan, env):
    settings = plan.get('eksScheduling')
    if not settings:
        return
    cluster, region = plan['accessCluster'], plan['region']
    name = settings['nodeGroup']
    command = ['aws', 'eks', 'describe-nodegroup', '--region', region, '--cluster-name', cluster['name'],
               '--nodegroup-name', name, '--no-cli-pager']
    try:
        group = aws(region, 'eks', 'describe-nodegroup', '--cluster-name', cluster['name'],
                    '--nodegroup-name', name, *AWS_CHECK_TIMEOUTS, timeout=CHECK_PROCESS_TIMEOUT)['nodegroup']
    except PreparationError as error:
        raise SchedulingPreparationError(
            f'Could not read EKS managed node group {name}. Verify eks:DescribeNodegroup and the AWS CLI session.\n'
            f'{shlex.join(command)}') from error
    if group.get('status') != 'ACTIVE' or group.get('clusterName') != cluster['name'] or group.get('nodegroupName') != name:
        raise SchedulingPreparationError(f'EKS node group {name} must be ACTIVE in {cluster["name"]}.')
    tolerations = settings['schedule'].get('tolerations', [])
    effects = {'NO_SCHEDULE': 'NoSchedule', 'NO_EXECUTE': 'NoExecute', 'PREFER_NO_SCHEDULE': 'PreferNoSchedule'}
    taints = [{**taint, 'effect': effects[taint['effect']]} for taint in group.get('taints', [])]
    blocking = missing_tolerations(taints, tolerations)
    if blocking:
        required = ', '.join(f'{row["key"]}={row.get("value", "")}:{row["effect"]}' for row in blocking)
        raise SchedulingPreparationError(f'EKS node group {name} requires Kafka tolerations for {required}. '
                                         'Return to Kafka Pod scheduling and load a file that includes these tolerations.')
    missing = {row['subnet'] for row in settings['networks']} - set(group.get('subnets', []))
    if missing:
        raise SchedulingPreparationError(f'EKS node group {name} does not include the planned Kafka subnets '
                                         f'{", ".join(sorted(missing))}. Choose Kafka subnets covered by this node group.')
    types = group.get('instanceTypes', [])
    if types and settings['instanceType'] not in types:
        raise SchedulingPreparationError(f'EKS node group {name} does not offer {settings["instanceType"]}. '
                                         'Choose an instance type offered by this node group.')
    limit = group.get('scalingConfig', {}).get('maxSize')
    count = settings['minimumNodes']
    if limit is None or limit < count:
        raise SchedulingPreparationError(f'EKS node group {name} has a maximum size of {limit}. '
                                         f'This Kafka plan needs at least {count} eligible nodes in its selected zones.')

    try:
        with tempfile.TemporaryDirectory() as temp:
            config = str(Path(temp) / 'kubeconfig')
            run([*_kubeconfig_setup(region, cluster), config], timeout=CHECK_PROCESS_TIMEOUT)
            raw = run(['kubectl', '--kubeconfig', config, '--context', cluster['arn'],
                       KUBECTL_CHECK_TIMEOUT, 'get', 'nodes', '-o', 'json'],
                      timeout=CHECK_PROCESS_TIMEOUT, env=env)
        nodes = json.loads(raw)['items']
    except (PreparationError, ValueError, KeyError):
        raise SchedulingPreparationError(f'Could not list nodes in EKS cluster {cluster["name"]}. '
                                         'Verify Kubernetes list permission for nodes and access to the EKS API.') from None
    zone_counts = eligible_node_counts(settings, nodes)
    minimum = nodes_per_zone(count, len(zone_counts))
    shortages = [f'{zone}: {total} eligible Ready nodes, {minimum} needed'
                 for zone, total in zone_counts.items() if total < minimum]
    if shortages:
        raise SchedulingPreparationError(f'This Kafka plan needs at least {count} eligible nodes, {minimum} in each '
                                         'selected availability zone. Add eligible nodes or revise the Kafka subnets '
                                         'and scheduling rules.\n' + '\n'.join(shortages))


def verify_private_dns(plan):
    target = plan.get('privateDns')
    if target is None:
        return
    region, zone, vpc = plan['region'], target['zoneId'], target['vpcId']
    try:
        result = aws(region, 'route53', 'get-hosted-zone', '--id', zone, *AWS_CHECK_TIMEOUTS,
                     missing='NoSuchHostedZone', timeout=CHECK_PROCESS_TIMEOUT)
    except PreparationError as error:
        raise DNSPreparationCheckError(zone, vpc, region, error.category or 'aws_error') from None
    if result is None:
        raise DNSPreparationCheckError(zone, vpc, region, 'missing_zone')
    hosted_zone = result.get('HostedZone') if isinstance(result, dict) else None
    config = hosted_zone.get('Config') if isinstance(hosted_zone, dict) else None
    zone_id = hosted_zone.get('Id') if isinstance(hosted_zone, dict) else None
    private = config.get('PrivateZone') if isinstance(config, dict) else None
    if not isinstance(zone_id, str) or zone_id.removeprefix('/hostedzone/') != zone or not isinstance(private, bool):
        raise DNSPreparationCheckError(zone, vpc, region, 'aws_error')
    if not private:
        raise DNSPreparationCheckError(zone, vpc, region, 'public_zone')
    vpcs = result.get('VPCs', [])
    if not isinstance(vpcs, list) or not all(isinstance(item, dict) for item in vpcs):
        raise DNSPreparationCheckError(zone, vpc, region, 'aws_error')
    if not any(item.get('VPCId') == vpc and item.get('VPCRegion') == region for item in vpcs):
        raise DNSPreparationCheckError(zone, vpc, region, 'vpc_not_associated')


def restricted_public_endpoint(access):
    if not isinstance(access, dict) or access.get('endpointPublicAccess') is not True:
        return False
    cidrs = access.get('publicAccessCidrs')
    if not isinstance(cidrs, list) or not cidrs or not all(isinstance(cidr, str) for cidr in cidrs):
        return False
    try:
        networks = [ipaddress.ip_network(cidr) for cidr in cidrs]
    except ValueError:
        return False
    ipv4_ranges = ipaddress.collapse_addresses(net for net in networks if net.version == 4)
    return all(net.prefixlen > 0 for net in ipv4_ranges)


EKS_CHECK_REASONS = {
    'kube_network': 'The Kubernetes API for EKS cluster {0} in {1} did not respond.',
    'kube_login': 'Kubernetes could not authenticate the AWS identity on EKS cluster {0} in {1}.',
    'kube_access': 'Kubernetes denied the read-only API request on EKS cluster {0} in {1}.',
    'kube_tls': 'kubectl could not verify TLS for EKS cluster {0} in {1}.',
    'kube_error': 'kubectl did not receive a usable version response from EKS cluster {0} in {1}.',
    'aws_credentials': 'The AWS CLI credentials for EKS cluster {0} in {1} are missing, invalid or expired.',
    'aws_access': 'AWS denied access to the configuration for EKS cluster {0} in {1}.',
    'aws_network': 'The AWS CLI could not reach the regional EKS service to read EKS cluster {0} in {1}.',
    'aws_error': 'The AWS CLI could not read the configuration for EKS cluster {0} in {1}.',
    'missing_aws': 'The AWS CLI could not start to check EKS cluster {0} in {1}.',
    'missing_kubectl': 'kubectl could not start to check EKS cluster {0} in {1}.',
    'cluster_not_ready': 'EKS cluster {0} in {1} must be ACTIVE before deployment preparation can continue.',
    'cluster_mismatch': 'The returned cluster {0} in {1} does not match the reviewed EKS ARN.',
    'pod_identity_conflict': 'A service account on EKS cluster {0} in {1} already uses a different IAM role.',
}

POD_IDENTITY_CHECK_RECOVERY = {
    'aws_access': 'AWS denied the Pod Identity lookup. Check that the deployment identity can run '
                  'eks:ListPodIdentityAssociations and eks:DescribePodIdentityAssociation on the target cluster.',
    'aws_credentials': 'AWS could not authenticate the Pod Identity lookup. Renew the AWS CLI session used for preparation.',
    'aws_network': 'The AWS CLI could not reach the regional EKS service to read Pod Identity associations. '
                   'Verify connectivity to that service from the machine running preparation.',
    'aws_error': 'The preparation script could not verify all service account bindings. Check the target service accounts '
                 'and associated IAM roles in the EKS cluster’s Pod Identity associations.',
}


def aws_check_category(error):
    message = str(error).lower()
    if error.unavailable:
        return 'missing_aws'
    if error.code in {'ExpiredToken', 'ExpiredTokenException', 'InvalidClientTokenId', 'UnrecognizedClientException'} or any(
        value in message for value in ('unable to locate credentials', 'error loading sso token', 'sso session',
                                       'token has expired', 'security token included in the request is invalid')
    ):
        return 'aws_credentials'
    if error.code in {'AccessDenied', 'AccessDeniedException', 'UnauthorizedOperation'}:
        return 'aws_access'
    if error.timed_out or any(value in message for value in (
        'could not connect to the endpoint', 'connect timeout', 'read timeout', 'failed to connect to proxy',
    )):
        return 'aws_network'
    return 'aws_error'


def kube_check_category(error):
    message = str(error).lower()
    if error.unavailable:
        return 'missing_kubectl'
    if aws_check_category(error) == 'aws_credentials':
        return 'aws_credentials'
    if 'forbidden' in message:
        return 'kube_access'
    if any(value in message for value in ('unauthorized', 'provide credentials', 'you must be logged in')):
        return 'kube_login'
    if any(value in message for value in ('x509:', 'tls: failed to verify certificate', 'certificate verify failed')):
        return 'kube_tls'
    if error.timed_out or any(value in message for value in (
        'eof', 'unable to connect', 'deadline exceeded', 'timed out', 'connection refused',
        'connection reset', 'no such host', 'proxyconnect', 'i/o timeout',
    )):
        return 'kube_network'
    return 'kube_error'


def run(command, *, timeout=120, env=None, pass_fds=()):
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, env=env, pass_fds=pass_fds)
    except subprocess.TimeoutExpired:
        raise PreparationError(f'{command[0]} timed out. Check network access and retry.', timed_out=True) from None
    except OSError as error:
        raise PreparationError(f'Could not run {command[0]}. Install it and retry. {error.strerror}',
                               unavailable=True) from None
    if result.returncode:
        raise PreparationError(result.stderr.strip() or f'{command[0]} exited with code {result.returncode}.',
                               exit_code=result.returncode)
    return result.stdout


def aws_failure(error, service, operation, region, args=()):
    target = f'AWS {service} {operation} in {region}'
    safe_code = error.code if error.code and re.fullmatch(r'[A-Za-z0-9._-]+', error.code) else None
    if safe_code in {'AccessDenied', 'AccessDeniedException', 'UnauthorizedOperation'}:
        name = operation
        if service == 'iam' and operation == 'wait':
            name = 'get-role'
        if service == 'eks' and operation == 'wait':
            name = 'describe-addon'
        action = ''.join(part.capitalize() for part in name.split('-'))
        if service == 'iam' and name in ('get-open-id-connect-provider', 'add-client-id-to-open-id-connect-provider'):
            action = action.replace('OpenIdConnect', 'OpenIDConnect').replace('ClientId', 'ClientID')
        recovery = (f'AWS denied this request. Run aws sts get-caller-identity in another terminal with the same '
                    f'AWS CLI configuration. If the account and identity are correct, ask your AWS administrator '
                    f'to check whether that identity can perform {service}:{action} for this target in {region}.')
    elif safe_code in {'ExpiredToken', 'ExpiredTokenException'}:
        recovery = ('The AWS session expired. Sign in again using the same AWS CLI configuration. Check the account '
                    'and identity with aws sts get-caller-identity before rerunning the script.')
    elif error.unavailable:
        recovery = 'This machine could not start the AWS CLI. Verify aws --version works in this terminal.'
    elif error.timed_out or 'could not connect to the endpoint' in str(error).lower():
        recovery = ('The AWS request did not complete. Check whether this machine can reach the AWS service in '
                    'the target Region. The preparation script checks existing resources before applying missing changes.')
    else:
        recovery = ('AWS did not return a usable result for this step. Use the details below to check the request '
                    'with an AWS administrator. Rerun preparation from the same directory after resolving it.')
    details = f'AWS error code {safe_code}' if safe_code else f'command exit code {error.exit_code}'
    if operation == 'wait' and args:
        target += f' ({args[0]})'
    return f'{target} did not complete.\n{recovery}' + (
        f'\nTechnical details: {details}.' if safe_code or error.exit_code is not None else '')


def aws(region, service, operation, *args, missing=None, timeout=120, env=None):
    try:
        output = run(['aws', service, operation, '--region', region, '--no-cli-pager',
                      '--output', 'json', *args], timeout=timeout, **({'env': env} if env is not None else {}))
        return json.loads(output) if output.strip() else {}
    except PreparationError as error:
        if missing and error.code == missing:
            return None
        raise PreparationError(aws_failure(error, service, operation, region, args),
                               category=aws_check_category(error)) from None
    except ValueError:
        raise PreparationError(f'AWS {service} {operation} in {region} did not return a JSON result. '
                               'Verify the AWS CLI command on this machine with the same AWS configuration.') from None


def normalized(document):
    if isinstance(document, dict):
        return {key: normalized(value) for key, value in document.items()}
    if isinstance(document, list):
        return sorted((normalized(value) for value in document), key=lambda value: json.dumps(value, sort_keys=True))
    return document


def policy_document(value):
    return normalized(json.loads(unquote(value)) if isinstance(value, str) else value)


def role_ready(call, role):
    args = ('--role-name', role['name'])
    result = call('iam', 'get-role', *args, missing='NoSuchEntity')
    if result is None:
        if not role['create']:
            raise PreparationError(f'Role {role["name"]} is missing. Restore it or select a different role in the wizard.')
        call('iam', 'create-role', *args, '--assume-role-policy-document', json.dumps(role['trust']),
             '--tags', json.dumps(role['tags']), missing='EntityAlreadyExists')
        call('iam', 'wait', 'role-exists', *args)
        result = call('iam', 'get-role', *args)
    actual = result['Role']
    if actual['Arn'] != role['arn'] or policy_document(actual['AssumeRolePolicyDocument']) != policy_document(role['trust']):
        raise PreparationError(f'Role {role["name"]} differs from the reviewed role. Check its trust or choose another role in the wizard.')
    if role['create'] and not all(tag in actual.get('Tags', []) for tag in role['tags']):
        raise PreparationError(f'Role {role["name"]} already exists with different deployment tags. Select a different role or deployment name.')

    return actual


def instance_profile_ready(call, role):
    profile = role['instanceProfile']
    args = ('--instance-profile-name', profile['name'])
    target = profile['name']

    def read_profile(result):
        actual = result['InstanceProfile']
        if actual['Arn'] != profile['arn'] or not all(tag in actual.get('Tags', []) for tag in role['tags']):
            raise PreparationError(f'Instance profile {target} already exists with a different ARN or deployment tags. '
                                   'Choose a compatible existing role or a different deployment name in the wizard.')
        attached = {item['Arn'] for item in actual['Roles']}
        if attached and attached != {role['arn']}:
            raise PreparationError(f'Instance profile {target} contains a different role. '
                                   'Choose a compatible existing role or a different deployment name in the wizard.')
        return bool(attached)

    found = call('iam', 'get-instance-profile', *args, missing='NoSuchEntity')
    if found is None:
        call('iam', 'create-instance-profile', *args, '--tags', json.dumps(role['tags']), missing='EntityAlreadyExists')
        call('iam', 'wait', 'instance-profile-exists', *args)
        found = call('iam', 'get-instance-profile', *args)
    if read_profile(found):
        return
    call('iam', 'add-role-to-instance-profile', *args, '--role-name', role['name'])
    def probe(budget):
        ready = read_profile(call('iam', 'get-instance-profile', *args, timeout=budget.timeout()))
        return Observation(State.READY if ready else State.PENDING)

    result = wait(probe, Policy(90, 2, 15),
                  on_progress=lambda progress: stderr_progress('IAM instance profile', progress))
    if result.state is State.READY:
        return
    raise PreparationError(f'IAM has not yet reported role {role["name"]} in instance profile {target}. '
                           'Retry preparation from the same directory to check the binding again.')


def grant_aws_permissions(call, role):
    args = ('--role-name', role['name'])
    attached = {item['PolicyArn'] for item in call('iam', 'list-attached-role-policies', *args)['AttachedPolicies']}
    for policy in role['policies']:
        arn_args = ('--policy-arn', policy['arn'])
        found = call('iam', 'get-policy', *arn_args, missing='NoSuchEntity')
        if found is None:
            call('iam', 'create-policy', '--policy-name', policy['name'], '--policy-document',
                 json.dumps(policy['document']), '--tags', json.dumps(role['tags']))
        else:
            current = call('iam', 'get-policy-version', *arn_args, '--version-id', found['Policy']['DefaultVersionId'])
            if policy_document(current['PolicyVersion']['Document']) != policy_document(policy['document']):
                raise PreparationError(f'Policy {policy["name"]} has a different document. Review the policy or choose a new deployment name.')
        if policy['arn'] not in attached:
            call('iam', 'attach-role-policy', *args, *arn_args)
    attached = {item['PolicyArn'] for item in call('iam', 'list-attached-role-policies', *args)['AttachedPolicies']}
    if any(policy['arn'] not in attached for policy in role['policies']):
        raise PreparationError(f'AWS does not yet list every reviewed policy on IAM role {role["name"]}. '
                               'Check this role in IAM. When the attachments appear, rerun preparation to verify them. '
                               'If they stay missing, ask the AWS administrator to compare the role with the reviewed policy files.')


def verify_cluster(call, cluster):
    actual = call('eks', 'describe-cluster', '--name', cluster['name'])['cluster']
    if actual['arn'] != cluster['arn']:
        raise PreparationError(f'The EKS cluster returned for {cluster["name"]} does not match {cluster["arn"]}. '
                               'Verify the AWS account and Region, or regenerate preparation for the correct cluster.',
                               category='cluster_mismatch')
    if actual['status'] != 'ACTIVE':
        raise PreparationError(f'EKS cluster {cluster["name"]} is {actual["status"]}. Deployment preparation '
                               'needs an ACTIVE cluster. Check its status in Amazon EKS and rerun when it is ACTIVE, '
                               'or regenerate preparation for another cluster.', category='cluster_not_ready')
    return actual


def eks_endpoint_command(region, cluster):
    fields = ('{Status:status,Endpoint:endpoint,Public:resourcesVpcConfig.endpointPublicAccess,'
              'Private:resourcesVpcConfig.endpointPrivateAccess,'
              'PublicCIDRs:resourcesVpcConfig.publicAccessCidrs}')
    return shlex.join(['aws', 'eks', 'describe-cluster', '--name', cluster['name'], '--region', region,
                       '--query', f'cluster.{fields}', '--output', 'json', '--no-cli-pager', *AWS_CHECK_TIMEOUTS])


def _kubeconfig_setup(region, cluster):
    return ['aws', 'eks', 'update-kubeconfig', '--name', cluster['name'], '--region', region,
            '--alias', cluster['arn'], '--no-cli-pager', *AWS_CHECK_TIMEOUTS, '--kubeconfig']


def _kube_probe(cluster):
    return ['--context', cluster['arn'], KUBECTL_CHECK_TIMEOUT, 'get', '--raw=/version']


def eks_probe_command(region, cluster):
    # A private temporary kubeconfig preserves the caller's default context.
    config = '"$automq_check_dir/kubeconfig"'
    return (
        '( automq_check_dir=$(mktemp -d) || exit 1; '
        'trap \'rm -f -- "$automq_check_dir/kubeconfig"; rmdir -- "$automq_check_dir"\' EXIT; '
        f'{shlex.join(_kubeconfig_setup(region, cluster))} {config} && '
        f'kubectl --kubeconfig {config} {shlex.join(_kube_probe(cluster))} )'
    )


def _alternate_endpoint_env(endpoint, env):
    # kubectl uses Go's HTTPS_PROXY/NO_PROXY conventions. Preserve other destinations,
    # including the AWS APIs contacted by the kubeconfig credential plugin.
    if not (env.get('HTTPS_PROXY') or env.get('https_proxy')):
        return None
    try:
        url = urlsplit(endpoint)
        host = url.hostname
        port = url.port or 443
    except ValueError:
        return None
    if url.scheme != 'https' or not host or not re.fullmatch(r'[a-z0-9.-]+', host):
        return None

    def is_bypassed(rules):
        # Match Go's httpproxy domain rules for the EKS HTTPS destination.
        for entry in rules.lower().split(','):
            domain, _, match_port = entry.strip().partition(':')
            if match_port and match_port != str(port):
                continue
            if domain == '*' or domain == host:
                return True
            suffix = domain.removeprefix('*.').lstrip('.')
            if suffix and host.endswith('.' + suffix):
                return True
        return False

    current = env.get('NO_PROXY') or env.get('no_proxy', '')
    alternate = env.copy()
    bypassed = is_bypassed(current)
    for key in ('NO_PROXY', 'no_proxy'):
        existing = env.get(key) or current
        if bypassed:
            alternative = ','.join(item for item in existing.split(',')
                                   if item.strip().lower() not in (host, f'{host}:{port}'))
            # A broader rule such as .amazonaws.com also covers other services.
            # Do not change its meaning just to route one connection.
            if is_bypassed(alternative):
                return None
        else:
            alternative = ','.join(filter(None, (existing, host)))
        alternate[key] = alternative
    return alternate


def verify_eks_api(region, cluster, env=None, *, kubeconfig_path=None):
    if env is None:
        env = os.environ.copy()

    def call(service, operation, *args):
        return aws(region, service, operation, *args, *AWS_CHECK_TIMEOUTS, timeout=CHECK_PROCESS_TIMEOUT)

    try:
        actual = verify_cluster(call, cluster)
    except PreparationError as error:
        raise EKSPreparationCheckError(region, cluster, error.category or 'aws_error') from None
    access = actual.get('resourcesVpcConfig')
    with tempfile.TemporaryDirectory() as temp:
        kubeconfig = str(kubeconfig_path if kubeconfig_path is not None else Path(temp) / 'kubeconfig')
        try:
            run([*_kubeconfig_setup(region, cluster), kubeconfig], timeout=CHECK_PROCESS_TIMEOUT)
        except PreparationError as error:
            raise EKSPreparationCheckError(region, cluster, aws_check_category(error), access) from None
        probe = ['kubectl', '--kubeconfig', kubeconfig, *_kube_probe(cluster)]
        try:
            response = run(probe, timeout=CHECK_PROCESS_TIMEOUT, env=env)
        except PreparationError as error:
            category = kube_check_category(error)
            alternate = None
            if category == 'kube_network':
                alternate = _alternate_endpoint_env(actual.get('endpoint', ''), env)
            if alternate is None:
                raise EKSPreparationCheckError(region, cluster, category, access) from None
            try:
                response = run(probe, timeout=CHECK_PROCESS_TIMEOUT, env=alternate)
            except PreparationError as retry_error:
                raise EKSPreparationCheckError(region, cluster, kube_check_category(retry_error), access) from None
            env = alternate
    try:
        version = json.loads(response)
    except ValueError:
        version = None
    if not isinstance(version, dict) or not isinstance(version.get('gitVersion'), str) or not version['gitVersion']:
        raise EKSPreparationCheckError(region, cluster, 'kube_error', access)
    return env


def local_eks_route(arn):
    """Choose a verified route for this operation. Never export the machine's proxy settings."""
    if not (os.environ.get('HTTPS_PROXY') or os.environ.get('https_proxy')):
        return None
    target = re.fullmatch(r'arn:[a-z0-9-]+:eks:([a-z0-9-]+):[0-9]{12}:cluster/([A-Za-z0-9_-]+)', arn or '')
    if not target:
        raise PreparationError('The deployment record does not identify the target EKS cluster.')
    return verify_eks_api(target[1], {'name': target[2], 'arn': arn})


def prepare_eks_environment(plan, *, require_bindings=False):
    env = os.environ.copy()
    checked_clusters = set()
    endpoint_error = None
    for role in plan['roles']:
        binding = role.get('binding')
        if binding and binding['cluster']['arn'] not in checked_clusters:
            cluster = binding['cluster']
            try:
                env = verify_eks_api(plan['region'], cluster, env)
            except EKSPreparationCheckError as error:
                if not error.category.startswith('kube_') and error.category != 'missing_kubectl':
                    raise
                # The AWS cluster ARN matched. Its identity associations can still
                # be inspected through the regional AWS API if kubectl is blocked.
                endpoint_error = endpoint_error or error
            checked_clusters.add(cluster['arn'])
    try:
        conflicts = pod_identity_conflicts(plan, require_present=True) if require_bindings else pod_identity_conflicts(plan)
    except PreparationError as error:
        if endpoint_error is None:
            raise
        # An incomplete lookup cannot establish that the remaining service accounts are free.
        category = error.category if error.category in POD_IDENTITY_CHECK_RECOVERY else 'aws_error'
        endpoint_error.diagnostic['podIdentityCheckFailure'] = category
        raise endpoint_error from None
    if conflicts:
        if endpoint_error is None:
            cluster = next(role['binding']['cluster'] for role in plan['roles'] if role.get('binding')
                           and role['binding']['cluster']['name'] == conflicts[0]['cluster'])
            endpoint_error = EKSPreparationCheckError(plan['region'], cluster, 'pod_identity_conflict')
        endpoint_error.diagnostic['conflicts'] = conflicts
    if endpoint_error:
        raise endpoint_error
    return env


def reviewed_pod_associations(plan, *, require_present=False, budget=None):
    """Read existing EKS associations for the reviewed service accounts before binding them."""
    region, account = plan['region'], plan['account']
    associations = []
    for role in plan['roles']:
        binding = role.get('binding')
        if not binding or binding['method'] != 'pod':
            continue
        cluster = binding['cluster']
        name, expected = cluster['name'], role['arn']
        cluster_match = re.fullmatch(r'arn:([a-z0-9-]+):eks:([a-z0-9-]+):([0-9]{12}):cluster/([A-Za-z0-9_-]+)',
                                     cluster['arn'])
        if not cluster_match or cluster_match.groups()[1:] != (region, account, name):
            raise PreparationError('The Pod Identity cluster ARN differs from the reviewed account, Region or cluster name.')
        role_prefix = f'arn:{cluster_match[1]}:iam::{account}:role/'
        if not expected.startswith(role_prefix) or not re.fullmatch(r'[!-~]+', expected[len(role_prefix):]):
            raise PreparationError('The Pod Identity role ARN differs from the reviewed AWS account.')

        namespace, service_account = binding.get('namespace'), binding.get('serviceAccount')
        if 'namespace' not in binding and 'serviceAccount' not in binding:
            # Earlier bundles stored the same generated identity as a display label.
            prefix = name + ' · '
            target = binding.get('target', '')
            namespace, _, service_account = target[len(prefix):].partition('/') if target.startswith(prefix) else ('', '', '')
        if not all(isinstance(value, str) and re.fullmatch(r'[a-z0-9][a-z0-9.-]*', value)
                   for value in (namespace, service_account)):
            raise PreparationError(f'The preparation plan does not identify a valid namespace and service account for {name}. '
                                   'Regenerate deployment preparation for the selected service account.')

        scope = {'clusterName': name, 'namespace': namespace, 'serviceAccount': service_account}
        common = ('--cluster-name', name, *AWS_CHECK_TIMEOUTS)
        listed = aws(region, 'eks', 'list-pod-identity-associations', *common, '--namespace', namespace,
                     '--service-account', service_account, timeout=(min(CHECK_PROCESS_TIMEOUT, budget.timeout())
                                                                   if budget else CHECK_PROCESS_TIMEOUT))
        matches = listed.get('associations') if isinstance(listed, dict) else None
        message = (f'EKS did not return a verifiable Pod Identity association for {name} · {namespace}/{service_account}. '
                   'Retry deployment preparation to read the current association.')
        if not isinstance(matches, list) or len(matches) > 1 or listed.get('nextToken'):
            raise PreparationError(message, category='aws_error')
        if not matches:
            if require_present:
                raise PreparationError(f'Pod Identity is missing for {name} · {namespace}/{service_account}. '
                                       f'Ask the EKS administrator to bind {expected}.')
            continue
        summary = matches[0]
        if not isinstance(summary, dict) or any(summary.get(k) != v for k, v in scope.items()):
            raise PreparationError(message, category='aws_error')
        association_id = summary.get('associationId')
        if not isinstance(association_id, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', association_id):
            raise PreparationError(message, category='aws_error')
        detail = aws(region, 'eks', 'describe-pod-identity-association', *common,
                     '--association-id', association_id, timeout=(min(CHECK_PROCESS_TIMEOUT, budget.timeout())
                                                                   if budget else CHECK_PROCESS_TIMEOUT))
        association = detail.get('association') if isinstance(detail, dict) else None
        identity = {**scope, 'associationId': association_id}
        if not isinstance(association, dict) or any(association.get(k) != v for k, v in identity.items()):
            raise PreparationError(message, category='aws_error')
        actual = association.get('roleArn')
        if not isinstance(actual, str) or not re.fullmatch(r'arn:[a-z0-9-]+:iam::[0-9]{12}:role/[!-~]+', actual):
            raise PreparationError(message, category='aws_error')
        associations.append((expected, association))
    return associations


def pod_identity_conflicts(plan, *, require_present=False):
    return [
        {'cluster': association['clusterName'], 'namespace': association['namespace'],
         'serviceAccount': association['serviceAccount'], 'expectedRole': expected, 'actualRole': association['roleArn']}
        for expected, association in reviewed_pod_associations(plan, require_present=require_present)
        if association['roleArn'] != expected
    ]

def prepare_identity_provider(call, plan, binding, *, verify_only=False):
    cluster = binding['cluster']
    actual = verify_cluster(call, cluster)
    if binding['method'] == 'pod':
        args = ('--cluster-name', cluster['name'], '--addon-name', 'eks-pod-identity-agent')
        addon = call('eks', 'describe-addon', *args, missing='ResourceNotFoundException')
        if addon is None:
            if 'observedAgentReady' in binding:
                if not binding['observedAgentReady']:
                    raise PreparationError('Repair the existing EKS Pod Identity Agent DaemonSet and collect fresh EKS results.')
                return
            if verify_only:
                raise PreparationError(f'Ask the EKS administrator to confirm a Ready Pod Identity Agent on {cluster["name"]}.')
            addon = call('eks', 'create-addon', *args)
        if addon['addon']['status'] != 'ACTIVE':
            if verify_only:
                raise PreparationError(f'The Pod Identity Agent on {cluster["name"]} is not ACTIVE.')
            call('eks', 'wait', 'addon-active', *args)
        return

    issuer = binding['issuer']
    if actual.get('identity', {}).get('oidc', {}).get('issuer') != issuer:
        raise PreparationError(f'The OIDC issuer for EKS cluster {cluster["name"]} differs from the reviewed plan. '
                               'The plan uses this issuer to let the Kubernetes service account assume its IAM role. '
                               'Select the current cluster in the wizard and generate a fresh preparation directory.')
    provider = f'arn:aws:iam::{plan["account"]}:oidc-provider/{issuer.removeprefix("https://")}'
    args = ('--open-id-connect-provider-arn', provider)
    current = call('iam', 'get-open-id-connect-provider', *args, missing='NoSuchEntity')
    if current is None:
        if verify_only:
            raise PreparationError(f'Ask the IAM administrator to configure the OIDC provider {provider}.')
        try:
            run(['eksctl', 'utils', 'associate-iam-oidc-provider', '--cluster', cluster['name'],
                 '--region', plan['region'], '--approve'])
        except PreparationError as error:
            if error.unavailable:
                raise PreparationError('This machine could not start eksctl to prepare IAM for the EKS workload. '
                                       'Verify eksctl version works in this terminal before rerunning.') from None
            detail = f' Technical details: eksctl exit code {error.exit_code}.' if error.exit_code is not None else ''
            raise PreparationError(f'Could not confirm the IAM OIDC provider for EKS cluster {cluster["name"]}. '
                                   f'Ask the AWS administrator to check the provider for {issuer} and permissions '
                                   f'to associate it, then rerun preparation from the same directory.{detail}') from None
        current = call('iam', 'get-open-id-connect-provider', *args)
    if 'sts.amazonaws.com' not in current['ClientIDList']:
        if verify_only:
            raise PreparationError(f'Ask the IAM administrator to add audience sts.amazonaws.com to {provider}.')
        call('iam', 'add-client-id-to-open-id-connect-provider', *args, '--client-id', 'sts.amazonaws.com')
        if 'sts.amazonaws.com' not in call('iam', 'get-open-id-connect-provider', *args)['ClientIDList']:
            raise PreparationError(f'The IAM OIDC provider for {cluster["name"]} does not yet list the required '
                                   'audience sts.amazonaws.com. Verify the provider in IAM, then rerun when '
                                   'that audience appears.')


def grant_eks_access(call, cluster, console_role, *, verify_only=False):
    verify_cluster(call, cluster)
    args = ('--cluster-name', cluster['name'], '--principal-arn', console_role)
    entry = call('eks', 'describe-access-entry', *args, missing='ResourceNotFoundException')
    if entry is None:
        if verify_only:
            raise PreparationError(f'Ask the EKS administrator to create an access entry for {console_role} on {cluster["name"]}.')
        entry = call('eks', 'create-access-entry', *args, '--type', 'STANDARD')
    if entry['accessEntry']['type'] != 'STANDARD':
        raise PreparationError(f'The access entry for Console role {console_role} on EKS cluster {cluster["name"]} '
                               f'is {entry["accessEntry"]["type"]}. Console requires a STANDARD access entry. '
                               'Ask the EKS administrator to compare the existing entry with the reviewed plan '
                               'or select a different Console role in the wizard.')

    def ready():
        return any(item['policyArn'] == ADMIN_POLICY and item['accessScope']['type'] == 'cluster'
                   for item in call('eks', 'list-associated-access-policies', *args)['associatedAccessPolicies'])

    if not ready():
        if verify_only:
            raise PreparationError(f'Ask the EKS administrator to grant {ADMIN_POLICY} at cluster scope to {console_role} on {cluster["name"]}.')
        call('eks', 'associate-access-policy', *args, '--policy-arn', ADMIN_POLICY, '--access-scope', 'type=cluster')
        if not ready():
            raise PreparationError(f'EKS has not confirmed the cluster-wide Console access policy on {cluster["name"]}. '
                                   f'Ask the EKS administrator to verify that {console_role} has the reviewed access '
                                   'policy and cluster scope, then rerun preparation to confirm.')


def receipt_for(plan):
    digest = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
    return {'planSha256': digest, 'status': 'prepared'}


def load_policy_files(plan, directory):
    # Previously generated bundles embedded their policies in the plan.
    if 'version' not in plan:
        return plan
    if plan['version'] != PLAN_VERSION:
        raise PreparationError('Unsupported preparation plan version. Generate a new directory with the wizard.')
    access = plan['accessCluster']
    if access and (access['policyArn'] != ADMIN_POLICY or access['accessScope'] != 'type=cluster'):
        raise PreparationError('The EKS access policy or scope differs from the supported Console grant. Regenerate the preparation directory.')

    root = directory.resolve()

    def read(reference):
        name = reference['file']
        path = (root / name).resolve()
        if Path(name).is_absolute() or not path.is_relative_to(root):
            raise PreparationError(f'Policy file {name} must be inside the preparation directory.')
        try:
            raw = path.read_bytes()
        except OSError as error:
            raise PreparationError(f'Cannot read {name}. Restore it from the reviewed preparation directory and retry.') from error
        if hashlib.sha256(raw).hexdigest() != reference['sha256']:
            raise PreparationError(f'Policy file {name} differs from the preparation plan. Restore the reviewed file and retry.')
        return json.loads(raw)

    roles = []
    for role in plan['roles']:
        trust = read(role['trust'])
        policies = [{**policy, 'document': read(policy['document'])} for policy in role['policies']]
        roles.append({**role, 'trust': trust, 'policies': policies})
    return {**plan, 'roles': roles}


def bind_service_account(script, env=None):
    try:
        with tempfile.TemporaryDirectory() as temp:
            isolated = Path(temp) / Path(script).name
            shutil.copyfile(script, isolated)
            binding_env = {**(os.environ if env is None else env),
                           'AUTOMQ_BINDING_RECEIPTS': str(Path(script).resolve().parent / '.binding-receipts')}
            run(['bash', str(isolated)], env=binding_env)
    except PreparationError as error:
        detail = str(error).lower()
        if error.unavailable or 'command not found' in detail:
            recovery = ('The script could not start Bash, the AWS CLI or kubectl. Verify these commands run from '
                        'this terminal, or send the preparation directory to the platform team.')
        elif error.code in {'AccessDenied', 'AccessDeniedException', 'UnauthorizedOperation',
                            'ExpiredToken', 'ExpiredTokenException'}:
            recovery = (f'AWS returned {error.code} while setting up the service-account binding. Verify the AWS '
                        'CLI account and identity with aws sts get-caller-identity. For an expired session, sign '
                        'in again. For a denied request, ask your AWS administrator to review the binding script '
                        'and permissions for this target.')
        elif 'forbidden' in detail or 'unauthorized' in detail:
            recovery = ('Kubernetes denied access to the target. Ask the EKS administrator to verify that the '
                        'identity running the script can read and prepare the target namespace and service account.')
        elif 'the pod identity association uses a different iam role' in detail or 'conflicting serviceaccount role' in detail:
            recovery = ('The service account already uses a different IAM role. Ask the EKS administrator to '
                        'compare the existing binding with the reviewed plan or select a different service account.')
        elif error.timed_out:
            recovery = ('The service-account binding did not finish within the time limit. AWS or Kubernetes '
                        'changes from this step may already be in place. Ask the platform team to verify the '
                        'target binding before rerunning preparation from the same directory.')
        elif kube_check_category(error) == 'kube_network':
            recovery = ('The binding command did not finish. Check access to the EKS '
                        'Kubernetes API from this machine. If the network is unavailable here, ask the platform '
                        'team to run the original preparation script on a machine that can reach the target.')
        else:
            recovery = ('Ask the platform team to check the target namespace, service account and the IAM binding '
                        f'using {Path(script).name} from the reviewed preparation directory.')
        status = f'\nTechnical details: binding script exit code {error.exit_code}.' if error.exit_code is not None else ''
        raise PreparationError(recovery + status) from None


def verify_preparation_account(plan):
    account = aws(plan['region'], 'sts', 'get-caller-identity')['Account']
    if account != plan['account']:
        raise PreparationError(f'The AWS CLI is using account {account}. This preparation expects account {plan["account"]} '
                               f'in {plan["region"]}. No deployment permissions changed in this run. '
                               'Switch to the expected AWS CLI account and verify it with aws sts get-caller-identity.')


def permission_statements(document):
    statements = policy_document(document)['Statement']
    if isinstance(statements, dict):
        statements = [statements]
    for statement in statements:
        body = {key: value for key, value in statement.items() if key != 'Sid'}
        for key in ('Action', 'NotAction', 'Resource', 'NotResource'):
            if isinstance(body.get(key), str):
                body[key] = [body[key]]
        if 'Action' in body and 'Resource' in body:
            actions, resources = body.pop('Action'), body.pop('Resource')
            for action, resource in product(actions, resources):
                yield json.dumps({**body, 'Action': [action], 'Resource': [resource]}, sort_keys=True)
        else:
            yield json.dumps(body, sort_keys=True)


def verify_role_permissions(call, role):
    args = ('--role-name', role['name'])
    actual = call('iam', 'get-role', *args, missing='NoSuchEntity')
    if not actual or actual['Role']['Arn'] != role['arn']:
        raise ExistingRoleCheckError('Ask the IAM administrator to prepare the reviewed role {0}.', role['arn'])
    if policy_document(actual['Role']['AssumeRolePolicyDocument']) != policy_document(role['trust']):
        raise ExistingRoleCheckError('Ask the IAM administrator to reconcile the trust policy on {0}.', role['arn'])
    profile = role.get('instanceProfile') or role.get('existingInstanceProfile')
    if profile:
        found = call('iam', 'get-instance-profile', '--instance-profile-name', profile['name'], missing='NoSuchEntity')
        instance = found['InstanceProfile'] if found else {}
        if (instance.get('Arn') != profile['arn'] or
                {entry['Arn'] for entry in instance.get('Roles', [])} != {role['arn']}):
            raise ExistingRoleCheckError('Ask the IAM administrator to attach {0} to {1}.', role['arn'], profile['arn'])
    required = {statement for policy in role['policies'] for statement in permission_statements(policy['document'])}
    attached = call('iam', 'list-attached-role-policies', *args)['AttachedPolicies']
    expected_arns = {policy['arn'] for policy in role['policies']}
    attached = sorted(attached, key=lambda item: item['PolicyArn'] not in expected_arns)
    for item in attached:
        if not required:
            return
        policy_args = ('--policy-arn', item['PolicyArn'])
        current = call('iam', 'get-policy', *policy_args)['Policy']
        version = call('iam', 'get-policy-version', *policy_args, '--version-id', current['DefaultVersionId'])
        required.difference_update(permission_statements(version['PolicyVersion']['Document']))
    if required:
        for name in call('iam', 'list-role-policies', *args)['PolicyNames']:
            inline = call('iam', 'get-role-policy', *args, '--policy-name', name)
            required.difference_update(permission_statements(inline['PolicyDocument']))
            if not required:
                return
        raise ExistingRoleCheckError('Could not match all reviewed policy statements on {0}. '
                                     'Ask the IAM administrator to compare the attached or inline permissions with the role guide.', role['arn'])


def verify_existing_roles(plan):
    def call(*args, **kwargs):
        return aws(plan['region'], *args, **kwargs)

    verify_preparation_account(plan)
    kafka, console = plan['roles']
    verify_private_dns(plan)
    for role in (kafka, console):
        verify_role_permissions(call, role)
    env = prepare_eks_environment(plan, require_bindings=True)
    verify_managed_scheduling(plan, env)
    with tempfile.TemporaryDirectory(prefix='automq-role-check-') as temporary:
        kubeconfig = Path(temporary) / 'config'
        for role in (kafka, console):
            binding = role.get('binding')
            if not binding:
                continue
            prepare_identity_provider(call, plan, binding, verify_only=True)
            cluster = binding['cluster']
            namespace, separator, name = binding['target'].split(' · ', 1)[1].partition('/')
            if not separator or not namespace or not name:
                raise PreparationError('The reviewed plan does not identify a Kubernetes service account.')
            env = verify_eks_api(plan['region'], cluster, env, kubeconfig_path=kubeconfig)
            command = ['kubectl', '--kubeconfig', str(kubeconfig), '--context', cluster['arn'],
                       KUBECTL_CHECK_TIMEOUT, '-n', namespace, 'get', 'serviceaccount', name, '-o', 'json']
            try:
                account = json.loads(run(command, env=env, timeout=CHECK_PROCESS_TIMEOUT))
            except PreparationError:
                raise PreparationError(f'Ask the EKS administrator to verify the service account {binding["target"]} '
                                       'and allow the deployment identity to read it.') from None
            if binding['method'] == 'irsa' and account.get('metadata', {}).get('annotations', {}).get(
                    'eks.amazonaws.com/role-arn') != role['arn']:
                raise PreparationError(f'Ask the EKS administrator to bind {role["arn"]} to {binding["target"]} using IRSA.')
    if plan['accessCluster']:
        grant_eks_access(call, plan['accessCluster'], console['arn'], verify_only=True)
    return True


def apply(plan):
    def call(*args, **kwargs):
        return aws(plan['region'], *args, **kwargs)

    verify_preparation_account(plan)
    kafka, console = plan['roles']
    if plan['accessCluster'] and kafka['arn'] == console['arn']:
        raise PreparationError('Select a dedicated Console IAM role before granting EKS cluster access.')
    verify_private_dns(plan)

    # Establish reachability for every cluster that needs a Kubernetes binding before any mutations.
    binding_env = prepare_eks_environment(plan)
    verify_managed_scheduling(plan, binding_env)

    ready, blocked, skipped = [], [], []

    def step(label, action, *args, enabled=True):
        if not enabled:
            skipped.append(label)
            return False
        try:
            action(*args)
        except PreparationError as error:
            blocked.append(label)
            print(f'Could not confirm {label}.\n{error}', file=sys.stderr, flush=True)
            return False
        ready.append(label)
        print(f'{label}: ready', flush=True)
        return True

    prepared = True
    console_binding_ready = False
    # Check EKS identity prerequisites and IAM role trust before applying role permissions and bindings.
    for role in plan['roles']:
        binding = role.get('binding')
        provider_ready = not binding or step(f'EKS identity provider for {binding["target"]}', prepare_identity_provider,
                                             call, plan, binding)
        valid_role = step(f'IAM role {role["name"]}', role_ready, call, role, enabled=provider_ready)
        profile = role.get('instanceProfile')
        profile_ready = not profile or step(f'EC2 instance profile {profile["name"]}',
                                            instance_profile_ready, call, role, enabled=valid_role)
        iam_ready = step(f'AWS permissions for {role["name"]}', grant_aws_permissions, call, role,
                         enabled=valid_role and profile_ready)
        binding_ready = valid_role
        if binding:
            binding_ready = step(f'Kubernetes service account {binding["target"]}', bind_service_account,
                                 binding['script'], binding_env, enabled=valid_role)
        if role is console:
            console_binding_ready = binding_ready
        prepared = prepared and iam_ready and binding_ready
    # Only the Console role manages Kafka workloads in the target Kubernetes cluster.
    if plan['accessCluster']:
        access_ready = step(f'Console access to Kafka EKS {plan["accessCluster"]["name"]}', grant_eks_access,
                            call, plan['accessCluster'], console['arn'], enabled=console_binding_ready)
        prepared = prepared and access_ready
    if not prepared:
        print(f'\nPreparation status for AWS account {plan["account"]} in {plan["region"]}', file=sys.stderr)
        for status, labels in (('Ready', ready), ('Needs attention', blocked), ('Waiting for prerequisites', skipped)):
            if labels:
                print(status, file=sys.stderr)
                for label in labels:
                    print(f'  - {label}', file=sys.stderr)
    return prepared


def workload_identity_receipt(directory, plan):
    path = directory / WORKLOAD_RECEIPT
    if not path.exists() and not path.is_symlink():
        return {}
    if path.is_symlink():
        raise PreparationError(f'Restore the original {WORKLOAD_RECEIPT} before continuing.')
    saved = json.loads(path.read_text())
    if (not isinstance(saved, dict) or saved.get('planSha256') != receipt_for(plan)['planSha256']
            or any(saved.get(key) is not None and not re.fullmatch(r'[a-zA-Z0-9_-]+', str(saved[key]))
                   for key in ('roleId', 'associationId'))):
        raise PreparationError(f'{WORKLOAD_RECEIPT} belongs to a different plan. Restore the original reviewed deployment and retry.')
    return saved


def prepare_workload_identity(plan, directory):
    verify_preparation_account(plan)

    def call(*args, **kwargs):
        return aws(plan['region'], *args, **kwargs)

    role, = plan['roles']
    binding = role['binding']
    cluster = verify_cluster(call, binding['cluster'])
    if binding['method'] == 'irsa' and cluster.get('identity', {}).get('oidc', {}).get('issuer') != binding['issuer']:
        raise PreparationError('The selected EKS cluster no longer uses the reviewed OIDC issuer. Save a fresh plan before preparing the IRSA role.')
    namespace, service_account = binding['namespace'], binding['serviceAccount']
    scope = ('--cluster-name', binding['cluster']['name'], '--namespace', namespace, '--service-account', service_account)
    pod = binding['method'] == 'pod'

    def association(budget=None):
        current = reviewed_pod_associations(plan, budget=budget)
        if not current:
            return None
        expected, actual = current[0]
        if actual['roleArn'] != expected or actual.get('targetRoleArn') or actual.get('disableSessionTags'):
            raise PreparationError(f'{namespace}/{service_account} has a conflicting EKS Pod Identity association. '
                                   'Ask the EKS administrator to inspect the association or select a dedicated service account.')
        return actual

    bound = association() if pod else None
    previous = workload_identity_receipt(directory, plan)
    reviewed = receipt_for(plan)
    association_id = previous.get('associationId')
    if bound is not None and association_id and bound['associationId'] != association_id:
        raise PreparationError(f'The association for {namespace}/{service_account} changed after preparation. '
                               'Ask the EKS administrator to inspect the original association.')

    def save(role_id, association_id):
        result = {**reviewed, 'roleId': role_id, 'associationId': association_id}
        with tempfile.NamedTemporaryFile('w', dir=directory, prefix='.kafka-identity-', delete=False) as output:
            json.dump(result, output)
        Path(output.name).replace(directory / WORKLOAD_RECEIPT)

    role_args = ('--role-name', role['name'])
    policy, = role['policies']
    policy_args = (*role_args, '--policy-name', WORKLOAD_INLINE_POLICY)
    if role['create']:
        actual = role_ready(call, role)
        role_id = actual['RoleId']
        if previous.get('roleId', role_id) != role_id:
            raise PreparationError(f'IAM role {role["arn"]} changed since it was prepared. Review the original resources before retrying.')
        save(role_id, association_id)
        current = call('iam', 'get-role-policy', *policy_args, missing='NoSuchEntity')
        if current is None:
            call('iam', 'put-role-policy', *policy_args, '--policy-document', json.dumps(policy['document']))
        elif policy_document(current['PolicyDocument']) != policy_document(policy['document']):
            raise PreparationError(f'The policy {WORKLOAD_INLINE_POLICY} on {role["arn"]} differs from the reviewed policy. '
                                   'Ask the IAM administrator to inspect it before retrying.')
    else:
        # The administrator owns this role. Verify its identity and leave its policies untouched.
        current = call('iam', 'get-role', *role_args, missing='NoSuchEntity')
        if not current or current['Role']['Arn'] != role['arn']:
            raise PreparationError(f'Ask the IAM administrator to prepare the reviewed role {role["arn"]}.')
        role_id = None
    if pod and bound is None:
        created = call('eks', 'create-pod-identity-association', *scope, '--role-arn', role['arn'],
                       '--client-request-token', reviewed['planSha256'],
                       '--tags', json.dumps({'automq-deployment': plan['deployment']}))['association']
        association_id = created['associationId']
        save(role_id, association_id)
        def probe(budget):
            observed = association(budget)
            if observed is None:
                return Observation(State.PENDING)
            # Same existing ID-matching requirement. A conflicting ID is terminal.
            return Observation(State.READY if observed['associationId'] == association_id else State.FAILED)

        result = wait(probe, Policy(90, 2, CHECK_PROCESS_TIMEOUT),
                      on_progress=lambda progress: stderr_progress('EKS Pod Identity association', progress))
        if result.state is not State.READY:
            raise PreparationError(f'The association for {namespace}/{service_account} is not yet visible. '
                                   'Check the association in Amazon EKS and retry preparation from the same folder.')
    save(role_id, association_id)


def run_workload_preparation():
    directory = Path(__file__).resolve().parent
    try:
        with operation_lock(directory, inherit=True):
            plan = json.loads((directory / WORKLOAD_PLAN).read_text())
            if len(plan['roles']) != 1 or plan['accessCluster'] is not None or not plan['roles'][0].get('binding'):
                raise PreparationError('The reviewed Kafka IAM plan must contain one Kafka role and no EKS access grant.')
            prepare_workload_identity(load_policy_files(plan, directory), directory)
    except (DeploymentBusy, OSError, PreparationError, ValueError, KeyError, TypeError) as error:
        print(str(error), file=sys.stderr)
        print('Check the Kafka IAM role, its trust and the EKS service account in the reviewed plan. Retry the same preparation command.', file=sys.stderr)
        return 1
    print(f'Kafka IAM preparation succeeded. Keep {WORKLOAD_RECEIPT} with the deployment files.')
    return 0


def main():
    os.umask(0o077)
    if sys.argv[1:] == ['--kafka-identity']:
        return run_workload_preparation()
    verify_only = sys.argv[1:] == ['--verify-only']
    if sys.argv[1:] and not verify_only:
        print('Usage: deployment_preparation.py [--verify-only]', file=sys.stderr)
        return 2
    preparation = Path.cwd()
    parent = preparation.parent
    in_bundle = (preparation.name == 'deployment-preparation'
                 and ((parent / LOCK_NAME).is_file() or (parent / 'review.json').is_file()
                      or (parent.name == 'records' and (parent.parent / '.bundle-v1').is_file())))
    try:
        with operation_lock(parent if in_bundle else preparation, inherit=True):
            return run_preparation(verify_only)
    except DeploymentBusy as error:
        print(str(error), 'Wait for that operation to finish, then rerun the command.', file=sys.stderr)
        return 1
    except OSError as error:
        print(f'Could not lock {preparation}. Check the folder and its permissions before retrying. {error.strerror}',
              file=sys.stderr)
        return 1


def run_preparation(verify_only):
    result = Path(RESULT_FILE)
    retry_command = shlex.join(['bash', str(Path.cwd() / ('verify-deployment.sh' if verify_only else 'prepare-deployment.sh'))])
    try:
        if not verify_only:
            result.unlink(missing_ok=True)
        plan = json.loads(Path(PLAN_FILE).read_text())
        if not isinstance(plan, dict) or not isinstance(plan.get('roles'), list):
            raise PreparationError(f'The original {PLAN_FILE} must contain a preparation plan with a roles list. '
                                   'Restore it from the reviewed deployment directory before trying again. '
                                   'No AWS or Kubernetes calls were started.')
        # Load every reviewed policy before making any AWS or Kubernetes calls.
        check = verify_existing_roles if verify_only else apply
        if not check(load_policy_files(plan, Path.cwd())):
            raise PreparationError('Deployment preparation did not finish. Some AWS or EKS changes may already be in place. '
                                   f'No new {RESULT_FILE} was produced.\n'
                                   'After resolving the reported items, rerun the original preparation command. '
                                   'The script checks the existing resources before applying changes.\n'
                                   f'{retry_command}\n'
                                   'If you need an administrator, send them this preparation directory and the status above. '
                                   'Use a machine with access to the target AWS account and, for EKS, the Kubernetes API. '
                                   f'Return {RESULT_FILE} to the wizard operator after the command succeeds.')
        with tempfile.NamedTemporaryFile('w', dir='.', prefix='.preparation-result-', delete=False) as output:
            json.dump(receipt_for(plan), output)
        Path(output.name).replace(result)
        print(f'Deployment permissions are ready. Result saved to {RESULT_FILE}. If you ran this script for someone else, send them this file.')
        return 0
    except KeyboardInterrupt:
        print('Deployment preparation was interrupted before it confirmed every step. Some changes may already be '
              'in place. Check the target state before rerunning the original preparation command. '
              f'Return preparation-result.json only after preparation succeeds.\n{retry_command}',
              file=sys.stderr)
        return 130
    except DNSPreparationCheckError as error:
        print(DNS_CHECK_PREFIX + error.category, file=sys.stderr)
        print(str(error), DNS_CHECK_RECOVERY[error.category],
              'PrivateZone must be true, and VPCs must list the target VPC ID and Region.',
              shlex.join(dns_check_command(plan['region'], plan['privateDns']['zoneId'])),
              'This run stopped before changing IAM or Kubernetes resources.',
              f'Retry from the same directory after correcting the issue.\n{retry_command}', sep='\n', file=sys.stderr)
        return 1
    except SchedulingPreparationError as error:
        print(SCHEDULING_CHECK_PREFIX + 'managed-node-group', file=sys.stderr)
        print(str(error), 'This run stopped before changing IAM or Kubernetes resources.',
              f'Retry from the same directory after correcting the issue.\n{retry_command}', sep='\n', file=sys.stderr)
        return 1
    except EKSPreparationCheckError as error:
        print(EKS_CHECK_PREFIX + json.dumps(error.diagnostic), file=sys.stderr)
        print(str(error), file=sys.stderr)
        identity_failure = error.diagnostic.get('podIdentityCheckFailure')
        if identity_failure:
            print(POD_IDENTITY_CHECK_RECOVERY[identity_failure], file=sys.stderr)
        print('Deployment preparation stopped before changing IAM or Kubernetes resources in this run.',
              f'No new {RESULT_FILE} was produced.', file=sys.stderr)
        for conflict in error.diagnostic.get('conflicts', []):
            print(f'{conflict["cluster"]} · {conflict["namespace"]}/{conflict["serviceAccount"]} already uses '
                  f'{conflict["actualRole"]}. The plan specifies {conflict["expectedRole"]}.', file=sys.stderr)
        if error.category == 'pod_identity_conflict':
            return 1
        print('Use the same AWS CLI identity to verify the target EKS configuration and network.',
              eks_endpoint_command(error.region, error.cluster), file=sys.stderr, sep='\n')
        print('Run this read-only probe from this machine. JSON with gitVersion confirms network access to the API.',
              eks_probe_command(error.region, error.cluster), file=sys.stderr, sep='\n')
        print('If only an administrator machine can reach the cluster, send it this preparation directory.',
              f'After the probe succeeds, rerun {retry_command}', file=sys.stderr, sep='\n')
        return 1
    except PreparationError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError):
        print(f'Deployment preparation stopped before saving {RESULT_FILE}. Check that this directory contains '
              f'the complete reviewed {PLAN_FILE} and its policy files, and that it is writable. '
              f'Restore the original preparation files before retrying.\n{retry_command}',
              file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
