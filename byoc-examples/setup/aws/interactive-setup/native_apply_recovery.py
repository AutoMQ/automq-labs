"""Reconcile an interrupted first apply. Never import, refresh-write or retry a blind create."""
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from configuration_checkpoint import locked
from core import Back, SetupError
from i18n import tr
from native_deployment_review import (DeploymentApproval, check_changes, eligible, read as document,
                                      same_values, unknown)
from native_terraform_bundle import _status
from native_stages import sequence
from native_terraform_lifecycle import (APPLY_TIMEOUT, CONTROL, JOURNAL, PLAN_TIMEOUT, QUERY_TIMEOUT, STATE,
                                        NativeError, _addresses, _digest, _json, _lock_hash, _package,
                                        _read_journal, _runner, _state_hash, _write_journal, preflight,
                                        complete_plan, exact_changes, validate_plan, verify_state_list)
from verification_runners import context, read, require


def interrupted(root, info):
    # console-init has its own pinned receiver and replacement checks.
    for name in sequence(info):
        control = root / name / CONTROL
        if name != 'console-init' and (control / JOURNAL).exists():
            require(not control.is_symlink())
            if _read_journal(control)['stage'] == 'uncertain':
                return name


def inventory(state, expected):
    """Only single, local instances. A blank state cannot prove a request was rejected."""
    require(state['version'] == 4 and state['lineage'] and state['serial'] > 0)
    result = {}
    for resource in state['resources']:
        if resource['mode'] == 'data':
            continue
        address = resource['type'] + '.' + resource['name']
        instance, = resource['instances']
        require(resource['mode'] == 'managed' and not resource.get('module') and address in expected
                and address not in result and not instance.get('deposed') and 'index_key' not in instance
                and instance['attributes'].get('id') and instance.get('status') in (None, 'tainted'))
        if instance.get('status'):
            require(address == 'helm_release.console' and instance['attributes']['status'] == 'failed')
        result[address] = instance
    require(result)
    return result


def check_refresh(plan, original, instances):
    """Match refreshed IDs, including the full Helm identity. Return only reviewed deltas."""
    require(complete_plan(plan)
            and same_values(plan['variables'], original['variables'])
            and all(c['status'] == 'pass' and all(i['status'] == 'pass' for i in c.get('instances', []))
                    for c in plan.get('checks', [])))
    prior = {r['address']: r for r in original['resource_changes']}
    rows = plan['resource_changes']
    require(len(prior) == len(original['resource_changes']) and exact_changes(rows, prior))
    changes = []
    for row in rows:
        key, delta = row['address'], row['change']
        before, after = delta['before'], delta['after']
        require(row['provider_name'] == prior[key]['provider_name'] and not row.get('action_reason')
                and delta.get('importing') is None and not delta.get('replace_paths'))
        if key not in instances:
            # Association creation is exclusive per namespace/SA. Never retry a
            # missing instance, bucket, release, policy overwrite or cluster.
            require(key.startswith('aws_eks_pod_identity_association.') and delta['actions'] == ['create']
                    and before is None and same_values(after, prior[key]['change']['after'])
                    and same_values(delta['after_unknown'], prior[key]['change']['after_unknown']))
            changes.append(key)
            continue
        local = instances[key]['attributes']
        require(isinstance(before, dict) and isinstance(after, dict))
        require(before['id'] == local['id'] == after['id'] and not unknown(delta.get('after_unknown', {})))
        for field in ('arn', 'unique_id', 'policy_id', 'association_id'):
            if local.get(field):
                require(local[field] == before[field])
        wanted = prior[key]['change']['after']
        for field in ('tags', 'bucket', 'role_arn', 'service_account', 'cluster_name', 'namespace', 'environment_id'):
            if wanted.get(field):
                require(same_values(wanted[field], before[field]))
        if key.startswith('helm_release.'):
            require(all(before[k] == local[k] == wanted[k] for k in ('name', 'namespace', 'chart', 'values')))
        if delta['actions'] == ['no-op']:
            require(same_values(before, after) and not instances[key].get('status'))
            if key.startswith('helm_release.'):
                require(before['status'] == local['status'] == 'deployed')
            continue
        require(key == 'helm_release.console' and delta['actions'] == ['update']
                and before['status'] == local['status'] == 'failed' and after['status'] == 'deployed'
                and same_values(dict(before, status='deployed'), after))
        changes.append(key)
    require(plan['applyable'] is bool(changes))
    return sorted(changes)


def _check_helm(info, values, ordinary):
    from native_eks_forward import RELEASE, check_service
    ns, ctx = ordinary['namespace'], ordinary['kube_context']
    require(ordinary['release'] == RELEASE and ctx == info['context'])
    prefix, uid = context(info, ctx, ns, read, config=values['kubeconfig_path'])
    check_service(prefix, os.environ.copy(), ns)
    workload = read(prefix + ['get', 'statefulset', RELEASE, '-o', 'json'], 12)
    meta, status = workload['metadata'], workload['status']
    require(meta['annotations']['meta.helm.sh/release-name'] == RELEASE
            and meta['annotations']['meta.helm.sh/release-namespace'] == ns
            and status['observedGeneration'] == meta['generation']
            and status['currentRevision'] == status['updateRevision']
            and status['readyReplicas'] == status['updatedReplicas'] == workload['spec']['replicas'] == 1)
    claim = read(prefix + ['get', 'pvc', RELEASE, '-o', 'json'], 12)
    require(claim['status']['phase'] == 'Bound' and claim['spec']['volumeName'])
    return uid, meta['uid'], status['currentRevision'], claim['metadata']['uid'], claim['spec']['volumeName']


def _provider(stack, stage, info, values):
    if stage.name != 'kafka' or info['mode'] == 'direct_eks':
        return None
    from verification_flow import service_identity
    root = stage.parent
    if info.get('eks_forward'):
        from native_eks_forward import connection
        endpoint = stack.enter_context(connection(root, info))
    elif info['platform'] == 'ec2' and info['mode'] == 'new_console':
        from native_terraform_ec2_bootstrap import console_connection
        binding = document(root / 'bundle.json')['bootstrap']
        require(binding['source'] == '..')
        endpoint = stack.enter_context(console_connection(root, dict(binding, source=str(root.parent))))
    else:
        from console_access import https_origin
        endpoint = https_origin(info['console_origin'])
    require(endpoint and endpoint == values['console_endpoint'])
    keys = service_identity(info, root)
    require(all(keys))
    return dict(zip(('AUTOMQ_BYOC_ACCESS_KEY', 'AUTOMQ_BYOC_SECRET_KEY'), keys))


def _copy(src, dst):
    with src.open('rb') as source, dst.open('xb') as out:
        os.fchmod(out.fileno(), 0o600)
        shutil.copyfileobj(source, out)
        out.flush()
        os.fsync(out.fileno())


def _fresh(run, variables, dest, state=None):
    args = ['plan', '-input=false', '-no-color', '-lock-timeout=30s', '-var-file=' + str(variables),
            '-out=' + str(dest)]
    if state:
        args.append('-state=' + str(state))
    run(args, PLAN_TIMEOUT)
    dest.chmod(0o600)
    digest = _digest(dest, private=True)
    plan = _json(run(['show', '-json', str(dest)], QUERY_TIMEOUT))
    require(_digest(dest, private=True) == digest)
    return plan, digest


def _snapshot(root, info, stage, variables, record):
    from native_terraform_delivery import load
    require(load(root) == info)
    control = stage / CONTROL
    require(_package(stage) == (record['address'], record['package_sha256'])
            and _read_journal(control) == record and _lock_hash(stage) == record['lock_sha256']
            and _digest(control / record['plan_file'], private=True) == record['plan_sha256']
            and _digest(variables, private=True) == record['variables_sha256'])
    previous = {}
    before = True
    for name in sequence(info):
        if name == stage.name:
            before = False
            continue
        other = root / name
        require(_status(other) == ('installed' if before else 'new'))
        if before:
            previous[name] = _digest(other / CONTROL / JOURNAL, private=True)
    return previous


def _initial_plan(stage, run, record, variables):
    path = stage / CONTROL / record['plan_file']
    raw = run(['show', '-json', str(path)], QUERY_TIMEOUT)
    plan = _json(raw)
    validate_plan(raw, record['address'], 'create', directory=stage, saved_plan=path,
                  archived_zone=stage.name == 'dns')
    supplied = document(variables)
    auto = document(stage / 'ordinary.auto.tfvars.json')
    require(not set(auto).intersection(supplied))
    values = dict(auto, **supplied)
    require(same_values({k: v['value'] for k, v in plan['variables'].items()}, values))
    if stage.name in ('console', 'accounts', 'workload-iam', 'kafka', 'data', 'cluster-sg', 'fs-sg'):
        check_changes(stage, plan, values)
    return plan


def _summary(name, changes, tainted):
    if not changes:
        return tr('{0} · Refresh found no changes. Verify the existing resources and restore only the local receipt.', name)
    if changes == ['helm_release.console']:
        return (tr('Back up the original state and clear the failed Console marker with Terraform. ') if tainted else '') + tr(
            'Update the existing Helm release in place (failed → deployed). No replacement or deletion. Kafka waits for Console readiness.')
    return tr('{0} · Create only the missing Pod Identity associations: {1}. Keep the existing roles.', name, ', '.join(changes))


def _authorize(ui, root, info, inputs, args, stage, description):
    """Combine recovery with the same eligible, pinned create-only remainder."""
    name = stage.name
    ui.section(tr('Resume {0} · {1}', info['name'], name))
    ui.explain(description)
    ui.explain(tr('Recovery never deletes or replaces resources. The original operation record is preserved.'))
    if getattr(args, 'preview', False):
        ui.explain(tr('Preview only. State, release and receipts are unchanged.'))
        raise Back()
    if (name != 'kafka' and eligible(info, None) and not getattr(args, 'with_verification', False)
            and not (root / 'runtime-secret').exists()):
        stages = [{'name': n} for n in sequence(info) if n != 'data' or name == n]
        approval = DeploymentApproval(root, info, inputs, None, stages, recovery=(name, description))
        approval.confirm(ui, [])
        approval.bind_locks()
        return approval
    if not ui.confirm_dialog(tr('Approve recovery for {0}?', name),
                             '\n'.join([info['name'], info['account'], info['region'], description,
                                        tr('Other stages retain their original review requirements.')]),
                             accept=tr('Recover'), decline=tr('Keep the files and stop')):
        raise Back()
    return None


def _commit(stage, run, variables, record, initial, instances, reviewed, recheck, original_hash):
    """Back up before untaint. Never replay an apply after interruption."""
    import wizard_diagnostics as diagnostics
    control = stage / CONTROL
    archive = Path(tempfile.mkdtemp(prefix='recovery-', dir=control))
    _copy(control / JOURNAL, archive / JOURNAL)
    require(document(archive / JOURNAL) == record)
    backup = archive / STATE
    _copy(stage / STATE, backup)
    state_hash = _digest(backup, private=True)
    require(state_hash == original_hash and inventory(document(backup), _addresses(record['address'])) == instances)
    recheck(state_hash)
    if any(i.get('status') for i in instances.values()):
        run(['untaint', '-no-color', '-lock-timeout=30s', '-backup=' + str(archive / 'untaint.backup'),
             'helm_release.console'], QUERY_TIMEOUT)
        state_hash = _state_hash(stage)
        updated = document(stage / STATE)
        prior = document(backup)
        require(updated['lineage'] == prior['lineage'] and updated['serial'] == prior['serial'] + 1)
        current = inventory(updated, instances)
        require(current == {'helm_release.console': {k: v for k, v in instances['helm_release.console'].items()
                                                      if k != 'status'}})
        instances = current
    recheck(state_hash)
    saved = archive / 'review.tfplan'
    plan, digest = _fresh(run, variables, saved)
    changes = check_refresh(plan, initial, instances)
    require(all(same_values(plan.get(key), reviewed.get(key)) for key in
                ('resource_changes', 'output_changes', 'checks', 'variables')))
    recheck(state_hash)
    if changes:
        require(_digest(saved, private=True) == digest)
        diagnostics.terraform_step(stage, 'apply', 'uncertain')
        run(['apply', '-input=false', '-no-color', '-lock-timeout=30s', str(saved)], APPLY_TIMEOUT)
        state_hash = _state_hash(stage)
        current = inventory(document(stage / STATE), _addresses(record['address']))
        require(all(current[k]['attributes']['id'] == v['attributes']['id'] for k, v in instances.items()))
        final, _ = _fresh(run, variables, archive / 'after.tfplan')
        require(not check_refresh(final, initial, current))
    verify_state_list(stage, record['address'], 'create', run)
    recheck(state_hash)
    _write_journal(control, dict(stage='installed', state_sha256=state_hash,
                                 **{k: record[k] for k in ('address', 'package_sha256', 'variables_sha256', 'lock_sha256')}))
    diagnostics.terraform_step(stage, 'state', 'installed')


def reconcile(ui, root, info, name, args):
    from native_terraform_delivery import check_identity, inputs_for, prerequisites
    from native_terraform_ec2_bootstrap import KAFKA_VARS
    from native_terraform_lifecycle import KafkaCreateUnconfirmed
    from deployment_preparation import PreparationError

    stage = root / name
    control = stage / CONTROL
    reason = tr('Verify the original creation receipt, deployment files and state. Do not repeat creation.')
    try:
        record = _read_journal(control)
        require(record['stage'] == 'uncertain' and record['state_sha256'] is None
                and not record.get('rejection_sha256') and name != 'console-init')
        state_hash = _state_hash(stage)
        if not state_hash:
            if name == 'kafka':
                raise KafkaCreateUnconfirmed('Kafka creation is unconfirmed')
            ui.explain(tr('{0} · No local state after apply. Check whether the request reached the service. A second create is unsafe.', name))
            return False
        check_identity(ui, info, final=False)
        inputs = inputs_for(ui, root, info, args)
        variables = inputs.get(name, control / 'empty-input.json')
        if name == 'runtime-iam':
            variables = root.parent / 'state/records/runtime-iam.inputs.json'
        if name == 'kafka' and 'kafka' not in inputs:
            variables = root.parent / 'state/records' / KAFKA_VARS
        # Exercise the actual target, namespace, RBAC and provider gates before
        # asking for a repair. No provider installation during recovery review.
        if name == 'console' and info['platform'] == 'eks':
            reason = tr('Check the original EKS context, service accounts, RBAC and provider cache.')
            prerequisites(ui, root, info, inputs, authorize=lambda _, missing: require(not missing))
        with locked(root), locked(stage), ExitStack() as stack:
            pins = _snapshot(root, info, stage, variables, record)
            require(state_hash == _state_hash(stage))
            expected = _addresses(record['address'])
            instances = inventory(document(stage / STATE), expected)
            require(preflight(stage)[0] == 'metadata_matches')
            tainted = any(i.get('status') for i in instances.values())
            require(not tainted or expected == ['helm_release.console'])
            values = document(variables)
            ordinary = document(stage / 'ordinary.auto.tfvars.json')['ordinary']
            if 'kubeconfig_path' in values:
                target = ordinary if name == 'console' else (info if name == 'accounts' else document(stage / 'ordinary.auto.tfvars.json'))
                ctx = target.get('kube_context', info['context'])
                require(ctx == info['context'])
                context(info, ctx, target['namespace'], read, config=values['kubeconfig_path'])
            run = _runner(stage, control, _provider(stack, stage, info, values))
            reason = tr('Check the original saved plan, exact inputs, provider lock and resource ownership.')
            initial = _initial_plan(stage, run, record, variables)
            helm = expected == ['helm_release.console']
            if helm:
                reason = tr('Wait for the original Console Pod and StatefulSet to be Ready and the PVC to be Bound.')
                ready = _check_helm(info, values, ordinary)
            reason = tr('Refresh could not prove a safe change. Check for missing resources, drift, replacement or an incomplete plan.')
            ui.explain(tr('Checking {0} against its original plan and live resources. No changes yet.', name))
            with tempfile.TemporaryDirectory(prefix='review-', dir=control) as tmp:
                copy = Path(tmp) / STATE
                _copy(stage / STATE, copy)
                require(_digest(copy, private=True) == state_hash)
                if tainted:
                    run(['untaint', '-state=' + str(copy), 'helm_release.console'], QUERY_TIMEOUT)
                plan, _ = _fresh(run, variables, Path(tmp) / 'preview.tfplan', copy)
                changes = check_refresh(plan, initial, instances)

            def recheck(digest):
                if helm:
                    require(_check_helm(info, values, ordinary) == ready)
                require(digest and _snapshot(root, info, stage, variables, record) == pins
                        and _state_hash(stage) == digest)

            require(_state_hash(stage) == state_hash)
            approval = _authorize(ui, root, info, inputs, args, stage, _summary(name, changes, tainted))
            reason = tr('Recovery stopped. Keep the backups and original folder. Check the last Terraform result before resuming.')
            check_identity(ui, info, final=True)
            recheck(state_hash)
            _commit(stage, run, variables, record, initial, instances, plan, recheck, state_hash)
            ui.explain(tr('{0} · Verified the existing resources and restored the installation receipt.', name))
            return approval
    except KafkaCreateUnconfirmed:
        raise
    except (NativeError, PreparationError, SetupError, OSError, KeyError, IndexError, TypeError, AttributeError,
            ValueError, subprocess.SubprocessError):
        ui.explain(tr('Recovery stopped at {0}. {1}', name, reason))
        return False
