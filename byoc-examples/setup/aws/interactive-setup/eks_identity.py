"""Select a workload identity using evidence from the selected cluster only."""
import re

from core import AWSReadError, SetupError
from eks import workload_identity_trust, workload_role_name
from i18n import tr


def auto(state):
    return state.get('resource_strategy') == 'create' and state.get('deploy_type') == 'K8S'


def issuer_for(cluster):
    issuer = cluster.get('identity', {}).get('oidc', {}).get('issuer', '')
    region = cluster['arn'].split(':')[3]
    if re.fullmatch(r'https://(?:oidc\.eks\.' + re.escape(region) + r'\.amazonaws\.com|oidc-eks\.'
                    + re.escape(region) + r'\.api\.aws)/id/[A-Za-z0-9_-]+', issuer):
        return issuer
    return None


def pod_available(cluster, evidence):
    if not cluster.get('arn') or evidence.get('clusterArn') != cluster['arn']:
        return False
    nodes = [n['metadata'].get('labels', {}) for n in evidence.get('nodes', {}).get('items', [])
             if not n.get('spec', {}).get('unschedulable')]
    if not nodes or any(n.get('kubernetes.io/os') != 'linux' or
                        n.get('eks.amazonaws.com/compute-type', 'ec2') not in ('ec2', 'auto') for n in nodes):
        return False
    if all(n.get('eks.amazonaws.com/compute-type') == 'auto' for n in nodes):
        return cluster.get('computeConfig', {}).get('enabled') is True
    agent = next((r for r in evidence.get('daemonsets', {}).get('items', [])
                  if r.get('metadata', {}).get('name') == 'eks-pod-identity-agent'), {})
    status = agent.get('status', {})
    return (status.get('desiredNumberScheduled', 0) >= len(nodes)
            and status.get('numberReady') == status.get('desiredNumberScheduled')
            and not status.get('numberUnavailable') and not status.get('numberMisscheduled'))


def choose(wizard, purpose):
    s = wizard.state
    cluster = s['eks' if purpose == 'cluster' else 'console_eks']
    arn = cluster['arn']
    evidence = s.get('automq-eks_evidence' if purpose == 'cluster' else 'console-eks_evidence', {})
    if pod_available(cluster, evidence):
        method = 'pod'
    else:
        issuer = issuer_for(cluster)
        if issuer is None or wizard.manual_enabled('iam'):
            return False
        provider = 'arn:aws:iam::' + s['account'] + ':oidc-provider/' + issuer[8:]
        try:
            result = wizard.aws.read('iam', 'get-open-id-connect-provider',
                                     '--open-id-connect-provider-arn', provider)
        except AWSReadError as exc:
            if exc.code != 'NoSuchEntity':
                wizard.ui.explain(tr('IAM OIDC status is unknown. Verify the identity prerequisites with the EKS administrator before applying.'))
                return False
            if s.get('create_oidc') != issuer:
                if not wizard.ui.confirm_dialog(tr('Add the missing IAM OIDC provider for {0}?', cluster['name']),
                        tr('Pod Identity is not confirmed. IRSA needs this shared trust provider for STS. Terraform will create it after deployment approval and retain it on uninstall. Requires iam:CreateOpenIDConnectProvider. No agent or existing provider will change.'),
                        accept=tr('Include the shared provider'), decline=tr('Go back')):
                    from core import Back
                    raise Back()
                s['create_oidc'] = issuer
        else:
            if result.get('Url', '').removeprefix('https://') != issuer[8:] or 'sts.amazonaws.com' not in result.get('ClientIDList', []):
                raise SetupError(tr('The existing OIDC provider does not match the cluster and STS audience. Ask its owner to check the configuration.'))
        method = 'irsa'
    s[purpose + '_binding'] = method
    wizard.ui.explain(tr('AWS identity for {0} · {1}', cluster['name'], 'EKS Pod Identity' if method == 'pod' else 'IRSA'))
    return True


def role(state, part):
    cluster = state['eks' if part == 'cluster' else 'console_eks']
    if cluster['arn'] != 'arn:aws:eks:{}:{}:cluster/{}'.format(state['home']['region'], state['account'], cluster['name']):
        raise SetupError(tr('Check the EKS account, Region and cluster name.'))
    method = state[part + '_binding']
    ns, sa = ((state['namespace'], state['service_account']) if part == 'cluster'
              else (state.get('console_namespace', 'automq-console'), 'automq-console'))
    if method not in ('pod', 'irsa') or (method == 'irsa' and not issuer_for(cluster)):
        raise SetupError(tr('Verify the selected EKS workload identity.'))
    if state.get('console_mode') == 'software':
        from software_deployment import software_role_name
        name = software_role_name(state['software_instance'])
    else:
        name = workload_role_name(state, part + '-role')
    document = workload_identity_trust(state['account'], ns, sa, method, cluster_arn=cluster['arn'],
                                       issuer=issuer_for(cluster))
    return dict(RoleName=name, Arn='arn:aws:iam::' + state['account'] + ':role/' + name,
                AssumeRolePolicyDocument=document, eks_managed=True)


def assign(state, part):
    entry = role(state, part)
    if part == 'console' and entry['Arn'] == state['cluster_role']['Arn']:
        raise SetupError(tr('Kafka and Console need different IAM roles. Select a dedicated Console role before granting EKS access.'))
    state[part + '_role'] = entry
    if state['console_mode'] == 'software':
        state.update(software_role=entry['Arn'], software_create_role=True, software_identity_reviewed=True,
                     software_service_account_source='existing')


def review_access(wizard):
    state = wizard.state
    state.pop('eks_admin_consent', None)
    from eks_console_rbac import local_console
    if local_console(state):
        wizard._fixed_step = True
        return
    target = dict(context=state['eks']['arn'], arn=state['console_role']['Arn'],
                  namespace=state.get('console_namespace', 'automq-console'),
                  serviceAccount='automq-console', method=state['console_binding'])
    wizard.ui.explain(tr('Console {2} requires AmazonEKSClusterAdminPolicy on {0}. The role {1} can read and change all namespaces and Secrets. Restrict who can run Pods in its namespace. No access changes during configuration.', target['context'], target['arn'], state.get('home', {}).get('image', '').partition(':')[2]))
    # Do not restore an affirmative selection when revisiting this step.
    rows = [('external', tr('Leave cluster access to the EKS administrator (default)')),
            ('grant', tr('Authorize Terraform to grant cluster administration to this dedicated Console role and revoke it on uninstall'))]
    if state.get('home', {}).get('image'):
        rows.append(('replace', tr('Return to Console installation command to use a newer Home image')))
    answer = wizard.ui.choose(tr('Who will grant Console cluster access?'), lambda: rows,
                              lambda row: row[1], lambda row: row[0], rows[0], refresh=False)
    if answer[0] == 'replace':
        from core import Back
        raise Back(target='home')
    if answer == rows[1]:
        state['eks_admin_consent'] = target
