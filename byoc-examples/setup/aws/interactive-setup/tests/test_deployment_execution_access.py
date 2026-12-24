import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from deployment_execution_access import confirm_existing_roles, execution_permissions, verify_installation_access
from deployment_preparation import PreparationError, verify_role_permissions


class ExistingDeploymentAccessTests(unittest.TestCase):
    def test_runtime_permissions_accept_separately_named_inline_policies(self):
        role_arn = 'arn:aws:iam::123456789012:role/kafka'
        trust = {'Statement': [{'Effect': 'Allow', 'Action': 'sts:AssumeRole',
                                'Principal': {'Service': 'ec2.amazonaws.com'}}]}
        allow = {'Effect': 'Allow', 'Action': 's3:GetObject', 'Resource': 'arn:aws:s3:::data/*'}
        role = {'name': 'kafka', 'arn': role_arn, 'trust': trust,
                'policies': [{'arn': 'reviewed-policy', 'document': {'Statement': [allow]}}]}
        policies = {'Statement': [{'Sid': 'EnterprisePolicy', **allow, 'Action': ['s3:GetObject']}]}
        responses = {'get-role': {'Role': {'Arn': role_arn, 'AssumeRolePolicyDocument': trust}},
                     'list-attached-role-policies': {'AttachedPolicies': []},
                     'list-role-policies': {'PolicyNames': ['ExistingCompanyPolicy']},
                     'get-role-policy': {'PolicyDocument': policies}}
        call = Mock(side_effect=lambda service, operation, *args, **kwargs: responses[operation])
        verify_role_permissions(call, role)
        self.assertEqual([request.args[1] for request in call.call_args_list], list(responses))
        policies['Statement'].clear()
        with self.assertRaisesRegex(PreparationError, 'Could not match all reviewed policy statements'):
            verify_role_permissions(call, role)

    def test_eks_install_checks_the_console_storage_the_installer_creates(self):
        arn = 'arn:aws:eks:us-east-1:123456789012:cluster/test-eks'
        volume, storage_class = 'persistentvolumes', 'storageclasses.storage.k8s.io'
        for storage, required, unused, description in (
                (None, storage_class, volume, 'storage class'),
                ({'source': 'existing'}, volume, storage_class, 'persistent volume'),
                ({'source': 'create'}, volume, storage_class, 'persistent volume')):
            review = {'consoleDeploy': 'K8S', 'consoleEksArn': arn, 'consoleNamespace': 'test-console',
                      'region': 'us-east-1'}
            if storage:
                review['consoleStorage'] = storage
            denied = {unused}

            def can_create(command, **kwargs):
                resource = command[command.index('create') + 1]
                if resource in denied:
                    raise PreparationError('no')
                return 'yes\n'

            with self.subTest(storage=storage), \
                    patch('deployment_execution_access.verify_preparation_account'), \
                    patch('deployment_execution_access.verify_eks_api', return_value={}), \
                    patch('deployment_execution_access.run', side_effect=can_create) as run:
                verify_installation_access(review)
                checks = [call.args[0][call.args[0].index('create') + 1:] for call in run.call_args_list]
                self.assertEqual(checks[0], [required])
                self.assertTrue(all(check[1:] == ['-n', 'test-console'] for check in checks[1:]))
                denied.add(required)
                with self.assertRaisesRegex(PreparationError, f'permission to create {required} on {arn}'):
                    verify_installation_access(review)
                self.assertIn(f'including the {description} and Helm release', execution_permissions(review, True)[0])

    def test_existing_console_reads_roles_or_imports_receipt_without_ec2_install_checks(self):
        review = {'consoleRole': 'console-role', 'clusterRole': 'kafka-role', 'consoleMode': 'existing'}
        plan = {'roles': []}
        receipt = {'status': 'prepared', 'planSha256': 'reviewed'}
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            ui = Mock()
            ui.file.return_value = (None, json.dumps(receipt))
            choices = Mock(side_effect=['check', 'import'])
            with patch('deployment_execution_access.verify_existing_roles', side_effect=PreparationError('Access denied')), \
                    patch('deployment_execution_access.verify_installation_access') as install:
                self.assertTrue(confirm_existing_roles(ui, directory, review, plan, receipt, prepared=False,
                                                       needs_installation=False, choose=choices))
            self.assertEqual(json.loads((directory / 'deployment-preparation/preparation-result.json').read_text()), receipt)
            install.assert_not_called()
            self.assertEqual(ui.show_error.call_count, 1)
            self.assertTrue(any('Console OpenAPI' in call.args[0] for call in ui.explain.call_args_list))
