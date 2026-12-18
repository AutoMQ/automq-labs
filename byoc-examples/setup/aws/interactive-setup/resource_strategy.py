"""Plan dedicated resources. Discovery and execution are separate decisions."""
from copy import deepcopy
from typing import NamedTuple

from core import Back, RetryNode, SetupError
from i18n import tr
from native_terraform_handoff import native_ec2_vm


class Resource(NamedTuple):
    source: str
    title: str
    create: str = 'terraform'
    reuse: str = 'existing'


RESOURCES = {
    'dns': Resource('kafka.zone.source', 'Kafka private DNS', reuse='reuse'),
    'data_bucket': Resource('kafka.bucket.source', 'Kafka data bucket'),
    'cluster_sg': Resource('kafka.sg.cluster-sg', 'Cluster security group'),
    'fs_sg': Resource('kafka.sg.fs-sg', 'WAL file system security group'),
    'console_sg': Resource('console.sg.source', 'Console security group', 'create'),
    'console_key': Resource('console.ssh.source', 'Console SSH key pair', 'create'),
    'cluster_identity': Resource('ec2.cluster_role.source', 'Kafka cluster IAM role'),
    'console_identity': Resource('ec2.console_role.source', 'Console IAM role'),
}


def eks_efs(state):
    return (state.get('console_mode') in ('new', 'existing') and state.get('deploy_type') == 'K8S'
            and state.get('wal') == 'FSWAL'
            and state.get('filesystem', {}).get('fileSystemType') == 'EFS_PROVISIONED')


def available(state):
    if state.get('console_mode') not in ('new', 'existing'):
        return
    yield 'dns'
    yield 'data_bucket'
    if state.get('deploy_type') == 'IAAS':
        yield 'cluster_sg'
        if state.get('wal') == 'FSWAL':
            yield 'fs_sg'
    if native_ec2_vm(state):
        yield 'console_sg'
        yield 'console_key'
    if eks_efs(state):
        yield 'fs_sg'
    if state.get('deploy_type') == 'IAAS':
        yield 'cluster_identity'
        if native_ec2_vm(state):
            yield 'console_identity'


def select_strategy(wizard):
    state, ui = wizard.state, wizard.ui
    ui.explain(tr('Terraform can prepare these resources after you approve deployment:'))
    if state['console_mode'] != 'software':
        ui.explain('• ' + tr('Kafka private hosted zone and S3 data bucket'))
    if state['console_mode'] == 'software':
        ui.explain(tr('Kafka · Two retained S3 buckets, encrypted gp3 StorageClass, dedicated AWS role and service account. Existing EKS and CSI drivers are required.'))
    elif native_ec2_vm(state):
        ui.explain('• ' + tr('Console and Kafka roles, instance profiles, security groups and the Console SSH key'))
        if state.get('wal') == 'FSWAL':
            ui.explain('• ' + tr('WAL file system security group'))
        ui.explain(tr('Reusing a Console key or security group requires private access. Direct public access requires a dedicated key and group.'))
    elif state['deploy_type'] == 'IAAS':
        ui.explain('• ' + tr('Kafka IAM role and instance profile'))
        ui.explain(tr('Supply the existing Console role. Terraform can create dedicated Kafka and WAL security groups.'))
    else:
        ui.explain(tr('Use the existing EKS cluster. Terraform can prepare separate workload roles and service accounts. Shared components require separate approval.'))
        if eks_efs(state):
            ui.explain(tr('EFS · Create a dedicated group using a verified node security group, or supply an existing mount target group.'))
    ui.explain(tr('Choose the VPC and subnets separately. Configuration and export make no cloud changes. You can customize individual resources before saving.'))
    mode = wizard.option(tr('How should the deployment resources be prepared?'), [
        ('create', tr('Create dedicated resources automatically (recommended)')),
        ('reuse', tr('Use existing resources'))], state.get('resource_strategy'), option_id='resources.strategy')
    if mode != state.get('resource_strategy'):
        state.pop('resource_overrides', None)
        state.pop('private_zone_override', None)
        state.pop('eks_admin_consent', None)
        state.pop('create_oidc', None)
    state['resource_strategy'] = mode
    set_feature_defaults(state)


def set_feature_defaults(state):
    # Older checkpoints may have confirmed some, but not all, of the four steps.
    state.setdefault('schema', False)
    state.setdefault('metrics_auth', state.get('metrics', {}).get('authType', 'off'))
    state.setdefault('tags', [])


def feature_options(state):
    yield 'schema', tr('Schema Registry')
    if native_ec2_vm(state):
        yield 'metrics_mode', tr('Kafka metrics export')
    yield 'custom_tags', tr('Custom tags')


def selected_features(state):
    if state.get('schema'):
        yield tr('Schema Registry') + ' · ' + tr('Enabled')
    if state.get('metrics'):
        auth = state['metrics']['authType']
        label = {'sigv4': 'AMP', 'basic': tr('Basic authentication'),
                 'bearer': tr('Bearer token'), 'noauth': tr('No authentication')}[auth]
        yield tr('Kafka metrics export') + ' · ' + label
    if state.get('tags'):
        yield tr('Custom tags') + ' · ' + ', '.join(tag['name'] + '=' + tag['value'] for tag in state['tags'])


def source(state, key):
    mode = state.get('resource_strategy')
    if not mode or not key:
        return None
    for node in available(state):
        resource = RESOURCES[node]
        if resource.source == key:
            # A saved EKS group predating dedicated groups remains a reference.
            if (node == 'fs_sg' and eks_efs(state) and state['filesystem'].get('securityGroups')
                    and node not in state.get('resource_overrides', {})):
                return resource.reuse
            return state.get('resource_overrides', {}).get(node, resource.create if mode == 'create' else resource.reuse)
    return None


def automatic(wizard, node):
    item = RESOURCES.get(node)
    if not item or source(wizard.state, item.source) != item.create:
        return False
    # The key step also collects the AMI when discovery is unavailable.
    if node == 'console_key' and wizard.manual_enabled('ec2'):
        return False
    if node == 'console_identity' and source(wizard.state, RESOURCES['cluster_identity'].source) == 'existing':
        return False  # May need to review attached policies.
    return True


def resolved(wizard, key, options):
    """Use only choices the original selector can actually offer."""
    value = source(wizard.state, key)
    if value is None:
        return None
    if value not in {row[0] for row in options}:
        raise SetupError(tr('This resource cannot be prepared as selected. Go back and change the resource strategy.'))
    wizard.state.setdefault('_choices', {})[key] = value
    return value


def describe(state, node):
    if node == 'dns':
        zone = state['zone']
        return zone['Name'].rstrip('.') + (' · ' + zone['Id'] if zone.get('Id') else '')
    if node == 'data_bucket':
        return state['data_bucket']
    if node in ('cluster_sg', 'fs_sg'):
        purpose = node.replace('_', '-')
        if purpose in state.get('terraform_groups', {}):
            from native_terraform_foundation import group_name
            return group_name(state['name'], purpose)
        if node == 'fs_sg':
            return ', '.join(state['filesystem']['securityGroups'])
        return ', '.join(row['GroupId'] for row in state['cluster_security_groups'])
    if node == 'console_sg':
        group = state['console_security_group']
        return group.get('GroupId') or group['GroupName']
    if node == 'console_key':
        return state['console_key_pair']['KeyName']
    role = node.replace('identity', 'role')
    name = state[role].get('RoleName') or state[role]['Arn'].split('/')[-1]
    profile = (state.get(role + '_profile') or {}).get('InstanceProfileName')
    return name if not profile or profile == name else name + ' / ' + profile


def verify(state):
    # Never serialize a plan whose ownership differs from the selected strategy.
    if not state.get('resource_strategy'):
        return
    if state['resource_strategy'] not in ('create', 'reuse'):
        raise SetupError(tr('Check the resource strategy and review the resource list again.'))
    for node in available(state):
        item = RESOURCES[node]
        if node == 'dns':
            created = state['zone'].get('terraform_owner')
        elif node == 'data_bucket':
            created = state.get('terraform_data_bucket')
        elif node in ('cluster_sg', 'fs_sg'):
            created = node.replace('_', '-') in state.get('terraform_groups', {})
        elif node in ('console_sg', 'console_key'):
            group = 'console_security_group' if node == 'console_sg' else 'console_key_pair'
            created = state[group].get('CreateAtInstall')
        else:
            role = state[node.replace('identity', 'role')]
            created = role.get('terraform_managed')
            if role.get('create_on_prepare'):
                if not created and source(state, item.source) == 'new':
                    continue
                raise SetupError(tr('Check the resource strategy and review the resource list again.'))
        expected = item.create if created else item.reuse
        if expected != source(state, item.source):
            raise SetupError(tr('Check the resource strategy and review the resource list again.'))


def markdown(state):
    if state.get('console_mode') == 'software':
        from software_deployment import software_summary
        yield '\n'.join('- ' + line for line in software_summary(state))
        return
    for heading, lines in summary(state):
        yield '### ' + heading
        yield '\n'.join('- `' + line.replace('`', '') + '`' for line in lines)
    if state.get('metrics'):
        if state['metrics']['authType'] == 'sigv4':
            yield tr('Kafka needs permission to write to the selected AMP workspace. Review the Kafka role before deploying.')
        if state['metrics']['authType'] in ('basic', 'bearer'):
            yield tr('Keep secrets/kafka/features.json, Terraform plans and state private. They can contain metrics credentials.')


def summary(state):
    if not state.get('resource_strategy'):
        return []
    created, reused, external = [], [], []
    for node in available(state):
        item = RESOURCES[node]
        choice = source(state, item.source)
        line = tr(item.title) + ' · ' + describe(state, node)
        if node in ('cluster_sg', 'fs_sg') and node.replace('_', '-') not in state.get('terraform_groups', {}):
            reused.append(line)
        elif choice == item.create:
            created.append(line)
        elif choice == 'new':
            external.append(line)
        else:
            reused.append(line)
    for node in ('cluster_identity', 'console_identity'):
        if node not in available(state):
            role = state[node.replace('identity', 'role')]
            lines = created if role.get('eks_managed') else external if role.get('create_on_prepare') else reused
            lines.append(tr(RESOURCES[node].title) + ' · ' + describe(state, node))
    from eks_console_rbac import local_console, describe as describe_access, scope
    if local_console(state):
        (created if state.get('console_role', {}).get('eks_managed') else external).append(describe_access(scope(state)))
    elif state.get('eks_admin_consent'):
        created.append(tr('Cluster administrator access · all namespaces and Secrets · {0}', state['eks_admin_consent']['context']))
    if state.get('create_oidc'):
        created.append(tr('Shared IAM OIDC provider · retained on uninstall'))
    if state['deploy_type'] == 'K8S' and state['wal'] == 'FSWAL' and not eks_efs(state):
        reused.append(tr(RESOURCES['fs_sg'].title) + ' · ' + describe(state, 'fs_sg'))
    if state.get('wal') == 'FSWAL' and state.get('filesystem', {}).get('subnetIds'):
        reused.append(tr('EFS mount target subnets') + ' · ' + ', '.join(state['filesystem']['subnetIds']))
    if state.get('console_efs'):
        plan = state['console_efs']
        entry = tr('Console EFS · {0} · TCP 2049 from {1} · data retained',
                   plan.get('fileSystemId', plan['name']), plan.get('securityGroup', tr('Dedicated Console security group')))
        (created if plan['source'] == 'create' else reused).append(entry)
    if state.get('efs_node_source'):
        (created if 'fs-sg' in state.get('terraform_groups', {}) else reused).append(tr('EFS · TCP 2049 from all interfaces using {0}, including shared nodes. The source group stays unchanged.', state['efs_node_source']))
    return [(heading, lines) for heading, lines in (
        (tr('Create at deployment'), created), (tr('Use existing resources'), reused),
        (tr('Prepare with an administrator'), external),
        (tr('Kafka features and tags'), list(selected_features(state)))) if lines]


def pick(ui, title, options):
    return ui.choose(title, lambda: options, lambda row: row[1], lambda row: row[0],
                     refresh=False, require_selection=True)[0]


def edit(wizard):
    """Edit a copy. Only publish the change after all dependent checks succeed."""
    state, ui = wizard.state, wizard.ui
    public = state.get('console_web_access', {}).get('mode') in ('public-ssh', 'public-http')
    if public:
        ui.explain(tr('Public access requires a dedicated key and security group. Go back to Console access and choose private access before reusing either.'))
    options = [(n, tr(RESOURCES[n].title) + ' · ' + describe(state, n)) for n in available(state)
               if not (public and n in ('console_key', 'console_sg'))]
    features = dict(feature_options(state))
    if state.get('wal') == 'FSWAL' and state['filesystem'].get('fileSystemType') == 'EFS_PROVISIONED':
        options.append(('fs_subnets', tr('EFS mount-target subnets')))
    if state.get('console_mode') == 'new':
        options.append(('console_storage', tr('Console data storage')))
    options.extend(features.items())
    cancel = ('cancel', tr('Return to the summary'))
    try:
        node = pick(ui, tr('Customize resources'), [*options, cancel])
        if node == 'cancel':
            return
        if node == 'console_storage':
            choices = [('ebs', tr('Use the default EBS data volume')),
                       ('create', tr('Create dedicated EFS storage at deployment')),
                       ('existing', tr('Use an existing EFS file system and Access Point'))]
            if state.get('console_efs') and state['console_deploy'] == 'K8S' and wizard.local_console_placement():
                choices.append(('zones', tr('Change Console recovery zones')))
            mode = pick(ui, tr('Console data storage'), [*choices, cancel])
            if mode != 'cancel':
                update(wizard, node, mode)
            return
        if node == 'fs_subnets':
            update(wizard, node, 'select')
            return
        if node in features:
            update(wizard, node)
            return
        if node in ('cluster_sg', 'fs_sg'):
            from native_terraform_foundation import legacy_status
            if legacy_status(wizard.directory, node.replace('_', '-')) == 'installed':
                ui.explain(tr('Verify and reuse the security group created by this deployment'))
                return
        item = RESOURCES[node]
        choices = [(item.create, tr('Create a dedicated private zone or change its name') if node == 'dns'
                    else tr('Create at deployment')), (item.reuse, tr('Use existing resources'))]
        if node.endswith('_identity'):
            choices.append(('new', tr('Have an administrator prepare the role and profile separately')))
        mode = pick(ui, tr(item.title), [*choices, cancel])
        if mode == 'cancel' or (mode == source(state, item.source) and mode != item.reuse and node != 'dns'):
            return
        update(wizard, node, mode)
    except (Back, RetryNode):
        return
    except SetupError as error:
        ui.show_error(tr('The previous resource selection was kept.'), error)


def update(wizard, node, mode=None):
    state, ui = wizard.state, wizard.ui
    feature = node in dict(feature_options(state))
    original_inputs = ui.step_inputs
    candidate = deepcopy(state)
    if not feature:
        item = RESOURCES.get(node)
        candidate.setdefault('resource_overrides', {})[node] = mode
    history = deepcopy(wizard.snapshots)
    updates = {}
    try:
        wizard.state = candidate
        ui.step_inputs = {}
        if node == 'dns':
            candidate.pop('private_zone_override', None)
            if mode == item.create:
                from core import private_zone_name
                from native_private_zone import validate_name
                zone = state['zone']
                default = zone['Name'].rstrip('.') if zone.get('terraform_owner') else private_zone_name(state)
                candidate['private_zone_override'] = validate_name(ui.prompt(tr('Private domain for Kafka'), default))
        confirmations = candidate.get('manual_confirmations', {})
        if not feature:
            confirmations.pop(tr(item.title if item else 'EFS mount-target subnets'), None)
        elif node == 'metrics_mode':
            confirmations.pop(tr('AMP Workspace'), None)
        if node == 'data_bucket':
            confirmations.pop(tr('Data Bucket'), None)
        if node.endswith('_identity'):
            key = node.replace('identity', 'role')
            confirmations.pop(tr('Managed policies attached to {0}', state[key]['RoleName']), None)
        previous = state

        def apply_step(name, action):
            nonlocal previous
            action()
            updates[name] = deepcopy(ui.step_inputs)
            ui.step_inputs = {}
            # The feature nodes no longer stop during forward or backward navigation.
            # Keep edits at the resource decision, including removal of old credentials.
            anchor = 'resource_strategy' if feature and name == node else name
            if anchor in wizard.nodes:
                for snapshot in history[wizard.nodes.index(anchor):]:
                    merge(snapshot, previous, candidate)
            previous = deepcopy(candidate)

        if feature:
            def configure():
                from step_info import reference_lines, summary_lines
                ui.set_step_info(summary_lines(state), reference_lines(node, state))
                if node == 'schema':
                    ui.explain(tr(wizard.NODE_PURPOSES[node]))
                getattr(wizard, node)()
                if node == 'metrics_mode' and candidate['metrics_auth'] != 'off':
                    ui.set_step_info(summary_lines(state), reference_lines('metrics_target', candidate))
                    wizard.metrics_target()
            apply_step(node, configure)
            if node == 'schema' and candidate['schema'] != state.get('schema') and candidate['deploy_type'] == 'IAAS':
                # The pinned group digest and the checks for reused groups include port 8081.
                apply_step('cluster_sg', wizard.cluster_sg)
        elif node == 'console_storage':
            if mode == 'zones':
                mode = state['console_efs']['source']
                candidate['console_eks_subnets'] = wizard.select_console_subnets(efs=True)
            if mode == 'ebs':
                candidate['resource_overrides'].pop(node)
            else:
                candidate['resource_overrides'][node] = mode
            apply_step(node, lambda: wizard.console_storage(edit=mode))
        elif node == 'console_key':
            apply_step(node, lambda: wizard.console_key(key_only=True))
        else:
            apply_step(node, getattr(wizard, node))
        if node == 'console_sg' and candidate.get('console_efs'):
            apply_step('console_storage', lambda: wizard.console_storage(edit=candidate['console_efs']['source']))
        if (node in ('cluster_sg', 'console_sg') or (node == 'schema' and candidate['schema'] != state.get('schema'))) and (
                candidate.get('service_access', {}).get('verification') in ('configuration-checked', 'pending-terraform')
                and candidate.get('dns_mode') == 'private'):
            # Re-evaluate only the affected source rules. Cancelling an edit keeps
            # the old snapshot; never query AWS on a manual handoff.
            apply_step('service_access', wizard.service_access)
        if node == 'cluster_identity':
            apply_step('console_identity', wizard.refresh_attached_policies)
            updates.pop('console_identity')  # Refreshing policies does not reselect the Console role.
        if node == 'dns' and candidate['zone']['Name'] != state['zone']['Name'] and 'tls' in state['transport']:
            ui.explain(tr('The Kafka domain changed. Confirm a server certificate for the new name.'))
            for name in ('certificate', 'private_key', 'client_ca'):
                if wizard.node_enabled(name):
                    apply_step(name, getattr(wizard, name))
    finally:
        wizard.state = state
        ui.step_inputs = original_inputs
    for snapshot in history[wizard.nodes.index('resource_strategy'):]:
        if not feature:
            snapshot['resource_overrides'] = deepcopy(candidate['resource_overrides'])
        if node == 'dns':
            snapshot.pop('private_zone_override', None)
            if 'private_zone_override' in candidate:
                snapshot['private_zone_override'] = candidate['private_zone_override']
    wizard.state = candidate
    wizard.snapshots = history
    if node == 'metrics_mode':
        wizard.input_drafts.pop(wizard.input_scope('metrics_target', candidate), None)
    for name, inputs in updates.items():
        if name == node and feature:
            # Reopen from committed values. Do not cache discarded destinations or labels.
            wizard.input_drafts.pop(wizard.input_scope(name, candidate), None)
            continue
        wizard.input_drafts[wizard.input_scope(name, candidate)] = inputs
        if name in RESOURCES:
            if automatic(wizard, name):
                wizard.fixed_nodes.add(name)
            else:
                wizard.fixed_nodes.discard(name)


def merge(snapshot, before, after):
    """Replay only this node's changed inputs into its downstream Back snapshots."""
    for key in before.keys() - after.keys():
        snapshot.pop(key, None)
    for key, value in after.items():
        if key in before and value == before[key]:
            continue
        if key in ('manual_confirmations', '_choices', 'terraform_groups', '_multi_choices', 'filesystem'):
            merge(snapshot.setdefault(key, {}), before.get(key, {}), value)
        else:
            snapshot[key] = deepcopy(value)
