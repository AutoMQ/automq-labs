"""Console in-cluster authorization for Home images with a verified CMP release."""
from hashlib import sha256
import json
import re

from core import HOME_IMAGE_PATTERN, SetupError
from i18n import tr
from model import CONSOLE_DATA_PLANE_VERSIONS, console_image_tag


def supported(image):
    return bool(re.fullmatch(HOME_IMAGE_PATTERN, image)
                and image.partition(':')[2] in ('8.4.17-aws', '8.4.18-aws', '8.4.19-aws'))


def local_console(state):
    # Discovery precedes cluster selection. The new EKS route shares one target.
    return (state.get('console_mode') == 'new' and state.get('deploy_type') == 'K8S'
            and state.get('console_deploy') == 'K8S' and supported(state.get('home', {}).get('image', ''))
            and (not state.get('console_eks') or
                 state['console_eks'].get('arn') == state.get('eks', {}).get('arn')))


def check_version(state):
    home = state.get('home', {})
    if (state.get('console_mode') == 'new' and state.get('deploy_type') == 'K8S'
            and (not re.fullmatch(HOME_IMAGE_PATTERN, home.get('image', ''))
                 or console_image_tag(home) not in CONSOLE_DATA_PLANE_VERSIONS)):
        raise SetupError(tr('Unverified Console image. Return to Console installation command and replace it with the full command from AutoMQ Cloud for a verified AWS release (8.4.7–8.4.19). Do not edit the image tag.'))


def check_accounts(state):
    if (local_console(state) and state['namespace'] == state.get('console_namespace', 'automq-console')
            and state['service_account'] == 'automq-console'):
        raise SetupError(tr('Choose a separate Kafka service account. The Console account manages workloads and Secrets.'))


def scope(state):
    return dict(image=state['home']['image'], console=state.get('console_namespace', 'automq-console'),
                broker=state['namespace'], fs=state.get('wal') == 'FSWAL', network_policy=True)


def describe(binding):
    line = tr('Console ServiceAccount · {0}/automq-console. Manage workloads, Secrets and RBAC in {1}. Use dedicated namespaces. Cluster permissions include namespace creation and listing, node updates, storage and broker RBAC. An existing valid IAM grant takes precedence.',
              binding['console'], ', '.join(dict.fromkeys((binding['console'], binding['broker']))))
    if binding.get('network_policy'):
        line += ' ' + tr('Kafka namespace {0} · Helm needs get, create, patch and delete on NetworkPolicies.', binding['broker'])
    if binding['fs']:
        line += ' ' + tr('File system WAL also requires reading namespaces and CSI drivers and listing persistent volumes.')
    return line


def rule(group, resources, verbs):
    return dict(apiGroups=[group], resources=resources.split(), verbs=verbs.split())


def objects(info):
    """Sitebox #1986. Explicit broker namespace, never grant namespace deletion."""
    b = info['console_rbac']
    group = 'rbac.authorization.k8s.io'
    storage = 'storage.k8s.io'
    manage = 'get list create update patch delete'
    local = [
        rule('', 'secrets configmaps services serviceaccounts', manage),
        rule('apps', 'statefulsets daemonsets', manage),
        rule('policy', 'poddisruptionbudgets', 'get create patch delete'),
        rule('', 'pods persistentvolumeclaims', 'get list watch create update delete'),
        rule('', 'events', 'get list watch'),
        rule('', 'pods/log', 'get'),
        rule(group, 'roles rolebindings', manage),
    ]
    # CMP lists namespaces and uses helm --create-namespace even for a supplied namespace.
    cluster = [
        rule('', 'namespaces', 'create list'),
        rule(storage, 'storageclasses', 'list create delete'),
        rule(group, 'clusterroles clusterrolebindings', 'get create patch delete'),
        rule('', 'persistentvolumes', 'get'),
        rule(storage, 'volumeattachments', 'get list delete'),
        rule('', 'nodes', 'get patch update'),
    ]
    if b['fs']:
        cluster += [rule('', 'namespaces', 'get'), rule(storage, 'csidrivers', 'get'),
                    rule('', 'persistentvolumes', 'list')]
    suffix = sha256((info['context'] + '/' + b['console'] + '/' + b['broker']).encode()).hexdigest()[:12]
    name = 'automq-' + info['name'] + '-console-' + suffix
    subject = dict(kind='ServiceAccount', namespace=b['console'], name='automq-console')
    for ns in dict.fromkeys((b['console'], b['broker'], None)):
        kind = 'Role' if ns else 'ClusterRole'
        meta = dict(name=name)
        if ns:
            meta['namespace'] = ns
        common = dict(apiVersion=group + '/v1', metadata=meta)
        rules = local if ns else cluster
        # CMP enables the ingress policy when building Kafka values, even though
        # the upstream chart defaults to off. Older pinned charts lack this rule.
        if ns == b['broker'] and b.get('network_policy') is True:
            rules = local + [rule('networking.k8s.io', 'networkpolicies', 'get create patch delete')]
        yield dict(**common, kind=kind, rules=rules)
        yield dict(**common, kind=kind + 'Binding', subjects=[subject],
                   roleRef=dict(apiGroup=group, kind=kind, name=name))


def chart_files(base, info):
    if not info.get('console_rbac'):
        return base
    # Only the Console release owns the grants. Keep legacy chart bytes stable.
    files = dict(base)
    path = 'templates/account.yaml'
    files[path] = files[path].replace('kind: ServiceAccount\n',
        'kind: ServiceAccount\n{{ if .Values.settings }}automountServiceAccountToken: true\n{{ end }}')
    files['templates/console-rbac.yaml'] = ('{{ if .Values.settings }}\n' +
        '\n---\n'.join(json.dumps(obj, sort_keys=True) for obj in objects(info)) + '\n{{ end }}\n')
    return files


def validate(root, info):
    """Bind the release, scheduler input and the two identities to the reviewed target."""
    from native_terraform_lifecycle import _digest, _json

    def ordinary(stage):
        path = root / stage / 'ordinary.auto.tfvars.json'
        _digest(path)
        return _json(path.read_bytes())['ordinary']

    b = info['console_rbac']
    c, k = ordinary('console'), ordinary('kafka')
    values_path = root.parent / 'state/console/console-values.json'
    template = root / 'kafka/inputs.example.json'
    if _digest(values_path, private=True) != c['values_sha256']:
        raise ValueError('Console values changed')
    _digest(template)
    values = _json(values_path.read_bytes())
    target = _json(template.read_bytes())['prepared_compute_specs']
    if (info['mode'] != 'new_console' or info['platform'] != 'eks' or info.get('console_admin')
            or not supported(b['image']) or b['image'] != c['image_repository'] + ':' + c['image_tag']
            or values['image'] != dict(repository=c['image_repository'], tag=c['image_tag'])
            or values['serviceAccount']['name'] != 'automq-console'
            or c['kube_context'] != info['context'] or c['namespace'] != b['console']
            or target['kubernetes_cluster_id'] != info['context'].split('/')[-1]
            or target['kubernetes_namespace'] != b['broker'] or info['namespace'] != b['broker']
            or (b['console'] == b['broker'] and target['kubernetes_service_account'] == 'automq-console')
            or b.get('network_policy', True) is not True
            or b['fs'] is not (k['features']['wal_mode'] == 'FSWAL')
            or k['version'] != CONSOLE_DATA_PLANE_VERSIONS[c['image_tag']] or info['version'] != k['version']):
        raise ValueError('Console RBAC scope changed')
    if info.get('workloads'):
        console, broker = info['workloads']['console'], info['workloads']['cluster']
        if (console['namespace'] != b['console'] or console['serviceAccount'] != 'automq-console'
                or broker['namespace'] != b['broker'] or broker['arn'] == console['arn']
                or broker['serviceAccount'] != target['kubernetes_service_account']
                or broker['arn'].split('/')[-1] != target['instance_role']):
            raise ValueError('Console service account binding changed')


def check_objects(info, prefix, read, *, pending):
    """Never import existing grants or remove bindings with additional subjects."""
    owner = info['console_rbac']['console']
    for expected in objects(info):
        metadata = expected['metadata']
        cmd = prefix.copy()
        cmd[cmd.index('--namespace') + 1] = metadata.get('namespace', owner)
        kind, name = expected['kind'], metadata['name']
        obj = read(cmd + ['get', kind.lower() + '.rbac.authorization.k8s.io', name,
                          '--ignore-not-found', '-o', 'json'], 12)
        if pending:
            if obj is not None:
                raise SetupError(tr('Existing {0} {1} cannot be adopted. Choose another deployment name.', kind, name))
            continue
        meta = (obj or {}).get('metadata', {})
        labels = meta.get('annotations', {})
        if (meta.get('name') != name or meta.get('namespace') != metadata.get('namespace')
                or labels.get('meta.helm.sh/release-name') != info['name'] + '-console-identity'
                or labels.get('meta.helm.sh/release-namespace') != owner
                or obj.get('aggregationRule') or meta.get('deletionTimestamp')
                or any(obj.get(k) != v for k, v in expected.items() if k != 'metadata')):
            raise SetupError(tr('Check the owner and permissions of {0} {1} before continuing.', kind, name))


def check_installed(root, info, read):
    from verification_runners import context
    from native_terraform_lifecycle import _private_regular, _json
    path = root.parent / 'state/records/accounts.inputs.json'
    _private_regular(path)
    owner = info['console_rbac']['console']
    prefix, _ = context(info, info['context'], owner, read, config=_json(path.read_bytes())['kubeconfig_path'])
    for part, entry in info['workloads'].items():
        cmd = prefix.copy()
        cmd[cmd.index('--namespace') + 1] = entry['namespace']
        sa = read(cmd + ['get', 'serviceaccount', entry['serviceAccount'], '-o', 'json'], 12)
        meta = sa['metadata']
        annotations = meta.get('annotations', {})
        if (meta['name'] != entry['serviceAccount'] or meta['namespace'] != entry['namespace']
                or meta.get('deletionTimestamp')
                or (part == 'console' and sa.get('automountServiceAccountToken') is not True)
                or annotations.get('eks.amazonaws.com/role-arn') != (entry['arn'] if entry['method'] == 'irsa' else None)
                or annotations.get('meta.helm.sh/release-name') != info['name'] + '-' + part + '-identity'
                or annotations.get('meta.helm.sh/release-namespace') != entry['namespace']):
            raise SetupError(tr('Check the owner, IAM binding and token mount of service account {0}/{1}.',
                                entry['namespace'], entry['serviceAccount']))
    check_objects(info, prefix, read, pending=False)
