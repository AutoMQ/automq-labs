"""Operator reconciliation for the initial EC2 Kafka create.

A matching local attempt can identify what to investigate. It can never
establish that Console rejected the POST or authorize another apply.
"""
from contextlib import ExitStack, contextmanager
from datetime import datetime
import re
from hashlib import sha256
import json

from configuration_checkpoint import locked
from core import SetupError
from deployment_operation import NATIVE_CLAIM
from i18n import tr
from native_terraform_lifecycle import (
    CONTROL, JOURNAL, STATE, MAX_JSON, NativeError, _digest, _exists, _json,
    _match_record, _package, _private_regular, _read_journal, _state_hash,
)
from verification_runners import require
from wizard_diagnostics import FILENAME


def _upstream(info):
    return ('data', *(('dns',) if 'private_zone' in info else ()), 'cluster-sg', 'runtime-iam', 'console',
            *(('console-init',) if info.get('console_init_sha256') else ()))


def inspect_attempt(root):
    """Pin the exact original records. No Terraform, provider, API or journal writes."""
    with _locked_attempt(root) as pin:
        return pin


@contextmanager
def _locked_attempt(root):
    from native_data_bucket import check_binding
    from native_terraform_delivery import load
    from native_terraform_ec2_bootstrap import KAFKA_VARS, bootstrap_status, verify_source

    records = root.parent / 'state/records'
    with ExitStack() as locks:
        for path in (root.parent, root):
            locks.enter_context(locked(path))
        info = load(root)
        stages = (*_upstream(info), 'kafka')
        for name in stages:
            locks.enter_context(locked(root / name))
        require(info['mode'] == 'new_console' and info['platform'] == 'ec2'
                and info.get('runtime_delivery') == 'ssh-stdin-v1'
                and set(info['terraform_groups']) == {'cluster-sg'}
                and set(info['runtime_iam']['names']) == {'console', 'cluster'})
        check_binding(root, info)
        binding = _json((root / 'bundle.json').read_bytes())['bootstrap']
        require(binding['source'] == '..')
        verify_source(dict(binding, source=str(root.parent)))
        claim = records / NATIVE_CLAIM
        _private_regular(claim)
        require(_json(claim.read_bytes()) == dict(bundle=str(root), bundle_sha256=info['bundle_sha256'],
                                                  sensitive_state_acknowledged=True))
        require(bootstrap_status(root / 'console') == 'completed')
        pins = [_digest(root / 'delivery.json', private=True), _digest(claim, private=True)]
        for name in stages:
            child = root / name
            control = child / CONTROL
            require(control.is_dir() and not control.is_symlink() and not _exists(child / '.terraform.tfstate.lock.info'))
            address, package = _package(child)
            row = _read_journal(control)
            from native_terraform_lifecycle import _lock_hash
            require(row and row['lock_sha256'] == _lock_hash(child))
            pins.append(_digest(control / JOURNAL, private=True))
            if name != 'kafka':
                require(row['stage'] == 'installed')
                _match_record(row, address, package, _state_hash(child))
                if name == 'dns':
                    from native_private_zone import _owned
                    require(_json((records / KAFKA_VARS).read_bytes())['prepared_compute_specs']['dns_zone']
                            == _owned(child, info))
                continue
            require(row['stage'] == 'uncertain' and row['state_sha256'] is None
                    and row['address'] == address == 'automq_kafka_instance.kafka'
                    and package == row['package_sha256'])
            plan = control / row['plan_file']
            require(list(control.glob('*.tfplan')) == [plan]
                    and _digest(plan, private=True) == row['plan_sha256']
                    and _digest(records / KAFKA_VARS, private=True) == row['variables_sha256'])
            ordinary = _json((child / 'ordinary.auto.tfvars.json').read_bytes())
            require(ordinary['environment_id'] == info['environment_id']
                    and ordinary['ordinary']['name'] == info['name'])
            state = child / STATE
            require(not _exists(child / (STATE + '.backup')) and _private_regular(state).st_size <= MAX_JSON)
            raw = state.read_bytes()
            empty = _json(raw)
            require(empty['version'] == 4 and empty['resources'] == [] and empty['outputs'] == {})
            pins.append(sha256(raw).hexdigest())
        # A single local apply identifies an attempt for review, never its
        # outcome. A gap or second submission makes correlation ambiguous.
        yield _fingerprint(root, pins)


def _fingerprint(root, pins):
    log = root.parent / FILENAME
    require(_private_regular(log).st_size <= MAX_JSON)
    attempts = []
    with log.open('rb') as stream:
        for line in stream:
            event = _json(line)
            if (event.get('event'), event.get('stage'), event.get('action')) == ('terraform_step', 'kafka', 'apply'):
                attempts.append(sha256(line).hexdigest())
    require(len(attempts) == 1)
    return sha256(json.dumps(pins + attempts).encode()).hexdigest()


def report_attempt(ui, root):
    try:
        fingerprint = inspect_attempt(root)
    except (NativeError, SetupError, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        ui.explain(tr('The original stages, plan, inputs or empty Kafka state could not be verified. Keep all records for review.'))
        return
    ui.explain(tr('The upstream stages, Kafka plan and inputs match their records. An empty state cannot rule out a submitted request.'))
    ui.explain(tr('Local review fingerprint: {0}', fingerprint))
    ui.explain(tr('Match this attempt to a single Console rejection before creation. Check all matching clusters, tasks and resources. If any check is incomplete, stop.'))


def _check_rejection(proof, fingerprint, started_ms):
    """Only the audited, trace-correlated pre-write check in Console 8.4.13.

    The authenticated operator verifies the access log and corresponding
    exception on the pinned host. This is not a user-editable CLI input.
    """
    require(proof['fingerprint'] == fingerprint and proof['version'] == '8.4.13'
            and type(proof['posts']) is int and proof['posts'] == 1
            and proof['stack'] == [1] * 6 and all(type(n) is int for n in proof['stack']))
    # Controller.createInstance -> service.create -> checkSpec -> checkDnsZone
    # -> getHostedZone -> ConnectTimeout, before specification/task creation.
    row = proof['request']
    require(row['trace'] == proof['trace_sha256'] and re.fullmatch('[a-f0-9]{64}', row['trace'])
            and row['trace'] not in {sha256(x).hexdigest() for x in (b'', b'-')}
            and row['http'] == 500 and type(row['http']) is int
            and all(row[k] is True for k in ('path', 'handler', 'name', 'ec2', 'nodes',
                                             'dns_matched', 'sg_matched'))
            and (row['region_absent'] is True or row['region'] is True)
            and (row['vpc_absent'] is True or row['vpc_matched'] is True))
    require(type(row['time']) is int and type(row['ms']) is int and 0 < row['ms'] <= 30000
            and abs(row['time'] - row['ms'] - started_ms) <= 10000)
    return {'attempt': fingerprint, 'trace_sha256': row['trace'], 'response_ms': row['time'],
            'duration_ms': row['ms'], 'rejection': 'cmp-8.4.13-checkSpec-getHostedZone-timeout'}


def no_existing_target(client, info, group):
    from urllib.parse import urlencode
    from cmp_sign import CREATE_PATH
    from verification_runners import account, aws, read
    account(info, read)
    page = client.request('GET', CREATE_PATH + '?' + urlencode({'query': info['name']}), timeout=15)
    require(type(page.get('total')) is int and page['total'] == 0 and page['list'] == []
            and type(page.get('pageNum')) is int and page['pageNum'] == 1)
    require(re.fullmatch(r'sg-[0-9a-f]+', group))
    for action, key, field in [('describe-network-interfaces', 'NetworkInterfaces', 'group-id'),
                               ('describe-instances', 'Reservations', 'instance.group-id')]:
        result = read(aws(info['region'], 'ec2', action, '--filters', f'Name={field},Values={group}'), 20)
        require(result[key] == [] and not result.get('NextToken'))


def _review_plan(child, row, run, variables):
    from native_terraform_lifecycle import QUERY_TIMEOUT, validate_plan
    from native_deployment_review import check_changes, read, same_values
    plan = child / CONTROL / row['plan_file']
    require(_digest(plan, private=True) == row['plan_sha256'])
    raw = run(['show', '-json', str(plan)], QUERY_TIMEOUT)
    validate_plan(raw, row['address'], 'create', directory=child, saved_plan=plan)
    data = _json(raw)
    values = read(child / 'ordinary.auto.tfvars.json')
    inputs = read(variables)
    require(not set(values).intersection(inputs))
    values.update(inputs)
    require(same_values({k: v['value'] for k, v in data['variables'].items()}, values)
            and not data.get('prior_state', {}).get('values', {}).get('root_module', {}).get('resources'))
    check_changes(child, data, values)
    require(_digest(plan, private=True) == row['plan_sha256'])
    return data['resource_changes']


def _verify_zone(root, info, variables, row):
    if 'private_zone' in info:
        from native_private_zone import _owned, verify_live
        from native_terraform_ec2_bootstrap import _read_private
        # During reconciliation the caller already holds the upstream stage locks.
        zone = _owned(root / 'dns', info)
        require(_digest(variables, private=True) == row['variables_sha256']
                and _read_private(variables)['prepared_compute_specs']['dns_zone'] == zone)
        verify_live(info, zone)


def prepare_after_rejection(root, *, fingerprint, inspect_server):
    """Explicit operator action. Preserve the old attempt and prepare, never apply.

    inspect_server is a trusted in-process audit reader, not a file or flag.
    A new plan requires a fresh deployment review and a live absence check.
    """
    from native_terraform_delivery import load
    from native_terraform_ec2_bootstrap import KAFKA_VARS, _write_private
    from native_terraform_foundation import installed_group
    from native_terraform_lifecycle import _control, _plan_record, _runner, _write_journal, preflight
    from verification_flow import console_client
    from native_deployment_review import same_values
    require(inspect_attempt(root) == fingerprint)
    info = load(root)
    group = installed_group(root / 'cluster-sg', verify=True)
    child = root / 'kafka'
    variables = root.parent / 'state/records' / KAFKA_VARS
    with console_client(root, info) as client, _locked_attempt(root) as current:
        require(current == fingerprint and info == load(root))
        control = _control(child)
        prior = _read_journal(control)
        _verify_zone(root, info, variables, prior)
        original = (control / JOURNAL).read_bytes()
        state = _state_hash(child)
        require(preflight(child)[0] == 'metadata_matches')
        events = (_json(line) for line in (root.parent / FILENAME).read_bytes().splitlines())
        event, = [e for e in events if (e.get('event'), e.get('stage'), e.get('action'))
                  == ('terraform_step', 'kafka', 'apply')]
        start = datetime.fromisoformat(event['time'])
        require(start.tzinfo is not None)
        evidence = _check_rejection(inspect_server(), fingerprint, int(start.timestamp() * 1000))
        no_existing_target(client, info, group)
        ak, sk = client.credentials
        run = _runner(child, control, dict(AUTOMQ_BYOC_ACCESS_KEY=ak, AUTOMQ_BYOC_SECRET_KEY=sk))
        changes = _review_plan(child, prior, run, variables)
        fresh = _plan_record(child, control, run, prior['address'], prior['package_sha256'],
                             state, variables, 'create')
        require(same_values(changes, _review_plan(child, fresh, run, variables)))
        require(fresh['plan_file'] != prior['plan_file'] and _state_hash(child) == state
                and _read_journal(control) == prior and (control / JOURNAL).read_bytes() == original
                and all(fresh[k] == prior[k] for k in ('variables_sha256', 'lock_sha256', 'package_sha256')))
        archive = control / 'rejected-create.json'
        _write_private(archive, dict(original=original.decode('utf-8'), proof=evidence, next_plan=fresh))
        _write_journal(control, dict(fresh, rejection_sha256=_digest(archive, private=True)))


def verify_recovery(control, row):
    """Reject detached plans, missing evidence and changes to the empty state."""
    archive = control / 'rejected-create.json'
    require(row['address'] == 'automq_kafka_instance.kafka' and control.parent.name == 'kafka'
            and row['stage'] in ('planned_create', 'uncertain') and row['state_sha256']
            and _digest(archive, private=True) == row['rejection_sha256'])
    history = _json(archive.read_bytes())
    original = _json(history['original'])
    require(original['stage'] == 'uncertain' and original['state_sha256'] is None
            and all(original[k] == row[k] for k in ('address', 'variables_sha256', 'lock_sha256', 'package_sha256'))
            and re.fullmatch(r'plan-[a-f0-9]{32}\.tfplan', original['plan_file'])
            and original['plan_file'] != row['plan_file']
            and _digest(control / original['plan_file'], private=True) == original['plan_sha256']
            and history['proof']['rejection'] == 'cmp-8.4.13-checkSpec-getHostedZone-timeout'
            and dict(history['next_plan'], stage=row['stage'], schema_version=1,
                     rejection_sha256=row['rejection_sha256']) == row)
    if row['stage'] == 'planned_create':
        # The pending review must still refer to the same single request.
        # Once apply starts, its own event changes this fingerprint.
        root = control.parent.parent
        claim = root.parent / 'state/records' / NATIVE_CLAIM
        pins = [_digest(root / 'delivery.json', private=True), _digest(claim, private=True)]
        pins.extend(_digest(root / stage / CONTROL / JOURNAL, private=True)
                    for stage in _upstream(_json((root / 'delivery.json').read_bytes())))
        pins.extend([sha256(history['original'].encode()).hexdigest(), row['state_sha256']])
        require(history['proof']['attempt'] == _fingerprint(root, pins))
        require(_state_hash(control.parent) == row['state_sha256']
                and not _exists(control.parent / (STATE + '.backup')))
        empty = _json((control.parent / STATE).read_bytes())
        require(empty['version'] == 4 and empty['resources'] == [] and empty['outputs'] == {})


def check_before_retry(child, row, variables, provider_env, info):
    """Called inside the reviewed bundle, with the original pinned tunnel open."""
    from cleanup import CMP
    from native_terraform_ec2_bootstrap import KAFKA_VARS, _read_private
    from native_terraform_foundation import installed_group
    control = child / CONTROL
    root = child.parent
    verify_recovery(control, row)
    require(variables == root.parent / 'state/records' / KAFKA_VARS)
    _verify_zone(root, info, variables, row)
    data = _read_private(variables)
    port = _read_private(root / 'console/native-console-port.json')['port']
    require(type(port) is int and 1024 <= port <= 65535
            and data['console_endpoint'] == f'http://127.0.0.1:{port}')
    group = installed_group(root / 'cluster-sg', verify=True)
    require(data['prepared_compute_specs']['security_groups'] == [group])
    credentials = provider_env['AUTOMQ_BYOC_ACCESS_KEY'], provider_env['AUTOMQ_BYOC_SECRET_KEY']
    no_existing_target(CMP(data['console_endpoint'], credentials), info, group)
