"""Normal setup and resume share the native bundle and its stage journals."""
import json
import os
from pathlib import Path
import subprocess
import sys
from hashlib import sha256
from types import SimpleNamespace

from core import Back, SetupError, export, new_api_credentials, write_private
from console_access import initial_login_hint
from deployment_layout import bundle_root, records_directory, section_directory
from i18n import tr
from native_console_ssh import ConsoleSSHError
from native_stages import RETAINED, removal_order, sequence
import native_eks_forward as forwarding
from native_terraform_bundle import MANIFEST, _checked_bundle, _write, bundle_lifecycle, export_bundle
from native_terraform_handoff import save_review_handoff
from native_terraform_lifecycle import KafkaCreateUnconfirmed, NativeError, _digest, _json, explain_kafka_create
import wizard_diagnostics as diagnostics

CONTRACT = 'delivery.json'


def folder(source):
    return bundle_root(records_directory(source)).absolute() / 'terraform'


def is_delivery(source):
    root = folder(source)
    return os.path.lexists(root / CONTRACT) or os.path.lexists(root / '.automq-native-bundle')


def runtime_delivery(root):
    from native_terraform_cloud_init import RECEIVER
    stage = root / 'console'
    boot = _json((stage / 'main.tf.json').read_bytes())['resource']['aws_instance']['console']['user_data']
    if RECEIVER not in boot:
        return None  # Existing deployments use their original reader.
    ordinary = _json((stage / 'ordinary.auto.tfvars.json').read_bytes())['ordinary']
    if ordinary['access_mode'] in ('public-ssh', 'public-http'):
        if not ordinary['generated_key'] or 'AUTOMQ_CONSOLE_HOST_V1' not in boot:
            raise ValueError('Missing trusted SSH setup')
        return 'ssh-stdin-v1'
    return 'admin-stdin-v1'


def runtime_notice(mode):
    if mode == 'ssh-stdin-v1':
        return tr('After EC2 starts, the wizard verifies its SSH host key through EC2 and sends the private settings over the approved SSH connection. No upload or ARN is required.')
    return tr('• Private access · Before deployment, confirm a trusted path to the new instance with your administrator.\n→ After EC2 starts · Have the administrator deliver the settings using terraform/README.md. The wizard opens no additional ports.')


def _record(root, state, version):
    from model import listeners
    direct = state['console_mode'] == 'software'
    ordinary, names = _checked_bundle(root)
    stages = []
    for name in names:
        stage = root / name
        metadata = json.loads((stage / 'manifest.json').read_text())
        definition = json.loads((stage / 'main.tf.json').read_text())
        template = {k: None for k in metadata['required_external_inputs']}
        _write(stage / 'inputs.example.json', json.dumps(template, indent=2) + '\n')
        stages.append(dict(name=name, required_inputs=list(template), outputs=sorted(definition['output']),
                           provider=definition['terraform']['required_providers'], owns=metadata['owned_resource']))
    cluster = state.get('eks', {})
    record = dict(schema_version=1, mode=ordinary['mode'], platform=ordinary['platform'],
                  stages=stages, bundle_sha256=_digest(root / MANIFEST), name=state['name'],
                  version=version, account=state['account'], region=state['home']['region'],
                  vpc=state['vpc']['VpcId'], subnets=[row['SubnetId'] for row in state['subnets']],
                  context=cluster.get('arn'), namespace=state.get('namespace'),
                  listeners=[state['software_protocol']] if direct else [
                      r['protocol'] for r in listeners(state['transport'], state['auth'])])
    if direct:
        from software_deployment import software_plan
        plan = software_plan(state)
        record.update(workload=plan['workloadName'], access=plan['access'],
                      references={key: plan[key] for key in ('role', 'dataBucket', 'opsBucket', 'metadataClass',
                                  'serviceAccount', 'identity', 'wal', 'pvc', 'tls', 'sasl') if key in plan})
    else:
        record.update(environment_id=state['home']['environmentId'],
                      console_origin=state.get('console_web_access', {}).get('origin'))
    if (record['platform'] == 'eks' and record['mode'] == 'new_console'
            and state.get('console_web_access', {}).get('mode') == 'local'):
        record['eks_forward'] = forwarding.binding(root, record)
        record['console_origin'] = forwarding.endpoint(record)
        record['eks_credentials_sha256'] = _digest(root.parent / 'state/credentials/cmp-credentials.json', private=True)
    if not direct:
        from native_terraform_ec2_bootstrap import prepared_kafka_inputs
        from core import request_body
        if state.get('test_mtls'):
            record['test_mtls'] = dict(state['test_mtls'])
        auto = _json((root / 'kafka' / 'ordinary.auto.tfvars.json').read_bytes())['ordinary']
        variables = prepared_kafka_inputs(request_body(state), record, record['console_origin'], auto,
                                          platform=state['deploy_type'], deferred=state.get('terraform_groups', {}))
        # Redact the stage example only. The full non-EC2 export keeps private inputs below state/.
        template = json.loads(json.dumps(variables))
        for key in ('private_key', 'certificate_chain', 'certificate_authority'):
            security = template['prepared_features']['security']
            if key in security:
                security[key] = None
        for key in ('instance_configs', 'metrics_exporter'):
            if key in template['prepared_features']:
                template['prepared_features'][key] = None
        write_private(root / 'kafka' / 'inputs.example.json', template)
        if ordinary['schema_version'] == 3:
            if state['console_security_group'].get('CreateAtInstall'):
                record['console_group'] = state['console_security_group']['GroupName']
                if state.get('service_access', {}).get('route53Ingress'):
                    record['route53_ingress'] = state['service_access']['route53Ingress']
            if _json((root / 'console' / 'manifest.json').read_bytes()).get('operator_key'):
                record['operator_key'] = state['console_key_pair']['KeyName']
            record['initialization'] = 'cloud-init-v1'
            mode = runtime_delivery(root)
            if mode:
                record['runtime_delivery'] = mode
            if state.get('console_web_access', {}).get('mode') == 'public-http':
                record['console_web'] = 'public-http'
            record['console_endpoint_source'] = 'verified_ec2_output'
        else:
            runtime = root.parent / 'state' / 'records' / 'kafka.inputs.json'
            _write(runtime, json.dumps(variables, sort_keys=True, indent=2) + '\n')
            variables.pop('console_endpoint')
            record['input_sha256'] = sha256(json.dumps(variables, sort_keys=True).encode()).hexdigest()
    if not direct and state.get('_choices', {}).get('kafka.bucket.source') == 'terraform' and not state.get('terraform_data_bucket'):
        raise ValueError('Missing dedicated bucket')
    if not direct and state.get('terraform_data_bucket'):
        from native_data_bucket import export_bucket
        export_bucket(root, state, record)
    if not direct and state['zone'].get('terraform_owner'):
        from native_private_zone import export as export_zone
        export_zone(root, state, record)
    elif not direct and state.get('_choices', {}).get('kafka.zone.source') == 'terraform':
        raise ValueError('Missing dedicated DNS zone')
    if state.get('terraform_groups'):
        from native_terraform_foundation import export_groups
        export_groups(root, state)
        record['terraform_groups'] = state['terraform_groups']
        if state['deploy_type'] == 'K8S':
            record['efs_node_source'] = state['efs_node_source']
    from native_runtime_iam import export as export_runtime
    export_runtime(root, state, record)
    from native_storage import export as export_storage
    export_storage(root, state, record)
    from native_eks_resources import export as export_workloads
    export_workloads(root, state, record)
    if record.get('runtime_delivery'):
        from native_operator_init import render
        digest = ordinary['bootstrap']['sha256']['console/runtime.env']
        record['console_init_sha256'] = sha256(render(root, record, digest).encode()).hexdigest()
        from native_operator_guide import original_removal
        removal = root.parent / 'state/records/TERRAFORM-REMOVAL.md'
        _write(removal, original_removal(record))
        record['removal_sha256'] = _digest(removal, private=True)
    _write(root / CONTRACT, json.dumps(record, sort_keys=True, indent=2) + '\n')
    _write(root.parent / 'state' / 'records' / 'delivery.sha256', _digest(root / CONTRACT))
    return record


def load(root):
    if root.resolve() != root or root.is_symlink() or (root / '.wizard-delivery').read_bytes() != b'1':
        raise ValueError('delivery path')
    pin = root.parent / 'state' / 'records' / 'delivery.sha256'
    if _digest(root / CONTRACT, private=True) != pin.read_text():
        raise ValueError('delivery changed')
    info = _json((root / CONTRACT).read_bytes())
    if info['schema_version'] != 1 or info['bundle_sha256'] != _digest(root / MANIFEST):
        raise ValueError('bundle changed')
    _, names = _checked_bundle(root)
    if [s['name'] for s in info['stages']] != names:
        raise ValueError('bundle changed')
    from native_storage import check as check_storage
    check_storage(root, info)
    from native_eks_resources import check as check_workloads
    check_workloads(root, info)
    if 'eks_forward' in info:
        if (forwarding.binding(root, info) != info['eks_forward']
                or info['console_origin'] != forwarding.endpoint(info)):
            raise ValueError('Console forwarding target changed')
    if 'removal_sha256' in info and info['removal_sha256'] != _digest(pin.parent / 'TERRAFORM-REMOVAL.md', private=True):
        raise ValueError('Original removal instructions changed')
    if info.get('initialization') == 'cloud-init-v1' and info.get('runtime_delivery') != runtime_delivery(root):
        raise ValueError('Unexpected Console delivery method')
    if info.get('initialization') == 'cloud-init-v1':
        console = _json((root / 'console/ordinary.auto.tfvars.json').read_bytes())['ordinary']
        if (console['access_mode'] == 'public-http') != ('console_web' in info):
            raise ValueError('Console web access changed')
        if 'console_web' in info:
            from native_terraform_ec2_console import validate_ec2_review
            validate_ec2_review({k: v for k, v in console.items() if k != 'name'})
            if (info['console_web'] != 'public-http' or info.get('runtime_delivery') != 'ssh-stdin-v1'
                    or not info.get('console_init_sha256') or console['key_name'] != info.get('operator_key')
                    or console['group_plan']['name'] != info.get('console_group')
                    or console['deployment'] != info['name']
                    or any(console[k] != info[k] for k in ('region', 'account', 'vpc'))):
                raise ValueError('Console web target changed')
        if console.get('route53_ingress') != info.get('route53_ingress'):
            raise ValueError('Endpoint binding changed')
        if info.get('route53_ingress') and (
                any(console[key] != info[key] for key in ('account', 'region', 'vpc'))
                or console['deployment'] != info['name'] or console['group_plan']['name'] != info['console_group']):
            raise ValueError('Endpoint source changed')
    from native_terraform_foundation import bound_groups
    groups = bound_groups(root, info.get('terraform_groups', {}))
    if info['platform'] == 'eks' and (groups or 'efs_node_source' in info):
        if set(groups) != {'fs-sg'} or info['mode'] == 'direct_eks':
            raise ValueError('Unexpected EKS group')
        ordinary = _json((root / 'fs-sg/ordinary.auto.tfvars.json').read_bytes())['ordinary']
        if (any(info[k] != ordinary[k] for k in ('account', 'region', 'vpc'))
                or ordinary['name'] != 'automq-setup-' + info['name'] + '-fs-sg'
                or ordinary['rules'] != [dict(protocol='tcp', from_port=2049, to_port=2049,
                                              security_groups=[info['efs_node_source']], cidr_blocks=[])]):
            raise ValueError('EFS source changed')
    from native_private_zone import bound as bound_zone
    bound_zone(root, info)
    from native_runtime_iam import bound
    bound(root, info)
    return info


def prepare(wizard, version):
    from resource_strategy import verify
    state, records, ui = wizard.state, wizard.directory, wizard.ui
    verify(state)
    output = bundle_root(records)
    root = output / 'terraform'
    if os.path.lexists(root):
        raise SetupError(tr('This output folder already has a Terraform directory. Keep it and start in a new folder.'))
    # A resumed draft can predate the menu checks. Avoid writing even the
    # first stage of a bundle that the Kafka renderer cannot finish.
    if state['console_mode'] != 'software':
        from native_terraform_handoff import NATIVE_UNMAPPED, reviewed_console_metadata
        if state.get('wal') == 'EBSWAL' and state.get('az_count') == 3:
            raise SetupError(tr('EBS WAL requires one zone with Terraform. Choose another WAL or go back and select one zone.'))
        _, gaps = reviewed_console_metadata(state)
        if gaps:
            raise SetupError(' '.join(tr(NATIVE_UNMAPPED[gap]) for gap in gaps))
    if state['console_mode'] == 'software':
        from software_deployment import chart_values, kafka_iam_policy, software_plan, workload_trust
        plan = software_plan(state)
        if (plan['access'] == 'nlb' or
                (any(plan.get(key) for key in ('createBuckets', 'createRole', 'createMetadataClass', 'generateTestSecurity'))
                 and not state.get('cluster_role', {}).get('eks_managed'))):
            raise SetupError(tr('For the Terraform Helm release, select internal cluster access and prepared storage, identity and server Secrets. Nothing was installed.'))
        write_private(output / 'iam' / 'cluster-trust-policy.json', workload_trust(plan))
        write_private(output / 'helm' / 'values.json', chart_values(plan, state))
        write_private(output / 'iam' / 'cluster-permissions.json',
                      kafka_iam_policy(plan['dataBucket'], plan['opsBucket']))
    else:
        if state['console_mode'] == 'new':
            state['api_credentials'] = new_api_credentials()
            target = section_directory(records, 'console')
            if state['console_deploy'] == 'IAAS':
                from console import generate_console
                generate_console(target, dict(state, subnet=state['console_subnet']), native_only=True)
            else:
                from eks_console import generate_eks_console
                generate_eks_console(target, state, native_only=True)
        export(records, state, native_only=True)
    if state.get('manual_confirmations'):
        from manual_verification import export_manual_verification
        export_manual_verification(records, state)
    source = save_review_handoff(ui, records, state, kafka_version=version, native_only=True)
    prepared = None
    if state['console_mode'] != 'software':
        from core import request_body
        from native_terraform_ec2_bootstrap import prepared_kafka_inputs
        target = dict(account=state['account'], region=state['home']['region'], vpc=state['vpc']['VpcId'])
        prepared = prepared_kafka_inputs(request_body(state), target, None, platform=state['deploy_type'],
                                         deferred=state.get('terraform_groups', {}))
    volume = None
    if state['console_mode'] == 'software' and plan['wal'] == 'efs':
        volume = (plan['efs'], state['namespace'], plan['pvc'])
    if not source or export_bundle(SimpleNamespace(terraform_input=source, terraform_native_bundle=root,
                                                  wizard_delivery=True, prepared=prepared, wal_volume=volume)):
        raise SetupError(tr('Terraform cannot preserve this selection. Review the reported prerequisites and start a new configuration. No deployment started.'))
    from verification_flow import write_materials
    info = _record(root, state, version)
    portable = bool(info.get('runtime_delivery'))
    operator_guide(root, info, portable=portable, state=state)
    write_materials(root, info)
    if portable:
        from native_operator_guide import prepare_files
        prepare_files(root, state, info, prepared)
    return root


def deliver(wizard, version):
    ui = wizard.ui
    try:
        root = prepare(wizard, version)
    except (ValueError, KeyError, TypeError, OSError, NativeError):
        raise SetupError(tr('Check the reviewed resource references, Console storage and access settings. No complete Terraform bundle was produced.')) from None
    info = load(root)
    wizard.configuration_exported()
    ui.section(tr('Terraform files saved'))
    ui.explain(tr('Nothing has been deployed. Keep this directory private.'))
    ui.explain(str(root.parent))
    entry = 'README.md' if (root / 'console-init/main.tf.json').is_file() else 'terraform/README.md'
    ui.explain('• ' + tr('Deployment guide · {0}', entry))
    if info.get('workloads'):
        from native_eks_resources import notice
        ui.explain(notice(info))
    elif (wizard.state.get('console_deploy') == 'K8S' and wizard.state['console_mode'] == 'new'
            and wizard.state.get('console_web_access', {}).get('mode') == 'local'):
        ui.explain(tr('Before deploying, prepare the namespace, service account, CSI driver and the Secret in state/console/console-secret.json. The wizard uses the matching API keys automatically.'))
    ui.section(tr('Next steps'))
    if entry == 'README.md':
        ui.explain('• ' + tr('Administrator handoff · Follow README.md to create a private copy before deployment.'))
        from native_operator_guide import say
        ui.explain('• ' + say('Terraform · Pin the EC2 host key in console-init before starting Kafka.',
                                'Terraform · 先在 console-init 核对并固定 EC2 主机公钥，再部署 Kafka。'))
    ui.explain('• ' + tr('Optional tools · {0}', 'OPTIONAL.md' if entry == 'README.md' else 'terraform/OPTIONAL.md'))
    if wizard.state.get('configuration_mode') != 'manual':
        action = wizard.option(tr('How do you want to use this Terraform bundle?'), [
            ('export', tr('Keep the files for review or handoff')),
            ('local', tr('Review and apply the Terraform plans on this machine'))])
        if action == 'local':
            return dispatch(ui, root.parent, 'deploy', SimpleNamespace())
    if wizard.state['console_mode'] == 'new':
        if wizard.state['console_deploy'] == 'K8S':
            ui.explain('• ' + initial_login_hint(Path('state/console'), True))
        else:
            ui.explain('• ' + tr('After deployment · Sign in as admin. Find CONSOLE_INITIAL_PASSWORD in secrets/console/runtime.env.'))
    diagnostics.mark_prepared()
    return 0



def _kafka_digest(root, info, values, *, pending=False):
    # Only the null slot in the pinned template may be filled, once, from this deployment.
    for group in info.get('terraform_groups', {}):
        from native_terraform_foundation import installed_group
        section = 'prepared_filesystem' if group == 'fs-sg' else 'prepared_compute_specs'
        entry = values[section]
        if not (pending and entry['security_groups'] is None):
            if entry['security_groups'] != [installed_group(root / group)]:
                raise ValueError('Security group binding changed')
        values = {**values, section: dict(entry, security_groups=None)}
    if info.get('private_zone'):
        from native_private_zone import installed
        spec = values['prepared_compute_specs']
        if not (pending and spec['dns_zone'] is None) and spec['dns_zone'] != installed(root, info):
            raise ValueError('Kafka DNS binding changed')
        values = dict(values, prepared_compute_specs=dict(spec, dns_zone=None))
    return sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _bind_dns_input(root, info, path, identifier):
    _bind_output(root, info, path, 'prepared_compute_specs', 'dns_zone', identifier)


def _bind_output(root, info, path, section, field, identifier):
    from native_terraform_bundle import _status
    from native_terraform_ec2_bootstrap import _write_private
    import tempfile
    original = _digest(path, private=True)
    values = _json(path.read_bytes())
    endpoint = values.pop('console_endpoint')
    if _kafka_digest(root, info, values, pending=True) != info['input_sha256']:
        raise ValueError('Original Kafka configuration changed')
    if values[section][field] is None:
        if path != root.parent / 'state/records/kafka.inputs.json' or _status(root / 'kafka') != 'new':
            raise ValueError('Expected original unbound Kafka inputs')
        values[section][field] = identifier
        with tempfile.TemporaryDirectory(dir=path.parent) as temp:
            replacement = Path(temp) / path.name
            _write_private(replacement, dict(values, console_endpoint=endpoint))
            if _digest(path, private=True) != original:
                raise ValueError('Concurrent Kafka input change')
            os.replace(replacement, path)


def inputs_for(ui, root, info, args, *, local=False):
    from console_access import https_origin
    from verification_runners import require
    inputs = {}
    cloud = info['mode'] == 'new_console' and info['platform'] == 'ec2'
    if cloud:
        require(not getattr(args, 'terraform_vars', None) and not getattr(args, 'terraform_console_ssh_key', None))
    stages = list(info['stages'])
    if 'accounts' in info.get('eks_roots', {}):
        stages.append(dict(name='accounts', required_inputs=['kubeconfig_path']))
    for stage in stages:
        name = stage['name']
        if cloud and name == 'kafka':
            continue
        path = root.parent / 'state' / 'records' / (name + '.inputs.json')
        if name == 'accounts' and local and not path.exists():
            source = inputs.get('console') or (inputs.get('kafka') if info['mode'] == 'direct_eks' else None)
            if source:
                from native_terraform_ec2_bootstrap import _write_private
                require(not path.is_symlink())
                _write_private(path, dict(kubeconfig_path=_json(source.read_bytes())['kubeconfig_path']))
        supplied = None if name == 'accounts' else getattr(args, 'terraform_vars' if name == 'kafka' else 'terraform_console_vars', None)
        require(not supplied or supplied.absolute() == path)
        if cloud and info.get('runtime_delivery'):
            if supplied or os.path.lexists(path):
                ui.explain(tr('This export uses the original runtime file. Do not supply console.inputs.json. If you expected an earlier export, check the deployment folder before continuing.'))
                raise ValueError('Unexpected Console references')
            require(not stage['required_inputs'])
            continue
        template = root / name / 'inputs.example.json'
        if (local and not supplied and not os.path.lexists(path) and info['platform'] == 'eks'
                and stage['required_inputs'] == ['kubeconfig_path']):
            from native_terraform_bundle import _status
            from native_terraform_ec2_bootstrap import _write_private
            require(_status(root / name) == 'new')
            suggested = os.getenv('KUBECONFIG') or str(Path.home() / '.kube/config')
            if info.get('eks_forward'):
                discovered = root.parent / 'state/diagnostics' / ('eks-' + info['context'].split('/')[-1] + '.kubeconfig')
                if discovered.is_file() and not discovered.is_symlink():
                    suggested = str(discovered)
            if os.pathsep in suggested or not Path(suggested).is_file():
                suggested = None
            config = Path(ui.prompt(tr('Approved kubeconfig file for {0}', info['context']),
                                    current=suggested, remember=False)).expanduser()
            require(config.is_absolute() and config.is_file() and not config.is_symlink())
            _write_private(path, dict(kubeconfig_path=str(config)))
        if not path.is_file():
            ui.explain(tr('Prepare {0} from {1}. Use only reviewed values and restrict access to the file owner.', path, template))
            raise ValueError('inputs')
        _digest(path, private=True)
        values = _json(path.read_bytes())
        require(set(values) == set(stage['required_inputs']))
        if cloud:
            import re
            from native_terraform_cloud_init import references
            if not all(isinstance(values.get(key), str) and re.fullmatch(pattern, values[key])
                       for key, pattern in references(info).items()):
                ui.explain(tr('Check runtime_secret_arn and runtime_secret_version in {0}. Use the approved secret in this AWS account and Region, not its contents.', path))
                raise ValueError('runtime references')
        if name == 'kafka' and info['mode'] != 'direct_eks':
            endpoint = values.pop('console_endpoint')
            if not endpoint and info['mode'] != 'new_console':
                ui.explain(tr('Set console_endpoint in {0} to the reviewed Console HTTPS address.', path))
                raise ValueError('endpoint')
            if 'eks_forward' in info:
                require(endpoint == forwarding.endpoint(info) == info['console_origin'])
            elif endpoint:
                require(https_origin(endpoint) == endpoint and
                        (not info.get('console_origin') or info['console_origin'] == endpoint))
            require(_kafka_digest(root, info, values, pending=True) == info['input_sha256'])
        if 'kubeconfig_path' in values:
            config = Path(values['kubeconfig_path']) if isinstance(values['kubeconfig_path'], str) else None
            if not config or not config.is_absolute() or not config.is_file() or config.is_symlink():
                ui.explain(tr('Set kubeconfig_path in {0} to the absolute path of an existing kubeconfig file. Do not use a symbolic link.', path))
                raise ValueError('kubeconfig')
        inputs[name] = path
    if 'accounts' in inputs:
        files = {_json(p.read_bytes())['kubeconfig_path'] for n, p in inputs.items()
                 if n in ('accounts', 'console') or info['mode'] == 'direct_eks'}
        require(len(files) == 1)
    return inputs


class ProviderPreparationError(NativeError):
    """Present only a known, localized dependency error to the operator."""


def _prepare_providers(ui, root, stages, *, authorize=None):
    from configuration_checkpoint import locked
    from native_terraform_check import MESSAGES, preflight
    from native_terraform_lifecycle import _runner, _control, _package

    def inspect(child):
        package = _package(child)
        status, report = preflight(child)
        if status not in ('metadata_matches', 'dependency_unprepared'):
            reason = MESSAGES.get(status, 'Cannot verify Terraform dependencies. Check the CLI version, provider lock and initialization records in this directory.')
            raise ProviderPreparationError(tr(reason))
        provider, version = report['provider'], report['required']
        lock = child / '.terraform.lock.hcl'
        digest = _digest(lock) if os.path.lexists(lock) else None
        cache = child / '.terraform/providers/registry.terraform.io' / provider / version
        ready = status == 'metadata_matches' and digest is not None and cache.is_dir()
        return (package, provider, version), digest, ready

    pending = []
    for stage in stages:
        child = root / stage['name']
        try:
            with locked(child):
                pin, digest, ready = inspect(child)
        except (NativeError, OSError, ValueError, KeyError, TypeError, SetupError) as error:
            reason = str(error) if isinstance(error, ProviderPreparationError) else tr(
                'Check the original Terraform package and its lock file.')
            if isinstance(error, SetupError):
                reason = tr('Check folder permissions and whether another wizard is using this folder.')
            ui.explain(tr('{0} · Provider check failed. {1}', child.name, reason))
            raise ProviderPreparationError() from None
        if not ready:
            pending.append((child, pin, digest))

    lines = [f'{child.name} · {provider} {version}' for child, (_, provider, version), _ in pending]
    note = tr('Terraform may download these providers locally. This step does not deploy or change cloud resources.')
    if authorize is not None:
        authorize(ui, lines)
    elif not pending:
        return
    elif not ui.confirm_dialog(tr('Prepare Terraform dependencies?'), note + '\n\n' + '\n'.join(lines),
                             accept=tr('Initialize dependencies'), decline=tr('Keep the files and stop')):
        raise Back()

    for index, (child, pin, digest) in enumerate(pending, 1):
        label = f'[{index}/{len(pending)}] {child.name}'
        ui.explain(tr('{0} · Initializing {1} {2}', label, pin[1], pin[2]))
        try:
            with locked(child):
                current, lock, ready = inspect(child)
                if (current, lock) != (pin, digest):
                    raise ProviderPreparationError(tr('The package or provider lock changed. Check the original files.'))
                if not ready:
                    init = ['init', '-backend=false', '-input=false', '-no-color']
                    if digest is not None:
                        init.append('-lockfile=readonly')
                    _runner(child, _control(child))(init, 180)
                    current, lock, ready = inspect(child)
                    if current != pin or not ready or lock is None or (digest is not None and lock != digest):
                        raise ProviderPreparationError(tr('Check the pinned provider installation and the original lock file.'))
        except (NativeError, OSError, ValueError, KeyError, TypeError, SetupError, subprocess.SubprocessError) as error:
            if isinstance(error, SetupError):
                reason = tr('Check folder permissions and whether another wizard is using this folder.')
            elif isinstance(error, ProviderPreparationError):
                reason = str(error)
            elif isinstance(error, subprocess.TimeoutExpired):
                reason = tr('Terraform timed out after 180 seconds. Check access to the provider registry.')
            else:
                reason = tr('Check provider registry access, local file permissions and the original lock file.')
            ui.explain(tr('{0} · Initialization failed. {1} Retry from the same folder. Ready stages will be skipped.', label, reason))
            raise ProviderPreparationError() from None
        ui.explain(tr('{0} · Provider ready', label))


def identity_problem(error):
    """Use only known CLI markers, never include AWS output in the UI or log."""
    from verification_runners import AccountMismatch
    if isinstance(error, AccountMismatch):
        return 'target-mismatch', tr('The active AWS account differs from the account in this deployment.'), tr('Use the original AWS profile. Check the account with aws sts get-caller-identity.')
    if isinstance(error, FileNotFoundError):
        return 'cli-missing', tr('The AWS CLI is not available.'), tr('Install the AWS CLI and check PATH in this terminal.')
    if isinstance(error, subprocess.TimeoutExpired):
        return 'sts-timeout', tr('AWS STS did not return an identity within 10 seconds.'), tr('Check access to AWS STS in the selected Region.')
    if isinstance(error, subprocess.CalledProcessError):
        message = error.stderr or b''
        if isinstance(message, bytes):
            message = message.decode('utf-8', errors='replace')
        message = message.lower()
        if 'sso' in message and ('token has expired' in message or 'sso session' in message and 'expired' in message):
            return 'sso-expired', tr('Your AWS SSO session has expired.'), tr('In the same terminal, run aws sso login with the original AWS CLI profile.')
        if 'error loading sso token' in message or 'sso session associated with this profile is invalid' in message:
            return 'sso-unavailable', tr('The AWS CLI could not load the SSO session.'), tr('In the same terminal, run aws sso login with the original AWS CLI profile.')
        if 'expiredtoken' in message:
            return 'session-expired', tr('The AWS session used by the wizard has expired.'), tr('Renew the original AWS session and check it with aws sts get-caller-identity.')
        if 'unable to locate credentials' in message or 'invalidclienttokenid' in message:
            return 'credentials', tr('The AWS CLI could not authenticate the current identity.'), tr('Sign in using your usual AWS CLI method, then verify the identity with aws sts get-caller-identity.')
        if 'accessdenied' in message:
            return 'denied', tr('AWS denied the identity check.'), tr('Check the original profile and ask your administrator to review access to AWS STS.')
        if 'could not connect to the endpoint url' in message or 'connect timeout' in message:
            return 'sts-connection', tr('The AWS CLI could not reach AWS STS.'), tr('Check access to AWS STS in the selected Region.')
    return 'identity-unknown', tr('The AWS CLI did not return a verifiable identity.'), tr('In this terminal, check aws sts get-caller-identity with the original AWS profile.')


class IdentityCheckFailed(Exception):
    """A safe, actionable explanation has already been shown."""


def check_identity(ui, info, *, final, removing=False):
    from verification_runners import account, read
    label = 'deployment.target' if final else 'deployment.identity'
    try:
        with diagnostics.check(label, service='sts', action='get-caller-identity'):
            account(info, read)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        code, reason, action = identity_problem(error)
        diagnostics.record_event('identity_check_failed', check=label, reason=code)
        report = diagnostics.ACTIVE.get()
        if report:
            report.concise_failure = True
        resume = (tr('Retry --cleanup-from with the original folder.') if removing else
                  tr('Run the original --deploy-from command again. Keep the same folder.'))
        ui.show_error(tr('AWS account check failed') if not final else tr('AWS account recheck failed'),
                      SetupError(reason, impact=tr('This run made no cloud changes. Earlier deployments are unchanged.'),
                                 recovery=(action, resume)), expand=False)
        raise IdentityCheckFailed() from None


def prerequisites(ui, root, info, inputs, *, authorize=None, deploying=False, removing=False, before_review=None):
    from verification_runners import context, read, require
    import shutil
    required = ['aws', 'terraform']
    dns_only = bool(info['stages']) and all(row['name'] in ('dns', 'mounts') for row in info['stages'])
    if info['platform'] == 'eks' and not dns_only:
        required.append('kubectl')
    needs_access = not removing or any(row['name'] == 'kafka' for row in info['stages'])
    if needs_access and info.get('eks_forward') and not dns_only:
        try:
            forwarding.credentials(root, info)
        except forwarding.ForwardError as error:
            ui.explain(error.message)
            raise ProviderPreparationError() from None
    if needs_access and info.get('operator_key') and not dns_only:
        required.append('ssh-keygen')
    from native_terraform_bundle import _status
    need_delivery = (not removing and (deploying or authorize is not None) and info.get('console_init_sha256')
                     and _status(root / 'console-init') in ('new', 'planned_create', 'delivery_failed'))
    if need_delivery:
        required.append('ssh')
    if need_delivery and info.get('operator_key'):
        required.extend(['ssh-agent', 'ssh-add'])
    if needs_access and not dns_only and info.get('initialization') and _json((root / 'console/ordinary.auto.tfvars.json').read_bytes())['ordinary']['access_mode'] in ('public-ssh', 'public-http'):
        required.append('ssh')
    missing = [tool for tool in required if not shutil.which(tool)]
    if missing:
        ui.explain(tr('Install these tools and make sure they are on PATH: {0}. No plan was applied.', ', '.join(missing)))
        raise ValueError('missing tools')
    if deploying or authorize is not None:
        check_identity(ui, info, final=False)
    if info.get('route53_ingress') and not removing and (deploying or authorize is not None):
        from native_terraform_bundle import _status
        from native_endpoint_rule import inspect
        from core import AWS
        if _status(root / 'console') in ('new', 'planned_create'):
            try:
                target = info['route53_ingress']
                checked, covered = inspect(AWS(info['region']), info['account'], info['vpc'], target)
                require(checked == target and covered is False)
            except (SetupError, ValueError, KeyError, TypeError, AttributeError):
                ui.explain(tr('Cannot verify the Route 53 endpoint, its exclusive security group or the reviewed TCP 443 rule. Stop and check ownership, network interfaces and permissions.'))
                raise ValueError('Endpoint changed or unavailable') from None
    if info.get('private_zone') and not removing:
        from native_private_zone import check_conflict
        from native_terraform_bundle import _status
        if _status(root / 'dns') in ('new', 'planned_create'):
            check_conflict(ui, info)
    if before_review:
        before_review()
    if need_delivery and not info.get('operator_key'):
        ui.explain(tr('Load the reviewed EC2 key into a private SSH agent before resuming Console initialization.'))
        if not os.environ.get('SSH_AUTH_SOCK'):
            raise ValueError('No private SSH agent')
    if 'ssh' in required:
        ui.explain(tr('Public SSH requires ec2:GetConsoleOutput for the new instance to verify its host key. Keep the approved source IP unchanged.'))
    if need_delivery:
        ui.explain(tr('Terraform will deliver Console settings over the approved SSH path. It checks the EC2 host key first. No new ports are opened.'))
    elif not removing and info.get('runtime_delivery') and not info.get('console_init_sha256'):
        ui.explain(runtime_notice(info['runtime_delivery']))
    _prepare_providers(ui, root, info['stages'], authorize=authorize)
    ui.explain(tr('Checking the AWS account and Region for {0} in {1}.', info['account'], info['region']))
    check_identity(ui, info, final=True, removing=removing)
    if dns_only:
        return None
    if info['platform'] == 'eks':
        managed_accounts = bool(info.get('workloads'))
        missing_ok = managed_accounts and not removing and _status(root / 'accounts') in ('new', 'planned_create')
        if managed_accounts:
            config = _json(inputs['accounts'].read_bytes())['kubeconfig_path']
            prefix, uid = context(info, info['context'], info['namespace'], read, config=config, allow_missing=missing_ok)
            if not removing:
                from native_eks_resources import preflight
                try:
                    preflight(info, prefix, read, root)
                except SetupError as error:
                    ui.explain(str(error))
                    raise ProviderPreparationError() from None
            elif info.get('console_rbac') and _status(root / 'accounts') in ('installed', 'planned_destroy'):
                from eks_console_rbac import check_objects
                check_objects(info, prefix, read, pending=False)
            elif info.get('console_admin') and _status(root / 'console-access') in ('installed', 'planned_destroy'):
                from native_eks_resources import check_access
                check_access(info, read)
        elif info.get('eks_forward'):
            config = _json(inputs['console'].read_bytes())['kubeconfig_path']
            context(info, info['context'], info['namespace'], read, config=config)
        else:
            context(info, info['context'], info['namespace'], read)
        for name, path in inputs.items():
            values = _json(path.read_bytes())
            if 'kubeconfig_path' in values:
                # Verify the exact context used by the Helm provider too.
                auto = _json((root / name / 'ordinary.auto.tfvars.json').read_bytes())
                bound = auto if name == 'kafka' else auto['ordinary']
                prefix, _ = context(info, bound['kube_context'], bound['namespace'], read, config=values['kubeconfig_path'],
                                    **({'allow_missing': True} if missing_ok else {}))
                if info.get('eks_forward') and needs_access and name == 'console':
                    try:
                        require(read(prefix + ['auth', 'can-i', 'create', 'pods', '--subresource=portforward'], 10, text=True).strip() == 'yes')
                    except (subprocess.SubprocessError, OSError, ValueError):
                        ui.explain(tr('Cannot confirm pods/portforward access in {0}. Check kubectl and the approved role before retrying.', bound['namespace']))
                        raise ProviderPreparationError() from None
    if 'input_sha256' not in info:
        return None

    def check_console(stage, path):
        # Check the signed API only after installing Console.
        if stage.name != 'kafka':
            return True
        from final_deployment import wait_for_console_metadata
        from console_access import https_origin
        from verification_flow import service_identity
        original = _digest(path, private=True)
        values = _json(path.read_bytes())
        origin = supplied_origin = values.pop('console_endpoint')
        if 'eks_forward' in info:
            require(origin == forwarding.endpoint(info) == info['console_origin'])
        elif not origin and info['mode'] == 'new_console':
            from native_terraform_bundle import _status
            from native_terraform_ec2_bootstrap import _write_private
            require(_status(root / 'console') == 'installed' and _status(stage) == 'new')
            origin = https_origin(info.get('console_origin') or ui.prompt(
                tr('Confirmed HTTPS address of the new Console'), remember=False))
            if not ui.confirm_dialog(tr('Check the Console address'),
                    tr('Use {0} for signed Console requests to the reviewed environment?', origin),
                    accept=tr('Confirm and continue'), decline=tr('Keep the files and stop')):
                return False
        if not origin:
            ui.explain(tr('Set console_endpoint in {0} to the reviewed Console HTTPS address.', path))
            return False
        if 'eks_forward' not in info:
            require(https_origin(origin) == origin and (not info.get('console_origin') or origin == info['console_origin']))
        require(_kafka_digest(root, info, values) == info['input_sha256'])
        identity = service_identity(info, root)
        if not all(identity):
            ui.explain(tr('Provide the approved Console service account through AUTOMQ_BYOC_ACCESS_KEY and AUTOMQ_BYOC_SECRET_KEY for the Kafka stage.'))
            return False
        expected = dict(provider='aws', scope=info['account'], region=info['region'], vpc=info['vpc'],
                        environmentId=info['environment_id'], instancePlatform='K8S' if info['platform'] == 'eks' else 'IAAS')
        try:
            wait_for_console_metadata(ui, origin, identity, expected, new_console=info['mode'] == 'new_console')
        except SetupError as error:
            ui.show_error(tr('Console is not ready yet'), error)
            return False
        require(_digest(path, private=True) == original)
        if not supplied_origin:
            import tempfile
            with tempfile.TemporaryDirectory(dir=path.parent) as temp:
                replacement = Path(temp) / path.name
                _write_private(replacement, dict(values, console_endpoint=origin))
                os.replace(replacement, path)
        return dict(zip(('AUTOMQ_BYOC_ACCESS_KEY', 'AUTOMQ_BYOC_SECRET_KEY'), identity))

    return check_console


def dispatch(ui, source, operation, args):
    from configuration_checkpoint import locked
    try:
        with locked(folder(source).parent):
            result = _operate(ui, source, operation, args)
            if result and operation == 'deploy':
                import shlex
                from deployment_files import wizard_command
                from i18n import current_language
                root = folder(source)
                command = shlex.join([*wizard_command(), '--lang', current_language(), '--deploy-from', str(root.parent)])
                try:
                    from native_terraform_bundle import _status
                    info = load(root)
                    # After installation the readiness/client flow owns the recovery hint.
                    if _status(root / 'kafka') == 'installed':
                        return result
                    command = _aws_command(info, command)
                except (NativeError, SetupError, OSError, ValueError, KeyError, TypeError):
                    pass
                ui.explain(tr('After resolving the issue, resume from the same folder. The wizard checks the previous result before continuing.'))
                ui.show(command)
            return result
    except (SetupError, OSError):
        ui.explain(tr('Keep the original private deployment directory and close other wizard sessions before continuing.'))
        return 1


def prepare_operator_key(ui, stage, name, *, fresh, approval=None):
    from native_console_key import location, prepare
    try:
        key, public = location(stage)
        if key.parent.name != name:
            raise ValueError('key reference')
        if approval is not None:
            if not approval.confirmed or approval.root != stage.parent or approval.key != key:
                raise ValueError('Unexpected operator key')
        elif fresh and not os.path.lexists(key.parent) and not os.path.lexists(public):
            if not ui.confirm_dialog(tr('Prepare a dedicated Console SSH key'),
                    tr('Generate a local key at {0}? Back it up securely. Only its public key will go to AWS after you approve the plan.', key),
                    accept=tr('Create the local key'), decline=tr('Keep the files and stop')):
                return False
        prepare(stage, create=fresh)
        ui.explain(tr('Keep a secure backup of {0}. Uninstall leaves this private key on your machine.', key))
        return True
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        ui.explain(tr('Cannot verify the dedicated Console key. Check ssh-keygen. For a new deployment, prepare the key before preview. For a retry, restore the original key directory and public file. Do not replace the key.'))
        raise ValueError('operator key') from None


def _aws_command(info, command):
    import shlex
    # Only carry the named profile and reviewed region into copyable commands.
    profile = os.environ.get('AWS_PROFILE') or os.environ.get('AWS_DEFAULT_PROFILE')
    prefix = f'AWS_PROFILE={shlex.quote(profile)} ' if profile and profile.isprintable() else ''
    return prefix + f"AWS_REGION={shlex.quote(info['region'])} {command}"


def _ready_page(ui, root, info):
    import shlex
    from console_access import open_command
    from final_deployment import cleanup_command

    root = root.absolute()
    directory = root.parent
    ui.section(tr('Kafka is ready · {0} · {1}', info['name'], info['region']))
    ui.explain(tr('Service and listener checks passed. No messages were sent by these checks.'))
    ui.show(tr('Keep this deployment folder and its state · {0}', directory))
    ui.show('')
    if info['mode'] == 'new_console':
        if info.get('console_web') == 'public-http':
            from console_access import verified_web_origin, LOGIN_PATH, ConsoleProbeError, web_warning
            ui.explain('• Console · ' + web_warning())
            try:
                ui.show(verified_web_origin(root, info) + LOGIN_PATH)
            except ConsoleProbeError as error:
                ui.explain(str(error))
                ui.show(_aws_command(info, open_command(directory)))
        elif info.get('eks_forward'):
            ui.explain(tr('• Console · Open a separate local browser connection through EKS. Keep its terminal open.'))
            ui.show(_aws_command(info, open_command(directory)))
        elif info.get('initialization') == 'cloud-init-v1':
            public = runtime_delivery(root) == 'ssh-stdin-v1'
            ui.explain(tr('• Console · Open from the original computer. Keep the SSH tunnel open for public SSH access.')
                       if public else tr('• Console · Open from the approved private network on the original computer.'))
            ui.show(_aws_command(info, open_command(directory)))
        else:
            ui.explain(tr('• Console · Use the reviewed Console address and network.'))
        ui.show(initial_login_hint(directory / 'state/console', info['platform'] == 'eks'))
    elif info['mode'] != 'direct_eks':
        ui.explain(tr('• Console · Sign in to the existing Console with your own account.'))
    ui.show('')
    ui.explain('• Kafka · ' + ' / '.join('mTLS (SSL)' if x == 'SSL' else x for x in info['listeners']))
    if info['mode'] != 'direct_eks':
        ui.explain(tr('View bootstrap addresses in a private terminal only. Check the live addresses in Console if the saved output is stale.'))
        ui.show(shlex.join(['terraform', '-chdir=' + str(root / 'kafka'), 'output', '-json', 'endpoints']))
    else:
        ui.explain(tr('Use the Kafka service inside namespace {0}.', info['namespace']))
    ui.show('')
    ui.show('• ' + tr('Deployment guide · {0}', root / 'README.md'))
    if (root / 'verification/README.md').is_file():
        ui.show(tr('• Optional message test: {0}', root / 'verification/README.md'))

    ui.section(tr('Uninstall this deployment'))
    ui.explain(tr('Run from any directory. Review the full list and confirm once before anything is deleted.'))
    if info.get('retained_data_bucket'):
        ui.explain(tr('Uninstall keeps the S3 data bucket. Storage charges may continue.'))
    ui.show(_aws_command(info, cleanup_command(directory)))
    if info.get('removal_sha256'):
        ui.show(tr('• Terraform removal: {0}', directory / 'state/records/TERRAFORM-REMOVAL.md'))
    elif info.get('runtime_delivery'):
        ui.explain(tr('This older wizard installation has no Terraform delivery receipt. Use the original uninstall workflow. Do not create a console-init state for removal.'))


def recheck_hint(ui, root):
    import shlex
    from deployment_files import wizard_command
    from i18n import current_language
    ui.explain(tr('Kafka creation is recorded. Recheck only this cluster without deploying again:'))
    ui.show(shlex.join([*wizard_command(), '--lang', current_language(), '--check-ready-from', str(root.parent)]))


def _check_ready(ui, root, info):
    from verification_flow import ready, ReadinessReported
    code = 1
    try:
        ready(ui, root, info, None, None)
    except KeyboardInterrupt:
        code = 130
    except ReadinessReported:
        pass
    except forwarding.ForwardError as error:
        ui.explain(error.message)
    except ConsoleSSHError as error:
        ui.show_error(tr('Console SSH check failed'), error)
    except Exception:
        ui.explain(tr('Kafka readiness is unconfirmed. Check the recorded cluster ID, service status and listener addresses. Do not resubmit creation.'))
    else:
        _ready_page(ui, root, info)
        return 0
    recheck_hint(ui, root)
    return code


def _explain_eks_console_apply(ui, root, info):
    """Explain an uncertain first install without reading credentials or adopting the release."""
    import shlex
    from native_terraform_bundle import _status
    from native_terraform_lifecycle import CONTROL, _package, _read_journal

    if info.get('platform') != 'eks' or info.get('mode') != 'new_console':
        return False
    stage = root / 'console'
    inputs = root.parent / 'state/records/console.inputs.json'
    try:
        record = _read_journal(stage / CONTROL)
        if (not record or record['stage'] != 'uncertain' or record['state_sha256'] is not None
                or _package(stage) != ('helm_release.console', record['package_sha256'])
                or record['address'] != 'helm_release.console' or _status(root / 'kafka') != 'new'
                or _digest(inputs, private=True) != record['variables_sha256']):
            return False
        config = _json(inputs.read_bytes())['kubeconfig_path']
        ordinary = _json((stage / 'ordinary.auto.tfvars.json').read_bytes())['ordinary']
        release, ns, context = ordinary['release'], ordinary['namespace'], ordinary['kube_context']
        if (context != info['context'] or release != forwarding.RELEASE or not Path(config).is_absolute()
                or not all(x and x.isprintable() for x in (config, ns, context, str(stage)))):
            return False
    except (NativeError, OSError, ValueError, KeyError, TypeError, AttributeError, SetupError):
        return False

    ui.explain(tr('EKS Console · Helm installation unconfirmed. Earlier stages are retained. Kafka creation has not started.'))
    cmd = ['kubectl', '--kubeconfig', config, '--context', context, '-n', ns, 'get']
    ui.show(shlex.join([*cmd, 'statefulset/' + release, 'pod/' + release + '-0', 'pvc/' + release]))
    ui.show(shlex.join([*cmd, 'events', '--field-selector', 'involvedObject.name=' + release + '-0',
                        '--sort-by=.lastTimestamp']))
    ui.explain(tr('For FailedScheduling, check a single node in the selected zone for free CPU, memory, Pod slots and taints. For a Pending PVC, check scheduling, the StorageClass, CSI driver and volume zone.'))
    ui.show(shlex.join(['helm', '--kubeconfig', config, '--kube-context', context, '-n', ns,
                        'list', '--all', '--filter', '^' + release + '$']))
    ui.show(shlex.join(['terraform', '-chdir=' + str(stage), 'state', 'list']))
    ui.explain(tr('A Ready Pod can still have a failed Helm release. Keep the original folder. Do not repeat creation or approve a replacement. Resume to check whether an in-place repair is safe.'))
    return True


def _operate(ui, source, operation, args):
    from configuration_checkpoint import locked
    from native_terraform_bundle import _status
    from verification_flow import (deployment_choice, review, verify, cleanup_command,
                                   LOCAL, TEMPORARY, PENDING, check_choice, verification_command, temporary_scope)
    from verification import unfinished_runs
    from verification_runners import MANAGED_ACCESS, require
    root = folder(source)
    phase = 'bundle'
    try:
        info = load(root)
        if any(getattr(args, k, None) for k in ('cluster_only', 'receipt', 'console_url', 'legacy_console_launch',
                                                'execute_reviewed_deployment', 'include_created_resources')):
            raise ValueError('legacy option')
        preview = getattr(args, 'preview', False)
        phase = 'state'
        recovered = None
        if operation == 'deploy':
            from native_apply_recovery import interrupted, reconcile
            failed = interrupted(root, info)
            if failed:
                recovered = reconcile(ui, root, info, failed, args)
                if recovered is False:
                    if failed == 'console':
                        _explain_eks_console_apply(ui, root, info)
                    return 1
        from native_runtime_secret import STAGE as secret, bound, prepare as upgrade_unused, references
        from native_runtime_iam import STAGE, bound as bound_iam, legacy_parameter_grant
        managed = os.path.lexists(root / secret)
        if managed:
            bound(root, info)
        order = sequence(info, managed_secret=managed)
        # Data has its own retained-state check on deploy. Never open it for cleanup.
        status_by_name = {}
        for name in order:
            if name == 'data':
                continue
            try:
                status_by_name[name] = _status(root / name)
            except NativeError:
                if name != 'console-init':
                    raise
                ui.explain(tr('Console initialization cannot be confirmed. Keep the original state and inspect the delivery receipt and Console service. Do not resend the file or replace the instance.'))
                return 1
        groups = info.get('terraform_groups', {})
        iam = info.get('runtime_iam', {}).get('names', {})
        preparation = [n for n in order if n in groups or n == STAGE]
        states = [status_by_name[item['name']] for item in info['stages']]
        group_states = [status_by_name[n] for n in preparation]
        init_status = status_by_name.get('console-init')
        removing = operation == 'uninstall' or (operation == 'resume' and 'planned_destroy' in status_by_name.values())
        retire_failed = (operation == 'uninstall' and states == ['installed', 'new'])
        if init_status == 'delivery_failed' and not retire_failed and (
                operation != 'deploy' or preview or states != ['installed', 'new']):
            ui.explain(tr('Console delivery failed. Preserve the original folder and use --deploy-from to review a guarded retry. Kafka has not started.'))
            return 1
        if init_status:
            if states[-1] == 'installed':
                require(init_status == 'installed')
            if init_status not in ('new', 'destroyed'):
                require(states[0] == 'installed')
            if not removing and init_status in ('destroyed', 'planned_destroy'):
                raise ValueError('Initialization removal has started')
        from native_terraform_ec2_bootstrap import _write_private
        from native_terraform_lifecycle import lifecycle
        refs = root.parent / 'state/records/console.inputs.json'
        status_secret = status_by_name.get(secret)
        from native_storage import check as check_storage, notice
        eks_names = [name for name in order if name in info.get('eks_roots', {})]
        for i, name in enumerate(eks_names):
            if status_by_name[name] != 'installed':
                require(all(s in ('new', 'destroyed') for s in states + group_states +
                            [status_by_name[n] for n in eks_names[i + 1:]]))
        storage = info.get('storage_roots', {})
        mount_status = status_by_name.get('mounts')
        if mount_status:
            if mount_status != 'installed':
                require(all(s in ('new', 'destroyed') for s in states + group_states))
        if 'storage' in storage:
            disk_status = status_by_name['storage']
            if disk_status == 'installed':
                check_storage(root, info, installed=True)
            else:
                require(disk_status in ('new', 'planned_create') and mount_status in (None, 'new')
                        and all(s in ('new', 'destroyed') for s in states + group_states))
        if 'storage' in info:
            ui.explain(notice(info))
        zone = info.get('private_zone')
        if zone:
            from native_private_zone import installed as zone_id, check_conflict, verify_live, instructions
            dns_status = status_by_name['dns']
            if dns_status != 'installed':
                require(all(s in ('new', 'destroyed') for s in states + group_states))
                require(dns_status in (('installed', 'planned_destroy', 'destroyed') if removing else ('new', 'planned_create')))
                if not removing:
                    require(all(s == 'new' for s in states + group_states))
        clients = unfinished_runs(root, info) if removing else {}
        if clients:
            from cleanup import CleanupError
            token = next(iter(clients))
            def cleanup_hint():
                ui.explain(tr('Finish verification cleanup for run {0} before removing the deployment.', token))
                ui.show(cleanup_command(root.parent, token))
            if (operation != 'uninstall' or states[-1] != 'installed'
                    or len(clients) != 1 or clients[token].get('config') not in MANAGED_ACCESS
                    or not clients[token].get('access')):
                cleanup_hint()
                return 1
        if removing:
            ui.section(tr('Uninstall AutoMQ deployment') + ' · ' + info['name'])
            ui.explain(tr('AWS account {0} · {1} · VPC {2}', info['account'], info['region'], info['vpc']))
        bucket = info.get('retained_data_bucket')
        if operation == 'uninstall':
            # Use the full set of journal-checked stages, before filtering out
            # deleted consumers. An empty work list alone is not proof of removal.
            reversible = removal_order(order)
            if reversible and all(status_by_name[n] == 'destroyed' for n in reversible):
                from native_terraform_lifecycle import CONTROL, _lock_hash, _read_journal
                for name in reversible:
                    child = root / name
                    require(_read_journal(child / CONTROL)['lock_sha256'] == _lock_hash(child))
                    require(_json((child / 'terraform.tfstate').read_bytes())['resources'] == [])
                if zone:
                    from native_dns_cleanup import check_receipt
                    check_receipt(root, False)
                ui.section(tr('This deployment has already been uninstalled. No further action is needed.'))
                ui.explain(tr('Keep the original folder. Retained S3 data, persistent volumes and shared resources may still incur charges.'))
                diagnostics.mark_completed()
                return 0
        if bucket and removing and operation != 'uninstall':
            ui.explain(tr('! Data retention · Uninstall keeps S3 bucket {0} and its data. Storage charges may continue.', bucket['name']))
        if operation == 'readiness' or (not removing and states[-1] == 'installed'):
            if states[-1] != 'installed':
                ui.explain(tr('No confirmed Kafka installation. Check the original deployment record before continuing.'))
                return 1
            if preview:
                ui.explain(tr('Kafka is already recorded. No deployment plan was applied. See terraform/verification/README.md for optional client checks.'))
                return 0
            phase = 'readiness'
            with locked(root):
                require(load(root) == info)
                if operation == 'deploy' and getattr(args, 'with_verification', False):
                    from verification_flow import _independent_locked
                    return _independent_locked(ui, root, info, 'run', None) or 0
                result = _check_ready(ui, root, info)
                if not result:
                    diagnostics.mark_completed()
                return result
        names = [n for n in order if n in preparation or n in ('console', 'kafka')]
        if info.get('initialization') == 'cloud-init-v1':
            require(not any(getattr(args, k, None) for k in ('terraform_vars', 'terraform_console_ssh_key')))
            unused = not managed or status_secret in ('new', 'planned_create')
            update_reader = (not info.get('runtime_delivery') and unused and not os.path.lexists(refs)
                             and operation == 'deploy' and not getattr(args, 'terraform_console_vars', None))
            update_policy = (not removing and 'console' in iam and group_states[preparation.index(STAGE)]
                             in ('new', 'planned_create') and legacy_parameter_grant(bound_iam(root, info)))
            if update_reader or update_policy:
                if preview:
                    ui.explain(tr('This earlier export needs a local update. Run --deploy-from without --preview to review it. Preview made no changes.'))
                    return 0
                try:
                    require(operation == 'deploy' and unused)
                    info = upgrade_unused(ui, root, info, names + (['data'] if bucket else []),
                                          policy_only=not update_reader)
                except (ValueError, NativeError, OSError, KeyError, TypeError):
                    ui.explain(tr('Cannot safely update this export. Keep the original directory. Check earlier plans, keys and deployment records with the operator before resuming. No replacement was created.'))
                    raise
                if info is None:
                    diagnostics.pause()
                    return 0
                managed = False
                order = sequence(info)
            if info.get('runtime_delivery'):
                require(not managed)
        if managed:
            require(status_secret in (('installed', 'planned_destroy') if removing else ('installed',)))
            require(not getattr(args, 'terraform_console_vars', None))
            _write_private(refs, references(root, info))
            ui.explain(tr('This deployment keeps its original managed secret. Uninstall schedules its removal last, with seven days for recovery.'))
        phase = 'inputs'
        eks_pending = [n for n in eks_names if n not in RETAINED and status_by_name[n] not in ('new', 'destroyed', 'planned_create')]
        dns_only = (zone or mount_status) and not eks_pending and removing and all(s in ('new', 'destroyed') for s in states + group_states)
        inputs = {} if dns_only else inputs_for(ui, root, info, args, local=not removing and not preview)
        cfg = None
        if not removing and not preview and getattr(args, 'with_verification', False) is True:
            ui.set_step_info([info['name'], info['region'], ', '.join(info['listeners'])], [])
            cfg = deployment_choice(ui, root, info)
        # The retained root is intentionally outside the reversible stage list.
        # Uninstall never opens its state, initializes its provider or plans a destroy.
        prepare_bucket = False
        if bucket and not removing:
            from native_data_bucket import installed
            prepare_bucket = not installed(root, info)
            if prepare_bucket:
                status = _status(root / 'data')
                if (operation not in ('deploy', 'resume') or any(s != 'new' for s in states)
                        or status not in ('new', 'planned_create')
                        or (operation == 'resume' and status != 'planned_create' and not (zone and dns_status == 'planned_create'))):
                    raise ValueError('Check original data stage before continuing')
        extra = [n for n in order if n in storage or n in eks_names]
        # A DNS/mount-only retry must not require a deleted Console or its credentials.
        active = [n for n in order if (n != 'data' or prepare_bucket)
                  and (not removing or n not in RETAINED)
                  and (not dns_only or n in ('dns', 'mounts', secret))
                  and (not removing or n not in eks_names or n in eks_pending)]
        # console-init uses only the built-in provider; it stays in the approval.
        rows = {s['name']: s for s in info['stages']}
        dependencies = dict(info, stages=[rows.get(n, {'name': n}) for n in active if n != 'console-init'])
        phase = 'review'
        from native_deployment_review import DeploymentApproval, eligible
        approval = recovered
        if operation == 'deploy' and not preview and not managed and eligible(info, cfg):
            remaining = DeploymentApproval(root, info, inputs, cfg, [{'name': n} for n in active])
            if recovered:
                require(recovered.confirmed and recovered.info == info and recovered.pending == remaining.pending
                        and recovered.inputs == remaining.inputs and recovered.cfg == cfg)
                recovered.check_target()
            else:
                approval = remaining

        if init_status == 'delivery_failed' and not approval and not retire_failed:
            ui.explain(tr('Console initialization cannot be confirmed. Keep the original state and inspect the delivery receipt and Console service. Do not resend the file or replace the instance.'))
            return 1

        def separate_review():
            if info.get('eks_forward'):
                ui.explain(forwarding.notice(info))
            if info.get('efs_node_source') and not removing:
                ui.explain(tr('EFS · TCP 2049 from all interfaces using {0}, including shared nodes. The source group stays unchanged.', info['efs_node_source']))
            if info.get('console_web') == 'public-http':
                source = _json((root / 'console/ordinary.auto.tfvars.json').read_bytes())['ordinary']['group_plan']['source']
                ui.explain(tr('Test access · TCP 22 and 8080 from {0} only. HTTP exposes passwords and sessions in transit.', source))
            if zone:
                ui.explain(tr('Dedicated private zone · {0} · Route 53 charges apply', zone['name']))
                ui.explain(instructions(info))
            if bucket:
                ui.explain(tr('! Data retention · Uninstall keeps S3 bucket {0} and its data. Storage charges may continue.', bucket['name']))
            if not preview:
                ui.explain(tr('Review the permissions and resources for each stage before applying its plan.'))
            if info.get('runtime_iam'):
                ui.explain(tr('Dedicated EC2 roles and instance profiles: {0}. Review trust, runtime policies and the deployment permissions in iam/create-runtime-roles.json.', ', '.join(iam.values())))
            ui.explain(tr('Review these Terraform stages in dependency order: {0}. Each saved plan needs approval. Confirm AWS costs, IAM permissions and the cleanup scope before applying.', ', '.join(active)))
            review(ui, info, cfg)
        phase = 'dependencies'
        if approval:
            authorize = (lambda _, missing: require(not missing)) if recovered else approval.confirm
            check = prerequisites(ui, root, dependencies, inputs, authorize=authorize)
            if approval.confirmed:
                approval.bind_locks()
            else:
                # No combined review from the dependency preparer: require individual reviews.
                approval = None
        else:
            needed = dependencies
            if removing:
                needed = dict(dependencies, stages=[s for s in dependencies['stages']
                              if _status(root / s['name']) not in ('new', 'destroyed', 'planned_create')])
            check = prerequisites(ui, root, needed, inputs, deploying=not removing and not preview,
                                  removing=removing, before_review=None if removing else separate_review)
        require(load(root) == info)
        if cfg and cfg not in (PENDING, LOCAL, TEMPORARY) and info['platform'] == 'ec2':
            from verification_runners import ManagedClient
            try:
                client = ManagedClient(info, cfg, None, ui)
                client.check_document()
                if 'instance' in cfg:
                    require(client.instance(cfg['instance'], None) == 'running')
            except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
                ui.explain(tr('The approved SSM document or dedicated test client could not be verified. Check its version, contents, instance tags and read permissions.'))
                cfg = PENDING
                review(ui, info, cfg)
        phase = 'operator-key'
        if info.get('operator_key') and not removing:
            fresh = not preview and operation == 'deploy' and states[0] == 'new'
            if not prepare_operator_key(ui, root / 'console', info['operator_key'], fresh=fresh, approval=approval):
                diagnostics.pause()
                return 0

        phase = 'stages'

        authorized_access = False

        def consent(stage, action, plan_hash):
            nonlocal authorized_access
            require(load(root) == info and (action == 'delete') == removing)
            checking = stage.name == 'kafka' and cfg not in (None, PENDING)
            if stage.name == 'kafka' and not removing:
                review(ui, info, cfg)
            else:
                ui.explain(tr('AWS account {0} · {1} · {2}', info['account'], info['region'], stage.name))
            if stage.name == 'console-access':
                from native_eks_resources import access_notice
                ui.explain(access_notice(info))
            if stage.name == secret:
                spec = bound(root, info)
                ui.explain(tr('Dedicated Console settings in Secrets Manager: {0}. Only this deployment owns the secret.', spec['name']))
            elif managed:
                require(_status(root / secret) == 'installed')
                require(_json(refs.read_bytes()) == references(root, info))
            if stage.name == 'dns':
                ui.explain(tr('Dedicated private zone · {0} · VPC {1}', zone['name'], info['vpc']))
                if not removing:
                    check_conflict(ui, info)
            elif zone and stage.name in ('runtime-iam', 'console', 'kafka') and not removing:
                verify_live(info, zone_id(root, info))
            if stage.name == 'fs-sg' and info.get('efs_node_source') and not removing:
                ui.explain(tr('EFS · TCP 2049 from all interfaces using {0}, including shared nodes. The source group stays unchanged.', info['efs_node_source']))
            if stage.name == 'data':
                from native_data_bucket import check_binding
                check_binding(root, info)
                ui.explain(tr('New Kafka data bucket · {0} (retained after uninstall)', bucket['name']))
            elif stage.name != secret and bucket and not removing and not installed(root, info):
                raise ValueError('Missing retained bucket')
            if stage.name == STAGE and not removing:
                ui.explain(tr('Dedicated EC2 roles and instance profiles: {0}. Review trust, runtime policies and the deployment permissions in iam/create-runtime-roles.json.', ', '.join(iam.values())))
                if 'console' in iam:
                    ui.explain(tr('Check the Kafka role and security group in the saved plan.') if info.get('runtime_delivery') else
                               tr('Check the exact runtime secret version, Kafka role and security group in the saved plan.'))
            if stage.name == 'console' and not removing and 'cluster-sg' in groups and 'console' not in iam:
                ui.explain(tr('Before continuing, confirm the Console role can use this exact group. Review iam/console-cluster-sg.json with your administrator. No permissions were applied.'))
            if stage.name == 'console' and not removing and 'runtime_secret_arn' in next(s for s in info['stages'] if s['name'] == stage.name)['required_inputs']:
                ui.explain(tr('The new instance installs Console on first boot. Confirm its profile can read the approved secret version and that the image and package repositories are reachable.'))
            if stage.name == 'kafka' and not removing and info['mode'] != 'direct_eks':
                ui.explain(tr('Confirm that the environment is active and has a subscription or trial before creating Kafka.'))
            ui.explain(tr('Saved Terraform plan SHA-256: {0}', plan_hash))
            message = (tr('Permanently remove only the resources in this plan?')
                       if removing else tr('Apply this plan and authorize the client check and its cleanup? Charges may apply.')
                       if checking else tr('Apply this plan? AWS charges may apply.'))
            if checking and cfg == TEMPORARY:
                message += '\n' + temporary_scope(info)
            if stage.name == STAGE and not removing:
                message = tr('Create these IAM roles and instance profiles and grant the reviewed permissions?')
            if stage.name == 'console' and info.get('route53_ingress') and not removing:
                from native_endpoint_rule import authorization, consent as rule_notice
                ui.explain(rule_notice(info['route53_ingress']))
                message += '\n\n' + authorization(info['route53_ingress'], info['console_group'])
            if not ui.confirm_dialog(tr('Confirm the target, ownership, permissions and saved changes'), message,
                                     accept=tr('Confirm and continue'), decline=tr('Keep the files and stop')):
                return False
            require(load(root) == info)
            if checking:
                check_choice(root, info, cfg)
                authorized_access = cfg == TEMPORARY
            return True

        removal = None
        if operation == 'uninstall':
            from native_removal_review import RemovalReview
            ui.explain(tr('Checking saved state and preparing removal plans. No resources will be deleted before confirmation.'))
            removal = RemovalReview(root, info, inputs, active, preview)
            if not removal.pending:
                ui.explain(tr('No recorded resources remain to uninstall. S3 data and shared resources are retained.'))
                diagnostics.mark_completed()
                return 0

        def secret_only():
            consumers = [n for n in order if n in names or n == 'console-init']
            return all(_status(root / name) in ('new', 'destroyed') for name in consumers)

        def remove_zone():
            require(secret_only() and load(root) == info)
            if _status(root / 'dns') == 'destroyed':
                return 0
            if removal and removal.records:
                from native_dns_cleanup import retire_records
                if not removal.confirmed and not removal.authorize(ui):
                    return 0
                retire_records(ui, removal)
            ui.explain(tr('Checking the private zone owner, VPC and remaining records.'))
            return lifecycle(ui, root / 'dns', 'uninstall', bundle_root=root, preview=preview, review_delivery=removal or consent)

        def remove_mounts():
            require(secret_only() and load(root) == info)
            check_storage(root, info, installed=True)
            if removal and not removal.plan_stage:
                removal.plan_stage = lifecycle
            return lifecycle(ui, root / 'mounts', 'uninstall', bundle_root=root, preview=preview,
                             review_delivery=removal or consent)

        if dns_only:
            if mount_status and mount_status not in ('new', 'destroyed'):
                result = remove_mounts()
                if result or preview or _status(root / 'mounts') != 'destroyed':
                    return result
            if not zone:
                return 0
            result = remove_zone()
            if result or preview or not managed or _status(root / 'dns') != 'destroyed':
                return result
            return lifecycle(ui, root / secret, 'uninstall', bundle_root=root, review_delivery=removal or consent)
        if managed and removing and secret_only() and (not zone or _status(root / 'dns') == 'destroyed'):
            return lifecycle(ui, root / secret, 'uninstall', bundle_root=root, preview=preview, review_delivery=removal or consent)
        if prepare_bucket:
            result = lifecycle(ui, root / 'data', 'deploy', bundle_root=root, preview=preview,
                               review_delivery=approval or consent)
            if result or preview or not installed(root, info):
                if not result and not preview:
                    diagnostics.pause()
                return result
            operation = 'deploy'
        if zone and not removing:
            if dns_status != 'installed':
                result = lifecycle(ui, root / 'dns', 'deploy', bundle_root=root, preview=preview,
                                   review_delivery=approval or consent)
                if result or preview or _status(root / 'dns') != 'installed':
                    return result
                operation = 'deploy'
            identifier = zone_id(root, info)
            verify_live(info, identifier)
            if 'input_sha256' in info and not preview:
                _bind_dns_input(root, info, inputs['kafka'], identifier)
            for part in ('console', 'cluster'):
                if part not in iam and part not in info.get('workloads', {}):
                    ui.explain(tr('For the existing role, confirm access to zone {0} with the administrator before continuing. Review terraform -chdir=terraform/dns output -json {1}_dns_policy. No role was changed.', identifier, part))
        if not removing:
            for name in extra:
                if _status(root / name) != 'installed':
                    require(_status(root / name) in ('new', 'planned_create') and all(s == 'new' for s in states + group_states))
                    result = lifecycle(ui, root / name, 'deploy', inputs.get(name), bundle_root=root, preview=preview, review_delivery=approval or consent)
                    if result or preview or _status(root / name) != 'installed':
                        return result
                    operation = 'deploy'
                if name in storage:
                    check_storage(root, info, installed=True)
            if not preview and info.get('workloads') and info['mode'] != 'direct_eks':
                from native_eks_resources import check_access
                from verification_runners import read
                try:
                    if info.get('console_rbac'):
                        from eks_console_rbac import check_installed
                        check_installed(root, info, read)
                    else:
                        check_access(info, read)
                except (SetupError, KeyError, ValueError, OSError, subprocess.SubprocessError) as error:
                    if info.get('console_rbac'):
                        if isinstance(error, SetupError):
                            ui.explain(str(error))
                        ui.explain(tr('Check the Console service account, token mount and RBAC in the accounts stage. Resume from this folder after verification. Kafka was not submitted.'))
                        return 1
                    from native_eks_resources import access_notice
                    ui.explain(access_notice(info))
                    ui.explain(tr('Console access is unconfirmed. Verify the EKS grant and resume from the same directory. Kafka was not submitted.'))
                    return 1
        def run_bundle(plan_only):
            return bundle_lifecycle(ui, root, operation, inputs.get('kafka'), console_variables=inputs.get('console'),
                                    review_delivery=removal or approval or consent, stage_check=check,
                                    preview=plan_only, console_ssh_key=getattr(args, 'terraform_console_ssh_key', None))

        if clients:
            try:
                if not removal.review_with_client(ui, clients, run_bundle):
                    return 0
            except (CleanupError, SetupError, NativeError, ValueError, KeyError, TypeError, OSError, RuntimeError, subprocess.SubprocessError):
                cleanup_hint()
                return 1
        result = 0 if removing and eks_pending and secret_only() else run_bundle(preview)
        if result and not removing and not preview:
            _explain_eks_console_apply(ui, root, info)
        if removing and not result and not preview and secret_only():
            for name in removal_order(eks_pending):
                require(load(root) == info)
                if (name == 'workload-iam' and 'console' in info['workloads'] and not info.get('console_admin')
                        and not info.get('console_rbac')):
                    from verification_runners import aws, read
                    entries = read(aws(info['region'], 'eks', 'list-access-entries',
                                       '--cluster-name', info['context'].split('/')[-1]), 12)
                    if entries.get('nextToken') or info['workloads']['console']['arn'] in entries['accessEntries']:
                        ui.explain(tr('Ask the EKS administrator to remove the external Console entry before removing its IAM role. Resume uninstall from this folder.'))
                        return 1
                if removal:
                    removal.plan_stage = lifecycle
                result = lifecycle(ui, root / name, 'uninstall', inputs.get(name), bundle_root=root,
                                   review_delivery=removal or consent)
                if result or _status(root / name) != 'destroyed':
                    return result
        if mount_status and removing and not result and not preview and secret_only() and mount_status in ('installed', 'planned_destroy'):
            result = remove_mounts()
            if result or _status(root / 'mounts') != 'destroyed':
                return result
        if zone and removing and not result and not preview and secret_only():
            result = remove_zone()
            if result or not managed or _status(root / 'dns') != 'destroyed':
                return result
        if (managed and removing and not result and not preview and secret_only()
                and (not zone or _status(root / 'dns') == 'destroyed')):
            return lifecycle(ui, root / secret, 'uninstall', bundle_root=root, review_delivery=removal or consent)
        if result or preview or removing:
            return result
        if _status(root / 'kafka') != 'installed':
            diagnostics.pause()
            return 0
        phase = 'readiness' if cfg is None else 'verification'
        with locked(root):
            require(load(root) == info)
            if approval:
                require(not approval.pending and cfg == approval.cfg)
                approval.check_target()
            ui.explain(tr('Terraform recorded the deployment. Checking service readiness.'))
            if cfg in (None, PENDING):
                result = _check_ready(ui, root, info)
                if result:
                    return result
                if cfg == PENDING:
                    ui.explain(tr('Kafka is ready. Client verification is pending. Run the following command to finish setup and authorize verification without redeploying.'))
                    ui.show(verification_command(root))
                    diagnostics.pause()
                    from verification_flow import _independent_locked
                    result = _independent_locked(ui, root, info, 'run', None)
                    if result == 0:
                        diagnostics.mark_completed()
                    return result or 0
                if (not getattr(args, 'with_verification', False)
                        and sys.stdin.isatty() and sys.stdout.isatty()):
                    from verification_flow import offer_after_deployment
                    result = offer_after_deployment(ui, root, info)
                    if result:
                        diagnostics.verification_incomplete()
                        return result
                diagnostics.mark_completed()
                return 0
            ui.explain(tr('Terraform recorded the deployment. Client verification and cleanup are reported separately.'))
            if cfg == TEMPORARY:
                check_choice(root, info, cfg)
                if not (authorized_access or (approval and approval.confirmed)):
                    ui.explain(tr('Kafka is deployed. Authorize temporary access separately with --verify-from.'))
                    ui.show(verification_command(root))
                    return 1
            result = verify(ui, root, info, cfg, deployment=True)
            if not result:
                diagnostics.mark_completed()
            return result
    except Back:
        diagnostics.pause()
        return 0
    except KeyboardInterrupt:
        return 130
    except KafkaCreateUnconfirmed:
        explain_kafka_create(ui)
        if info.get('runtime_delivery') == 'ssh-stdin-v1':
            ui.explain(tr('To check SSH access without retrying creation, use --check-console-ssh with the original deployment folder.'))
        return 1
    except (ProviderPreparationError, IdentityCheckFailed):
        return 1
    except (SetupError, OSError, ValueError, NativeError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        from native_private_zone import ZoneConflict
        if isinstance(exc, ZoneConflict):
            ui.explain(str(exc))
            return 1
        diagnostics.record_event('deployment_check_failed', phase=phase)
        if phase == 'state' and operation != 'uninstall' and _explain_eks_console_apply(ui, root, info):
            return 1
        reasons = {
            'bundle': tr('Check the original deployment folder and its unmodified Terraform manifest.'),
            'state': tr('Check the stage records, ownership and local state. Do not remove files or replace existing resources.'),
            'inputs': tr('Check the original stage inputs and file permissions. Keep the deployment folder.'),
            'review': tr('The reviewed files or target could not be verified. Compare the export with the original review.'),
            'dependencies': tr('Check the pinned providers, lock files and target context before continuing.'),
            'operator-key': tr('Keep the original Console SSH key and public key file.'),
            'stages': tr('Check the stage records and saved plans before retrying. Do not resubmit an uncertain change.'),
            'readiness': tr('Kafka readiness is unconfirmed. Check the recorded cluster ID, service status and listener addresses. Do not resubmit creation.'),
            'verification': tr('Check the installed Kafka target and client setup. Resume with --verify-from without redeploying.'),
        }
        labels = {
            'bundle': tr('export verification'), 'state': tr('deployment record checks'),
            'inputs': tr('input preparation'), 'review': tr('deployment review'),
            'dependencies': tr('dependency and target checks'), 'operator-key': tr('SSH key preparation'),
            'stages': tr('Terraform execution'), 'readiness': tr('Kafka readiness check'),
            'verification': tr('Kafka client verification'),
        }
        ui.section(tr('Stopped during {0}', labels[phase]))
        ui.explain(reasons[phase])
        if phase not in ('stages', 'readiness', 'verification'):
            ui.explain(tr('This run did not start a Terraform apply.'))
        return 1

def operator_guide(root, info, *, output=None, portable=False, state=None):
    """The same package can be handed to an operator before any apply."""
    direct = info['mode'] == 'direct_eks'
    iam = info.get('runtime_iam', {}).get('names', {})
    ec2 = info.get('initialization') == 'cloud-init-v1'
    method = info.get('runtime_delivery')
    eks = info['platform'] == 'eks'
    bucket = info.get('retained_data_bucket')
    groups = info.get('terraform_groups', {})
    if not portable:
        _wizard_guide(root, info, output, state)
    permissions = {
        'deployment': {'references': ['iam/cluster-permissions.json'] +
                       ([] if direct else ['iam/console-permissions.json']),
                       'owners': [row['owns'] for row in info['stages']],
                       'prerequisites': ['sts:GetCallerIdentity'] + (['eks:DescribeCluster', 'Kubernetes namespace read and Helm release management'] if eks else [])
                       + (['Console namespace: get services and pods, create pods/portforward'] if info.get('eks_forward') else [])
                       + (['Instance profile reads only the reviewed runtime secret version'] if ec2 and not method else [])},
        'verification_only': {
            'kafka': ['Describe', 'Create', 'Write', 'Read', 'Delete'],
            'client': (['get namespaces', 'create/get/delete jobs', 'list/get pods', 'get pods/log']
                       if eks else ['ec2:DescribeInstances', 'ssm:GetDocument', 'ssm:DescribeInstanceInformation',
                                    'ssm:SendCommand', 'ssm:ListCommandInvocations', 'ssm:GetCommandInvocation']),
            'temporary_ec2_only': [] if eks else ['ec2:RunInstances', 'ec2:CreateTags', 'ec2:TerminateInstances',
                                                   'iam:PassRole for the approved test profile only']}}
    if info.get('workloads'):
        from native_eks_resources import permissions as permissions_for_eks
        permissions['deployment']['workload_identity'] = permissions_for_eks(info)
    if 'storage' in info:
        plan = info['storage']
        if plan.get('kind') == 'ebs':
            access = ['ec2:CreateVolume', 'ec2:AttachVolume', 'ec2:DetachVolume', 'ec2:DescribeVolumes', 'ec2:CreateTags']
        else:
            access = ['elasticfilesystem:Describe' + item for item in
                      ('FileSystems', 'MountTargets', 'MountTargetSecurityGroups', 'AccessPoints')]
            if plan['source'] == 'create':
                access.extend('elasticfilesystem:' + action for action in
                              ('CreateFileSystem', 'CreateAccessPoint', 'CreateMountTarget', 'TagResource', 'DeleteMountTarget'))
                access.extend('ec2:' + action for action in ('CreateNetworkInterface', 'DeleteNetworkInterface',
                              'DescribeNetworkInterfaces', 'DescribeSubnets', 'DescribeSecurityGroups', 'CreateSecurityGroup',
                              'DeleteSecurityGroup', 'AuthorizeSecurityGroupIngress', 'RevokeSecurityGroupIngress',
                              'RevokeSecurityGroupEgress', 'CreateTags'))
            if eks:
                access.append('Helm: static PV and namespaced PVC')
        permissions['deployment']['storage'] = dict(retained=True, source=plan['source'], review=access)
    elif eks and info['mode'] == 'new_console':
        permissions['deployment']['prerequisites'].append('Helm: gp3 StorageClass and namespaced PVC via EBS CSI')
    from verification_runners import supports_local
    if supports_local(info):
        checks = permissions['verification_only']
        checks['managed_ssm_client_only'] = checks.pop('client')
        checks['client'] = ['Verified Console SSH forwarding to the reviewed Kafka TLS listeners']
    if portable:
        checks = permissions['verification_only']
        permissions['verification_only'] = {'kafka': checks['kafka'], 'client': ['Client access to all Kafka brokers'],
                                             'optional_wizard_runners': {k: v for k, v in checks.items() if k != 'kafka'}}
    if ec2:
        if info.get('console_init_sha256') or _json((root / 'console/ordinary.auto.tfvars.json').read_bytes())['ordinary']['access_mode'] in ('public-ssh', 'public-http'):
            permissions['deployment']['prerequisites'].append('ec2:GetConsoleOutput')
    if info.get('console_web'):
        permissions['deployment']['prerequisites'].extend(['ec2:DescribeInstances', 'ec2:DescribeSecurityGroups'])
    if info.get('operator_key'):
        permissions['deployment']['console_key_pair'] = dict(name=info['operator_key'],
            actions=['ec2:ImportKeyPair', 'ec2:DescribeKeyPairs', 'ec2:CreateTags', 'ec2:DeleteKeyPair'])
    if 'private_zone' in info:
        permissions['deployment']['private_zone'] = dict(
            root='dns', name=info['private_zone']['name'], vpc=info['vpc'], owns='aws_route53_zone.kafka',
            outputs=['zone_id', 'zone_name', 'console_dns_policy', 'cluster_dns_policy'],
            actions=['route53:' + action for action in ('CreateHostedZone', 'AssociateVPCWithHostedZone',
                     'GetHostedZone', 'GetChange', 'ListHostedZonesByVPC', 'ChangeTagsForResource',
                     'ListTagsForResource', 'ListResourceRecordSets', 'DeleteHostedZone')] + ['ec2:DescribeVpcs'])
    if bucket:
        permissions['deployment']['references'].append('iam/create-data-bucket.json')
        permissions['deployment']['retained_data_bucket'] = bucket['name']
    if iam:
        permissions['deployment']['references'].append('iam/create-runtime-roles.json')
        permissions['deployment']['runtime_iam'] = dict(root='runtime-iam', names=iam)
    if info.get('console_group'):
        if info.get('route53_ingress'):
            permissions['deployment']['endpoint_rule'] = dict(
                endpoint=info['route53_ingress']['endpoint'], target=info['route53_ingress']['group'],
                source=info['console_group'], tcp=443, requires_separate_rule_authorization=True,
                actions=['ec2:DescribeVpcEndpoints', 'ec2:DescribeNetworkInterfaces', 'ec2:DescribeSecurityGroups',
                         'ec2:DescribeSecurityGroupRules', 'ec2:CreateTags', 'ec2:AuthorizeSecurityGroupIngress',
                         'ec2:RevokeSecurityGroupIngress'])
        permissions['deployment']['console_group'] = dict(name=info['console_group'],
            actions=['ec2:CreateSecurityGroup', 'ec2:CreateTags', 'ec2:DescribeSecurityGroups',
                     'ec2:DescribeSecurityGroupRules', 'ec2:AuthorizeSecurityGroupIngress',
                     'ec2:RevokeSecurityGroupIngress', 'ec2:RevokeSecurityGroupEgress',
                     'ec2:AuthorizeSecurityGroupEgress', 'ec2:DeleteSecurityGroup'])
    if groups:
        permissions['deployment']['security_groups'] = {
            'roots': list(groups), 'provider': 'hashicorp/aws',
            'actions': ['ec2:CreateSecurityGroup', 'ec2:CreateTags', 'ec2:DescribeSecurityGroups',
                        'ec2:DescribeSecurityGroupRules', 'ec2:AuthorizeSecurityGroupIngress',
                        'ec2:RevokeSecurityGroupEgress', 'ec2:AuthorizeSecurityGroupEgress',
                        'ec2:DeleteSecurityGroup']}
        if info.get('efs_node_source'):
            permissions['deployment']['security_groups']['node_source'] = info['efs_node_source']
            permissions['deployment']['security_groups']['actions'].append('ec2:RevokeSecurityGroupIngress')
        if 'cluster-sg' in groups and not portable:
            permissions['deployment']['after_cluster_sg'] = 'iam/console-cluster-sg.json'
    _write((output or root) / 'permissions.json', json.dumps(permissions, indent=2) + '\n')


def _wizard_guide(root, info, output, state):
    from resource_strategy import markdown
    direct = info['mode'] == 'direct_eks'
    iam = info.get('runtime_iam', {}).get('names', {})
    ec2 = info.get('initialization') == 'cloud-init-v1'
    method = info.get('runtime_delivery')
    eks = info['platform'] == 'eks'
    bucket = info.get('retained_data_bucket')
    groups = info.get('terraform_groups', {})
    from native_operator_guide import endpoint_notice
    lines = ['# ' + tr('Deploy the reviewed AutoMQ configuration'),
             tr('Review delivery.json for the account, Region, resource owners, provider pins and expected outputs. Keep relative paths intact. Choose one operator for this deployment.'),
             tr('Use Terraform 1.9 or later in the 1.x series. Secure the entire deployment directory. Private inputs, credentials, saved plans and state must stay with the authorized operator.'),
             tr('Before deployment, verify the reviewed network, capacity, storage and identity references with their owners. Review the permissions in iam. External resources remain under their current owners.'),
             tr('Transfer the fresh export with its folder layout intact before planning. The terraform directory alone omits private inputs and may omit charts. Transfer private material separately through an approved channel.'),
             tr('Keep state/records private. For a new EC2 Console, the wizard derives Kafka inputs after first boot.')
             if ec2 else tr('Protect state/records. Preserve the original inputs, state and charts for recovery and removal.'),
             *([endpoint_notice(info)] if info.get('route53_ingress') else []),
             *markdown(state or {}),
             '## ' + tr('Run Terraform independently'),
             tr('For a fresh export, run the commands from OUTPUT with umask 077. For each -var-file below, keep the supplied state/records/STAGE.inputs.json. Only if missing, create it from that stage’s inputs.example.json. Complete missing fields with reviewed values and upstream outputs. Keep private files at mode 0600.'),
             tr('Use one local state per stage. Never mix independent Terraform operations with wizard execution. If you use CI, keep the lock files, saved plans and state in your protected workspace. Your team owns removal.')]
    if output is None:
        from native_operator_guide import say, start_here, wizard_operations
        _write(root / 'OPTIONAL.md', wizard_operations(info))
        if not os.path.lexists(root.parent / 'README.md'):
            _write(root.parent / 'README.md', start_here(info))
        lines += [say('OUTPUT is the folder containing `terraform/`. After each apply, check the outputs and service readiness before proceeding.',
                      'OUTPUT 指包含 `terraform/` 的根目录。每次 apply 后核对输出和服务就绪状态，确认后再继续。'),
                  say('Check compute, storage, load balancer, DNS, traffic and subscription costs before deployment. Retained storage may still incur charges.',
                      '部署前核对计算、存储、负载均衡、DNS、流量和订阅费用。卸载后保留的存储可能继续计费。'),
                  '[' + say('Optional wizard commands', '可选的向导命令') + '](OPTIONAL.md)']
    if ec2:
        lines.append(initial_login_hint(Path('state/console'), False))
    if eks:
        if info.get('workloads'):
            from native_eks_resources import notice
            lines.extend([notice(info), tr('Verify the cluster, agent coverage or IAM OIDC trust, CSI drivers and namespace permissions before applying. Do not import existing identities.')])
            lines.append(tr('Set kubeconfig_path in state/records/accounts.inputs.json and the other Helm input files to the same approved absolute path. For kubectl, set KUBECONFIG to that file.'))
            if info.get('console_admin'):
                lines.append(tr('Review console-access separately. Apply it only after accounts. Verify the exact role and cluster before installing Console. Never import a shared entry.'))
            if info.get('eks_forward'):
                lines.append(tr('Allow get on services and pods and create on pods/portforward in the Console namespace. Use the matching API credentials from state/credentials/cmp-credentials.json.'))
        else:
            lines.append(tr('Check the exact EKS context and existing namespace. Supply an absolute kubeconfig_path for each Helm stage. Do not run helm install or apply the workload separately.'))
        if info.get('console_rbac'):
            if info.get('workloads'):
                lines.append(tr('Review terraform/accounts/chart/templates/console-rbac.yaml. Helm installs the broker account first, then the Console account and its grants. Verify token mounting and matching EKS OIDC issuers. Remove accounts only after Kafka and Console. Keep any external access grants.'))
            else:
                from eks_console_rbac import describe
                lines.extend([describe(info['console_rbac']), tr('Ask the owner to verify existing service accounts, token mounting and RBAC before installation. Terraform will not change those grants.')])
        if not info.get('workloads') and info.get('eks_forward'):
            lines.append(tr('Before Helm, prepare the approved namespace, service account, CSI driver and automq-console-config Secret from the private state/console/console-secret.json. Use its matching service keys from state/credentials/cmp-credentials.json, not the login password. Allow get on services and pods and create on pods/portforward in the Console namespace. Keep these files private.'))
        elif not info.get('workloads') and info['mode'] == 'new_console':
            lines.append(tr('Before installing Console, have your EKS operator prepare its reviewed service account, CSI driver and private configuration Secret. Confirm its HTTPS address and subscription before the Kafka stage.'))
        if info['mode'] == 'new_console' and 'storage' not in info:
            lines.append(tr('Check the EBS CSI driver and controller. Helm creates a dedicated encrypted gp3 StorageClass and a 20 GiB claim. Wait for the Pod to schedule and the claim to bind. Uninstall retains the PV and disk.'))
        if 'storage' in info:
            lines.append(tr('Require EFS CSI, VPC DNS and TCP 2049. Helm binds a new static PV and claim over TLS. Stop if the release, PV or claim name is already in use. After removal, check retained data and backups.'))
        if direct and info.get('workloads'):
            lines.append(tr('Check any referenced claims and Secrets before installation. Chart-generated TLS and credentials are for internal tests only.'))
        elif direct and 'storage' in info:
            lines.append(tr('Prepare both buckets, the metadata StorageClass, identity binding and server Secrets. Terraform installs the volume release before Kafka.'))
        if direct and not info.get('workloads') and 'storage' not in info:
            lines.append(tr('Prepare both buckets, the storage class, identity binding and any named claims and server Secrets. The Helm release owns only the objects in its chart. Check retained volumes after removal.'))
    if ec2 and output is not None:
        if info.get('operator_key'):
            lines += [tr('For independent deployment, run this local step once before planning Console. It requires Python 3.9+ and OpenSSH ssh-keygen. The wizard handles this step for local deployment.'),
                      '```sh\npython3 terraform/console/prepare-console-key.py\n```',
                      tr('Back up ~/.automq-console-keys/{0}/ securely. Keep the private key out of the bundle and version control. Only the public key goes into Terraform. Uninstall removes the dedicated EC2 key pair but keeps the local files. On retry, use the same operator directory.', info['operator_key'])]
        if method:
            lines.append(runtime_notice(method))
        else:
            lines.append(tr('For this earlier export, keep the approved SecretBinary version and the original console.inputs.json.'))
        if info.get('console_web') == 'public-http':
            from console_access import web_warning
            lines.extend([web_warning(), 'http://<public_ip>:8080/auth/login'])
        else:
            lines.append(tr('After first boot, run python3 setup.py --open-console-from OUTPUT. For a new public tunnel the wizard verifies the instance host key through EC2. Never replace a conflicting key. Keep the terminal open while browsing.'))
        lines.append(tr('The private Console API uses the private_ip output on port 8080. For tunnel access, use the reviewed forwarding configuration and original private key. A running EC2 instance alone does not confirm that Console is ready.'))
        lines.append(tr('For independent execution, supply the Console origin after startup using the private IP output or your approved SSH tunnel. Confirm the environment ID and subscription. The wizard derives its own Kafka input from the original private review.'))
    if not direct:
        lines.append(tr('For Kafka, load the Console API credentials securely into AUTOMQ_BYOC_ACCESS_KEY and AUTOMQ_BYOC_SECRET_KEY. Do not use the Kubernetes ServiceAccount or the Console login password.'))
        if not ec2:
            lines.append(tr('Use state/records/kafka.inputs.json for Kafka. For TLS, prepared_features.security holds the reviewed server material (certificate_chain, private_key and certificate_authority as applicable). The example redacts TLS and monitoring inputs. Never copy it over the prepared file.'))
        lines.append(tr('The AutoMQ provider can retain sensitive settings in the saved plan and state. Do not proceed unless that storage is approved.'))
    if bucket:
        base = 'terraform -chdir=terraform/data'
        lines += ['### ' + tr('Create the dedicated Kafka data bucket first'),
                  tr('This stage needs no inputs file. Review iam/create-data-bucket.json with your administrator. Confirm the bucket name is unused. Do not import an existing bucket.'),
                  '\n'.join(['```sh', base + ' init', base + ' validate', base + ' plan -out=review.tfplan',
                             base + ' show review.tfplan', base + ' apply review.tfplan',
                             base + ' output -raw bucket_name', '```']),
                  tr('Continue only if the output matches {0}. Keep terraform/data and its state. Never include this root in removal. S3 charges may continue.', bucket['name'])]
    if info.get('private_zone'):
        from native_private_zone import instructions
        from native_operator_guide import stage_commands
        lines += ['### dns · ' + info['private_zone']['name'], instructions(info), *stage_commands('dns', info),
                  tr('Set prepared_compute_specs.dns_zone in kafka.inputs.json to the verified zone_id. If there is a runtime-iam stage, use the same zone_id in runtime-iam.inputs.json.')]
    if 'storage' in info:
        from native_storage import notice
        lines.append(notice(info))
        for name in ('storage', 'mounts'):
            if name in info['storage_roots']:
                base = 'terraform -chdir=terraform/' + name
                lines += ['### ' + name, '\n'.join(['```sh', base + ' init', base + ' validate',
                          base + ' plan -out=review.tfplan', base + ' show review.tfplan',
                          base + ' apply review.tfplan', base + ' output', '```'])]
    order = sequence(info)
    eks_stages = [n for n in order if n in info.get('eks_roots', {})]
    for name in eks_stages:
        base = 'terraform -chdir=terraform/' + name
        args = ' -var-file=../../state/records/accounts.inputs.json' if name == 'accounts' else ''
        lines += ['### ' + name, '\n'.join(['```sh', base + ' init', base + ' validate',
                  base + ' plan' + args + ' -out=review.tfplan', base + ' show review.tfplan',
                  base + ' apply review.tfplan', '```'])]
    for name in groups:
        base = 'terraform -chdir=terraform/' + name
        field = 'prepared_compute_specs' if name == 'cluster-sg' else 'prepared_filesystem'
        lines += ['### ' + name,
                  tr('This security group stage has no input file. Check the VPC and ingress rules in the saved plan.'),
                  '\n'.join(['```sh', base + ' init', base + ' validate', base + ' plan -out=review.tfplan',
                             base + ' show review.tfplan', base + ' apply review.tfplan',
                             base + ' output -raw group_id', '```']),
                  tr('Verify the group in the reviewed VPC. Set {0}.security_groups in kafka.inputs.json to a list containing only this group_id.', field)]
        if name == 'fs-sg' and info.get('efs_node_source'):
            lines.append(tr('EFS · TCP 2049 from all interfaces using {0}, including shared nodes. The source group stays unchanged.', info['efs_node_source']))
            lines.append(tr('Before applying, check that Kafka nodes still use this group. After Kafka releases the mount targets, remove only fs-sg.'))
        if name == 'cluster-sg' and info['mode'] == 'existing_console':
            lines.append(tr('Before Kafka, ask the existing Console owner to verify ec2:RunInstances for this exact group ARN. Terraform will not modify the existing role.'))
        elif name == 'cluster-sg' and 'console' not in iam:
            lines.append(tr('Ask the IAM administrator to allow ec2:RunInstances for the Console role on this exact group ARN before starting Console. The wizard writes iam/console-cluster-sg.json after verifying the group. It does not attach policies.'))
    stages = info['stages']
    if iam:
        lines.append(tr('Review iam/create-runtime-roles.json separately from the runtime policies. Confirm the dedicated names are unused. Never import a role or profile.'))
        if 'console' in iam:
            if not method:
                lines.append(tr('Copy the same secret ARN and version from console.inputs.json into runtime-iam.inputs.json. Do not copy secret contents.'))
            if info['runtime_iam'].get('group_output'):
                lines.append(tr('Terraform reads group_id from the local cluster-sg state. Check the exact security group ARN in the Console policy.'))
            elif 'cluster-sg' in groups:
                lines.append(tr('Set cluster_group_id to the verified cluster-sg output. Check the exact security group ARN in the Console policy.'))
        if info['mode'] == 'existing_console':
            lines.append(tr('Ask the Console owner to verify access to this Kafka role. The wizard cannot change the existing Console role.'))
        needs_inputs = bool(info.get('private_zone')) or ('console' in iam and (not method or ('cluster-sg' in groups and not info['runtime_iam'].get('group_output'))))
        stages = [dict(name='runtime-iam', outputs=[key + '_profile' for key in iam], required_inputs=needs_inputs), *stages]
    for row in stages:
        name = row['name']
        base = 'terraform -chdir=terraform/' + name
        var_file = (' -var-file=../../state/records/' + name + '.inputs.json'
                    if row['required_inputs'] else '')
        lines += ['### ' + name, ', '.join(row['outputs']),
                  *(forwarding.guide(info) if name == 'kafka' and info.get('eks_forward') else []),
                  '\n'.join(['```sh', base + ' init', base + ' validate',
                             base + ' plan' + var_file + ' -out=review.tfplan',
                             base + ' show review.tfplan', base + ' apply review.tfplan', '```'])]
        if name == 'console' and method and output is not None:
            lines.append(tr('Independent operators: verify the instance ID and host identity using a trusted channel. On that instance, feed the original state/console/runtime.env bytes to sudo -n /usr/local/sbin/automq-receive-runtime on standard input. Never put the contents on the command line. Cloud-init checks the digest and starts Console after the data volume is mounted. Check the API before continuing.'))
        if name == 'runtime-iam':
            lines.append(tr('Verify that each profile contains the matching role before continuing. Remove this IAM stage after Kafka and Console and before the security groups. Keep reused identities.'))
    if output is None:
        from native_operator_guide import console_access, kafka_access
        if not direct:
            lines.extend(console_access(info))
        lines.extend(kafka_access(info))
    from native_operator_guide import destroy_commands, removal_intro
    files = {s['name'] for s in stages if s['required_inputs']} | {'accounts'}
    # An administrator handoff with its own runtime delivery omits the wizard receipt.
    order = removal_order([n for n in order if n != 'console-init'])
    lines.extend(removal_intro(order, direct=direct, eks=eks))
    for name in order:
        if name == 'dns':
            continue
        args = ' -var-file=../../state/records/' + name + '.inputs.json' if name in files else ''
        lines += ['### ' + name,
                  *(forwarding.guide(info) if name == 'kafka' and info.get('eks_forward') else []),
                  *destroy_commands(name, args)]
    if info.get('private_zone'):
        lines += ['### dns', tr('Remove DNS last. Verify the original ID, ownership tag and sole VPC association. Stop if anything except the original NS and SOA remains, or ownership is uncertain. Never force deletion.'),
                  *stage_commands('dns', info, destroy=True)]
    _write((output or root) / 'README.md', '\n\n'.join(lines) + '\n')
