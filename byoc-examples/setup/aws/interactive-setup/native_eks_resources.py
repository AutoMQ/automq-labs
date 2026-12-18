"""Dedicated EKS prerequisites. One provider per lifecycle root, no external provisioners."""
from hashlib import sha256
import json
import re

import eks_console_rbac as rbac
from core import SetupError, tags
from eks_identity import issuer_for, role
from i18n import tr

RETAIN = ('oidc', 'buckets')
ORDER = (*RETAIN, 'workload-iam', 'accounts', 'console-access')
DNS = {'dns': {'backend': 'local', 'config': {'path': '${path.module}/../dns/terraform.tfstate'}}}
BUCKETS = ('aws_s3_bucket', 'aws_s3_bucket_public_access_block',
           'aws_s3_bucket_server_side_encryption_configuration')
KINDS = {'eks_shared_oidc': ['aws_iam_openid_connect_provider.cluster'],
         'eks_buckets': sorted(k + '.' + n for n in ('data', 'ops') for k in BUCKETS)}
ADMIN = 'arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy'
KINDS['eks_console_access'] = ['aws_eks_access_entry.console', 'aws_eks_access_policy_association.console']
HELM = {}
for _parts in [('cluster',), ('cluster', 'console')]:
    HELM['eks_accounts_' + '_'.join(_parts)] = ['helm_release.' + p + '_account' for p in _parts]
    for _assoc in [(), *_parts, _parts]:
        _pod = (_assoc,) if isinstance(_assoc, str) else _assoc
        _owned = [kind + '.' + p for kind in ('aws_iam_role', 'aws_iam_role_policy') for p in _parts]
        _owned += ['aws_eks_pod_identity_association.' + p for p in _pod]
        KINDS['eks_identity_' + '_'.join(_parts) + '_pod_' + '_'.join(_pod)] = sorted(_owned)


def text(obj):
    return json.dumps(obj, sort_keys=True, indent=2) + '\n'


def write_root(root, info, name, resources, ordinary, *, outputs=None, dns=False):
    from native_terraform_foundation import VERSION
    from native_terraform_package import DIRECT_HELM_PROVIDER_VERSION
    from native_terraform_bundle import _write
    from native_terraform_lifecycle import _digest
    stage = root / name
    stage.mkdir(mode=0o700, exist_ok=name == 'accounts')
    addresses = sorted(k + '.' + n for k, items in resources.items() for n in items)
    helm = name == 'accounts'
    provider, version = ('helm', DIRECT_HELM_PROVIDER_VERSION) if helm else ('aws', VERSION)
    kind, = [key for key, value in (HELM if helm else KINDS).items() if value == addresses]
    config = dict(kubernetes=dict(config_context=info['context'], config_path='${var.kubeconfig_path}')) if helm else (
        dict(region=info['region'], allowed_account_ids=[info['account']]))
    auto = text(dict(ordinary=ordinary))
    variables = dict(ordinary=dict(type='any', nullable=False, validation=[dict(
        condition='${filesha256("${path.module}/ordinary.auto.tfvars.json") == "' + sha256(auto.encode()).hexdigest()
                  + '" && var.ordinary == jsondecode(file("${path.module}/ordinary.auto.tfvars.json")).ordinary}',
        error_message='Use the reviewed workload and original identity settings.')]))
    if helm:
        variables['kubeconfig_path'] = dict(type='string', nullable=False)
        _write(stage / 'inputs.example.json', text(dict(kubeconfig_path=None)))
    cfg = dict(terraform=dict(required_version='>= 1.9.0, < 2.0.0', required_providers={
                   provider: dict(source='hashicorp/' + provider, version='= ' + version)}),
               provider={provider: config}, variable=variables, resource=resources, output=outputs or {'deployment': dict(value=info['name'])})
    if dns:
        cfg['data'] = dict(terraform_remote_state=DNS)
    files = {'main.tf.json': text(cfg), 'ordinary.auto.tfvars.json': auto, 'README.md': notice(info) + '\n'}
    for file, body in files.items():
        _write(stage / file, body)
    manifest = dict(schema_version=1, kind=kind, provider_version=version, owned_resource=addresses,
                    required_external_inputs=['kubeconfig_path'] if helm else [], status='requires_prepared_target',
                    file_sha256={f: _digest(stage / f) for f in files})
    _write(stage / 'manifest.json', text(manifest))
    info['eks_roots'][name] = _digest(stage / 'manifest.json')


def retained_buckets(root, info, names, labels):
    resources = {key: {} for key in BUCKETS}
    for key, name in names.items():
        ref = '${aws_s3_bucket.' + key + '.id}'
        resources[BUCKETS[0]][key] = dict(bucket=name, force_destroy=False, tags=labels,
                                          lifecycle=dict(prevent_destroy=True))
        resources[BUCKETS[1]][key] = dict(bucket=ref, block_public_acls=True, block_public_policy=True,
                                         ignore_public_acls=True, restrict_public_buckets=True)
        resources[BUCKETS[2]][key] = dict(bucket=ref, rule=[dict(
            apply_server_side_encryption_by_default=[dict(sse_algorithm='AES256')])])
    write_root(root, info, 'buckets', resources, names,
               outputs={key: dict(value='${aws_s3_bucket.' + key + '.id}') for key in names})


CHART = """apiVersion: v2
name: automq-workload
version: 1.0.0
"""
TEMPLATE = """apiVersion: v1
kind: ServiceAccount
metadata:
  name: {{ .Values.account | quote }}
  namespace: {{ .Release.Namespace | quote }}
  {{- if .Values.irsa }}
  annotations:
    eks.amazonaws.com/role-arn: {{ .Values.irsa | quote }}
  {{- end }}
{{- if .Values.settings }}
---
apiVersion: v1
kind: Secret
type: Opaque
metadata:
  name: automq-console-config
  namespace: {{ .Release.Namespace | quote }}
data:
  {{- range $key, $value := .Values.settings }}
  {{ $key | quote }}: {{ $value | b64enc | quote }}
  {{- end }}
{{- end }}
{{- if .Values.metadataClass }}
---
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: {{ .Values.metadataClass | quote }}
provisioner: ebs.csi.aws.com
parameters:
  type: gp3
  encrypted: "true"
volumeBindingMode: WaitForFirstConsumer
reclaimPolicy: Retain
allowVolumeExpansion: true
{{- end }}
"""
CHART_FILES = {'Chart.yaml': CHART, 'templates/account.yaml': TEMPLATE}


def accounts(root, info, parts):
    from native_terraform_bundle import _write
    from native_terraform_lifecycle import _digest
    stage = root / 'accounts'
    for d in (stage, stage / 'chart', stage / 'chart/templates'):
        d.mkdir(mode=0o700)
    files = rbac.chart_files(CHART_FILES, info)
    for path, body in files.items():
        _write(stage / 'chart' / path, body)
    releases = {}
    for part, item in parts.items():
        values = dict(account=item['serviceAccount'], irsa=item['arn'] if item['method'] == 'irsa' else '')
        if info.get('metadata_class'):
            values['metadataClass'] = info['metadata_class']
        args = [text(values)]
        checks = ['filesha256("${path.module}/chart/' + f + '") == "' + sha256(body.encode()).hexdigest() + '"'
                  for f, body in files.items()]
        checks.append('length(fileset("${path.module}/chart", "**")) == ' + str(len(files)))
        if part == 'console':
            digest = info['settings_sha256'] = _digest(root.parent / 'state/console/console-secret.json', private=True)
            path = '"${path.module}/../../state/console/console-secret.json"'
            checks.append('filesha256(' + path + ') == "' + digest + '"')
            args.append('${sensitive(jsonencode({settings=jsondecode(file(' + path + ')).stringData}))}')
        # create_namespace creates missing namespaces only. Helm never owns/deletes the namespace.
        releases[part + '_account'] = dict(name=info['name'] + '-' + part + '-identity',
            namespace=item['namespace'], chart='${path.module}/chart', values=args,
            atomic=True, wait=True, create_namespace=True, replace=False, force_update=False,
            lifecycle=dict(precondition=[dict(condition='${' + ' && '.join(checks) + '}',
                                              error_message='Restore the reviewed chart and private Console settings.')]))
    if info.get('console_rbac'):
        releases['console_account']['depends_on'] = ['helm_release.cluster_account']
    write_root(root, info, 'accounts', dict(helm_release=releases),
               dict(kube_context=info['context'], namespace=info['namespace'], identities=parts))


def notice(info):
    lines = [tr('EKS · Terraform creates dedicated service accounts, AWS roles and bindings. Missing namespaces are created and retained. Existing namespaces are never adopted.')]
    for part, entry in info['workloads'].items():
        lines.append('• ' + part + ' · ' + entry['namespace'] + '/' + entry['serviceAccount'] +
                     ' · ' + entry['arn'] + ' · ' + ('IRSA' if entry['method'] == 'irsa' else 'EKS Pod Identity'))
    if 'console' in info['workloads']:
        lines.append(access_notice(info))
        lines.append(tr('Use a dedicated Console namespace with trusted operators only. Apply terraform/accounts before terraform/console. Its console_account release creates the Console ServiceAccount and reads state/console/console-secret.json to create the automq-console-config Secret. Do not pre-create either object. Protect Helm history, plans and state as credentials.'))
    elif info['mode'] == 'existing_console':
        lines.append(tr('The existing Console owner must verify cluster-wide AmazonEKSClusterAdminPolicy on the target EKS cluster. No existing access will be changed.'))
    if info.get('shared_oidc'):
        lines.append(tr('Shared IAM OIDC provider · retained on uninstall') + ' · ' + info['shared_oidc'])
    if info.get('helm_buckets'):
        lines.append(tr('Terraform will create and retain both buckets · {0} · {1}', *info['helm_buckets'].values()))
        lines.append(tr('Encrypted gp3 metadata volumes use Retain. Storage charges continue after removal.'))
    return '\n'.join(lines)


def export(root, state, info):
    if info['platform'] != 'eks':
        return
    if info['mode'] == 'new_console':
        rbac.check_version(state)
        if not info.get('context') or state['console_eks']['arn'] != state['eks']['arn'] or state['eks']['arn'] != info['context']:
            raise SetupError(tr('Check the EKS account, Region and cluster name.'))
        if rbac.supported(state['home']['image']):
            if not rbac.local_console(state):
                raise SetupError(tr('Check the EKS account, Region and cluster name.'))
            if state.get('eks_admin_consent') or state['namespace'] != info['namespace']:
                raise ValueError('Console authorization changed')
            rbac.check_accounts(state)
            info['console_rbac'] = rbac.scope(state)
    if not state.get('cluster_role', {}).get('eks_managed'):
        return
    from core import policies
    from software_deployment import kafka_iam_policy
    from native_private_zone import statement
    direct = info['mode'] == 'direct_eks'
    if (state.get('resource_strategy') != 'create' or not re.fullmatch('[a-z][a-z0-9-]{2,23}', info['name'])
            or not re.fullmatch('[0-9]{12}', info['account'])):
        raise ValueError('Invalid EKS resource scope')
    cluster = state['eks']
    if info['mode'] == 'existing_console':
        info['existing_console_role'] = state['console_role']['Arn']
    labels = {t['Key']: t['Value'] for t in tags(info['name'], 'workload')}
    parts = info['workloads'] = {}
    info['eks_roots'] = {}
    for part in (['cluster', 'console'] if info['mode'] == 'new_console' else ['cluster']):
        entry = role(state, part)
        if state[part + '_role'] != entry:
            raise ValueError('Workload binding changed')
        ns, sa = ((state['namespace'], state['service_account']) if part == 'cluster' else
                  (state.get('console_namespace', 'automq-console'), 'automq-console'))
        if not all(re.fullmatch('[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', v) for v in (ns, sa)):
            raise ValueError('Invalid workload target')
        parts[part] = dict(namespace=ns, serviceAccount=sa, arn=entry['Arn'], method=state[part + '_binding'])
    if 'console' in parts and parts['console']['namespace'] == info['namespace'] and not info.get('console_rbac'):
        raise SetupError(tr('Use separate Console and Kafka namespaces.'))
    if 'console' in parts and state.get('eks_admin_consent'):
        if state['eks_admin_consent'] != dict(context=info['context'], **parts['console']):
            raise ValueError('Console access decision changed')
        info['console_admin'] = state['eks_admin_consent']
    if any(p['method'] == 'irsa' for p in parts.values()):
        info['oidc_issuer'] = issuer_for(cluster)
    if state.get('create_oidc') and any(p['method'] == 'irsa' for p in parts.values()):
        issuer = issuer_for(cluster)
        if not issuer or issuer != state['create_oidc']:
            raise ValueError('OIDC target changed')
        info['shared_oidc'] = issuer
        write_root(root, info, 'oidc', dict(aws_iam_openid_connect_provider=dict(cluster=dict(
            url=issuer, client_id_list=['sts.amazonaws.com'], tags=labels, lifecycle=dict(prevent_destroy=True)))),
            dict(issuer=issuer))
    if direct:
        from software_deployment import software_bucket_names, metadata_class_name
        names = info['helm_buckets'] = dict(data=state['data_bucket'], ops=state['software_ops_bucket'])
        if (tuple(names.values()) != tuple(software_bucket_names(state['software_instance'])) or
                state['software_metadata_class'] != metadata_class_name(state['software_instance']) or
                state.get('software_metadata_class_source') != 'create' or state.get('software_bucket_source') != 'create'):
            raise ValueError('Unexpected Helm storage target')
        info['metadata_class'] = state['software_metadata_class']
        retained_buckets(root, info, names, labels)
        policies_by_part = {'cluster': kafka_iam_policy(names['data'], names['ops'])}
    else:
        policies_by_part = dict(zip(('cluster', 'console'), policies(state)))
    res = dict(aws_iam_role={}, aws_iam_role_policy={})
    outputs = {}
    dns = bool(info.get('private_zone'))
    for part, item in parts.items():
        identity = state[part + '_role']
        policy = policies_by_part[part]
        if dns:
            policy['Statement'].append(statement(part, '${data.terraform_remote_state.dns.outputs.zone_id}'))
        if len(text(policy).replace(' ', '')) > 10000:
            raise ValueError('Role exceeds the inline policy quota')
        ref = 'aws_iam_role.' + part
        res['aws_iam_role'][part] = dict(name=identity['RoleName'], assume_role_policy=json.dumps(
            identity['AssumeRolePolicyDocument'], sort_keys=True), tags=labels)
        # Only the approved zone ID comes from another state.
        res['aws_iam_role_policy'][part] = dict(name=identity['RoleName'], role='${' + ref + '.name}',
            policy=json.dumps(policy, sort_keys=True))
        outputs[part + '_role_arn'] = dict(value='${' + ref + '.arn}')
        if item['method'] == 'pod':
            res.setdefault('aws_eks_pod_identity_association', {})[part] = dict(
                cluster_name=cluster['name'], namespace=item['namespace'], service_account=item['serviceAccount'],
                role_arn=item['arn'], tags=labels, depends_on=['aws_iam_role_policy.' + part])
    write_root(root, info, 'workload-iam', res, parts, outputs=outputs, dns=dns)
    accounts(root, info, parts)
    if info.get('console_admin'):
        write_root(root, info, 'console-access', access_resources(info), info['console_admin'])


def check(root, info):
    from native_terraform_lifecycle import _digest, _package
    roots = info.get('eks_roots', {})
    if info.get('console_rbac'):
        rbac.validate(root, info)
    if not roots:
        return
    if info.get('console_admin'):
        if info['mode'] != 'new_console' or info['console_admin'] != dict(context=info['context'], **info['workloads']['console']):
            raise ValueError('Unexpected access grant')
        if json.loads((root / 'console-access/main.tf.json').read_bytes())['resource'] != access_resources(info):
            raise ValueError('Access grant changed')
    if info['platform'] != 'eks' or set(roots) != {'workload-iam', 'accounts'} | ({'console-access'} if info.get('console_admin') else set()) | (
            {'oidc'} if info.get('shared_oidc') else set()) | ({'buckets'} if info.get('helm_buckets') else set()):
        raise ValueError('Unexpected EKS prerequisites')
    for name, digest in roots.items():
        if (root / name).is_symlink() or _package(root / name)[1] != digest:
            raise ValueError('Workload resources changed')
    files = rbac.chart_files(CHART_FILES, info)
    chart = root / 'accounts/chart'
    if (chart.is_symlink() or (chart / 'templates').is_symlink()
            or {f.relative_to(chart).as_posix() for f in chart.rglob('*') if not f.is_dir()} != set(files)):
        raise ValueError('Unexpected identity chart')
    for path, body in files.items():
        if _digest(chart / path) != sha256(body.encode()).hexdigest():
            raise ValueError('Identity chart changed')
    if 'console' in info['workloads'] and _digest(root.parent / 'state/console/console-secret.json', private=True) != info['settings_sha256']:
        raise ValueError('Console settings changed')


def access_resources(info):
    target = info['console_admin']
    attrs = dict(cluster_name=target['context'].split('/')[-1], principal_arn=target['arn'])
    labels = {t['Key']: t['Value'] for t in tags(info['name'], 'console-access')}
    return dict(aws_eks_access_entry=dict(console=dict(**attrs, type='STANDARD', tags=labels)),
                aws_eks_access_policy_association=dict(console=dict(
                    **attrs, policy_arn=ADMIN, access_scope=[dict(type='cluster')],
                    depends_on=['aws_eks_access_entry.console'])))


def access_notice(info):
    if info.get('console_rbac'):
        return rbac.describe(info['console_rbac'])
    if info.get('console_admin'):
        return tr('High privilege · Terraform grants AmazonEKSClusterAdminPolicy to {0} on {1}, including every namespace and Secret. Uninstall revokes this association and its dedicated access entry.', info['console_admin']['arn'], info['context'])
    if info['mode'] == 'existing_console':
        return tr('The existing Console owner must verify cluster-wide AmazonEKSClusterAdminPolicy on the target EKS cluster. No existing access will be changed.')
    return tr('Administrator action required after workload-iam. Grant the Console role cluster-wide AmazonEKSClusterAdminPolicy on {0} before Kafka. Remove external access after uninstalling Console and before removing workload-iam.', info['context'])


def permissions(info):
    actions = ['iam:CreateRole', 'iam:GetRole', 'iam:TagRole', 'iam:DeleteRole', 'iam:PutRolePolicy',
               'iam:GetRolePolicy', 'iam:DeleteRolePolicy', 'iam:ListRolePolicies', 'iam:ListAttachedRolePolicies',
               'iam:ListInstanceProfilesForRole', 'eks:ListPodIdentityAssociations']
    if any(x['method'] == 'pod' for x in info['workloads'].values()):
        actions += ['eks:CreatePodIdentityAssociation', 'eks:DescribePodIdentityAssociation',
                    'eks:DeletePodIdentityAssociation', 'eks:TagResource', 'iam:PassRole (pods.eks.amazonaws.com)']
    if any(x['method'] == 'irsa' for x in info['workloads'].values()):
        actions += ['iam:GetOpenIDConnectProvider']
    if info.get('shared_oidc'):
        actions += ['iam:CreateOpenIDConnectProvider', 'iam:TagOpenIDConnectProvider', 'iam:ListOpenIDConnectProviderTags']
    if info['mode'] != 'direct_eks' and not info.get('console_rbac'):
        actions += ['eks:ListAssociatedAccessPolicies', 'eks:DescribeAccessEntry']
    if 'console' in info['workloads'] and not info.get('console_rbac'):
        actions += ['eks:ListAccessEntries']
    if info.get('console_admin'):
        actions += ['eks:CreateAccessEntry', 'eks:DeleteAccessEntry', 'eks:TagResource',
                    'eks:AssociateAccessPolicy', 'eks:DisassociateAccessPolicy']
    if info.get('helm_buckets'):
        actions += ['s3:CreateBucket', 's3:GetBucketLocation', 's3:ListBucket', 's3:PutBucketTagging',
                    's3:PutEncryptionConfiguration', 's3:PutBucketPublicAccessBlock']
    result = dict(context=info['context'], identities=info['workloads'], actions=sorted(set(actions)),
                  cluster_policy=ADMIN if info.get('console_admin') else None)
    if info.get('console_rbac'):
        result['kubernetes_rbac'] = list(rbac.objects(info))
    return result


def check_access(info, read, *, expected_entry=None):
    from verification_runners import aws
    target = info['workloads'].get('console') or {'arn': info['existing_console_role']}
    name = info['context'].split('/')[-1]
    args = ('--cluster-name', name, '--principal-arn', target['arn'])
    entry = read(aws(info['region'], 'eks', 'describe-access-entry', *args), 12)['accessEntry']
    policies = read(aws(info['region'], 'eks', 'list-associated-access-policies', *args), 12)
    grants = policies['associatedAccessPolicies']
    if ((expected_entry and entry.get('accessEntryArn') != expected_entry) or entry['clusterName'] != name or entry['principalArn'] != target['arn'] or entry['type'] != 'STANDARD'
            or policies.get('nextToken') or not any(
                p.get('policyArn') == ADMIN and p.get('accessScope', {}).get('type') == 'cluster' for p in grants)):
        raise SetupError(access_notice(info))
    if info.get('console_admin') and (len(grants) != 1 or entry.get('kubernetesGroups') or
            any(entry.get('tags', {}).get(t['Key']) != t['Value'] for t in tags(info['name'], 'console-access'))):
        raise SetupError(tr('Unexpected access entry owner, groups or policies. Check the original EKS grant.'))


def before_access_apply(stage, action, read):
    """Do not grant privileges to a substituted role, account or existing entry."""
    from native_terraform_delivery import load
    from native_terraform_bundle import _status
    from native_terraform_lifecycle import _json
    from verification_runners import aws, context, require
    root = stage.parent
    info = load(root)
    grant = info['console_admin']

    def installed(name, kind):
        require(_status(root / name) == 'installed')
        state = _json((root / name / 'terraform.tfstate').read_bytes())
        obj, = [r for r in state['resources'] if r['type'] == kind and r['name'] == 'console']
        instance, = obj['instances']
        require(not instance.get('deposed') and not instance.get('status'))
        return instance['attributes']

    if action == 'delete':
        state = _json((stage / 'terraform.tfstate').read_bytes())
        entry, = [r for r in state['resources'] if r['type'] == 'aws_eks_access_entry']
        arn = entry['instances'][0]['attributes']['access_entry_arn']
        require(arn)
        check_access(info, read, expected_entry=arn)
        return
    require(action == 'create' and _status(root / 'accounts') == 'installed')
    role = installed('workload-iam', 'aws_iam_role')
    live = read(aws(info['region'], 'iam', 'get-role', '--role-name', role['name']), 12)['Role']
    require(live['Arn'] == role['arn'] == grant['arn'] and live['RoleId'] == role['unique_id'])
    # Role IDs survive changes to the trust policy. Reconstruct the approved
    # principal independently and reject additional principals or statements.
    from eks import workload_identity_trust
    trust = workload_identity_trust(info['account'], grant['namespace'], grant['serviceAccount'],
                                    grant['method'], cluster_arn=info['context'], issuer=info.get('oidc_issuer'))
    actual = live['AssumeRolePolicyDocument']
    if grant['method'] == 'pod':
        actual['Statement'][0]['Action'] = sorted(actual['Statement'][0]['Action'])
    require(actual == trust)
    entries = read(aws(info['region'], 'eks', 'list-access-entries', '--cluster-name', info['context'].split('/')[-1]), 12)
    require(not entries.get('nextToken') and grant['arn'] not in entries['accessEntries'])
    path = root.parent / 'state/records/accounts.inputs.json'
    prefix, _ = context(info, info['context'], grant['namespace'], read, config=_json(path.read_bytes())['kubeconfig_path'])
    sa = read(prefix + ['get', 'serviceaccount', grant['serviceAccount'], '-o', 'json'], 12)['metadata']
    annotations = sa['annotations']
    require(sa['namespace'] == grant['namespace'] and sa['name'] == grant['serviceAccount']
            and annotations['meta.helm.sh/release-name'] == info['name'] + '-console-identity'
            and annotations['meta.helm.sh/release-namespace'] == grant['namespace']
            and annotations.get('eks.amazonaws.com/role-arn') == (grant['arn'] if grant['method'] == 'irsa' else None))
    preflight(info, prefix, read, root)


def preflight(info, prefix, read, root):
    from verification_runners import aws
    from native_terraform_bundle import _status
    from eks_identity import pod_available
    name = info['context'].split('/')[-1]
    cluster = read(aws(info['region'], 'eks', 'describe-cluster', '--name', name), 12)['cluster']
    if cluster['arn'] != info['context'] or cluster['resourcesVpcConfig']['vpcId'] != info['vpc']:
        raise SetupError(tr('Check the EKS account, Region and cluster name.'))
    if info.get('console_rbac') and not cluster.get('identity', {}).get('oidc', {}).get('issuer'):
        raise SetupError(tr('Verify the selected EKS workload identity.'))
    if ('console' in info['workloads'] and not info.get('console_rbac')
            and cluster['accessConfig']['authenticationMode'] not in ('API', 'API_AND_CONFIG_MAP')):
        raise SetupError(tr('Verify the target VPC and EKS API access entry support.'))
    if info['mode'] == 'existing_console':
        check_access(info, read)

    def namespaced(ns):
        cmd = prefix.copy()
        cmd[cmd.index('--namespace') + 1] = ns
        return cmd
    methods = {v['method'] for v in info['workloads'].values()}
    if 'pod' in methods:
        nodes = read(prefix + ['get', 'nodes', '-o', 'jsonpath={range .items[*]}{.metadata.labels}{"\\n"}{end}'], 15, text=True)
        items = [dict(metadata=dict(labels=json.loads(line))) for line in nodes.splitlines() if line.strip()]
        evidence = dict(clusterArn=cluster['arn'], nodes=dict(items=items))
        if not pod_available(cluster, evidence):
            ds = read(namespaced('kube-system') + ['get', 'daemonset', 'eks-pod-identity-agent', '-o', 'json'], 15)
            evidence['daemonsets'] = dict(items=[ds])
        if not pod_available(cluster, evidence):
            raise SetupError(tr('Check Pod Identity support on the target Linux workers and the agent rollout.'))
    if 'irsa' in methods:
        issuer = issuer_for(cluster)
        if not issuer or issuer != info['oidc_issuer']:
            raise SetupError(tr('Verify the selected EKS workload identity.'))
        if not info.get('shared_oidc') or _status(root / 'oidc') == 'installed':
            provider = 'arn:aws:iam::' + info['account'] + ':oidc-provider/' + issuer[8:]
            value = read(aws(info['region'], 'iam', 'get-open-id-connect-provider', '--open-id-connect-provider-arn', provider), 12)
            if value['Url'].removeprefix('https://') != issuer[8:] or 'sts.amazonaws.com' not in value['ClientIDList']:
                raise SetupError(tr('Verify the selected EKS workload identity.'))
    pending = _status(root / 'accounts') in ('new', 'planned_create')
    if info.get('console_rbac'):
        rbac.check_objects(info, prefix, read, pending=pending)
    fresh = _status(root / 'workload-iam') in ('new', 'planned_create')
    for part, item in info['workloads'].items():
        ns, sa = item['namespace'], item['serviceAccount']
        if pending:
            existing = read(namespaced(ns) + ['get', 'serviceaccount', sa, '--ignore-not-found', '-o', 'name'], 12, text=True)
            if existing.strip():
                raise SetupError(tr('Service account {0}/{1} already exists. Choose a dedicated namespace or reuse its verified identity.', ns, sa))
        result = read(aws(info['region'], 'eks', 'list-pod-identity-associations', '--cluster-name', name,
                          '--namespace', ns, '--service-account', sa), 12)
        rows = result['associations']
        if result.get('nextToken') or len(rows) != int(not fresh and item['method'] == 'pod'):
            raise SetupError(tr('Check Pod Identity associations for {0}/{1}. Existing bindings cannot be adopted.', ns, sa))
        if rows:
            association = read(aws(info['region'], 'eks', 'describe-pod-identity-association', '--cluster-name', name,
                                   '--association-id', rows[0]['associationId']), 12)['association']
            if (association['roleArn'], association['namespace'], association['serviceAccount']) != (item['arn'], ns, sa) or (
                    association.get('targetRoleArn') or association.get('disableSessionTags')):
                raise SetupError(tr('Verify the selected EKS workload identity.'))


def check_grant(stage, plan, action):
    """Pin both sides of the privilege boundary, including the saved destroy plan."""
    from native_terraform_delivery import load
    from native_terraform_lifecycle import _json
    from verification_runners import require
    info = load(stage.parent)
    grant = info['console_admin']
    require(stage.name == 'console-access' and plan['variables'] == {'ordinary': {'value': grant}})
    spec = access_resources(info)
    before = {}
    if action == 'delete':
        for row in _json((stage / 'terraform.tfstate').read_bytes())['resources']:
            instance, = row['instances']
            require(row['mode'] == 'managed' and not row.get('module') and not instance.get('deposed'))
            before[row['type'] + '.' + row['name']] = instance['attributes']
        require(sorted(before) == KINDS['eks_console_access'])
    require(sorted(r['address'] for r in plan['resource_changes']) == KINDS['eks_console_access'])
    for row in plan['resource_changes']:
        kind, name = row['address'].split('.')
        expected = spec[kind][name]
        change = row['change']
        values = change['after' if action == 'create' else 'before']
        require(values['principal_arn'] == grant['arn'] and values['cluster_name'] == expected['cluster_name'])
        if before:
            require(values['id'] and values['id'] == before[row['address']]['id'])
        if kind == 'aws_eks_access_entry':
            require(values['type'] == 'STANDARD' and values['tags'] == expected['tags']
                    and not values.get('kubernetes_groups'))
        else:
            scope, = values['access_scope']
            require(scope['type'] == 'cluster' and not scope.get('namespaces') and values['policy_arn'] == ADMIN)


def review_change(stage, change, resources, variables):
    from native_deployment_review import matches, read, resolve, unknown
    from verification_runners import require
    kind, name = change['address'].split('.')
    delta = change['change']
    after = delta['after']
    expected = resolve({k: v for k, v in resources[kind][name].items()
                        if k not in ('lifecycle', 'depends_on')}, variables)
    if kind == 'aws_iam_role_policy':
        expected['role'] = resources['aws_iam_role'][name]['name']
        token = '${data.terraform_remote_state.dns.outputs.zone_id}'
        if token in expected['policy']:
            from native_private_zone import installed
            from native_terraform_delivery import load
            expected['policy'] = expected['policy'].replace(token, installed(stage.parent, load(stage.parent)))
    if kind == 'helm_release':
        require(not any(after.get(k) for k in ('replace', 'force_update', 'postrender', 'set', 'set_list', 'set_sensitive')))
        if stage.name == 'accounts':
            expected['chart'] = './chart'
            if name == 'console_account':
                doc = read(stage.parent.parent / 'state/console/console-secret.json')
                require(json.loads(after['values'][1]) == {'settings': doc['stringData']})
                expected['values'][1] = after['values'][1]
        else:
            filename = '../../helm/values.json' if name == 'kafka' else '../../state/console/console-values.json'
            require(variables['reviewed_values_path'] == filename)
            expected['values'] = [(stage / filename).read_text()]
    if kind == 'aws_iam_role':
        require(not after.get('force_detach_policies') and not after.get('managed_policy_arns'))
    for key, value in expected.items():
        require(not unknown(delta.get('after_unknown', {}).get(key, False)))
        if key in ('assume_role_policy', 'policy'):
            require(json.loads(value) == json.loads(after[key]))
        else:
            require(matches(value, after[key]))
