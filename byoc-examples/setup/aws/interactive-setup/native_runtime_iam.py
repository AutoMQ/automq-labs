"""Owned EC2 runtime identities. External roles never enter this Terraform root."""
from hashlib import sha256
import json
import os
import re

from core import AWS, AWSReadError, ec2_role_trust, tags
from i18n import tr
from native_terraform_cloud_init import references
from native_terraform_foundation import VERSION
from readiness_wait import Observation, Policy, State, wait

STAGE = 'runtime-iam'
GROUP_STATE = {'cluster': dict(backend='local', config={'path': '${path.module}/../cluster-sg/terraform.tfstate'})}
LEGACY_PARAMETER_GRANT = {'Effect': 'Allow', 'Action': 'ssm:GetParameters', 'Resource': '*'}
COMPUTE = ['aws_iam_policy.console_compute', 'aws_iam_role_policy_attachment.console_compute']
KINDS = {'native_ec2_iam_' + '_'.join(parts): sorted(
    [resource + '.' + part for part in parts
     for resource in ('aws_iam_role', 'aws_iam_role_policy', 'aws_iam_instance_profile')]
    + (COMPUTE if 'console' in parts else []))
    for parts in (('cluster',), ('console',), ('cluster', 'console'))}


def supported(state, key):
    return (state.get('deploy_type') == 'IAAS' and state.get('console_mode') in ('new', 'existing')
            and (key == 'cluster_role' or (key == 'console_role' and state['console_mode'] == 'new'
                                          and state.get('console_deploy') == 'IAAS')))


def _name(state, key):
    # Pinned to the deployment, independent of a translated label or menu order.
    target = [state['account'], state['home']['region'], state['vpc']['VpcId'], state['name'], key]
    suffix = sha256(json.dumps(target).encode()).hexdigest()[:16]
    return f"automq-{state['name'][:24]}-{key.split('_')[0]}-{suffix}"


def select_role(state, key):
    if not supported(state, key):
        raise ValueError('Unexpected EC2 identity')
    name = _name(state, key)
    prefix = 'arn:aws:iam::' + state['account'] + ':'
    state[key] = dict(RoleName=name, Arn=prefix + 'role/' + name, terraform_managed=True,
                      AssumeRolePolicyDocument=ec2_role_trust())
    state[key + '_profile'] = dict(InstanceProfileName=name, Arn=prefix + 'instance-profile/' + name)


def _json(value):
    return json.dumps(value, sort_keys=True, indent=2) + '\n'


def _deployment_policy(roles):
    statements = []
    for spec in roles.values():
        statements.extend([
            dict(Effect='Allow', Resource=spec['arn'], Action=[
                'iam:CreateRole', 'iam:GetRole', 'iam:TagRole', 'iam:DeleteRole',
                'iam:ListRolePolicies', 'iam:ListAttachedRolePolicies', 'iam:ListInstanceProfilesForRole',
                'iam:PutRolePolicy', 'iam:GetRolePolicy', 'iam:DeleteRolePolicy']),
            dict(Effect='Allow', Resource=spec['profile'], Action=[
                'iam:CreateInstanceProfile', 'iam:GetInstanceProfile', 'iam:TagInstanceProfile',
                'iam:AddRoleToInstanceProfile', 'iam:RemoveRoleFromInstanceProfile', 'iam:DeleteInstanceProfile']),
            dict(Effect='Allow', Action='iam:PassRole', Resource=spec['arn'],
                 Condition={'StringEquals': {'iam:PassedToService': 'ec2.amazonaws.com'}})])
    if 'console' in roles:
        spec = roles['console']
        statements.extend([
            dict(Effect='Allow', Resource=spec['compute_arn'], Action=[
                'iam:CreatePolicy', 'iam:TagPolicy', 'iam:GetPolicy', 'iam:GetPolicyVersion',
                'iam:ListPolicyVersions', 'iam:DeletePolicy']),
            dict(Effect='Allow', Resource=spec['arn'], Action=['iam:AttachRolePolicy', 'iam:DetachRolePolicy'],
                 Condition={'ArnEquals': {'iam:PolicyARN': spec['compute_arn']}})])
    return dict(Version='2012-10-17', Statement=statements)


def _additional(target, values):
    # In the template values are Terraform expressions. During plan verification
    # they are the exact approved identifiers, independently resolved.
    result = [] if target.get('runtime_delivery') else [dict(Effect='Allow', Action='secretsmanager:GetSecretValue', Resource=values['runtime_secret_arn'],
                   Condition={'StringEquals': {'secretsmanager:VersionId': values['runtime_secret_version']}})]
    if target['deferred_group']:
        result.append(dict(Effect='Allow', Action='ec2:RunInstances',
                           Resource=f"arn:aws:ec2:{target['region']}:{target['account']}:security-group/"
                                    + values['cluster_group_id']))
    return result


def _extras(part, target, values):
    result = _additional(target, values) if part == 'console' else []
    if target.get('private_zone'):
        from native_private_zone import statement
        result.append(statement(part, values['zone_id']))
    return result


def _patterns(target):
    patterns = references(target) if 'console' in target['roles'] and not target.get('runtime_delivery') else {}
    if target['deferred_group'] and not target.get('group_output'):
        patterns['cluster_group_id'] = 'sg-([a-f0-9]{8}|[a-f0-9]{17})'
    if target.get('private_zone'):
        patterns['zone_id'] = 'Z[A-Z0-9]+'
    return patterns


def render(target):
    kind = 'native_ec2_iam_' + '_'.join(sorted(target['roles']))
    resources = {k: {} for k in ('aws_iam_role', 'aws_iam_role_policy', 'aws_iam_instance_profile')}
    digest = sha256(_json(dict(ordinary=target)).encode()).hexdigest()
    variables = {'ordinary': dict(type='any', nullable=False, validation=[dict(
        condition='${filesha256("${path.module}/ordinary.auto.tfvars.json") == "' + digest
                  + '" && var.ordinary == jsondecode(file("${path.module}/ordinary.auto.tfvars.json")).ordinary}',
        error_message='Use the reviewed runtime policies and original identity names.')])}
    outputs = {}
    for field, pattern in _patterns(target).items():
        variables[field] = dict(type='string', nullable=False, validation=[{
            'condition': '${can(regex("^' + pattern + '$", var.' + field + '))}',
            'error_message': 'Use the approved runtime reference for this target.'}])
    for part, spec in target['roles'].items():
        role = 'aws_iam_role.' + part
        profile = 'aws_iam_instance_profile.' + part
        common = dict(name=spec['name'], tags=spec['tags'], path='/')
        resources['aws_iam_role'][part] = dict(**common, assume_role_policy=json.dumps(ec2_role_trust()),
                                               force_detach_policies=False)
        policy = 'var.ordinary.roles.' + part + '.policy'
        if part == 'console':
            resources['aws_iam_policy'] = dict(console_compute=dict(
                name=spec['name'] + '-compute', path='/', tags=spec['tags'],
                policy='${jsonencode(var.ordinary.roles.console.compute)}'))
            resources['aws_iam_role_policy_attachment'] = dict(console_compute=dict(
                role='${aws_iam_role.console.name}', policy_arn=spec['compute_arn'], depends_on=[COMPUTE[0]]))
        if part == 'console' or target.get('private_zone'):
            fields = {field: '${var.' + field + '}' for field in _patterns(target)}
            if target.get('group_output'):
                fields['cluster_group_id'] = '${var.cluster_group_id}'
            extra = json.dumps(_extras(part, target, fields))
            if target.get('group_output'):
                # Insert after JSON encoding so the nested HCL string is not double escaped.
                extra = extra.replace('${var.cluster_group_id}', '${regex("^sg-(?:[a-f0-9]{8}|[a-f0-9]{17})$", '
                                      'data.terraform_remote_state.cluster.outputs.group_id)}')
            policy = 'merge(' + policy + ', {Statement=concat(' + policy + '.Statement, ' + extra + ')})'
        resources['aws_iam_role_policy'][part] = dict(name='automq-runtime', role='${' + role + '.name}',
                                                       policy='${jsonencode(' + policy + ')}')
        resources['aws_iam_instance_profile'][part] = dict(
            **common, role='${' + role + '.name}', depends_on=['aws_iam_role_policy.' + part] + (COMPUTE[1:] if part == 'console' else []))
        outputs[part + '_profile'] = {'value': '${' + profile + '.arn}'}
    root = dict(terraform=dict(required_version='>= 1.9.0, < 2.0.0', required_providers={
        'aws': dict(source='hashicorp/aws', version='= ' + VERSION)}),
        provider={'aws': dict(region=target['region'], allowed_account_ids=[target['account']])},
        variable=variables, resource=resources, output=outputs)
    if target.get('group_output'):
        root['data'] = dict(terraform_remote_state=GROUP_STATE)
    files = {'main.tf.json': _json(root), 'ordinary.auto.tfvars.json': _json(dict(ordinary=target)),
             'README.md': tr('Review the runtime policies and exact names before applying. Never import a matching name. Remove these identities only after removing the services that use them.') + '\n'}
    files['manifest.json'] = _json(dict(schema_version=1, kind=kind, status='requires_prepared_target',
        provider_version=VERSION, owned_resource=KINDS[kind], required_external_inputs=sorted(_patterns(target)),
        file_sha256={name: sha256(text.encode()).hexdigest() for name, text in files.items()}))
    return files


def _compute(policy):
    if not isinstance(policy.get('Statement'), list):
        raise ValueError('Invalid runtime policy')
    return dict(policy, Statement=[s for s in policy['Statement']
                                   if all(a.startswith('ec2:') for a in
                                          ([s['Action']] if isinstance(s['Action'], str) else s['Action']))])


def export(root, state, info):
    from native_terraform_bundle import _write
    from core import policies
    selected = [part for part in ('cluster', 'console') if state.get(part + '_role', {}).get('terraform_managed')]
    if not selected:
        return
    if (state['cluster_role']['Arn'] == state['console_role']['Arn']
            or not re.fullmatch('[0-9]{12}', state['account'])
            or not re.fullmatch('[a-z][a-z0-9-]{2,23}', state['name'])
            or not re.fullmatch('[a-z]{2}(?:-[a-z]+)+-[0-9]+', info['region'])
            or not all(re.fullmatch('[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]', bucket)
                       for bucket in (state.get('data_bucket', ''), state['home']['opsBucket']['bucketName']))
            or ('private_zone' not in info and not re.fullmatch('[A-Z0-9]+', state['zone']['Id'].split('/')[-1]))):
        raise ValueError('Invalid runtime identity scope')
    templates = dict(zip(('cluster', 'console'), policies(state)))
    roles = {}
    for part in selected:
        key = part + '_role'
        expected = dict(state)
        select_role(expected, key)
        if any(state[k] != expected[k] for k in (key, key + '_profile')):
            raise ValueError('Unexpected IAM role or profile')
        role, profile = state[key], state[key + '_profile']
        policy = templates[part]
        # Keep whole statements intact. FSx configurations exceed the aggregate
        # inline quota if the EC2 policy is not split out.
        if part == 'console':
            compute = _compute(policy)
            policy = dict(policy, Statement=[s for s in policy['Statement'] if s not in compute['Statement']])
            if len(json.dumps(compute, separators=(',', ':'))) > 6144:
                raise ValueError('EC2 policy exceeds the managed policy size')
        if len(json.dumps(policy, separators=(',', ':'))) > 9000:
            raise ValueError('Runtime policy exceeds the supported inline size')
        roles[part] = dict(name=role['RoleName'], arn=role['Arn'], profile=profile['Arn'], policy=policy,
                           tags={t['Key']: t['Value'] for t in tags(state['name'], part + '-role')})
        if part == 'console':
            roles[part].update(compute=compute, compute_arn=role['Arn'].replace(':role/', ':policy/') + '-compute')
    target = dict(account=info['account'], region=info['region'], name=info['name'], roles=roles,
                  deferred_group='console' in roles and 'cluster-sg' in info.get('terraform_groups', {}))
    if 'console' in roles and info.get('runtime_delivery'):
        target['runtime_delivery'] = info['runtime_delivery']
        if target['deferred_group']:
            target['group_output'] = True
    if 'private_zone' in info:
        target['private_zone'] = info['private_zone']
    child = root / STAGE
    child.mkdir(mode=0o700)
    files = render(target)
    for name, content in files.items():
        _write(child / name, content)
    _write(child / 'inputs.example.json', _json(dict.fromkeys(_patterns(target))))
    _write(root.parent / 'iam/create-runtime-roles.json', _json(_deployment_policy(roles)))
    info['runtime_iam'] = dict(names={part: row['name'] for part, row in roles.items()},
                               digest=sha256(files['manifest.json'].encode()).hexdigest())
    if target.get('group_output'):
        info['runtime_iam']['group_output'] = True


def bound(root, info):
    from native_terraform_lifecycle import _package, _json as parse
    child = root / STAGE
    if 'runtime_iam' not in info:
        if os.path.lexists(child):
            raise ValueError('Unexpected IAM stage')
        return None
    pin = info['runtime_iam']
    if child.is_symlink() or info['platform'] != 'ec2' or _package(child)[1] != pin['digest']:
        raise ValueError('IAM package changed')
    target = parse((child / 'ordinary.auto.tfvars.json').read_bytes())['ordinary']
    roles = target['roles']
    if (target['name'] != info['name'] or target['account'] != info['account'] or target['region'] != info['region']
            or target.get('private_zone') != info.get('private_zone')
            or pin['names'] != {k: r['name'] for k, r in roles.items()}
            or target.get('group_output') != pin.get('group_output')
            or ('group_output' in target and (target['group_output'] is not True or not target['deferred_group']
                                               or not target.get('runtime_delivery')))
            or target['deferred_group'] != ('console' in roles and 'cluster-sg' in info.get('terraform_groups', {}))
            or parse((root.parent / 'iam/create-runtime-roles.json').read_bytes()) != _deployment_policy(roles)):
        raise ValueError('IAM target changed')
    for part, spec in roles.items():
        document = parse((root.parent / 'iam' / (part + '-permissions.json')).read_bytes())
        if part == 'console':
            if _compute(document) != spec['compute']:
                raise ValueError('EC2 policy changed')
            document['Statement'] = [s for s in document['Statement'] if s not in spec['compute']['Statement']]
        if document != spec['policy']:
            raise ValueError('Runtime policy changed')
    if 'console' in roles:
        if (info.get('initialization') != 'cloud-init-v1' or target.get('runtime_delivery') != info.get('runtime_delivery') or
                parse((root / 'console/ordinary.auto.tfvars.json').read_bytes())['ordinary']['profile_arn'] != roles['console']['profile']):
            raise ValueError('Console instance profile changed')
    if 'cluster' in roles:
        if parse((root / 'kafka/inputs.example.json').read_bytes())['prepared_compute_specs']['instance_role'] != roles['cluster']['name']:
            raise ValueError('Kafka role changed')
    return target


def bindings(root, target):
    """Use the same approved Console references and journal-bound group as the consumers."""
    from native_terraform_lifecycle import _private_regular, _json as parse
    from native_terraform_foundation import installed_group
    patterns = _patterns(target)
    values = {}
    if 'console' in target['roles']:
        if not target.get('runtime_delivery'):
            path = root.parent / 'state/records/console.inputs.json'
            _private_regular(path)
            values = parse(path.read_bytes())
        if 'cluster_group_id' in patterns:
            values['cluster_group_id'] = installed_group(root / 'cluster-sg')
    if target.get('private_zone'):
        from native_private_zone import installed
        from native_terraform_delivery import load
        values['zone_id'] = installed(root, load(root))
    if set(values) != set(patterns) or any(not re.fullmatch(pattern, values[k]) for k, pattern in patterns.items()):
        raise ValueError('Unexpected IAM inputs')
    return values


def input_file(root, info):
    from native_terraform_ec2_bootstrap import _write_private
    path = root.parent / 'state/records/runtime-iam.inputs.json'
    target = bound(root, info)
    if target.get('group_output'):
        from native_terraform_foundation import installed_group
        installed_group(root / 'cluster-sg')  # Check the pinned source before Terraform opens the state.
    _write_private(path, bindings(root, target))
    return path


def _owned(child, target):
    from native_terraform_lifecycle import STATE, _json as parse
    result = {}
    rows = parse((child / STATE).read_bytes())['resources']
    if target.get('group_output'):
        from native_terraform_foundation import installed_group
        data, = [r for r in rows if r['mode'] == 'data']
        instance, = data['instances']
        if (data.get('module') or data['type'] != 'terraform_remote_state' or data['name'] != 'cluster'
                or data['provider'] != 'provider["terraform.io/builtin/terraform"]'
                or instance['attributes']['backend'] != 'local'
                or instance['attributes']['outputs'] != {
                    'type': ['object', {'group_id': 'string'}],
                    'value': {'group_id': installed_group(child.parent / 'cluster-sg')}}):
            raise ValueError('IAM security group reference changed')
        rows = [r for r in rows if r is not data]
    for row in rows:
        address = row['type'] + '.' + row['name']
        if (row['mode'] != 'managed' or row.get('module') or address in result or len(row['instances']) != 1
                or row['instances'][0].get('deposed')):
            raise ValueError('Invalid IAM state')
        result[address] = row['instances'][0]['attributes']
    return result


def legacy_parameter_grant(target):
    return bool(target and 'console' in target['roles'] and
                LEGACY_PARAMETER_GRANT in target['roles']['console']['policy']['Statement'])


def check_plan(directory, plan, action):
    from native_terraform_delivery import load
    from native_terraform_lifecycle import _json as parse
    root = directory.parent
    target = bound(root, load(root))
    if action == 'create' and legacy_parameter_grant(target):
        raise ValueError('Update the unused Console IAM export before creating roles')
    values = bindings(root, target)
    if (directory.name != STAGE or {k: v['value'] for k, v in plan['variables'].items()} !=
            dict(values, ordinary=target)):
        raise ValueError('IAM inputs changed')
    if target.get('group_output'):
        if action == 'delete' and not plan.get('checks'):
            raise ValueError('Missing IAM variable checks')
        # Independent approval evidence, never an input to Terraform.
        from native_terraform_foundation import installed_group
        values['cluster_group_id'] = installed_group(root / 'cluster-sg')
    attributes = {r['address']: r['change']['after' if action == 'create' else 'before']
                  for r in plan['resource_changes']}
    if action == 'delete':
        saved = _owned(directory, target)
        if set(saved) != set(attributes):
            raise ValueError('Unexpected IAM state')
        for key, item in attributes.items():
            identifier = {'aws_iam_policy': 'policy_id', 'aws_iam_role': 'unique_id',
                          'aws_iam_instance_profile': 'unique_id'}.get(key.split('.')[0], 'id')
            if not item[identifier] or item[identifier] != saved[key][identifier]:
                raise ValueError('IAM ownership changed')
    for part, spec in target['roles'].items():
        role = attributes['aws_iam_role.' + part]
        profile = attributes['aws_iam_instance_profile.' + part]
        inline = attributes['aws_iam_role_policy.' + part]
        for item in (role, profile):
            if item['name'] != spec['name'] or item['tags'] != spec['tags'] or item['path'] != '/':
                raise ValueError('IAM target changed')
        if (role.get('permissions_boundary') or role.get('force_detach_policies') or
                parse(role['assume_role_policy']) != ec2_role_trust() or profile['role'] != spec['name']
                or inline['role'] != spec['name'] or inline['name'] != 'automq-runtime'):
            raise ValueError('Unexpected IAM binding')
        expected = spec['policy']
        if part == 'console':
            compute, attachment = (attributes[key] for key in COMPUTE)
            if (compute['name'] != spec['name'] + '-compute' or compute['path'] != '/'
                    or compute['tags'] != spec['tags'] or parse(compute['policy']) != spec['compute']
                    or attachment['role'] != spec['name'] or attachment['policy_arn'] != spec['compute_arn']):
                raise ValueError('Unexpected managed policy')
        expected = dict(expected, Statement=expected['Statement'] + _extras(part, target, values))
        if parse(inline['policy']) != expected:
            raise ValueError('Unexpected runtime policy')
        # AWS can report attachments on the role as well as their own
        # Terraform addresses. Never let a role delete remove foreign policies.
        attached = role.get('managed_policy_arns') or []
        embedded = role.get('inline_policy') or []
        if attached and (action != 'delete' or part != 'console' or attached != [spec['compute_arn']]):
            raise ValueError('Unexpected policy attachment')
        if embedded and (action != 'delete' or len(embedded) != 1 or embedded[0]['name'] != inline['name']
                         or parse(embedded[0]['policy']) != expected):
            raise ValueError('Unexpected inline role policy')


def ready(ui, root, info):
    from native_terraform_bundle import _status
    from native_terraform_lifecycle import _digest, _read_journal, CONTROL
    child = root / STAGE
    target = bound(root, info)
    if _status(child) != 'installed':
        raise ValueError('Runtime IAM is not installed')
    record = _read_journal(child / CONTROL)
    if _digest(input_file(root, info), private=True) != record['variables_sha256']:
        raise ValueError('Runtime IAM input changed')
    resources = _owned(child, target)
    client = AWS(info['region'])
    for part, spec in target['roles'].items():
        def probe(budget):
            try:
                profile = client.read('iam', 'get-instance-profile', '--instance-profile-name', spec['name'],
                                      timeout=budget.timeout())['InstanceProfile']
            except AWSReadError as error:
                if error.code == 'NoSuchEntity':
                    return Observation(State.PENDING)
                raise
            if (profile['Arn'] != spec['profile']
                    or profile['InstanceProfileId'] != resources['aws_iam_instance_profile.' + part]['unique_id']):
                return Observation(State.FAILED)
            if not profile['Roles']:
                return Observation(State.PENDING)
            identities = [(row['Arn'], row['RoleId']) for row in profile['Roles']]
            correct = identities == [(spec['arn'], resources['aws_iam_role.' + part]['unique_id'])]
            return Observation(State.READY if correct else State.FAILED)

        ui.explain(tr('Checking the EC2 role in profile {0} for up to 90 seconds.', spec['name']))
        if wait(probe, Policy(90, 2, 15)).state != State.READY:
            ui.explain(tr('Could not confirm the role and instance profile. Check IAM propagation and ownership, then continue from the same deployment folder.'))
            raise ValueError('Profile not ready')
