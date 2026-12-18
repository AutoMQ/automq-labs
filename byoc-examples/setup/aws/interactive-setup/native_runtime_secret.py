"""Legacy EC2 stage verification, retirement and local migration only."""
from hashlib import sha256
from pathlib import Path
import json
import os
import re
import tempfile

from i18n import tr
from native_terraform_ec2_console import VERSION

STAGE = 'runtime-secret'
KIND = 'native_ec2_runtime_secret'
ADDRESSES = ['aws_secretsmanager_secret.console', 'aws_secretsmanager_secret_version.console']
CLI = '>= 1.11.0, < 2.0.0'
PATH = '../../state/console/runtime.env'
OLD = '--query SecretBinary --output text'
NEW = "--query 'SecretBinary || SecretString' --output text"


def _text(value):
    return json.dumps(value, sort_keys=True, indent=2) + '\n'


def _need(test):
    if not test:
        raise ValueError('Console runtime binding mismatch')


def target(root, info):
    from native_terraform_lifecycle import _json, _digest
    from native_terraform_ec2_bootstrap import verify_source
    from native_terraform_delivery import load
    _need(load(root) == info and info.get('initialization') == 'cloud-init-v1')
    bundle = _json((root / 'bundle.json').read_bytes())
    _need(bundle['schema_version'] == 3 and bundle['bootstrap']['source'] == '..')
    binding = dict(bundle['bootstrap'], source=str(root.parent))
    _, paths = verify_source(binding)
    payload = paths['console/runtime.env']
    _need(payload == (root / STAGE / PATH).resolve() and 0 < payload.stat().st_size <= 49152)
    ordinary = _json((root / 'console/ordinary.auto.tfvars.json').read_bytes())['ordinary']
    _need(ordinary['account'] == info['account'] and ordinary['region'] == info['region'])
    return dict(name='automq/console/' + info['bundle_sha256'][:32], account=info['account'],
                region=info['region'], digest=_digest(payload, private=True), bundle=info['bundle_sha256'])


def render(spec):
    # The ephemeral input is a path, never the payload. Terraform reads the
    # original private file outside the module only for the write-only argument.
    secret = dict(name=spec['name'], recovery_window_in_days=7,
                  tags={'AutoMQBundle': spec['bundle']})
    version = dict(secret_id='${aws_secretsmanager_secret.console.arn}',
                   secret_string_wo='${filebase64(var.runtime_path)}', secret_string_wo_version=1)
    config = dict(terraform=dict(required_version=CLI, required_providers=dict(
        aws=dict(source='hashicorp/aws', version='= ' + VERSION))),
        provider=dict(aws=dict(region=spec['region'], allowed_account_ids=[spec['account']])),
        variable=dict(ordinary=dict(type='any'), runtime_path=dict(
            type='string', ephemeral=True, sensitive=True, nullable=False, default=PATH,
            validation=[dict(condition='${var.runtime_path == "' + PATH + '" && filesha256(var.runtime_path) == "'
                             + spec['digest'] + '"}', error_message='Restore the original private runtime file.')])),
        resource=dict(aws_secretsmanager_secret=dict(console=secret),
                      aws_secretsmanager_secret_version=dict(console=version)),
        output=dict(runtime_secret_arn=dict(value='${aws_secretsmanager_secret.console.arn}'),
                    runtime_secret_version=dict(value='${aws_secretsmanager_secret_version.console.version_id}')))
    files = {'ordinary.auto.tfvars.json': _text(dict(ordinary=spec)), 'main.tf.json': _text(config),
             'README.md': 'Private Console bootstrap. Use the original deployment folder and wizard only. '
                          'Uninstall schedules deletion with seven days for recovery.\n'}
    files['manifest.json'] = _text(dict(schema_version=1, kind=KIND, status='requires_prepared_target',
        provider_version=VERSION, owned_resource=ADDRESSES, required_external_inputs=[],
        file_sha256={k: sha256(v.encode()).hexdigest() for k, v in files.items()}))
    return files


def bound(root, info):
    from native_terraform_lifecycle import _package, _digest
    stage = root / STAGE
    spec = target(root, info)
    _need(stage.resolve() == stage and _package(stage)[0] == ADDRESSES)
    for name, text in render(spec).items():
        _need(_digest(stage / name, private=True) == sha256(text.encode()).hexdigest())
    return spec


def _unused_stage(root):
    from native_terraform_bundle import _status
    from native_terraform_lifecycle import CONTROL, _read_journal, _digest
    stage = root / STAGE
    if not os.path.lexists(stage):
        return False
    _need(not os.path.lexists(stage / '.terraform.tfstate.lock.info'))
    status = _status(stage)
    _need(status in ('new', 'planned_create') and not os.path.lexists(stage / 'terraform.tfstate.backup'))
    plans = list(stage.rglob('*.tfplan'))
    if status == 'planned_create':
        control = stage / CONTROL
        record = _read_journal(control)
        _need(plans == [control / record['plan_file']]
              and _digest(plans[0], private=True) == record['plan_sha256']
              and _digest(stage / '.terraform.lock.hcl') == record['lock_sha256']
              and _digest(control / 'empty-input.json', private=True) == record['variables_sha256'])
    else:
        _need(not plans)
    return True


def _console_files(root, info):
    from native_terraform_ec2_console import render_ec2_console_package
    from native_terraform_ec2_bootstrap import verify_source
    from native_terraform_lifecycle import _json, _digest
    from native_console_host import PUBLISH

    bundle = _json((root / 'bundle.json').read_bytes())
    _, paths = verify_source(dict(bundle['bootstrap'], source=str(root.parent)))
    review = _json(paths['handoff'].read_bytes())['reviewed_ec2_console']
    init = paths['console/automq-console.service'].read_text(), bundle['bootstrap']['sha256']['console/runtime.env']
    old = render_ec2_console_package(review, initialization=(*init, True))
    stage = root / 'console'
    marker = json.dumps(json.dumps(PUBLISH)[1:-1])[1:-1]
    original = old['main.tf.json']
    _need(original.count(NEW) == 1 and (stage / 'main.tf.json').read_text() in (
        original, original.replace(NEW, OLD).replace(marker, '')))
    _need((stage / 'ordinary.auto.tfvars.json').read_text() == old['ordinary.auto.tfvars.json'])
    if 'prepare-console-key.py' in old:
        _need(_digest(stage / 'prepare-console-key.py') in (
            '4c85bf600575cfebc899ec67c09d37084c1b0baa78b222a8823364367d039573',
            sha256(old['prepare-console-key.py'].encode()).hexdigest()))
    files = render_ec2_console_package(review, initialization=init)
    files['inputs.example.json'] = '{}\n'
    changes = {stage / k: v for k, v in files.items()}
    bundle['stages'][0]['manifest_sha256'] = sha256(files['manifest.json'].encode()).hexdigest()
    method = 'ssh-stdin-v1' if review['access_mode'] == 'public-ssh' else 'admin-stdin-v1'
    newer = dict(info, runtime_delivery=method, bundle_sha256=sha256(_text(bundle).encode()).hexdigest(),
                 stages=[dict(info['stages'][0], required_inputs=[]), info['stages'][1]])
    changes[root / 'bundle.json'] = _text(bundle)
    return changes, newer


def _upgrade_files(root, info, work, policy_only):
    from native_terraform_delivery import operator_guide
    from native_terraform_lifecycle import _json, _digest
    import native_runtime_iam as iam

    changes, newer = ({}, dict(info)) if policy_only else _console_files(root, info)
    identity = iam.bound(root, info)
    narrow = iam.legacy_parameter_grant(identity)
    _need(not policy_only or narrow)
    if identity and 'console' in identity['roles']:
        _need(all(_digest(root / iam.STAGE / k) == sha256(v.encode()).hexdigest()
                  for k, v in iam.render(identity).items() if k != 'README.md' and k != 'manifest.json'))
        example = root / iam.STAGE / 'inputs.example.json'
        _need(example.read_text() == _text(dict.fromkeys(iam._patterns(identity))))
        if not policy_only:
            identity['runtime_delivery'] = newer['runtime_delivery']
        if narrow:
            # bound() verified the public document against the pinned inline and compute policies.
            path = root.parent / 'iam/console-permissions.json'
            document = _json(path.read_bytes())
            original = json.dumps(document, indent=2) + '\n'
            _need(_digest(path, private=True) == sha256(original.encode()).hexdigest())
            for item in (document, identity['roles']['console']['policy']):
                _need(item['Statement'].count(iam.LEGACY_PARAMETER_GRANT) == 1)
                item['Statement'].remove(iam.LEGACY_PARAMETER_GRANT)
            changes[path] = json.dumps(document, indent=2) + '\n'
        policy = iam.render(identity)
        policy['inputs.example.json'] = _text(dict.fromkeys(iam._patterns(identity)))
        changes.update({root / iam.STAGE / k: v for k, v in policy.items()})
        newer['runtime_iam'] = dict(info['runtime_iam'], digest=sha256(policy['manifest.json'].encode()).hexdigest())
    if not policy_only:
        operator_guide(root, newer, output=work)
        changes.update({root / k: (work / k).read_text() for k in ('README.md', 'permissions.json')})
    changes[root / 'delivery.json'] = _text(newer)
    changes[root.parent / 'state/records/delivery.sha256'] = sha256(_text(newer).encode()).hexdigest()
    return changes, newer


def prepare(ui, root, info, names, *, policy_only=False):
    """Upgrade an unused delivery only. Never apply a pre-existing secret plan."""
    from native_terraform_bundle import _status, _write
    from native_terraform_delivery import load, runtime_notice
    from native_terraform_ec2_bootstrap import _legacy_started, _write_private
    from native_terraform_lifecycle import _digest
    from native_console_key import location, prepare as verify_key, read_owned, write_new
    from deployment_operation import NATIVE_CLAIM
    from configuration_checkpoint import locked
    records = root.parent / 'state/records'
    archive = records / 'unused-runtime-secret'
    with locked(root), tempfile.TemporaryDirectory(dir=records) as tmp:
        work = Path(tmp)
        target(root, info)
        _need((policy_only or not info.get('runtime_delivery')) and not _legacy_started(root.parent))
        blocked = [NATIVE_CLAIM, 'runtime-iam.inputs.json']
        if not policy_only:
            blocked.extend(['console.inputs.json', archive.name])
        _need(not any(os.path.lexists(records / f) for f in blocked))
        if info.get('retained_data_bucket'):
            from native_data_bucket import check_binding
            check_binding(root, info)

        def check_unused():
            for name in names:
                child = root / name
                _need(_status(child) == 'new' and not list(child.rglob('*.tfplan'))
                      and not os.path.lexists(child / '.terraform.tfstate.lock.info'))
            return _unused_stage(root)

        pending = check_unused()
        if pending:
            _need(not policy_only)
            bound(root, info)
        changes, newer = _upgrade_files(root, info, work, policy_only)
        originals = {}
        for p in changes:
            meta = p.lstat()
            _need(p.resolve() == p and meta.st_nlink == 1 and meta.st_uid == os.getuid()
                  and not meta.st_mode & 0o022 and meta.st_size < 1024 * 1024)
            originals[p] = p.read_text()
        if root.parent / 'iam/console-permissions.json' in changes:
            ui.explain(tr('The local update removes unrestricted ssm:GetParameters access from the Console role.'))
        if policy_only:
            notice = tr('Back up the original files and update the local IAM package only. Review the new plan before deployment.')
        else:
            ui.explain(runtime_notice(newer['runtime_delivery']))
            notice = tr('Back up the original files, archive any unapplied settings stage and reuse the verified local key if present. This updates local files only. Review the new plans before deployment.')
        if not ui.confirm_dialog(tr('Update this unused EC2 export?'), notice,
                accept=tr('Update the local export'), decline=tr('Keep the files and stop')):
            return None
        stage = root / 'console'
        if not policy_only and info.get('operator_key'):
            key, public = location(stage)
            if os.path.lexists(public) or os.path.lexists(key.parent):
                verify_key(stage)
                digest = sha256(changes[stage / 'manifest.json'].encode()).hexdigest()
                proof = key.parent / ('upgrade-' + digest + '.sha256')
                approval = sha256(read_owned(key.parent / 'binding.json', True)).hexdigest().encode()
                if not os.path.lexists(proof):
                    write_new(proof, approval)
                _need(read_owned(proof, True) == approval)
        target(root, info)
        _need(pending == check_unused())
        backup = 'console-before-iam.json' if policy_only else 'console-before-stdin.json'
        _write_private(records / backup,
                       {str(p.relative_to(root.parent)): v for p, v in originals.items()})
        replaced = []
        moved = False
        try:
            if pending:
                bound(root, info)
                os.rename(root / STAGE, archive)
                moved = True
            for i, (p, value) in enumerate(changes.items()):
                if originals[p] == value:
                    continue
                _need(_digest(p) == sha256(originals[p].encode()).hexdigest())
                local = work / str(i)
                _write(local, value)
                os.replace(local, p)
                replaced.append(p)
            _need(load(root) == newer)
        except BaseException:
            for p in reversed(replaced):
                local = work / 'restore'
                _write(local, originals[p])
                os.replace(local, p)
            if moved:
                os.rename(archive, root / STAGE)
            raise
        return newer



def _refs(spec, secret, version):
    arn = 'arn:aws:secretsmanager:' + spec['region'] + ':' + spec['account'] + ':secret:' + spec['name']
    _need(secret['name'] == spec['name'] and secret['tags'] == {'AutoMQBundle': spec['bundle']}
          and secret['recovery_window_in_days'] == 7
          and re.fullmatch(re.escape(arn) + '-[a-zA-Z0-9]{6}', secret['arn'])
          and secret['id'] == secret['arn'] == version['secret_id']
          and re.fullmatch('[A-Za-z0-9-]{32,64}', version['version_id'])
          and version['secret_string_wo_version'] == 1 and version.get('has_secret_string_wo') is True
          and not any(version.get(k) for k in ('secret_binary', 'secret_string', 'secret_string_wo')))
    return dict(runtime_secret_arn=secret['arn'], runtime_secret_version=version['version_id'])


def references(root, info):
    from native_terraform_lifecycle import _json, _digest
    path = root / STAGE / 'terraform.tfstate'
    _digest(path, private=True)
    rows = _json(path.read_bytes())['resources']
    _need(len(rows) == 2 and all(row['mode'] == 'managed' and not row.get('module')
          and len(row['instances']) == 1 and not row['instances'][0].get('deposed') for row in rows))
    values = {r['type'] + '.' + r['name']: r['instances'][0]['attributes'] for r in rows}
    return _refs(bound(root, info), *(values[k] for k in ADDRESSES))


def check_plan(stage, plan, action):
    from native_terraform_delivery import load
    root = stage.parent
    info = load(root)
    spec = bound(root, info)
    changes = {row['address']: row['change'] for row in plan['resource_changes']}
    _need(action == 'delete')
    from native_terraform_bundle import _status
    from native_runtime_iam import STAGE as IAM
    consumers = [s['name'] for s in info['stages']] + list(info.get('terraform_groups', {}))
    if info.get('runtime_iam'):
        consumers.append(IAM)
    _need(all(_status(root / name) in ('new', 'destroyed') for name in consumers))
    _need(_refs(spec, *(changes[k]['before'] for k in ADDRESSES)) == references(root, info))
