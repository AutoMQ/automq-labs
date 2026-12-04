"""Portable EKS Console Helm bundle with persistent storage and secret credentials."""
from decimal import Decimal, DecimalException, ROUND_CEILING
import json
import os
import re
from pathlib import Path
import shutil
import shlex
import tempfile
from core import TEMPLATES, SetupError, aws_command, write_private, tags
from resources import script
from eks import kubectl, kubeconfig_name, update_kubeconfig
from i18n import tr
from templates.console_efs import PLAN, PV, SCRIPT, SQLITE_JOURNAL


def efs_volume_name(namespace, deployment):
    import hashlib

    digest = hashlib.sha256(f'{namespace}/{deployment}'.encode()).hexdigest()[:12]
    return f'automq-console-efs-{digest}'


def console_resource_requests():
    import yaml

    values = TEMPLATES / 'automq-byoc-console-chart' / 'values.yaml'
    return yaml.safe_load(values.read_text())['resources']['requests']


def console_capacity_guidance(cluster):
    requests = console_resource_requests()
    return tr('Run kubectl describe nodes on {0}. In any selected availability zone, find a Ready node that accepts new Pods and has at least {1} CPU, {2} memory and one Pod slot left. Subtract Allocated resources Requests from Allocatable. Use the actual requests if you override the Helm defaults.',
              cluster, requests['cpu'], requests['memory'])


def _quantity(value, units=1):
    value = str(value)
    suffix = re.search(r'[a-zA-Z]+$', value)
    if not suffix:
        return Decimal(value) * units
    symbol = suffix[0]
    binary = ('Ki', 'Mi', 'Gi', 'Ti', 'Pi', 'Ei')
    if symbol in binary:
        scale = 1024 ** (binary.index(symbol) + 1)
    else:
        exponent = {'n': -9, 'u': -6, 'm': -3, 'k': 3, 'K': 3,
                    'M': 6, 'G': 9, 'T': 12, 'P': 15, 'E': 18}[symbol]
        scale = Decimal(10) ** exponent
    return Decimal(value[:suffix.start()]) * scale * units


def _list_items(raw):
    rows = json.loads(raw)['items']
    if not isinstance(rows, list):
        raise ValueError('Expected a Kubernetes list.')
    return rows


def _pod_request(pod, resource, units):
    spec = pod['spec']
    status = pod.get('status', {})

    def container_request(container, observed):
        return max(_quantity(row.get(resource, 0), units) for row in (
            container.get('resources', {}).get('requests', {}),
            observed.get('allocatedResources', {}),
            observed.get('resources', {}).get('requests', {}),
        ))

    current = {row['name']: row for row in status.get('containerStatuses', [])}
    current_init = {row['name']: row for row in status.get('initContainerStatuses', [])}
    started_sidecars = init_peak = 0
    for container in spec.get('initContainers', []):
        requested = container_request(container, current_init.get(container['name'], {}))
        init_peak = max(init_peak, started_sidecars + requested)
        if container.get('restartPolicy') == 'Always':
            started_sidecars += requested
    running = started_sidecars + sum(container_request(container, current.get(container['name'], {}))
                                     for container in spec['containers'])
    requests = spec.get('resources', {}).get('requests', {})
    requested = max(running, init_peak)
    if resource in requests:
        requested = max(_quantity(row.get(resource, 0), units) for row in (
            requests, status.get('allocatedResources', {}), status.get('resources', {}).get('requests', {}),
        ))
    overhead = _quantity(spec.get('overhead', {}).get(resource, 0), units)
    return (requested + overhead).to_integral_value(rounding=ROUND_CEILING)


def check_console_capacity(region, cluster, subnets):
    from deployment_preparation import (CHECK_PROCESS_TIMEOUT, KUBECTL_CHECK_TIMEOUT, PreparationError,
                                        missing_tolerations, ready_schedulable_node, run, verify_eks_api)

    zones = sorted({subnet['AvailabilityZone'] for subnet in subnets})
    requests = console_resource_requests()
    recovery = tr('Choose a subnet in an availability zone with enough capacity, or ask the EKS administrator to free resources or add a node and retry.')
    try:
        with tempfile.TemporaryDirectory(prefix='automq-console-nodes-') as temp:
            config = Path(temp) / 'kubeconfig'
            env = verify_eks_api(region, cluster, kubeconfig_path=config)
            command = ['kubectl', '--kubeconfig', str(config), '--context', cluster['arn'], KUBECTL_CHECK_TIMEOUT]
            selector = 'topology.kubernetes.io/zone in (' + ','.join(zones) + ')'
            raw = run([*command, 'get', 'nodes', '-l', selector, '-o', 'json'],
                      timeout=CHECK_PROCESS_TIMEOUT, env=env)
            candidates = {
                node['metadata']['name']: node['status']['allocatable']
                for node in _list_items(raw)
                if node['metadata'].get('labels', {}).get('topology.kubernetes.io/zone') in zones
                and ready_schedulable_node(node) and not missing_tolerations(node.get('spec', {}).get('taints', []), ())
            }
            if not candidates:
                raise SetupError(tr('No Ready node in the selected availability zones can accept a Console Pod ({0}).', ', '.join(zones)),
                                 recovery=(recovery,))
            raw = run([*command, 'get', 'pods', '--all-namespaces', '-o', 'json'],
                      timeout=CHECK_PROCESS_TIMEOUT, env=env)
        remaining = {name: [_quantity(row['cpu'], 1000), _quantity(row['memory']), _quantity(row['pods'])]
                     for name, row in candidates.items()}
        for pod in _list_items(raw):
            node = pod['spec'].get('nodeName')
            if node in remaining and pod.get('status', {}).get('phase') not in ('Succeeded', 'Failed'):
                remaining[node][0] -= _pod_request(pod, 'cpu', 1000)
                remaining[node][1] -= _pod_request(pod, 'memory', 1)
                remaining[node][2] -= 1
        cpu, memory = _quantity(requests['cpu'], 1000), _quantity(requests['memory'])
        if any(free_cpu >= cpu and free_memory >= memory and slots >= 1
               for free_cpu, free_memory, slots in remaining.values()):
            return
    except PreparationError:
        raise SetupError(tr('Could not read nodes and Pods in EKS cluster {0} to verify Console capacity.', cluster['name']),
                         recovery=(tr('Check that kubectl can reach this EKS cluster and the Kubernetes identity can list nodes and Pods across all namespaces. Then retry the selection.'),)) from None
    except (AttributeError, DecimalException, KeyError, TypeError, ValueError):
        raise SetupError(tr('EKS cluster {0} did not return usable node and Pod resource data.', cluster['name']),
                         recovery=(tr('Retry after the EKS administrator checks the node and Pod resource data.'),)) from None
    raise SetupError(tr('No node in the selected availability zones ({0}) has {1} CPU, {2} memory and a Pod slot left for Console.',
                        ', '.join(zones), requests['cpu'], requests['memory']), recovery=(recovery,))


def check_efs_driver(region, cluster):
    from deployment_preparation import (CHECK_PROCESS_TIMEOUT, KUBECTL_CHECK_TIMEOUT, PreparationError,
                                        run, verify_eks_api)

    try:
        with tempfile.TemporaryDirectory(prefix='automq-console-efs-') as temp:
            config = Path(temp) / 'kubeconfig'
            env = verify_eks_api(region, cluster, kubeconfig_path=config)
            run(['kubectl', '--kubeconfig', str(config), '--context', cluster['arn'], KUBECTL_CHECK_TIMEOUT,
                 'get', 'csidriver', 'efs.csi.aws.com', '-o', 'name'], timeout=CHECK_PROCESS_TIMEOUT, env=env)
    except PreparationError:
        raise SetupError(tr('Could not verify the EFS CSI driver in EKS cluster {0}.', cluster['name']),
                         recovery=(tr('Check access to the EKS API and permission to read CSIDriver resources. Install the AWS EFS CSI driver if it is missing, then retry.'),)) from None


def generate_eks_console(directory,state):
    cluster=state['console_eks']; name='automq-console'; storage=f'automq-setup-{state["name"]}-console-gp3'
    namespace = state.get('console_namespace', name)
    chart=directory/'console-chart'
    if chart.exists(): shutil.rmtree(chart)
    shutil.copytree(TEMPLATES/'automq-byoc-console-chart',chart)
    for root,dirs,files in os.walk(chart):
        os.chmod(root,0o700)
        for file in files: os.chmod(os.path.join(root,file),0o600)
    secret={'apiVersion':'v1','kind':'Secret','metadata':{'name':name+'-config','namespace':namespace},'type':'Opaque',
            'stringData':{'config':state['home']['config'],'password':state['console_password'],**state['api_credentials']}}
    write_private(directory/'console-secret.json',secret)
    params={'type':'gp3','encrypted':'true'}
    for i,tag in enumerate(tags(state['name'],'console-data'),1): params[f'tagSpecification_{i}']=tag['Key']+'='+tag['Value']
    sc={'apiVersion':'storage.k8s.io/v1','kind':'StorageClass','metadata':{'name':storage,'labels':{'app.kubernetes.io/part-of':'automq','app.kubernetes.io/managed-by':'automq-setup'}},
        'provisioner':'ebs.csi.aws.com','parameters':params,'reclaimPolicy':'Retain','volumeBindingMode':'WaitForFirstConsumer','allowVolumeExpansion':True}
    efs = state.get('console_efs')
    if efs:
        (directory/'console-storageclass.json').unlink(missing_ok=True)
        write_private(directory/PLAN, efs)
        write_private(directory/SCRIPT, (TEMPLATES/'console_efs.py').read_text())
    else:
        for filename in (PLAN, SCRIPT):
            (directory / filename).unlink(missing_ok=True)
        write_private(directory/'console-storageclass.json',sc)
    repository,tag=state['home']['image'].rsplit(':',1)
    values={'fullnameOverride':name,'automqByocConsole':{'config':{'existingSecret':name+'-config'}},'cloudProvider':'aws',
        'aws':{'account':state['account'],'network':{'vpcId':state['vpc']['VpcId'],'subnetIds':[x['SubnetId'] for x in state.get('console_eks_subnets',state.get('subnets',[state['subnet']]))]}},
        'nodeAffinities':[{'key':'topology.kubernetes.io/zone','values':sorted({x['AvailabilityZone'] for x in state.get('console_eks_subnets',state.get('subnets',[state['subnet']]))})}],
        'image':{'repository':repository,'tag':tag},'serviceAccount':{'name':name},
        'persistence':{'storageClass':storage,'accessModes':['ReadWriteOnce'],'size':'20Gi'},
        'service':{'type':'ClusterIP','ports':{'web':80}},'ingress':{'enabled':False}}
    if efs:
        values['persistence'].update(storageClass='', accessModes=['ReadWriteMany'],
                                     volumeName=efs_volume_name(namespace, state['name']))
        values['dataSourceUrl'] = 'jdbc:sqlite:/data/.cmp/data/sqlite.db?' + SQLITE_JOURNAL
    access = state.get('console_web_access', {})
    if access.get('mode') == 'ingress':
        values['ingress'] = {
            'enabled': True,
            'host': access['host'],
            'alb': {'scheme': 'internal', 'protocol': 'HTTPS', 'certificateArn': access['certificate'],
                    'subnetIds': access['subnets'], 'inboundCidrs': access['sources']},
        }
    write_private(directory/'console-values.json',values)
    eks_install_entry(directory, state['home']['region'], cluster, namespace=namespace,
                      efs_volume=values['persistence'].get('volumeName'))
    access_entry(directory, state['home']['region'], cluster, namespace)
    instructions = tr('''# Install AutoMQ Console on EKS

1. Once deployment permissions and identity bindings are ready, use a machine with AWS CLI, kubectl and Helm that can reach `{0}`.
2. On that machine, run `bash install-console-eks.sh` from the output directory to deploy Console to EKS. Check that the PVC is Bound, the Console Pod is Ready, and the volume is mounted at `/data`.
3. Run `bash access-console.sh` and keep it running. Open http://127.0.0.1:8080 on the same machine and complete Console initialization.
4. In AutoMQ Cloud, verify that the environment is ACTIVE and that its UsageBased subscription or trial is available before submitting the Kafka creation request.

Installation stops if a Kubernetes object from a previous installation uses the same name. The bundle pins the Helm chart and the Console image separately.

Keep this bundle private. Save the kubeconfig and console-eks.uid for cleanup.
''', cluster['name'])
    if efs:
        instructions += '\n' + tr('The installer requires the EFS CSI driver. Allow TCP 2049 from eligible EKS nodes to the EFS mount targets. The single Console Pod uses the same EFS Access Point when rescheduled. Keep the EFS preparation receipt for recovery. Before replacing a Pod on an unreachable node, make sure the old Pod has stopped.') + '\n'
    else:
        instructions += '\n' + tr('The EBS StorageClass uses the Retain reclaim policy. To recover Console, stop the workload and rebind the retained PV to its original PVC. Keep the original volume and separate backups.') + '\n'
    if efs:
        instructions += tr('Reuse the EFS file system and Access Point IDs from console-efs-result.json when recovering Console. Stop the original Console first.') + '\n'
    instructions += '\n' + tr('If port 8080 is in use, run bash access-console.sh 18081 and open http://127.0.0.1:18081.') + '\n'
    if access.get('mode') == 'ingress':
        instructions += '\n' + tr('Point {0} at the internal ALB reported by the command below. Use a machine connected to the VPC to open the HTTPS address.', access['host']) + '\n\n'
        instructions += '```bash\n' + kubectl(cluster, '-n', namespace, 'get', 'ingress', name) + '\n```\n'
    write_private(directory/'CONSOLE-INSTALL.md', instructions)


def access_entry(directory, region, cluster, namespace):
    return script(directory, 'access-console.sh', [
        'SETUP_CONSOLE_PORT="${1:-8080}"',
        verify_target(region, cluster),
        update_kubeconfig(region, cluster),
        kubectl(cluster, '-n', namespace, 'port-forward', 'service/automq-console-web-loadbalancer') +
        ' "${SETUP_CONSOLE_PORT}:80" --address 127.0.0.1',
    ])


def rebuild_console_namespace(directory, review):
    """Rewrite namespace-dependent artifacts in a staged copy of a new EKS deployment."""
    namespace = review.get('consoleNamespace', 'automq-console')
    if review.get('consoleMode') != 'new' or review.get('consoleDeploy') != 'K8S':
        raise ValueError('A dedicated Console namespace requires a new EKS Console deployment.')
    arn = review['consoleEksArn']
    cluster = {'name': arn.rsplit('/', 1)[-1], 'arn': arn}
    secret_path, values_path = directory / 'console-secret.json', directory / 'console-values.json'
    secret, values = (json.loads(path.read_text()) for path in (secret_path, values_path))
    previous = secret['metadata']['namespace']
    secret['metadata']['namespace'] = namespace
    values['serviceAccount']['name'] = 'automq-console'
    efs_volume = None
    if review.get('consoleStorage'):
        efs_volume = values['persistence']['volumeName'] = efs_volume_name(namespace, review['name'])
    eks_install_entry(directory, review['region'], cluster, namespace=namespace, efs_volume=efs_volume)
    access_entry(directory, review['region'], cluster, namespace)
    write_private(secret_path, secret)
    write_private(values_path, values)
    guide = directory / 'CONSOLE-INSTALL.md'
    if guide.is_file():
        def ingress_command(ns):
            return kubectl(cluster, '-n', ns, 'get', 'ingress', 'automq-console')
        write_private(guide, guide.read_text().replace(ingress_command(previous), ingress_command(namespace)))


def verify_target(region, cluster):
    describe = aws_command(region, 'eks', 'describe-cluster', '--name', cluster['name'],
                           '--query', 'cluster.arn', '--output', 'text')
    return ('actual_arn=$(' + describe + ') || { status=$?; echo "Could not read the reviewed EKS cluster. Check the AWS CLI identity, Region and eks:DescribeCluster permission before retrying." >&2; exit "$status"; }\n' +
            '[ "$actual_arn" = ' + shlex.quote(cluster['arn']) +
            ' ] || { echo "The current AWS profile points to another EKS cluster. Use the identity and Region for the reviewed cluster. No Kubernetes changes were started." >&2; exit 1; }')


def submission_port_forward(region, arn, namespace='automq-console'):
    cluster = {'arn': arn, 'name': arn.rsplit('/', 1)[-1]}
    forward = kubectl(cluster, '-n', namespace, 'port-forward',
                      'service/automq-console-web-loadbalancer', ':80', '--address', '127.0.0.1')
    # Use a private kubeconfig and wait for this specific kubectl to report its assigned port.
    return '\n'.join([
        verify_target(region, cluster),
        'tunnel_dir=$(mktemp -d)',
        'tunnel_pid=',
        'close_tunnel() {',
        '  if [[ -n "$tunnel_pid" ]]; then kill "$tunnel_pid" 2>/dev/null || true; wait "$tunnel_pid" 2>/dev/null || true; fi',
        '  rm -rf -- "$tunnel_dir"',
        '}',
        'trap close_tunnel EXIT',
        'trap "exit 130" INT',
        'trap "exit 143" TERM',
        '(cd -- "$tunnel_dir" && ' + update_kubeconfig(region, cluster) + ')',
        '(cd -- "$tunnel_dir" && exec ' + forward + ') > "$tunnel_dir/forward.log" 2>&1 &',
        'tunnel_pid=$!',
        'for ((i=0; i<150; i++)); do',
        '  kill -0 "$tunnel_pid" 2>/dev/null || break',
        "  SETUP_FORWARD_PORT=$(sed -nE 's/^Forwarding from 127[.]0[.]0[.]1:([0-9]+) ->.*/\\1/p' \"$tunnel_dir/forward.log\" | head -1)",
        '  if [[ -n "$SETUP_FORWARD_PORT" ]]; then break; fi',
        '  sleep 0.2',
        'done',
        'if ! kill -0 "$tunnel_pid" 2>/dev/null || [[ -z "${SETUP_FORWARD_PORT:-}" ]]; then',
        '  echo "Could not open the EKS connection to Console. No creation request was sent from this run." >&2',
        '  if grep -qi "address already in use" "$tunnel_dir/forward.log"; then',
        '    echo "kubectl reported address already in use. Close the conflicting port forward and try again." >&2',
        '  elif grep -qiE "forbidden|unauthorized" "$tunnel_dir/forward.log"; then',
        '    echo ' + shlex.quote(f'Kubernetes rejected port forwarding. Ask the EKS administrator to verify permission to create pods/portforward in {namespace}.') + ' >&2',
        '  else',
        '    echo "Verify that the Kubernetes API is reachable, the automq-console service exists and it has a ready Pod. Retry from this machine when port forwarding reports a bound address." >&2',
        '  fi',
        '  exit 1',
        'fi',
        '',
    ])


def eks_install_entry(directory, region, cluster, filename='install-console-eks.sh', *, namespace='automq-console',
                      efs_volume=None):
    name = 'automq-console'
    if not isinstance(namespace, str) or not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', namespace):
        raise ValueError('Invalid Console namespace in the deployment record.')
    helm=shlex.join(['helm','--kubeconfig',kubeconfig_name(cluster),'--kube-context',cluster['arn']])
    configure = update_kubeconfig(region, cluster)
    def checked(command, message):
        return command + ' || { status=$?; printf "%s\\n" ' + shlex.quote(message) + ' >&2; exit "$status"; }'
    # Record UIDs so the installer can continue after a later permission failure.
    # Matching names alone could belong to a different installation.
    ensure_manifest = '\n'.join([
        'ensure_manifest() {',
        '  local manifest="$1" receipt="$1.uid" actual error status',
        '  if [ -s "$receipt" ]; then',
        '    actual=$(' + kubectl(cluster, 'get') + ' -f "$manifest" -o jsonpath={.metadata.uid}) || { status=$?; echo "The wizard could not verify the saved Kubernetes resource $manifest. Ask the EKS administrator to check access to that resource and whether it still exists." >&2; return "$status"; }',
        '    [ "$actual" = "$(cat "$receipt")" ] || { echo "Resource changed: $manifest. Check its owner and UID against the original receipt with the EKS administrator before proceeding." >&2; return 1; }',
        '  else',
        '    if error=$(' + kubectl(cluster, 'create') + ' -f "$manifest" -o jsonpath={.metadata.uid} 2>&1 > "$receipt.tmp"); then',
        '      [ -s "$receipt.tmp" ] || { echo "Kubernetes did not return a UID for $manifest. Verify the resource in the reviewed EKS cluster before retrying." >&2; return 1; }',
        '      mv "$receipt.tmp" "$receipt"',
        '    else',
        '      status=$?',
        '      if grep -qiE "forbidden|unauthorized" <<< "$error"; then',
        '        echo "Kubernetes returned forbidden or unauthorized while creating $manifest. Ask the EKS administrator to check the current identity’s permission to create this resource." >&2',
        '      else',
        '        echo "Kubernetes did not confirm creation of $manifest. A resource may already exist. Check it in the reviewed EKS cluster with its administrator before retrying." >&2',
        '      fi',
        '      return "$status"',
        '    fi',
        '  fi',
        '}',
    ])
    driver = 'efs.csi.aws.com' if efs_volume else 'ebs.csi.aws.com'
    volume_commands = [f'ensure_manifest {PV if efs_volume else "console-storageclass.json"}']
    if efs_volume:
        volume_commands.insert(0, shlex.join(['python3', SCRIPT, PLAN, '--namespace', namespace,
                                               '--volume-name', efs_volume]))
    helm_install = helm + f' install automq-console ./console-chart --namespace {namespace} --values console-values.json'
    uid = kubectl(cluster, '-n', namespace, 'get', 'statefulset', name, '-o', 'jsonpath={.metadata.uid}')
    if efs_volume:
        # The first mount can time out even though Helm created the StatefulSet.
        # A retry may wait on the same recorded workload without installing a second one.
        install = '\n'.join([
            'if [ -s console-eks.pending.uid ]; then',
            '  actual_uid=$(' + uid + ')',
            '  [ "$actual_uid" = "$(cat console-eks.pending.uid)" ] || { echo "The Console StatefulSet changed. Verify its identity before retrying." >&2; exit 1; }',
            'else',
            '  ' + checked(helm_install, 'Helm could not install the reviewed Console release. Inspect its release and Pods before retrying.'),
            '  ' + uid + ' > console-eks.pending.uid.tmp',
            '  test -s console-eks.pending.uid.tmp',
            '  mv console-eks.pending.uid.tmp console-eks.pending.uid',
            'fi',
        ])
    else:
        install = checked(helm_install + ' --wait --timeout 10m',
                          'Helm did not confirm that Console is ready. Inspect the automq-console release, Pods and PVC in the reviewed EKS cluster before retrying. Keep the existing release and installation records for the EKS administrator.')
    lines=[verify_target(region, cluster),
        checked(configure, 'Could not write the kubeconfig for the reviewed cluster. Confirm the AWS CLI can read the cluster and this directory is writable.'),
        checked(kubectl(cluster, 'get', 'csidriver', driver),
                f'Could not verify the storage CSI driver. Ask the EKS administrator to check that {driver} is installed and readable before retrying.'),
        checked(kubectl(cluster, '-n', namespace, 'get', 'serviceaccount', name),
                f'Could not verify the automq-console service account. Complete the original deployment preparation and confirm the service account exists in {namespace} before retrying.'),
        checked(helm+f' template automq-console ./console-chart --namespace {namespace} --values console-values.json > console-rendered.yaml',
                'Helm could not render the installation chart. Restore console-chart and console-values.json from the reviewed deployment bundle, then retry.'),
        ensure_manifest, *volume_commands, 'ensure_manifest console-secret.json',
        install,
        checked(kubectl(cluster, '-n', namespace, 'rollout', 'status', 'statefulset/'+name, '--timeout=600s'),
                'The Console StatefulSet rollout did not finish. Ask the EKS administrator to check the Pod events and PVC status. Continue once the Pod is Ready and the PVC is Bound.'),
        kubectl(cluster,'-n',namespace,'get','pvc,pods,service'),
        uid + ' > console-eks.uid.tmp',
        *(['cmp -s console-eks.pending.uid console-eks.uid.tmp || { echo "Console changed during rollout. Verify the StatefulSet before continuing." >&2; exit 1; }'] if efs_volume else []),
        'test -s console-eks.uid.tmp || { echo "The Console installation UID was not saved. Check the StatefulSet in the reviewed EKS cluster and keep the deployment directory for recovery." >&2; exit 1; }',
        'mv console-eks.uid.tmp console-eks.uid']
    return script(directory, filename, lines)
