"""An isolated, VPC-bound Terraform dependency. Never import or force-delete DNS."""
from hashlib import sha256
import json
import re

from core import AWS, SetupError, TEMPLATES, render
from i18n import tr
from manual_resource_values import dns_name
from native_terraform_foundation import VERSION

KIND = 'native_kafka_private_zone'
ADDRESS = 'aws_route53_zone.kafka'


class ZoneConflict(SetupError):
    pass


def validate_name(value):
    name = dns_name(value).rstrip('.')
    if ('.' not in name or len(name) > 240 or re.fullmatch('[0-9.]+', name)
            or name.endswith(('.amazonaws.com', '.amazonaws.com.cn')) or name in ('amazonaws.com', 'amazonaws.com.cn')):
        raise SetupError(tr('Use a dedicated private domain with at least two labels, such as kafka.example.internal.'))
    return name


def statement(part, identifier):
    module, token = {'cluster': ('TlsDns', '<zone-id>'), 'console': ('dns-private', '<private-zone-id>')}[part]
    template = json.loads((TEMPLATES / (part + '-policy-modules.json')).read_text())[module]
    row, = render(template['Statement'], {token: identifier})
    return row


def _text(value):
    return json.dumps(value, sort_keys=True, indent=2) + '\n'


def _spec(zone, info):
    if (validate_name(zone['name']) != zone['name'] or not re.fullmatch('[0-9a-f]{32}', zone['owner'])
            or not re.fullmatch('vpc-(?:[a-f0-9]{8}|[a-f0-9]{17})', info['vpc'])
            or not re.fullmatch('[a-z]{2}(?:-[a-z]+)+-[0-9]+', info['region'])
            or not re.fullmatch('[0-9]{12}', info['account'])):
        raise ValueError('Invalid DNS target')
    return dict(name=zone['name'], force_destroy=False,
                tags={'AutoMQDeployment': zone['owner']},
                vpc=[dict(vpc_id=info['vpc'], vpc_region=info['region'])])


def export(root, state, info):
    from native_terraform_bundle import _write
    from native_terraform_lifecycle import _digest
    source = state['zone']
    if (state['_choices']['kafka.zone.source'] != 'terraform' or set(source) != {'Name', 'terraform_owner'}
            or state['dns_mode'] != 'private' or info['mode'] == 'direct_eks'):
        raise ValueError('Unexpected DNS source')
    zone = dict(name=source['Name'].rstrip('.'), owner=source['terraform_owner'])
    resource = _spec(zone, info)
    ref = '${aws_route53_zone.kafka.zone_id}'
    config = dict(
        terraform=dict(required_version='>= 1.9.0, < 2.0.0', required_providers={
            'aws': dict(source='hashicorp/aws', version='= ' + VERSION)}),
        provider={'aws': dict(region=info['region'], allowed_account_ids=[info['account']])},
        variable={'ordinary': dict(type='any', nullable=False)},
        resource={'aws_route53_zone': {'kafka': resource}},
        output=dict(zone_id=dict(value=ref), zone_name=dict(value='${aws_route53_zone.kafka.name}'),
                    **{part + '_dns_policy': dict(value=dict(Version='2012-10-17', Statement=[statement(part, ref)]))
                       for part in ('console', 'cluster')}))
    directory = root / 'dns'
    directory.mkdir(mode=0o700)
    files = {'main.tf.json': _text(config), 'ordinary.auto.tfvars.json': _text(dict(ordinary=zone)),
             'README.md': instructions(info) + '\n'}
    manifest = dict(schema_version=1, kind=KIND, provider_version=VERSION, owned_resource=ADDRESS,
                    required_external_inputs=[], status='requires_prepared_target',
                    file_sha256={k: sha256(v.encode()).hexdigest() for k, v in files.items()})
    for path, content in files.items():
        _write(directory / path, content)
    _write(directory / 'manifest.json', _text(manifest))
    info['private_zone'] = dict(zone, manifest_sha256=_digest(directory / 'manifest.json'))


def instructions(info):
    return tr('Create one billable Route 53 private zone for VPC {0}. Reject duplicate names. Check parent and child zones for shadowing before deployment. Never import an existing zone. Check zone_name and zone_id. For external Console and Kafka roles, have the administrator review console_dns_policy and cluster_dns_policy respectively for this exact ID before proceeding. The zone does not provide Route 53 API connectivity.', info['vpc']) + '\n\n' + tr('Remove DNS last. Verify the original ID, ownership tag and sole VPC association. Stop if anything except the original NS and SOA remains, or ownership is uncertain. Never force deletion.')


def bound(root, info):
    from native_terraform_lifecycle import _package, _json
    child = root / 'dns'
    if 'private_zone' not in info:
        if child.exists() or child.is_symlink():
            raise ValueError('Unexpected DNS stage')
        return
    zone = info['private_zone']
    if (child.is_symlink() or _package(child) != (ADDRESS, zone['manifest_sha256'])
            or _json((child / 'main.tf.json').read_bytes())['resource']['aws_route53_zone']['kafka'] != _spec(zone, info)
            or _json((root / 'kafka/inputs.example.json').read_bytes())['prepared_compute_specs']['dns_zone'] is not None):
        raise ValueError('DNS deployment changed')


def _attributes(values, info):
    spec = _spec(info['private_zone'], info)
    if (not isinstance(values.get('name'), str) or values['name'].rstrip('.') != spec['name'] or values['force_destroy'] is not False
            or values['tags'] != spec['tags'] or values['vpc'] != spec['vpc']
            or values.get('delegation_set_id')):
        raise ValueError('Unexpected DNS plan or association')


def _owned(child, info):
    from native_terraform_lifecycle import STATE, _json
    state = _json((child / STATE).read_bytes())
    row, = state['resources']
    instance, = row['instances']
    values = instance['attributes']
    _attributes(values, info)
    identifier = values['zone_id']
    for key in ('zone_id', 'zone_name'):
        output = state['outputs'][key]
        if output.get('sensitive', False) is not False or output.get('type') != 'string':
            raise ValueError('Unexpected private zone output')
    if (state['version'] != 4 or row['mode'] != 'managed' or row.get('module') or row['type'] + '.' + row['name'] != ADDRESS
            or {'deposed', 'status', 'index_key'}.intersection(instance) or not re.fullmatch('Z[A-Z0-9]+', identifier)
            or values['id'] != identifier or state['outputs']['zone_id']['value'] != identifier
            or state['outputs']['zone_name']['value'].rstrip('.') != info['private_zone']['name']):
        raise ValueError('Unverified private zone')
    return identifier


def installed(root, info):
    from native_terraform_bundle import _status
    bound(root, info)
    if _status(root / 'dns') != 'installed':
        raise ValueError('DNS stage not installed')
    return _owned(root / 'dns', info)


def check_plan(child, plan, action, *, archived=False):
    from native_terraform_delivery import load
    info = load(child.parent)
    zone = info['private_zone']
    change = plan['resource_changes'][0]['change']
    values = change['after' if action == 'create' else 'before']
    _attributes(values, info)
    if child.name != 'dns' or plan['variables']['ordinary']['value'] != dict(name=zone['name'], owner=zone['owner']):
        raise ValueError('Unverified DNS inputs')
    if action == 'create':
        from native_deployment_review import unknown
        mask = change.get('after_unknown', {})
        if not isinstance(mask, dict) or any(unknown(mask.get(k, False)) for k in _spec(zone, info)):
            raise ValueError('Unresolved private zone or VPC')
        if change.get('before') is not None or values.get('zone_id') or values.get('id'):
            raise ValueError('Unexpected existing DNS identifier')
        if archived:
            verify_live(info, _owned(child, info))
        else:
            check_conflict(None, info)
    elif action == 'delete':
        if change.get('after') is not None or values['zone_id'] != _owned(child, info) or values['id'] != values['zone_id']:
            raise ValueError('DNS ownership changed')
        verify_live(info, values['zone_id'], deleting=True)


def conflicts(name, rows):
    overlap = []
    for row in rows:
        other = row['Name'].lower().rstrip('.')
        if name == other:
            raise ZoneConflict(tr('A private zone with this name already exists. Go back to reuse it or choose a different name.'))
        if other.endswith('.' + name) or name.endswith('.' + other):
            overlap.append(other)
    return sorted(set(overlap))


def check_conflict(ui, info):
    name = info['private_zone']['name']
    result = AWS(info['region']).read('route53', 'list-hosted-zones-by-vpc', '--vpc-id', info['vpc'],
                                      '--vpc-region', info['region'])
    overlap = conflicts(name, result['HostedZoneSummaries'])
    if overlap and ui is not None:
        ui.explain(tr('Overlapping zones: {0}. The most specific zone wins. Check for records that would stop resolving before you confirm.', ', '.join(overlap)))


def verify_live(info, identifier, *, deleting=False, inspect_records=False):
    aws = AWS(info['region'])
    zone = info['private_zone']
    response = aws.read('route53', 'get-hosted-zone', '--id', identifier)
    hosted = response['HostedZone']
    tags = aws.read('route53', 'list-tags-for-resource', '--resource-type', 'hostedzone',
                    '--resource-id', identifier)['ResourceTagSet']
    if (hosted['Id'].split('/')[-1] != identifier or hosted['Config']['PrivateZone'] is not True
            or hosted['Name'].rstrip('.') != zone['name'] or hosted.get('LinkedService')
            or response['VPCs'] != [dict(VPCId=info['vpc'], VPCRegion=info['region'])]
            or tags['ResourceId'] != identifier or tags['Tags'] != [dict(Key='AutoMQDeployment', Value=zone['owner'])]):
        raise ZoneConflict(tr('Cannot confirm the original private zone, VPC or owner. Keep the zone and check the DNS stage.'))
    if deleting or inspect_records:
        result = aws.read('route53', 'list-resource-record-sets', '--hosted-zone-id', identifier, '--no-paginate')
        records = result.get('ResourceRecordSets')
        if (result.get('IsTruncated') is not False or any(k.startswith('Next') for k in result)
                or type(records) is not list or hosted['ResourceRecordSetCount'] != len(records)):
            raise ZoneConflict(tr('The Route 53 record list is incomplete or changed. Keep the zone and retry from the original folder after checking all pages.'))
        defaults = [r for r in records if r['Name'].rstrip('.') == zone['name'] and r['Type'] in ('NS', 'SOA')]
        if sorted(r['Type'] for r in defaults) != ['NS', 'SOA']:
            raise ZoneConflict(tr('Cannot confirm the original NS and SOA records. Keep the zone and check Route 53.'))
        extra = [r for r in records if r not in defaults]
        if deleting and extra:
            raise ZoneConflict(tr('The private zone has {0} additional records. Keep it until the DNS owner verifies their use, then retry --cleanup-from.', len(extra)))
        return extra
