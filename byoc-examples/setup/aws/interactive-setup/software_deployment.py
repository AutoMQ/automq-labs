"""Export, install and recover a reviewed AutoMQ Software Helm release."""
from hashlib import sha256
from contextlib import ExitStack
import json
from pathlib import Path
import re
import shlex
import tempfile
import time
from urllib.parse import urlencode

from core import Back, SetupError, aws_command, tags, write_private
from deployment_layout import bundle_root, section_directory
from deployment_preparation import (
    PLAN_VERSION, WORKLOAD_INLINE_POLICY, WORKLOAD_PLAN, WORKLOAD_RECEIPT, PreparationError, load_policy_files,
    pod_identity_conflicts, policy_document, reviewed_pod_associations, workload_identity_receipt,
    prepare_workload_identity, run, verify_eks_api, verify_managed_scheduling,
)
from eks import (EBS_CSI_DRIVER, SERVICE_ACCOUNT_YAML, chart_affinities, ebs_storage_class, get_kubernetes,
                 helm_zone_spread, kafka_scheduling_artifact, kubectl, update_kubeconfig, verify_kubernetes_storage,
                 verify_wal_storage, workload_identity_trust, workload_trust_matches)
from handoff import show_deployment_handoff
from i18n import tr
from model import supports_direct_helm_version
from wizard_diagnostics import mark_completed, mark_prepared, pause, record_event, safe_choices
from progress import operation
from resources import bucket_command, script
from templates import console_efs as efs


PLAN = 'software-plan.json'
RESULT = 'software-result.json'
OCI = 'oci://automq.azurecr.io/helm/automq-software-chart'
CHART_NAME_OVERRIDE = 'automq'
IMAGE_REGISTRY = 'automq.azurecr.io'
IMAGE_REPOSITORY = 'automq/automq-software'
DEPLOYMENT_LABEL = 'automq.io/software-deployment'
PORT = 9092
WAL_MOUNT = '/mnt/automq-wal'
KRAFT_CONTROLLERS = 3
BUCKET_PREPARATION = 'prepare-kafka-buckets.sh'
METADATA_CLASS_YAML = 'kafka-metadata-storage-class.yaml'
METADATA_CLASS_UID = 'kafka-metadata-storage-class.uid'
IDENTITY_PREPARATION = 'prepare-kafka-identity.sh'
IDENTITY_EXECUTION_POLICY = 'kafka-identity-execution-policy.json'
CLIENT_SECURITY_GUIDE = 'kafka-client-security.md'
EFS_PREPARATION = 'prepare-kafka-efs.py'


def efs_prepare_command(directory):
    return shlex.join(['python3', str(directory / EFS_PREPARATION), str(directory / efs.PLAN)])


def client_namespace_command(plan):
    cluster, namespace = plan['cluster'], plan['namespace']
    read = kubectl(cluster, 'get', 'namespace', namespace, '--ignore-not-found', '-o', 'name')
    create = kubectl(cluster, 'create', 'namespace', namespace)
    return f'current=$({read}) && {{ [ -n "$current" ] || {create}; }}'



def client_secret_requirements(plan):
    if plan['protocol'] == 'PLAINTEXT':
        return []
    requirements = [('tls', ('kafka-ca.crt', 'tls.crt', 'tls.key')),
                    ('clientSecret', ('client.properties',))]
    if plan['protocol'] == 'SASL_SSL':
        requirements.append(('sasl', ('client-passwords',)))
    return requirements


def client_secret_commands(plan):
    commands = []
    for field, keys in client_secret_requirements(plan):
        namespace = ('-n', plan['namespace'])
        name = plan[field]
        create = kubectl(plan['cluster'], *namespace, 'create', 'secret', 'generic', name,
                         *(f'--from-file={key}=./{key}' for key in keys))
        check = kubectl(plan['cluster'], *namespace, 'get', 'secret', name, '-o',
                        'go-template={{range $key, $value := .data}}{{println $key}}{{end}}')
        commands.append((create, check, tr('Secret {0}/{1} must contain the keys {2}. The command prints key names only.',
                                            plan['namespace'], name, ', '.join(keys))))
    return commands


def verify_client_secrets(get, plan):
    for field, keys in client_secret_requirements(plan):
        name = plan[field]
        found = get('secret', name, optional=True) or {}
        present = found.get('data', {})
        if field == 'tls' and {'kafka.crt', 'kafka.key'}.issubset(present):
            keys = ('kafka-ca.crt', 'kafka.crt', 'kafka.key')
        missing = [key for key in keys if not present.get(key)]
        if missing:
            raise SetupError(tr('Kafka Secret {0}/{1} is missing these keys or has empty values for them: {2}.',
                                plan['namespace'], name, ', '.join(missing)),
                             recovery=(tr('Use the commands in {0} to prepare or check the Secret on the reviewed EKS cluster.',
                                          CLIENT_SECURITY_GUIDE),))


def export_client_security(directory, plan):
    notes = [
        '# ' + tr('Prepare Kafka TLS and authentication Secrets'), '',
        tr('Ask your security administrator for PEM files named kafka-ca.crt, tls.crt and tls.key, and a Kafka client.properties file that uses the selected security protocol. For SASL, also obtain the server’s client-passwords file.'), '',
        tr('Use a certificate whose subject alternative names cover the bootstrap address and the broker addresses advertised to clients. The default Chart advertises Pod IPs.'),
        tr('The Kafka test Job mounts the client Secret at /client. Include any files referenced by client.properties there, or use inline credential configuration from your security administrator.'),
        tr('For SASL, client-passwords must contain the password for the selected Kafka user. The test client uses the same username and password in client.properties.'),
        tr('Run the commands from the directory containing those files, with an identity that can reach EKS and create Secrets in the Kafka namespace. If the namespace is missing, the first command creates it and requires permission to create namespaces.'), '',
        '```sh', update_kubeconfig(plan['region'], plan['cluster']) + ' && ' + client_namespace_command(plan),
        '```', '',
    ]
    for create, check, expected in client_secret_commands(plan):
        notes += ['```sh', create, '```', '', expected, '', '```sh', check, '```', '']
    write_private(directory / CLIENT_SECURITY_GUIDE, '\n'.join(notes))



def software_role_name(instance):
    return f'automq-{instance}-kafka-role'


def workload_preparation_plan(plan):
    def reference(name, document):
        return {'file': name, 'sha256': sha256(encoded_policy(document)).hexdigest()}

    arn = plan['role']
    binding = {'cluster': plan['cluster'], 'namespace': plan['namespace'], 'serviceAccount': plan['serviceAccount'],
               'method': plan['identity']}
    if plan['identity'] == 'irsa':
        binding['issuer'] = plan['issuer']
    return {
        'version': PLAN_VERSION, 'region': plan['region'], 'account': plan['account'], 'deployment': plan['instance'],
        'accessCluster': None,
        'roles': [{'arn': arn, 'name': arn.rsplit('/', 1)[-1], 'create': plan['createRole'],
                   'tags': tags(plan['instance'], 'kafka-role'), 'binding': binding,
                   'trust': reference('cluster-trust-policy.json', workload_trust(plan)),
                   'policies': [{'document': reference('cluster-permissions.json',
                                                       kafka_iam_policy(plan['dataBucket'], plan['opsBucket']))}]}],
    }


def encoded_policy(document):
    return (json.dumps(document, indent=2) + '\n').encode()


def workload_preparation_permissions(plan):
    role = plan['role']
    cluster = plan['cluster']['arn']
    ownership = {'StringEquals': {'aws:RequestTag/automq-deployment': plan['instance']}}
    statements = [
        {'Effect': 'Allow', 'Action': 'eks:DescribeCluster', 'Resource': cluster},
        {'Effect': 'Allow', 'Action': 'iam:GetRole', 'Resource': role},
    ]
    if plan['createRole']:
        statements.extend((
            {'Effect': 'Allow', 'Action': ['iam:CreateRole', 'iam:TagRole'], 'Resource': role,
             'Condition': ownership},
            {'Effect': 'Allow', 'Action': ['iam:GetRolePolicy', 'iam:PutRolePolicy'], 'Resource': role,
             'Condition': {'StringEquals': {'iam:ResourceTag/automq-deployment': plan['instance']}}},
        ))
    if plan['identity'] == 'pod':
        association = cluster.replace(':cluster/', ':podidentityassociation/') + '/*'
        statements.extend((
            {'Effect': 'Allow', 'Action': 'eks:ListPodIdentityAssociations', 'Resource': cluster},
            {'Effect': 'Allow', 'Action': 'eks:CreatePodIdentityAssociation', 'Resource': cluster,
             'Condition': ownership},
            {'Effect': 'Allow', 'Action': 'eks:DescribePodIdentityAssociation', 'Resource': association},
            {'Effect': 'Allow', 'Action': 'eks:TagResource', 'Resource': association, 'Condition': ownership},
            {'Effect': 'Allow', 'Action': 'iam:PassRole', 'Resource': role,
             'Condition': {'StringEquals': {'iam:PassedToService': 'pods.eks.amazonaws.com'}}},
        ))
    return {'Version': '2012-10-17', 'Statement': statements}


def export_workload_preparation(directory, plan):
    write_private(directory / WORKLOAD_PLAN, workload_preparation_plan(plan))
    write_private(directory / IDENTITY_EXECUTION_POLICY, workload_preparation_permissions(plan))
    for name in ('deployment_preparation.py', 'deployment_operation.py'):
        write_private(directory / name, (Path(__file__).parent / name).read_text())
    return script(directory, IDENTITY_PREPARATION, ['exec python3 deployment_preparation.py --kafka-identity'])


def workload_preparation(directory, plan):
    reviewed = workload_preparation_plan(plan)
    if json.loads((directory / WORKLOAD_PLAN).read_text()) != reviewed:
        raise SetupError(tr('The Kafka IAM preparation plan differs from the reviewed deployment. Restore the original IAM folder and retry.'))
    return load_policy_files(reviewed, directory)



def metadata_class_name(instance):
    return f'automq-{instance}-metadata'


def metadata_class_manifest(plan):
    return ebs_storage_class({'name': plan['metadataClass'], 'labels': {DEPLOYMENT_LABEL: plan['instance']}},
                             reclaim_policy='Delete')


def metadata_class_create_command(plan):
    target = update_kubeconfig(plan['region'], plan['cluster'])
    create = kubectl(plan['cluster'], 'create', '-f', METADATA_CLASS_YAML, '-o', 'jsonpath={.metadata.uid}')
    return (f'( umask 077 && {target} && {create} > {METADATA_CLASS_UID}.tmp'
            f' && test -s {METADATA_CLASS_UID}.tmp && mv {METADATA_CLASS_UID}.tmp {METADATA_CLASS_UID} )')


def software_bucket_names(instance):
    return f'automq-{instance}-data', f'automq-{instance}-ops'


def planned_bucket_records(plan):
    if plan.get('createBuckets'):
        for purpose, field in (('data-bucket', 'dataBucket'), ('ops-bucket', 'opsBucket')):
            yield purpose, {'bucket': plan[field], 'deployment': plan['instance'],
                            'account': plan['account'], 'region': plan['region']}


def verify_bucket_receipt(path, expected):
    try:
        if not path.is_symlink() and json.loads(path.read_text()) == expected:
            return
    except (OSError, ValueError):
        pass
    raise SetupError(tr('The bucket record {0} does not match this deployment. Restore the record from the original deployment folder before continuing.', path))


def verify_bucket_region(read, region, account, name):
    actual = read('s3api', 'get-bucket-location', '--bucket', name, '--expected-bucket-owner', account)
    location = actual.get('LocationConstraint') or 'us-east-1'
    if location == 'EU':
        location = 'eu-west-1'
    if location != region:
        raise SetupError(tr('S3 bucket {0} is in {1}. Choose a bucket in {2}.', name, location, region))


def kafka_iam_policy(data, ops):
    buckets = [f'arn:aws:s3:::{name}' for name in (data, ops)]
    return {'Version': '2012-10-17', 'Statement': [
        {'Sid': 'InspectKafkaBuckets', 'Effect': 'Allow', 'Resource': buckets,
         'Action': ['s3:GetBucketLocation', 's3:GetLifecycleConfiguration', 's3:ListBucket',
                    's3:ListBucketMultipartUploads']},
        {'Sid': 'ConfigureOpsRetention', 'Effect': 'Allow', 'Resource': buckets[1],
         'Action': ['s3:PutLifecycleConfiguration']},
        {'Sid': 'AccessKafkaObjects', 'Effect': 'Allow', 'Resource': [f'{bucket}/*' for bucket in buckets],
         'Action': ['s3:AbortMultipartUpload', 's3:DeleteObject', 's3:GetObject', 's3:ListMultipartUploadParts',
                    's3:PutObject', 's3:PutObjectTagging']},
    ]}


def workload_trust(plan):
    return workload_identity_trust(plan['account'], plan['namespace'], plan['serviceAccount'], plan['identity'],
                                   cluster_arn=plan['cluster']['arn'], issuer=plan.get('issuer'))


def sizing_values(state):
    spec = state['instance_spec']
    # Reserve memory for kubelet, system DaemonSets and the JVM's native memory.
    limit = int(spec['memoryGiB'] * 0.8 * 1024)
    request = min(limit, int(spec['memoryGiB'] * 0.7 * 1024))
    heap = int(limit * 0.40)
    direct = int(limit * 0.40)
    resources = {'requests': {'cpu': f'{int(spec["cpu"] * 750)}m', 'memory': f'{request}Mi'},
                 'limits': {'cpu': str(spec['cpu']), 'memory': f'{limit}Mi'}}
    env = [{'name': 'KAFKA_HEAP_OPTS', 'value': f'-Xms{heap}m -Xmx{heap}m -XX:MaxDirectMemorySize={direct}m'}]
    return resources, env, {
        's3.wal.cache.size': direct * 1024 * 1024 // 4,
        's3.block.cache.size': direct * 1024 * 1024 // 8,
        's3.wal.upload.threshold': min(512, direct // 8) * 1024 * 1024,
        's3.network.baseline.bandwidth': int(spec['bandwidthMiBps'] * 1024 * 1024),
    }


def software_plan(state):
    name = state['name']
    if name.endswith('-'):
        raise SetupError(tr('Use a Kafka cluster name that ends with a letter or digit.'))
    plan = {
        'version': 1, 'instance': state['software_instance'], 'release': name, 'namespace': state['namespace'],
        'workloadName': name if CHART_NAME_OVERRIDE in name else f'{name}-{CHART_NAME_OVERRIDE}',
        'serviceAccount': state['service_account'], 'region': state['home']['region'],
        'account': state['account'], 'cluster': {key: state['eks'][key] for key in ('name', 'arn')},
        'vpc': state['vpc']['VpcId'], 'artifactVersion': state['home']['softwareVersion'],
        'dataBucket': state['data_bucket'], 'opsBucket': state['software_ops_bucket'],
        'metadataClass': state['software_metadata_class'], 'wal': state['software_fs'],
        'placement': {'subnets': [row['SubnetId'] for row in state['subnets']],
                      'zones': [row['AvailabilityZone'] for row in state['subnets']],
                      'nodeCount': state['node_count'], 'instanceType': state['instance_type']},
        'identity': state['cluster_binding'], 'role': state['software_role'],
        'createServiceAccount': state.get('software_service_account_source') != 'existing',
        'access': state['software_access_mode'], 'protocol': state['software_protocol'],
    }
    if any(check.get('pending') for check in state.get('manual_confirmations', {}).values()):
        plan['manualChecksPending'] = True
    if state.get('software_identity_reviewed'):
        plan['createRole'] = state['software_create_role']
    if state.get('software_bucket_source') == 'create':
        plan['createBuckets'] = True
    if state.get('software_metadata_class_source') == 'create':
        plan['createMetadataClass'] = True
    if plan['identity'] == 'irsa':
        plan['issuer'] = state['eks']['identity']['oidc']['issuer']
    if plan['wal'] == 'efs':
        plan['efs'] = state['software_efs']
        if plan['efs']['source'] == 'create' and not plan['efs'].get('securityGroup'):
            raise SetupError(tr('Choose the Kafka node security group before exporting the EFS WAL deployment.'))
        plan['pvc'] = plan['instance'] + '-wal'
    if plan['wal'] == 'fsx':
        plan['pvc'] = state['software_pvc']
    if plan['protocol'] != 'PLAINTEXT':
        plan.update(tls=state['software_tls'], clientSecret=state['software_client'])
    if plan['protocol'] == 'SASL_SSL':
        plan.update(sasl=state['software_sasl'], saslUser=state['software_sasl_user'])
    if plan['access'] == 'nlb':
        plan['nlbSubnets'] = [row['SubnetId'] for row in state['lb_subnets']]
        plan['clientCidrs'] = state['software_client_cidrs']
    if state.get('capacity_mode') == 'managed':
        plan['eksScheduling'] = {
            'nodeGroup': state['nodegroup']['nodegroupName'],
            'networks': [{'zone': row['AvailabilityZone'], 'subnet': row['SubnetId']} for row in state['subnets']],
            'instanceType': state['instance_type'], 'minimumNodes': state['node_count'],
            'schedule': json.loads(state.get('schedule') or '{}'),
        }
    return plan


def chart_values(plan, state):
    data = plan['dataBucket']
    region = plan['region']
    bucket_query = urlencode({'region': region, 'endpoint': f'https://s3.{region}.amazonaws.com'})
    ops = plan['opsBucket']
    settings = {
        's3.data.buckets': f'0@s3://{data}?{bucket_query}',
        's3.ops.buckets': f'1@s3://{ops}?{bucket_query}',
    }
    mode = plan['wal']
    if mode == 's3':
        settings['s3.wal.path'] = f'0@s3://{data}?{bucket_query}'
    else:
        options = 'iops=1000&iodepth=1&sharding=12&segmentSize=251658240' if mode == 'efs' else 'iops=1000&iodepth=4'
        settings['s3.wal.path'] = f'0@nfs://{WAL_MOUNT}?{options}'
    affinity, tolerations = chart_affinities(state)
    resource, env, tuning = sizing_values(state)
    settings.update(tuning)
    # Keep wizard-owned settings tied to the reviewed compute and storage plan.
    for key, value in state.get('instance_configs', {}).items():
        if key not in settings:
            if not re.fullmatch(r'[A-Za-z0-9_.-]+', key) or '\n' in value or '\r' in value:
                raise SetupError(tr('Kafka instance settings require single-line property names and values.'))
            settings[key] = value
    controller = {'replicas': KRAFT_CONTROLLERS, 'resources': resource, 'env': env,
                  'persistence': {'metadata': {'storageClass': plan['metadataClass'],
                                               'annotations': {DEPLOYMENT_LABEL: plan['instance']}},
                                  'wal': {'enabled': False}}}
    broker = {'replicas': plan['placement']['nodeCount'] - KRAFT_CONTROLLERS, 'resources': resource, 'env': env,
              'persistence': {'wal': {'enabled': False}}}
    service_account = {'create': plan['createServiceAccount'], 'name': plan['serviceAccount']}
    if plan['identity'] == 'irsa' and plan['createServiceAccount']:
        service_account['annotations'] = {'eks.amazonaws.com/role-arn': plan['role']}
    protocol = plan['protocol']
    values = {
        'nameOverride': CHART_NAME_OVERRIDE,
        'global': {
            'automqInstanceId': plan['instance'],
            'cloudProvider': {'name': 'aws', 'credentials': 'pod://?'},
            'image': {'registry': IMAGE_REGISTRY, 'repository': IMAGE_REPOSITORY, 'tag': plan['artifactVersion']},
            'commonLabels': {DEPLOYMENT_LABEL: plan['instance']},
            'serviceAccount': service_account, 'nodeAffinities': affinity, 'tolerations': tolerations,
            **helm_zone_spread(len(plan['placement']['zones'])),
            'config': '\n'.join(f'{key}={value}' for key, value in settings.items()),
        },
        'controller': controller, 'broker': broker,
        'listeners': {'client': [{'containerPort': PORT, 'name': protocol, 'protocol': protocol}]},
    }
    if mode != 's3':
        values['extraVolumes'] = [{'name': 'kafka-wal', 'persistentVolumeClaim': {'claimName': plan['pvc']}}]
        values['extraVolumeMounts'] = [{'name': 'kafka-wal', 'mountPath': WAL_MOUNT}]
    if protocol != 'PLAINTEXT':
        values['tls'] = {'type': 'PEM', 'existingSecret': plan['tls']}
    if protocol == 'SSL':
        values['listeners']['client'][0]['sslClientAuth'] = 'required'
    if protocol == 'SASL_SSL':
        values['sasl'] = {'enabledMechanisms': 'PLAIN', 'existingSecret': plan['sasl'],
                          'client': {'users': [plan['saslUser']]}}
    return values


def nlb_manifest(plan):
    return {'apiVersion': 'v1', 'kind': 'Service',
            'metadata': {'name': f'{plan["release"]}-client-nlb', 'namespace': plan['namespace'],
                         'labels': {DEPLOYMENT_LABEL: plan['instance']},
                         'annotations': {
                             'service.beta.kubernetes.io/aws-load-balancer-type': 'external',
                             'service.beta.kubernetes.io/aws-load-balancer-nlb-target-type': 'ip',
                             'service.beta.kubernetes.io/aws-load-balancer-scheme': 'internal',
                             'service.beta.kubernetes.io/aws-load-balancer-subnets': ','.join(plan['nlbSubnets']),
                         }},
            'spec': {'type': 'LoadBalancer', 'allocateLoadBalancerNodePorts': False,
                     'loadBalancerSourceRanges': plan['clientCidrs'],
                     'ports': [{'name': 'kafka', 'protocol': 'TCP', 'port': PORT, 'targetPort': PORT}],
                     'selector': {'app.kubernetes.io/instance': plan['workloadName'],
                                  'app.kubernetes.io/component': 'controller'}}}


def software_summary(state):
    plan = software_plan(state)
    values = chart_values(plan, state)
    return [
        tr('AutoMQ {0} · EKS {1} · namespace {2} · Helm release {3}', plan['artifactVersion'], plan['cluster']['name'],
           plan['namespace'], plan['release']),
        tr('Kafka capacity · {0} controllers and {1} brokers on {2}', values['controller']['replicas'],
           values['broker']['replicas'], plan['placement']['instanceType']),
        tr('Kafka Pod requests: {0} CPU, {1} memory', *values['controller']['resources']['requests'].values()),
        tr('Kafka WAL: {0} · data bucket: {1} · ops bucket: {2}',
           {'s3': 'S3 WAL', 'efs': 'EFS WAL', 'fsx': 'FSx for NetApp ONTAP WAL'}[plan['wal']],
           plan['dataBucket'], plan['opsBucket']),
        tr('Kafka AWS role · {0} · {1}', plan['role'],
           tr('Create a dedicated role') if plan.get('createRole') else tr('Use an existing role')),
    ]


def export_software(directory, state):
    from eks_rbac_review import FILENAME as EKS_RBAC, render_software_rbac
    from eks import binding_commands, service_account_yaml
    from final_deployment import cleanup_command, resume_command

    plan = software_plan(state)
    values = chart_values(plan, state)
    root = bundle_root(directory)
    chart_dir = root / 'helm'
    values_path = chart_dir / 'values.json'
    write_private(values_path, values)
    scheduling = kafka_scheduling_artifact(state, helm=True, helm_values=values)
    scheduling.write(directory)
    plan['valuesSha256'] = sha256(values_path.read_bytes()).hexdigest()
    write_private(root / 'iam' / 'cluster-trust-policy.json', workload_trust(plan))
    write_private(root / 'iam' / 'cluster-permissions.json', kafka_iam_policy(plan['dataBucket'], plan['opsBucket']))
    write_private(root / EKS_RBAC, render_software_rbac(plan))
    if 'efs' in plan:
        write_private(chart_dir / efs.PLAN, plan['efs'])
        if plan['efs']['source'] == 'create':
            write_private(chart_dir / EFS_PREPARATION, Path(efs.__file__).read_text())
    if plan['access'] == 'nlb':
        write_private(chart_dir / 'nlb-service.json', nlb_manifest(plan))
    notes = [
        '# ' + tr('Deploy Kafka directly to EKS'), '', *software_summary(state), '',
        '- [IAM trust](iam/cluster-trust-policy.json)',
        '- [IAM permissions](iam/cluster-permissions.json)',
        f'- [EKS RBAC]({EKS_RBAC})',
        '- [Helm values](helm/values.json)', '',
        f'- [{tr("Kafka scheduling YAML")}]({scheduling.filename}) · ' + tr('Review the placement rules included in the Helm values.'), '',
        '## ' + tr('Prepare the Kafka service account'), '',
        tr('Kafka Pods use service account {0} in EKS cluster {1}.',
           f'`{plan["namespace"]}/{plan["serviceAccount"]}`', f'`{plan["cluster"]["name"]}`'), '',
    ]
    if 'createRole' in plan:
        identity_script = export_workload_preparation(root / 'iam', plan)
        if plan['createRole']:
            notes += [tr('The wizard creates the dedicated role {0} with the saved trust and S3 permissions during deployment.',
                         f'`{plan["role"]}`'), '']
        else:
            notes += [tr('Ask the IAM administrator to compare {0} with the saved trust and S3 permissions before deploying. The preparation command preserves the existing IAM role and policies.',
                         f'`{plan["role"]}`'), '']
        notes += [
            tr('To prepare the Kafka identity separately, run this command from the deployment folder using an AWS CLI identity in account {0} and Python 3.', plan['account']),
            '', '```sh', f'bash iam/{identity_script.name}', '```', '',
            tr('If an administrator works on another machine, send the IAM folder. From inside that folder, run the following command and return {0} to the same IAM folder in the original deployment.', WORKLOAD_RECEIPT),
            '', '```sh', f'bash {identity_script.name}', '```', '',
            tr('Use {0} to review the AWS permissions for this preparation command. The Kafka Pods use the separate runtime policy above.',
               f'[{IDENTITY_EXECUTION_POLICY}](iam/{IDENTITY_EXECUTION_POLICY})'), '',
        ]
    else:
        notes += [tr('Ask the IAM administrator to apply the generated trust and permissions policies to {0}.',
                     f'`{plan["role"]}`'), '']
    if plan.get('efs', {}).get('source') == 'create':
        notes += [
            '## ' + tr('Prepare the dedicated EFS for Kafka WAL'), '',
            tr('The wizard can create the file system, access point, mount targets and their security group during deployment. To have an AWS administrator do this first, run the following command from the deployment folder.'),
            '', '```sh', efs_prepare_command(Path('helm')), '```', '',
            tr('For an administrator on another machine, send {0} and {1} from the helm directory. Ask them to run this command next to the files and return {2} to the original helm directory.',
               EFS_PREPARATION, efs.PLAN, efs.RECEIPT),
            '', '```sh', efs_prepare_command(Path('.')), '```', '',
            tr('The command uses Python 3 and AWS CLI. It reads EFS and security groups, creates the dedicated EFS resources and a security group, and allows TCP 2049 from the reviewed Kafka node group. The deployment separately creates the Kubernetes volume and claim.'),
            '',
        ]
    if plan['protocol'] != 'PLAINTEXT':
        export_client_security(root, plan)
        notes += [f'[{tr("Prepare Kafka TLS and authentication Secrets")}]({CLIENT_SECURITY_GUIDE})', '']
    if plan.get('createBuckets'):
        commands = root / 'aws-cli'
        preparation = {'home': {'region': plan['region']}, 'account': plan['account'], 'name': plan['instance']}
        bucket_scripts = [bucket_command(commands, preparation, name=record['bucket'], purpose=purpose, record_ready=True)
                          for purpose, record in planned_bucket_records(plan)]
        entry = script(commands, BUCKET_PREPARATION, [f'bash ./{path.name}' for path in bucket_scripts])
        plan['bucketScriptHashes'] = {path.name: sha256(path.read_bytes()).hexdigest() for path in bucket_scripts}
        notes += [
            '## ' + tr('Prepare the dedicated Kafka buckets'), '',
            tr('The wizard can create both buckets during deployment. To prepare them separately from the deployment folder, run this command using an AWS CLI identity in account {0}.', plan['account']),
            '', '```sh', f'bash aws-cli/{entry.name}', '```', '',
            tr('For an administrator on another machine, send the aws-cli directory. Ask them to run this command inside the received directory.'),
            '', '```sh', f'bash {entry.name}', '```', '',
            tr('The AWS identity needs s3:ListBucket, s3:CreateBucket, s3:PutBucketTagging, s3:PutBucketPublicAccessBlock and s3:PutEncryptionConfiguration for the reviewed buckets. Keep the creation and completion records in aws-cli. Return the records to the same directory if the administrator worked from a copy.'),
            '',
            tr('The deployment identity uses s3:GetBucketLocation and s3:GetBucketTagging to verify the prepared buckets.'),
            '',
        ]
    if plan.get('createMetadataClass'):
        import yaml

        write_private(root / METADATA_CLASS_YAML, yaml.safe_dump(metadata_class_manifest(plan), sort_keys=False))
        notes += [
            '## ' + tr('Prepare the storage class for Kafka metadata'), '',
            tr('The wizard creates the reviewed storage class during deployment. An EKS administrator can create it first using the command below from the directory containing {0}.', f'`{METADATA_CLASS_YAML}`'), '',
            '```sh', metadata_class_create_command(plan), '```', '',
            tr('The command needs EKS access and permission to create StorageClass resources. Keep {0} beside the manifest. If an administrator ran the command from a copy, return this file to the original deployment folder.', METADATA_CLASS_UID), '',
        ]
    if state.get('manual_confirmations'):
        from manual_verification import export_manual_verification

        checklist, _ = export_manual_verification(directory, state)
        notes += [f'[{tr("Manual resource verification")}]({checklist.relative_to(root).as_posix()})', '']
    if plan['createServiceAccount']:
        notes += [tr('Helm creates the service account during installation.'), '']
    else:
        manifest = service_account_yaml(plan['namespace'], plan['serviceAccount'],
                                        plan['role'] if plan['identity'] == 'irsa' else None)
        write_private(root / SERVICE_ACCOUNT_YAML, manifest + '\n')
        bind = binding_commands(root, state, plan['cluster'], plan['namespace'], plan['serviceAccount'],
                                plan['identity'], {'Arn': plan['role']}, 'kafka-service-account')
        notes += [
            tr('ServiceAccount manifest: {0}', f'[{SERVICE_ACCOUNT_YAML}]({SERVICE_ACCOUNT_YAML})'), '',
            tr('After IAM authorization, open this deployment folder on a machine with AWS CLI, kubectl and access to the target EKS cluster. Use an identity with permission to create the namespace and service account if missing and configure the selected IAM binding.'),
            '', '```sh',
            f'bash ./{bind.name}',
            '```', '',
            tr('The script creates missing resources and verifies the role binding. If an existing binding points to another role, the script stops without changing that binding.'), '',
        ]
    if plan['identity'] == 'pod':
        notes += [tr('EKS Pod Identity needs the Pod Identity Agent on the Kafka nodes.'), '']
        if plan['createServiceAccount'] and 'createRole' not in plan:
            notes += [tr('If an association already exists for this service account, confirm it uses the reviewed role. Create the association before deploying if it is missing.'), '', '```sh',
                      aws_command(plan['region'], 'eks', 'create-pod-identity-association', '--cluster-name', plan['cluster']['name'],
                                  '--namespace', plan['namespace'], '--service-account', plan['serviceAccount'], '--role-arn', plan['role']),
                      '```', '']
    else:
        notes += [tr('IRSA needs an IAM OIDC provider for this EKS cluster.'), '']
        if plan['createServiceAccount']:
            notes += [tr('Helm adds the IRSA role annotation from the generated values.'), '']
    notes += [tr('Run the wizard on a machine with AWS CLI, kubectl and Helm that can reach the target cluster.'), '', '```sh',
              resume_command(directory), '```', '', tr('Preview uninstall'), '', '```sh',
              cleanup_command(directory) + ' --preview', '```', '']
    write_private(root / 'README.md', '\n'.join(notes))
    write_private(Path(directory) / PLAN, plan)


def read_plan(directory):
    root = bundle_root(directory)
    try:
        plan = json.loads((Path(directory) / PLAN).read_text())
        required = {'account', 'access', 'artifactVersion', 'cluster', 'dataBucket', 'identity', 'instance',
                    'metadataClass', 'namespace', 'opsBucket', 'placement', 'protocol', 'region', 'release',
                    'role', 'serviceAccount', 'valuesSha256', 'version', 'vpc', 'wal', 'workloadName',
                    'createServiceAccount'}
        if not isinstance(plan, dict) or required - plan.keys():
            raise ValueError()
    except (OSError, ValueError):
        raise SetupError(tr('The deployment plan is unreadable. Restore the original plan before continuing.')) from None
    values_path = root / 'helm' / 'values.json'
    try:
        values = values_path.read_bytes()
    except OSError:
        raise SetupError(tr('Could not read the reviewed Helm values at {0}. Restore the file and retry.', values_path)) from None
    if plan.get('version') != 1 or sha256(values).hexdigest() != plan.get('valuesSha256'):
        raise SetupError(tr('The saved deployment plan and Helm values differ. Restore the reviewed files before continuing.'))
    cluster = plan['cluster']
    arn = cluster.get('arn') if isinstance(cluster, dict) else None
    match = re.fullmatch(r'arn:aws:eks:([a-z0-9-]+):([0-9]{12}):cluster/([A-Za-z0-9_-]+)', arn or '') if isinstance(arn, str) else None
    names = (plan['release'], plan['namespace'], plan['serviceAccount'], plan['instance'])
    if (not match or match.groups() != (plan['region'], plan['account'], cluster.get('name'))
            or any(not isinstance(name, str) or not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', name) for name in names)):
        raise SetupError(tr('The saved deployment plan does not identify a valid EKS cluster and Helm release.'))
    validate_saved_plan_configuration(plan, Path(directory) / PLAN)
    return plan


def validate_saved_plan_configuration(plan, path):
    def invalid(field):
        raise SetupError(tr('Deployment plan {0} contains an invalid {1} field. Restore the reviewed plan and retry.',
                            path, field))

    def strings(value):
        return isinstance(value, list) and bool(value) and all(isinstance(item, str) and item for item in value)

    placement = plan['placement']
    if (not isinstance(placement, dict) or not strings(placement.get('zones'))
            or not strings(placement.get('subnets')) or len(placement['zones']) != len(placement['subnets'])
            or type(placement.get('nodeCount')) is not int or placement['nodeCount'] < KRAFT_CONTROLLERS
            or not isinstance(placement.get('instanceType'), str) or not placement['instanceType']):
        invalid('placement')
    if not supports_direct_helm_version(plan['artifactVersion']):
        invalid('artifactVersion')
    for field, options in (
        ('wal', ('s3', 'efs', 'fsx')), ('identity', ('pod', 'irsa')),
        ('access', ('cluster', 'nlb')), ('protocol', ('PLAINTEXT', 'SASL_SSL', 'SSL')),
    ):
        if plan[field] not in options:
            invalid(field)
    required = ['dataBucket', 'opsBucket', 'metadataClass', 'vpc', 'role', 'workloadName']
    if plan['wal'] in ('efs', 'fsx'):
        required.append('pvc')
    if plan['identity'] == 'irsa':
        required.append('issuer')
    if plan['protocol'] != 'PLAINTEXT':
        required.extend(('tls', 'clientSecret'))
    if plan['protocol'] == 'SASL_SSL':
        required.extend(('sasl', 'saslUser'))
    for field in required:
        if not isinstance(plan.get(field), str) or not plan[field]:
            invalid(field)
    role_pattern = rf'arn:aws:iam::{plan["account"]}:role/(?:[A-Za-z0-9+=,.@_/-]+/)?[A-Za-z0-9+=,.@_-]+'
    if not re.fullmatch(role_pattern, plan['role']):
        invalid('role')
    if 'createRole' in plan and (type(plan['createRole']) is not bool or (
            plan['createRole'] and plan['role'] != f'arn:aws:iam::{plan["account"]}:role/{software_role_name(plan["instance"])}')):
        invalid('createRole')
    if type(plan['createServiceAccount']) is not bool:
        invalid('createServiceAccount')
    if (type(plan.get('createMetadataClass', False)) is not bool
            or (plan.get('createMetadataClass') and plan['metadataClass'] != metadata_class_name(plan['instance']))):
        invalid('createMetadataClass')
    if type(plan.get('createBuckets', False)) is not bool:
        invalid('createBuckets')
    if type(plan.get('manualChecksPending', False)) is not bool:
        invalid('manualChecksPending')
    if plan.get('createBuckets'):
        hashes = plan.get('bucketScriptHashes')
        if ((plan['dataBucket'], plan['opsBucket']) != software_bucket_names(plan['instance'])
                or not isinstance(hashes, dict) or set(hashes) != {'prepare-data-bucket.sh', 'prepare-ops-bucket.sh'}
                or any(not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{64}', value) for value in hashes.values())):
            invalid('createBuckets')
    if plan['access'] == 'nlb':
        for field in ('nlbSubnets', 'clientCidrs'):
            if not strings(plan.get(field)):
                invalid(field)
    if plan['wal'] == 'efs':
        settings = plan.get('efs')
        if not isinstance(settings, dict) or settings.get('source') not in ('create', 'existing'):
            invalid('efs')
        expected = {field: plan[field] for field in ('region', 'vpc', 'account')}
        expected.update(purpose='kafka-wal-efs', name=plan['instance'],
                        subnets=[{'zone': zone, 'id': subnet} for zone, subnet in zip(placement['zones'], placement['subnets'])])
        if (any(settings.get(key) != value for key, value in expected.items())
                or type(settings.get('throughput')) is not int or settings['throughput'] <= 0):
            invalid('efs')
        fields = ('securityGroup',) if settings['source'] == 'create' else ('fileSystemId', 'accessPointId')
        if any(not isinstance(settings.get(field), str) or not settings[field] for field in fields):
            invalid('efs')


class SoftwareExecution:
    def __init__(self, directory, plan, kubeconfig):
        self.directory = Path(directory)
        self.root = bundle_root(directory)
        self.chart_dir = self.root / 'helm'
        self.plan = plan
        self.arn = plan['cluster']['arn']
        self.namespace = plan['namespace']
        self.release = plan['release']
        self.helm = ['helm', '--kubeconfig', str(kubeconfig), '--kube-context', self.arn]
        self.kube = ['kubectl', '--kubeconfig', str(kubeconfig), '--context', self.arn]
        self.env = verify_eks_api(plan['region'], plan['cluster'], kubeconfig_path=kubeconfig)
        from core import AWS
        self.aws = AWS(plan['region'])
        if self.aws.read('sts', 'get-caller-identity').get('Account') != plan['account']:
            raise SetupError(tr('Switch to the AWS account in the reviewed deployment plan.'))

    def get(self, resource, name, *, namespaced=True, optional=False):
        return get_kubernetes(self.kube, self.env, self.namespace, resource, name,
                              namespaced=namespaced, optional=optional)

    def delete_owned_object(self, kind, name, uid, *, timeout):
        from cleanup import kube_delete_request, run_command

        path, namespaced = {
            'service': (f'/api/v1/namespaces/{self.namespace}/services', True),
            'pvc': (f'/api/v1/namespaces/{self.namespace}/persistentvolumeclaims', True),
            'pv': ('/api/v1/persistentvolumes', False),
            'storageclass': ('/apis/storage.k8s.io/v1/storageclasses', False),
        }[kind]
        args, request = kube_delete_request(f'{path}/{name}', uid)
        run_command([*self.kube, '--request-timeout=15s', *args], input_text=request, env=self.env,
                    parse_json=False, missing='NotFound')
        deadline = time.monotonic() + timeout
        while True:
            current = self.get(kind, name, namespaced=namespaced, optional=True)
            if current is None:
                return
            if current['metadata']['uid'] != uid:
                raise SetupError(tr('Kubernetes resource {0} was replaced during uninstall. Run the preview again.', name))
            if time.monotonic() >= deadline:
                raise SetupError(tr('Kubernetes resource {0} is still being removed. Run the uninstall preview before retrying.', name))
            time.sleep(2)

    def release_status(self):
        flags = ['-n', self.namespace, self.release]
        try:
            status = json.loads(run([*self.helm, 'status', *flags, '-o', 'json'], env=self.env))
        except PreparationError as error:
            if re.search(r'\brelease: not found\b', str(error), re.I):
                return None
            raise
        current = json.loads(run([*self.helm, 'get', 'values', *flags, '-o', 'json'], env=self.env))
        expected = json.loads((self.chart_dir / 'values.json').read_text())
        if current != expected:
            raise SetupError(tr('Helm release {0} already exists with different values. Choose a new release name or restore the original deployment directory.', self.release))
        return status['info']['status']

    def fetch_chart(self):
        import yaml

        version = self.plan['artifactVersion']
        chart = self.chart_dir / f'automq-software-chart-{version}.tgz'
        digest = self.chart_dir / 'chart.sha256'
        if not chart.exists():
            if digest.exists():
                raise SetupError(tr('Restore the original Helm Chart archive before resuming.'))
            with tempfile.TemporaryDirectory(dir=self.chart_dir) as temp:
                run(['helm', 'pull', OCI, '--version', version, '--destination', temp], timeout=180, env=self.env)
                (Path(temp) / chart.name).replace(chart)
        metadata = yaml.safe_load(run(['helm', 'show', 'chart', str(chart)], env=self.env))
        if any(metadata.get(key) != value for key, value in
               {'name': 'automq-software-chart', 'version': version, 'appVersion': version}.items()):
            raise SetupError(tr('The Helm Chart does not match the reviewed artifact version.'))
        actual = sha256(chart.read_bytes()).hexdigest()
        if digest.exists() and digest.read_text().strip() != actual:
            raise SetupError(tr('Restore the original Helm Chart archive before resuming.'))
        write_private(digest, actual + '\n')
        return chart

    def preflight(self):
        plan = self.plan
        actual = self.aws.read('eks', 'describe-cluster', '--name', plan['cluster']['name'])['cluster']
        if actual.get('arn') != self.arn or actual.get('resourcesVpcConfig', {}).get('vpcId') != plan['vpc']:
            raise SetupError(tr('The current EKS cluster does not match the reviewed VPC.'))
        if plan.get('eksScheduling'):
            verify_managed_scheduling({**plan, 'accessCluster': plan['cluster']}, self.env)
        if plan['wal'] == 'efs' and self.get('csidriver', 'efs.csi.aws.com', namespaced=False, optional=True) is None:
            raise SetupError(tr('The EFS CSI driver is missing. Ask your EKS administrator to install it before deploying Kafka with EFS WAL.'),
                             recovery=(update_kubeconfig(plan['region'], plan['cluster']) + ' && '
                                       + kubectl(plan['cluster'], 'get', 'csidriver', 'efs.csi.aws.com'),))
        if not plan.get('createBuckets'):
            for bucket in (plan['dataBucket'], plan['opsBucket']):
                verify_bucket_region(self.aws.read, plan['region'], plan['account'], bucket)
        if plan.get('createMetadataClass'):
            if self.get('csidriver', EBS_CSI_DRIVER, namespaced=False, optional=True) is None:
                raise SetupError(tr('The EBS CSI driver is missing. Ask your EKS administrator to install it before deploying Kafka.'))
            verify_wal_storage(self.get, plan['wal'], plan.get('pvc'))
        else:
            verify_kubernetes_storage(self.get, plan['metadataClass'], len(plan['placement']['zones']), plan['wal'], plan.get('pvc'))
        if 'createRole' in plan:
            self.check_workload_identity(actual)
        elif plan['identity'] == 'pod':
            trust = {'region': plan['region'], 'account': plan['account'], 'roles': [{
                'arn': plan['role'], 'binding': {'cluster': plan['cluster'], 'method': 'pod',
                                                'namespace': self.namespace, 'serviceAccount': plan['serviceAccount']},
            }]}
            if pod_identity_conflicts(trust, require_present=True):
                raise SetupError(tr('The Kafka ServiceAccount already uses a different Pod Identity role.'))
        else:
            name = plan['role'].rsplit('/', 1)[-1]
            if self.aws.read('iam', 'get-role', '--role-name', name)['Role']['Arn'] != plan['role']:
                raise SetupError(tr('The selected Kafka IAM role does not match the reviewed ARN.'))
        if not plan['createServiceAccount']:
            account = self.get('serviceaccount', plan['serviceAccount'], optional=True)
            if account is None:
                raise SetupError(tr('Kafka service account {0}/{1} is missing. Create it and bind the IAM role using the commands in the deployment README.',
                                    self.namespace, plan['serviceAccount']))
            if plan['identity'] == 'irsa' and account['metadata'].get('annotations', {}).get('eks.amazonaws.com/role-arn') != plan['role']:
                raise SetupError(tr('Kafka service account {0}/{1} must have the IRSA annotation eks.amazonaws.com/role-arn set to {2}. Follow the deployment README or ask your EKS administrator to resolve a conflicting role.',
                                    self.namespace, plan['serviceAccount'], plan['role']))
        verify_client_secrets(self.get, plan)

    def check_workload_identity(self, cluster):
        plan = self.plan
        if plan['identity'] == 'pod':
            self.check_pod_identity_agent()
        elif plan['identity'] == 'irsa':
            if cluster.get('identity', {}).get('oidc', {}).get('issuer') != plan['issuer']:
                raise SetupError(tr('The cluster’s OIDC issuer differs from the one saved for IRSA. Reselect the cluster and save the updated plan.'))
            issuer = plan['issuer'].removeprefix('https://')
            arn = f'arn:aws:iam::{plan["account"]}:oidc-provider/{issuer}'
            provider = self.aws.read('iam', 'get-open-id-connect-provider', '--open-id-connect-provider-arn', arn)
            if 'sts.amazonaws.com' not in provider.get('ClientIDList', []):
                raise SetupError(tr('The IAM OIDC provider for {0} must include the audience sts.amazonaws.com.', plan['cluster']['name']))
        if not plan['createRole']:
            name = plan['role'].rsplit('/', 1)[-1]
            role = self.aws.read('iam', 'get-role', '--role-name', name)['Role']
            if role['Arn'] != plan['role'] or not workload_trust_matches(role, workload_trust(plan)):
                raise SetupError(tr('The selected Kafka IAM role does not trust the reviewed service account. Compare its trust with the saved IAM policy.'))

    def check_pod_identity_agent(self):
        cluster = self.plan['cluster']
        agent = get_kubernetes(self.kube, self.env, 'kube-system', 'daemonset',
                               'eks-pod-identity-agent', optional=True)
        count = (agent or {}).get('status', {})
        ready, desired = count.get('numberReady', 0), count.get('desiredNumberScheduled', 0)
        if not desired or ready < desired:
            raise SetupError(tr('EKS Pod Identity Agent is missing or not ready on {0}. Ask the EKS administrator to repair it, or choose IRSA if the cluster supports it.', cluster['name']),
                             recovery=(update_kubeconfig(self.plan['region'], cluster) + ' && '
                                       + kubectl(cluster, '-n', 'kube-system', 'get', 'daemonset', 'eks-pod-identity-agent'),))

    def prepare_identity(self):
        from final_deployment import deployment_lock

        directory = self.root / 'iam'
        with deployment_lock(directory):
            prepare_workload_identity(workload_preparation(directory, self.plan), directory)

    def create_once(self, manifest, resource, *, namespaced=True, create_missing=True):
        name = manifest['metadata']['name']
        flags = ['-n', self.namespace] if namespaced else []
        current = self.get(resource, name, namespaced=namespaced, optional=True)
        if current is None:
            if not create_missing:
                raise SetupError(tr('The Kafka access Service {0} is missing.', name),
                                 diagnostic_code='access-service-missing')
            with tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / 'resource.json'
                write_private(path, manifest)
                run([*self.kube, *flags, 'create', '-f', str(path)], env=self.env)
            return
        if current['metadata'].get('labels', {}).get(DEPLOYMENT_LABEL) != self.plan['instance']:
            raise SetupError(tr('Kubernetes resource {0} already exists and belongs to another deployment.', name))
        if any(current['metadata'].get('annotations', {}).get(key) != value
               for key, value in manifest['metadata'].get('annotations', {}).items()):
            raise SetupError(tr('Kubernetes resource {0} differs from the reviewed deployment.', name))
        for key, value in manifest.get('spec', {}).items():
            actual = current['spec'].get(key)
            if isinstance(value, dict) and isinstance(actual, dict):
                actual = {field: actual.get(field) for field in value}
            if actual != value:
                raise SetupError(tr('Kubernetes resource {0} differs from the reviewed deployment.', name))

    def prepare_buckets(self):
        from cleanup import AWS as CleanupAWS
        from cleanup_storage import inspect_bucket

        for purpose, record in planned_bucket_records(self.plan):
            commands = self.root / 'aws-cli'
            receipt = commands / f'{purpose}-creation.json'
            ready = commands / f'{purpose}-ready.json'
            if not ready.exists() and not ready.is_symlink():
                path = commands / f'prepare-{purpose}.sh'
                if (path.is_symlink() or not path.is_file()
                        or sha256(path.read_bytes()).hexdigest() != self.plan['bucketScriptHashes'][path.name]):
                    raise SetupError(tr('The bucket preparation script {0} is missing or changed. Restore the original file before deploying.', path))
                run(['bash', str(path)], env=self.env)
            verify_bucket_receipt(receipt, record)
            verify_bucket_receipt(ready, record)
            expected = {tag['Key']: tag['Value'] for tag in tags(record['deployment'], purpose)}
            if not inspect_bucket(CleanupAWS(record['region']), record['bucket'], record['account'], record['region'], expected):
                raise SetupError(tr('The recorded S3 bucket {0} no longer exists. Use a new deployment plan to create new buckets.', record['bucket']))

    def prepare_metadata_class(self):
        import yaml

        name = self.plan['metadataClass']
        manifest = self.root / METADATA_CLASS_YAML
        expected = metadata_class_manifest(self.plan)
        try:
            if manifest.is_symlink() or yaml.safe_load(manifest.read_text()) != expected:
                raise ValueError()
        except (OSError, yaml.YAMLError, ValueError):
            raise SetupError(tr('Storage class file {0} is missing or changed. Restore the reviewed file before deploying.', manifest)) from None
        current = self.get('storageclass', name, namespaced=False, optional=True)
        receipt = self.root / METADATA_CLASS_UID
        if current is None and not (receipt.exists() or receipt.is_symlink()):
            uid = run([*self.kube, 'create', '-f', str(manifest), '-o', 'jsonpath={.metadata.uid}'], env=self.env).strip()
            if not uid:
                raise SetupError(tr('Kubernetes did not return a storage class UID. Ask your EKS administrator to check {0} before retrying.', name))
            write_private(receipt, uid + '\n')
            return
        if current is None or not owned_metadata_class(self, current):
            raise SetupError(tr('Storage class {0} could not be matched to its creation record. Check the original deployment files before retrying.', name))
        if any(current.get(field) != expected[field] for field in
               ('provisioner', 'parameters', 'volumeBindingMode', 'reclaimPolicy', 'allowVolumeExpansion')):
            raise SetupError(tr('Storage class {0} differs from the reviewed deployment.', name))

    def prepare_efs(self):
        plan = self.plan
        settings = plan['efs']
        source = self.chart_dir / efs.PLAN
        if json.loads(source.read_text()) != settings:
            raise SetupError(tr('The EFS configuration differs from the reviewed Kafka deployment.'))
        if settings['source'] == 'create':
            write_private(self.directory / 'software-efs-started.json', {'instance': plan['instance']})
        efs.prepare(source)
        receipt = json.loads((self.chart_dir / efs.RECEIPT).read_text())
        name = plan['pvc']
        labels = {DEPLOYMENT_LABEL: plan['instance']}
        volume = efs.persistent_volume(name, self.namespace, receipt['fileSystemId'], receipt['accessPointId'])
        volume['metadata']['labels'] = labels
        volume['spec']['claimRef']['name'] = name
        claim = {'apiVersion': 'v1', 'kind': 'PersistentVolumeClaim',
                 'metadata': {'name': name, 'namespace': self.namespace, 'labels': labels},
                 'spec': {'accessModes': ['ReadWriteMany'], 'volumeName': name, 'storageClassName': '',
                          'resources': {'requests': {'storage': '20Gi'}}}}
        self.create_once(volume, 'pv', namespaced=False)
        self.create_once(claim, 'pvc')

    def install(self, chart, status):
        if status == 'deployed':
            return
        if status not in (None, 'failed'):
            raise SetupError(tr('The reviewed Helm release is {0}. Wait for that operation or inspect Helm history before retrying.', status))
        namespace = self.get('namespace', self.namespace, namespaced=False, optional=True)
        if namespace is None:
            run([*self.kube, 'create', 'namespace', self.namespace], env=self.env)
        args = ['-n', self.namespace, self.release, str(chart), '-f', str(self.chart_dir / 'values.json')]
        verb = ['upgrade'] if status == 'failed' else ['install']
        # Keep dry-run output and rendered Secret contents out of the terminal.
        try:
            run([*self.helm, *verb, *args, '--dry-run=server'], timeout=120, env=self.env)
        except PreparationError:
            raise SetupError(tr('Helm could not validate the reviewed Kafka release against EKS. Check deployment RBAC, available CRDs and the saved Helm values.')) from None
        if self.plan['wal'] == 'efs':
            self.prepare_efs()
        run([*self.helm, *verb, *args, '--wait', '--timeout', '15m'], timeout=930, env=self.env)

    def bootstrap(self, *, create_access=True):
        if self.plan['access'] == 'nlb':
            manifest = nlb_manifest(self.plan)
            self.create_once(manifest, 'service', create_missing=create_access)
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                service = self.get('service', manifest['metadata']['name'])
                if address := load_balancer_bootstrap(service):
                    return address
                time.sleep(5)
            raise SetupError(tr('The internal Kafka NLB has no assigned address yet. Check the Service and resume after AWS provisions it.'))
        service = self.get('service', f'{self.plan["workloadName"]}-controller-headless')
        return f'{service["metadata"]["name"]}.{self.namespace}.svc:{PORT}'


def load_balancer_bootstrap(service):
    for address in service.get('status', {}).get('loadBalancer', {}).get('ingress', []):
        if host := address.get('hostname') or address.get('ip'):
            return f'{host}:{PORT}'
    return None


def show_release_checks(ui, plan):
    from eks import kubeconfig_name

    cluster = plan['cluster']
    account = aws_command(plan['region'], 'sts', 'get-caller-identity', '--query', 'Account', '--output', 'text')
    configure = update_kubeconfig(plan['region'], cluster)
    helm_status = shlex.join(['helm', '--kubeconfig', kubeconfig_name(cluster), '--kube-context', cluster['arn'],
                             'status', plan['release'], '-n', plan['namespace']])
    command = f'automq_account=$({account}) && [ "$automq_account" = {shlex.quote(plan["account"])} ] && {configure}'
    ui.explain(tr('Run these commands in a terminal with access to EKS cluster {0}. The first command checks the AWS account and saves a kubeconfig for this cluster in the current directory.',
                  cluster['name']))
    ui.show(command + ' && ' + helm_status)
    ui.explain(tr('In the Helm output, look for STATUS: deployed.'))
    if plan['access'] == 'nlb':
        ui.show(kubectl(cluster, '-n', plan['namespace'], 'get', 'service', nlb_manifest(plan)['metadata']['name']))
        ui.explain(tr('The Kafka access Service shows the load balancer address under EXTERNAL-IP once AWS assigns it.'))


def saved_verification_address(directory, plan):
    try:
        saved = json.loads((Path(directory) / RESULT).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(saved, dict) or saved.get('instance') != plan['instance'] or saved.get('verifiedFromEks') is not True:
        return None
    address = saved.get('bootstrapServers')
    if isinstance(address, str) and re.fullmatch(r'[A-Za-z0-9.-]+:' + str(PORT), address):
        return address
    return None


def show_verified_software_connection(ui, root, plan, address, *, saved=False):
    from cluster_readiness import kafka_cli_check

    ui.result_heading(tr('Previous Kafka message test passed') if saved else tr('Kafka message test passed'))
    cluster = plan['cluster']['name']
    ui.explain(tr('A test client in EKS cluster {0} sent a Kafka message and read it back.', cluster))
    ui.section(tr('Kafka client settings'))
    protocol = plan['protocol']
    ui.show(f'bootstrap.servers={address}')
    ui.show(f'security.protocol={protocol}')
    if plan['access'] == 'nlb':
        ui.explain(tr('This address uses an internal load balancer. Your application also needs network access to the Kafka Pod IPs returned by the cluster.'))
    else:
        ui.explain(tr('Use this address from within EKS cluster {0}.', cluster))
    ui.explain(tr('Run this command on a machine in your application network with the Kafka command-line tools installed. Expect API versions for each Kafka broker and no connection errors.'))
    if protocol != 'PLAINTEXT':
        ui.explain(tr('For the command, use the directory containing your Kafka client.properties file with the application’s TLS or authentication settings. See {0}.',
                      root / CLIENT_SECURITY_GUIDE))
    ui.show(kafka_cli_check({'bootstrapServers': address, 'protocol': protocol}))


def select_software_resume_action(ui, directory, plan, labels):
    while True:
        nlb_address = None
        try:
            with operation(ui.show, tr('Checking the saved Kafka deployment in EKS'), stage='deploy.helm_resume_check'):
                with tempfile.TemporaryDirectory(prefix='automq-software-check-') as temp:
                    execution = SoftwareExecution(directory, plan, Path(temp) / 'kubeconfig')
                    status = execution.release_status()
                    action = {None: 'install', 'failed': 'install', 'deployed': 'verify'}.get(status, 'check')
                    if status == 'deployed' and plan['access'] == 'nlb':
                        service = execution.get('service', nlb_manifest(plan)['metadata']['name'], optional=True)
                        if service is None:
                            action = 'complete_access'
                        else:
                            nlb_address = load_balancer_bootstrap(service)
        except (OSError, PreparationError, SetupError, ValueError, KeyError) as error:
            action = 'check'
            failure = error if isinstance(error, SetupError) else SetupError(str(error))
            ui.show_error(tr('Could not check the Kafka deployment in EKS'), failure, recovery=(
                tr('Check that this machine can reach EKS and has permission to read the Helm release. You can view the commands below or exit and continue on another machine.'),
            ), expand=False)
        else:
            if status is None:
                ui.explain(tr('Helm release {0} was not found in namespace {1}.', plan['release'], plan['namespace']))
            elif action == 'complete_access':
                ui.explain(tr('Kafka is installed. The Service that creates its internal load balancer is still missing.'))
            elif action == 'verify':
                address = saved_verification_address(directory, plan)
                if address and (plan['access'] != 'nlb' or address == nlb_address):
                    action = 'done'
                    show_verified_software_connection(ui, bundle_root(directory), plan, address, saved=True)
                else:
                    ui.explain(tr('Kafka is installed. The wizard still needs to verify that Kafka can write and read messages.'))
            else:
                ui.explain(tr('Helm release {0} is in state {1}.', plan['release'], status))
                if action == 'check':
                    ui.explain(tr('Check whether the Helm operation is still running before retrying deployment.'))
        options = [(action, tr('{0} (recommended)', labels[action]))]
        if action == 'done':
            options.append(('verify', labels['verify']))
        if action != 'check':
            options.append(('check', labels['check']))
        options.append(('commands', tr('View read-only EKS and Helm check commands')))
        if action != 'done':
            options.append(('export', tr('Exit and continue later')))
        while True:
            choice, _ = ui.choose(tr('Continue the saved Kafka deployment'), lambda: options,
                                  lambda row: row[1], lambda row: row[0], current=options[0], refresh=False)
            if choice != 'commands':
                break
            show_release_checks(ui, plan)
        if choice != 'check':
            return choice


def deploy_software(ui, directory, *, offer_export=False):
    from final_deployment import resume_command

    root = bundle_root(directory)

    def show_resume():
        pause()
        ui.section(tr('Resume from the original deployment folder'))
        ui.show(resume_command(directory))

    try:
        plan = read_plan(directory)
    except SetupError as error:
        ui.show_error(tr('Could not open the saved Kafka deployment'), error, recovery=(
            tr('Restore the deployment files in {0}, then run the resume command.', root),
        ), expand=False)
        show_resume()
        return 1
    record_event('reviewed_deployment', configuration=safe_choices({
        'home': {'softwareVersion': plan['artifactVersion']},
        'console_mode': 'software', 'deploy_type': 'K8S', 'software_fs': plan['wal'],
        'software_access_mode': plan['access'], 'software_protocol': plan['protocol'],
        'cluster_binding': plan['identity'], 'node_count': plan['placement']['nodeCount'],
        'az_count': len(plan['placement']['zones']), 'instance_type': plan['placement']['instanceType'],
    }))
    ui.show(tr('Deployment files saved to {0}', root))

    def show_retry(title, error, action, *, extra=()):
        failure = error if isinstance(error, SetupError) else SetupError(str(error))
        notice = SetupError(failure.message, details=failure.details, impact=failure.impact,
                            diagnostic_code=failure.diagnostic_code)
        ui.show_error(title, notice, recovery=(action, *failure.recovery, *extra), expand=False)
        show_resume()

    install_label = tr('Deploy Kafka to EKS with Helm from this machine')
    verify_label = tr('Retry verification for installed Kafka')
    access_label = tr('Set up the Kafka access Service and verify Kafka')
    labels = {'install': install_label, 'verify': verify_label, 'complete_access': access_label,
              'check': tr('Check the EKS deployment again'), 'done': tr('Finish and exit')}
    try:
        if offer_export:
            show_software_install_guidance(ui, root, plan)
            options = [('export', tr('Keep the files and deploy later or hand off')), ('install', install_label)]
            choice, _ = ui.choose(tr('How do you want to run this deployment?'), lambda: options,
                                  lambda row: row[1], lambda row: row[0], current=options[0], refresh=False)
        else:
            choice = select_software_resume_action(ui, directory, plan, labels)
            if choice == 'install':
                show_software_install_guidance(ui, root, plan)
        if choice == 'export':
            if offer_export and (root / 'README.md').is_file():
                pause()
                show_deployment_handoff(ui, guide=root / 'README.md',
                                        guidance=tr('Review the deployment guide before handing the files to an operator.'),
                                        resume=resume_command(directory))
            else:
                show_resume()
            if offer_export:
                mark_prepared()
            return 0
        if choice == 'done':
            mark_completed()
            return 0
        return execute_software_action(ui, directory, plan, choice, labels, show_resume, show_retry)
    except Back:
        show_resume()
        return 0
    except (EOFError, KeyboardInterrupt):
        ui.explain(tr('The deployment was interrupted. An operation already submitted may still be running.'))
        show_resume()
        raise


def show_software_install_guidance(ui, root, plan):
    if not plan['createServiceAccount'] and (root / SERVICE_ACCOUNT_YAML).is_file():
        ui.show(tr('Service account configuration: {0}', root / SERVICE_ACCOUNT_YAML))
        ui.show(tr('Instructions to create the account and connect its AWS role: {0}', root / 'README.md'))
        ui.show(shlex.join(['cat', '--', str(root / SERVICE_ACCOUNT_YAML)]))
    ui.explain(tr('Deploy on a machine that can reach EKS and has the required AWS and Kubernetes access. '
                  'Review the workload IAM policy and EKS-RBAC.md before deployment.'))


def execute_software_action(ui, directory, plan, choice, labels, show_resume, show_retry):
    from cleanup import CleanupError
    from final_deployment import deployment_lock
    from software_smoke import verify_kafka_traffic

    root = bundle_root(directory)
    installing = choice == 'install'
    verify_only = choice == 'verify'
    if installing and plan.get('manualChecksPending'):
        checklist = root / 'manual-verification' / 'README.md'
        verification = root / 'manual-verification' / 'verify-manual-resources.sh'
        if not checklist.is_file() or not verification.is_file():
            show_retry(tr('Kafka deployment paused'), SetupError(
                tr('Restore the manual verification files under {0} before deploying.', checklist.parent)),
                tr('After restoring the files, run the resume command to continue the deployment.'))
            return 1
        ui.show(tr('Manual checks and expected results: {0}', checklist))
        ui.show(shlex.join(['bash', str(verification)]))
        if not ui.confirm_dialog(tr('Have the pending resource checks passed?'),
                                 tr('Run the saved commands with an authorized identity and compare the output with the expected results in {0}. Continue only after these checks pass.', checklist),
                                 accept=tr('The resource checks passed'), decline=tr('Keep the deployment files')):
            show_resume()
            return 0
    if not installing:
        action = (tr('The wizard will check the installed Helm release {0} and run a temporary Kafka produce and consume test in namespace {1}.',
                     plan['release'], plan['namespace']))
        if choice == 'complete_access':
            action += '\n\n' + tr('The wizard will create the Kubernetes Service that provisions an internal AWS Network Load Balancer if it is missing.')
        title = tr('Set up Kafka access and verify Kafka?') if choice == 'complete_access' else tr('Retry Kafka verification?')
        if not ui.confirm_dialog(title, action, accept=labels[choice], decline=tr('Exit verification')):
            show_resume()
            return 0
    else:
        changes = [
            tr('This machine will use its AWS CLI and Kubernetes identities to install Helm release {0} in namespace {1} of EKS cluster {2}.',
               plan['release'], plan['namespace'], plan['cluster']['name']),
            tr('The wizard creates the namespace if needed and runs a Kubernetes Job to verify Kafka produce and consume.'),
        ]
        if plan['wal'] == 'efs':
            changes.append(tr('The wizard prepares the reviewed EFS WAL volume and claim.'))
            if plan['efs']['source'] == 'create':
                changes.append(tr('It also creates a dedicated EFS file system, access point, mount targets and their security group.'))
        if plan['access'] == 'nlb':
            changes.append(tr('The wizard creates a Kubernetes Service that provisions an internal AWS Network Load Balancer.'))
        if plan.get('createBuckets'):
            changes.append(tr('The wizard will prepare S3 buckets {0} and {1} in AWS account {2} and Region {3}.',
                              plan['dataBucket'], plan['opsBucket'], plan['account'], plan['region']))
        if 'createRole' in plan:
            if plan['createRole']:
                changes.append(tr('The wizard will create the dedicated Kafka IAM role {0} and give it access to the selected S3 buckets.', plan['role']))
            if plan['identity'] == 'pod':
                changes.append(tr('The wizard will check the Kafka Pod Identity association and create it if it is missing.'))
        if plan.get('createMetadataClass'):
            changes.append(tr('The wizard will prepare storage class {0} for encrypted gp3 disks.', plan['metadataClass']))
        if not ui.confirm_dialog(tr('Deploy Kafka to the selected EKS cluster?'), '\n\n'.join(changes),
                                 accept=tr('Deploy Kafka'), decline=tr('Keep the deployment files')):
            show_resume()
            return 0
    try:
        with deployment_lock(directory), tempfile.TemporaryDirectory(prefix='automq-software-') as temp:
            if read_plan(directory) != plan:
                raise SetupError(tr('The deployment plan changed after review. Reopen the deployment folder and review the latest plan.'))
            with operation(ui.show, tr('Checking the reviewed EKS target and release'), stage='deploy.helm_preflight'):
                execution = SoftwareExecution(directory, plan, Path(temp) / 'kubeconfig')
                status = execution.release_status()
            if not installing and status != 'deployed':
                status_text = (tr('Helm release {0} has not been installed.', plan['release']) if status is None
                               else tr('Helm release {0} is in state {1}.', plan['release'], status))
                show_retry(tr('Kafka verification cannot start'), SetupError(status_text),
                           tr('Run the resume command to check the current state and choose the next step.'))
                return 1
            if installing and status not in (None, 'failed'):
                show_retry(tr('Kafka installation paused'),
                           SetupError(tr('Helm release {0} is now in state {1}.', plan['release'], status)),
                           tr('Run the resume command to check the current state and choose the next step.'))
                return 1
            if installing:
                with operation(ui.show, tr('Checking the deployment prerequisites'), stage='deploy.helm_prerequisites'):
                    execution.preflight()
                    chart = execution.fetch_chart()
                if 'createRole' in plan:
                    with operation(ui.show, tr('Preparing the Kafka AWS role and binding'), stage='deploy.kafka_identity'):
                        execution.prepare_identity()
                if plan.get('createMetadataClass'):
                    with operation(ui.show, tr('Preparing the storage class for Kafka metadata'), stage='deploy.metadata_storage'):
                        execution.prepare_metadata_class()
                if plan.get('createBuckets'):
                    with operation(ui.show, tr('Preparing dedicated Kafka S3 buckets'), stage='deploy.s3_buckets'):
                        execution.prepare_buckets()
                with operation(ui.show, tr('Installing the reviewed Kafka Helm release'), stage='deploy.helm_install'):
                    execution.install(chart, status)
            result = Path(directory) / RESULT
            if saved_verification_address(directory, plan):
                write_private(result, {'instance': plan['instance'], 'verifiedFromEks': False})
            endpoint = None
            try:
                with operation(ui.show, tr('Checking the Kafka access address from EKS'), stage='deploy.kafka_access'):
                    endpoint = execution.bootstrap(create_access=not verify_only)
                with operation(ui.show, tr('Verifying Kafka produce and consume from EKS'), stage='deploy.kafka_traffic_check'):
                    verify_kafka_traffic(execution, endpoint)
            except (PreparationError, SetupError) as error:
                failure = error if isinstance(error, SetupError) else SetupError(str(error))
                if failure.diagnostic_code == 'access-service-missing':
                    action = tr('Run the resume command and select “{0}” to finish preparing the Kafka access Service.', labels['complete_access'])
                else:
                    action = tr('After resolving the issue, run the resume command to continue with the installed release.')
                if failure.diagnostic_code in ('job-cleanup', 'test-cleanup'):
                    title = tr('Kafka verification cleanup is incomplete')
                else:
                    title = (tr('Kafka installed. Traffic verification failed') if endpoint else
                             tr('Kafka installed. Its access address could not be verified.'))
                show_retry(title, failure, action)
                return 1
            write_private(result, {'instance': plan['instance'], 'bootstrapServers': endpoint, 'verifiedFromEks': True})
        show_verified_software_connection(ui, root, plan, endpoint)
        mark_completed()
        return 0
    except (CleanupError, OSError, PreparationError, efs.EFSError, SetupError, ValueError) as error:
        recovery = ()
        if installing and plan.get('efs', {}).get('source') == 'create':
            recovery = (*recovery, tr('An AWS administrator can prepare EFS using the command and files described in {0}.',
                                      root / 'README.md'), efs_prepare_command(root / 'helm'))
        if installing and plan['protocol'] != 'PLAINTEXT':
            recovery = (*recovery, tr('Instructions for the Kafka client security files are in {0}.',
                                      root / CLIENT_SECURITY_GUIDE))
        if installing and 'createRole' in plan:
            recovery = (*recovery, tr('If your AWS identity cannot prepare Kafka IAM, send the IAM folder to an AWS administrator. The deployment README lists the permissions and the file to return.'),
                        shlex.join(['bash', str(root / 'iam' / IDENTITY_PREPARATION)]))
        if installing and plan.get('createMetadataClass'):
            recovery = (*recovery, tr('If your EKS identity cannot create the storage class, give {0} and the creation command in {1} to your EKS administrator.',
                                      root / METADATA_CLASS_YAML, root / 'README.md'))
        if installing and plan.get('createBuckets'):
            preparation_script = root / 'aws-cli' / BUCKET_PREPARATION
            recovery = (*recovery, tr('If your AWS identity cannot prepare the buckets, give the aws-cli directory to your AWS administrator. The deployment README lists the required permissions and records.'),
                        shlex.join(['bash', str(preparation_script)]))
        title = tr('Kafka deployment paused') if installing else tr('Kafka verification paused')
        show_retry(title, error, tr('After resolving the issue, run the resume command to check the current state.'),
                   extra=recovery)
        return 1


def owned_storage(execution):
    plan = execution.plan
    namespace = execution.namespace
    if execution.get('namespace', namespace, namespaced=False, optional=True) is None:
        return []
    targets = []
    for index in range(KRAFT_CONTROLLERS):
        name = f'{plan["workloadName"]}-controller-metadata-{plan["workloadName"]}-controller-{index}'
        claim = execution.get('pvc', name, optional=True)
        if claim and claim['metadata'].get('annotations', {}).get(DEPLOYMENT_LABEL) == plan['instance']:
            targets.append(('pvc', name, claim['metadata']['uid']))
    if plan['wal'] == 'efs':
        name = plan['pvc']
        for kind in ('pvc', 'pv'):
            resource = execution.get(kind, name, namespaced=kind == 'pvc', optional=True)
            if resource:
                if resource['metadata'].get('labels', {}).get(DEPLOYMENT_LABEL) != plan['instance']:
                    raise SetupError(tr('Kubernetes resource {0} already exists and belongs to another deployment.', name))
                targets.append((kind, name, resource['metadata']['uid']))
    return targets


def owned_nlb(execution):
    if execution.plan['access'] != 'nlb':
        return None
    name = nlb_manifest(execution.plan)['metadata']['name']
    service = execution.get('service', name, optional=True)
    if service:
        if service['metadata'].get('labels', {}).get(DEPLOYMENT_LABEL) != execution.plan['instance']:
            raise SetupError(tr('Kubernetes resource {0} already exists and belongs to another deployment.', name))
        return name, service['metadata']['uid']
    return None


def owned_metadata_class(execution, current=None):
    if not execution.plan.get('createMetadataClass'):
        return None
    name = execution.plan['metadataClass']
    resource = current if current is not None else execution.get('storageclass', name, namespaced=False, optional=True)
    if resource is None:
        return None
    receipt = execution.root / METADATA_CLASS_UID
    metadata = resource['metadata']
    uid = metadata.get('uid')
    if (not uid or receipt.is_symlink() or not receipt.is_file() or receipt.read_text().strip() != uid
            or metadata.get('labels', {}).get(DEPLOYMENT_LABEL) != execution.plan['instance']):
        raise SetupError(tr('Storage class {0} could not be matched to its creation record. Check the original deployment files before retrying.', name))
    return name, uid


def owned_software_buckets(aws, root, plan):
    from cleanup_storage import inspect_bucket

    targets = []
    for purpose, record in planned_bucket_records(plan):
        receipt = root / 'aws-cli' / f'{purpose}-creation.json'
        ready = root / 'aws-cli' / f'{purpose}-ready.json'
        if not receipt.exists() and not receipt.is_symlink() and not ready.exists() and not ready.is_symlink():
            continue
        verify_bucket_receipt(receipt, record)
        expected = {tag['Key']: tag['Value'] for tag in tags(record['deployment'], purpose)}
        name = inspect_bucket(aws, record['bucket'], record['account'], record['region'], expected)
        if name:
            targets.append(name)
    return targets


def owned_workload_identity(directory, plan):
    from deployment_preparation import aws

    if 'createRole' not in plan:
        return None
    preparation = workload_preparation(directory, plan)
    saved = workload_identity_receipt(directory, preparation)
    role, = preparation['roles']
    association_id = saved.get('associationId')
    role_id = saved.get('roleId')
    if association_id:
        associations = reviewed_pod_associations(preparation)
        if not associations:
            association_id = None
        else:
            _, association = associations[0]
            if (association['associationId'] != association_id or association['roleArn'] != role['arn']
                    or association.get('tags', {}).get('automq-deployment') != preparation['deployment']):
                raise SetupError(tr('The Kafka Pod Identity association changed after preparation. Ask the EKS administrator to check it before uninstalling.'))
    inline = False
    if role_id:
        def call(operation, *args, missing=None):
            return aws(plan['region'], 'iam', operation, '--role-name', role['name'], *args, missing=missing)

        found = call('get-role', missing='NoSuchEntity')
        if not found:
            role_id = None
        else:
            current = found['Role']
            if (not role['create'] or current['Arn'] != role['arn'] or current['RoleId'] != role_id
                    or not all(tag in current.get('Tags', []) for tag in role['tags'])
                    or policy_document(current['AssumeRolePolicyDocument']) != policy_document(role['trust'])):
                raise SetupError(tr('The dedicated Kafka IAM role changed after preparation. Ask the IAM administrator to check it before uninstalling.'))
            policy_names = call('list-role-policies')['PolicyNames']
            if (set(policy_names) - {WORKLOAD_INLINE_POLICY} or call('list-attached-role-policies')['AttachedPolicies']
                    or call('list-instance-profiles-for-role')['InstanceProfiles']):
                raise SetupError(tr('The dedicated Kafka IAM role has additional policies or instance profiles. Ask the IAM administrator to review the role before uninstalling.'))
            if WORKLOAD_INLINE_POLICY in policy_names:
                policy = call('get-role-policy', '--policy-name', WORKLOAD_INLINE_POLICY)['PolicyDocument']
                if policy_document(policy) != policy_document(role['policies'][0]['document']):
                    raise SetupError(tr('The dedicated Kafka IAM policy changed after preparation. Ask the IAM administrator to check it before uninstalling.'))
                inline = True
    return (association_id, role_id, inline) if association_id or role_id else None


def remove_workload_identity(directory, plan, reviewed):
    from deployment_preparation import aws

    if owned_workload_identity(directory, plan) != reviewed:
        raise SetupError(tr('Kafka IAM resources changed after the uninstall preview. Run the preview again.'))
    association_id, role_id, inline = reviewed
    if association_id:
        aws(plan['region'], 'eks', 'delete-pod-identity-association', '--cluster-name', plan['cluster']['name'],
            '--association-id', association_id)
    if role_id:
        args = ('--role-name', plan['role'].rsplit('/', 1)[-1])
        if inline:
            aws(plan['region'], 'iam', 'delete-role-policy', *args, '--policy-name', WORKLOAD_INLINE_POLICY)
        aws(plan['region'], 'iam', 'delete-role', *args)


def uninstall_software(ui, directory, *, preview):
    from cleanup import AWS as CleanupAWS, CleanupError
    from cleanup_storage import delete_bucket, delete_console_efs, inspect_owned_efs
    from core import RetryNode
    from final_deployment import cleanup_command, deployment_lock

    try:
        with deployment_lock(directory), ExitStack() as locks, tempfile.TemporaryDirectory(prefix='automq-software-') as temp:
            plan = read_plan(directory)
            execution = SoftwareExecution(directory, plan, Path(temp) / 'kubeconfig')
            status = execution.release_status()
            if status not in (None, 'deployed', 'failed'):
                raise SetupError(tr('Wait for the Helm release operation to finish before uninstalling.'))
            storage = owned_storage(execution)
            metadata_class = owned_metadata_class(execution)
            iam_dir = execution.root / 'iam'
            if 'createRole' in plan:
                locks.enter_context(deployment_lock(iam_dir))
            identity = owned_workload_identity(iam_dir, plan)
            nlb = owned_nlb(execution)
            cloud_storage = None
            cleanup_aws = CleanupAWS(plan['region'])
            buckets = owned_software_buckets(cleanup_aws, execution.root, plan)
            fs_plan = plan.get('efs')
            if fs_plan and fs_plan['source'] == 'create':
                if (execution.chart_dir / efs.RECEIPT).is_file():
                    cloud_storage = inspect_owned_efs(cleanup_aws, execution.chart_dir, fs_plan,
                                                      {**plan, 'name': plan['instance']})
                elif (Path(directory) / 'software-efs-started.json').is_file():
                    raise SetupError(tr('The EFS operation did not finish recording the created resources. Reconcile the original EFS deployment before uninstalling.'))
            ui.show(tr('Uninstall Kafka · EKS {0} · namespace {1} · Helm release {2}',
                       plan['cluster']['name'], plan['namespace'], plan['release']))
            for kind, name, _ in storage:
                ui.show(f'{kind} {name}')
            if nlb:
                ui.show(f'service {nlb[0]}')
            if metadata_class:
                ui.show(tr('Kafka metadata storage class {0}', metadata_class[0]))
            if cloud_storage:
                ui.show(f'EFS {cloud_storage.file_system}')
            for bucket in buckets:
                ui.show(tr('Kafka S3 bucket {0} and its data', bucket))
            if identity:
                association_id, role_id, _ = identity
                if association_id:
                    ui.show(tr('Kafka Pod Identity association {0}', association_id))
                if role_id:
                    ui.show(tr('Dedicated Kafka IAM role {0}', plan['role']))
            ui.explain(tr('Existing S3 buckets, IAM roles you supplied, the namespace and user-provided file systems stay with their owners.'))
            if preview:
                return 0
            ui.confirm(tr('Uninstall this Kafka Helm release and remove the resources listed above?'))
            if status:
                run([*execution.helm, 'uninstall', '-n', plan['namespace'], plan['release'],
                     '--wait', '--timeout', '10m'], timeout=620, env=execution.env)
            if nlb:
                if owned_nlb(execution) != nlb:
                    raise SetupError(tr('The Kafka NLB Service changed after the uninstall preview. Run the preview again.'))
                execution.delete_owned_object('service', *nlb, timeout=180)
            if storage != owned_storage(execution):
                raise SetupError(tr('Kafka storage changed after the uninstall preview. Run the preview again.'))
            if storage and execution.get('namespace', execution.namespace, namespaced=False, optional=True):
                used = json.loads(run([*execution.kube, '-n', execution.namespace, 'get', 'pods', '-o', 'json'],
                                      env=execution.env))['items']
                claims = {name for kind, name, _ in storage if kind == 'pvc'}
                if any(volume.get('persistentVolumeClaim', {}).get('claimName') in claims
                       for pod in used for volume in pod['spec'].get('volumes', [])):
                    raise SetupError(tr('A Pod still uses Kafka storage. Wait for all reviewed Pods to stop before retrying uninstall.'))
            for kind, name, uid in storage:
                execution.delete_owned_object(kind, name, uid, timeout=90)
            if metadata_class:
                if owned_metadata_class(execution) != metadata_class:
                    raise SetupError(tr('Kafka storage changed after the uninstall preview. Run the preview again.'))
                for kind, flags in (('pv', ()), ('pvc', ('-A',))):
                    result = json.loads(run([*execution.kube, 'get', kind, *flags, '-o', 'json'], env=execution.env))
                    if any(row['spec'].get('storageClassName') == metadata_class[0] for row in result['items']):
                        raise SetupError(tr('A volume or claim still uses storage class {0}. Rerun uninstall after those resources are gone.', metadata_class[0]))
                execution.delete_owned_object('storageclass', *metadata_class, timeout=90)
            if cloud_storage:
                refreshed = inspect_owned_efs(cleanup_aws, execution.chart_dir, fs_plan, {**plan, 'name': plan['instance']})
                if refreshed != cloud_storage:
                    raise SetupError(tr('Kafka storage changed after the uninstall preview. Run the preview again.'))
                delete_console_efs(cleanup_aws, refreshed)
            if buckets != owned_software_buckets(cleanup_aws, execution.root, plan):
                raise SetupError(tr('The reviewed S3 buckets changed after the uninstall preview. Run the preview again.'))
            for bucket in buckets:
                delete_bucket(cleanup_aws, bucket, plan['account'])
            if identity:
                remove_workload_identity(iam_dir, plan, identity)
            ui.show(tr('Kafka uninstall finished. The deployment files remain available for review.'))
            return 0
    except (Back, RetryNode):
        return 0
    except (CleanupError, OSError, PreparationError, SetupError, ValueError) as error:
        failure = error if isinstance(error, SetupError) else SetupError(str(error))
        ui.show_error(tr('Could not uninstall the Kafka Helm release'), failure, recovery=(
            tr('Keep the deployment folder. After addressing the error, run the preview to see what remains before continuing.'),
        ), expand=False)
        ui.show(cleanup_command(directory) + ' --preview')
        return 1
