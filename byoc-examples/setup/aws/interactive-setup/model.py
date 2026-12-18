"""AWS decision constraints and CMP request mapping."""
import copy
import json
import math
from i18n import tr
from core import SetupError

SYSTEM_LISTENER_NAMES = {
    'PLAINTEXT': 'PLAINTEXT',
    'SASL_PLAINTEXT': 'BROKER_SASL',
    'SASL_SSL': 'BROKER_SASL_SSL',
    'SSL': 'BROKER_MTLS',
}

EFS_MAX_THROUGHPUT = 1024
FSX_TIERS = ((384, 150), (768, 300), (1536, 600))
FSX_MAX_FILE_SYSTEMS = 16
MAX_NODE_COUNT = 100
TARGET_UTILIZATION = 0.8
# CMP release aws_5.5.yaml, independent of the chart's appVersion.
CONSOLE_DATA_PLANE_VERSIONS = {
    '8.4.7-aws': '5.5.6', '8.4.8-aws': '5.5.7',
    '8.4.9-aws': '5.5.8', '8.4.10-aws': '5.5.8', '8.4.11-aws': '5.5.8', '8.4.12-aws': '5.5.8',
    '8.4.13-aws': '5.5.9', '8.4.14-aws': '5.5.11', '8.4.15-aws': '5.5.15', '8.4.16-aws': '5.5.16',
    '8.4.17-aws': '5.5.16', '8.4.18-aws': '5.5.16', '8.4.19-aws': '5.5.17',
}
LEGACY_DATA_PLANE_VERSION = '5.5.6'
DIRECT_HELM_DEFAULT_VERSION = '5.5.16'
DIRECT_HELM_MINIMUM_VERSION = (5, 5, 15)


def supports_direct_helm_version(version):
    parts = version.split('.') if isinstance(version, str) else []
    if len(parts) != 3 or not all(part.isascii() and part.isdecimal() for part in parts):
        return False
    try:
        return tuple(map(int, parts)) >= DIRECT_HELM_MINIMUM_VERSION
    except ValueError:
        return False


def cluster_version(home):
    return CONSOLE_DATA_PLANE_VERSIONS.get(console_image_tag(home), LEGACY_DATA_PLANE_VERSION)


def console_image_tag(home):
    return home.get('image', '').rsplit('/', 1)[-1].partition(':')[2]


def load_instance_configs(path):
    def unique_keys(pairs):
        values = {}
        for key, value in pairs:
            if key in values:
                raise SetupError(tr('The instance configuration JSON contains a duplicate key. Keep one value for each key, then restart with the corrected file.'))
            values[key] = value
        return values

    try:
        configs = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique_keys)
    except json.JSONDecodeError as error:
        raise SetupError(tr('The instance configuration JSON could not be parsed at line {0}, column {1}. Correct its syntax, then restart with the file.',
                            error.lineno, error.colno)) from None
    except UnicodeDecodeError:
        raise SetupError(tr('The instance configuration file is not UTF-8. Save it as UTF-8 JSON, then restart with the corrected file.')) from None
    except OSError:
        raise SetupError(tr('The instance configuration file could not be opened. Pass the path to a local JSON file readable by the user running the wizard.')) from None
    if not isinstance(configs, dict) or any(
        not key or key != key.strip() or not isinstance(value, str)
        for key, value in configs.items()
    ):
        raise SetupError(tr('Use a JSON object containing non-empty configuration names and string values, such as {"name":"value"}. Correct the file and pass it to the wizard again.'))
    return configs


def filesystem_peak_limit(kind):
    if kind == 'EFS_PROVISIONED':
        return (EFS_MAX_THROUGHPUT - 8) / 2.5
    return FSX_TIERS[-1][1] * FSX_MAX_FILE_SYSTEMS


def filesystem(peak, kind):
    if kind == 'EFS_PROVISIONED':
        if peak > filesystem_peak_limit(kind):
            raise SetupError(tr('The estimated peak write rate is {0} MiB/s. This EFS WAL configuration supports up to {1} MiB/s. Choose another WAL or correct the peak write estimate.',
                                peak, filesystem_peak_limit(kind)))
        throughput = max(10, math.ceil(2.5 * peak + 8))
        return {'fileSystemType': kind, 'throughputMiBpsPerFileSystem': throughput, 'fileSystemCount': 1}
    for throughput, capacity in FSX_TIERS:
        count = math.ceil(peak / capacity)
        if count <= FSX_MAX_FILE_SYSTEMS:
            return {'fileSystemType': 'ONTAP_V2', 'throughputMiBpsPerFileSystem': throughput, 'fileSystemCount': count}
    raise SetupError(tr('The estimated peak write rate is {0} MiB/s. FSx for NetApp ONTAP WAL supports up to {1} MiB/s in this configuration. Choose a different WAL or correct the estimate.',
                        peak, filesystem_peak_limit(kind)))


def estimated_node_count(instance, wal, write, read, replay, zones):
    # AWS network amplification from the AutoMQ capacity review model.
    ingress_factor, egress_factor, ingress_fixed, egress_fixed = {
        'EBSWAL': (2, 3, 0, 0),
        'S3WAL': (4.67, 4, 0, 0),
        'FSWAL': (5, 4.5, 8, 4),
    }[wal]
    ingress = ingress_factor * write + ingress_fixed + replay
    egress = egress_factor * write + egress_fixed + read + replay
    bandwidth = instance['bandwidthMiBps']
    if wal == 'EBSWAL':
        # Use the TLS benchmark where available and a conservative 80 MiB/s WAL cap.
        write_capacity = instance.get('ebsWriteMiBps', min(instance['cpu'] * 40, 80))
    else:
        write_capacity = instance.get('directWriteMiBps', instance['cpu'] * 10)
    load = max(ingress / bandwidth, egress / bandwidth, write / write_capacity) / TARGET_UTILIZATION
    # Account for the three controller nodes and estimated broker traffic skew.
    nodes = (load - 0.3) / 0.9
    if nodes > MAX_NODE_COUNT:
        return None
    count = max(3, math.ceil(nodes / zones) * zones)
    return count if count <= MAX_NODE_COUNT else None


def listeners(transport, auth):
    t, a = set(transport), set(auth)
    if not t or not a or t - {'plaintext', 'tls'} or a - {'sasl', 'anonymous', 'mtls'}:
        raise SetupError(tr('Choose at least one supported transport and authentication method.'))
    if ('plaintext' in t and not a & {'sasl', 'anonymous'} or
        'tls' in t and not a & {'sasl', 'mtls'} or
        'anonymous' in a and 'plaintext' not in t or 'mtls' in a and 'tls' not in t):
        raise SetupError(tr('The selected authentication does not cover all Kafka transports. Select SASL to cover both transports, or use Anonymous with plaintext and Mutual TLS with TLS. Return to Kafka transport to change the enabled transports.'))
    return [{'protocol': p, 'port': port} for trans, method, p, port in [
        ('plaintext', 'sasl', 'SASL_PLAINTEXT', 9102), ('plaintext', 'anonymous', 'PLAINTEXT', 9092),
        ('tls', 'sasl', 'SASL_SSL', 9112), ('tls', 'mtls', 'SSL', 9122)] if trans in t and method in a]


def request(state):
    networks = state.get('subnets', [state['subnet']])
    spec = {'pricingMode': 'UsageBased', 'reservedNodeCount': state.get('node_count', 3),
            'nodeConfig': {'paymentType': 'ON_DEMAND', 'instanceTypes': [state['instance_type']]},
            'provider': 'aws', 'region': state['home']['region'], 'scope': state['account'],
            'vpc': state['vpc']['VpcId'], 'deployType': state.get('deploy_type', 'IAAS'),
            'networks': [{'zone': x['AvailabilityZone'], 'zoneId': x['AvailabilityZoneId'], 'subnet': x['SubnetId']} for x in networks],
            'dataBuckets': [{'bucketName': state['data_bucket']}] if state.get('data_bucket') else [],
            'instanceRole': state['cluster_role']['RoleName']}
    if state.get('dns_mode') == 'public':
        spec['dnsZoneType'] = 'PUBLIC'
    elif state['zone'].get('terraform_owner'):
        spec['dnsZoneName'] = state['zone']['Name'].rstrip('.')
    else:
        spec['dnsZone'] = state['zone']['Id'].split('/')[-1]
    if state.get('cluster_security_groups'):
        spec['securityGroups'] = [x['GroupId'] for x in state['cluster_security_groups']]
    if state.get('filesystem'):
        spec['fileSystemForFsWal'] = copy.deepcopy(state['filesystem'])
    if spec['deployType'] == 'K8S':
        spec.update(kubernetesClusterId=state['eks']['name'], kubernetesNamespace=state['namespace'],
                    kubernetesServiceAccount=state['service_account'],
                    kubernetesLoadBalancerSubnets=[x['SubnetId'] for x in state['lb_subnets']])
        if state.get('schedule'):
            spec['scheduleSpec'] = state['schedule']
    auth = state.get('auth', ['sasl'])
    transport = state.get('transport', ['plaintext'])
    chosen_listeners = listeners(transport, auth)
    security = {'dataEncryptionMode': 'CPMK', 'authenticationMethods': auth,
                'transitEncryptionModes': transport, 'tlsHostnameValidationEnabled': True}
    if 'tls' in transport:
        material = state.get('tls_material', {})
        if state.get('dns_mode') != 'public':
            if not material.get('certificateChain') or not material.get('privateKey'):
                raise SetupError(tr('The deployment request is missing the server certificate chain or private key for private DNS. Return to the TLS file steps and supply both matching PEM files before reviewing the deployment again.'))
            security.update(certificateChain=material['certificateChain'], privateKey=material['privateKey'])
        ca = material.get('certificateAuthority')
        if 'mtls' in auth and not ca:
            raise SetupError(tr('The deployment request has mutual TLS enabled without a client CA bundle. Return to CA bundle for Kafka TLS and select the PEM bundle that trusts the client certificates.'))
        if ca and ('mtls' in auth or state.get('dns_mode') != 'public'):
            security['certificateAuthority'] = ca
    features = {'walMode': state.get('wal', 'EBSWAL'), 'schemaRegistryEnabled': state.get('schema', False), 'security': security}
    if spec['deployType'] == 'IAAS' and state.get('client_cidrs') and not spec.get('securityGroups') and 'cluster-sg' not in state.get('terraform_groups', {}):
        features['inboundRules'] = [
            {'listenerName': SYSTEM_LISTENER_NAMES[listener['protocol']], 'cidrs': state['client_cidrs']}
            for listener in chosen_listeners
        ]
    if state.get('metrics'):
        features['metricsExporter'] = {'prometheus': copy.deepcopy(state['metrics'])}
    if state.get('instance_configs'):
        features['instanceConfigs'] = [
            {'key': key, 'value': value} for key, value in state['instance_configs'].items()
        ]
    body = {'name': state['name'], 'version': cluster_version(state['home']), 'spec': spec, 'features': features}
    if state.get('description'):
        body['description'] = state['description']
    if state.get('tags'):
        body['tags'] = state['tags']
    return body
