"""Check EKS API access before accepting a selected cluster."""
import ipaddress
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from core import Back, SetupError
from deployment_preparation import EKSPreparationCheckError, PreparationError
from flows import AWSWizard
from setup import UI
from test_complete import cluster, evidence
from test_setup import fixture


class EKSSelectionAccessTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.output = []
        self.wizard = AWSWizard(Path(directory.name) / 'deployment',
                                UI(show=self.output.append))
        self.wizard.state.update(fixture(), deploy_type='K8S', configuration_mode='automatic', wal='S3WAL')
        self.cluster = cluster()
        self.cluster['resourcesVpcConfig'].update(
            endpointPublicAccess=True, endpointPrivateAccess=True,
            publicAccessCidrs=['203.0.113.10/32'])
        self.wizard.aws = Mock()
        self.wizard.aws.read.return_value = {'cluster': self.cluster}
        self.route = {'HTTPS_PROXY': 'http://127.0.0.1:7890',
                      'NO_PROXY': 'test.eks.amazonaws.com', 'AWS_SESSION_TOKEN': 'fake-private-token'}

    def test_selection_checks_api_and_all_read_permissions_before_accepting(self):
        self.wizard.choose_eks = Mock(return_value=self.cluster)
        with patch('deployment_preparation.verify_eks_api', return_value=self.route) as verify, patch(
                'deployment_preparation.run', return_value='yes\n') as run:
            self.wizard.eks_target()
        self.assertEqual(self.wizard.state['eks'], self.cluster)
        self.assertEqual(len(run.call_args_list), 4)
        for call in run.call_args_list:
            self.assertEqual(call.kwargs['env'], self.route)
            command = call.args[0]
            self.assertIn(self.cluster['arn'], command)
            self.assertIn('--request-timeout=8s', command)
            self.assertIn('can-i', command)
            self.assertFalse(Path(command[command.index('--kubeconfig') + 1]).exists())
        self.assertIn('kube-system', run.call_args_list[1].args[0])
        self.assertEqual(run.call_args_list[-1].args[0][-1], 'csidrivers.storage.k8s.io')
        self.assertEqual(self.wizard._eks_access_env, self.route)
        self.assertNotIn('AWS_SESSION_TOKEN', json.dumps(self.wizard.state))
        verify.assert_called_once()

    def test_network_failure_stays_at_selection_and_reports_the_missing_source(self):
        self.wizard.choose_eks = Mock(return_value=self.cluster)
        self.wizard.option = Mock(side_effect=Back())
        failure = EKSPreparationCheckError('us-east-1', self.cluster, 'kube_network',
                                           self.cluster['resourcesVpcConfig'])
        with patch('deployment_preparation.verify_eks_api', side_effect=failure), patch(
                'eks_endpoint_access.current_public_ipv4', return_value=ipaddress.ip_address('203.0.113.20')):
            with self.assertRaises(Back):
                self.wizard.eks_target()
        self.assertNotIn('eks', self.wizard.state)
        text = '\n'.join(self.output)
        self.assertIn('203.0.113.20', text)
        self.assertIn('203.0.113.10/32', text)
        self.assertIn('allow 203.0.113.20/32', text)
        self.wizard.aws.read.assert_called_once_with('eks', 'describe-cluster', '--name', self.cluster['name'])

    def test_only_new_console_requires_reading_pods_across_namespaces(self):
        for mode in ('existing', 'new'):
            with self.subTest(console_mode=mode):
                self.wizard.state['console_mode'] = mode
                self.wizard.option = Mock(return_value='back')

                def check(command, **kwargs):
                    if 'pods' in command:
                        raise PreparationError('kubectl exited with code 1.', exit_code=1)
                    return 'yes'

                with patch('deployment_preparation.verify_eks_api', return_value=self.route), patch(
                        'deployment_preparation.run', side_effect=check) as run:
                    allowed = self.wizard.precheck_eks_access(self.cluster, allow_handoff=False)
                self.assertEqual(allowed, mode == 'existing')
                self.assertEqual(len(run.call_args_list), 4 if mode == 'existing' else 5)
                pod_checks = [call.args[0] for call in run.call_args_list if 'pods' in call.args[0]]
                if mode == 'new':
                    self.assertIn('--all-namespaces', pod_checks[0])
                else:
                    self.assertEqual(pod_checks, [])

    def test_recovery_reselects_and_revalidates_the_new_cluster(self):
        other = {**self.cluster, 'name': 'other-eks', 'arn': self.cluster['arn'].replace('test-eks','other-eks')}
        self.wizard.choose_eks = Mock(side_effect=[self.cluster, other])
        self.wizard.option = Mock(return_value='select')
        error = EKSPreparationCheckError('us-east-1', self.cluster, 'kube_login')
        with patch('deployment_preparation.verify_eks_api', side_effect=[error, self.route]) as verify, patch(
                'deployment_preparation.run', return_value='yes'):
            self.wizard.eks_target()
        self.assertEqual(self.wizard.state['eks'], other)
        self.assertEqual(verify.call_count, 2)

    def test_handoff_is_explicit_and_does_not_store_the_local_proxy_environment(self):
        self.wizard.choose_eks = Mock(return_value=self.cluster)
        self.wizard.option = Mock(return_value='handoff')
        error = EKSPreparationCheckError('us-east-1', self.cluster, 'missing_kubectl')
        with patch('deployment_preparation.verify_eks_api', side_effect=error), patch(
                'deployment_preparation.run') as run:
            self.wizard.eks_target()
        self.assertEqual(self.wizard.state['eks_access_handoff'], self.cluster['arn'])
        run.assert_not_called()
        self.assertNotIn('AWS_SESSION_TOKEN', json.dumps(self.wizard.state))
        self.assertIn('Local Kubernetes API access is unverified.', '\n'.join(self.output))

    def test_read_permission_denied_is_reported_as_authorization_failure(self):
        self.wizard.option = Mock(return_value='back')
        with patch('deployment_preparation.verify_eks_api', return_value=self.route), patch(
                'deployment_preparation.run', side_effect=PreparationError('kubectl exited with code 1.', exit_code=1)):
            self.assertFalse(self.wizard.precheck_eks_access(self.cluster, allow_handoff=False))
        self.assertIn('Kubernetes denied access', '\n'.join(self.output))

    def test_local_collection_rechecks_access_and_passes_the_verified_route(self):
        snapshot = evidence()
        self.wizard.state['eks'] = self.cluster
        self.wizard.precheck_eks_access = Mock(return_value=True)
        self.wizard._eks_access_env = self.route
        with patch.object(self.wizard.ui, 'confirm'), patch.object(
                self.wizard.ui, 'choose', return_value=('local', 'local')), patch(
                'eks.run_evidence_check', return_value=json.dumps(snapshot)) as collect:
            self.wizard.discover_eks_evidence(self.cluster, 'automq-eks', False)
        self.wizard.precheck_eks_access.assert_called_once_with(self.cluster, allow_handoff=False)
        self.assertEqual(collect.call_args.kwargs['env'], self.route)

    def test_console_efs_handoff_checks_imported_driver_evidence(self):
        self.wizard.state.update(console_deploy='K8S', console_eks=self.cluster,
                                 console_eks_subnets=[self.wizard.state['subnet']],
                                 eks_access_handoff=self.cluster['arn'])
        self.wizard.option = Mock(return_value='create')
        self.wizard.manual_input = Mock(return_value='sg-00000000000000001')
        self.wizard.discover_console_efs_node_group = Mock(return_value='sg-00000000000000001')
        self.wizard.manual_console_efs_node_group = Mock(return_value='sg-00000000000000001')
        snapshot = evidence()
        self.wizard.state['console-eks_evidence'] = snapshot
        with patch('eks_console.check_efs_driver') as probe:
            self.wizard.console_storage()
            probe.assert_not_called()
            snapshot['drivers']['items'] = []
            with self.assertRaisesRegex(SetupError, 'imported EKS results must confirm the EFS CSI driver'):
                self.wizard.console_storage()
            self.wizard.state['manual_groups'] = ['eks']
            self.wizard.state.pop('console-eks_evidence')
            self.wizard.console_storage()
            probe.assert_not_called()
        self.wizard.aws.read.assert_not_called()

    def test_handoff_component_repair_returns_to_remote_collection(self):
        self.wizard.state['eks_access_handoff'] = self.cluster['arn']
        missing = evidence()
        missing['drivers']['items'] = []
        self.wizard.file = Mock(side_effect=[
            (Path('old.json'), json.dumps(missing)),
            (Path('fresh.json'), json.dumps(evidence())),
        ])
        self.wizard.precheck_eks_access = Mock(side_effect=AssertionError('Remote repair forced a local check'))
        with patch.object(self.wizard.ui, 'confirm'), patch.object(
                self.wizard.ui, 'choose', side_effect=[('import', 'import'), ('import', 'import')]) as choose, patch.object(
                self.wizard.ui, 'preparation', return_value='r') as prepare, patch(
                'eks.component_commands', side_effect=[Path('prepare-components.sh'), None]):
            result = self.wizard.discover_eks_evidence(self.cluster, 'automq-eks', False)
        self.assertEqual(result['readyNodes'], 1)
        self.assertEqual(prepare.call_args.kwargs['execution'], 'handoff')
        self.assertEqual(choose.call_args_list[1].kwargs['current'][0], 'copy')
        self.wizard.precheck_eks_access.assert_not_called()

    def test_console_subnet_handoff_requires_recorded_remote_capacity_confirmation(self):
        subnets = [dict(self.wizard.state['subnet'], AvailabilityZone=zone)
                   for zone in ('us-east-1a', 'us-east-1c')]
        self.wizard.state.update(console_eks=self.cluster, eks_access_handoff=self.cluster['arn'])
        self.wizard.aws.region = 'us-east-1'
        self.wizard.ui.read = Mock(return_value='yes')

        def select_subnets(*args, **kwargs):
            kwargs['check_selection'](subnets)
            return subnets

        with patch.object(self.wizard, 'subnets', side_effect=select_subnets), patch(
                'eks_console.check_console_capacity') as probe:
            self.wizard.console_eks_subnets()
            probe.assert_not_called()
            self.assertEqual(self.wizard.state['console_eks_subnets'], subnets)
            record = self.wizard.state['manual_confirmations']['Console node capacity for remote deployment']
            requirements = '\n'.join(record['requirements'])
            self.assertIn('us-east-1a, us-east-1c', requirements)
            self.assertIn('1000m CPU, 4Gi memory and one Pod slot', requirements)
            command = record['commands'][0].command
            self.assertIn('mktemp -d', command)
            self.assertIn('--name test-eks', command)
            self.assertIn('--region us-east-1', command)
            self.assertIn('--context ' + self.cluster['arn'], command)
            self.assertIn('topology.kubernetes.io/zone in (us-east-1a,us-east-1c)', command)
            self.assertEqual(command.count('--kubeconfig'), 2)
            self.assertEqual(subprocess.run(['bash', '-n'], input=command, text=True,
                                            capture_output=True).returncode, 0)
            self.assertTrue(self.wizard.ui.read.called)

            self.wizard.state['eks_access_handoff'] = 'another-cluster'
            self.wizard.console_eks_subnets()
            probe.assert_called_once_with('us-east-1', self.cluster, subnets)
