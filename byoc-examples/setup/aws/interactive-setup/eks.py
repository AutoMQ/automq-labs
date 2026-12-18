"""EKS read-only checks and user-executed preparations."""
import json
from fnmatch import fnmatchcase
import math
import operator
import re
import shlex
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from textwrap import dedent
from typing import NamedTuple, Optional
from urllib.parse import unquote
from i18n import tr
from core import SetupError, aws_command, tags, write_private
from resources import script


SERVICE_ACCOUNT_YAML = 'service-account.yaml'
KAFKA_SCHEDULING_YAML = 'kafka-scheduling.yaml'
EBS_CSI_DRIVER = 'ebs.csi.aws.com'
EBS_CSI_PROVISIONERS = (EBS_CSI_DRIVER, 'ebs.csi.eks.amazonaws.com')


def kubeconfig_name(cluster):
    return f'eks-{cluster["name"]}.kubeconfig'


def update_kubeconfig(region, cluster):
    return aws_command(region, 'eks', 'update-kubeconfig', '--name', cluster['name'],
                       '--alias', cluster['arn'], '--kubeconfig', kubeconfig_name(cluster))


def kubectl_arguments(cluster, *args):
    return ['kubectl', '--kubeconfig', kubeconfig_name(cluster), '--context', cluster['arn'], *args]


def kubectl(cluster, *args):
    return shlex.join(kubectl_arguments(cluster, *args))


class KafkaJobCleanupError(SetupError):
    pass


@contextmanager
def temporary_kafka_job(kube, namespace, manifest, *, env):
    """Remove only the verification Job created by this run and wait for its Pods."""
    from cleanup import CleanupError, kube_delete_request, run_command

    name = manifest['metadata']['name']
    target = [*kube, '--namespace', namespace]
    try:
        created = run_command([*target, 'create', '-f', '-', '-o', 'json'],
                              input_text=json.dumps(manifest), timeout=20, env=env)
        uid = created['metadata']['uid']
        if not isinstance(uid, str) or not uid:
            raise ValueError()
    except (CleanupError, KeyError, OSError, subprocess.SubprocessError, TypeError, ValueError):
        raise SetupError(tr('Could not confirm creation of the Kafka verification Job {0} in namespace {1}.',
                            name, namespace)) from None
    check_error = None
    try:
        yield 'job/' + name
    except BaseException as error:
        check_error = error
        raise
    finally:
        try:
            path = f'/apis/batch/v1/namespaces/{namespace}/jobs/{name}'
            flags, request = kube_delete_request(path, uid, propagation_policy='Foreground')
            run_command([*target, *flags], input_text=request, timeout=15, env=env, missing='NotFound')
            deadline = time.monotonic() + 30
            while True:
                current = run_command([*target, 'get', 'job', name, '--ignore-not-found', '-o', 'json'],
                                      timeout=8, env=env)
                if current is None or current['metadata']['uid'] != uid:
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError()
                time.sleep(1)
        except (CleanupError, KeyError, OSError, subprocess.SubprocessError, TypeError, ValueError):
            message = tr('Could not confirm cleanup of the Kafka verification Job {0} and its Pods in namespace {1}.',
                         name, namespace)
            recovery = tr('Ask the EKS administrator to check this Job and grant permission to delete Jobs in this namespace.')
            if isinstance(check_error, SetupError):
                check_error.recovery += (message, recovery)
            elif check_error is None or isinstance(check_error, Exception):
                raise KafkaJobCleanupError(message, recovery=(recovery,), diagnostic_code='job-cleanup') from None


def get_kubernetes(kube, env, namespace, resource, name=None, *, namespaced=True, optional=False, timeout=None):
    from deployment_preparation import run

    flags = ['-n', namespace] if namespaced else []
    missing = ['--ignore-not-found'] if optional else []
    target = [resource] if name is None else [resource, name]
    kwargs = {'timeout': timeout} if timeout is not None else {}
    output = run([*kube, *flags, 'get', *target, *missing, '-o', 'json'], env=env, **kwargs)
    return json.loads(output) if output.strip() else None


def ebs_storage_class(metadata, *, reclaim_policy, parameters=None):
    return {
        'apiVersion': 'storage.k8s.io/v1', 'kind': 'StorageClass', 'metadata': metadata,
        'provisioner': EBS_CSI_DRIVER,
        'parameters': {'type': 'gp3', 'encrypted': 'true', **(parameters or {})},
        'reclaimPolicy': reclaim_policy, 'volumeBindingMode': 'WaitForFirstConsumer',
        'allowVolumeExpansion': True,
    }


def metadata_storage_issue(metadata, zones):
    if metadata.get('provisioner') not in EBS_CSI_PROVISIONERS:
        return tr('The selected StorageClass does not use an EBS CSI driver.')
    if zones > 1 and metadata.get('volumeBindingMode') != 'WaitForFirstConsumer':
        return tr('Multi-AZ KRaft storage needs an EBS StorageClass with WaitForFirstConsumer.')
    return None


def verify_metadata_storage(get, metadata_class, zones):
    metadata = get('storageclass', metadata_class, namespaced=False, optional=True)
    if metadata is None:
        raise SetupError(tr('StorageClass {0} does not exist in the selected EKS cluster. Select an existing EBS CSI StorageClass.',
                            metadata_class))
    issue = metadata_storage_issue(metadata, zones)
    if issue:
        raise SetupError(issue, recovery=(tr('Select another EBS StorageClass or let the wizard create a dedicated one.'),))


def verify_kubernetes_storage(get, metadata_class, zones, wal, pvc=None):
    verify_metadata_storage(get, metadata_class, zones)
    verify_wal_storage(get, wal, pvc)


def verify_wal_storage(get, wal, pvc=None):
    if wal != 'fsx':
        return
    claim = get('pvc', pvc, optional=True) or {}
    spec = claim.get('spec', {})
    volume = spec.get('volumeName')
    pv = {}
    if claim.get('status', {}).get('phase') == 'Bound' and volume and 'ReadWriteMany' in spec.get('accessModes', []):
        pv = get('pv', volume, namespaced=False, optional=True) or {}
    if pv.get('spec', {}).get('csi', {}).get('driver') != 'csi.trident.netapp.io':
        raise SetupError(tr('The ONTAP PVC must be Bound, use ReadWriteMany and be backed by Trident CSI.'))


def nodepool_read_command(region, cluster, pool):
    return update_kubeconfig(region, cluster) + ' && ' + kubectl(cluster, 'get', 'nodepool', pool, '-o', 'yaml')


def service_account_yaml(namespace, name, irsa_role=None):
    import yaml

    metadata = {'name': name, 'namespace': namespace}
    if irsa_role:
        metadata['annotations'] = {'eks.amazonaws.com/role-arn': irsa_role}
    return yaml.safe_dump({'apiVersion': 'v1', 'kind': 'ServiceAccount', 'metadata': metadata},
                          sort_keys=False).rstrip()


def kafka_node_selector(group, instance_type):
    return f'eks.amazonaws.com/nodegroup={group},node.kubernetes.io/instance-type={instance_type}'


def read_eks_nodes(region, cluster, selector):
    from deployment_preparation import CHECK_PROCESS_TIMEOUT, KUBECTL_CHECK_TIMEOUT, PreparationError, run, verify_eks_api

    with tempfile.TemporaryDirectory(prefix='automq-node-check-') as temp:
        config = Path(temp) / 'kubeconfig'
        env = verify_eks_api(region, cluster, kubeconfig_path=config)
        result = run(['kubectl', '--kubeconfig', str(config), '--context', cluster['arn'],
                      KUBECTL_CHECK_TIMEOUT, 'get', 'nodes', '-l', selector,
                      '-o', 'json'],
                     timeout=CHECK_PROCESS_TIMEOUT, env=env)
    try:
        inventory = json.loads(result)
        if not isinstance(inventory['items'], list):
            raise ValueError
        for node in inventory['items']:
            if not isinstance(node['metadata'], dict) or not isinstance(node['spec'], dict):
                raise ValueError
            conditions = node['status'].get('conditions', [])
            if not isinstance(conditions, list) or any(
                    not isinstance(row['type'], str) or not isinstance(row['status'], str) for row in conditions):
                raise ValueError
            # Kubernetes omits these fields for ordinary, uncordoned nodes.
            node['spec'].setdefault('unschedulable', False)
            node['spec'].setdefault('taints', [])
    except (AttributeError, KeyError, TypeError, ValueError):
        raise PreparationError('Kubernetes did not return a readable node list.') from None
    return {'nodes': inventory}


def kafka_node_inventory_command(region, cluster, group, instance_type):
    query = kubectl(cluster, 'get', 'nodes', '-l', kafka_node_selector(group, instance_type),
                    '-L', 'topology.kubernetes.io/zone')
    return update_kubeconfig(region, cluster) + ' && ' + query


def format_vpc(vpc_id, names):
    name = names.get(vpc_id)
    return f'{name} ({vpc_id})' if name and name != '-' else vpc_id


def cluster_blocker(cluster, vpc, *, require_access_entry=True):
    actual_vpc = (cluster.get('resourcesVpcConfig') or {}).get('vpcId')
    status = cluster.get('status')
    mode = cluster.get('accessConfig', {}).get('authenticationMode')
    if not actual_vpc:
        return 'missing_vpc'
    if actual_vpc != vpc:
        return 'other_vpc'
    if status != 'ACTIVE':
        return 'waiting' if status in ('CREATING', 'UPDATING') else 'inactive'
    if not require_access_entry:
        return None
    if mode == 'CONFIG_MAP':
        return 'config_map'
    if mode not in ('API', 'API_AND_CONFIG_MAP'):
        return 'authentication'
    return None


def validate_cluster(cluster, vpc, region, vpc_names=None, *, require_access_entry=True):
    blocker = cluster_blocker(cluster, vpc, require_access_entry=require_access_entry)
    if blocker is None:
        return
    name = cluster['name']
    actual_vpc = (cluster.get('resourcesVpcConfig') or {}).get('vpcId')
    status = cluster.get('status') or tr('unknown')
    mode = cluster.get('accessConfig', {}).get('authenticationMode')
    describe = aws_command(region, 'eks', 'describe-cluster', '--name', name,
                           '--query', 'cluster.{Vpc:resourcesVpcConfig.vpcId,Status:status,Authentication:accessConfig.authenticationMode,Health:health.issues}',
                           '--output', 'json')
    if blocker == 'other_vpc':
        names = vpc_names or {}
        message = tr('EKS cluster {0} belongs to {1}. You selected {2}. To use {0}, go back to Choose VPC and select {1}.',
                     name, format_vpc(actual_vpc, names), format_vpc(vpc, names))
        commands = []
    elif blocker in ('waiting', 'inactive'):
        message = tr('EKS cluster {0} is {1}. The guide needs ACTIVE.', name, status)
        if blocker == 'waiting':
            message += '\n' + tr('Wait for the cluster to become ACTIVE, then refresh and select it again.')
            commands = [shlex.join(['aws', 'eks', 'wait', 'cluster-active', '--name', name,
                                   '--region', region, '--no-cli-pager'])]
        else:
            message += '\n' + tr('Select another ACTIVE cluster, or ask the EKS administrator to inspect the cluster health and resolve any issues.')
            commands = []
    elif blocker == 'missing_vpc':
        message = tr('EKS did not report a VPC for {0}. Verify the cluster configuration with your AWS administrator, or choose another cluster.',
                     name)
        commands = []
    else:
        message = tr('EKS cluster {0} uses authentication mode {1}. AutoMQ Console needs API or API_AND_CONFIG_MAP for EKS access entries.',
                     name, mode or tr('unknown'))
        commands = []
        if blocker == 'config_map':
            message += '\n' + tr('Ask the EKS administrator to open the cluster in Amazon EKS, then go to Access → Access entries → Manage access and set the mode to API_AND_CONFIG_MAP. This keeps aws-auth and enables access entries. AWS does not allow switching back to CONFIG_MAP. Recheck after the cluster returns to ACTIVE.')
            commands.extend((tr('Administrator only. This command changes the cluster authentication mode.'),
                             aws_command(region, 'eks', 'update-cluster-config', '--name', name,
                                         '--access-config', 'authenticationMode=API_AND_CONFIG_MAP')))
        else:
            message += '\n' + tr('Ask the EKS administrator to verify the authentication mode, or select a cluster with access entries enabled.')
    raise SetupError(message, details=(*commands, tr('Verify the cluster with this read-only command.'), describe))


def evidence_collection_requirements(cluster_name):
    return tr('Run the check on a machine that can reach the Kubernetes API for {0}. It needs AWS CLI, kubectl and Python 3. Use an AWS CLI identity with eks:DescribeCluster and Kubernetes read access.', cluster_name)


def evidence_handoff(script_name, result_file):
    return tr('On success, the script prints the path to {0} and saves it next to the script. To delegate the check, send {1} to your EKS administrator. Ask them to open a terminal in the folder where they saved it, run {2}, and return {0}.',
              result_file, script_name, shlex.join(['bash', script_name]))


def evidence_command(directory,state,cluster,purpose):
    queries={'nodes':['get','nodes','-o','json'],'daemonsets':['-n','kube-system','get','daemonsets','-o','json'],
             'deployments':['-n','kube-system','get','deployments','-o','json'],'drivers':['get','csidrivers','-o','json']}
    if purpose=='automq-eks' and state.get('capacity_mode')=='karpenter':
        queries.update(nodepools=['get','nodepools.karpenter.sh','-o','json'],nodeclasses=['get','ec2nodeclasses.karpenter.k8s.aws','-o','json'])
    commands = {kind: kubectl_arguments(cluster, '--request-timeout=8s', *args) for kind, args in queries.items()}
    region = state['home']['region']
    cluster_name = cluster['name']
    kubeconfig = shlex.split(update_kubeconfig(region, cluster)) + [
        '--cli-connect-timeout', '5', '--cli-read-timeout', '10']
    verify = kubectl_arguments(cluster, '--request-timeout=8s', 'get', '--raw=/version')
    identity = aws_command(region, 'sts', 'get-caller-identity', '--output', 'json')
    describe = aws_command(region, 'eks', 'describe-cluster', '--name', cluster_name,
                           '--query', 'cluster.status', '--cli-connect-timeout', '5', '--cli-read-timeout', '10')
    messages = {
        'credentials': tr('AWS credentials for the EKS check are missing, expired, or could not be loaded. Sign in using the AWS configuration used to start the wizard. Restart the wizard if you change its AWS profile or environment credentials.'),
        'aws_access': tr('AWS denied access to the configuration for EKS cluster {0} in {1}. Check the AWS calling identity. If it is correct, ask an AWS administrator to verify that it can call eks:DescribeCluster for this cluster.', cluster_name, region),
        'aws_network': tr('This machine could not connect to the AWS EKS service API in {0} to read the configuration for {1}. Confirm that AWS CLI can reach the regional EKS service endpoint, then run the check again.', region, cluster_name),
        'aws_error': tr('The AWS CLI could not read the configuration for EKS cluster {0} in {1}. Verify that the cluster exists in the AWS account and Region used by the wizard, then run the check again.', cluster_name, region),
        'kube_login': tr('Kubernetes did not authenticate the AWS identity used to check EKS cluster {0}. Check the AWS calling identity and ask the EKS administrator to confirm that this identity can access the cluster.', cluster_name),
        'kube_access': tr('Kubernetes denied permission to list {0} in EKS cluster {1}. Ask the EKS administrator to grant this identity read access to that resource or to collect the results for you.'),
        'kube_network': tr('This machine could not connect to the Kubernetes API for EKS cluster {0}. The check could not read its nodes and add-ons. Connect to a network that can reach this cluster, then run the check again.', cluster_name),
        'kube_error': tr('Could not list {0} in EKS cluster {1}. Ask the EKS administrator to check whether that Kubernetes resource is available, then collect the results again.'),
        'missing_tool': tr('Required command {0} is missing. Install it on this machine and run the check again, or run the collection script on a machine with the required tools.'),
        'start_tool': tr('Could not start {0}. Check that it is installed and executable on this machine, or run the collection script on another machine.'),
        'invalid_output': tr('Kubernetes did not return usable data for {0} in EKS cluster {1}. Ask the EKS administrator to check this resource, then collect the results again.'),
        'save_error': tr('Could not save {0} next to the collection script. Allow the account running the script to write to that directory, then run the check again.'),
        'no_new_file': tr('This check did not produce a new results file.'),
    }
    read_identity = tr('Run this read-only command with the same AWS CLI configuration. Check that Account and Arn identify the account and identity intended for this deployment.')
    read_eks = tr('Run this read-only command with the same AWS CLI configuration. A cluster status confirms AWS CLI can read the configuration. Run the full check again to verify Kubernetes access.')
    read_version = tr('Run this read-only command on the machine running the check. A version response confirms that this machine can reach the Kubernetes API. Run the full check again to verify access to nodes and add-ons.')
    fields = {
        'nodes': ('status', ('conditions',)),
        'daemonsets': ('status', ('numberReady', 'desiredNumberScheduled')),
        'deployments': ('status', ('availableReplicas',)),
        'nodepools': ('spec', ('template', 'limits')),
        'nodeclasses': ('status', ('subnets', 'securityGroups')),
    }
    lines = [
        'if ! command -v python3 >/dev/null 2>&1; then printf "%s\\n" '
        + shlex.quote(messages['missing_tool'].format('python3')) + ' >&2; exit 127; fi',
        'python3 - "${1-}" <<\'PY_EVIDENCE\'',
        'import json',
        'from datetime import datetime, timezone',
        'from pathlib import Path',
        'from subprocess import run, TimeoutExpired',
        'import shlex',
        'import sys',
        'from tempfile import TemporaryDirectory',
        f'kubeconfig = {kubeconfig!r}',
        f'messages = {messages!r}',
        f'cluster_name = {cluster_name!r}',
        f'verify = {verify!r}',
        f'identity = {identity!r}',
        f'describe = {describe!r}',
        f'read_identity = {read_identity!r}',
        f'read_eks = {read_eks!r}',
        f'read_version = {read_version!r}',
        f'commands = {commands!r}',
        f'fields = {fields!r}',
        f'result = {{"clusterArn": {cluster["arn"]!r}}}',
        f'output = Path({(purpose+"-evidence.json")!r})',
        dedent('''\
            def fail(reason, *args):
                details = []
                if reason in ('credentials', 'aws_access', 'aws_error', 'kube_login', 'kube_access'):
                    details = [read_identity, identity]
                elif reason == 'aws_network':
                    details = [read_eks, describe]
                elif reason == 'kube_network':
                    config_index = verify.index('--kubeconfig') + 1
                    verify[config_index] = str(Path(verify[config_index]).resolve())
                    details = [read_version, shlex.join(verify)]
                message = messages[reason].format(*args) + '\\n' + messages['no_new_file']
                if sys.argv[1] == '--wizard':
                    print(json.dumps({'message': message, 'details': details}))
                else:
                    print(message, file=sys.stderr)
                    if details:
                        print('\\n'.join(details), file=sys.stderr)
                sys.exit(1)

            def collect(command, resource=None):
                try:
                    response = run(command, encoding='utf-8', errors='replace', capture_output=True,
                                   timeout=20 if resource is None else 12)
                except FileNotFoundError:
                    fail('missing_tool', command[0])
                except OSError:
                    fail('start_tool', command[0])
                except TimeoutExpired:
                    fail('aws_network' if resource is None else 'kube_network')
                if response.returncode == 0:
                    return response.stdout
                error = response.stderr.lower()
                if any(token in error for token in ('expiredtoken', 'sso session', 'sso token', 'unable to locate credentials', 'error loading token', 'invalidclienttokenid', 'unrecognizedclientexception')):
                    fail('credentials')
                if resource is None:
                    if any(token in error for token in ('accessdenied', 'unauthorized', 'not authorized')):
                        fail('aws_access')
                    if any(token in error for token in ('timeout', 'timed out', 'could not connect')):
                        fail('aws_network')
                    fail('aws_error')
                if any(token in error for token in ('unauthorized', 'must be logged in')):
                    fail('kube_login')
                if 'forbidden' in error:
                    fail('kube_access', resource, cluster_name)
                if any(token in error for token in ('deadline exceeded', 'timeout', 'timed out', 'eof', 'no such host', 'unable to connect', 'connection refused', 'connection reset', 'no route to host', 'proxyconnect')):
                    fail('kube_network')
                fail('kube_error', resource, cluster_name)

            collect(kubeconfig)
            for kind, command in commands.items():
                resource = command[command.index('get') + 1]
                if '-n' in command:
                    resource += ' (' + command[command.index('-n') + 1] + ')'
                raw = collect(command, resource)
                try:
                    evidence = []
                    for obj in json.loads(raw)['items']:
                        row = {'metadata': {'name': obj['metadata']['name']}}
                        if kind in fields:
                            section, keys = fields[kind]
                            values = obj.get(section, {})
                            row[section] = {key: values[key] for key in keys if key in values}
                        if kind == 'nodepools':
                            resources = obj.get('status', {}).get('resources', {})
                            row['status'] = {'resources': {'cpu': resources['cpu']} if 'cpu' in resources else {}}
                        if kind == 'nodes':
                            capacity = obj.get('status', {}).get('capacity', {})
                            if 'cpu' in capacity:
                                row['status']['capacity'] = {'cpu': capacity['cpu']}
                            row['metadata']['labels'] = obj['metadata'].get('labels', {})
                            spec = obj.get('spec', {})
                            row['spec'] = {'taints': spec.get('taints', []),
                                           'unschedulable': spec.get('unschedulable', False)}
                            if 'providerID' in spec:
                                row['spec']['providerID'] = spec['providerID']
                        evidence.append(row)
                    result[kind] = {'items': evidence}
                except (ValueError, KeyError, TypeError):
                    fail('invalid_output', resource, cluster_name)

            try:
                with TemporaryDirectory(dir=output.parent) as tmp:
                    pending = Path(tmp) / output.name
                    result['collectedAt'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
                    pending.write_text(json.dumps(result, separators=(',', ':')))
                    pending.replace(output)
            except OSError:
                fail('save_error', output.name)
            print(output.resolve())
        '''),
        'PY_EVIDENCE',
    ]
    return script(directory,f'collect-{purpose}-evidence.sh',lines)


def run_evidence_check(script_path, output, *, env=None):
    try:
        result = subprocess.run(['bash', str(script_path), '--wizard'], encoding='utf-8', errors='replace',
                                capture_output=True, **({'env': env} if env is not None else {}))
    except OSError:
        raise SetupError(tr('Could not start the EKS check script. Make sure Bash is installed and available in this terminal, or run the script on another machine.')) from None
    if result.returncode:
        if result.returncode == 127:
            raise SetupError(tr('Required command {0} is missing. Install it on this machine and run the check again, or run the collection script on a machine with the required tools.', 'python3'))
        try:
            failure = json.loads(result.stdout)
            message, details = failure['message'], failure['details']
            if not isinstance(message, str) or not isinstance(details, list) or not all(isinstance(line, str) for line in details):
                raise ValueError()
        except (ValueError, TypeError, KeyError):
            raise SetupError(tr('The EKS check did not produce a new results file. Try running the check again. If it still fails, give the collection script to the EKS administrator and ask for a fresh results file.')) from None
        raise SetupError(message, details=details)
    try:
        return Path(output).read_text()
    except OSError:
        raise SetupError(tr('The check finished but the wizard could not read {0}. Verify that this terminal can read the file, then import it or run the check again.', Path(output).name)) from None


def _valid_nodepool_structure(row):
    spec = row.get('spec', {})
    if not isinstance(spec, dict) or not isinstance(spec.get('limits', {}), dict):
        return False
    template = spec.get('template', {})
    if not isinstance(template, dict):
        return False
    metadata, template_spec = template.get('metadata', {}), template.get('spec', {})
    if not isinstance(metadata, dict) or not isinstance(template_spec, dict):
        return False
    requirements = template_spec.get('requirements', [])
    labels = metadata.get('labels', {})
    reference = template_spec.get('nodeClassRef', {})
    return (isinstance(labels, dict) and all(isinstance(value, str) for value in labels.values())
            and isinstance(reference, dict) and isinstance(requirements, list)
            and all(isinstance(req, dict) and isinstance(req.get('key'), str)
                    and isinstance(req.get('operator'), str) and isinstance(req.get('values', []), list)
                    and all(isinstance(value, str) for value in req.get('values', [])) for req in requirements))


def invalid_evidence_section(data):
    counters = {
        'daemonsets': ('numberReady', 'desiredNumberScheduled'),
        'deployments': ('availableReplicas',),
    }
    for field in ('daemonsets', 'deployments', 'drivers', 'nodes', 'nodepools', 'nodeclasses'):
        section = data.get(field, {'items': []})
        rows = section.get('items') if isinstance(section, dict) else None
        if not isinstance(rows, list):
            return field
        for row in rows:
            metadata = row.get('metadata') if isinstance(row, dict) else None
            if not isinstance(metadata, dict) or not isinstance(metadata.get('name'), str):
                return field
            status = row.get('status', {})
            if not isinstance(status, dict) or any(type(status.get(counter, 0)) is not int
                                                   for counter in counters.get(field, ())):
                return field
            if field in ('nodes', 'nodeclasses'):
                items = status.get('conditions' if field == 'nodes' else 'subnets', [])
                if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                    return field
                if field == 'nodeclasses' and any(not isinstance(item.get('id'), str) for item in items):
                    return field
                if field == 'nodes':
                    labels = metadata.get('labels', {})
                    if not isinstance(labels, dict) or any(not isinstance(value, str) for value in labels.values()):
                        return field
            if field == 'nodepools' and not _valid_nodepool_structure(row):
                return field
    return None


def node_is_ready(node):
    return any(condition.get('type') == 'Ready' and condition.get('status') == 'True'
               for condition in node.get('status', {}).get('conditions', []))


class EKSComponents(NamedTuple):
    drivers: tuple[str, ...]
    storage_controllers: tuple[str, ...]
    needs_load_balancer: bool

    @property
    def deployments(self):
        optional = ('aws-load-balancer-controller',) if self.needs_load_balancer else ()
        return self.storage_controllers + optional


def eks_components(wal, console=False, *, require_nlb=True, require_efs=True, require_trident=False):
    drivers = ['ebs.csi.aws.com']
    controllers = ['ebs-csi-controller']
    if wal == 'FSWAL' and not console and require_efs:
        drivers.append('efs.csi.aws.com')
        controllers.append('efs-csi-controller')
    if require_trident:
        drivers.append('csi.trident.netapp.io')
    return EKSComponents(tuple(drivers), tuple(controllers), require_nlb and not console)


def eks_component_options(state):
    if state.get('console_mode') != 'software':
        return {}
    mode = state.get('software_fs')
    return {'require_nlb': state.get('software_access_mode') == 'nlb',
            'require_efs': mode == 'efs', 'require_trident': mode == 'fsx'}


def check_evidence(data, cluster, wal, console=False, **requirements):
    name = cluster['name']
    if data.get('clusterArn') != cluster['arn']:
        raise SetupError(tr('The results file does not match EKS cluster {0}. Run the check for this cluster or import a results file collected from it.', name))
    def names(key): return {x['metadata']['name']:x for x in data.get(key,{}).get('items',[])}
    ds=names('daemonsets'); deployments=names('deployments'); drivers=names('drivers')
    if 'aws-node' not in ds:
        raise SetupError(tr('The results for {0} do not include Amazon VPC CNI (aws-node). Kafka and Console Pods need IP addresses from VPC subnets. Ask the EKS administrator to install the add-on and run the check again when it is ready.', name))
    status=ds['aws-node'].get('status',{})
    ready_nodes = status.get('numberReady', 0)
    required_nodes = max(1, status.get('desiredNumberScheduled', 1))
    if ready_nodes < required_nodes:
        raise SetupError(tr('Amazon VPC CNI (aws-node) is ready on {0} of the {1} required nodes in {2}. Ask the EKS administrator to restore the add-on and rerun the check when it is ready on all required nodes.', ready_nodes, required_nodes, name))
    components = eks_components(wal, console, **requirements)
    missing = [driver for driver in components.drivers if driver not in drivers]
    if missing:
        raise SetupError(tr('The results for {0} are missing these storage drivers required by the selected deployment: {1}. Ask the EKS administrator to install them and run the check again when their controllers are available.', name, ', '.join(missing)))
    for controller in components.storage_controllers:
        if deployments.get(controller,{}).get('status',{}).get('availableReplicas',0)<1:
            raise SetupError(tr('The results for {0} show no available replica of {1}. Ask the EKS administrator to restore this storage controller, then collect new results when at least one replica is available.', name, controller))
    if components.needs_load_balancer and deployments.get('aws-load-balancer-controller',{}).get('status',{}).get('availableReplicas',0)<1:
        raise SetupError(tr('AWS Load Balancer Controller is unavailable in {0}. It is needed to provide network load balancers for Kafka. Ask the EKS administrator to install or restore the controller, then rerun the check when it has an available replica.', name))
    ready = [node for node in names('nodes').values() if node_is_ready(node)]
    if not ready:
        raise SetupError(tr('The results for {0} show no Ready worker nodes. Ask the EKS administrator to restore the workers, then collect new results when kubectl get nodes shows at least one Ready node.', name))
    return {'readyNodes': len(ready), 'drivers': sorted(drivers),
            'capacity': 'not tested', 'connectivity': 'not tested'}


def pod_scheduling(expressions, tolerations):
    return {
        'affinity': {'nodeAffinity': {'requiredDuringSchedulingIgnoredDuringExecution': {
            'nodeSelectorTerms': [{'matchExpressions': expressions}],
        }}},
        'tolerations': tolerations,
    }


def chart_affinities(state):
    schedule = json.loads(state.get('schedule') or '{}')
    terms = (schedule.get('affinity', {}).get('nodeAffinity', {})
             .get('requiredDuringSchedulingIgnoredDuringExecution', {}).get('nodeSelectorTerms', []))
    if len(terms) > 1 or any(
        term.get('matchFields') or any(row['operator'] != 'In' for row in term.get('matchExpressions', []))
        for term in terms
    ):
        raise SetupError(tr('The Helm Chart supports one node selector term with In expressions. Edit the placement file or use the default node pool placement.'))
    selectors = {}

    def restrict(key, values):
        current = set(values)
        selectors[key] = selectors[key] & current if key in selectors else current
        if not selectors[key]:
            raise SetupError(tr('The Kafka placement rules exclude the reviewed value for {0}.', key))

    if terms:
        for row in terms[0].get('matchExpressions', []):
            restrict(row['key'], row['values'])
    if state.get('capacity_mode') == 'karpenter':
        restrict('karpenter.sh/nodepool', [state['karpenter_nodepool']])
    else:
        restrict('eks.amazonaws.com/nodegroup', [state['nodegroup']['nodegroupName']])
    restrict('node.kubernetes.io/instance-type', [state['instance_type']])
    restrict('topology.kubernetes.io/zone', [row['AvailabilityZone'] for row in state['subnets']])
    return [{'key': key, 'values': sorted(values)} for key, values in selectors.items()], schedule.get('tolerations', [])


def helm_zone_spread(zone_count):
    return {'zoneSpreadConstraints': zone_count > 1, 'topologySpreadWhenUnsatisfiable': 'DoNotSchedule'}


def kafka_scheduling_yaml(state, *, helm=False, helm_values=None, schedule_spec=None):
    import yaml

    comments = ''
    if helm:
        spread = helm_zone_spread(len(state['subnets']))
        if helm_values is None:
            affinities, tolerations = chart_affinities(state)
        else:
            values = helm_values['global']
            affinities = values['nodeAffinities']
            tolerations = values['tolerations']
            spread = {key: values[key] for key in spread}
        document = pod_scheduling([dict(row, operator='In') for row in affinities], tolerations)
        # Keep this file compatible with the affinity/toleration reader.
        comments = ''.join(f'# {line}\n' for line in yaml.safe_dump({'global': spread}, sort_keys=False).splitlines())
    else:
        document = json.loads(schedule_spec if schedule_spec is not None else state.get('schedule') or '{}')
    return comments + yaml.safe_dump(document, sort_keys=False)


def kafka_scheduling_artifact(state, **options):
    from deployment_layout import DeploymentArtifact

    return DeploymentArtifact(KAFKA_SCHEDULING_YAML, kafka_scheduling_yaml(state, **options))


def scheduling(raw, *, nodepool=None, instance_type=None):
    import yaml
    try:
        value = yaml.safe_load(raw)
    except yaml.MarkedYAMLError as error:
        mark = error.problem_mark
        if mark:
            raise SetupError(tr('Scheduling YAML or JSON could not be parsed at line {0}, column {1}. Correct the syntax, then select the file again.',
                                mark.line + 1, mark.column + 1)) from None
        raise SetupError(tr('Save the scheduling file as valid YAML or JSON and select it again.')) from None
    except yaml.YAMLError:
        raise SetupError(tr('Save the scheduling file as valid YAML or JSON and select it again.')) from None
    if not isinstance(value, dict) or set(value) - {'affinity', 'tolerations'}:
        raise SetupError(tr('The scheduling file needs a mapping with affinity and/or tolerations. Configure node affinity under affinity.nodeAffinity and remove other top-level fields.'))
    current=value
    for key,allowed in [('affinity',{'nodeAffinity'}),('nodeAffinity',{'requiredDuringSchedulingIgnoredDuringExecution'}),('requiredDuringSchedulingIgnoredDuringExecution',{'nodeSelectorTerms'})]:
        current=current.get(key,{})
        if not isinstance(current,dict) or set(current)-allowed:
            raise SetupError(tr('The scheduling field {0} must be a mapping that contains only {1}. Correct the field and select the file again.',
                                key, next(iter(allowed))))
    terms=current.get('nodeSelectorTerms',[])
    if not isinstance(terms,list) or len(terms)>1:
        raise SetupError(tr('Use a list containing at most one nodeSelectorTerm. Put the requirements that should all apply in that term’s matchExpressions.'))
    for term in terms:
        if not isinstance(term,dict) or set(term)!={'matchExpressions'} or not isinstance(term['matchExpressions'],list) or not term['matchExpressions']:
            raise SetupError(tr('The node selector term needs a non-empty matchExpressions list. Add the expressions, then select the file again.'))
        for exp in term['matchExpressions']:
            if not isinstance(exp,dict) or set(exp)!={'key','operator','values'} or exp['operator']!='In' or not isinstance(exp['key'],str) or not exp['key'] or not isinstance(exp['values'],list) or not exp['values'] or any(not isinstance(v,str) or not v for v in exp['values']):
                raise SetupError(tr('Set a non-empty key, operator In and a non-empty list of strings in each matchExpressions item.'))
            if (exp['key'] == 'node.kubernetes.io/instance-type' and instance_type
                    and instance_type not in exp['values']):
                raise SetupError(tr('The file requires instance type {0}, but the wizard selected {1}. Remove node.kubernetes.io/instance-type from the file and set the intended type in EKS compute capacity.',
                                    ', '.join(exp['values']), instance_type))
            if exp['key'] in ('node.kubernetes.io/instance-type', 'topology.kubernetes.io/zone'):
                raise SetupError(tr('Set the instance type and zones in the guide. Remove {0} from the scheduling file.', exp['key']))
    tolerations = value.get('tolerations', [])
    if not isinstance(tolerations, list):
        raise SetupError(tr('Enter tolerations as a list of Kubernetes toleration objects. Use [] if there are none, then select the file again.'))
    for index, toleration in enumerate(tolerations, 1):
        if (not isinstance(toleration, dict)
                or any(not isinstance(toleration.get(key, ''), str) for key in ('key', 'value', 'effect', 'operator'))
                or 'tolerationSeconds' in toleration and type(toleration['tolerationSeconds']) is not int):
            raise SetupError(tr('Toleration {0} must be an object. Use strings for key, value, effect and operator, and use a whole number for tolerationSeconds if provided. Correct the entry and select the file again.',
                                index))
    if nodepool is not None:
        affinity = value.setdefault('affinity', {}).setdefault('nodeAffinity', {})
        required = affinity.setdefault('requiredDuringSchedulingIgnoredDuringExecution', {})
        terms = required.setdefault('nodeSelectorTerms', [])
        if not terms:
            terms.append({'matchExpressions': []})
        expressions = terms[0]['matchExpressions']
        key = 'karpenter.sh/nodepool'
        if any(exp['key'] == key and nodepool not in exp['values'] for exp in expressions):
            raise SetupError(tr('The scheduling file excludes NodePool {0}. Use a file that allows this NodePool.', nodepool))
        terms[0]['matchExpressions'] = [exp for exp in expressions if exp['key'] != key]
        terms[0]['matchExpressions'].append({'key': key, 'operator': 'In', 'values': [nodepool]})
    return json.dumps(value)


def default_karpenter_scheduling(pool_name, evidence):
    """Pin Kafka to its NodePool and tolerate only the pool's persistent taints."""
    pools = evidence.get('nodepools') if isinstance(evidence, dict) else None
    items = pools.get('items') if isinstance(pools, dict) else None
    matches = [item for item in items if isinstance(item, dict)
               and isinstance(item.get('metadata'), dict)
               and item['metadata'].get('name') == pool_name] if isinstance(items, list) else []
    if not isinstance(pool_name, str) or not pool_name or len(matches) != 1:
        raise SetupError(tr('The EKS results must contain exactly one NodePool named {0}. Collect fresh results before using default scheduling.', pool_name))
    spec = matches[0].get('spec')
    template = spec.get('template') if isinstance(spec, dict) else None
    node = template.get('spec') if isinstance(template, dict) else None
    taints = node.get('taints', []) if isinstance(node, dict) else None
    if not isinstance(taints, list):
        raise SetupError(tr('The EKS results for NodePool {0} contain invalid scheduling settings. Ask the EKS administrator to check the NodePool and collect fresh results.', pool_name))
    tolerations = []
    seen = set()
    for taint in taints:
        if (not isinstance(taint, dict) or not isinstance(taint.get('key'), str)
                or not taint['key'] or taint['key'] != taint['key'].strip()
                or not isinstance(taint.get('value', ''), str)
                or taint.get('effect') not in ('NoSchedule', 'PreferNoSchedule', 'NoExecute')):
            raise SetupError(tr('The EKS results for NodePool {0} contain invalid scheduling settings. Ask the EKS administrator to check the NodePool and collect fresh results.', pool_name))
        identity = (taint['key'], taint.get('value', ''), taint['effect'])
        if identity not in seen:
            seen.add(identity)
            tolerations.append({'key': identity[0], 'value': identity[1], 'operator': 'Equal', 'effect': identity[2]})
    return scheduling(json.dumps({'tolerations': tolerations}), nodepool=pool_name)


def check_scheduling_selection(schedule, state, evidence=None):
    """Check required affinity against the capacity already selected in the wizard."""
    terms = (schedule.get('affinity', {}).get('nodeAffinity', {})
             .get('requiredDuringSchedulingIgnoredDuringExecution', {}).get('nodeSelectorTerms', []))
    allowed = {}
    for rule in terms[0]['matchExpressions'] if terms else ():
        key, values = rule['key'], set(rule['values'])
        allowed[key] = allowed.get(key, values) & values
        if not allowed[key]:
            raise SetupError(tr('The rules for {0} have no value in common. Edit the file so the conditions for this label can all match.', key))

    instance_type = state.get('instance_type')
    instance = state.get('instance_spec', {})
    known = {'kubernetes.io/os': 'linux'}
    architecture = {'arm': 'arm64', 'x86': 'amd64'}.get(instance.get('architecture'))
    if architecture:
        known['kubernetes.io/arch'] = architecture
    if state.get('capacity_mode') == 'karpenter':
        if instance_type and all(key in instance for key in ('type', 'architecture', 'cpu', 'memoryGiB')):
            known.update(_karpenter_instance_labels(instance))
        if state.get('karpenter_nodepool'):
            known['karpenter.sh/nodepool'] = state['karpenter_nodepool']
    elif state.get('nodegroup', {}).get('nodegroupName'):
        known['eks.amazonaws.com/nodegroup'] = state['nodegroup']['nodegroupName']

    for key, actual in known.items():
        if key in allowed and actual not in allowed[key]:
            raise SetupError(tr('The scheduling rule for {0} allows {1}, but the selected capacity uses {2}. Edit the file or return to EKS compute capacity to change the selection.',
                                key, ', '.join(sorted(allowed[key])), actual))
    pool = known.get('karpenter.sh/nodepool')
    if pool and evidence:
        _check_selected_nodepool(pool, evidence, {**allowed, **{key: {value} for key, value in known.items()}})
    return allowed


def _node_scheduling_fields(node):
    labels = node['metadata'].get('labels')
    spec = node.get('spec')
    if not isinstance(labels, dict) or any(not isinstance(value, str) for value in labels.values()):
        return None
    if not isinstance(spec, dict) or type(spec.get('unschedulable')) is not bool:
        return None
    taints = spec.get('taints')
    if not isinstance(taints, list) or any(
            not isinstance(taint, dict) or not all(isinstance(taint.get(key), str) for key in ('key', 'effect'))
            or not isinstance(taint.get('value', ''), str) for taint in taints):
        return None
    return labels, spec['unschedulable'], taints


def scheduling_snapshot_message(schedule, allowed, state, evidence):
    """Report current node matches. Scaling and scheduler resource fit are separate."""
    from deployment_preparation import missing_tolerations

    if not evidence or 'nodes' not in evidence:
        return tr('Node match not checked. Use a fresh EKS results file to verify node labels, taints and scheduling status.')
    nodes = evidence['nodes']['items']
    fields = [_node_scheduling_fields(node) for node in nodes]
    if any(row is None for row in fields):
        return tr('Node match not checked. This EKS snapshot lacks node labels or scheduling status. Run the current read-only EKS collector and import fresh results.')
    tolerations = schedule.get('tolerations', [])
    if any(tol.get('operator', '') not in ('', 'Equal', 'Exists') for tol in tolerations):
        return tr('Node match not checked. Ask the EKS administrator to verify the toleration operators against the cluster version.')

    zones = {subnet['AvailabilityZone'] for subnet in state.get('subnets', [])}
    instance_type = state.get('instance_type')
    pool = state.get('karpenter_nodepool')
    group = state.get('nodegroup', {}).get('nodegroupName')
    matches, matched_zones = 0, set()
    blocking_labels, blocking_taints = set(), set()
    for node, (labels, cordoned, taints) in zip(nodes, fields):
        zone = labels.get('topology.kubernetes.io/zone')
        if (zones and zone not in zones
                or instance_type and labels.get('node.kubernetes.io/instance-type') != instance_type
                or pool and labels.get('karpenter.sh/nodepool') != pool
                or group and labels.get('eks.amazonaws.com/nodegroup') != group):
            continue
        if cordoned or not any(condition.get('type') == 'Ready' and condition.get('status') == 'True'
                               for condition in node.get('status', {}).get('conditions', [])):
            continue
        wrong_labels = {key for key, values in allowed.items() if labels.get(key) not in values}
        untolerated = {
            taint['key'] + ':' + taint['effect'] for taint in missing_tolerations(taints, tolerations)
        }
        blocking_labels.update(wrong_labels)
        blocking_taints.update(untolerated)
        if not wrong_labels and not untolerated:
            matches += 1
            matched_zones.add(zone)

    if matches:
        message = tr('EKS snapshot found {0} Ready nodes in the selected capacity matching the labels and taints. Check available resources and scaling before deployment.', matches)
        if zones - matched_zones:
            message += ' ' + tr('No matching node in {0}. Verify that the selected capacity can scale in those zones.',
                                 ', '.join(sorted(zones - matched_zones)))
        return message
    message = tr('No Ready node in this EKS snapshot matches the selected capacity and scheduling rules. Verify node settings and scale-out with the EKS administrator.')
    if blocking_labels:
        message += ' ' + tr('Verify required labels {0} on the nodes.', ', '.join(sorted(blocking_labels)))
    if blocking_taints:
        message += ' ' + tr('Verify tolerations for taints {0}.', ', '.join(sorted(blocking_taints)))
    return message


def workload_identity_trust(account, namespace, service_account, method, *, cluster_arn=None, issuer=None):
    if method == 'pod':
        tags = {'aws:RequestTag/kubernetes-namespace': namespace,
                'aws:RequestTag/kubernetes-service-account': service_account}
        if cluster_arn:
            tags['aws:RequestTag/eks-cluster-arn'] = cluster_arn
        statement = {'Effect': 'Allow', 'Principal': {'Service': 'pods.eks.amazonaws.com'},
                     'Action': ['sts:AssumeRole', 'sts:TagSession'], 'Condition': {'StringEquals': tags}}
    else:
        provider = issuer.removeprefix('https://')
        statement = {'Effect': 'Allow', 'Principal': {'Federated': f'arn:aws:iam::{account}:oidc-provider/{provider}'},
                     'Action': 'sts:AssumeRoleWithWebIdentity',
                     'Condition': {'StringEquals': {provider + ':aud': 'sts.amazonaws.com',
                                                    provider + ':sub': f'system:serviceaccount:{namespace}:{service_account}'}}}
    return {'Version': '2012-10-17', 'Statement': [statement]}


def trust(state, cluster, namespace, sa, method):
    account = state['account'] if method == 'irsa' else None
    issuer = cluster['identity']['oidc']['issuer'] if method == 'irsa' else None
    return workload_identity_trust(account, namespace, sa, method, issuer=issuer)


def workload_role_name(state, purpose):
    return f'automq-setup-{state["name"]}-{purpose}'


def workload_trust_matches(role, expected):
    document = role.get('AssumeRolePolicyDocument')
    if isinstance(document, str):
        try:
            document = json.loads(unquote(document))
        except ValueError:
            return None
    if not isinstance(document, dict):
        return None
    statements = document.get('Statement', [])
    if isinstance(statements, dict):
        statements = [statements]
    target = expected['Statement'][0]
    principal_type, principal = next(iter(target['Principal'].items()))

    def values(value):
        return value if isinstance(value, list) else [value]

    required = set(values(target['Action']))
    context = target['Condition']['StringEquals']
    allowed = set()
    for statement in statements:
        signer = statement.get('Principal', {})
        if statement.get('Effect') != 'Allow' or not isinstance(signer, dict) or principal not in values(signer.get(principal_type)):
            continue
        conditions = statement.get('Condition', {})
        if any(key in context and not any(compare(context[key], value) for value in values(expected_value))
               for operation, compare in [('StringEquals', operator.eq), ('StringLike', fnmatchcase)]
               for key, expected_value in conditions.get(operation, {}).items()):
            continue
        allowed.update(action for action in required
                       if any(fnmatchcase(action.lower(), pattern.lower()) for pattern in values(statement.get('Action', []))))
    return required.issubset(allowed)


def binding_commands(directory,state,cluster,namespace,sa,method,role,purpose):
    region = state['home']['region']
    caller = aws_command(region, 'sts', 'get-caller-identity', '--query', 'Account', '--output', 'text')
    account = shlex.quote(state['account'])
    lines = ['# Check the AWS account before preparing the Kubernetes identity.',
             f'SETUP_ACCOUNT=$({caller})',
             f'[ "$SETUP_ACCOUNT" = {account} ] || {{ printf "Use AWS account %s.\\n" {account} >&2; exit 1; }}',
             '# Write a kubeconfig for the selected cluster in this directory.',
             update_kubeconfig(region, cluster),
             '# Save a UID only when this command creates the object.',
             'SETUP_RECEIPTS="${AUTOMQ_BINDING_RECEIPTS:-.binding-receipts}"',
             'mkdir -p -- "$SETUP_RECEIPTS"']
    for resource,name,ns in [('namespace',namespace,[]),('serviceaccount',sa,['-n',namespace])]:
        get=kubectl(cluster,'--request-timeout=10s',*ns,'get',resource,name,'--ignore-not-found','-o','name')
        create=kubectl(cluster,'--request-timeout=10s',*ns,'create',resource,name,'-o','jsonpath={.metadata.uid}')
        receipt = f'$SETUP_RECEIPTS/{purpose}-{resource}.uid'
        lines += [f'SETUP_EXISTING=$({get})', 'if [ -z "$SETUP_EXISTING" ]; then',
                  f'  SETUP_UID=$({create})', '  [ -n "$SETUP_UID" ]',
                  f'  printf "%s\\n" "$SETUP_UID" > "{receipt}.tmp"',
                  f'  mv -- "{receipt}.tmp" "{receipt}"', 'fi']
    if method=='pod':
        scope = ('--cluster-name', cluster['name'], '--namespace', namespace, '--service-account', sa)
        lookup = aws_command(region, 'eks', 'list-pod-identity-associations', *scope,
                             '--query', 'associations[0].associationId', '--output', 'text')
        create = aws_command(region, 'eks', 'create-pod-identity-association', *scope, '--role-arn', role['Arn'],
                             '--query', 'association.associationId', '--output', 'text')
        describe = aws_command(region, 'eks', 'describe-pod-identity-association', '--cluster-name', cluster['name'],
                               '--query', 'association.roleArn', '--output', 'text')
        lines += [
            '# Create or verify the Pod Identity association for this service account.',
            f'SETUP_ASSOCIATION=$({lookup})',
            'if [ -z "$SETUP_ASSOCIATION" ] || [ "$SETUP_ASSOCIATION" = None ]; then',
            f'  SETUP_ASSOCIATION=$({create})',
            'fi',
            f'SETUP_BOUND_ROLE=$({describe} --association-id "$SETUP_ASSOCIATION")',
            f'if [ "$SETUP_BOUND_ROLE" != {shlex.quote(role["Arn"])} ]; then',
            '  echo "The Pod Identity association uses a different IAM role." >&2',
            '  exit 1',
            'fi',
        ]
    else:
        query=kubectl(cluster,'--request-timeout=10s','-n',namespace,'get','serviceaccount',sa,'-o','jsonpath={.metadata.annotations.eks\\.amazonaws\\.com/role-arn}')
        annotate=kubectl(cluster,'--request-timeout=10s','-n',namespace,'annotate','serviceaccount',sa,'eks.amazonaws.com/role-arn='+role['Arn'])
        lines += ['# Add the IRSA annotation if absent. Stop on a conflicting role.',
                  f'SETUP_BOUND_ROLE=$({query})',
                  'if [ -z "$SETUP_BOUND_ROLE" ]; then '+annotate,
                  'elif [ "$SETUP_BOUND_ROLE" != '+shlex.quote(role['Arn'])+' ]; then echo "Conflicting ServiceAccount Role; stop without overwrite." >&2; exit 1; fi']
    return script(directory,f'bind-{purpose}.sh',lines)


def nodegroup_command(directory,state):
    name=f'automq-setup-{state["name"]}-nodes'; region=state['home']['region']; role=name+'-role'
    write_private(directory/'nodegroup-trust.json',{'Version':'2012-10-17','Statement':[{'Effect':'Allow','Principal':{'Service':'ec2.amazonaws.com'},'Action':'sts:AssumeRole'}]})
    lines=[aws_command(region,'iam','create-role','--role-name',role,'--assume-role-policy-document','file://nodegroup-trust.json','--tags',json.dumps(tags(state['name'],'nodegroup')))]
    for policy in ['AmazonEKSWorkerNodePolicy','AmazonEC2ContainerRegistryPullOnly','AmazonEKS_CNI_Policy']:
        lines.append(aws_command(region,'iam','attach-role-policy','--role-name',role,'--policy-arn','arn:aws:iam::aws:policy/'+policy))
    lines.append(aws_command(region,'iam','wait','role-exists','--role-name',role))
    count=state['node_count']+1
    lines.append(aws_command(region,'eks','create-nodegroup','--cluster-name',state['eks']['name'],'--nodegroup-name',name,'--node-role',f'arn:aws:iam::{state["account"]}:role/{role}',
        '--subnets',*[s['SubnetId'] for s in state['subnets']], '--instance-types',state['instance_type'],
        '--ami-type','AL2023_ARM_64_STANDARD' if state['instance_spec']['architecture']=='arm' else 'AL2023_x86_64_STANDARD',
        '--scaling-config',f'minSize={count},maxSize={count},desiredSize={count}', '--labels',json.dumps({'automq-deployment':state['name'],'node-type':'automq'}),
        '--taints','key=dedicated,value=automq,effect=NO_SCHEDULE',
        '--tags',json.dumps({x['Key']:x['Value'] for x in tags(state['name'],'nodegroup')})))
    lines.append(aws_command(region,'eks','wait','nodegroup-active','--cluster-name',state['eks']['name'],'--nodegroup-name',name))
    return script(directory,'prepare-nodegroup.sh',lines)


def component_commands(directory,state,cluster,data,purpose,console=False, *, only_for_missing_components=False):
    """Prepare absent standard EKS components; never replace existing installations."""
    from pathlib import Path
    region=state['home']['region']; cluster_name=cluster['name']
    def names(key): return {x['metadata']['name'] for x in data.get(key,{}).get('items',[])}
    drivers=names('drivers'); deployments=names('deployments')
    lines = [update_kubeconfig(region, cluster), 'export KUBECONFIG=' + shlex.quote(kubeconfig_name(cluster))]
    components=[]
    if 'ebs.csi.aws.com' not in drivers: components.append(('ebs-csi-controller-sa','aws-ebs-csi-driver','AmazonEBSCSIDriverPolicy'))
    requirements = eks_components(state['wal'], console, **eks_component_options(state))
    if 'efs.csi.aws.com' in requirements.drivers and 'efs.csi.aws.com' not in drivers:
        components.append(('efs-csi-controller-sa', 'aws-efs-csi-driver', 'AmazonEFSCSIDriverPolicy'))
    needs_lbc = requirements.needs_load_balancer and 'aws-load-balancer-controller' not in deployments
    if only_for_missing_components and not (components or needs_lbc):
        return None
    if components or needs_lbc:
        lines.append(shlex.join(['eksctl','utils','associate-iam-oidc-provider','--cluster',cluster_name,'--region',region,'--approve']))
    for sa,addon,policy in components:
        role=f'automq-setup-{state["name"]}-{addon}'
        lines.append(shlex.join(['eksctl','create','iamserviceaccount','--cluster',cluster_name,'--region',region,'--namespace','kube-system','--name',sa,
                                '--role-name',role,'--attach-policy-arn','arn:aws:iam::aws:policy/service-role/'+policy,'--role-only','--approve']))
        lines.append(aws_command(region,'eks','create-addon','--cluster-name',cluster_name,'--addon-name',addon,'--service-account-role-arn',f'arn:aws:iam::{state["account"]}:role/{role}'))
        lines.append(aws_command(region,'eks','wait','addon-active','--cluster-name',cluster_name,'--addon-name',addon))
    if needs_lbc:
        policy_name=f'automq-setup-{state["name"]}-lbc'
        write_private(directory/'lbc-policy.json',(Path(__file__).parent/'lbc-policy-v2.10.0.json').read_text())
        lines.append('SETUP_LBC_POLICY=$('+aws_command(region,'iam','create-policy','--policy-name',policy_name,'--policy-document','file://lbc-policy.json',
            '--tags',json.dumps(tags(state['name'],'lbc')),'--query','Policy.Arn','--output','text')+')')
        lines.append(shlex.join(['eksctl','create','iamserviceaccount','--cluster',cluster_name,'--region',region,'--namespace','kube-system','--name','aws-load-balancer-controller',
            '--role-name',policy_name+'-role','--approve'])+' --attach-policy-arn "$SETUP_LBC_POLICY"')
        values={'clusterName':cluster_name,'region':region,'vpcId':state['vpc']['VpcId'],'serviceAccount':{'create':False,'name':'aws-load-balancer-controller'}}
        write_private(directory/'lbc-values.json',values)
        lines.append(shlex.join(['helm','--kubeconfig',kubeconfig_name(cluster),'--kube-context',cluster['arn'],'install','aws-load-balancer-controller','aws-load-balancer-controller',
            '--repo','https://aws.github.io/eks-charts','--version','1.10.0','--namespace','kube-system','--values','lbc-values.json','--wait','--timeout','10m']))
    return script(directory,f'prepare-{purpose}-components.sh',lines)


def _karpenter_allows(requirement, value):
    op = requirement.get('operator')
    values = requirement.get('values', [])
    if op == 'In':
        return value in values
    if op == 'NotIn':
        return value not in values
    if op in ('Exists', 'DoesNotExist'):
        return op == 'Exists'
    comparisons = {'Gt': operator.gt, 'Gte': operator.ge, 'Lt': operator.lt, 'Lte': operator.le}
    try:
        if op in comparisons and len(values) == 1:
            return comparisons[op](int(value), int(values[0]))
    except (TypeError, ValueError):
        pass
    raise SetupError(tr('The wizard could not evaluate NodePool requirement {0}. Ask the EKS administrator to verify its operator and values, then collect new results, or select a different NodePool.',
                        requirement['key']))


def _karpenter_instance_labels(entry):
    family, _, size = entry['type'].partition('.')
    labels = {
        'node.kubernetes.io/instance-type': entry['type'],
        'kubernetes.io/arch': 'arm64' if entry['architecture'] == 'arm' else 'amd64',
        'kubernetes.io/os': 'linux',
        'karpenter.k8s.aws/instance-family': family,
        'karpenter.k8s.aws/instance-size': size,
        'karpenter.k8s.aws/instance-cpu': str(entry['cpu']),
        'karpenter.k8s.aws/instance-memory': str(entry['memoryGiB'] * 1024),
    }
    category = re.match(r'([a-z]+)(\d+)', family)
    if category:
        labels['karpenter.k8s.aws/instance-category'], labels['karpenter.k8s.aws/instance-generation'] = category.groups()
    return labels


def _nodepool_requirements(template):
    requirements = list(template.get('spec', {}).get('requirements', []))
    requirements.extend({'key': key, 'operator': 'In', 'values': [value]}
                        for key, value in template.get('metadata', {}).get('labels', {}).items())
    return requirements


KARPENTER_CAPACITY_TYPE = 'karpenter.sh/capacity-type'


def karpenter_capacity_types(pool):
    rules = [rule for rule in _nodepool_requirements(pool.get('spec', {}).get('template', {}))
             if rule['key'] == KARPENTER_CAPACITY_TYPE]
    if not rules:
        return ()
    allowed = tuple(value for value in ('on-demand', 'spot', 'reserved')
                    if all(_karpenter_allows(rule, value) for rule in rules))
    if not allowed:
        raise SetupError(tr('NodePool {0} excludes all supported EC2 capacity types. Choose another NodePool or ask the EKS administrator to check its capacity type setting.',
                            pool['metadata']['name']))
    return allowed


def _check_selected_nodepool(pool, evidence, candidate_values):
    row = next((item for item in evidence.get('nodepools', {}).get('items', [])
                if item['metadata']['name'] == pool), None)
    if row is None:
        return
    template = row.get('spec', {}).get('template', {})
    for rule in _nodepool_requirements(template):
        key = rule['key']
        if key not in candidate_values:
            continue
        previous = candidate_values[key]
        try:
            remaining = {value for value in previous if _karpenter_allows(rule, value)}
        except SetupError:
            # Capacity discovery already reports unsupported NodePool rules. A
            # custom scheduling file can still be checked against known rules.
            continue
        if not remaining:
            constraint = ' '.join((rule['operator'], ', '.join(rule.get('values', [])))).strip()
            raise SetupError(tr('NodePool {0} requires {1} {2}, which excludes {3} from the scheduling file or selected capacity. Edit the file or choose a compatible NodePool and instance type.',
                                pool, key, constraint, ', '.join(sorted(previous))))
        candidate_values[key] = remaining


def karpenter_instance_types(pool, data, state, candidates):
    pool_name = pool['metadata']['name']
    template = pool.get('spec', {}).get('template', {})
    spec = template.get('spec', {})
    reference = spec.get('nodeClassRef', {}).get('name')
    nodeclass = next((row for row in data.get('nodeclasses', {}).get('items', []) if row['metadata']['name'] == reference), None)
    if nodeclass is None:
        raise SetupError(tr('The check results for NodePool {0} are missing its EC2NodeClass ({1}). Verify that it exists and the check can read it, then collect new results.',
                            pool_name, reference or tr('unknown')))
    actual = {row['id'] for row in nodeclass.get('status', {}).get('subnets', [])}
    missing = {subnet['SubnetId'] for subnet in state['subnets']} - actual
    if missing:
        raise SetupError(tr('EC2NodeClass {0} did not resolve selected Kafka subnets {1}. Select another NodePool or choose Kafka subnets covered by this EC2NodeClass.',
                            reference, ', '.join(sorted(missing))))

    requirements = _nodepool_requirements(template)
    capacity_types = karpenter_capacity_types(pool)
    zone_key = 'topology.kubernetes.io/zone'
    zones = {subnet['AvailabilityZone'] for subnet in state['subnets']}
    for requirement in requirements:
        if requirement['key'] == zone_key:
            excluded = sorted(zone for zone in zones if not _karpenter_allows(requirement, zone))
            if excluded:
                raise SetupError(tr('NodePool {0} excludes these Kafka availability zones: {1}. Choose a different NodePool or return to Kafka node subnets to change those zones.',
                                    pool_name, ', '.join(excluded)))

    matches = []
    unchecked = {rule['key'] for rule in requirements if rule.get('minValues')}
    for candidate in candidates:
        labels = _karpenter_instance_labels(candidate)
        unchecked.update(rule['key'] for rule in requirements
                         if rule['key'] not in (zone_key, KARPENTER_CAPACITY_TYPE) and rule['key'] not in labels)
        if all(_karpenter_allows(rule, labels[rule['key']]) for rule in requirements if rule['key'] in labels):
            matches.append(candidate)
    return matches, sorted(unchecked), capacity_types


def cpu_quantity(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError()
    quantity = str(value)
    capacity = float(quantity.removesuffix('m')) / (1000 if quantity.endswith('m') else 1)
    if not math.isfinite(capacity) or capacity < 0:
        raise ValueError()
    return capacity


def console_scale_zones(evidence, cluster):
    """Hints only. Console has zone affinity and no Kafka tolerations."""
    from deployment_preparation import missing_tolerations

    if not evidence or evidence.get('clusterArn') != cluster['arn']:
        return set()
    classes = {row['metadata']['name']: row.get('status', {}).get('subnets', [])
               for row in evidence.get('nodeclasses', {}).get('items', [])}
    possible = set()
    for pool in evidence.get('nodepools', {}).get('items', []):
        template = pool.get('spec', {}).get('template', {})
        spec = template.get('spec', {})
        try:
            if missing_tolerations(spec.get('taints', []), ()):
                continue
            if 'cpu' in pool['spec'].get('limits', {}):
                used = cpu_quantity(pool['status']['resources']['cpu'])
                if used >= karpenter_cpu_limit(pool):
                    continue
            reference = spec.get('nodeClassRef', {})
            if reference.get('kind', 'EC2NodeClass') != 'EC2NodeClass':
                continue
            rules = _nodepool_requirements(template)
            for subnet in classes.get(reference.get('name'), []):
                zone = subnet.get('zone')
                labels = {'topology.kubernetes.io/zone': zone, 'kubernetes.io/os': 'linux'}
                if zone and all(_karpenter_allows(rule, labels[rule['key']])
                                for rule in rules if rule['key'] in labels):
                    possible.add(zone)
        except (KeyError, TypeError, ValueError, SetupError):
            # Incomplete or unsupported pool evidence cannot establish scale-out.
            continue
    return possible


def karpenter_cpu_limit(pool):
    cpu = pool.get('spec', {}).get('limits', {}).get('cpu')
    if cpu is None:
        return math.inf
    try:
        return cpu_quantity(cpu)
    except ValueError:
        raise SetupError(tr('The CPU limit in NodePool {0} could not be read as a Kubernetes CPU quantity. Ask the EKS administrator to correct the limit and collect fresh results, or choose another NodePool.',
                            pool['metadata']['name'])) from None


class KarpenterCPUStatus(NamedTuple):
    limit: float
    used: Optional[float]
    matching: dict[str, int]
    additional_nodes: Optional[int]
    required_cpu: Optional[float]


def karpenter_cpu_status(pool, nodes, zones, instance_type, instance_cpu, count):
    """Compute an optimistic scale-out lower bound, not a scheduler reservation."""
    limit = karpenter_cpu_limit(pool)
    matching = dict.fromkeys(sorted(set(zones)), 0)
    unknown = KarpenterCPUStatus(limit, None, matching, None, None)
    if not matching or not isinstance(nodes, list):
        return unknown
    name = pool['metadata']['name']
    try:
        used = cpu_quantity(pool['status']['resources']['cpu'])
        observed = 0
        for node in nodes:
            labels = node['metadata']['labels']
            if labels.get('karpenter.sh/nodepool') != name:
                continue
            observed += cpu_quantity(node['status']['capacity']['cpu'])
            zone = labels.get('topology.kubernetes.io/zone')
            # Count even busy or not-yet-Ready matching nodes optimistically.
            if zone in matching and labels.get('node.kubernetes.io/instance-type') == instance_type:
                matching[zone] += 1
        # Pool resource status includes provisioning NodeClaims, not just
        # registered Nodes. A mismatch means the snapshot is changing/partial.
        if not math.isclose(used, observed, rel_tol=0, abs_tol=0.001):
            return KarpenterCPUStatus(limit, used, matching, None, None)
    except (KeyError, AttributeError, TypeError, ValueError):
        return unknown
    per_zone, remainder = divmod(count, len(matching))
    additional = (sum(max(0, per_zone - available) for available in matching.values())
                  + max(0, remainder - sum(available > per_zone for available in matching.values())))
    return KarpenterCPUStatus(limit, used, matching, additional, additional * instance_cpu)


def karpenter_cpu_capacity_message(pool, status, instance_type):
    name = pool['metadata']['name']
    if math.isinf(status.limit):
        return tr('NodePool {0} has no configured CPU limit. Actual free resources and scale-out capacity are not guaranteed.', name)
    if status.required_cpu is None:
        return tr('The current CPU usage of NodePool {0} could not be verified against the node inventory. Collect fresh EKS results or ask the administrator to check spec.limits.cpu and status.resources.cpu.', name)
    zones = ', '.join(f'{zone}: {count}' for zone, count in status.matching.items())
    summary = tr('NodePool {0}: CPU limit {1} vCPU, allocated {2} vCPU; matching {3} nodes by availability zone ({4}). At least {5} additional nodes ({6} vCPU) are needed.',
                 name, f'{status.limit:g}', f'{status.used:g}', instance_type, zones,
                 status.additional_nodes, f'{status.required_cpu:g}')
    return summary


def check_karpenter_cpu_capacity(pool, status, instance_type, *, recovery=()):
    summary = karpenter_cpu_capacity_message(pool, status, instance_type)
    if (math.isfinite(status.limit) and status.required_cpu is not None and status.required_cpu > 0
            and status.used + status.required_cpu > status.limit):
        minimum = status.used + status.required_cpu
        raise SetupError(
            summary + ' ' + tr('The current NodePool CPU limit cannot accommodate those additional nodes.'),
            recovery=(tr('Choose another NodePool or availability-zone layout, free existing capacity, or ask the EKS administrator to raise the CPU limit to at least {0} vCPU for the current allocation. Collect fresh results before retrying.', f'{minimum:g}'),
                      *recovery),
            diagnostic_code='karpenter-cpu-capacity',
        )
    if status.required_cpu is not None and math.isfinite(status.limit):
        summary += ' ' + tr('This is a minimum estimate; existing nodes may already be busy. CPU headroom does not guarantee scheduling or EC2 capacity.')
    return summary
