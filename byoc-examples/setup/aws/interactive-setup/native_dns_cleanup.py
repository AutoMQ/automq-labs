"""Retire only reviewed broker A records left behind in a dedicated private zone."""
from datetime import datetime, timezone
from hashlib import sha256
from ipaddress import IPv4Address
import json
import os
import re
import subprocess

from core import AWS, SetupError
from i18n import tr
from native_private_zone import ZoneConflict, _owned, verify_live
from native_terraform_lifecycle import (CONTROL, JOURNAL, NativeError, _digest, _json, _private_regular,
                                        _runner, _state_hash, complete_plan, exact_changes,
                                        PLAN_TIMEOUT, QUERY_TIMEOUT, APPLY_TIMEOUT)


def require(ok):
    if not ok:
        raise ZoneConflict(tr('Cannot prove that the remaining DNS records belong exclusively to this Kafka cluster. Keep the zone and ask the DNS owner to check the records and CloudTrail history.'))


def _state(root, name):
    from native_terraform_bundle import _status
    stage = root / name
    status = _status(stage)
    require(status in ('installed', 'planned_destroy', 'destroyed'))
    path = stage / 'terraform.tfstate'
    current = _json(path.read_bytes())
    if status != 'destroyed':
        return current
    backup = stage / 'terraform.tfstate.backup'
    _private_regular(backup)
    old = _json(backup.read_bytes())
    require(not current['resources'] and current['lineage'] == old['lineage'] and
            current['serial'] > old['serial'] and old['version'] == current['version'] == 4)
    return old


def _resource(state, kind, name):
    resource, = [row for row in state['resources'] if row['mode'] == 'managed'
                 and row['type'] == kind and row['name'] == name and not row.get('module')]
    instance, = resource['instances']
    require(not {'deposed', 'status', 'index_key'}.intersection(instance))
    return instance['attributes']


def _role_stage(info):
    return 'workload-iam' if info.get('platform') == 'eks' else 'runtime-iam'


def _eks_role(info, state, role):
    from core import tags
    from eks import workload_identity_trust, workload_role_name
    binding = info['workloads']['cluster']
    require(info['mode'] in ('new_console', 'existing_console') and 'workload-iam' in info['eks_roots']
            and not info.get('runtime_iam') and binding['method'] in ('pod', 'irsa')
            and binding['namespace'] == info['namespace'] and role['name'] == workload_role_name(info, 'cluster-role')
            and info['context'].startswith(f"arn:aws:eks:{info['region']}:{info['account']}:cluster/")
            and role['arn'] == binding['arn'] == state['outputs']['cluster_role_arn']['value']
            and role['tags'] == {t['Key']: t['Value'] for t in tags(info['name'], 'workload')})
    expected = workload_identity_trust(info['account'], binding['namespace'], binding['serviceAccount'],
                                       binding['method'], cluster_arn=info['context'], issuer=info.get('oidc_issuer'))
    trust = _json(role['assume_role_policy'].encode())
    if binding['method'] == 'pod':
        assoc = _resource(state, 'aws_eks_pod_identity_association', 'cluster')
        require(assoc['role_arn'] == role['arn'] and assoc['cluster_name'] == info['context'].split('/')[-1]
                and assoc['namespace'] == binding['namespace'] and assoc['service_account'] == binding['serviceAccount'])
        trust['Statement'][0]['Action'] = sorted(trust['Statement'][0]['Action'])
    require(trust == expected)


def identity(root, info):
    kafka = _state(root, 'kafka')
    cluster = kafka['outputs']['instance_id']['value']
    attrs = _resource(kafka, 'automq_kafka_instance', 'kafka')
    require(re.fullmatch('kf-[a-z0-9]{8,32}', cluster) and attrs['id'] == cluster and attrs['name'] == info['name'])
    stage = _role_stage(info)
    state = _state(root, stage)
    role = _resource(state, 'aws_iam_role', 'cluster')
    require(role['unique_id'] and role['arn'] == 'arn:aws:iam::' + info['account'] + ':role/' + role['name'])
    if stage == 'workload-iam':
        _eks_role(info, state, role)
    else:
        require(role['name'] == info['runtime_iam']['names']['cluster'])
    return cluster, role


def _record(row, cluster, domain):
    require(set(row) == {'Type', 'TTL', 'ResourceRecords', 'Name'} and row['Type'] == 'A' and row['TTL'] == 60)
    entry, = row['ResourceRecords']
    address = str(IPv4Address(entry['Value']))
    name = row['Name'].rstrip('.')
    require(entry == {'Value': address} and IPv4Address(address).is_private and
            name.startswith(address.replace('.', '-') + '-') and name.endswith('-' + cluster + '.' + domain)
            and re.fullmatch('[a-z0-9-]{1,63}', name.split('.')[0]) and name.split('.', 1)[1] == domain)
    return name, address


def _audit(aws, info, zone_id, role, records):
    # Only return events for this zone. No raw CloudTrail data or addresses in diagnostics.
    created = datetime.fromisoformat(role['create_date'].replace('Z', '+00:00'))
    require(0 <= (datetime.now(timezone.utc) - created).days < 90)
    query = "{Events:Events[?contains(CloudTrailEvent, '" + zone_id + "')],NextToken:NextToken}"
    args = ['--lookup-attributes', 'AttributeKey=EventName,AttributeValue=ChangeResourceRecordSets',
            '--start-time', role['create_date'], '--no-paginate', '--max-results', '50', '--query', query]
    evidence = {key: [] for key in records}
    cursor = []
    for _ in range(10):
        page = aws.read('cloudtrail', 'lookup-events', *args, *cursor)
        for event in page['Events']:
            data = _json(event['CloudTrailEvent'])
            params = data.get('requestParameters') or {}
            if params.get('hostedZoneId', '').split('/')[-1] != zone_id or data.get('errorCode'):
                continue
            for change in params['changeBatch']['changes']:
                rr = change['resourceRecordSet']
                key = rr['name'].rstrip('.')
                if key not in records:
                    continue
                actor = data['userIdentity']
                require(data['eventSource'] == 'route53.amazonaws.com' and data['recipientAccountId'] == info['account']
                        and actor['type'] == 'AssumedRole' and actor['principalId'].split(':')[0] == role['unique_id']
                        and actor['sessionContext']['sessionIssuer']['arn'] == role['arn']
                        and change['action'] in ('CREATE', 'UPSERT', 'DELETE')
                        and rr['type'] == 'A' and rr['tTL'] == 60
                        and rr['resourceRecords'] == [{'value': records[key]}])
                evidence[key].append((event['EventId'], change['action']))
        if not page.get('NextToken'):
            break
        cursor = ['--next-token', page['NextToken']]
    else:
        require(False)
    for entries in evidence.values():
        # This broker publishes with CREATE and DELETE. An overwrite or a
        # balanced history cannot prove the owner of a currently live record.
        actions = [a for _, a in entries]
        require('UPSERT' not in actions and actions.count('CREATE') == actions.count('DELETE') + 1)
    return {key: sorted(entries) for key, entries in evidence.items()}


def check_receipt(root, has_records):
    stage = root / 'dns' / CONTROL / 'dns-records'
    if not os.path.lexists(stage):
        return
    require(not stage.is_symlink() and stage.is_dir())
    journal = stage / JOURNAL
    if not os.path.lexists(journal):
        require(_state_hash(stage) is None and not os.path.lexists(stage / 'terraform.tfstate.backup'))
        return
    _private_regular(journal)
    saved = _json(journal.read_bytes())
    if saved.get('stage') != ('imported' if has_records else 'destroyed'):
        raise ZoneConflict(tr('DNS record cleanup is unconfirmed or records have reappeared. Keep the zone and verify the dns-records journal and Route 53 before retrying.'))
    require(_state_hash(stage) and _state_hash(stage) == saved['state_sha256']
            and re.fullmatch('plan-[0-9a-f]{32}[.]tfplan', saved['plan_file'])
            and _digest(stage / saved['plan_file'], private=True) == saved['plan_sha256'])


def inspect_records(root, info, *, vacant=False, active=False):
    zone_id = _owned(root / 'dns', info)
    rows = verify_live(info, zone_id, inspect_records=True)
    check_receipt(root, bool(rows))
    snapshot = sorted(json.dumps(row, sort_keys=True) for row in rows)
    if not rows:
        return zone_id, {}, snapshot
    try:
        if _role_stage(info) == 'workload-iam':
            managed = 'workload-iam' in info.get('eks_roots', {}) and 'cluster' in info.get('workloads', {})
        else:
            managed = 'cluster' in info.get('runtime_iam', {}).get('names', {})
        if active and not managed:
            # External identities are not eligible. Kafka may still remove its own records.
            return zone_id, {}, snapshot
        cluster, role = identity(root, info)
        domain = info['private_zone']['name']
        if active:
            # Console removes the bootstrap CNAME and numbered nodes. Keep
            # them in the review snapshot but never import either kind.
            bootstrap = cluster + '.' + domain
            rows = [row for row in rows if not (
                (row['Type'] == 'A' and re.fullmatch(r'[0-9]+-' + re.escape(bootstrap), row['Name'].rstrip('.')))
                or (info.get('platform') == 'eks' and row['Type'] == 'CNAME' and row['Name'].rstrip('.') == bootstrap))]
            if not rows:
                return zone_id, {}, snapshot
        records = dict(_record(row, cluster, domain) for row in rows)
        require(len(records) == len(rows))
        audit = _audit(AWS('us-east-1'), info, zone_id, role, records)
        if vacant:
            result = AWS(info['region']).read('ec2', 'describe-network-interfaces', '--filters',
                         'Name=vpc-id,Values=' + info['vpc'], 'Name=addresses.private-ip-address,Values=' +
                         ','.join(sorted(set(records.values()))))
            if result['NetworkInterfaces'] != [] or result.get('NextToken'):
                raise ZoneConflict(tr('A broker address may still be in use. Keep the private zone. Check the network interfaces before retrying.'))
        return zone_id, {name: (ip, audit[name]) for name, ip in records.items()}, snapshot
    except ZoneConflict:
        raise
    except SetupError:
        if active:
            # No authorization to import any records. Final zone checks
            # still require a complete list containing only NS and SOA.
            return zone_id, {}, snapshot
        raise ZoneConflict(tr('Cannot verify DNS ownership. Check CloudTrail lookup and EC2 network interface read access. No records were removed.')) from None
    except (KeyError, ValueError, TypeError, AttributeError, OSError, NativeError):
        require(False)


def _template(info, zone_id, rows):
    from native_terraform_foundation import VERSION
    records, imports = {}, []
    for name, (ip, _) in sorted(rows.items()):
        label = 'broker_' + sha256(name.encode()).hexdigest()[:24]
        records[label] = dict(zone_id=zone_id, name=name, type='A', ttl=60, records=[ip], allow_overwrite=False)
        imports.append(dict(to='aws_route53_record.' + label, id=zone_id + '_' + name + '_A'))
    return {'terraform': dict(required_providers=dict(aws=dict(source='hashicorp/aws', version='= ' + VERSION))),
            'provider': {'aws': dict(region=info['region'], allowed_account_ids=[info['account']])},
            'resource': {'aws_route53_record': records}, 'import': imports}


def check_records_plan(plan, template, importing):
    from native_deployment_review import unknown
    expected = template['resource']['aws_route53_record']
    require(complete_plan(plan) and plan.get('applyable') is True
            and not plan.get('checks') and not plan.get('output_changes'))
    changes = plan['resource_changes']
    require(exact_changes(changes, {'aws_route53_record.' + label for label in expected}))
    for row in changes:
        match = expected[row['name']]
        key = match['zone_id'] + '_' + match['name'] + '_A'
        c = row['change']
        require(row['type'] == 'aws_route53_record'
                and row['provider_name'] == 'registry.terraform.io/hashicorp/aws'
                and row['address'] == 'aws_route53_record.' + row['name'])
        require(c['actions'] == (['no-op'] if importing else ['delete'])
                and c.get('importing') == (dict(id=key) if importing else None)
                and not c.get('replace_paths') and not c.get('generated_config')
                and not unknown(c.get('after_unknown', {})))
        values = c['before']
        require(values['id'].rstrip('.') == key and values['name'].rstrip('.') == match['name']
                and all(values[k] == match[k] for k in ('type', 'ttl', 'zone_id', 'records'))
                and not any(values.get(k) for k in ('allow_overwrite', 'set_identifier', 'alias',
                                                    'health_check_id', 'multivalue_answer_routing_policy'))
                and c['after'] == (values if importing else None))


def _apply_records(root, info, zone_id, rows, recheck, ui):
    """Separate state for exact record imports. Never import a zone or change its protections."""
    from native_terraform_ec2_bootstrap import _write_private
    from native_terraform_lifecycle import _write_journal, _control
    from wizard_diagnostics import terraform_step
    from uuid import uuid4
    dns = root / 'dns'
    stage = _control(dns) / 'dns-records'
    stage.mkdir(mode=0o700, exist_ok=True)
    _private_regular(stage.parent / "journal.json")
    require(not stage.is_symlink() and stage.stat().st_uid == os.getuid() and not stage.stat().st_mode & 0o077)
    template = _template(info, zone_id, rows)
    config = stage / 'main.tf.json'
    lock = stage / '.terraform.lock.hcl'
    source_lock = dns / lock.name
    if not os.path.lexists(lock):
        with lock.open('xb') as stream:
            os.chmod(lock, 0o600)
            stream.write(source_lock.read_bytes())
    _write_private(config, template)
    pins = (_digest(config, private=True), _digest(source_lock), sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest())
    journal = stage / JOURNAL

    def guard():
        data = stage / '.terraform'
        require(not data.is_symlink() and not os.path.lexists(data / 'terraform.tfstate')
                and not os.path.lexists(data / 'environment') and not os.path.lexists(stage / 'terraform.tfstate.d'))
        require(_digest(config, private=True) == pins[0] and _digest(lock, private=True) == pins[1]
                and {p.name for p in stage.iterdir() if p.name.endswith(('.tf', '.tf.json', '.tfvars', '.tfvars.json'))}
                == {config.name})
    guard()
    run = _runner(stage, stage)
    run(['init', '-input=false', '-backend=false', '-lockfile=readonly', '-no-color',
         '-plugin-dir=' + str(dns / '.terraform/providers')], PLAN_TIMEOUT)
    state = _state_hash(stage)
    check_receipt(root, True)
    if state:
        require(_json(journal.read_bytes())['pins'] == list(pins))
    for importing in ([True, False] if not state else [False]):
        guard()
        file = stage / ('plan-' + uuid4().hex + '.tfplan')
        options = ['-input=false', '-no-color', '-lock-timeout=30s']
        terraform_step(stage, 'plan')
        run(['plan', *options, '-out=' + str(file)] + ([] if importing else ['-destroy']), PLAN_TIMEOUT)
        digest = _digest(file, private=True)
        plan = _json(run(['show', '-json', str(file)], QUERY_TIMEOUT))
        check_records_plan(plan, template, importing)
        ui.explain(tr('Terraform verified {0} broker A records · Import only, no DNS changes.', len(rows))
                   if importing else tr('Terraform verified deletion of {0} reviewed broker A records only.', len(rows)))
        recheck()
        guard()
        require(_json(run(['show', '-json', str(file)], QUERY_TIMEOUT)) == plan
                and _digest(file, private=True) == digest and _state_hash(stage) == state)
        receipt = dict(pins=pins, plan_sha256=digest, plan_file=file.name)
        _write_journal(stage, dict(receipt, stage='uncertain', state_sha256=state))
        terraform_step(stage, 'apply', 'uncertain')
        run(['apply', *options, str(file)], APPLY_TIMEOUT)
        state = _state_hash(stage)
        addresses = sorted(run(['state', 'list'], QUERY_TIMEOUT).decode().splitlines())
        require(state and addresses == (sorted(r['address'] for r in plan['resource_changes']) if importing else []))
        _write_journal(stage, dict(receipt, stage='imported' if importing else 'destroyed', state_sha256=state))
        check_receipt(root, importing)
    terraform_step(stage, 'state', 'destroyed')


def retire_records(ui, review):
    """Only after dependents are gone. Records deleted by Kafka itself need no action."""
    from native_terraform_bundle import _status
    root, info = review.root, review.info
    require(review.confirmed and not review.preview and review.pending[0] == 'dns')
    ui.explain(tr('Checking remaining broker A records, CloudTrail ownership and network interface use.'))

    def remaining():
        review.check()
        require(_status(root / 'kafka') == 'destroyed' and _status(root / _role_stage(info)) == 'destroyed')
        zone_id, rows, _ = inspect_records(root, info, vacant=True)
        require(zone_id == review.zone_id and all(review.records.get(key) == value for key, value in rows.items()))
        return rows
    rows = remaining()
    if rows:
        def recheck():
            require(remaining() == rows)
        try:
            _apply_records(root, info, review.zone_id, rows, recheck, ui)
        except (NativeError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            raise ZoneConflict(tr('Terraform did not confirm broker record cleanup. Keep the zone. Check the dns-records journal, the original provider and Route 53 permissions before retrying.')) from None
    check_receipt(root, False)
    verify_live(info, review.zone_id, deleting=True)
