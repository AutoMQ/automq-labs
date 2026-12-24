"""Offline deployment contracts for dedicated EKS identities and privileged access."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from core import AWSReadError, Back, SetupError
from eks_identity import choose, role
from native_deployment_review import DeploymentApproval
from native_eks_resources import ADMIN, check_access, check_grant, preflight
from native_terraform_delivery import load
from test_native_storage import generate, spec
from test_resource_strategy import Answers

CLUSTER = 'arn:aws:eks:us-east-1:123456789012:cluster/fixture-eks'
ISSUER = 'https://oidc.eks.us-east-1.amazonaws.com/id/EXAMPLE'
LABELS = {'kubernetes.io/os': 'linux', 'eks.amazonaws.com/compute-type': 'ec2'}
AGENT = dict(metadata=dict(name='eks-pod-identity-agent'), status=dict(numberReady=1, desiredNumberScheduled=1))
CHOICE = 'Who will grant Console cluster access?'


class IdentityTests(TestCase):
    def export(self, mode='new', grant=False):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        ui = Answers('K8S', mode, 'create')
        if grant:
            ui.selections[CHOICE] = 'grant'
        root = generate(Path(temp.name).resolve() / 'export', ui)
        self.assertEqual(ui.prompts.count(CHOICE), int(mode == 'new'))
        return root, load(root)

    def test_capabilities_and_no_implicit_oidc_grant(self):
        w = Mock()
        w.manual_enabled.return_value = False
        cluster = dict(name='fixture-eks', arn=CLUSTER, identity=dict(oidc=dict(issuer=ISSUER)))
        evidence = dict(clusterArn=CLUSTER, nodes=dict(items=[dict(metadata=dict(labels=LABELS.copy()))]),
                        daemonsets=dict(items=[AGENT]))
        s = w.state = dict(eks=cluster, name='example', account='123456789012', home=dict(region='us-east-1'),
                           namespace='app', service_account='broker', **{'automq-eks_evidence': evidence})
        self.assertTrue(choose(w, 'cluster'))
        self.assertEqual(s['cluster_binding'], 'pod')
        w.aws.read.assert_not_called()
        evidence['daemonsets']['items'].clear()
        w.aws.read.return_value = dict(Url=ISSUER[8:], ClientIDList=['sts.amazonaws.com'])
        self.assertTrue(choose(w, 'cluster'))
        trust = role(s, 'cluster')['AssumeRolePolicyDocument']['Statement'][0]
        self.assertEqual(trust['Condition']['StringEquals'][ISSUER[8:] + ':sub'], 'system:serviceaccount:app:broker')
        w.aws.read.side_effect = AWSReadError('iam', 'get-open-id-connect-provider', 'AccessDenied')
        self.assertFalse(choose(w, 'cluster'))
        self.assertNotIn('create_oidc', s)
        w.aws.read.side_effect = AWSReadError('iam', 'get-open-id-connect-provider', 'NoSuchEntity')
        w.ui.confirm_dialog.return_value = False
        with self.assertRaises(Back):
            choose(w, 'cluster')
        self.assertNotIn('create_oidc', s)
        w.ui.confirm_dialog.return_value = True
        self.assertTrue(choose(w, 'cluster'))
        self.assertEqual(s['create_oidc'], ISSUER)

    def test_grant_is_opt_in_exact_and_separate(self):
        for mode in ('new', 'existing', 'software'):
            root, info = self.export(mode)
            self.assertFalse((root / 'console-access').exists())
            self.assertNotIn('console_admin', info)
            self.assertNotIn('eks:AssociateAccessPolicy', (root / 'permissions.json').read_text())
        root, info = self.export(grant=True)
        roles = spec(root, 'workload-iam')['resource']['aws_iam_role']
        for part, sa in [('cluster', 'automq-' + info['name'] + '-kafka'), ('console', 'automq-console')]:
            trust = json.loads(roles[part]['assume_role_policy'])['Statement'][0]['Condition']['StringEquals']
            self.assertEqual(trust['aws:RequestTag/eks-cluster-arn'], CLUSTER)
            self.assertEqual(trust['aws:RequestTag/kubernetes-service-account'], sa)
        grant = info['console_admin']
        self.assertNotEqual(grant['arn'], info['workloads']['cluster']['arn'])
        self.assertIn('eks:AssociateAccessPolicy', (root / 'permissions.json').read_text())
        self.assertNotIn('RoleBinding', (root / 'accounts/chart/templates/account.yaml').read_text())
        rows = []
        for kind in ('aws_eks_access_entry', 'aws_eks_access_policy_association'):
            obj = dict(cluster_name='fixture-eks', principal_arn=grant['arn'])
            if kind.endswith('entry'):
                obj.update(type='STANDARD', tags={'automq-origin': 'setup-command', 'automq-deployment': info['name'],
                                                 'automq-purpose': 'console-access', 'automq-product': 'automq'})
            else:
                obj.update(policy_arn=ADMIN, access_scope=[dict(type='cluster', namespaces=None)])
            rows.append(dict(address=kind + '.console', change=dict(after=obj)))
        plan = dict(resource_changes=rows, variables={'ordinary': {'value': grant}})
        check_grant(root / 'console-access', plan, 'create')
        for field, value in [('principal_arn', info['workloads']['cluster']['arn']), ('cluster_name', 'other'),
                             ('policy_arn', 'other'), ('access_scope', [{'type': 'namespace'}])]:
            bad = deepcopy(plan)
            bad['resource_changes'][1]['change']['after'][field] = value
            with self.assertRaises(ValueError):
                check_grant(root / 'console-access', bad, 'create')
        access = dict(clusterName='fixture-eks', principalArn=grant['arn'], tags=rows[0]['change']['after']['tags'],
                      type='STANDARD')
        policy = dict(policyArn=ADMIN, accessScope={'type': 'cluster'})
        for items in ([], [policy], [policy, policy]):
            read = Mock(side_effect=[dict(accessEntry=access), dict(associatedAccessPolicies=items)])
            if len(items) == 1:
                check_access(info, read)
            else:
                with self.assertRaises(SetupError):
                    check_access(info, read)
        guide = (root / 'README.md').read_text()
        self.assertIn('kafka → console → console-access → accounts → workload-iam → dns', guide)
        self.assertIn('console-access plan -destroy', guide)
        self.assertIn('console-access apply review.tfplan', guide)
        stages = [dict(name=k) for k in ('data', 'dns', 'workload-iam', 'accounts', 'console-access', 'console', 'kafka')]
        approval = DeploymentApproval(root, info, {}, None, stages)
        ui = Mock()
        ui.confirm_dialog.return_value = False
        with self.assertRaises(Back):
            approval.confirm(ui, [])
        self.assertFalse(approval.confirmed)
        ui.confirm_dialog.assert_called_once()
        self.assertIn('AmazonEKSClusterAdminPolicy', ui.confirm_dialog.call_args.args[1])
        (root / 'accounts/chart/templates/account.yaml').write_text('changed')
        with self.assertRaises(ValueError):
            load(root)

    def test_conflicting_account_blocks_before_grant(self):
        root, info = self.export(grant=True)
        cluster = dict(arn=CLUSTER, resourcesVpcConfig=dict(vpcId=info['vpc']),
                       accessConfig=dict(authenticationMode='API'))
        def read(cmd, timeout, **kwargs):
            if 'describe-cluster' in cmd:
                return dict(cluster=cluster)
            if 'nodes' in cmd:
                return json.dumps(LABELS)
            if 'daemonset' in cmd:
                return AGENT
            if 'serviceaccount' in cmd:
                return 'serviceaccount/automq-console' if 'automq-console' in cmd else ''
            self.assertIn('list-pod-identity-associations', cmd)
            return dict(associations=[])
        with self.assertRaisesRegex(SetupError, 'already exists'):
            preflight(info, ['kubectl', '--namespace', info['namespace']], read, root)


    def test_grant_rechecks_live_identity_and_revoke_checks_entry_identity(self):
        from native_eks_resources import before_access_apply
        root, info = self.export(grant=True)
        stage = root / 'console-access'
        grant = info['console_admin']
        ns = grant['namespace']
        role_data = dict(name=grant['arn'].split('/')[-1], arn=grant['arn'], unique_id='this-role')
        role_obj = dict(type='aws_iam_role', name='console', instances=[dict(attributes=role_data)])
        (root / 'workload-iam/terraform.tfstate').write_text(json.dumps(dict(resources=[role_obj])))
        (root.parent / 'state/records/accounts.inputs.json').write_text(json.dumps(dict(kubeconfig_path='/fixture')))
        owner = {'meta.helm.sh/release-name': info['name'] + '-console-identity',
                 'meta.helm.sh/release-namespace': ns}
        account = dict(namespace=ns, name=grant['serviceAccount'], annotations=owner)
        trust = spec(root, 'workload-iam')['resource']['aws_iam_role']['console']['assume_role_policy']
        live = dict(Arn=grant['arn'], RoleId='this-role', AssumeRolePolicyDocument=json.loads(trust))
        entries = []
        def attempt():
            call = Mock(side_effect=[dict(Role=live), dict(accessEntries=entries), dict(metadata=account)])
            before_access_apply(stage, 'create', call)
        with patch('native_terraform_bundle._status', return_value='installed'), \
                patch('verification_runners.context', return_value=(['kubectl', '--namespace', ns], 'uid')), \
                patch('native_eks_resources.preflight') as check:
            attempt()
            check.assert_called_once()
            with patch.dict(live, RoleId='replaced'), self.assertRaises(ValueError):
                attempt()
            drift = json.loads(trust)
            drift['Statement'].append(dict(Effect='Allow', Principal='*', Action='sts:AssumeRole'))
            with patch.dict(live, AssumeRolePolicyDocument=drift), self.assertRaises(ValueError):
                attempt()
            with patch.dict(owner, {'meta.helm.sh/release-name': 'another'}), self.assertRaises(ValueError):
                attempt()
            entries.append(grant['arn'])
            with self.assertRaises(ValueError):
                attempt()
        data = dict(type='aws_eks_access_entry', instances=[dict(attributes=dict(access_entry_arn='original'))])
        (stage / 'terraform.tfstate').write_text(json.dumps(dict(resources=[data])))
        access = dict(clusterName='fixture-eks', principalArn=grant['arn'], type='STANDARD', accessEntryArn='original',
                      tags=spec(root, 'console-access')['resource']['aws_eks_access_entry']['console']['tags'])
        policies = [dict(policyArn=ADMIN, accessScope=dict(type='cluster'))]
        def revoke():
            call = Mock(side_effect=[dict(accessEntry=access), dict(associatedAccessPolicies=policies)])
            before_access_apply(stage, 'delete', call)
        revoke()
        for change in [dict(accessEntryArn='replaced'), dict(kubernetesGroups=['foreign']), dict(tags={})]:
            with patch.dict(access, change), self.assertRaises(SetupError):
                revoke()

    def test_revisiting_grant_defaults_to_administrator(self):
        from eks_identity import review_access
        wizard = Mock()
        wizard.state = dict(eks=dict(arn=CLUSTER), console_role=dict(Arn='console-role'), console_binding='pod')
        wizard.ui.choose.side_effect = lambda _, fetch, *a, **kw: fetch()[1]
        review_access(wizard)
        self.assertIn('eks_admin_consent', wizard.state)
        def accept_default(title, fetch, label, identity, current, **opts):
            self.assertFalse(opts['refresh'])
            self.assertEqual(identity(current), 'external')
            return current
        wizard.ui.choose.side_effect = accept_default
        review_access(wizard)
        self.assertNotIn('eks_admin_consent', wizard.state)
