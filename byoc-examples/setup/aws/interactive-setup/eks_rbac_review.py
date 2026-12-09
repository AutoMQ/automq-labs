"""Report Kubernetes authorization separately from the deployment's AWS IAM policies."""

from i18n import tr


FILENAME = 'EKS-RBAC.md'


def markdown_table(headings, rows):
    return [
        '| ' + ' | '.join(headings) + ' |',
        '| ' + ' | '.join(['---'] * len(headings)) + ' |',
        *('| ' + ' | '.join(row) + ' |' for row in rows),
        '',
    ]


def namespace_scope(namespace):
    return tr('Namespace {0}', f'`{namespace}`')


def render_software_rbac(plan):
    namespace = namespace_scope(plan['namespace'])
    cluster = tr('Cluster scope')
    rows = [
        (cluster, '`namespaces`', 'get, create', tr('Verify the target namespace and create it if missing')),
        (cluster, '`storageclasses.storage.k8s.io`', 'get', tr('Check the EBS StorageClass for KRaft metadata')),
        (namespace, '`jobs.batch`', 'get, create, delete', tr('Run the Kafka produce and consume check and remove its verification Job')),
        (namespace, '`pods/log`', 'get', tr('Read the logs of the Kafka verification Job')),
        (namespace, '`persistentvolumeclaims`', 'get, delete', tr('Preview and remove Kafka-owned storage claims')),
        (namespace, '`pods`', 'list', tr('Find the verification Pod and check for Pods using Kafka storage before uninstall')),
    ]
    if 'createRole' in plan and plan['identity'] == 'pod':
        rows.append((namespace_scope('kube-system'), '`daemonsets.apps`', 'get',
                     tr('Verify the EKS Pod Identity Agent before deploying Kafka')))
    if not plan['createServiceAccount']:
        rows.append((namespace, '`serviceaccounts`', 'get', tr('Verify the Kafka service account and its binding')))
    if plan['protocol'] != 'PLAINTEXT':
        rows.append((namespace, '`secrets`', 'get', tr('Verify the provided Kafka TLS and authentication Secrets')))
    if plan.get('generateTestSecurity'):
        rows.append((namespace, '`secrets`', 'create', tr('Create the dedicated Kafka test client Secret after Helm generates test credentials')))
    if plan['access'] == 'nlb':
        rows.append((namespace, '`services`', 'get, create, delete', tr('Manage the reviewed Kafka Network Load Balancer Service')))
    if plan['wal'] == 'efs':
        rows.extend((
            (cluster, '`csidrivers.storage.k8s.io`', 'get', tr('Verify the EFS CSI driver before deploying Kafka')),
            (namespace, '`persistentvolumeclaims`', 'create', tr('Prepare the EFS WAL claim')),
            (cluster, '`persistentvolumes`', 'get, create, delete', tr('Prepare and remove the reviewed EFS WAL volume')),
        ))
    if plan['wal'] == 'fsx':
        rows.append((cluster, '`persistentvolumes`', 'get', tr('Verify the volume bound to the existing ONTAP claim')))
    if plan.get('eksScheduling'):
        rows.append((cluster, '`nodes`', 'list', tr('Recheck Kafka placement in the selected managed node group')))
    else:
        rows.extend((
            (cluster, '`nodepools.karpenter.sh`', 'get', tr('Optional read-only check of current Karpenter CPU capacity before Helm installation')),
            (cluster, '`nodes`', 'list', tr('Optional read-only inventory of matching Karpenter nodes')),
        ))
    if plan.get('createMetadataClass'):
        rows.extend((
            (cluster, '`csidrivers.storage.k8s.io`', 'get', tr('Verify the EBS CSI driver before preparing Kafka storage')),
            (cluster, '`storageclasses.storage.k8s.io`', 'create, delete', tr('Create and remove the dedicated Kafka storage class')),
            (cluster, '`persistentvolumes`, `persistentvolumeclaims`', 'list',
             tr('Verify that no volume or claim still uses the dedicated storage class before uninstall')),
        ))

    lines = [
        '# ' + tr('EKS Kubernetes RBAC'), '',
        tr('Kafka EKS cluster: {0}', f'`{plan["cluster"]["arn"]}`'), '',
        '## ' + tr('Deployment operator'), '',
        tr('The wizard uses the deployment operator’s Kubernetes identity for these checks and changes.'),
        '',
        *markdown_table([tr('Scope'), tr('Resources'), tr('Verbs'), tr('Purpose')], [
            (scope, resources, f'`{verbs}`', purpose) for scope, resources, verbs, purpose in rows
        ]),
        tr('Planning also reads nodes and CSI drivers at cluster scope and component DaemonSets and Deployments in kube-system. These reads can be delegated.'),
        '',
        tr('Listing existing storage classes during planning uses optional cluster-scope list access to storageclasses.storage.k8s.io. With get access, you can enter a class name for the wizard to verify.'),
        '',
        tr('Helm also manages release Secrets and the resources rendered by the selected Chart. Review its namespaced objects, Role and RoleBinding, and its cluster-scoped ClusterRole and ClusterRoleBinding before installing or uninstalling.'),
        '',
        '## ' + tr('Kafka Pod permissions'), '',
        *kafka_rbac_lines(plan['namespace'], plan['serviceAccount'], plan['wal'], direct=True),
    ]
    if plan['wal'] == 'fsx':
        lines += ['', tr('Listing claims during planning is optional and only needs PVC list access in the Kafka namespace.')]
    return '\n'.join(lines)


def render_eks_rbac(plan, review, request):
    kafka = plan.get('accessCluster')
    console = review.get('consoleEksArn') if (review.get('consoleMode') == 'new'
                                             and review.get('consoleDeploy') == 'K8S') else None
    if not (kafka or console):
        return None

    spec = request.get('spec', {})
    console_namespace = review.get('consoleNamespace') or 'automq-console'
    kafka_namespace = spec.get('kubernetesNamespace')
    kafka_account = spec.get('kubernetesServiceAccount')
    cluster_scope = tr('Cluster scope')
    lines = [
        '# ' + tr('EKS Kubernetes RBAC'), '',
        tr('Review the Kubernetes permissions separately from AWS IAM. Pod Identity and IRSA let workloads use AWS IAM roles. Kubernetes access is controlled by Kubernetes RBAC and EKS access policies.'), '',
        '## ' + tr('Deployment operator'), '',
        tr('These checks and installation steps use the Kubernetes identity of the person or automation running the wizard.'), '',
    ]
    if kafka:
        lines += [tr('Kafka EKS cluster: {0}', f"`{kafka['arn']}`"), '']
    if console:
        lines += [tr('Console EKS cluster and namespace: {0} · {1}', f'`{console}`', f'`{console_namespace}`'), '']
    operator = [
        (cluster_scope, '`nodes`, `csidrivers.storage.k8s.io`', 'list', tr('Check nodes and storage drivers')),
        (namespace_scope('kube-system'), '`daemonsets.apps`, `deployments.apps`', 'list',
         tr('Check installed Kubernetes components')),
    ]
    if kafka and (review.get('configurationSummary') or {}).get('nodePool'):
        operator.append((cluster_scope, '`nodepools.karpenter.sh`, `ec2nodeclasses.karpenter.k8s.aws`',
                         'list', tr('Check the selected Karpenter NodePool')))
    if review.get('consoleMode') == 'new':
        operator.append((tr('All namespaces'), '`pods`', 'list', tr('Check free node capacity for Console')))
    bindings = [role['binding'] for role in plan.get('roles', []) if role.get('binding')]
    if bindings:
        operator.append((cluster_scope, '`namespaces`', 'get, create',
                         tr('Verify the target namespace and create it if missing')))
    for binding in bindings:
        scope = namespace_scope(binding['namespace'])
        service_account = f"`serviceaccounts` · `{binding['serviceAccount']}`"
        operator.append((scope, service_account, 'get, create',
                         tr('Verify the ServiceAccount on {0} and create it if missing', f"`{binding['cluster']['name']}`")))
        if binding['method'] == 'irsa':
            operator.append((scope, service_account, 'patch', tr('Add the IAM role annotation for IRSA if missing')))
    if kafka and kafka_namespace:
        scope = namespace_scope(kafka_namespace)
        probe = tr('Verify the private Kafka listener from EKS when a Kubernetes connection is available')
        operator.extend([
            (scope, '`statefulsets.apps`, `pods/log`', 'get', probe),
            (scope, '`jobs.batch`', 'get, create, delete', tr('Create, check and remove the temporary Kafka verification Job')),
            (scope, '`pods`', 'list', probe),
        ])
    if console:
        console_scope = namespace_scope(console_namespace)
        storage = '`persistentvolumes`' if review.get('consoleStorage') else '`storageclasses.storage.k8s.io`'
        operator.extend([
            (cluster_scope, '`csidrivers.storage.k8s.io`', 'get', tr('Check the CSI driver selected for Console storage')),
            (cluster_scope, storage, 'get, create', tr('Prepare Console storage and verify its identity on retries')),
            (console_scope, '`secrets`, `statefulsets.apps`, `services`', 'create',
             tr('Create Console installation resources')),
            (console_scope, '`statefulsets.apps`', 'get, list, watch', tr('Wait for the Console StatefulSet rollout')),
            (console_scope, '`persistentvolumeclaims`, `pods`, `services`', 'list', tr('Inspect Console installation status')),
            (console_scope, '`services`, `pods`', 'get', tr('Find the Console Pod for port forwarding')),
            (console_scope, '`pods/portforward`', 'create', tr('Access Console through a local port forward')),
        ])
        if (review.get('consoleAccess') or {}).get('mode') == 'ingress':
            operator.append((console_scope, '`ingresses.networking.k8s.io`', 'create',
                             tr('Create the selected Console Ingress')))
    lines += markdown_table([tr('Scope'), tr('Resources'), tr('Verbs'), tr('Purpose')], [
        (scope, resources, f'`{verbs}`', purpose) for scope, resources, verbs, purpose in operator
    ])
    if console:
        lines += [tr('Review the rendered Console Helm resources for the complete install and uninstall permissions.'), '']

    if not kafka:
        return '\n'.join(lines)
    lines += [
        '## ' + tr('Console access to the Kafka cluster'), '',
        '- ' + tr('IAM principal: {0}', f"`{review['consoleRole']}`"),
        '- ' + tr('EKS access policy: {0}', f"`{kafka['policyArn']}`"),
        '- ' + tr('EKS access scope: {0}', f"`{kafka['accessScope']}`"), '',
        tr('The planned EKS Access Entry grants administration across the Kafka cluster, including namespaced and cluster resources. The access policy allows all API groups, resources and verbs, plus all non-resource URLs.'), '',
        f'[{tr("Amazon EKS access policy permissions")}](https://docs.aws.amazon.com/eks/latest/userguide/access-policy-permissions.html#AmazonEKSClusterAdminPolicy)', '',
        '## ' + tr('Kafka Pod permissions'), '',
    ]
    lines += kafka_rbac_lines(kafka_namespace, kafka_account, (request.get('features') or {}).get('walMode'))
    return '\n'.join(lines)


def kafka_rbac_lines(kafka_namespace, kafka_account, wal, *, direct=False):
    cluster_scope = tr('Cluster scope')
    lines = []
    if kafka_namespace and kafka_account:
        lines += [tr('Kubernetes ServiceAccount: {0}', f'`{kafka_namespace}/{kafka_account}`'), '']
    if wal:
        lines += [tr('Selected WAL mode: {0}', f'`{wal}`'), '']
    lines += [
        tr('The Kafka Helm Chart binds both roles to the Kafka ServiceAccount. The name prefix {0} is the Helm release name.', '`<release>`'), '',
    ]
    lines += markdown_table([tr('Scope'), tr('Role'), tr('Binding')], [
        (namespace_scope(kafka_namespace) if kafka_namespace else tr('Namespace scope'),
         '`Role` · `<release>-automq-role`', '`RoleBinding` · `<release>-automq-role-binding`'),
        (cluster_scope, '`ClusterRole` · `<release>-automq-cluster-role`',
         '`ClusterRoleBinding` · `<release>-automq-cluster-role-binding`'),
    ])
    lines += [
        tr('Verify the Role, ClusterRole and bindings of the installed Helm release before changing permissions.')
        if direct else tr('These rules describe the reference Kafka Helm Chart. Console selects the Chart at cluster creation. Verify the Role, ClusterRole and bindings of the installed release before changing permissions.'), '',
    ]

    columns = [tr('API group'), tr('Resource'), tr('Chart grants'), tr('When granted'), tr('Observed use in code')]
    all_installs = tr('All installations')
    lines += ['### ' + tr('Namespace scope'), '']
    lines += markdown_table(columns, [
        ('`core`', '`pods`', '`get, list, watch, create, update, delete`', all_installs,
         tr('Read Pod owner, node and volume information. Delete a failed Broker Pod during EBS WAL failover and check when its replacement is Ready.')),
        ('`core`', '`persistentvolumeclaims`', '`get, list, watch, create, update, delete`', all_installs,
         tr('Read the PVC referenced by the Pod to find its bound PV.')),
        ('`core`', '`events`', '`get, list, watch`', all_installs,
         tr('List Pod events when the replacement Pod has not become Ready.')),
        ('`apps`', '`statefulsets/scale`', '`get, patch, update`',
         tr('When {0} is true', '`global.autoscaling.enabled`'),
         tr('Read and update the desired replica count of the Broker StatefulSet.')),
    ])
    lines += ['### ' + cluster_scope, '']
    lines += markdown_table(columns, [
        ('`core`', '`nodes`', '`get, patch, update`', all_installs,
         tr('Read Region and availability zone labels. Cordon and uncordon nodes during EBS WAL failover.')),
        ('`core`', '`persistentvolumes`', '`get`', all_installs,
         tr('Read the EBS volume ID from the PV’s CSI metadata during failover.')),
        ('`storage.k8s.io`', '`volumeattachments`', '`get, list, delete`', all_installs,
         tr('Find and delete the CSI attachment for the affected PV during EBS WAL failover.')),
    ])
    lines += [tr('The reference Chart grants the EBS WAL failover rules for every WAL mode. The EBS WAL failover path uses those rules when recovering a Broker.'), '']
    return lines
