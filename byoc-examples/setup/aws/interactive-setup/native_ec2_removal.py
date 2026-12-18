"""Proof for zero-instance destroy checks on installed compute and Helm stages."""
import json
import re
from hashlib import sha256

from native_group_destroy import _require, _same, _verify_archive
from native_terraform_lifecycle import (CONTROL, _addresses, _digest, _json, _match_record,
                                        _package, _read_journal, _state_hash)


def _same_checks(actual, expected):
    # Terraform serializes checks from maps. Order may differ even between
    # state and plan. Compare whole records, preserving duplicate counts.
    def canonical(rows):
        return sorted(json.dumps(row, sort_keys=True, allow_nan=False) for row in rows)
    return type(actual) is list and canonical(actual) == canonical(expected)


def _bound_condition(expr, inputs):
    # Re-evaluate only the two generated WAL predicates. Do not allow arbitrary
    # comprehensions or distinct() in the generic destroy proof.
    groups = ('${try(length(setsubtract(toset(keys(var.prepared_filesystem)), toset(["security_groups", "subnet_ids"]))) == 0'
              ' && length(var.prepared_filesystem.security_groups) > 0 && alltrue([for group in '
              'var.prepared_filesystem.security_groups : length(trimspace(group)) > 0]), false)}')
    subnets = ('${try(length(distinct(var.prepared_filesystem.subnet_ids)) >= 3 && alltrue([for subnet in '
               'var.prepared_filesystem.subnet_ids : length(trimspace(subnet)) > 0]), false)}')
    if expr in (groups, subnets):
        fs = inputs.get('prepared_filesystem') if isinstance(inputs, dict) else None
        _require(type(fs) is dict and set(fs) <= {'security_groups', 'subnet_ids'})
        values = fs.get('security_groups' if expr == groups else 'subnet_ids')
        _require(type(values) is list and values and all(type(v) is str and v.strip() for v in values))
        _require(expr == groups or len(set(values)) >= 3)
        return '${true}'
    # Only wizard-owned installs have a pinned, non-null variables file.
    # Prove that the file branch is unreachable for the exact saved inputs;
    # never read administrator files to discharge an unknown destroy check.
    from native_terraform_package import protected_expressions
    for field, binding in protected_expressions().items():
        if binding not in expr and not expr.startswith('${(' + field + ' != null ?'):
            continue
        value = inputs
        for key in field.split('.')[1:]:
            _require(isinstance(value, dict) and key in value)
            value = value[key]
        _require(value is not None)
        if '.security.' in field:
            _require(isinstance(value, str) and value.strip())
            digest = sha256(value.encode()).hexdigest()
            if expr == '${sensitive(sha256(' + binding + ')) == "' + digest + '"}':
                return '${true}'
        elif re.fullmatch(re.escape('${(' + field + ' != null ? true : filesha256("${path.module}/../../secrets/kafka/features.json") == "') +
                          '[0-9a-f]{64}' + re.escape('")}'), expr):
            return '${true}'
        expr = expr.replace(binding, field)
    return expr


def _verify_expressions(definition, raw, kafka, inputs=None):
    checks = definition['lifecycle']['precondition']
    first = '${filesha256("${path.module}/ordinary.auto.tfvars.json") == "' + sha256(raw).hexdigest() + '"}'
    second = '${var.ordinary == jsondecode(file("${path.module}/ordinary.auto.tfvars.json")).ordinary}'
    _require([c['condition'] for c in checks[:2]] == [first, second])
    _require(len(checks) > 2 if kafka else len(checks) == 2)
    # The remaining Kafka expressions can depend only on the *same* inputs
    # and deterministic operations. No file reads, time, references to live
    # resources, user-defined functions, or interpolation in string literals.
    functions = set('jsonencode keys length setintersection setsubtract toset try alltrue trimspace contains'.split())
    for row in checks[2:]:
        expr = row['condition']
        if kafka and 'file' in expr:
            expr = _bound_condition(expr, inputs)
        _require(expr.startswith('${') and expr.endswith('}') and re.fullmatch(
            r'[a-zA-Z0-9_.{}",() \[\]:&=><!\-]+', expr[2:-1]))
        text = re.sub(r'"[a-zA-Z0-9_.-]*"', '', expr[2:-1])
        _require('"' not in text and '::' not in text)
        _require(set(re.findall(r'([a-zA-Z_0-9]+)\s*\(', text)) <= functions)
        _require(set(re.findall(r'(?<![.\w])([a-zA-Z_]\w*)', text)) <=
                 functions | {'var', 'true', 'false', 'null', 'for', 'n', 'in'})


def _iam_variables(parent, info, main, raw, inputs):
    # No instances of these variable checks survive destroy. Reconstruct the
    # exact validations and prove them again against the installed SG binding.
    from native_runtime_iam import bound, bindings, render, _patterns
    target = bound(parent, info)
    if info.get('private_zone'):
        _require(target and target.get('private_zone') == info['private_zone'] and
                 ('console' not in target['roles'] or target.get('runtime_delivery') in ('ssh-stdin-v1', 'admin-stdin-v1')))
    elif info['mode'] == 'existing_console':
        _require(target and set(target['roles']) == {'cluster'} and target['deferred_group'] is False)
    else:
        _require(target and target.get('deferred_group') is True and (
            target.get('runtime_delivery') == 'ssh-stdin-v1' or
            ((info.get('route53_ingress') or target.get('group_output')) and target.get('runtime_delivery') == 'admin-stdin-v1')))
    original = render(target)
    _require(main == original['main.tf.json'].encode() and raw == original['ordinary.auto.tfvars.json'].encode())
    _require(set(inputs) == set(_patterns(target)) and _same(inputs, bindings(parent, target)))


def prove_destroy(directory, saved, plan):
    """Re-use a recorded passing evaluation only with identical pure inputs."""
    from native_terraform_delivery import load
    from native_terraform_ec2_bootstrap import KAFKA_VARS
    from native_terraform_ec2_console import PUBLIC_ADDRESSES
    parent = directory.parent
    info = load(parent)
    workload = directory.name in info.get('eks_roots', {})
    consumer = directory.name == 'kafka' and 'input_sha256' in info
    helm = info['platform'] == 'eks' and (directory.name in ('console', 'accounts') or
            (directory.name == 'kafka' and info['mode'] == 'direct_eks'))
    if workload or helm:
        from native_storage import VOLUME
        _require(info['platform'] == 'eks' and directory.name in ('workload-iam', 'accounts', 'console-access', 'console', 'kafka'))
    elif consumer:
        _require(info['mode'] == 'existing_console' or (info['platform'] == 'eks' and info['mode'] == 'new_console'))
    elif (info.get('private_zone') or info.get('route53_ingress') or info.get('storage')
          or (directory.name == 'runtime-iam' and info.get('runtime_iam', {}).get('group_output'))):
        _require((info['mode'] == 'new_console' and info.get('runtime_delivery') in ('ssh-stdin-v1', 'admin-stdin-v1'))
                 or (info['mode'] == 'existing_console' and directory.name == 'runtime-iam'))
    elif info['mode'] == 'existing_console':
        _require(directory.name == 'runtime-iam')
    else:
        _require(info['mode'] == 'new_console' and info.get('runtime_delivery') == 'ssh-stdin-v1')
    kafka = directory.name == 'kafka'
    iam = directory.name == 'runtime-iam'
    _require(workload or kafka or iam or directory.name == 'console')
    kind, name = ('automq_kafka_instance', 'kafka') if kafka else ('aws_instance', 'console')
    address = kind + '.' + name
    expected = address if kafka else list(PUBLIC_ADDRESSES)
    checks = [dict(address=dict(kind='resource', mode='managed', type=kind, name=name, to_display=address),
                   status='unknown')]
    ingress = directory.name == "console" and info.get("route53_ingress")
    if ingress:
        from native_endpoint_rule import RULE, READS
        from native_terraform_ec2_console import GROUP_ADDRESSES
        expected = sorted([*(PUBLIC_ADDRESSES if info.get("operator_key") else GROUP_ADDRESSES), RULE])
        checks.append(dict(address=dict(kind='resource', mode='managed', type=RULE.split('.')[0],
                                       name='console_https', to_display=RULE), status='unknown'))
    if helm:
        expected = _package(directory)[0]
        _require(workload or expected == ('helm_release.console' if not kafka else
                 VOLUME if 'storage' in info else 'helm_release.kafka'))
        checks = [dict(address=dict(kind='resource', mode='managed', type='helm_release',
                                    name=item.split('.')[1], to_display=item), status='unknown')
                  for item in _addresses(expected)]
    elif directory.name == 'console' and 'storage' in info:
        from native_storage import mounts
        # Match dedicated and referenced keys/groups independently.
        expected = (['aws_key_pair.console'] if info.get('operator_key') else [])
        if info.get('console_group'):
            expected.append('aws_security_group.console')
        if ingress:
            expected.append(RULE)
        plan_storage = info['storage']
        additions = (['aws_volume_attachment.console_data'] if plan_storage.get('kind') == 'ebs'
                     else mounts(1) if plan_storage['source'] == 'create' else [])
        expected = sorted(expected + ['aws_instance.console', *additions])
    if workload:
        expected = _package(directory)[0]
        if not helm:
            checks = []
        checks.append(dict(address=dict(kind='var', name='ordinary', to_display='var.ordinary'), status='unknown'))
    if iam:
        from native_runtime_iam import KINDS
        expected = KINDS['native_ec2_iam_cluster_console']
        keys = ['cluster_group_id', 'ordinary']
        if info.get('private_zone') or info['mode'] == 'existing_console' or info['runtime_iam'].get('group_output'):
            from native_runtime_iam import bound, _patterns
            target = bound(parent, info)
            expected = KINDS['native_ec2_iam_' + '_'.join(sorted(target['roles']))]
            keys = sorted(['ordinary', *_patterns(target)])
        checks = [dict(address=dict(kind='var', name=key, to_display='var.' + key), status='unknown')
                  for key in keys]
        _require(not any(k in plan for k in ('diagnostics', 'problems')))
    _require(saved.parent == directory / CONTROL and plan['format_version'] == '1.2'
             and _same_checks(plan['checks'], checks) and plan['planned_values'] == {'root_module': {}}
             and plan['complete'] is True and plan['errored'] is False
             and not any(k in plan for k in ('diagnostics', 'problems', 'resource_drift',
                                              'deferred_changes', 'action_invocations')))
    record = _read_journal(directory / CONTROL)
    _require(record and record['stage'] in ('installed', 'planned_destroy') and record['address'] == expected)
    _match_record(record, *_package(directory), _state_hash(directory))
    if record['stage'] == 'planned_destroy':
        _require(record['plan_file'] == saved.name and _digest(saved, private=True) == record['plan_sha256'])
    lock = directory / '.terraform.lock.hcl'
    _require(_digest(lock) == record['lock_sha256'])
    main = (directory / 'main.tf.json').read_bytes()
    _verify_archive(saved, main, lock.read_bytes())
    raw = (directory / 'ordinary.auto.tfvars.json').read_bytes()
    config = _json(main)
    external = parent.parent / 'state/records' / KAFKA_VARS if kafka else directory / CONTROL / 'empty-input.json'
    if helm or consumer:
        external = parent.parent / 'state/records' / (directory.name + '.inputs.json')
    elif iam:
        external = parent.parent / 'state/records/runtime-iam.inputs.json'
    _require(_digest(external, private=True) == record['variables_sha256'])
    inputs, values = _json(external.read_bytes()), _json(raw)
    if workload:
        _require(set(inputs) == ({'kubeconfig_path'} if helm else set()))
        _require(set(values) == {'ordinary'} and config['variable']['ordinary']['validation'][0]['condition'] ==
                 '${filesha256("${path.module}/ordinary.auto.tfvars.json") == "' + sha256(raw).hexdigest()
                 + '" && var.ordinary == jsondecode(file("${path.module}/ordinary.auto.tfvars.json")).ordinary}')
    elif helm:
        # The approved Helm checks depend only on files and input variables.
        # Reuse the installed passing checks only with those exact bytes.
        from native_storage import check_helm_files
        _require(set(inputs) == {'kubeconfig_path'} and inputs['kubeconfig_path'].strip())
        if kafka and 'storage' not in info:
            _require(values['reviewed_values_path'] == '../../helm/values.json' and
                     _digest(directory / values['reviewed_values_path']) == values['reviewed_values_sha256'])
        else:
            check_helm_files(directory, values, config)
    elif iam:
        _iam_variables(parent, info, main, raw, inputs)
    else:
        _verify_expressions(config['resource'][kind][name], raw, kafka, inputs)
    _require(not set(inputs).intersection(values))
    values.update(inputs)
    _require(set(values) == set(config['variable']) and
             _same(plan['variables'], {k: dict(value=v) for k, v in values.items()}))
    state = _json((directory / 'terraform.tfstate').read_bytes())
    passed = [dict(object_kind=c['address']['kind'], config_addr=c['address']['to_display'], status='pass',
                   objects=[dict(object_addr=c['address']['to_display'], status='pass')]) for c in checks]
    _require(state['version'] == 4 and state['terraform_version'] == plan['terraform_version']
             and _same_checks(state['check_results'], passed))
    rows = {r['address']: r for r in plan['resource_changes']}
    resources = state['resources']
    _require(set(rows) == set(_addresses(expected)))
    provider = 'registry.terraform.io/' + ('automq/automq' if kafka else 'hashicorp/aws')
    if helm:
        provider = 'registry.terraform.io/hashicorp/helm'
    prior = plan['prior_state']['values']['root_module']
    prior_rows = prior['resources']
    reference = None
    if directory.name == 'workload-iam' and info.get('private_zone'):
        from native_eks_resources import DNS as reference
    elif iam and info['runtime_iam'].get('group_output'):
        from native_runtime_iam import GROUP_STATE as reference
    elif not workload and (helm or directory.name == 'console') and info.get('storage_roots'):
        from native_storage import LOCAL as reference
    if reference:
        key, = reference
        _require(config['data']['terraform_remote_state'] == reference)
        data, = [r for r in resources if r['mode'] == 'data'
                 and r['type'] == 'terraform_remote_state' and r['name'] == key]
        _require(not data.get('module') and len(data['instances']) == 1
                 and data['provider'] == 'provider["terraform.io/builtin/terraform"]')
        resources = [r for r in resources if r is not data]
        reads = [r for r in prior_rows if r['address'] == 'data.terraform_remote_state.' + key]
        _require(len(reads) <= 1 and all(r['mode'] == 'data' and r['type'] == data['type']
                 and r['name'] == key and r['provider_name'] == 'terraform.io/builtin/terraform' for r in reads))
        prior_rows = [r for r in prior_rows if r not in reads]
    if ingress:
        # Data sources carry no ownership. Only the exact pinned lookups may disappear.
        data = [r for r in resources if r['mode'] == 'data']
        _require(sorted('data.' + r['type'] + '.' + r['name'] for r in data) == sorted(READS)
                 and all(not r.get('module') and r['provider'] == 'provider["' + provider + '"]'
                         and len(r['instances']) == 1 for r in data))
        lookups = [r for r in prior_rows if r['mode'] == 'data']
        _require(len(lookups) == len({r['address'] for r in lookups}) and
                 all(r['address'] in READS and r['provider_name'] == provider for r in lookups))
        resources = [r for r in resources if r['mode'] != 'data']
        prior_rows = [r for r in prior_rows if r['mode'] != 'data']
    _require(len(rows) == len(resources))
    previous = {r['address']: r for r in prior_rows}
    _require(not prior.get('child_modules') and set(previous) == set(rows)
             and len(prior_rows) == len(rows))
    for resource in resources:
        row = rows.pop(resource['type'] + '.' + resource['name'])
        instance, = resource['instances']
        before = previous[row['address']]
        _require(before['provider_name'] == provider and before['mode'] == 'managed'
                 and _same(before['values'], row['change']['before'])
                 and row['change']['after_unknown'] == {} and not row.get('previous_address'))
        _require(resource['mode'] == 'managed' and not resource.get('module')
                 and resource['provider'] == 'provider["' + provider + '"]'
                 and not set(instance).intersection(('deposed', 'index_key', 'status'))
                 and row['type'] == resource['type'] and row['name'] == resource['name']
                 and row['provider_name'] == provider and row['change']['after'] is None
                 and not row['change'].get('replace_paths') and not row.get('module_address')
                 and instance['attributes']['id'] and
                 instance['attributes']['id'] == row['change']['before']['id'])
