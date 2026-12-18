import json
from hashlib import sha256
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml

from core import SetupError, export, export_preparation, policies
from deployment_files import export_aws_cli, export_terraform, policy_exports, verify_exported_policies, write_deployment_files
from deployment_layout import create_bundle, records_directory
from deployment_preparation import grant_aws_permissions, load_policy_files, permission_statements
from final_deployment import cleanup_command, finish_deployment, resume_command
from i18n import use_language
from permission_groups import policy_parts
from setup import main
from test_complete import cluster
from test_setup import fixture


class DeploymentFilesTests(unittest.TestCase):
    def test_local_test_ca_is_linked_only_for_current_export_in_both_layouts(self):
        for organized in (False, True):
            for lang in ('en', 'zh-CN'):
                with self.subTest(organized=organized, lang=lang), tempfile.TemporaryDirectory() as tmp, use_language(lang):
                    root = Path(tmp).resolve() / 'deployment'
                    records = create_bundle(root) if organized else root
                    records.mkdir(parents=True, exist_ok=True)
                    state = dict(fixture(), dns_mode='private', transport=['tls'], auth=['sasl'],
                                 local_test_tls=True,
                                 tls_material={'certificateChain': 'test leaf', 'privateKey': 'test key',
                                               'certificateAuthority': 'test public CA'})
                    export(records, state)
                    if organized:
                        for key in ('cluster_role', 'console_role'):
                            state[key]['AssumeRolePolicyDocument'] = {'Version': '2012-10-17', 'Statement': []}
                        export_preparation(records, state)
                    guide = write_deployment_files(records, resume=resume_command(records))
                    self.assertEqual((root / 'kafka-test-ca.pem').read_text(), 'test public CA')
                    self.assertIn('[kafka-test-ca.pem](kafka-test-ca.pem)', guide.read_text())
                    self.assertNotIn('test key', guide.read_text())
                    (root / 'kafka-test-ca.pem').unlink()
                    self.assertNotIn('(kafka-test-ca.pem)', write_deployment_files(
                        records, resume=resume_command(records)).read_text())
                    # A previous test CA on disk does not describe an enterprise certificate.
                    (root / 'kafka-test-ca.pem').write_text('old CA')
                    state.pop('local_test_tls')
                    export(records, state)
                    self.assertNotIn('(kafka-test-ca.pem)', write_deployment_files(
                        records, resume=resume_command(records)).read_text())

    def test_eks_export_lists_rbac_by_identity_and_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'deployment'
            records = create_bundle(root)
            state = fixture()
            target = cluster()
            state.update(deploy_type='K8S', eks=target, namespace='kafka-test', service_account='kafka-runtime',
                         console_mode='new', console_deploy='K8S', console_eks=target,
                         console_namespace='console-test', wal='S3WAL', karpenter_nodepool='kafka-workers',
                         lb_subnets=[state['subnet']], console_efs={'source': 'existing'},
                         console_web_access={'mode': 'ingress'})
            from eks import scheduling

            state['schedule'] = scheduling('{}', nodepool='kafka-workers')
            state['workload_bindings'] = {
                'cluster-role': (target, 'kafka-test', 'kafka-runtime', 'pod'),
                'console-role': (target, 'console-test', 'automq-console', 'irsa'),
            }
            for key in ('cluster_role', 'console_role'):
                state[key]['AssumeRolePolicyDocument'] = {'Version': '2012-10-17', 'Statement': []}
            with use_language('zh-CN'):
                export(records, state)
                export_preparation(records, state)
                guide = write_deployment_files(records, resume=resume_command(records))
            report = (root / 'EKS-RBAC.md').read_text()
            request = json.loads((root / 'state' / 'cluster' / 'cluster-request.json').read_text())
            self.assertEqual(yaml.safe_load((root / 'kafka-scheduling.yaml').read_text()),
                             json.loads(request['spec']['scheduleSpec']))
            self.assertIn('(kafka-scheduling.yaml)', guide.read_text())
            self.assertIn('[审阅 EKS Kubernetes RBAC](EKS-RBAC.md)', guide.read_text())
            self.assertIn('AmazonEKSClusterAdminPolicy', report)
            self.assertIn('`type=cluster`', report)
            self.assertIn('命名空间 `kube-system`', report)
            self.assertIn('命名空间 `console-test` | `ingresses.networking.k8s.io` | `create`', report)
            self.assertIn('`serviceaccounts` · `automq-console` | `patch`', report)
            self.assertNotIn('`serviceaccounts` · `kafka-runtime` | `patch`', report)
            self.assertIn('`nodepools.karpenter.sh`', report)
            self.assertIn('`kafka-test/kafka-runtime`', report)
            self.assertIn('命名空间 `kafka-test` | `jobs.batch` | `get, create, delete`', report)
            self.assertIn('命名空间 `console-test` | `pods/portforward` | `create`', report)
            self.assertIn('命名空间 `kafka-test` | `Role` · `<release>-automq-role` | '
                          '`RoleBinding` · `<release>-automq-role-binding`', report)
            self.assertIn('集群级 | `ClusterRole` · `<release>-automq-cluster-role` | '
                          '`ClusterRoleBinding` · `<release>-automq-cluster-role-binding`', report)
            self.assertIn('| `core` | `persistentvolumeclaims` | `get, list, watch, create, update, delete` | '
                          '所有安装 | 读取 Pod 引用的 PVC，定位它绑定的 PV。', report)
            self.assertIn('| `apps` | `statefulsets/scale` | `get, patch, update` | '
                          '`global.autoscaling.enabled` 为 true 时 |', report)
            self.assertIn('| `storage.k8s.io` | `volumeattachments` | `get, list, delete` | 所有安装 |', report)
            self.assertNotIn('storageclasses.storage.k8s.io', report)

    def test_organized_export_moves_with_public_entry_points_and_reviewed_policies(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            root = parent / 'deployment with spaces'
            records = create_bundle(root)
            state = fixture()
            state.update(console_mode='existing', deploy_type='IAAS',
                         api_credentials={'accessKey': 'LocalAccessKey', 'secretKey': 'LocalTestSecret'})
            for key in ('cluster_role', 'console_role'):
                state[key]['AssumeRolePolicyDocument'] = {'Version': '2012-10-17', 'Statement': []}
            export(records, state)
            export_preparation(records, state)
            export_aws_cli(records)
            export_terraform(records)
            guide = write_deployment_files(records, resume=resume_command(records))
            policy_names = [name for name, _, _ in policy_exports(records)]
            self.assertEqual(guide, root / 'README.md')
            self.assertEqual(set(path.name for path in root.iterdir()),
                             {'README.md', 'aws-cli', 'terraform', 'state', 'iam'})
            self.assertIn('[Review IAM by deployment phase](iam/README.md)', guide.read_text())
            self.assertIn('iam/console-trust-policy.json', policy_names)
            self.assertIn('iam/provision/console-provision-permissions.json', policy_names)
            self.assertIn('iam/runtime/cluster-runtime-permissions.json', policy_names)
            self.assertIn('iam/deprovision/console-deprovision-permissions.json', policy_names)
            self.assertTrue((root / 'state/cluster/cluster-request.json').is_file())
            self.assertTrue((root / 'state/credentials/cmp-credentials.json').is_file())
            self.assertNotIn('LocalTestSecret', guide.read_text())
            self.assertIn('--deploy-from "$(pwd -P)"', guide.read_text())
            self.assertIn(str(root), cleanup_command(records))
            manifest = (root / 'terraform/main.tf.json').read_text()
            self.assertIn('/../state/cluster/cluster-request.json', manifest)
            for name, source, _ in policy_exports(records):
                self.assertEqual((root / name).read_bytes(), source.read_bytes())

            moved = parent / 'moved deployment'
            root.rename(moved)
            records = records_directory(moved)
            self.assertEqual(records, moved / 'state/records')
            verify_exported_policies(records)
            with patch('final_deployment.finish_deployment') as finish:
                self.assertEqual(main(['--deploy-from', str(moved)]), 0)
            self.assertEqual(finish.call_args.args[1], records)
            self.assertEqual(finish.call_args.kwargs, {"inspect_only": True})
            executable = parent / 'fake wizard'
            executable.write_text('#!/bin/bash\nprintf "%s\\n" "$@"\n')
            executable.chmod(0o700)
            for runner in ('aws-cli/deploy.sh', 'terraform/deploy.sh'):
                result = subprocess.run(['bash', str(moved / runner)], cwd=parent, capture_output=True,
                                        text=True, check=True,
                                        env={**os.environ, 'AUTOMQ_SETUP_EXECUTABLE': str(executable)})
                self.assertEqual(result.stdout.splitlines()[2:4], ['--deploy-from', str(moved)])
            signed = records / 'signed-create'
            subprocess.run(['bash', str(moved / 'aws-cli/generate-kafka-request.sh'),
                            'https://console.example.com', str(signed)], cwd=parent,
                           capture_output=True, text=True, check=True)
            self.assertTrue((signed / 'create-cluster.sh').is_file())
            self.assertTrue((records / 'cleanup.py').is_file())
            self.assertIn(str(moved), shlex.split(cleanup_command(records)))
            subprocess.run(['bash', str(records / 'cleanup.sh'), '--help'], capture_output=True, check=True)
            for options, expected in (([], '--preview'), (['--apply', '--cluster-only'], '--cluster-only')):
                result = subprocess.run(['bash', str(records / 'cleanup.sh'), *options], cwd=parent,
                                        capture_output=True, text=True, check=True,
                                        env={**os.environ, 'AUTOMQ_SETUP_EXECUTABLE': str(executable)})
                flags = result.stdout.splitlines()
                self.assertEqual(flags[2:4], ['--cleanup-from', str(records)])
                self.assertIn(expected, flags)
                self.assertEqual('--preview' in flags, not options)
            (moved / policy_names[0]).write_text('{}')
            with self.assertRaisesRegex(SetupError, 'Restore the reviewed IAM file'):
                verify_exported_policies(records)

    def test_phased_policies_keep_default_permissions_and_export_manual_detach_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'deployment'
            records = create_bundle(root)
            state = fixture()
            state.update(console_mode='existing', deploy_type='IAAS', api_credentials={'accessKey': 'id', 'secretKey': 'key'})
            legacy = policies(state)
            for key in ('cluster_role', 'console_role'):
                state[key]['AssumeRolePolicyDocument'] = {'Version': '2012-10-17', 'Statement': []}
            export(records, state)
            command, _ = export_preparation(records, state)
            plan = load_policy_files(json.loads((command.parent / 'preparation-plan.json').read_text()), command.parent)
            export_aws_cli(records)

            for expected, role in zip(legacy, plan['roles']):
                self.assertEqual(set(permission_statements(expected)),
                                 {grant for item in role['policies'] for grant in permission_statements(item['document'])})
                all_sids = [s['Sid'] for p in role['policies'] for s in p['document']['Statement']]
                self.assertEqual(len(all_sids), len(set(all_sids)))
                for item in role['policies']:
                    self.assertLessEqual(len(json.dumps(item['document'], separators=(',', ':'))), 6144)

            console = plan['roles'][1]
            grants = {phase: [json.loads(atomic) for p in console['policies'] if p['phase'] == phase
                              for atomic in permission_statements(p['document'])]
                      for phase in ('provision', 'runtime', 'deprovision')}
            self.assertEqual([(entry['Action'], entry['Resource']) for entry in grants['provision']],
                             [(['s3:CreateBucket'], ['arn:aws:s3:::automq-data-*'])])
            self.assertEqual([entry['Action'] for entry in grants['deprovision']], [['ec2:DeleteKeyPair']])
            runtime_actions = {entry['Action'][0] for entry in grants['runtime']}
            self.assertTrue({'ec2:RunInstances', 'ec2:TerminateInstances', 'ec2:DeleteVolume',
                             'route53:ChangeResourceRecordSets', 'iam:PassRole'} <= runtime_actions)
            self.assertIn((['s3:CreateBucket'], ['arn:aws:s3:::automq-ops-test']),
                          [(entry['Action'], entry['Resource']) for entry in grants['runtime']])

            attached = set()

            def iam(_service, action, *args, **_options):
                if action == 'list-attached-role-policies':
                    return {'AttachedPolicies': [{'PolicyArn': policy} for policy in attached]}
                if action == 'get-policy':
                    return None
                if action == 'create-policy':
                    return {}
                if action == 'attach-role-policy':
                    attached.add(args[args.index('--policy-arn') + 1])
                    return {}
                self.fail(f'Preparation attempted {action}')

            grant_aws_permissions(iam, console)
            self.assertEqual(attached, {p['arn'] for p in console['policies']})
            for phase in ('provision', 'deprovision'):
                guide = (root / 'iam' / phase / 'README.md').read_text()
                expected_arns = {p['arn'] for p in console['policies'] if p['phase'] == phase}
                for line in guide.splitlines():
                    if line.startswith('aws iam '):
                        self.assertIn(shlex.split(line)[-1], expected_arns)
                self.assertIn('detach-role-policy', guide)
                self.assertIn('attach-role-policy', guide)
            self.assertNotIn('detach-role-policy', (root / 'iam/runtime/README.md').read_text())
            self.assertNotIn('detach-role-policy', (root / 'aws-cli/prepare-iam.sh').read_text())

    def test_partition_keeps_feature_grants_across_deployment_modes(self):
        for platform in ('IAAS', 'K8S'):
            for fs in (None, 'EFS_PROVISIONED', 'FSXONTAP'):
                for managed_bucket in (False, True):
                    with self.subTest(platform=platform, filesystem=fs, managed_bucket=managed_bucket):
                        state = fixture()
                        state.update(deploy_type=platform, eks={
                            'name': 'test-eks',
                            'arn': 'arn:aws:eks:us-east-1:123456789012:cluster/test-eks',
                        }, dns_mode='public', public_dns={
                            'crossAccountRole': 'arn:aws:iam::999999999999:role/dns',
                        }, data_bucket=None if managed_bucket else 'user-data')
                        if fs:
                            state['filesystem'] = {'fileSystemType': fs}
                        for policy in policies(state):
                            original = set(permission_statements(policy))
                            parts = policy_parts(policy, phased=True)
                            self.assertEqual(original, {grant for _, part in parts for grant in permission_statements(part)})
                            flattened = {**policy, 'Statement': [s for _, part in parts for s in part['Statement']]}
                            self.assertEqual(parts, policy_parts(flattened, phased=True))
                            for phase, part in parts:
                                if phase != 'runtime':
                                    self.assertEqual({grant['Action'][0] for grant in
                                                      map(json.loads, permission_statements(part))},
                                                     {'s3:CreateBucket'} if phase == 'provision' else {'ec2:DeleteKeyPair'})
                                self.assertLessEqual(len(json.dumps(part, separators=(',', ':'))), 6144)

    def test_legacy_organized_bundles_keep_the_original_policy_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'deployment'
            records = create_bundle(root)
            state = fixture()
            state.update(console_mode='existing', api_credentials={'accessKey': 'id', 'secretKey': 'key'})
            for key in ('cluster_role', 'console_role'):
                state[key]['AssumeRolePolicyDocument'] = {'Version': '2012-10-17', 'Statement': []}
            export(records, state)
            export_preparation(records, state, phased=False)
            export_aws_cli(records)
            write_deployment_files(records, resume=resume_command(records))
            verify_exported_policies(records)
            self.assertTrue((root / 'console-trust-policy.json').exists())
            self.assertFalse((root / 'iam').exists())

    def test_terraform_export_uses_reviewed_files_and_can_move(self):
        with tempfile.TemporaryDirectory(prefix='AutoMQ handoff ') as tmp:
            root = Path(tmp).resolve()
            names = ('review.json', 'cluster-request.json', 'deployment-preparation/preparation-plan.json')
            for name in names:
                (root / name).parent.mkdir(exist_ok=True)
                (root / name).write_text('{"test": "private-input"}')
            with use_language('zh-CN'):
                export_terraform(root)
            manifest = (root / 'terraform/main.tf.json').read_text()
            self.assertNotIn('private-input', manifest)
            for name in names:
                self.assertIn(f'${{path.module}}/../{name}', manifest)
                self.assertIn(sha256((root / name).read_bytes()).hexdigest(), manifest)
            self.assertIn('terraform -chdir=terraform apply', (root / 'terraform/README.md').read_text())
            runner = root / 'terraform/deploy.sh'
            subprocess.run(['bash', '-n', runner], check=True)
            self.assertIn('--lang zh-CN --deploy-from "$bundle"', runner.read_text())

    def test_index_lists_only_available_files_and_includes_use_and_location(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for name in ('console-role-policy.json', 'cluster-role-policy.json', 'kafka-connection.json'):
                (root / name).touch()
            signed = root / 'signed-create-2'
            signed.mkdir()
            (signed / 'create-response.json').touch()
            guide = write_deployment_files(root, resume='wizard --deploy-from bundle',
                                           cleanup='wizard --cleanup-from bundle --preview', signed=signed)
            text = guide.read_text()
            self.assertEqual(guide, root / 'deployment-files.md')
            self.assertIn(str(root / 'console-role-policy.json'), text)
            self.assertIn(str(signed / 'create-response.json'), text)
            self.assertIn('Use bootstrap.servers', text)
            self.assertIn('--cleanup-from bundle --preview', text)
            self.assertNotIn('CONSOLE-INSTALL', text)

    def test_terraform_waits_for_a_matching_kafka_readiness_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            request = {'name': 'demo'}
            (root / 'cluster-request.json').write_text(json.dumps(request))
            with patch('final_deployment.finish_reviewed_deployment', side_effect=[False, True, True]) as deploy, \
                    patch('final_deployment.accepted_creation', return_value=(None, {'instanceId': 'kf-1'})), \
                    patch('final_deployment.saved_kafka_connection', side_effect=[None, {'endpoints': ['example']}]) as ready:
                self.assertFalse(finish_deployment(None, root, start_local=True))
                self.assertFalse(finish_deployment(None, root, start_local=True))
                self.assertTrue(finish_deployment(None, root, start_local=True))
            deploy.assert_called_with(None, root, start_local=True)
            ready.assert_called_with(root, 'demo', 'kf-1')
