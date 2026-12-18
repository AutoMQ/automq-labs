"""One explicitly approved reference into an existing, dedicated endpoint group."""
import ipaddress
import json
import re

from core import SetupError
from i18n import tr

RULE = 'aws_vpc_security_group_ingress_rule.console_https'
READS = {'data.aws_vpc_endpoint.route53', 'data.aws_security_group.route53',
         'data.aws_network_interfaces.route53'}
SERVICE = 'com.amazonaws.route53'
MANAGERS = ('aws:cloudformation:', 'terraform', 'managedby', 'managed-by', 'kubernetes.io/', 'aws:eks:', 'pulumi')


def require(ok):
    if not ok:
        raise ValueError('Unverified Route 53 endpoint rule')


def validate(spec):
    require(type(spec) is dict and set(spec) == {'endpoint', 'group', 'interfaces', 'subnet', 'cidr'})
    require(type(spec['interfaces']) is list and spec['interfaces'] and
            spec['interfaces'] == sorted(set(spec['interfaces'])))
    for value, prefix in [(spec['endpoint'], 'vpce'), (spec['group'], 'sg'), (spec['subnet'], 'subnet'),
                          *((item, 'eni') for item in spec['interfaces'])]:
        require(re.fullmatch(prefix + '-(?:[0-9a-f]{8}|[0-9a-f]{17})', value))
    require(str(ipaddress.IPv4Network(spec['cidr'])) == spec['cidr'])


def inspect(aws, account, vpc, spec):
    """Never infer exclusive management from ENIs. Owner consent is also mandatory."""
    from endpoints import _endpoint_ingress

    def rows(op, field, *args):
        result = aws.read('ec2', 'describe-' + op, *args)
        require(not result.get('NextToken') and isinstance(result[field], list))
        return result[field]

    group = spec['group']
    ep, = rows('vpc-endpoints', 'VpcEndpoints', '--filters', 'Name=vpc-id,Values=' + vpc,
               'Name=service-name,Values=' + SERVICE)
    sg, = rows('security-groups', 'SecurityGroups', '--group-ids', group)
    require(ep['VpcEndpointId'] == spec['endpoint'] and ep['ServiceName'] == SERVICE and
            ep['VpcEndpointType'] == 'Interface' and ep['PrivateDnsEnabled'] is True and
            ep['State'] == 'available' and ep['RequesterManaged'] is False and
            [g['GroupId'] for g in ep['Groups']] == [group] and
            sg['GroupId'] == group and sg['GroupName'] != 'default')
    for resource in (ep, sg):
        require(resource['VpcId'] == vpc and resource['OwnerId'] == account)
        require(not any(tag['Key'].lower().startswith(MANAGERS) for tag in resource.get('Tags', [])))
    interfaces = rows('network-interfaces', 'NetworkInterfaces', '--filters', 'Name=group-id,Values=' + group)
    require(all(i['InterfaceType'] == 'vpc_endpoint' and i['OwnerId'] == account and i['VpcId'] == vpc
                and [g['GroupId'] for g in i['Groups']] == [group] for i in interfaces))
    subnet, = rows('subnets', 'Subnets', '--subnet-ids', spec['subnet'])
    require(subnet['VpcId'] == vpc and subnet['SubnetId'] == spec['subnet'] and subnet['CidrBlock'] == spec['cidr'])
    ids = sorted(i['NetworkInterfaceId'] for i in interfaces)
    require(ids == sorted(ep['NetworkInterfaceIds']))
    checked = dict(spec, interfaces=ids)
    validate(checked)
    return checked, _endpoint_ingress([sg], {'CidrBlock': spec['cidr']}, set())


def candidate(aws, state, blockers):
    from native_terraform_handoff import native_ec2_vm
    group = state.get('console_security_group') or {}
    if (state.get('configuration_mode') != 'automatic' or len(blockers) != 1
            or 'consoleEndpoint' not in blockers[0] or not native_ec2_vm(state)
            or group.get('CreateAtInstall') is not True or group.get('GroupId')
            or state.get('dns_mode') != 'private'):
        return None
    try:
        subnet = state['console_subnet']
        spec = dict(blockers[0]['consoleEndpoint'], subnet=subnet['SubnetId'], cidr=subnet['CidrBlock'])
        checked, covered = inspect(aws, state['account'], state['vpc']['VpcId'], spec)
        if covered is False:
            return checked
    except (SetupError, KeyError, TypeError, ValueError, AttributeError):
        pass
    return None


def auto_plan(state):
    """Intent covers planning only. Keep old explicit choices and exports readable."""
    from resource_strategy import source
    return (state.get('resource_strategy') == 'create'
            and source(state, 'console.sg.source') == 'create'
            and state.get('_choices', {}).get('console.sg.source', 'create') == 'create')


def notice(spec):
    return tr('Route 53 endpoint {0} · Existing group {1}\nAdd one TCP 443 ingress rule from this deployment’s new Console security group only. No CIDR or public access. Uninstall removes only this rule from the endpoint. Connectivity is not yet verified.',
              spec['endpoint'], spec['group'])


def consent(spec):
    return notice(spec) + '\n\n' + tr('Use an allowed subnet if possible. Proceed only if the owner confirms exclusive endpoint use and permits a separate rule. If another tool manages ingress exclusively (such as Terraform inline ingress), ask its owner to make the change instead. Review Describe, AuthorizeSecurityGroupIngress, CreateTags and RevokeSecurityGroupIngress permissions. No change until deployment approval.')


def authorization(spec, source):
    return tr('Allow TCP 443 to {0} on {1} only from the new Console group {2}.',
              spec['endpoint'], spec['group'], source) + '\n' + tr(
        'By deploying, you confirm the owner permits a separate rule. Stop if another tool controls ingress. Removal revokes only this rule.')


def configure(root, review):
    spec = review['route53_ingress']
    validate(spec)
    require(review['generated_group'] is True and review['subnet'] == spec['subnet'])
    group = spec['group']
    ep = 'data.aws_vpc_endpoint.route53'
    sg = 'data.aws_security_group.route53'
    root['data'] = {
        'aws_vpc_endpoint': {'route53': {'id': spec['endpoint']}},
        'aws_security_group': {'route53': {'id': group}},
        'aws_network_interfaces': {'route53': {'filter': [{'name': 'group-id', 'values': [group]}]}},
    }
    arn = 'arn:aws:ec2:' + review['region'] + ':' + review['account'] + ':security-group/' + group
    ids = json.dumps(spec['interfaces'])
    tests = [
        f'{ep}.owner_id == var.ordinary.account', f'{ep}.vpc_id == var.ordinary.vpc',
        f'{ep}.service_name == "{SERVICE}"', f'{ep}.state == "available"',
        f'{ep}.vpc_endpoint_type == "Interface"', f'{ep}.private_dns_enabled', f'!{ep}.requester_managed',
        f'{sg}.arn == "{arn}"', f'{sg}.name != "default"', f'{sg}.vpc_id == var.ordinary.vpc',
        f'toset({ep}.security_group_ids) == toset(["{group}"])',
        f'toset({ep}.network_interface_ids) == toset({ids})',
        f'toset(data.aws_network_interfaces.route53.ids) == toset({ids})',
        'alltrue([for k in concat(try(keys(' + ep + '.tags), []), try(keys(' + sg + '.tags), [])) : !can(regex("^('
        + '|'.join(MANAGERS).replace('.', '[.]') + ')", lower(k)))])',
    ]
    root['resource']['aws_vpc_security_group_ingress_rule'] = {'console_https': {
        'security_group_id': group, 'referenced_security_group_id': '${aws_security_group.console.id}',
        'ip_protocol': 'tcp', 'from_port': 443, 'to_port': 443,
        'description': 'AutoMQ Console to Route 53 ' + spec['endpoint'],
        'tags': {'AutoMQDeployment': review['deployment'], 'Route53Endpoint': spec['endpoint']},
        'lifecycle': {'precondition': [{'condition': '${' + ' && '.join(tests) + '}',
            'error_message': 'Endpoint ownership, exclusive use or management changed. Stop and contact its owner.'}]},
    }}
    if review.get('storage', {}).get('source') == 'create':
        from native_storage import upstream
        upstream(root)
    root['resource']['aws_instance']['console'].setdefault('depends_on', []).append(RULE)


def check_root(directory, root):
    ordinary = json.loads((directory / 'ordinary.auto.tfvars.json').read_bytes())['ordinary']
    expected = {'resource': {'aws_instance': {'console': {}}}}
    if ordinary.get('efs') and ordinary['storage']['source'] == 'create':
        expected['resource']['aws_instance']['console']['depends_on'] = ['aws_efs_mount_target.az0']
    configure(expected, ordinary)
    require(root['data'] == expected['data'] and root['resource']['aws_instance']['console']['depends_on'] ==
            expected['resource']['aws_instance']['console']['depends_on']
            and root['resource']['aws_vpc_security_group_ingress_rule'] ==
            expected['resource']['aws_vpc_security_group_ingress_rule'])
    return ordinary


def check_plan(directory, plan, action, saved):
    from core import AWS
    from native_group_destroy import _verify_archive
    main = (directory / 'main.tf.json').read_bytes()
    root = json.loads(main)
    ordinary = check_root(directory, root)
    _verify_archive(saved, main, (directory / '.terraform.lock.hcl').read_bytes())
    require(plan['variables']['ordinary']['value'] == ordinary)
    spec = ordinary['route53_ingress']
    changes = {r['address']: r['change'] for r in plan['resource_changes']}
    rule = changes[RULE]
    attributes = rule['after' if action == 'create' else 'before']
    want = root['resource']['aws_vpc_security_group_ingress_rule']['console_https']
    for field in ('security_group_id', 'description', 'tags', 'ip_protocol', 'from_port', 'to_port'):
        require(attributes[field] == want[field])
    require(all(attributes.get(k) is None for k in ('cidr_ipv4', 'cidr_ipv6', 'prefix_list_id')))
    source = 'referenced_security_group_id'
    aws = AWS(ordinary['region'])
    checked, covered = inspect(aws, ordinary['account'], ordinary['vpc'], spec)
    require(checked == spec and attributes.get('region', ordinary['region']) == ordinary['region'])
    require(not any(k in plan for k in ('diagnostics', 'problems')))
    require(all(not row.get('module_address') and not row.get('previous_address')
                and not row['change'].get('replace_paths') for row in plan['resource_changes']))
    if action == 'create':
        require(covered is False and attributes.get(source) is None and rule['after_unknown'][source] is True)
        require(not any(rule['after_unknown'].get(k) for k in ('cidr_ipv4', 'cidr_ipv6', 'prefix_list_id')))
    else:
        original = changes['aws_security_group.console']['before']['id']
        require(re.fullmatch('sg-(?:[0-9a-f]{8}|[0-9a-f]{17})', original)
                and attributes[source] == original and original != spec['group'])
        state = json.loads((directory / 'terraform.tfstate').read_bytes())
        saved_rule, = [r for r in state['resources'] if r['type'] == RULE.split('.')[0]
                       and r['mode'] == 'managed' and r['name'] == 'console_https' and not r.get('module')]
        instance, = saved_rule['instances']
        require(re.fullmatch('sgr-(?:[0-9a-f]{8}|[0-9a-f]{17})', attributes['id']) and
                attributes.get('security_group_rule_id', attributes['id']) == attributes['id'] and
                all(instance['attributes'][k] == attributes[k] for k in ('id', source, 'security_group_id', 'tags')))
