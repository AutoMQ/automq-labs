"""Inspect VPC connectivity configuration and emit user-run S3 preparation commands."""
import ipaddress
import json
from console import PUBLIC_EC2_MODES
from i18n import tr
from core import AWSReadError, SetupError, aws_command, tags, write_private
from resources import read_aws_list


def unrestricted_s3_policy(policy):
    try:
        document = json.loads(policy) if isinstance(policy, str) else policy
        statement, = document['Statement']
        return {key: value for key, value in statement.items() if key != 'Sid'} == {
            'Effect': 'Allow', 'Principal': '*', 'Action': '*', 'Resource': '*',
        }
    except (ValueError, TypeError, KeyError, AttributeError):
        return False


def interface_endpoint_use(service):
    uses = {
        'EC2': tr('Look up VPC resources and manage security groups or EC2 brokers.'),
        'Auto Scaling': tr('Manage the groups of broker instances for EC2 deployments.'),
        'STS (Console identity)': tr('Check the Console identity and obtain temporary AWS credentials.'),
        'STS (regional AssumeRole)': tr('Obtain temporary credentials for the selected AWS role.'),
        'IAM': tr('Read the AWS roles used by Console and Kafka.'),
        'Route 53': tr('Manage the DNS records that clients use to find Kafka.'),
        'Pricing (CMP recommendation)': tr('Read prices for Console instance recommendations.'),
        'EKS': tr('Read cluster configuration and manage Console access to EKS.'),
        'EKS Auth (Pod Identity)': tr('Issue temporary AWS credentials for Pods using EKS Pod Identity.'),
        'Elastic Load Balancing': tr('Manage the network load balancers that route clients to Kafka.'),
        'elasticfilesystem': tr('Manage EFS file systems used by the Kafka write-ahead log.'),
        'fsx': tr('Manage FSx file systems used by the Kafka write-ahead log.'),
        'AMP Remote Write': tr('Send Kafka metrics to Amazon Managed Service for Prometheus.'),
    }
    return uses[service]


def default_egress(table):
    for route in table.get('Routes', []):
        if route.get('DestinationCidrBlock') != '0.0.0.0/0' or route.get('State') != 'active':
            continue
        if route.get('NatGatewayId'):
            return {'kind': 'nat', 'target': route['NatGatewayId']}
        gateway = route.get('GatewayId', '')
        if gateway.startswith('igw-'):
            return {'kind': 'igw', 'target': gateway}
        target = next((value for key, value in route.items() if key.endswith('Id') and value), '')
        return {'kind': 'custom', 'target': target}
    return {'kind': 'none', 'target': ''}


def egress_impact(result):
    layouts = {route['kind'] for route in result['defaultIpv4Routes'].values()}
    if layouts == {'nat'}:
        return tr('The selected subnets route outbound IPv4 through NAT. AWS APIs without private DNS can use their public endpoints if this NAT path allows HTTPS.')
    if layouts == {'igw'}:
        return tr('The selected subnets have Internet Gateway routes. Public AWS endpoints also require a public address or an outbound proxy.')
    if layouts == {'none'}:
        return tr('No active IPv4 default route was found. AWS APIs without a reachable private endpoint or another outbound path may fail.')
    return tr('Outbound routing varies or uses a custom target. Check each subnet’s path to the required AWS APIs before deploying.')


def subnet_route_table(tables, subnet_id):
    explicit = [table for table in tables if any(
        a.get('SubnetId') == subnet_id for a in table.get('Associations', []))]
    matches = explicit or [table for table in tables if any(a.get('Main') for a in table.get('Associations', []))]
    return matches[0] if len(matches) == 1 else None


def _inspect_subnet_routes(aws, vpc_id, subnet_ids):
    tables = read_aws_list(aws, 'ec2', 'describe-route-tables', 'RouteTables',
                           '--filters', f'Name=vpc-id,Values={vpc_id}',
                           required={'RouteTableId': str})
    associations = {}
    egress = {}
    for subnet_id in sorted(set(subnet_ids)):
        table = subnet_route_table(tables, subnet_id)
        if table is None:
            raise SetupError(tr('Cannot identify the route table associated with {0}. Check its VPC association and refresh.', subnet_id))
        associations[subnet_id] = table['RouteTableId']
        egress[table['RouteTableId']] = default_egress(table)
    return {'subnetRouteTables': associations, 'defaultIpv4Routes': egress, 'routeTables': tables}


def inspect_endpoints(aws, vpc_id, subnet_ids, state=None):
    routes = _inspect_subnet_routes(aws, vpc_id, subnet_ids)
    scope = ('--filters', f'Name=vpc-id,Values={vpc_id}')
    endpoints = read_aws_list(aws, 'ec2', 'describe-vpc-endpoints', 'VpcEndpoints', *scope,
                              required={'VpcEndpointId': str})
    service = f'com.amazonaws.{aws.region}.s3'
    gateways = [e for e in endpoints if e.get('VpcId') == vpc_id and e.get('ServiceName') == service
                and e.get('VpcEndpointType') == 'Gateway' and e.get('State') != 'deleted']
    available = sorted([e for e in gateways if e.get('State') == 'available'], key=lambda e: e['VpcEndpointId'])
    covered = {r for e in available for r in e.get('RouteTableIds', [])}
    missing = sorted(set(routes['subnetRouteTables'].values()) - covered)
    state = state or {}
    # The selected features need API access. Private endpoints are one way to provide it.
    services = [('EC2', f'com.amazonaws.{aws.region}.ec2'),
                ('STS (Console identity)', 'com.amazonaws.us-east-1.sts'),
                ('IAM', 'com.amazonaws.iam'), ('Route 53', 'com.amazonaws.route53'),
                ('Pricing (CMP recommendation)', 'com.amazonaws.us-east-1.pricing.api')]
    if aws.region != 'us-east-1':
        services.append(('STS (regional AssumeRole)', f'com.amazonaws.{aws.region}.sts'))
    if state.get('deploy_type') != 'K8S':
        services.append(('Auto Scaling', f'com.amazonaws.{aws.region}.autoscaling'))
    if state.get('deploy_type') == 'K8S' or state.get('console_deploy') == 'K8S':
        services += [('EKS', f'com.amazonaws.{aws.region}.eks'), ('EKS Auth (Pod Identity)', f'com.amazonaws.{aws.region}.eks-auth'),
                     ('Elastic Load Balancing', f'com.amazonaws.{aws.region}.elasticloadbalancing')]
    if state.get('filesystem'):
        fs = 'elasticfilesystem' if state['filesystem']['fileSystemType'] == 'EFS_PROVISIONED' else 'fsx'
        services.append((fs, f'com.amazonaws.{aws.region}.{fs}'))
    if state.get('metrics', {}).get('authType') == 'sigv4':
        services.append(('AMP Remote Write', f'com.amazonaws.{aws.region}.aps-workspaces'))
    interfaces = []
    for label, name in services:
        found = [e for e in endpoints if e.get('VpcId') == vpc_id and e.get('ServiceName') == name
                 and e.get('VpcEndpointType') == 'Interface' and e.get('State') != 'deleted']
        interfaces.append({'service': label, 'serviceName': name, 'endpoints': [
            {'id': e['VpcEndpointId'], 'state': e.get('State'), 'privateDnsEnabled': e.get('PrivateDnsEnabled', False),
             'subnetIds': e.get('SubnetIds', []),
             'securityGroupIds': [group['GroupId'] for group in e.get('Groups', [])]} for e in found]})
    return {**routes, 's3Service': service,
            's3Gateways': available, 's3MissingRouteTables': missing,
            's3Unready': [{'id': e['VpcEndpointId'], 'state': e.get('State')} for e in gateways if e.get('State') != 'available'],
            'interfaces': interfaces, 'connectivity': 'not tested', 'endpointPolicy': 'requires user review'}


def _issue(message, recovery, *commands, subnets=()):
    return {'message': message, 'recovery': recovery, 'commands': list(commands), 'subnetIds': list(subnets)}


def _check_active_s3_routes(aws, result, blockers):
    associated = {}
    for endpoint in result['s3Gateways']:
        for table_id in endpoint.get('RouteTableIds', []):
            associated.setdefault(table_id, set()).add(endpoint['VpcEndpointId'])
    workloads = set(result['subnetRouteTables'].values())
    for table in result['routeTables']:
        table_id = table['RouteTableId']
        if table_id not in workloads or table_id not in associated:
            continue  # The separate endpoint association check reports the missing association.
        if any(route.get('DestinationPrefixListId') and route.get('State') == 'active'
               and route.get('GatewayId') in associated[table_id] for route in table.get('Routes', [])):
            continue
        issue = _issue(
            tr('Route table {0} is associated with the S3 gateway endpoint but has no active S3 prefix-list route to it.', table_id),
            tr('Ask the network team to restore the S3 endpoint route and refresh after AWS reports it active.'),
            aws_command(aws.region, 'ec2', 'describe-route-tables', '--route-table-ids', table_id))
        issue['pendingS3Route'] = True
        blockers.append(issue)


def _read_preflight(aws, blockers, operation, field, *args):
    identifier = {
        'Subnets': 'SubnetId', 'SecurityGroups': 'GroupId',
        'NatGateways': 'NatGatewayId', 'RouteTables': 'RouteTableId',
    }[field]
    try:
        return read_aws_list(aws, 'ec2', operation, field, *args, required={identifier: str})
    except SetupError as error:
        labels = {
            'Subnets': tr('subnets'),
            'SecurityGroups': tr('security groups'),
            'NatGateways': tr('NAT gateways'),
            'RouteTables': tr('route tables'),
        }
        issue = _issue(
            tr('Could not verify the AWS {0} used by the network preflight.', labels[field]),
            error.summary if isinstance(error, AWSReadError) else str(error),
            aws_command(aws.region, 'ec2', operation, *args),
        )
        issue['details'] = error.details[:1] if isinstance(error, AWSReadError) else ()
        blockers.append(issue)
        return None


def _workload_subnets(state):
    kafka = state.get('subnets') or [state.get('subnet')]
    console = state.get('console_eks_subnets') or [state.get('console_subnet')]
    return {subnet['SubnetId']: subnet for subnet in (*kafka, *console) if subnet}


def _security_group_coverage(groups, sources):
    ipv4_ranges = []
    has_indirect_sources = False
    for group in groups:
        for rule in group.get('IpPermissions', []):
            protocol = rule.get('IpProtocol')
            if protocol not in ('-1', 'tcp', '6'):
                continue
            if protocol != '-1' and not rule.get('FromPort', 65536) <= 443 <= rule.get('ToPort', -1):
                continue
            ipv4_ranges.extend(ipaddress.IPv4Network(item['CidrIp']) for item in rule.get('IpRanges', []))
            has_indirect_sources |= bool(rule.get('UserIdGroupPairs') or rule.get('PrefixListIds'))
    merged = list(ipaddress.collapse_addresses(ipv4_ranges))
    missing = sorted(source for source in sources if not any(
        ipaddress.IPv4Network(source).subnet_of(allowed) for allowed in merged))
    return missing, has_indirect_sources


def _endpoint_ingress(groups, subnet, source_groups):
    """True for complete rule coverage, False for a proven gap, None if indeterminate."""
    if not subnet or not subnet.get('CidrBlock'):
        return None
    ranges = []
    uncertain = False
    try:
        network = ipaddress.IPv4Network(subnet['CidrBlock'])
        for group in groups:
            for rule in group['IpPermissions']:
                proto = rule['IpProtocol']
                if proto != '-1' and (proto not in ('tcp', '6') or not rule['FromPort'] <= 443 <= rule['ToPort']):
                    continue
                peers = {pair['GroupId'] for pair in rule.get('UserIdGroupPairs', [])}
                if source_groups and peers.intersection(source_groups):
                    return True
                uncertain |= bool(rule.get('PrefixListIds') or (peers and source_groups is None))
                ranges.extend(ipaddress.IPv4Network(r['CidrIp']) for r in rule.get('IpRanges', []))
        if any(network.subnet_of(block) for block in ipaddress.collapse_addresses(ranges)):
            return True
        if uncertain or any(network.overlaps(block) for block in ranges):
            return None
        return False
    except (ValueError, KeyError, TypeError):
        return None


def check_route53_ingress(aws, state, result, blockers, unverified):
    """Private DNS routes both clients to this endpoint, even with a NAT route."""
    if state.get('dns_mode') != 'private' or state.get('console_mode') not in ('new', 'existing'):
        return
    endpoints = [ep for row in result['interfaces'] if row['serviceName'] == 'com.amazonaws.route53'
                 for ep in row['endpoints'] if ep['privateDnsEnabled']]
    help_text = tr('Check the endpoint security groups with your network administrator. Allow TCP 443 only from approved workload sources, then recheck. Kafka subnet access alone does not cover Console.')
    if len(endpoints) != 1 or endpoints[0]['state'] != 'available' or not endpoints[0]['securityGroupIds']:
        unverified.append(_issue(tr('No unique available Route 53 endpoint with private DNS was verified. Check HTTPS access to the Route 53 API from Console and any TLS brokers.'), help_text))
        return
    endpoint = endpoints[0]
    ids = sorted(set(endpoint['securityGroupIds']))
    args = ('--group-ids', *ids)
    command = aws_command(aws.region, 'ec2', 'describe-security-groups', *args)
    groups = _read_preflight(aws, unverified, 'describe-security-groups', 'SecurityGroups', *args)
    if groups is None:
        return
    if (sorted(g['GroupId'] for g in groups) != ids
            or any(g.get('VpcId') != state['vpc']['VpcId'] for g in groups)):
        unverified.append(_issue(tr('Could not verify the groups for Route 53 endpoint {0}.', endpoint['id']), help_text, command))
        return
    # None means the source identity is unknown. A planned group cannot
    # already be referenced by any of the endpoint's current rules.
    group = state.get('console_security_group') or {}
    console_ids = set() if group.get('CreateAtInstall') else ({group['GroupId']} if group.get('GroupId') else None)
    sources = [('Console', state.get('console_subnet'), console_ids,
                state.get('console_mode') == 'new' and state.get('console_deploy') == 'IAAS')]
    if 'tls' in state.get('transport', []):
        kafka_ids = {g['GroupId'] for g in state.get('cluster_security_groups', []) if g.get('GroupId')} or None
        if 'cluster-sg' in state.get('terraform_groups', {}):
            kafka_ids = set()
        sources.extend(('Kafka', subnet, kafka_ids, state.get('deploy_type') == 'IAAS')
                       for subnet in state.get('subnets') or [state.get('subnet')])
    for label, subnet, source_ids, known in sources:
        status = _endpoint_ingress(groups, subnet, source_ids) if known else None
        if status is True:
            continue
        if status is False:
            message = tr('Route 53 endpoint {0} (groups {1}) does not allow TCP 443 from {2} in subnet {3} ({4}).',
                         endpoint['id'], ', '.join(ids), label, subnet['SubnetId'], subnet['CidrBlock'])
            blockers.append(_issue(message, help_text, command, subnets=[subnet['SubnetId']]))
            if label == 'Console' and len(ids) == 1:
                blockers[-1]['consoleEndpoint'] = dict(endpoint=endpoint['id'], group=ids[0])
        else:
            unverified.append(_issue(tr('Check TCP 443 from {0} to Route 53 endpoint {1}. The source or rule coverage is uncertain.',
                                        label, endpoint['id']), help_text, command))


def _check_ec2_interface(aws, state, result, blockers, unverified):
    vpc_id = state['vpc']['VpcId']
    service_name = f'com.amazonaws.{aws.region}.ec2'
    endpoints = next((row['endpoints'] for row in result['interfaces'] if row['serviceName'] == service_name), [])
    list_command = aws_command(aws.region, 'ec2', 'describe-vpc-endpoints', '--filters',
                               f'Name=vpc-id,Values={vpc_id}', f'Name=service-name,Values={service_name}')
    ready = [endpoint for endpoint in endpoints if endpoint['state'] == 'available' and endpoint['privateDnsEnabled']]
    if not ready:
        observed = ', '.join(tr('{0}: {1} · Status: {2} · Private DNS: {3}', 'EC2', row['id'], row['state'],
                                tr('Enabled') if row['privateDnsEnabled'] else tr('Disabled')) for row in endpoints)
        message = tr('VPC {0} needs an available EC2 interface endpoint with Private DNS enabled.', vpc_id)
        if observed:
            message += ' ' + tr('Found: {0}', observed)
        blockers.append(_issue(message, tr('Create the EC2 interface endpoint or enable Private DNS on the existing endpoint, then refresh after it is available.'), list_command))
        return

    workloads = _workload_subnets(state)
    workload_ids = set(result['subnetRouteTables'])
    endpoint_ids = {subnet for endpoint in ready for subnet in endpoint['subnetIds']}
    subnets = {key: row for key, row in workloads.items() if row.get('AvailabilityZone') and row.get('CidrBlock')}
    missing_ids = sorted((workload_ids | endpoint_ids) - subnets.keys())
    if missing_ids:
        discovered = _read_preflight(aws, blockers, 'describe-subnets', 'Subnets', '--subnet-ids', *missing_ids)
        if discovered is None:
            return
        subnets.update({row['SubnetId']: row for row in discovered if row.get('VpcId') == vpc_id
                        and row.get('AvailabilityZone') and row.get('CidrBlock')})
    uncovered = sorted((workload_ids | endpoint_ids) - subnets.keys())
    if uncovered:
        blockers.append(_issue(tr('Could not verify the Availability Zone and IPv4 CIDR of subnets {0}.', ', '.join(uncovered)),
                               tr('Confirm these subnets belong to the selected VPC and can be read, then refresh.'),
                               aws_command(aws.region, 'ec2', 'describe-subnets', '--subnet-ids', *uncovered)))
        return

    zones = {subnets[key]['AvailabilityZone'] for key in workload_ids}
    zone_coverage = [(endpoint, sorted(zones - {subnets[key]['AvailabilityZone'] for key in endpoint['subnetIds']}))
                     for endpoint in ready]
    same_zone = [endpoint for endpoint, missing_zones in zone_coverage if not missing_zones]
    if not same_zone:
        for endpoint, missing_zones in zone_coverage:
            blockers.append(_issue(
                tr('EC2 interface endpoint {0} does not cover workload Availability Zones {1}.',
                   endpoint['id'], ', '.join(missing_zones)),
                tr('Add one endpoint subnet in each missing Availability Zone, then refresh.'), list_command))
        return

    group_ids = sorted({group for endpoint in same_zone for group in endpoint['securityGroupIds']})
    groups = {}
    if group_ids:
        discovered = _read_preflight(aws, blockers, 'describe-security-groups', 'SecurityGroups', '--group-ids', *group_ids)
        if discovered is None:
            return
        groups = {row['GroupId']: row for row in discovered}

    sources = {subnets[key]['CidrBlock'] for key in workload_ids}
    denied = []
    pending = []
    for endpoint in same_zone:
        attached = endpoint['securityGroupIds']
        command = aws_command(aws.region, 'ec2', 'describe-security-groups', '--group-ids', *attached) if attached else list_command
        if any(group not in groups for group in attached):
            denied.append(_issue(tr('Could not verify all security groups attached to EC2 interface endpoint {0}.', endpoint['id']),
                                 tr('Confirm these security groups are visible in the selected VPC, then refresh.'), command))
            continue
        missing, indirect = _security_group_coverage([groups[group] for group in attached], sources)
        if not missing:
            return
        if indirect:
            pending.append(_issue(
                tr('EC2 interface endpoint {0} uses security group or prefix list rules that may allow TCP 443 from {1}.',
                   endpoint['id'], ', '.join(missing)),
                tr('Confirm the rules cover the actual Console and Kafka sources, and test HTTPS from their workload networks.'), command))
        else:
            denied.append(_issue(
                tr('EC2 interface endpoint {0} has no complete TCP 443 inbound coverage for workload CIDRs {1}.',
                   endpoint['id'], ', '.join(missing)),
                tr('Ask the network team to allow TCP 443 from the affected workload subnets or their security groups, then refresh.'), command))
    if pending:
        unverified.extend(pending)
    else:
        blockers.extend(denied)


def inspect_eks_subnet_nat(aws, vpc_id, subnet_ids):
    routes = _inspect_subnet_routes(aws, vpc_id, subnet_ids)
    blockers = []
    _check_eks_nat(aws, vpc_id, routes, blockers)
    return blockers


def _check_eks_nat(aws, vpc_id, result, blockers):
    subnet_routes = result['subnetRouteTables']
    nat_subnets = {}
    missing_by_table = {}
    for subnet_id, table_id in subnet_routes.items():
        route = result['defaultIpv4Routes'][table_id]
        if route['kind'] == 'nat':
            nat_subnets.setdefault(route['target'], []).append(subnet_id)
        else:
            missing_by_table.setdefault(table_id, []).append(subnet_id)
    for table_id, subnets in missing_by_table.items():
        if result['defaultIpv4Routes'][table_id]['kind'] == 'igw':
            recovery = tr('These subnets use an Internet Gateway. Choose private subnets with a working NAT route, or ask your network team to prepare them.')
        else:
            recovery = tr('Choose subnets with an active 0.0.0.0/0 route to a public NAT gateway, or ask your network team to configure the route and recheck.')
        blockers.append(_issue(
            tr('Route table {0} has no active IPv4 default route to a public NAT gateway for EKS subnets {1}.',
               table_id, ', '.join(subnets)),
            recovery, aws_command(aws.region, 'ec2', 'describe-route-tables', '--route-table-ids', table_id),
            subnets=subnets))
    if not nat_subnets:
        return
    gateways = _read_preflight(aws, blockers, 'describe-nat-gateways', 'NatGateways',
                               '--nat-gateway-ids', *sorted(nat_subnets))
    if gateways is None:
        return
    gateways = {row['NatGatewayId']: row for row in gateways}
    tables = result['routeTables']
    table_by_id = {row['RouteTableId']: row for row in tables}
    for nat_id, subnets in nat_subnets.items():
        gateway = gateways.get(nat_id, {})
        command = aws_command(aws.region, 'ec2', 'describe-nat-gateways', '--nat-gateway-ids', nat_id)
        source = ', '.join(subnets)
        if gateway.get('State') != 'available' or gateway.get('VpcId') != vpc_id or gateway.get('ConnectivityType') != 'public':
            blockers.append(_issue(
                tr('NAT gateway {0} for EKS workload subnets {1} is not an available public NAT gateway in VPC {2}.',
                   nat_id, source, vpc_id),
                tr('Wait for the public NAT gateway to become available or update the subnet routes to use an available one in this VPC.'),
                command, subnets=subnets))
            continue
        if gateway.get('AvailabilityMode') == 'regional':
            table_id = gateway.get('RouteTableId')
            table = table_by_id.get(table_id)
            if table is None and table_id:
                discovered = _read_preflight(aws, blockers, 'describe-route-tables', 'RouteTables',
                                             '--route-table-ids', table_id)
                if discovered is None:
                    continue
                table = next((row for row in discovered if row['RouteTableId'] == table_id and row.get('VpcId') == vpc_id), None)
        else:
            subnet_id = gateway.get('SubnetId')
            table = subnet_route_table(tables, subnet_id) if subnet_id else None
        if table is None or default_egress(table)['kind'] != 'igw':
            route_command = (aws_command(aws.region, 'ec2', 'describe-route-tables', '--route-table-ids', table['RouteTableId'])
                             if table else aws_command(aws.region, 'ec2', 'describe-route-tables', '--filters', f'Name=vpc-id,Values={vpc_id}'))
            blockers.append(_issue(
                tr('NAT gateway {0} for EKS workload subnets {1} has no verified active IPv4 default route to an Internet Gateway.',
                   nat_id, source),
                tr('Check the route table of the zonal NAT subnet or regional NAT gateway and restore its active Internet Gateway route.'),
                command, route_command, subnets=subnets))


def public_dns_egress_requirement():
    return tr('Public DNS requires outbound internet access from every Kafka workload subnet. '
              'An S3 or other private VPC endpoint alone does not provide internet access. '
              'Kafka does not need to accept inbound internet traffic for this requirement.')


def _check_public_dns_egress(aws, state, result, blockers, unverified):
    """Report the existing route-table evidence; it cannot prove workload reachability."""
    kafka_subnets = state.get('subnets') or [state.get('subnet', {})]
    for subnet_id in sorted({subnet['SubnetId'] for subnet in kafka_subnets if subnet.get('SubnetId')}):
        table_id = result['subnetRouteTables'].get(subnet_id)
        route = result['defaultIpv4Routes'].get(table_id, {'kind': 'none', 'target': ''})
        command = (aws_command(aws.region, 'ec2', 'describe-route-tables', '--route-table-ids', table_id)
                   if table_id else aws_command(aws.region, 'ec2', 'describe-route-tables',
                                                '--filters', f'Name=vpc-id,Values={state["vpc"]["VpcId"]}'))
        if route['kind'] == 'none':
            blockers.append(_issue(
                tr('Public DNS requires outbound internet access from Kafka subnet {0}. '
                   'No active IPv4 default route was found for that subnet.', subnet_id),
                tr('Choose a Kafka subnet with a supported outbound internet path, or go back and select Private DNS. '
                   'Ask your network administrator to verify any organization-specific egress path.'),
                command, subnets=[subnet_id]))
        else:
            unverified.append(_issue(
                tr('Kafka subnet {0} has an active default route to {1}, but the route alone does not prove '
                   'outbound internet access required by Public DNS.', subnet_id, route['target']),
                tr('Verify outbound internet access from the actual Kafka network. '
                   'For NAT, confirm the public NAT gateway is available; an Internet Gateway route alone needs '
                   'a usable public address or approved egress path. Review custom routes with your network administrator.'),
                command, subnets=[subnet_id]))


def inspect_required_network(aws, state, result):
    """Check the documented network baseline without claiming workload connectivity."""
    blockers, unverified = [], []
    _check_active_s3_routes(aws, result, blockers)
    _check_ec2_interface(aws, state, result, blockers, unverified)
    check_route53_ingress(aws, state, result, blockers, unverified)
    if state.get('console_web_access', {}).get('mode') in PUBLIC_EC2_MODES:
        subnet = state['console_subnet']['SubnetId']
        table = result['subnetRouteTables'].get(subnet)
        if result['defaultIpv4Routes'].get(table, {}).get('kind') != 'igw':
            blockers.append(_issue(
                tr('Public Console subnet {0} has no active default IPv4 route to an Internet Gateway.', subnet),
                tr('Return to Console web access and select a public subnet in the same VPC, or choose private access.'),
                aws_command(aws.region, 'ec2', 'describe-route-tables', '--filters',
                            f'Name=vpc-id,Values={state["vpc"]["VpcId"]}')))
    if state.get('deploy_type') == 'K8S' or state.get('console_deploy') == 'K8S':
        _check_eks_nat(aws, state['vpc']['VpcId'], result, blockers)
    if state.get('deploy_type') == 'IAAS' and state.get('dns_mode') == 'public':
        _check_public_dns_egress(aws, state, result, blockers, unverified)
    return {'blockers': blockers, 'unverified': unverified}


def s3_command(directory, state, result):
    path = directory / 'prepare-s3-endpoint.sh'
    path.unlink(missing_ok=True)  # Never leave a stale create command after a refresh.
    missing = result['s3MissingRouteTables']
    if not missing or result['s3Unready']:
        return None
    region = state['home']['region']
    if result['s3Gateways']:
        command = aws_command(region, 'ec2', 'modify-vpc-endpoint', '--vpc-endpoint-id',
                              result['s3Gateways'][0]['VpcEndpointId'], '--add-route-table-ids', *missing)
    else:
        resource_tags = [{'Key': 'Name', 'Value': f'automq-setup-{state["name"]}-s3-endpoint'}] + tags(state['name'], 's3-endpoint')
        command = aws_command(region, 'ec2', 'create-vpc-endpoint', '--vpc-id', state['vpc']['VpcId'],
            '--vpc-endpoint-type', 'Gateway', '--service-name', result['s3Service'], '--route-table-ids', *missing,
            '--client-token', f'{state["name"]}-{state["vpc"]["VpcId"]}-s3',
            '--tag-specifications', json.dumps([{'ResourceType': 'vpc-endpoint', 'Tags': resource_tags}]))
    write_private(path, '#!/usr/bin/env bash\nset -euo pipefail\n' + command + '\n')
    return path
