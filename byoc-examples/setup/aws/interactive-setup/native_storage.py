"""Retained storage and disposable mount targets for native deployments."""
from hashlib import sha256
import json
import re

from i18n import tr
from candidate_filter import coverage
from templates import console_efs as efs

EFS = ['aws_efs_access_point.data', 'aws_efs_file_system.data']
EBS = ['aws_ebs_volume.console_data']
VOLUME = ['helm_release.volume', 'helm_release.kafka']


def mounts(count):
    return [f'aws_efs_mount_target.az{i}' for i in range(count)] + ['aws_security_group.mount']


KINDS = {'retained_efs': EFS, 'retained_ebs': EBS,
         **{f'efs_network_{n}': mounts(n) for n in (1, 2, 3)}}


def check_access(plan, read, identifier):
    zones = {row['zone']: i for i, row in enumerate(plan['subnets'])}
    for target in efs.check_targets(plan, efs.targets(read, identifier)):
        zone = target['AvailabilityZoneName']
        if zone not in zones:
            continue
        ids = read('efs', 'describe-mount-target-security-groups', '--mount-target-id',
                   target['MountTargetId'])['SecurityGroups']
        efs.require(bool(ids), 'Cannot verify EFS security groups in {0}.', zone)
        groups = read('ec2', 'describe-security-groups', '--group-ids', *ids)['SecurityGroups']
        rules = [r for g in groups if g['VpcId'] == plan['vpc'] for r in g['IpPermissions']]
        sources = [plan.get('securityGroup'), plan.get('clientCidrs', [None] * len(zones))[zones[zone]]]
        efs.require(any(src and coverage(rules, 2049, src)[1] for src in sources),
                    'Cannot confirm TCP 2049 from the selected nodes in {0}.', zone)


def retained(key):
    # Only these non-sensitive outputs cross roots. Terraform must fail on a missing
    # or malformed upstream state, including during a later independent plan.
    pattern = {'file_system_id': 'fs', 'access_point_id': 'fsap', 'data_volume_id': 'vol'}[key]
    return '${regex("^' + pattern + '-[0-9a-f]{17}$", data.terraform_remote_state.storage.outputs.' + key + ')}'


LOCAL = {'storage': {'backend': 'local', 'config': {'path': '${path.module}/../storage/terraform.tfstate'}}}


def upstream(cfg):
    cfg.setdefault('data', {})['terraform_remote_state'] = LOCAL


def binding(plan):
    if plan['source'] == 'create':
        return retained('file_system_id'), retained('access_point_id')
    fs, ap = plan['fileSystemId'], plan['accessPointId']
    if plan['source'] != 'existing' or not re.fullmatch(efs.FILE_SYSTEM, fs) or not re.fullmatch(efs.ACCESS_POINT, ap):
        raise ValueError('Invalid EFS identity')
    return fs, ap


def network(plan, source):
    rows = plan['subnets']
    if (not 1 <= len(rows) <= 3 or len({row['zone'] for row in rows}) != len(rows)
            or len({row['id'] for row in rows}) != len(rows)
            or not all(re.fullmatch('subnet-[a-f0-9]+', row['id']) for row in rows)
            or not re.fullmatch('vpc-[a-f0-9]+', plan['vpc'])
            or not (source == '${aws_security_group.console.id}' or re.fullmatch(efs.SECURITY_GROUP, source))):
        raise ValueError('Unverified EFS network')
    return {'aws_security_group': {'mount': {
        'vpc_id': plan['vpc'], 'name_prefix': 'automq-efs-', 'tags': {tag['Key']: tag['Value'] for tag in efs.tags(plan)},
        'ingress': [dict(protocol='tcp', from_port=2049, to_port=2049, security_groups=[source], cidr_blocks=[],
                         ipv6_cidr_blocks=[], description="", prefix_list_ids=[], **{"self": False})]}},
        'aws_efs_mount_target': {f'az{i}': dict(file_system_id=retained('file_system_id'),
                                               subnet_id=row['id'], security_groups=['${aws_security_group.mount.id}'])
                                 for i, row in enumerate(rows)}}


def _root(root, info, kind, resources, outputs):
    from native_terraform_foundation import VERSION
    from native_terraform_bundle import _write
    from native_terraform_lifecycle import _digest
    name = 'storage' if kind.startswith('retained_') else 'mounts'
    directory = root / name
    directory.mkdir(mode=0o700)
    cfg = {'terraform': {'required_version': '>= 1.9.0, < 2.0.0',
                          'required_providers': {'aws': {'source': 'hashicorp/aws', 'version': '= ' + VERSION}}},
           'provider': {'aws': {'region': info['region'], 'allowed_account_ids': [info['account']]}},
           'variable': {'ordinary': {'type': 'any', 'nullable': False}}, 'resource': resources,
           'output': {key: {'value': value} for key, value in outputs.items()}}
    if name == 'mounts':
        upstream(cfg)
    for file, value in [('main.tf.json', cfg), ('ordinary.auto.tfvars.json', {'ordinary': info['storage']})]:
        _write(directory / file, json.dumps(value, indent=2, sort_keys=True) + '\n')
    _write(directory / 'README.md', notice(info) + '\n')
    manifest = dict(schema_version=1, kind=kind, provider_version=VERSION, owned_resource=KINDS[kind],
                    required_external_inputs=[], status='requires_prepared_target',
                    file_sha256={f: _digest(directory / f) for f in ('main.tf.json', 'ordinary.auto.tfvars.json', 'README.md')})
    _write(directory / 'manifest.json', json.dumps(manifest, sort_keys=True, indent=2) + '\n')
    info['storage_roots'][name] = _digest(directory / 'manifest.json')


def export(root, state, info):
    direct = info['mode'] == 'direct_eks'
    plan = (state.get('software_efs') if state.get('software_fs') == 'efs' else None) if direct else (
        state.get('console_efs') if info['mode'] == 'new_console' else None)
    if not plan:
        if info['mode'] == 'new_console' and info['platform'] == 'ec2' and state.get('retain_console_volume'):
            from core import tags
            info['storage'] = dict(source='create', kind='ebs', zone=state['console_subnet']['AvailabilityZone'])
            info['storage_roots'] = {}
            volume = dict(availability_zone=info['storage']['zone'], size=20, type='gp3', encrypted=True,
                          tags={r['Key']: r['Value'] for r in tags(state['name'], 'console-data')},
                          lifecycle={'prevent_destroy': True})
            _root(root, info, 'retained_ebs', {'aws_ebs_volume': {'console_data': volume}},
                  dict(data_volume_id='${aws_ebs_volume.console_data.id}'))
        return
    binding(plan)
    info['storage'] = plan
    info['storage_roots'] = {}
    if plan['source'] == 'existing':
        return
    tags = {tag['Key']: tag['Value'] for tag in efs.tags(plan)}
    guard = {'prevent_destroy': True}
    fs = dict(encrypted=True, performance_mode='generalPurpose', tags=tags, lifecycle=guard)
    if direct:
        fs.update(throughput_mode='provisioned', provisioned_throughput_in_mibps=plan['throughput'])
    ap = dict(file_system_id='${aws_efs_file_system.data.id}', tags=tags, lifecycle=guard,
              posix_user=dict(uid=1000, gid=1000),
              root_directory=dict(path='/wal' if direct else '/console',
                                  creation_info=dict(owner_uid=1000, owner_gid=1000, permissions='0700')))
    _root(root, info, 'retained_efs', {'aws_efs_file_system': {'data': fs}, 'aws_efs_access_point': {'data': ap}},
          dict(file_system_id='${aws_efs_file_system.data.id}', access_point_id='${aws_efs_access_point.data.id}'))
    if info['platform'] == 'eks':
        _root(root, info, 'efs_network_' + str(len(plan['subnets'])), network(plan, plan['securityGroup']), dict(group_id='${aws_security_group.mount.id}'))


def notice(info):
    plan = info['storage']
    if plan.get('kind') == 'ebs':
        return tr('Keep terraform/storage and its state. Uninstall detaches the encrypted 20 GiB data volume. Storage charges continue.')
    if plan['source'] == 'existing':
        return tr('Existing EFS and access point stay with their owner. Verify TCP 2049 in every selected zone before deployment.')
    return tr('Encrypted EFS · TCP 2049 only from {0}. Uninstall removes dedicated mount targets and their group. Keep terraform/storage and its state. The file system and access point remain billable.',
              plan.get('securityGroup') or tr('Dedicated Console security group'))


def volume_id(root):
    from native_terraform_delivery import load
    check(root, load(root), installed=True)
    return json.loads((root / 'storage/terraform.tfstate').read_bytes())['outputs']['data_volume_id']['value']


def check(root, info, *, installed=False):
    from native_terraform_lifecycle import _package, _json
    from native_terraform_bundle import _status
    if info.get('mode') == 'direct_eks' and 'storage' in info:
        stage = root / 'kafka'
        check_helm_files(stage, _json((stage / 'ordinary.auto.tfvars.json').read_bytes()),
                         _json((stage / 'main.tf.json').read_bytes()))
    for name, digest in info.get('storage_roots', {}).items():
        stage = root / name
        if stage.is_symlink() or _package(stage)[1] != digest:
            raise ValueError('Storage package changed')
        if installed and name == 'storage':
            if _status(stage) != 'installed':
                raise ValueError('Storage not installed')
            state = _json((stage / 'terraform.tfstate').read_bytes())
            ids = {}
            for row in state['resources']:
                instance, = row['instances']
                if row['type'] in ids or instance.get('status') or instance.get('deposed'):
                    raise ValueError('Unconfirmed storage state')
                ids[row['type']] = instance['attributes']['id']
            fields = ([('data_volume_id', 'aws_ebs_volume')] if info['storage'].get('kind') == 'ebs' else
                      [('file_system_id', 'aws_efs_file_system'), ('access_point_id', 'aws_efs_access_point')])
            if set(ids) != {kind for _, kind in fields}:
                raise ValueError('Unexpected retained resources')
            for key, kind in fields:
                if (ids[kind] != state['outputs'][key]['value'] or
                        not re.fullmatch({'data_volume_id': 'vol', 'file_system_id': 'fs', 'access_point_id': 'fsap'}[key]
                                         + '-[0-9a-f]{17}', ids[kind])):
                    raise ValueError('Storage binding changed')


def console_volume(chart, values, sc, plan, namespace):
    from core import write_private
    if not plan:
        # Helm supplies its own release ownership labels.
        sc['metadata']['labels'].pop('app.kubernetes.io/managed-by', None)
        obj = sc
    else:
        fs, ap = binding(plan)
        if plan['source'] == 'create':
            fs, ap = '{{ required "file system" .Values.efsId }}', '{{ required "access point" .Values.efsPoint }}'
        obj = efs.persistent_volume(values['persistence']['volumeName'], namespace, fs, ap)
    import yaml
    write_private(chart / 'templates/console-storage.yaml', yaml.safe_dump(obj, width=512))


def helm_values(plan):
    fs, ap = binding(plan)
    return '${jsonencode({efsId=' + fs[2:-1] + ',efsPoint=' + ap[2:-1] + '})}'


def check_helm_files(stage, values, cfg):
    from native_group_destroy import _require
    from native_terraform_console_package import chart_hashes
    from native_terraform_lifecycle import _digest
    ordinary = values['ordinary']
    if stage.name == 'console':
        _require(values['reviewed_chart_path'] == '../../state/console/console-chart'
                 and values['reviewed_values_path'] == '../../state/console/console-values.json'
                 and chart_hashes(stage / values['reviewed_chart_path']) == ordinary['chart_files']
                 and 'templates/console-storage.yaml' in ordinary['chart_files'])
        digest = ordinary['values_sha256']
    else:
        _require(values['reviewed_values_path'] == '../../helm/values.json')
        digest = values['reviewed_values_sha256']
        hashes = json.dumps(chart_hashes(stage / 'volume'))
        namespace = json.dumps(values['namespace'])
        _require(cfg['resource']['helm_release']['volume']['lifecycle']['precondition'][0]['condition']
                 == volume_condition(namespace, hashes))
    _require(_digest(stage / values['reviewed_values_path']) == digest)


def volume_condition(namespace, hashes):
    return ('${var.namespace == ' + namespace
            + ' && {for f in fileset("${path.module}/volume","**"): f => filesha256("${path.module}/volume/${f}")} == '
            + hashes + '}')


def wal_volume(stage, plan, namespace, claim):
    """Bind a dedicated static claim before the unmodified upstream Kafka chart."""
    from native_terraform_bundle import _write
    from native_terraform_lifecycle import _digest
    from native_terraform_console_package import chart_hashes
    import yaml
    chart = stage / 'volume'
    chart.mkdir(mode=0o700)
    (chart / 'templates').mkdir(mode=0o700)
    _write(chart / 'Chart.yaml', 'apiVersion: v2\nname: automq-wal\nversion: 1.0.0\n')
    name = 'wal-' + sha256((namespace + '/' + claim).encode()).hexdigest()[:20]
    pv = efs.persistent_volume(name, namespace, '{{ .Values.efsId }}', '{{ .Values.efsPoint }}')
    pv['spec']['claimRef']['name'] = claim
    pvc = dict(apiVersion='v1', kind='PersistentVolumeClaim', metadata=dict(name=claim, namespace=namespace),
               spec=dict(storageClassName='', volumeName=name, accessModes=['ReadWriteMany'],
                         resources=dict(requests=dict(storage='20Gi'))))
    _write(chart / 'templates/wal.yaml', yaml.safe_dump_all([pv, pvc]))
    cfg = json.loads((stage / 'main.tf.json').read_text())
    if plan['source'] == 'create':
        upstream(cfg)
    releases = cfg['resource']['helm_release']
    releases['kafka']['depends_on'] = ['helm_release.volume']
    values = helm_values(plan) if plan['source'] == 'create' else json.dumps(dict(zip(('efsId', 'efsPoint'), binding(plan))))
    hashes = json.dumps(chart_hashes(chart))
    releases['volume'] = dict(name=name, namespace=namespace, chart='${path.module}/volume', values=[values], wait=True,
        lifecycle={'precondition': [{'condition': volume_condition(json.dumps(namespace), hashes),
                                         'error_message': 'Restore the reviewed volume chart and namespace.'}]})
    manifest = json.loads((stage / 'manifest.json').read_text())
    manifest.update(kind='native_helm_with_volume', owned_resource=VOLUME)
    # Only called on the newly generated stage, before signing the bundle.
    (stage / 'main.tf.json').write_text(json.dumps(cfg, indent=2) + '\n')
    (stage / 'README.md').write_text(tr('Terraform binds the dedicated static WAL claim before Kafka. Do not reuse a claim name. The EFS data remains after removal.') + '\n')
    for file in ('main.tf.json', 'README.md'):
        manifest['file_sha256'][file] = _digest(stage / file)
    (stage / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
