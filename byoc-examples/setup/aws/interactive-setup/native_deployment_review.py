"""One reviewed deployment. Authority is never serialized or shared across invocations."""
from copy import deepcopy
import json
import re

from core import Back
from i18n import tr
from native_terraform_lifecycle import (CONTROL, SENSITIVE_STATE_WARNING, _addresses, _digest,
                                        _json, _package, _read_journal)
from verification_runners import LOCAL, TEMPORARY, require


def eligible(info, cfg):
    if info.get('workloads'):
        # Unresolved storage IDs, unreviewed origins and separately authorized
        # clients retain the individual plan gate.
        return (cfg is None and not info.get('storage') and
                (info['mode'] == 'direct_eks' or bool(info.get('console_origin'))))
    if 'storage' in info and info['storage'].get('kind') != 'ebs':
        # File system mounts need a separate plan review after the file system exists.
        return False
    # Helm releases, external clients and earlier readers need separate reviews.
    # An external role may require a new grant once the actual SG ID is known.
    if info.get('private_zone') and set(info.get('runtime_iam', {}).get('names', {})) != {'console', 'cluster'}:
        return False
    return (info['platform'] == 'ec2' and cfg in (None, LOCAL, TEMPORARY, 'verification-pending')
            and (info['mode'] == 'existing_console' or info.get('runtime_delivery') in
                 ('ssh-stdin-v1', 'admin-stdin-v1'))
            and ('cluster-sg' not in info.get('terraform_groups', {})
                 or 'console' in info.get('runtime_iam', {}).get('names', {})))


def read(path):
    return _json(path.read_bytes())


def rules(rows):
    # Inline rules are a set. Only normalize absent optional fields to
    # their empty values, never ignore an additional source or rule.
    result = []
    for row in rows:
        value = dict(row)
        for field, default in [('description', ''), ('ipv6_cidr_blocks', []),
                               ('prefix_list_ids', []), ('security_groups', []), ('self', False)]:
            if value.get(field) is None:
                value[field] = default
        for field in ('cidr_blocks', 'ipv6_cidr_blocks', 'prefix_list_ids', 'security_groups'):
            require(type(value[field]) is list)
            value[field] = sorted(value[field])
        result.append(json.dumps(value, sort_keys=True))
    return sorted(result)


def unknown(value):
    if isinstance(value, dict):
        return any(unknown(v) for v in value.values())
    if isinstance(value, list):
        return any(unknown(v) for v in value)
    require(type(value) is bool)
    return value


def same_values(expected, actual):
    return json.dumps(expected, sort_keys=True, allow_nan=False) == json.dumps(actual, sort_keys=True, allow_nan=False)


def kafka_values(value):
    # Provider object attributes omitted in HCL can be represented by null.
    if isinstance(value, dict):
        return {k: kafka_values(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [kafka_values(v) for v in value]
    return value


def resolve(value, variables):
    """Only resolve generated direct variable references. Never evaluate HCL."""
    if isinstance(value, list):
        return [resolve(item, variables) for item in value]
    if isinstance(value, dict):
        return {k: resolve(v, variables) for k, v in value.items()}
    if isinstance(value, str) and value.startswith('${(var.prepared_features.'):
        # Only the generator's exact expressions. The wizard never accepts
        # the administrator's null sentinel or evaluates a file expression.
        from native_terraform_package import protected_expressions
        for field, expr in protected_expressions().items():
            if value.startswith('${' + expr):
                require(resolve('${' + field + '}', variables) is not None)
                return resolve('${' + field + value[len(expr) + 2:], variables)
        raise ValueError('Unknown prepared feature binding')
    if isinstance(value, str) and value.startswith('${var.'):
        require(re.fullmatch(r'\$\{var(?:\.[a-z_0-9]+(?:\[\d+\])?)+\}', value))
        result = variables
        for part in value[6:-1].split('.'):
            key, _, index = part.partition('[')
            result = result[key]
            if index:
                result = result[int(index[:-1])]
        return result
    return value


def matches(expected, actual):
    # Providers can add computed attributes to declared objects.
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and matches(v, actual[k]) for k, v in expected.items())
    if isinstance(expected, list):
        return (isinstance(actual, list) and len(actual) == len(expected)
                and all(matches(x, y) for x, y in zip(expected, actual)))
    return type(expected) is type(actual) and expected == actual


def explain_mismatch(ui, stage):
    reasons = {
        'dns': tr('Cannot confirm the original private zone, VPC or owner. Keep the zone and check the DNS stage.'),
        'storage': tr('Check the encrypted Console data volume and availability zone.'),
        'data': tr('Check the bucket name, public access block and encryption.'),
        'cluster-sg': tr('Check the VPC, ports and allowed sources.'),
        'fs-sg': tr('Check the VPC, ports and allowed sources.'),
        'runtime-iam': tr('Check the role policies, trust and instance profiles.'),
        'console': tr('Check the instance, disks, key pair and security group bindings.'),
        'console-init': tr('Check the original SSH host key, delivery plan and receiver. Kafka has not started.'),
        'kafka': tr('Check the environment, network, Kafka settings and listener selection.'),
    }
    ui.explain(tr('Stopped at {0}. {1} Review the saved plan and original inputs privately before retrying.',
                  stage.name, reasons.get(stage.name, tr('Check the workload role, service account, reviewed grant and namespace.'))))


def check_changes(stage, plan, variables):
    """Complement validate_plan's exact address, IAM, SSH key and action checks."""
    resources = read(stage / 'main.tf.json')['resource']
    for change in plan['resource_changes']:
        kind, name = change['address'].split('.')
        delta = change['change']
        require(delta['actions'] == ['create'] and delta.get('before') is None
                and not delta.get('replace_paths') and not change.get('action_reason'))
        after = delta['after']
        require(isinstance(after, dict))
        flags = delta.get('after_unknown', {})
        require(isinstance(flags, dict))
        if kind == 'helm_release' or stage.name in ('workload-iam', 'console-access', 'oidc'):
            from native_eks_resources import review_change
            review_change(stage, change, resources, variables)
            continue
        if stage.name == 'runtime-iam':
            # native_runtime_iam.check_plan compares the exact policies, trust,
            # attachments, journal-bound group output and instance profiles.
            for field in ('name', 'role', 'assume_role_policy', 'policy', 'policy_arn'):
                require(not unknown(flags.get(field, False)))
            continue
        if kind == 'aws_vpc_security_group_ingress_rule':
            # validate_plan checks the archived SG reference and the live endpoint twice.
            require(stage.name == 'console' and name == 'console_https' and 'route53_ingress' in variables['ordinary'])
            continue
        spec = resolve({k: v for k, v in resources[kind][name].items() if k != 'lifecycle'}, variables)
        deferred = {
            'aws_instance': ('vpc_security_group_ids', 'user_data'),
            'aws_volume_attachment': ('instance_id', 'volume_id'),
            'aws_s3_bucket_public_access_block': ('bucket',),
            'aws_s3_bucket_server_side_encryption_configuration': ('bucket',),
        }.get(kind, ())
        for field in spec.keys() - set(deferred):
            if kind == 'aws_instance' and field in ('metadata_options', 'root_block_device'):
                # Computed volume IDs and other provider outputs are not configuration.
                mask = flags.get(field, [{}])
                require(mask is False or (isinstance(mask, list) and len(mask) == 1
                        and isinstance(mask[0], dict) and not any(unknown(mask[0].get(k, False)) for k in spec[field])))
                continue
            if (kind == 'automq_kafka_instance' and field == 'compute_specs'
                    and spec[field].get('deploy_type') in ('IAAS', 'K8S')
                    and isinstance(flags.get(field), dict)):
                # 0.4.10 computes unused attributes of the other deployment type.
                # Never exempt a configured field or a concrete value.
                mask = dict(flags[field])
                optional = ('key_pair', 'security_groups') if spec[field]['deploy_type'] == 'K8S' else (
                    'key_pair', 'kubernetes_namespace', 'kubernetes_service_account')
                for key in optional:
                    if key not in spec[field] and key not in after[field] and mask.get(key) is True:
                        del mask[key]
                require(not unknown(mask))
                continue
            require(not unknown(flags.get(field, False)))
        if 'account' in variables['ordinary']:
            require(after.get('region', variables['ordinary']['region']) == variables['ordinary']['region'])
        if 'tags' in spec:
            require(after.get('tags') == spec['tags'])
        if kind == 'aws_security_group':
            require(after['name'] == spec['name'] and after['vpc_id'] == spec['vpc_id'])
            for direction in ('ingress', 'egress'):
                require(rules(after[direction]) == rules(spec[direction]))
        elif kind == 'aws_instance':
            for field in ('ami', 'instance_type', 'availability_zone', 'subnet_id',
                          'iam_instance_profile', 'associate_public_ip_address'):
                require(same_values(after[field], spec[field]))
            require(after['key_name'] == variables['ordinary']['key_name']
                    and not after.get('security_groups') and not after.get('network_interface'))
            require(not after.get('user_data_base64') and not after.get('ebs_block_device'))
            if 'user_data' in spec:
                if variables['ordinary'].get('storage', {}).get('kind') == 'ebs':
                    from hashlib import sha1
                    from native_storage import retained, volume_id
                    ref = retained('data_volume_id')
                    require(ref in spec['user_data'] and not flags.get('user_data'))
                    rendered = spec['user_data'].replace(ref, volume_id(stage.parent)).replace('$${', '${').replace('%%{', '%{')
                    # AWS provider may expose its SHA-1 state representation.
                    require(after.get('user_data') in (rendered, sha1(rendered.encode()).hexdigest()))
                else:
                    require('${aws_ebs_volume.console_data.id}' in spec['user_data']
                            and not after.get('user_data') and flags.get('user_data') is True)
            if variables['ordinary']['generated_group']:
                require(spec['vpc_security_group_ids'] == ['${aws_security_group.console.id}']
                        and after.get('vpc_security_group_ids') in (None, [], [None])
                        and (flags['vpc_security_group_ids'] is True or same_values(flags['vpc_security_group_ids'], [True])))
            else:
                require(after['vpc_security_group_ids'] == spec['vpc_security_group_ids']
                        and not unknown(flags.get('vpc_security_group_ids', False)))
            for field in ('metadata_options', 'root_block_device'):
                require(matches([spec[field]], after[field]))
        elif kind == 'aws_ebs_volume':
            require(matches({k: spec[k] for k in ('availability_zone', 'size', 'type', 'encrypted')}, after))
        elif kind == 'aws_volume_attachment':
            require(after['device_name'] == spec['device_name'] and not after.get('force_detach'))
            for field, ref in [('instance_id', 'aws_instance.console'), ('volume_id', 'aws_ebs_volume.console_data')]:
                if field == 'volume_id' and variables['ordinary'].get('storage', {}).get('kind') == 'ebs':
                    from native_storage import retained, volume_id
                    require(spec[field] == retained('data_volume_id') and not flags.get(field)
                            and after[field] == volume_id(stage.parent))
                    continue
                require(spec[field] == '${' + ref + '.id}' and not after.get(field)
                        and delta['after_unknown'][field] is True)
        elif kind == 'aws_key_pair':
            require(after['key_name'] == spec['key_name'])
        elif kind == 'aws_route53_zone':
            require(stage.name == 'dns' and matches(spec, after))
        elif kind == 'aws_s3_bucket':
            bucket = variables['ordinary'][name if stage.name == 'buckets' else 'name']
            require(after['bucket'] == bucket and after['force_destroy'] is False)
        elif kind in ('aws_s3_bucket_public_access_block', 'aws_s3_bucket_server_side_encryption_configuration'):
            require(spec.pop('bucket') == '${aws_s3_bucket.' + name + '.id}' and not after.get('bucket')
                    and delta['after_unknown']['bucket'] is True)
            require(matches(spec, after))
            if 'rule' in spec:
                encryption = after['rule'][0]['apply_server_side_encryption_by_default'][0]
                require(not encryption.get('kms_master_key_id') and not after['rule'][0].get('bucket_key_enabled'))
        elif kind == 'automq_kafka_instance':
            for key in ('environment_id', 'name', 'version', 'compute_specs', 'features'):
                expected, actual = kafka_values(spec[key]), kafka_values(after[key])
                if key == 'features':
                    # authentication_methods is a set of strings in the provider.
                    for obj in (expected, actual):
                        methods = obj['security']['authentication_methods']
                        require(type(methods) is list and all(type(v) is str for v in methods)
                                and len(set(methods)) == len(methods))
                        methods.sort()
                require(same_values(expected, actual))
        else:
            raise ValueError('Unreviewed resource type')


def grouped_ports(rules):
    """Only combine identical protocols and sources. Preserve gaps in the port set."""
    grouped = {}
    for rule in rules:
        key = (rule['protocol'].upper(), ', '.join(sorted(rule['cidr_blocks'])))
        grouped.setdefault(key, []).append((rule['from_port'], rule['to_port']))
    for (protocol, source), intervals in grouped.items():
        combined = []
        for lo, hi in sorted(intervals):
            if combined and lo <= combined[-1][1] + 1:
                combined[-1] = (combined[-1][0], max(combined[-1][1], hi))
            else:
                combined.append((lo, hi))
        yield protocol, source, ', '.join(str(lo) if lo == hi else f'{lo}–{hi}' for lo, hi in combined)


class DeploymentApproval:
    """Single-use authorization over an ordered set of pinned, create-only roots."""

    def __init__(self, root, info, inputs, cfg, stages, *, recovery=None):
        from native_terraform_bundle import _status
        from native_console_key import location
        self.root = root
        self.info = deepcopy(info)
        self.cfg = deepcopy(cfg)
        self.confirmed = False
        self.inputs = {k: _digest(path, private=True) for k, path in inputs.items()}
        self.packages, self.pending, self.locks = {}, {}, {}
        self.key = None
        self.delivery_retry = None
        self.recovery = recovery
        for item in stages:
            name = item['name']
            stage = root / name
            if recovery and name == recovery[0]:
                require(not self.pending and _read_journal(stage / CONTROL)['stage'] == 'uncertain')
                self.packages[name] = _package(stage)
                self.locks[name] = _digest(stage / '.terraform.lock.hcl')
                continue  # Separate reconciliation gate. Never authorize another create here.
            status = _status(stage)
            if name == 'console-init' and status == 'delivery_failed':
                from native_terraform_lifecycle import _state_hash
                self.delivery_retry = _state_hash(stage)
                require(self.delivery_retry and not self.pending)
            else:
                require(name not in self.packages and status in ('new', 'planned_create', 'installed'))
            self.packages[name] = _package(stage)
            if status != 'installed':
                self.pending[name] = _read_journal(stage / CONTROL)
            lock = stage / '.terraform.lock.hcl'
            if lock.exists():
                self.locks[name] = _digest(lock)
        require('kafka' in self.pending and list(self.pending)[-1] == 'kafka')
        if info.get('operator_key'):
            self.key = location(root / 'console')[0]
            require(self.key.parent.name == info['operator_key'])
        self.check_target()

    def check_target(self):
        from native_terraform_delivery import load
        from native_terraform_ec2_bootstrap import verify_source
        from native_data_bucket import check_binding
        from verification_flow import check_choice
        require(load(self.root) == self.info)
        if self.info.get('retained_data_bucket'):
            check_binding(self.root, self.info)
        if self.info['mode'] == 'new_console' and self.info['platform'] == 'ec2':
            binding = read(self.root / 'bundle.json')['bootstrap']
            require(binding['source'] == '..')
            verify_source(dict(binding, source=str(self.root.parent)))
        if self.cfg in (LOCAL, TEMPORARY):
            check_choice(self.root, self.info, self.cfg)

    def confirm(self, ui, providers):
        from verification_flow import review_client
        require(not self.confirmed)
        info = self.info
        target = tr('AWS account {0} · {1} · Kafka {2} · {3}',
                    info['account'], info['region'], info['name'], ', '.join(info['listeners']))
        ui.section(tr('Deploy Kafka cluster {0}', info['name']))
        ui.explain(tr('AWS account {0} · {1} · VPC {2}', info['account'], info['region'], info['vpc']))
        if info.get('workloads'):
            from native_eks_resources import notice
            from native_eks_forward import notice as forward_notice
            notes = [target, notice(info)]
            if info.get('eks_forward'):
                notes.append(forward_notice(info))
            for key, label in [('private_zone', 'Dedicated private zone · {0} · Route 53 charges apply'),
                               ('retained_data_bucket', '! Data retention · Uninstall keeps S3 bucket {0} and its data. Storage charges may continue.')]:
                if info.get(key):
                    notes.append(tr(label, info[key]['name']))
            if info.get('efs_node_source'):
                notes.append(tr('EFS · TCP 2049 from all interfaces using {0}, including shared nodes. The source group stays unchanged.', info['efs_node_source']))
            notes.extend([tr('Check your subscription or trial. Compute, disks, S3, public IPv4 and traffic may incur charges.'),
                          tr(SENSITIVE_STATE_WARNING), *providers])
            details = [str(self.root / name / 'main.tf.json') for name in self.pending]
            ui.set_step_info(notes + details, [])
            for line in notes:
                ui.explain(line)
            scope = [info['context'], ' → '.join(self.pending), tr('Each plan is checked before use. Unexpected changes stop deployment.')]
            if info.get('console_admin') or info.get('console_rbac'):
                from native_eks_resources import access_notice
                scope.append(access_notice(info))
            if self.recovery:
                scope.insert(1, self.recovery[1])
            if not ui.confirm_dialog(tr('Authorize this deployment?'), '\n'.join(scope),
                                     accept=tr('Deploy'), decline=tr('Keep the files and stop')):
                raise Back()
            self.check_target()
            self.confirmed = True
            return
        ui.explain(tr('Environment {0} · {1}', info['environment_id'], ', '.join(info['listeners'])))
        services, supporting, identities, console_assets, network = [], [], [], [], []
        details = [target, tr('Terraform resource counts including attachments')]
        for name in self.pending:
            addresses = _addresses(self.packages[name][0])
            details.extend([f'{name} × {len(addresses)}', *addresses])
            if name == 'console-init':
                ui.explain('• ' + tr('Console initialization · Terraform transfers one protected file over pinned SSH and records delivery locally.'))
                continue
            values = read(self.root / name / 'ordinary.auto.tfvars.json')['ordinary']
            if name == 'dns':
                supporting.append(tr('Dedicated private zone · {0} · Route 53 charges apply', values['name']))
                ui.explain('• ' + tr('Dedicated private zone · {0} · VPC {1}', values['name'], info['vpc']))
                ui.explain('  ' + tr('Console and Kafka can read and update DNS records only in this dedicated zone.'))
            if name == 'storage':
                from native_storage import notice
                supporting.append(notice(info))
                ui.explain('• ' + notice(info))
            if name == 'data':
                supporting.append(tr('Dedicated S3 bucket'))
                ui.explain('• ' + tr('One private, encrypted S3 bucket. Uninstall keeps the bucket and its data.'))
                details.append(values['name'])
            if name in ('cluster-sg', 'fs-sg'):
                label = tr('Kafka security group') if name == 'cluster-sg' else tr('WAL file system security group')
                supporting.append(label)
                for protocol, source, ports in grouped_ports(values['rules']):
                    network.append(tr('{0} · {1} {2} from {3}', label, protocol, ports, source))
            if name == 'runtime-iam':
                roles = info['runtime_iam']['names']
                identities.append(tr('IAM roles and instance profiles ({0} pairs)', len(roles)))
                ui.explain('• ' + tr('IAM: {0} dedicated role and instance profile pairs.', len(roles)))
                if 'console' in roles:
                    ui.explain('  ' + tr('Console can launch Kafka instances with the reviewed instance role and security groups. Check the role permissions before proceeding.'))
                details.extend([*roles.values(), 'iam/create-runtime-roles.json',
                                'terraform/runtime-iam/ordinary.auto.tfvars.json'])
            if name == 'console':
                services.append(tr('1 Console instance'))
                ui.explain('• ' + tr('Console: one {0} instance, 20 GiB system disk and 20 GiB data volume.', values['instance_type']))
                if not values['generated_group']:
                    ui.explain(tr('Reuse the private Console security group. Its rules will not change.'))
                if values['generated_group']:
                    console_assets.append(tr('Console security group'))
                    ports = '22' if values['access_mode'] == 'public-ssh' else '22, 8080'
                    label = tr('Console public IPv4') if values['access_mode'] in ('public-ssh', 'public-http') else tr('Private Console')
                    network.append(tr('{0} · {1} {2} from {3}', label, 'TCP', ports, values['group_plan']['source']))
                if values['access_mode'] == 'public-http':
                    from console_access import web_warning
                    network.append(web_warning())
                details.extend([values['subnet'], values['access_mode']])
                if self.key:
                    console_assets.append(tr('Console SSH key pair'))
                    ui.explain('  ' + tr('Only the SSH public key goes to AWS. Back up the local private key.'))
                    details.append(str(self.key))
            if name == 'kafka':
                spec = values['compute_specs']
                nodes = spec['reserved_node_count']
                services.append(tr('Kafka cluster (1 reserved node)') if nodes == 1 else
                                tr('Kafka cluster ({0} reserved nodes)', nodes))
                wal = values['features']['wal_mode']
                wal_label = {'EBSWAL': 'EBS WAL', 'S3WAL': 'S3 WAL'}.get(wal, wal)
                ui.explain('• ' + tr('Kafka: {0} reserved nodes · {1} · {2}',
                                      spec['reserved_node_count'], ', '.join(spec['instance_types']), wal_label))
                details.extend(info['subnets'])
        if network:
            ui.section(tr('New access rules'))
            for line in network:
                ui.explain('• ' + line)
            if info.get('route53_ingress') and 'console' in self.pending:
                from native_endpoint_rule import consent
                ui.explain(tr('New security groups allow outbound traffic to all IPv4 addresses.'))
                ui.explain(consent(info['route53_ingress']))
                details.append(consent(info['route53_ingress']))
            else:
                ui.explain(tr('New security groups allow outbound traffic to all IPv4 addresses. Existing groups are unchanged.'))
        ui.section(tr('Cost and local storage'))
        ui.explain('• ' + tr('Check your subscription or trial. Compute, disks, S3, public IPv4 and traffic may incur charges.'))
        ui.explain('! ' + tr(SENSITIVE_STATE_WARNING))
        if providers:
            pins = dict.fromkeys(row.partition(' · ')[2] for row in providers)
            ui.explain(tr('Download missing providers locally before planning: {0}', ', '.join(pins)))
            details.extend(providers)
        else:
            ui.explain(tr('The pinned providers are already available locally.'))
        if self.cfg is not None:
            review_client(ui, info, self.cfg)
        ui.set_step_info(details, [])
        ui.explain(tr('Review resource addresses and policy files in the summary (F2 or :summary).'))
        scope = [tr('Create for {0}', info['name']), ' · '.join(services)]
        extra = [' · '.join(rows) for rows in (supporting, console_assets, identities) if rows]
        if extra:
            scope.extend(['', *extra])
        if self.cfg == TEMPORARY:
            from verification_flow import temporary_scope
            scope.extend(['', temporary_scope(info)])
        if 'console' in self.pending and info.get('console_web') == 'public-http':
            scope.extend(['', tr('Test access · TCP 22 and 8080 from {0} only. HTTP exposes passwords and sessions in transit.',
                                 read(self.root / 'console/ordinary.auto.tfvars.json')['ordinary']['group_plan']['source'])])
        if 'console' in self.pending and info.get('route53_ingress'):
            from native_endpoint_rule import authorization
            scope.extend(['', authorization(info['route53_ingress'], info['console_group'])])
        if self.recovery:
            scope.insert(0, self.recovery[1])
        if self.delivery_retry:
            scope.extend(['', tr('Retry Console delivery only if the receiver is still empty. Terraform replaces only the failed local receipt, never the EC2 instance. Kafka starts after Console is ready.')])
        scope.extend(['', tr('Each plan is checked before use. Unexpected changes stop deployment.')])
        if not ui.confirm_dialog(tr('Authorize this deployment?'),
                                 '\n'.join(scope),
                                 accept=tr('Deploy and verify') if self.cfg in (LOCAL, TEMPORARY) else tr('Deploy'),
                                 decline=tr('Keep the files and stop')):
            raise Back()
        self.check_target()
        self.confirmed = True

    def bind_locks(self):
        require(self.confirmed)
        self.check_target()
        for name, package in self.packages.items():
            child = self.root / name
            from native_terraform_lifecycle import _lock_hash
            digest = _lock_hash(child)
            require(self.locks.setdefault(name, digest) == digest and _package(child) == package)

    def check_plan(self, stage, action, record, plan, variables, *, transfer_pin=None):
        from native_data_bucket import installed
        from native_terraform_bundle import _status
        self.check_target()
        name = stage.name
        retry = name == 'console-init' and self.delivery_retry is not None
        require(self.confirmed and stage.parent == self.root and action == 'create'
                and name == next(iter(self.pending), None)
                and ((retry and record['state_sha256'] == self.delivery_retry) or (not retry and record['state_sha256'] is None) or
                     (name == 'kafka' and 'rejection_sha256' in record and self.pending[name] is not None))
                and self.packages[name] == _package(stage) and record['lock_sha256'] == self.locks[name])
        if retry:
            require(self.pending[name] == _read_journal(stage / CONTROL))
        elif self.pending[name] is not None:
            require(self.pending[name] == dict(record, schema_version=1))
        if name != 'data' and self.info.get('retained_data_bucket'):
            require(installed(self.root, self.info))
        for prior in self.packages:
            if prior == name:
                break
            require(_status(self.root / prior) == 'installed')
        if name == 'kafka' and self.info.get('workloads') and 'input_sha256' in self.info:
            from native_terraform_delivery import _kafka_digest
            payload = read(variables)
            require(payload.pop('console_endpoint') == self.info['console_origin']
                    and _kafka_digest(self.root, self.info, payload) == self.info['input_sha256'])
        elif name == 'kafka' or name in self.inputs:
            require(self.inputs[name] == record['variables_sha256'])
        if name == 'console-init':
            from native_console_init import check_plan
            check_plan(stage, plan, action, stage / CONTROL / record['plan_file'], transfer_pin=transfer_pin, retry=retry)
            del self.pending[name]
            return _digest(stage / CONTROL / record['plan_file'], private=True)
        values = read(stage / 'ordinary.auto.tfvars.json')
        supplied = read(variables)
        require(not set(values).intersection(supplied))
        values.update(supplied)
        require(same_values({k: r['value'] for k, r in plan['variables'].items()}, values))
        check_changes(stage, plan, values)
        del self.pending[name]
        return _digest(stage / CONTROL / record['plan_file'], private=True)
