"""Offline CLI exports and Kubernetes grant boundaries for co-located Console."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from configuration_checkpoint import STEP_REVISIONS
from core import SetupError
import eks_console_rbac as rbac
from native_eks_resources import preflight
from native_terraform_delivery import load
from test_eks_efs_policy import ThreeZones
from test_eks_identity import AGENT, CHOICE, ISSUER, LABELS
from test_native_delivery import journey
from test_native_storage import generate, spec
from test_resource_strategy import Answers
from test_setup import grants_for


class ConsoleRBAC(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve() / 'out'

    def export(self, ui, tag='8.4.19-aws'):
        ui.home_tags = [tag]
        root = generate(self.folder, ui)
        self.assertNotIn(CHOICE, ui.prompts)
        info = load(root)
        self.assertFalse((root / 'console-access').exists())
        self.assertNotIn('console_admin', info)
        for path in ['permissions.json', 'README.md', 'workload-iam/main.tf.json']:
            if (root / path).exists():
                self.assertNotRegex((root / path).read_text(), 'AccessEntr|ClusterAdminPolicy|AssociatedAccessPolicies')
        return root, info

    def test_resume_legacy_draft_replace_home_command_recalculates_plan(self):
        class Interrupt(Answers):
            def choose(self, title, *args, **kw):
                if title == CHOICE:
                    raise KeyboardInterrupt
                return super().choose(title, *args, **kw)

        old = Interrupt('K8S')
        old.home_tags = ['8.4.13-aws']
        with patch.dict(STEP_REVISIONS, cluster_binding=1):
            self.assertEqual(journey(self.folder, 'K8S', 'new', old)[0], 130)
        ui = Answers('K8S')
        ui.home_tags = ['8.4.19-aws']
        ui.selections.update({CHOICE: 'replace', 'Console installation command': 'replace'})
        root = generate(self.folder, ui)
        self.assertEqual(ui.prompts.count(CHOICE), 1)
        self.assertEqual(ui.prompts.count('Console installation command'), 1)
        info = load(root)
        self.assertEqual(info['version'], '5.5.17')
        self.assertTrue(info['console_rbac']['image'].endswith(':8.4.19-aws'))
        self.assertNotIn('console_admin', info)

    def test_release_and_topology_boundaries(self):
        state = dict(console_mode='new', deploy_type='K8S', console_deploy='K8S',
                     home={'image': 'automq.azurecr.io/automq/automq-byoc-console:8.4.17-aws'},
                     eks=dict(arn='one'), console_eks=dict(arn='one'))
        self.assertTrue(rbac.local_console(state))
        with self.assertRaises(SetupError):
            rbac.check_accounts(dict(state, namespace='automq-console', service_account='automq-console'))
        for change in [dict(console_eks=dict(arn='other')), dict(console_mode='existing'),
                       dict(console_deploy='IAAS'), dict(console_mode='software')]:
            self.assertFalse(rbac.local_console({**state, **change}))
        for tag in ['latest', '8.4.20-aws', '8.4.17']:
            with patch.dict(state['home'], image=state['home']['image'].split(':')[0] + ':' + tag):
                with self.assertRaises(SetupError):
                    rbac.check_version(state)

    def assert_network_policy(self, root, info):
        # Check the exported Helm template itself, including the namespace boundary.
        template = (root / 'accounts/chart/templates/console-rbac.yaml').read_text()
        docs = [json.loads(line) for line in template.splitlines() if line.startswith('{"')]
        permissions = [(obj['kind'], obj['metadata'].get('namespace'), grant)
                       for obj in docs for grant in obj.get('rules', [])
                       if 'networkpolicies' in grant['resources']]
        self.assertEqual(permissions, [('Role', info['namespace'], {
            'apiGroups': ['networking.k8s.io'], 'resources': ['networkpolicies'],
            'verbs': ['get', 'create', 'patch', 'delete']})])

    def test_old_rbac_contract_remains_pinned_and_loadable(self):
        original = rbac.scope

        def legacy(state):
            binding = original(state)
            del binding['network_policy']
            return binding

        with patch.object(rbac, 'scope', legacy):
            root, _ = self.export(Answers('K8S'))
        info = load(root)
        self.assertNotIn('networkpolicies', json.dumps(list(rbac.objects(info))))
        template = root / 'accounts/chart/templates/console-rbac.yaml'
        self.assertNotIn('networkpolicies', template.read_text())
        template.write_text(template.read_text().replace('pods/log', 'networkpolicies'))
        with self.assertRaises(ValueError):
            load(root)

    def test_efs_pod_identity_and_reverse_removal(self):
        root, info = self.export(ThreeZones('new'))
        self.assert_network_policy(root, info)
        self.assertEqual(len(set(i['arn'] for i in info['workloads'].values())), 2)
        self.assertTrue(all(i['method'] == 'pod' for i in info['workloads'].values()))
        releases = spec(root, 'accounts')['resource']['helm_release']
        self.assertEqual(releases['console_account']['depends_on'], ['helm_release.cluster_account'])
        docs = list(rbac.objects(info))
        self.assertEqual({o['metadata']['namespace'] for o in docs if o['kind'] == 'Role'},
                         {'automq', 'automq-console'})
        for doc in docs:
            self.assertNotIn('*', json.dumps(doc))
            if doc['kind'].endswith('Binding'):
                self.assertEqual(doc['subjects'], [dict(kind='ServiceAccount', name='automq-console',
                                                        namespace='automq-console')])
        rules = next(o['rules'] for o in docs if o['kind'] == 'ClusterRole')
        pairs = {(r, v) for row in rules for r in row['resources'] for v in row['verbs']}
        self.assertTrue({('namespaces', 'get'), ('csidrivers', 'get'), ('persistentvolumes', 'list')} <= pairs)
        self.assertNotIn(('namespaces', 'delete'), pairs)
        self.assertNotIn(('secrets', 'get'), pairs)
        guide = (root / 'README.md').read_text()
        order = [guide.index('terraform/' + stage + ' plan -destroy')
                 for stage in ('kafka', 'console', 'accounts', 'workload-iam')]
        self.assertEqual(order, sorted(order))
        template = root / 'accounts/chart/templates/console-rbac.yaml'
        template.write_text(template.read_text().replace('pods/log', 'pods/exec'))
        with self.assertRaises(ValueError):
            load(root)

    def assert_console_init_reads(self, root, info):
        inline = spec(root, 'workload-iam')['resource']['aws_iam_role_policy']
        exported = json.loads((root.parent / 'iam/console-permissions.json').read_text())
        expected_name = f"automq-setup-{info['name']}-console-role"
        self.assertEqual(inline['console']['name'], expected_name)
        self.assertEqual(inline['console']['role'], '${aws_iam_role.console.name}')
        for action, kind in [('iam:GetPolicy', 'policy'), ('iam:GetInstanceProfile', 'instance-profile')]:
            arn = f"arn:aws:iam::{info['account']}:{kind}/{expected_name}"
            for policy in (exported, json.loads(inline['console']['policy'])):
                self.assertEqual(grants_for(policy, action), [
                    dict(Effect='Allow', Action=action, Resource=arn)])
                self.assertFalse(grants_for(policy, 'iam:GetPolicyVersion'))
            self.assertFalse(grants_for(json.loads(inline['cluster']['policy']), action))

    def test_efs_console_policy_and_private_handoff(self):
        root, info = self.export(ThreeZones('new'))
        self.assert_console_init_reads(root, info)
        policies = spec(root, 'workload-iam')['resource']['aws_iam_role_policy']
        policy = json.loads(policies['console']['policy'])

        prefix = f"arn:aws:ec2:{info['region']}:"
        eni = prefix + info['account'] + ':network-interface/*'
        vpc = {'ArnLike': {'ec2:Vpc': prefix + '*:vpc/' + info['vpc']}}
        create = grants_for(policy, 'ec2:CreateNetworkInterface')
        self.assertEqual(len(create), 2)
        subnet, = [r for r in create if r['Resource'] == prefix + '*:subnet/*']
        self.assertEqual(subnet['Condition'], vpc)
        other, = [r for r in create if r != subnet]
        self.assertCountEqual(other['Resource'], [eni, prefix + '*:security-group/*'])
        delete, = grants_for(policy, 'ec2:DeleteNetworkInterface')
        self.assertEqual((delete['Resource'], delete['Condition']), (eni, vpc))
        self.assertNotIn('ec2:DeleteNetworkInterface', policies['cluster']['policy'])
        fs, = grants_for(policy, 'elasticfilesystem:CreateFileSystem')
        self.assertEqual(fs['Condition']['StringEquals'], {'aws:RequestedRegion': info['region'],
                                                          'aws:RequestTag/automqVendor': 'automq'})
        for action in ('DeleteMountTarget', 'DeleteFileSystem'):
            rule, = grants_for(policy, 'elasticfilesystem:' + action)
            self.assertEqual(rule['Resource'], f"arn:aws:elasticfilesystem:{info['region']}:{info['account']}:file-system/*")
            self.assertEqual(rule['Condition']['StringEquals']['aws:ResourceTag/automqVendor'], 'automq')

        guide = (root / 'README.md').read_text()
        release = spec(root, 'accounts')['resource']['helm_release']['console_account']
        self.assertIn('state/console/console-secret.json', release['values'][1])
        self.assertIn('state/console/console-secret.json', guide)
        self.assertIn('terraform/accounts', (root / 'console/README.md').read_text())
        self.assertIn('state/records/kafka.inputs.json', (root / 'kafka/README.md').read_text())
        self.assertIn('prepared_features.security', guide)
        self.assertEqual((root.parent / 'state/records/kafka.inputs.json').stat().st_mode & 0o777, 0o600)

    def test_irsa_shared_namespace_one_binding_without_fs_grants(self):
        ui = Answers('K8S')
        ui.selections['AWS workload identity'] = 'irsa'
        old = ui.prompt
        values = {'AutoMQ Kubernetes namespace': 'automq-console', 'EKS OpenID Connect provider URL': ISSUER}
        ui.prompt = lambda title, *a, **kw: values[title] if title in values else old(title, *a, **kw)
        root, info = self.export(ui, '8.4.18-aws')
        self.assert_network_policy(root, info)
        self.assert_console_init_reads(root, info)
        self.assertEqual(info['version'], '5.5.16')
        self.assertEqual(info['namespace'], 'automq-console')
        self.assertEqual([o['kind'] for o in rbac.objects(info)],
                         ['Role', 'RoleBinding', 'ClusterRole', 'ClusterRoleBinding'])
        self.assertNotIn('csidrivers', json.dumps(list(rbac.objects(info))))
        for part, entry in info['workloads'].items():
            release = spec(root, 'accounts')['resource']['helm_release'][part + '_account']
            self.assertEqual(json.loads(release['values'][0])['irsa'], entry['arn'])

    def test_existing_identities_remain_external(self):
        root, info = self.export(Answers('K8S', 'new', 'reuse'))
        self.assertNotIn('workloads', info)
        self.assertFalse((root / 'accounts').exists())
        guide = (root / 'README.md').read_text()
        self.assertIn('verify existing service accounts', guide)
        self.assertNotIn('console_account release creates', guide)

    def test_config_map_preflight_and_foreign_or_changed_grants(self):
        root, info = self.export(Answers('K8S'), '8.4.17-aws')
        prefix = ['kubectl', '--namespace', info['namespace']]
        def read(args, timeout, **kwargs):
            if 'describe-cluster' in args:
                return dict(cluster=dict(arn=info['context'], resourcesVpcConfig=dict(vpcId=info['vpc']),
                                         identity=dict(oidc=dict(issuer=ISSUER)), accessConfig=dict(authenticationMode='CONFIG_MAP')))
            if 'nodes' in args:
                return json.dumps(LABELS)
            if 'daemonset' in args:
                return AGENT
            if 'serviceaccount' in args:
                return ''
            if 'list-pod-identity-associations' in args:
                return dict(associations=[])
            self.assertIn('.rbac.authorization.k8s.io', ' '.join(args))
            return None
        preflight(info, prefix, read, root)
        with self.assertRaises(SetupError):
            rbac.check_objects(info, prefix, Mock(return_value={}), pending=True)
        live = list(rbac.objects(info))
        for obj in live:
            obj['metadata']['annotations'] = {'meta.helm.sh/release-name': info['name'] + '-console-identity',
                                              'meta.helm.sh/release-namespace': 'automq-console'}
        rbac.check_objects(info, prefix, Mock(side_effect=live), pending=False)
        config = root.parent / 'state/records/accounts.inputs.json'
        config.touch(mode=0o600)
        config.write_text(json.dumps({'kubeconfig_path': '/fixture'}))
        accounts = []
        for part, item in info['workloads'].items():
            annotations = {'meta.helm.sh/release-name': info['name'] + '-' + part + '-identity',
                           'meta.helm.sh/release-namespace': item['namespace']}
            accounts.append(dict(metadata=dict(name=item['serviceAccount'], namespace=item['namespace'],
                                               annotations=annotations), automountServiceAccountToken=True))
        with patch('verification_runners.context', return_value=(prefix, 'uid')):
            rbac.check_installed(root, info, Mock(side_effect=accounts + live))
            next(sa for sa in accounts if sa['metadata']['name'] == 'automq-console')['automountServiceAccountToken'] = False
            with self.assertRaises(SetupError):
                rbac.check_installed(root, info, Mock(side_effect=accounts + live))
        changed = deepcopy(live)
        changed[-1]['subjects'].append(dict(kind='User', name='foreign'))
        with self.assertRaises(SetupError):
            rbac.check_objects(info, prefix, Mock(side_effect=changed), pending=False)
