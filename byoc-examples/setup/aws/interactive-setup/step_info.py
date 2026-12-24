"""Read-only context for the deployment wizard."""

from unicodedata import category

from i18n import tr


AUTOMQ_DOCS = 'https://docs.automq.com/automq-cloud/'
AWS_DOCS = 'https://docs.aws.amazon.com/'

INSTALL = ('Install AutoMQ on AWS', AUTOMQ_DOCS + 'getting-started/install-byoc-environment/aws/install-automq-on-aws')
INSTANCES = ('Manage AutoMQ instances', AUTOMQ_DOCS + 'managing-automq/manage-instances')
NETWORK = ('Prepare a VPC for AutoMQ', AUTOMQ_DOCS + 'getting-started/install-byoc-environment/aws/prepare-vpc')
EKS = ('Deploy AutoMQ to Amazon EKS', AUTOMQ_DOCS + 'deploy-automq-on-kubernetes/deploy-to-aws-eks')
SECURITY = ('AutoMQ Kafka security', AUTOMQ_DOCS + 'manage-security/overview')
TLS = ('AutoMQ mutual TLS', AUTOMQ_DOCS + 'manage-security/authentication/mutual-tls-mtls-authentication')
EFS = ('Amazon EFS file systems', AWS_DOCS + 'efs/latest/ug/whatisefs.html')
FSX = ('Amazon FSx for NetApp ONTAP', AWS_DOCS + 'fsx/latest/ONTAPGuide/what-is-fsx-ontap.html')
EKS_ENDPOINT = ('EKS Kubernetes API endpoint access', AWS_DOCS + 'eks/latest/userguide/cluster-endpoint.html')
POD_ID = ('Amazon EKS Pod Identity', AWS_DOCS + 'eks/latest/userguide/pod-identities.html')
IRSA = ('IAM roles for Kubernetes service accounts', AWS_DOCS + 'eks/latest/userguide/iam-roles-for-service-accounts.html')
CREATE_SERVICE_ACCOUNT = ('Create a Kubernetes service account',
                          'https://kubernetes.io/docs/reference/kubectl/generated/kubectl_create/kubectl_create_serviceaccount/')
PROFILE = ('IAM roles for Amazon EC2', AWS_DOCS + 'AWSEC2/latest/UserGuide/iam-roles-for-amazon-ec2.html')
PROMETHEUS = ('AutoMQ monitoring with Prometheus', AUTOMQ_DOCS + 'monitoring-alert/monitoring-alert-via-prometheus')
SUBNETS = ('Find and configure VPC subnets', AWS_DOCS + 'vpc/latest/userguide/configure-subnets.html')
SECURITY_GROUPS = ('VPC security groups', AWS_DOCS + 'vpc/latest/userguide/vpc-security-groups.html')

DATA_PLANE_RELEASES = (
    'AutoMQ data plane release notes',
    AUTOMQ_DOCS + 'release-notes#historical-versions-of-data-plane-cluster',
)

STEP_REFERENCES = {
    'software_target': (DATA_PLANE_RELEASES,),
    'configuration_mode': (INSTALL,),
    'discovery_account': (('Find the AWS account ID', AWS_DOCS + 'accounts/latest/reference/manage-acct-identifiers.html'),),
    'discovery_preflight': (('IAM policy elements', AWS_DOCS + 'IAM/latest/UserGuide/reference_policies_elements.html'),
                            ('AWS CLI get-caller-identity', AWS_DOCS + 'cli/latest/reference/sts/get-caller-identity.html')),
    'console_choice': (INSTALL,), 'home': (INSTALL,),
    'context': (NETWORK, ('VPC DNS settings', AWS_DOCS + 'vpc/latest/userguide/vpc-dns-updating.html')),
    'deployment': (INSTANCES, EKS), 'resource_strategy': (NETWORK, SECURITY_GROUPS),
    'layout': (INSTANCES,), 'sizing': (INSTANCES,), 'peak': (INSTANCES,), 'read_peak': (INSTANCES,),
    'wal': (INSTANCES,), 'target': (INSTANCES,),
    'instance_type': (('Amazon EC2 instance types', AWS_DOCS + 'AWSEC2/latest/UserGuide/instance-types.html'),),
    'network': (NETWORK, SUBNETS), 'client_network': (NETWORK,), 'cluster_sg': (NETWORK, SECURITY_GROUPS),
    'console_sg': (NETWORK, SECURITY_GROUPS),
    'console_subnet': (NETWORK, SUBNETS), 'console_source': (NETWORK,), 'existing_console_subnet': (NETWORK, SUBNETS),
    'console_deployment': (INSTALL,), 'console_web': (INSTALL,), 'console_password': (INSTALL,),
    'console_key': (('Amazon EC2 SSH key pairs', AWS_DOCS + 'AWSEC2/latest/UserGuide/ec2-key-pairs.html'),),
    'console_eks': (INSTALL, EKS), 'console_eks_subnets': (EKS, SUBNETS), 'eks_target': (EKS, EKS_ENDPOINT),
    'eks_capacity': (EKS, ('EKS managed node groups', AWS_DOCS + 'eks/latest/userguide/managed-node-groups.html')),
    'eks_schedule': (EKS,), 'lb_subnets': (EKS, SUBNETS), 'eks_prerequisites': (EKS,),
    'workload_namespace': (EKS,), 'workload_serviceaccount': (POD_ID, IRSA, CREATE_SERVICE_ACCOUNT),
    'cluster_binding': (POD_ID, IRSA), 'console_binding': (POD_ID, IRSA), 'software_identity': (POD_ID, IRSA),
    'service_access': (NETWORK, ('AWS public API and PrivateLink paths', AWS_DOCS + 'vpc/latest/privatelink/privatelink-access-aws-services.html'),
                       ('S3 gateway endpoints', AWS_DOCS + 'vpc/latest/privatelink/gateway-endpoints.html')),
    'dns_mode': (NETWORK,), 'dns': (NETWORK,), 'transport': (SECURITY,),
    'certificate': (TLS,), 'private_key': (TLS,), 'client_ca': (TLS,),
    'fs_subnets': (EFS, SUBNETS), 'fs_sg': (EFS, SECURITY_GROUPS),
    'schema': (('AutoMQ Table Topic and Schema Registry', AUTOMQ_DOCS + 'table-topic/overview'),),
    'metrics_mode': (PROMETHEUS,), 'metrics_target': (PROMETHEUS,),
    'custom_tags': (('Tag AWS resources', AWS_DOCS + 'AWSEC2/latest/UserGuide/Using_Tags.html'),),
    'data_bucket': (('Create an Amazon S3 bucket', AWS_DOCS + 'AmazonS3/latest/userguide/create-bucket-overview.html'),),
    'review': (INSTANCES, INSTALL),
}


def reference_lines(node, state):
    links = STEP_REFERENCES.get(node, ())
    if node == 'context' and state.get('configuration_mode') == 'automatic' and state.get('deploy_type') == 'K8S':
        links = STEP_REFERENCES['eks_target'] + links
    elif node == 'fs_type':
        links = (EFS,) if state.get('deploy_type') == 'K8S' else (EFS, FSX)
    elif node == 'fs_sg' and state.get('filesystem', {}).get('fileSystemType') == 'ONTAP_V2':
        links = (FSX,)
    elif node == 'dns' and state.get('dns_mode') == 'private':
        links += (
            ('List private hosted zones associated with a VPC', AWS_DOCS + 'cli/latest/reference/route53/list-hosted-zones-by-vpc.html'),
            ('Create and associate a private hosted zone', AWS_DOCS + 'Route53/latest/DeveloperGuide/hosted-zone-private-creating.html'),
        )
    elif node == 'metrics_target' and state.get('metrics_auth') == 'sigv4':
        links += (('Find the AMP workspace ARN and endpoint', AWS_DOCS + 'prometheus/latest/userguide/AMP-find-workspace-details.html'),)
    elif node == 'service_access' and 'K8S' in (state.get('deploy_type'), state.get('console_deploy')):
        links += (EKS_ENDPOINT,)
    elif node == 'console_web' and state.get('console_mode') == 'new' and state.get('console_deploy') == 'K8S':
        links += (
            ('Private HTTPS ingress with an AWS Application Load Balancer', AWS_DOCS + 'eks/latest/userguide/alb-ingress.html'),
            ('Kubernetes port forwarding', 'https://kubernetes.io/docs/tasks/access-application-cluster/port-forward-access-application-cluster/'),
        )
    elif node == 'authentication':
        links = (SECURITY, ('AutoMQ SASL authentication', AUTOMQ_DOCS + 'manage-security/authentication/sasl-authentication'))
        if 'tls' in state.get('transport', []):
            links += (TLS,)
    elif node in ('cluster_identity', 'console_identity'):
        role_type = state.get('cluster_binding' if node == 'cluster_identity' else 'console_binding')
        links = ((POD_ID,) if role_type == 'pod' else (IRSA,) if role_type == 'irsa'
                 else (INSTALL,) if node == 'console_identity' and state.get('console_mode') == 'existing' else (PROFILE,))
    return [line for title, url in links for line in (tr(title), url)]


def summary_lines(state, *, include_schedule=False):
    home = state.get('home', {})
    vpc = state.get('vpc', {})
    console = state.get('console_mode')
    filesystem = state.get('filesystem', {})
    payment = state.get('payment', {'paymentType': 'ON_DEMAND'} if state.get('deploy_type') == 'IAAS' else {})
    tls = state.get('tls_material', {})
    rows = []
    section_start = 0

    def finish_section(title):
        nonlocal section_start
        if len(rows) > section_start:
            rows[section_start:section_start] = (['', title] if section_start else [title])
            section_start = len(rows)

    def add(label, value):
        if value is not None and value != '':
            text = ''.join(' ' if category(char) == 'Cc' else char for char in str(value))
            rows.append(tr('{0}: {1}', label, text))

    def listed(items, key):
        return ', '.join(str(item[key]) for item in items if item.get(key))

    def prepared(value):
        return tr('Provided') if value else None

    def identity(method):
        return {'pod': 'EKS Pod Identity', 'irsa': 'IRSA'}.get(method)

    mode = state.get('configuration_mode')
    if state.get('discovery_intent') == 'review':
        add(tr('AWS resource inputs'), tr('Review the read-only IAM policy before AWS discovery'))
    elif mode:
        add(tr('AWS resource inputs'), tr('Manual entry') if mode == 'manual' else tr('Automatic discovery'))
    if state.get('resource_strategy'):
        add(tr('Dedicated deployment resources'), tr('Create at deployment')
            if state['resource_strategy'] == 'create' else tr('Use existing resources'))
        if state.get('resource_overrides'):
            from resource_strategy import RESOURCES
            add(tr('Customize resources'), ', '.join(tr(RESOURCES[n].title) for n in state['resource_overrides'] if n in RESOURCES))
    if state.get('manual_confirmations'):
        add(tr('Resources verified manually'), ', '.join(state['manual_confirmations']))
    if state.get('previous_manual_resources'):
        add(tr('Resources checked in the original plan'), ', '.join(state['previous_manual_resources']))
    add(tr('Environment'), home.get('environmentId'))
    add(tr('AWS account'), state.get('account'))
    add(tr('AWS Region'), home.get('region'))
    add('VPC', vpc.get('VpcId'))
    add(tr('VPC IPv4 CIDR'), vpc.get('CidrBlock'))
    add(tr('Kafka cluster name'), state.get('name'))
    add(tr('Kafka cluster description'), state.get('description'))
    add(tr('Kafka cluster deployment'), {'IAAS': 'EC2', 'K8S': 'EKS'}.get(state.get('deploy_type')))
    add(tr('EKS cluster for Kafka'), state.get('eks', {}).get('name'))
    subnets = state.get('subnets', [state['subnet']] if 'subnet' in state else [])
    add(tr('Kafka cluster availability zones'), listed(subnets, 'AvailabilityZone') or state.get('az_count'))
    add(tr('Kafka node subnets'), listed(subnets, 'SubnetId'))
    add(tr('Kafka NLB subnets'), listed(state.get('lb_subnets', []), 'SubnetId'))
    finish_section(tr('AWS account and cluster location'))

    add(tr('Kafka cluster sizing'), {
        'quick': tr('Quick start with three nodes'), 'plan': tr('Plan capacity from workload'),
    }.get(state.get('sizing_mode')))
    add(tr('Kafka cluster nodes'), state.get('node_count') if state.get('instance_type') or state.get('sizing_mode') == 'quick' else None)
    add(tr('Kafka node instance type'), state.get('instance_type'))
    add(tr('Kafka peak write rate'), tr('{0} MiB/s', state['peak']) if 'peak' in state else None)
    add(tr('Kafka peak read rate'), tr('{0} MiB/s', state['read_peak']) if 'read_peak' in state else None)
    add(tr('Extra reads during replay (MiB/s)'), state.get('replay_peak'))
    add(tr('Managed node group'), state.get('nodegroup', {}).get('nodegroupName'))
    add(tr('Karpenter NodePool'), state.get('karpenter_nodepool'))
    add(tr('Kafka Pod placement'), prepared(state.get('schedule')))
    add(tr('Kafka Kubernetes namespace'), state.get('namespace'))
    add(tr('Kafka Kubernetes service account'), state.get('service_account'))
    add(tr('WAL storage'), {'S3WAL': 'S3 WAL', 'EBSWAL': 'EBS WAL',
                           'FSWAL': tr('File system WAL')}.get(state.get('wal')))
    if filesystem and state.get('wal') == 'FSWAL':
        kind = 'Amazon EFS' if filesystem.get('fileSystemType') == 'EFS_PROVISIONED' else 'FSx for NetApp ONTAP'
        add(tr('Kafka WAL file system'), tr('{0} × {1} · {2} MiB/s per file system',
                                           filesystem['fileSystemCount'], kind, filesystem['throughputMiBpsPerFileSystem']))
        add(tr('EFS mount target subnets'), ', '.join(filesystem.get('subnetIds', [])))
        add(tr('WAL file system security group'), tr('Create at deployment with Terraform')
            if 'fs-sg' in state.get('terraform_groups', {}) else ', '.join(filesystem.get('securityGroups', [])))
    term = payment.get('paymentPeriod')
    purchase = {'ON_DEMAND': tr('On demand'), 'RESERVED': tr('Reserved')}.get(payment.get('paymentType'))
    if term:
        months = term * 12 if payment.get('paymentPeriodUnit') == 'YEAR' else term
        purchase = f'{purchase} · {tr("{0} months", months)}'
    add(tr('Kafka EC2 purchase option'), purchase)
    if state.get('terraform_data_bucket'):
        add(tr('Data Bucket'), tr('New Kafka data bucket · {0} (retained after uninstall)', state['data_bucket']))
    else:
        add(tr('Data Bucket'), (state.get('data_bucket') or tr('Managed by Console')) if 'data_bucket' in state else None)
    add(tr('S3 bucket for metrics and logs'), home.get('opsBucket', {}).get('bucketName'))
    finish_section(tr('Kafka compute and storage'))

    add(tr('Kafka client network'), ', '.join(state.get('client_cidrs', [])))
    transport = {'tls': tr('TLS encryption'), 'plaintext': tr('Plaintext')}
    auth = {'sasl': 'SASL', 'mtls': 'mTLS', 'anonymous': tr('Anonymous (no credentials)')}
    add(tr('Kafka transport'), ', '.join(transport.get(value, value) for value in state.get('transport', [])))
    add(tr('Kafka authentication'), ', '.join(auth.get(value, value) for value in state.get('auth', [])))
    add(tr('Kafka client ports'), ', '.join(f'{row["protocol"]} · TCP {row["port"]}' for row in state.get('listeners', [])))
    add(tr('DNS mode'), {'private': tr('Private DNS'), 'public': tr('Public DNS')}.get(state.get('dns_mode')))
    zone = state.get('zone', {})
    add(tr('Kafka DNS resources'), ' · '.join(value for value in (zone.get('Name'), tr('Create at deployment · Route 53 charges apply') if zone.get('terraform_owner') else zone.get('Id')) if value))
    add(tr('Server certificate'), prepared(tls.get('certificateChain')))
    add(tr('Server private key'), prepared(tls.get('privateKey')))
    add(tr('CA bundle for Kafka TLS'), prepared(tls.get('certificateAuthority')))
    add(tr('Cluster security group'), tr('Create at deployment with Terraform')
        if 'cluster-sg' in state.get('terraform_groups', {}) else (listed(state['cluster_security_groups'], 'GroupId') or tr('Managed by Console'))
        if 'cluster_security_groups' in state else None)
    finish_section(tr('Kafka client access'))

    if state.get('schema'):
        add(tr('Schema Registry'), tr('Enabled'))
    add(tr('Kafka metrics export'), {
        'sigv4': 'AMP', 'basic': tr('Basic authentication'),
        'bearer': tr('Bearer token'), 'noauth': tr('No authentication'),
    }.get(state.get('metrics_auth')))
    if 'metrics' in state:
        add(tr('Kafka metrics destination'), state['metrics'].get('prometheusArn') or tr('Configured'))
    add(tr('Custom tags'), listed(state.get('tags', []), 'name'))
    finish_section(tr('Kafka features and tags'))

    add('AutoMQ Console', {
        'existing': tr('Use an existing Console'), 'new': tr('Install a new Console'),
    }.get(console))
    add(tr('AutoMQ Console deployment'), {'IAAS': 'EC2', 'K8S': 'EKS'}.get(state.get('console_deploy')))
    if access := state.get('console_web_access'):
        from console_access import access_label
        add(tr('Console Web UI access'), access.get('origin') or access_label(access['mode']))
    add(tr('EKS cluster for Console'), state.get('console_eks', {}).get('name'))
    console_binding = state.get('workload_bindings', {}).get('console-role')
    add(tr('Console Kubernetes namespace'), state.get('console_namespace') or (console_binding[1] if console_binding else None))
    add(tr('Console Kubernetes service account'), state.get('console_service_account') or (console_binding[2] if console_binding else None))
    add(tr('Console node subnets on EKS'), listed(state.get('console_eks_subnets', []), 'SubnetId'))
    add(tr('Console subnet'), state.get('console_subnet', {}).get('SubnetId'))
    console_group = state.get('console_security_group', {})
    add(tr('Console network access'), console_group.get('SourceCidr', state.get('console_source')))
    if console_group.get('CreateAtInstall'):
        add(tr('Console security group'), tr('{0} · Created at installation', console_group['GroupName']))
    else:
        add(tr('Console security group'), console_group.get('GroupId'))
    console_key = state.get('console_key_pair', {})
    add(tr('Console SSH key pair'), tr('Dedicated key at deployment · {0}', console_key['KeyName'])
        if console_key.get('CreateAtInstall') else console_key.get('KeyName'))
    add(tr('Console initial admin password'), prepared(state.get('console_password') or state.get('console_config', {}).get('password')))
    add(tr('AWS identity for Kafka on EKS'), identity(state.get('cluster_binding')))
    add(tr('AWS identity for Console on EKS'), identity(state.get('console_binding')))
    for label, key in ((tr('Kafka cluster IAM role'), 'cluster_role'), (tr('Console IAM role'), 'console_role')):
        role = state.get(key, {})
        add(label, tr('{0} · Created at installation', role['Arn']) if role.get('terraform_managed') else role.get('Arn'))
    service_access = state.get('service_access', {})
    verification = service_access.get('verification')
    if 'route53Ingress' in service_access:
        from native_endpoint_rule import notice
        add(tr('AWS network access for Console and Kafka'), notice(service_access['route53Ingress']))
    if verification == 'configuration-checked' or service_access.get('userConfirmed'):
        add(tr('AWS network access for Console and Kafka'),
            tr('Verified by the operator') if verification == 'operator-attested' else tr('Configuration reviewed'))
    finish_section(tr('Console and AWS access'))
    if include_schedule and state.get('schedule'):
        from eks import kafka_scheduling_yaml
        yaml = kafka_scheduling_yaml(state, helm=state.get('console_mode') == 'software')
        rows.extend(['', tr('Kafka scheduling YAML'), *yaml.splitlines()])
    return rows or [tr('No deployment choices are confirmed yet.')]
