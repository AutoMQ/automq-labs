"""Write the selected deployment's network preflight and verification handoff."""
from pathlib import Path
import shlex

from core import aws_command, write_private
from endpoints import public_dns_egress_requirement
from home import HOME_ORIGIN
from i18n import tr


def _commands(lines, commands):
    if commands:
        lines.extend(['', '```bash', *commands, '```', ''])


def _issues(lines, issues):
    for issue in issues:
        lines.extend([f"- {issue['message']}", '', f"  {issue['recovery']}"])
        for detail in issue.get('details', ()):
            lines.extend(['', f'  {detail}'])
        if issue['commands']:
            lines.extend(['', '  ```bash', *(f'  {command}' for command in issue['commands']), '  ```'])
        lines.append('')


def _https_check(url):
    return shlex.join([
        'curl', '--silent', '--show-error', '--output', '/dev/null',
        '--write-out', '%{http_code}\\n', '--connect-timeout', '5', '--max-time', '15', '--', url,
    ])


def _workload_checks(lines, state, region, vpc_id):
    eks = state.get('deploy_type') == 'K8S'
    cluster = state.get('eks', {}).get('name')
    namespace = state.get('namespace') or 'automq'
    ops_bucket = state.get('home', {}).get('opsBucket', {}).get('bucketName')
    data_bucket = state.get('data_bucket')
    lines.extend(['', '## ' + tr('Verify from the workload network'), '',
                  tr('Run the commands using AWS CLI and curl in the intended workload network and with its IAM identity. Before deployment, use an existing test instance or Pod with the same network and identity settings.'),
                  tr('A check from the wizard terminal only verifies that terminal’s network and credentials.'), '',
                  '### ' + tr('Identify the runtime subnets'), ''])
    if eks:
        console_namespace = state.get('console_namespace', 'automq-console') if state.get('console_mode') == 'new' else 'CONSOLE_NAMESPACE'
        if console_namespace == 'CONSOLE_NAMESPACE':
            lines.append(tr('Replace CONSOLE_NAMESPACE with the namespace of your existing Console.'))
        lines.extend([tr('Console Helm scheduling restricts Availability Zones. Check the actual Console and Kafka Pod IPs and their network interfaces to identify which subnets to verify.') if state.get('console_mode') == 'new'
                      else tr('Check the actual Console and Kafka Pod IPs and their network interfaces to identify which subnets to verify.'),
                      tr('Select the kubectl context for the target EKS cluster. Use AWS read credentials for the interface query.'),
                      tr('Replace POD_IP with the actual Pod IPv4 address. If it belongs to a delegated prefix, use the CNI configuration and the matching ENI prefix to identify the subnet.')])
        _commands(lines, [
            shlex.join(['kubectl', '-n', console_namespace, 'get', 'pods', '-o', 'wide']),
            shlex.join(['kubectl', '-n', namespace, 'get', 'pods', '-o', 'wide']),
            aws_command(region, 'ec2', 'describe-network-interfaces', '--filters',
                        f'Name=vpc-id,Values={vpc_id}', 'Name=addresses.private-ip-address,Values=POD_IP',
                        '--query', 'NetworkInterfaces[].{Subnet:SubnetId,NetworkInterface:NetworkInterfaceId}'),
        ])
    else:
        lines.append(tr('From a machine with AWS read permissions, replace INSTANCE_ID with the Console or Kafka EC2 instance ID to verify its actual subnet and security groups.'))
        _commands(lines, [aws_command(region, 'ec2', 'describe-instances', '--instance-ids', 'INSTANCE_ID',
                                     '--query', 'Reservations[].Instances[].{Subnet:SubnetId,Groups:SecurityGroups[].GroupId}')])

    lines.extend(['### ' + tr('From the Console workload'), '',
                  tr('Confirm the runtime AWS identity, then check the management APIs and AutoMQ Cloud over HTTPS.')])
    console_commands = [
        aws_command(region, 'sts', 'get-caller-identity'),
        aws_command(region, 'ec2', 'describe-vpcs', '--vpc-ids', vpc_id, '--query', 'Vpcs[].VpcId'),
    ]
    if eks and cluster:
        console_commands.append(aws_command(region, 'eks', 'describe-cluster', '--name', cluster, '--query', 'cluster.status'))
    if not eks:
        console_commands.append(aws_command(region, 'autoscaling', 'describe-auto-scaling-groups',
                                            '--max-items', '1', '--query', 'length(AutoScalingGroups)'))
    if ops_bucket:
        console_commands.append(aws_command(region, 's3api', 'head-bucket', '--bucket', ops_bucket))
    console_commands.append(_https_check(HOME_ORIGIN))
    _commands(lines, console_commands)
    lines.extend([tr('If HTTPS times out, check the workload egress rules, endpoint TCP 443 ingress, network ACLs and the effective route table.'), ''])
    if state.get('dns_mode') == 'public':
        lines.extend(['### ' + tr('Public DNS internet access from Kafka'), '',
                      public_dns_egress_requirement(),
                      tr('Run the following HTTPS check from a test instance or Pod in each selected Kafka subnet. '
                         'An HTTP response verifies reachability of this endpoint only; confirm the other required '
                         'public services with your network administrator.')])
        _commands(lines, [_https_check(HOME_ORIGIN)])
    if state.get('console_mode') == 'new' and state.get('home', {}).get('image', '').startswith('automq.azurecr.io/automq/'):
        lines.extend(['### ' + tr('From the Console image pull network'), '',
                      tr('Run this HTTPS check from the EKS nodes or Console instance that pulls the image. An HTTP response such as 401 confirms HTTPS reachability. Verify image pull credentials separately.')])
        _commands(lines, [_https_check('https://automq.azurecr.io/v2/')])

    lines.extend(['### ' + tr('From the Kafka workload'), '',
                  tr('Use the Kafka runtime identity to verify both S3 buckets. A successful HeadBucket checks bucket access for this identity. Review endpoint, bucket and KMS policies for the read and write operations used by AutoMQ.')])
    if not data_bucket:
        lines.append(tr('After the Console creates the data bucket, replace DATA_BUCKET with its actual name.'))
    _commands(lines, [aws_command(region, 'sts', 'get-caller-identity'), *(
        aws_command(region, 's3api', 'head-bucket', '--bucket', bucket)
        for bucket in (ops_bucket, data_bucket or 'DATA_BUCKET') if bucket
    )])

    lines.extend(['### ' + tr('From the Kafka client network'), '',
                  tr('After deployment, replace KAFKA_BOOTSTRAP_SERVERS with the address returned by the wizard. Run the command from the application network.')])
    protocols = {row['protocol'] for row in state.get('listeners', ())}
    client = ['kafka-broker-api-versions.sh', '--bootstrap-server', 'KAFKA_BOOTSTRAP_SERVERS']
    client_commands = []
    if 'PLAINTEXT' in protocols or not protocols:
        client_commands.append(shlex.join(client))
    if protocols - {'PLAINTEXT'}:
        lines.append(tr('For a SASL or TLS listener, set up client.properties with the corresponding security protocol and authentication settings.'))
        client_commands.append(shlex.join([*client, '--command-config', 'client.properties']))
    lines.append(tr('For clients in another VPC, verify the network path in both directions and the security rules for the listener.'))
    if state.get('dns_mode', 'private') == 'private':
        lines.append(tr('For private DNS, verify the private hosted zone association or DNS forwarding from the application VPC.'))
    _commands(lines, client_commands)


def write_network_preflight(directory, state, result, assessment):
    """Write one report for the operator and network team."""
    vpc_id = state['vpc']['VpcId']
    region = state['home']['region']
    eks = state.get('deploy_type') == 'K8S'
    console = state.get('console_eks_subnets') or [state.get('console_subnet', {})]
    kafka = state.get('subnets') or [state.get('subnet', {})]
    subnet_roles = [
        (tr('Console'), console), (tr('Kafka'), kafka),
        (tr('Kafka NLB'), state.get('lb_subnets', ())),
    ]
    blockers = assessment['blockers']
    lines = [
        '# ' + tr('Network preflight'), '',
        tr('VPC {0} · Region {1} · {2}', vpc_id, region, 'EKS' if eks else 'EC2'), '',
    ]
    if state.get('account'):
        lines.append(tr('AWS account {0}', state['account']))
    if eks and state.get('eks', {}).get('name'):
        lines.append(tr('EKS cluster {0}', state['eks']['name']))
    pending = assessment.get('plannedIngress')
    if pending:
        from native_endpoint_rule import consent
        status = tr('TCP 443 is currently blocked. The Terraform configuration includes a pending rule. No network change has been applied.') + '\n\n' + consent(pending)
    elif blockers:
        status = tr('Resolve {0} blocking checks, then refresh the wizard.', len(blockers))
    elif assessment['unverified']:
        status = tr('No blocking network issue was found. Review the remaining configuration checks in the report.')
    else:
        status = tr('Configuration checks passed for the selected subnets. Verify the runtime paths below.')
    lines.extend(['', status, '', '## ' + tr('Selected subnets'), '',
                  tr('Route tables are shown for the Console and Kafka workload subnets.'), '',
                  '| ' + ' | '.join([tr('Workload'), tr('Subnet'), tr('Availability Zone'),
                                     tr('Route table'), tr('Default IPv4 route')]) + ' |',
                  '| --- | --- | --- | --- | --- |'])
    for role, subnets in subnet_roles:
        for subnet in subnets:
            if not subnet.get('SubnetId'):
                continue
            subnet_id = subnet['SubnetId']
            table = result.get('subnetRouteTables', {}).get(subnet_id)
            target = result.get('defaultIpv4Routes', {}).get(table, {}).get('target')
            lines.append(f"| {role} | `{subnet_id}` | {subnet.get('AvailabilityZone', '-')} | {table or '-'} | {target or '-'} |")

    if blockers:
        title = tr('Observed before deployment') if pending else tr('Blocking checks')
        lines.extend(['', '## ' + title, ''])
        if pending:
            blockers = [dict(issue, recovery=tr('After deployment, verify Route 53 API access from Console.'))
                        for issue in blockers]
        _issues(lines, blockers)
    if assessment.get('s3Preparation'):
        lines.append(tr('For the missing S3 Gateway Endpoint associations, review the generated AWS command with the network administrator and rerun preflight after the change.'))
        _commands(lines, [shlex.join(['bash', Path(assessment['s3Preparation']).name])])
    if assessment['unverified']:
        lines.extend(['', '## ' + tr('Configuration to verify'), ''])
        _issues(lines, assessment['unverified'])
    _workload_checks(lines, state, region, vpc_id)
    path = Path(directory) / 'network-preflight.md'
    write_private(path, '\n'.join(lines).rstrip() + '\n')
    return path
