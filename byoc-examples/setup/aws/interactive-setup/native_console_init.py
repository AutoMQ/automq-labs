"""Only the pinned built-in Terraform file delivery may run in this root."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
from zipfile import ZipFile, BadZipFile

from native_terraform_lifecycle import NativeError, _digest, _json, _private_regular

ADDRESS = 'terraform_data.delivery'
STAGE = 'console-init'
INPUT = 'console.public.json'


def require(ok):
    if not ok:
        raise NativeError('Cannot verify the original Console initialization files, host key or receipt.')


def legacy(stage):
    return 'transfer_host_key' not in _json((stage / 'main.tf.json').read_bytes())['variable']


def package(stage):
    from native_operator_init import render
    from native_terraform_delivery import load
    root = stage.parent
    info = load(root)
    require(stage.name == STAGE and info.get('initialization') == 'cloud-init-v1'
            and info.get('runtime_delivery') in ('ssh-stdin-v1', 'admin-stdin-v1'))
    runtime = root.parent / 'secrets/console/runtime.env'
    for folder in (stage, runtime.parent, runtime.parent.parent):
        meta = folder.lstat()
        require(stat.S_ISDIR(meta.st_mode) and meta.st_uid == os.getuid() and not meta.st_mode & 0o077)
    digest = _json((root / 'bundle.json').read_bytes())['bootstrap']['sha256']['console/runtime.env']
    main = stage / 'main.tf.json'
    require(_digest(runtime, private=True) == digest and not (root / 'kafka/inputs.example.json').is_symlink()
            and _digest(main, private=True) == info['console_init_sha256']
            and main.read_bytes() == render(root, info, digest, legacy=legacy(stage)).encode())
    return ADDRESS, info['console_init_sha256']


def reads(stage):
    return ['data.terraform_remote_state.' + name for name in
            _json((stage / 'main.tf.json').read_bytes()).get('data', {}).get('terraform_remote_state', {})]


def _archive(stage, path, transfer_pin=None):
    # JSON show omits provisioner bodies. Check the actual saved source, too.
    try:
        with ZipFile(path) as archive:
            keys = ['tfplan', 'tfstate', 'tfstate-prev', 'tfconfig/m-/main.tf.json', 'tfconfig/modules.json']
            if transfer_pin is not None:
                from native_transfer_pin import OVERRIDE, overlay
                require(legacy(stage))
                name = 'tfconfig/m-/' + OVERRIDE
                keys.append(name)
                data = overlay(stage, transfer_pin)
                require(archive.getinfo(name).file_size == len(data) and archive.read(name) == data)
            lock = '.terraform.lock.hcl'
            if lock in archive.namelist():
                keys.append(lock)
                require(archive.getinfo(lock).file_size < 1024 and
                        all(not line.strip() or line.startswith(b'#') for line in archive.read(lock).splitlines()))
            require(sorted(archive.namelist()) == sorted(keys))
            main = (stage / 'main.tf.json').read_bytes()
            require(archive.getinfo(keys[3]).file_size == len(main) and archive.read(keys[3]) == main
                    and archive.getinfo(keys[4]).file_size < 1024
                    and _json(archive.read(keys[4])) == [{'Key': '', 'Dir': '.'}])
    except (BadZipFile, RuntimeError, EOFError) as error:
        raise NativeError('Cannot verify the saved Console initialization plan.') from error


def check_plan(stage, plan, action, saved, *, transfer_pin=None, retry=False):
    """Re-prove all pinned preconditions even when destroy has no check instances."""
    from native_terraform_bundle import _status
    from native_terraform_ec2_bootstrap import LAUNCH
    from native_terraform_delivery import load
    root = stage.parent
    info = load(root)
    package(stage)
    _archive(stage, saved, transfer_pin)
    values = _json((root.parent / 'state/records' / INPUT).read_bytes())
    fields = {'host_key', 'instance_id'}
    if not legacy(stage):
        fields.add('transfer_host_key')
        require(values['transfer_host_key'] == values['host_key'] or
                re.fullmatch('ecdsa-sha2-nistp256 [A-Za-z0-9+/]{139}=', values['transfer_host_key']))
    require(set(values) == fields and
            plan['variables'] == {k: {'value': v} for k, v in values.items()})
    launch = _json((root / 'console' / LAUNCH).read_bytes())
    public = info['runtime_delivery'] == 'ssh-stdin-v1'
    host = launch['PublicIp' if public else 'PrivateIp']
    known = root.parent / 'state/console/.console-known-hosts'
    _private_regular(known)
    require(known.read_text() == host + ' ' + values['host_key'] + '\n'
            and re.fullmatch('ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43}', values['host_key']))
    for address in reads(stage):
        name = address.split('.')[-1]
        child = root / name
        require(_status(child) == 'installed')
        outputs = _json((child / 'terraform.tfstate').read_bytes())['outputs']
        if name == 'console':
            require(outputs['instance_id']['value'] == values['instance_id'] == launch['InstanceId']
                    and outputs['public_ip' if public else 'private_ip']['value'] == host)
        elif name == 'data':
            require(outputs['bucket_name']['value'] == info['retained_data_bucket']['name'])
        elif name == 'runtime-iam':
            for kind, profile in info['runtime_iam']['names'].items():
                require(outputs[kind + '_profile']['value'] ==
                        'arn:aws:iam::' + info['account'] + ':instance-profile/' + profile)
        elif name == 'dns':
            require(outputs['zone_name']['value'].rstrip('.') == info['private_zone']['name']
                    and re.fullmatch('Z[A-Z0-9]+', outputs['zone_id']['value']))
        else:
            require(name in info['terraform_groups'] and re.fullmatch('sg-([a-f0-9]{8}|[a-f0-9]{17})',
                                                                    outputs['group_id']['value']))
    row, = plan['resource_changes']
    change = row['change']
    require(row['provider_name'] == 'terraform.io/builtin/terraform' and row['address'] == ADDRESS
            and action in ('create', 'delete') and change['actions'] == (['delete', 'create'] if retry else [action]))
    target = dict(host=host, host_key=values['host_key'], instance=values['instance_id'],
                  digest=_digest(root.parent / 'secrets/console/runtime.env', private=True))
    if 'transfer_host_key' in values:
        target['transfer_host_key'] = values['transfer_host_key']
    require(not any(k in plan for k in ('diagnostics', 'problems')) and not change.get('replace_paths')
            and not change.get('generated_config') and not row.get('module_address'))
    checks, = plan['checks']
    addr = dict(kind='resource', mode='managed', type='terraform_data', name='delivery', to_display=ADDRESS)
    passed = dict(address=addr, status='pass', instances=[dict(address={'to_display': ADDRESS}, status='pass')])
    if retry:
        from native_terraform_lifecycle import _read_journal, CONTROL
        receipt = failed_receipt(stage, _read_journal(stage / CONTROL))
        require(action == 'create' and row.get('action_reason') == 'replace_because_tainted'
                and plan.get('complete') is True and plan.get('errored') is False
                and checks == passed and change['before']['id'] == receipt
                and change['before']['triggers_replace'] == change['after']['triggers_replace'] == target)
    elif action == 'create':
        require(checks == passed and change['before'] is None and change['after']['triggers_replace'] == target)
    else:
        require(plan['complete'] is True and plan['errored'] is False and plan['format_version'] == '1.2'
                and checks in (passed, dict(address=addr, status='unknown'))
                and change['after'] is None and change['before']['triggers_replace'] == target
                and plan['planned_values'] == {'root_module': {}}
                and not plan['configuration']['root_module'].get('module_calls'))
        state = _json((stage / 'terraform.tfstate').read_bytes())
        managed, = (r for r in state['resources'] if r['mode'] == 'managed')
        instance, = managed['instances']
        require(managed['type'] == 'terraform_data' and managed['name'] == 'delivery'
                and instance['attributes']['id'] == change['before']['id'])
        if instance.get('status') == 'tainted':
            from native_terraform_lifecycle import CONTROL, _read_journal
            require(failed_receipt(stage, _read_journal(stage / CONTROL)) == change['before']['id'])
        else:
            require(not set(instance).intersection(('deposed', 'status', 'index_key')))


def failed_receipt(stage, record):
    """Recognize only an interrupted first create of the built-in local receipt."""
    from native_terraform_lifecycle import CONTROL, _exists, _package
    from native_terraform_ec2_bootstrap import LAUNCH, bootstrap_status
    from native_terraform_bundle import _status
    root = stage.parent
    expected = _package(stage)
    require(record['stage'] == 'uncertain' and record['state_sha256'] is None
            and (record['address'], record['package_sha256']) == expected
            and record['lock_sha256'] == expected[1] and 'rejection_sha256' not in record
            and not _exists(stage / 'terraform.tfstate.backup')
            and bootstrap_status(root / 'console') == 'new' and _status(root / 'kafka') == 'new')
    saved = stage / CONTROL / record['plan_file']
    inputs = root.parent / 'state/records' / INPUT
    require(_digest(saved, private=True) == record['plan_sha256']
            and _digest(inputs, private=True) == record['variables_sha256'])
    _archive(stage, saved)
    values = _json(inputs.read_bytes())
    launch = _json((root / 'console' / LAUNCH).read_bytes())
    target = dict(host=launch.get('PublicIp', launch['PrivateIp']), host_key=values['host_key'],
                  instance=values['instance_id'], digest=_digest(root.parent / 'secrets/console/runtime.env', private=True))
    if not legacy(stage):
        target['transfer_host_key'] = values['transfer_host_key']
    _private_regular(stage / 'terraform.tfstate')
    state = _json((stage / 'terraform.tfstate').read_bytes())
    resources = state['resources']
    managed, = [r for r in resources if r['mode'] == 'managed']
    instance, = managed['instances']
    attrs = instance['attributes']
    require(state['version'] == 4 and set(state.get('outputs', {})) <= {'kafka_inputs'}
            and len(resources) == len(reads(stage)) + 1
            and {f"data.{r['type']}.{r['name']}" for r in resources if r['mode'] == 'data'} == set(reads(stage))
            and managed['type'] == 'terraform_data' and managed['name'] == 'delivery'
            and managed['provider'] == 'provider["terraform.io/builtin/terraform"]'
            and not managed.get('module') and instance.get('status') == 'tainted'
            and not set(instance).intersection(('deposed', 'index_key'))
            and values['instance_id'] == launch['InstanceId']
            and attrs['triggers_replace']['value'] == target
            and re.fullmatch('[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', attrs['id']))
    return attrs['id']


@contextmanager
def delivery_agent(stage):
    """Use the selected operator key in an isolated, short-lived agent. Never pass key bytes to Terraform."""
    from native_console_key import prepare
    from native_terraform_delivery import load
    if not load(stage.parent).get('operator_key'):
        sock = os.environ.get('SSH_AUTH_SOCK')
        if not sock or not stat.S_ISSOCK(os.stat(sock).st_mode) or os.stat(sock).st_uid != os.getuid():
            raise NativeError('Load the reviewed EC2 key into a private SSH agent before resuming Console initialization.')
        keys = subprocess.run(['ssh-add', '-L'], capture_output=True, timeout=10,
                              env={'SSH_AUTH_SOCK': sock, 'SSH_ASKPASS_REQUIRE': 'never'})
        if keys.returncode or len(keys.stdout.splitlines()) != 1:
            raise NativeError('Load the reviewed EC2 key into a private SSH agent before resuming Console initialization.')
        yield sock
        return
    key = prepare(stage.parent / 'console')
    with tempfile.TemporaryDirectory(prefix='amq-', dir='/tmp') as temp:
        sock = str(Path(temp) / 'agent')
        with subprocess.Popen(['ssh-agent', '-D', '-a', sock], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as agent:
            try:
                deadline = time.monotonic() + 5
                while not os.path.exists(sock) and time.monotonic() < deadline and agent.poll() is None:
                    time.sleep(.05)
                require(agent.poll() is None and os.path.exists(sock))
                with key.open('rb') as source:
                    result = subprocess.run(['ssh-add', '-'], stdin=source, capture_output=True, timeout=10,
                                            env={'SSH_AUTH_SOCK': sock, 'SSH_ASKPASS_REQUIRE': 'never'})
                require(result.returncode == 0)
                yield sock
            finally:
                if agent.poll() is None:
                    agent.terminate()
