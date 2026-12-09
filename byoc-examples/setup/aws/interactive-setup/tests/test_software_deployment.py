import json
import os
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import yaml

from core import AWSReadError, ManualEntry, SetupError
from deployment_layout import create_bundle
from deployment_preparation import PreparationError, WORKLOAD_RECEIPT, prepare_workload_identity
from eks import verify_kubernetes_storage
from flows import AWSWizard
from setup import UI
from software_smoke import SCRIPT, verify_kafka_traffic
from software_deployment import (
    METADATA_CLASS_UID, METADATA_CLASS_YAML, PLAN, SoftwareExecution, chart_values, deploy_software,
    export_software, metadata_class_name, nlb_manifest, owned_metadata_class, owned_software_buckets,
    planned_bucket_records, read_plan, software_bucket_names, software_plan, software_role_name,
    workload_preparation, owned_workload_identity,
)


def software_fixture():
    name = 'software-test'
    account = '123456789012'
    region = 'us-east-1'
    return {
        'console_mode': 'software', 'deploy_type': 'K8S', 'configuration_mode': 'manual',
        'name': name, 'namespace': name, 'service_account': 'automq-sa',
        'home': {'region': region, 'softwareVersion': '5.5.15'},
        'software_instance': 'amq-aabbccddee', 'account': account, 'vpc': {'VpcId': 'vpc-abc'},
        'eks': {'name': 'test-eks', 'arn': f'arn:aws:eks:{region}:{account}:cluster/test-eks'},
        'cluster_binding': 'pod', 'software_role': f'arn:aws:iam::{account}:role/kafka-test',
        'data_bucket': 'dedicated-data-bucket', 'software_ops_bucket': 'dedicated-ops-bucket',
        'software_fs': 's3', 'software_metadata_class': 'gp3', 'software_access_mode': 'cluster',
        'software_protocol': 'PLAINTEXT', 'capacity_mode': 'managed',
        'nodegroup': {'nodegroupName': 'kafka-group'},
        'instance_type': 'm7g.xlarge', 'node_count': 6,
        'instance_spec': {'cpu': 4, 'memoryGiB': 16, 'bandwidthMiBps': 240},
        'subnets': [{'SubnetId': f'subnet-{zone}', 'AvailabilityZone': region + zone} for zone in 'abc'],
    }


class SoftwareDeploymentTests(unittest.TestCase):
    def test_smoke_waits_for_dns_and_tcp_before_creating_the_topic(self):
        with tempfile.TemporaryDirectory() as temp:
            bin_dir = Path(temp)
            programs = {
                'timeout': '''#!/bin/bash
shift
if [ "$1" = getent ]; then
  printf '%s\n' dns >> "$TRACE"
  [ "$(grep -c '^dns$' "$TRACE")" -ge 2 ]
elif [ "$1" = bash ]; then
  printf '%s\n' tcp >> "$TRACE"
  [ "$(grep -c '^tcp$' "$TRACE")" -ge 2 ]
else
  exec "$@"
fi
''',
                'sleep': '#!/bin/bash\nexit 0\n',
                'kafka-topics.sh': '#!/bin/bash\nprintf "%s\n" "$*" >> "$TRACE"\n'
                                   '[[ "${FAIL_TOPIC_DELETE:-}" != 1 || "$*" != *--delete* ]]\n',
                'kafka-console-producer.sh': '#!/bin/bash\ncat > "$PAYLOAD"\n',
                'kafka-console-consumer.sh': '#!/bin/bash\n'
                                             '[[ "$*" == *" --consumer-property enable.auto.commit=false "* ]] || exit 1\n'
                                             'cat "$PAYLOAD"\n',
            }
            for name, program in programs.items():
                path = bin_dir / name
                path.write_text(program)
                path.chmod(0o700)
            trace = bin_dir / 'trace'
            env = {**os.environ, 'PATH': f'{bin_dir}:/usr/bin:/bin',
                   'TRACE': str(trace), 'PAYLOAD': str(bin_dir / 'payload')}
            script = SCRIPT.replace('/opt/automq/kafka/bin', str(bin_dir)).replace('/wal', str(bin_dir / 'wal'))
            command = ['bash', '-c', script, 'smoke', 'kafka.example.test:9092', 'test-topic']

            result = subprocess.run([*command, '0'], capture_output=True, text=True, env=env, timeout=10)
            self.assertEqual(result.returncode, 1)
            self.assertIn('AUTOMQ_SMOKE_FAILED bootstrap-dns', result.stderr)
            self.assertEqual(trace.read_text(), 'dns\n')
            trace.unlink()

            subprocess.run([*command, '120'], capture_output=True, text=True, env=env, timeout=10, check=True)
            operations = trace.read_text().splitlines()
            self.assertEqual(operations[:5], ['dns', 'dns', 'tcp', 'dns', 'tcp'])
            self.assertIn('--create --topic test-topic', operations[5])
            self.assertIn('--delete --topic test-topic', operations[6])

            result = subprocess.run([*command, '120'], capture_output=True, text=True,
                                    env={**env, 'FAIL_TOPIC_DELETE': '1'}, timeout=10)
            self.assertEqual(result.returncode, 1)
            self.assertIn('AUTOMQ_SMOKE_CLEANUP_FAILED topic', result.stderr)

    def test_smoke_reads_failure_before_removing_job_with_uid(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            state = software_fixture()
            export_software(directory, state)
            execution = Mock(plan=read_plan(directory), chart_dir=directory / 'helm',
                             namespace=state['namespace'], kube=['kubectl'])
            execution.get.return_value = {'status': {'conditions': [{'type': 'Failed', 'status': 'True'}]}}
            with patch('software_smoke.run', return_value='AUTOMQ_SMOKE_FAILED bootstrap-dns\n') as logs, \
                 patch('cleanup.run_command', side_effect=[{'metadata': {'uid': 'created-uid'}}, {}, None]) as commands:
                with self.assertRaisesRegex(SetupError, 'could not resolve Kafka address') as caught:
                    verify_kafka_traffic(execution, 'kafka.example.test:9092')
            self.assertEqual(caught.exception.diagnostic_code, 'bootstrap-dns')
            self.assertIn('logs', logs.call_args.args[0])
            deletion = commands.call_args_list[1]
            self.assertIn('delete', deletion.args[0])
            self.assertEqual(json.loads(deletion.kwargs['input_text'])['preconditions'], {'uid': 'created-uid'})
            self.assertEqual(json.loads(deletion.kwargs['input_text'])['propagationPolicy'], 'Foreground')
            self.assertIn('get', commands.call_args_list[2].args[0])

    def test_verification_job_waits_for_cleanup_after_completion_or_interrupt(self):
        from eks import temporary_kafka_job

        manifest = {'metadata': {'name': 'verification-test'}}
        job = {'metadata': {'uid': 'created-uid'}}
        for error in (None, KeyboardInterrupt):
            with self.subTest(error=error), patch('eks.time.sleep'), \
                 patch('cleanup.run_command', side_effect=[job, {}, job, None]) as kube:
                def verify():
                    with temporary_kafka_job(['kubectl'], 'software-test', manifest, env={}) as resource:
                        self.assertEqual(resource, 'job/verification-test')
                        if error:
                            raise error()

                if error:
                    with self.assertRaises(error):
                        verify()
                else:
                    verify()
                self.assertEqual(kube.call_count, 4)
                self.assertIn('delete', kube.call_args_list[1].args[0])

    def test_installed_release_shows_verification_error_before_returning(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / 'existing deployment'
            directory.mkdir()
            state = software_fixture()
            export_software(directory, state)
            messages = []
            ui = Mock(show=messages.append)
            ui.choose.return_value = ('verify', '')
            ui.confirm_dialog.return_value = True
            error = SetupError('Could not verify Kafka DNS', recovery=('kubectl logs example',))
            with patch('software_deployment.SoftwareExecution') as execution, \
                 patch('software_smoke.verify_kafka_traffic', side_effect=error):
                deployed = execution.return_value
                deployed.release_status.return_value = 'deployed'
                self.assertEqual(deploy_software(ui, directory), 1)
                deployed.preflight.assert_not_called()
                deployed.fetch_chart.assert_not_called()
                deployed.install.assert_not_called()
                deployed.prepare_identity.assert_not_called()
                deployed.prepare_buckets.assert_not_called()
                deployed.prepare_metadata_class.assert_not_called()
                deployed.bootstrap.assert_called_once_with(create_access=False)
            args, kwargs = ui.show_error.call_args
            self.assertEqual(args[0], 'Kafka installed. Traffic verification failed')
            self.assertEqual(args[1].message, error.message)
            self.assertFalse(kwargs['expand'])
            self.assertIn('continue with the installed release', kwargs['recovery'][0])
            self.assertIn('kubectl logs example', kwargs['recovery'])
            self.assertEqual(shlex.split(messages[-1])[-2:], ['--deploy-from', str(directory.resolve())])
            self.assertFalse((directory / 'software-result.json').exists())

    def test_verification_reuses_an_installed_release_and_records_success(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            export_software(directory, software_fixture())
            messages = []
            ui = Mock(show=messages.append)
            ui.choose.return_value = ('verify', '')
            ui.confirm_dialog.return_value = True
            with patch('software_deployment.SoftwareExecution') as execution, \
                 patch('software_smoke.verify_kafka_traffic') as verify:
                deployed = execution.return_value
                deployed.release_status.return_value = 'deployed'
                deployed.bootstrap.return_value = 'kafka.example.test:9092'
                self.assertEqual(deploy_software(ui, directory), 0)
                self.assertEqual(ui.choose.call_args.kwargs['current'],
                                 ('verify', 'Retry verification for installed Kafka (recommended)'))
                self.assertNotIn('install', [key for key, _ in ui.choose.call_args.args[1]()])
                verify.assert_called_once_with(deployed, 'kafka.example.test:9092')
                deployed.install.assert_not_called()
                ui.result_heading.assert_called_once_with('Kafka message test passed')
                self.assertIn('security.protocol=PLAINTEXT', messages)
            result = json.loads((directory / 'software-result.json').read_text())
            self.assertEqual(result['bootstrapServers'], 'kafka.example.test:9092')
            self.assertTrue(result['verifiedFromEks'])

    def test_resume_recommends_access_setup_when_the_installed_release_has_no_service(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            state = software_fixture()
            state.update(software_access_mode='nlb', lb_subnets=state['subnets'],
                         software_client_cidrs=['10.0.0.0/16'])
            export_software(directory, state)
            ui = Mock(show=lambda _: None)
            ui.choose.return_value = ('complete_access', '')
            ui.confirm_dialog.return_value = True
            with patch('software_deployment.SoftwareExecution') as execution, \
                 patch('software_smoke.verify_kafka_traffic') as verify:
                deployed = execution.return_value
                deployed.release_status.return_value = 'deployed'
                deployed.get.return_value = None
                deployed.bootstrap.return_value = 'kafka.example.test:9092'
                self.assertEqual(deploy_software(ui, directory), 0)
                self.assertEqual(ui.choose.call_args.kwargs['current'][0], 'complete_access')
                self.assertIn('Network Load Balancer', ui.confirm_dialog.call_args.args[1])
                deployed.preflight.assert_not_called()
                deployed.install.assert_not_called()
                deployed.prepare_identity.assert_not_called()
                deployed.bootstrap.assert_called_once_with(create_access=True)
                verify.assert_called_once_with(deployed, 'kafka.example.test:9092')
                self.assertIn('internal load balancer', ui.explain.call_args_list[-2].args[0])

    def test_resume_displays_a_successful_check_and_only_retests_on_request(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            export_software(directory, software_fixture())
            result = directory / 'software-result.json'
            endpoint = 'kafka.example.test:9092'
            result.write_text(json.dumps({'instance': read_plan(directory)['instance'],
                                         'bootstrapServers': endpoint, 'verifiedFromEks': True}))
            messages = []
            ui = Mock(show=messages.append)
            ui.choose.return_value = ('done', '')
            with patch('software_deployment.SoftwareExecution') as execution, \
                 patch('software_smoke.verify_kafka_traffic', side_effect=SetupError('Verification failed')):
                deployed = execution.return_value
                deployed.release_status.return_value = 'deployed'
                deployed.bootstrap.return_value = endpoint
                self.assertEqual(deploy_software(ui, directory), 0)
                self.assertEqual(ui.choose.call_args.kwargs['current'][0], 'done')
                ui.result_heading.assert_called_once_with('Previous Kafka message test passed')
                self.assertIn('bootstrap.servers=' + endpoint, messages)
                self.assertIn('kafka-broker-api-versions.sh --bootstrap-server ' + endpoint, messages)
                ui.confirm_dialog.assert_not_called()
                deployed.bootstrap.assert_not_called()
                ui.choose.return_value = ('verify', '')
                ui.confirm_dialog.return_value = True
                self.assertEqual(deploy_software(ui, directory), 1)
                self.assertFalse(json.loads(result.read_text())['verifiedFromEks'])
                ui.choose.return_value = ('export', '')
                self.assertEqual(deploy_software(ui, directory), 0)
                self.assertEqual(ui.choose.call_args.kwargs['current'][0], 'verify')

    def test_resume_with_unknown_status_only_offers_checks_and_exit(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            export_software(directory, software_fixture())
            messages = []
            ui = Mock(show=messages.append)

            def choose(title, fetch, label, identity, *, current, refresh):
                self.assertEqual(title, 'Continue the saved Kafka deployment')
                self.assertEqual(current[0], 'check')
                self.assertEqual([key for key, _ in fetch()], ['check', 'commands', 'export'])
                self.assertFalse(any('--deploy-from' in message for message in messages))
                return ('export', '') if any('helm --kubeconfig' in message for message in messages) else ('commands', '')

            ui.choose.side_effect = choose
            with patch('software_deployment.SoftwareExecution', side_effect=PreparationError('Access denied')):
                self.assertEqual(deploy_software(ui, directory), 0)
            ui.confirm_dialog.assert_not_called()
            self.assertTrue(any('helm --kubeconfig' in message and 'status software-test' in message
                                for message in messages))
            self.assertEqual(shlex.split(messages[-1])[-2:], ['--deploy-from', str(directory.resolve())])

    def test_resume_rechecks_release_before_starting_the_confirmed_install(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            export_software(directory, software_fixture())
            ui = Mock(show=lambda _: None)
            ui.choose.return_value = ('install', '')
            ui.confirm_dialog.return_value = True
            with patch('software_deployment.SoftwareExecution') as execution:
                deployed = execution.return_value
                deployed.release_status.side_effect = [None, 'deployed']
                self.assertEqual(deploy_software(ui, directory), 1)
                self.assertEqual(ui.choose.call_args.kwargs['current'][0], 'install')
                deployed.preflight.assert_not_called()
                deployed.install.assert_not_called()
                deployed.bootstrap.assert_not_called()

    def test_verification_stops_when_the_nlb_service_is_missing(self):
        execution = SoftwareExecution.__new__(SoftwareExecution)
        state = software_fixture()
        state.update(software_access_mode='nlb', lb_subnets=state['subnets'],
                     software_client_cidrs=['10.0.0.0/16'])
        execution.plan = software_plan(state)
        execution.namespace = state['namespace']
        execution.get = Mock(return_value=None)
        with patch('software_deployment.run') as run:
            with self.assertRaisesRegex(SetupError, 'Kafka access Service .* is missing') as caught:
                execution.bootstrap(create_access=False)
            run.assert_not_called()
        self.assertEqual(caught.exception.diagnostic_code, 'access-service-missing')

    def test_dedicated_iam_role_and_association_are_idempotent_and_recorded(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state = software_fixture()
            name = software_role_name(state['software_instance'])
            state.update(software_identity_reviewed=True, software_create_role=True,
                         software_role=f'arn:aws:iam::{state["account"]}:role/{name}')
            export_software(root, state)
            plan = read_plan(root)
            iam = root / 'iam'
            preparation = workload_preparation(iam, plan)
            role, = preparation['roles']
            store = {}
            changes = []

            def aws(_region, service, operation, *args, **kwargs):
                if service == 'sts':
                    return {'Account': plan['account']}
                if operation == 'describe-cluster':
                    return {'cluster': {**plan['cluster'], 'status': 'ACTIVE'}}
                if operation == 'get-role':
                    return {'Role': store['role']} if 'role' in store else None
                if operation == 'create-role':
                    changes.append(operation)
                    store['role'] = {'RoleId': 'ROLE123', 'Arn': role['arn'], 'Tags': role['tags'],
                                     'AssumeRolePolicyDocument': role['trust']}
                    return {}
                if operation == 'wait':
                    return {}
                if operation == 'get-role-policy':
                    return {'PolicyDocument': store['permissions']} if 'permissions' in store else None
                if operation == 'put-role-policy':
                    changes.append(operation)
                    store['permissions'] = json.loads(args[args.index('--policy-document') + 1])
                    return {}
                if operation == 'list-pod-identity-associations':
                    return {'associations': [store['binding']] if 'binding' in store else []}
                if operation == 'describe-pod-identity-association':
                    return {'association': store['binding']}
                if operation == 'create-pod-identity-association':
                    changes.append(operation)
                    store['binding'] = {
                        'clusterName': plan['cluster']['name'], 'namespace': plan['namespace'],
                        'serviceAccount': plan['serviceAccount'], 'roleArn': role['arn'],
                        'associationId': 'a-tested', 'tags': {'automq-deployment': plan['instance']},
                    }
                    return {'association': store['binding']}
                if operation == 'list-role-policies':
                    return {'PolicyNames': ['automq-kafka-buckets']}
                if operation == 'list-attached-role-policies':
                    return {'AttachedPolicies': []}
                if operation == 'list-instance-profiles-for-role':
                    return {'InstanceProfiles': []}
                self.fail((service, operation, args))

            with patch('deployment_preparation.aws', side_effect=aws):
                prepare_workload_identity(preparation, iam)
                first = json.loads((iam / WORKLOAD_RECEIPT).read_text())
                prepare_workload_identity(preparation, iam)
                self.assertEqual(json.loads((iam / WORKLOAD_RECEIPT).read_text()), first)
                self.assertEqual(owned_workload_identity(iam, plan), ('a-tested', 'ROLE123', True))
                store['binding']['roleArn'] += '-different'
                with self.assertRaisesRegex(PreparationError, 'conflicting EKS Pod Identity'):
                    prepare_workload_identity(preparation, iam)
            self.assertEqual(changes, ['create-role', 'put-role-policy', 'create-pod-identity-association'])
            self.assertEqual(store['permissions'], role['policies'][0]['document'])
            subprocess.run(['bash', '-n', str(iam / 'prepare-kafka-identity.sh')], check=True)
            permissions = json.loads((iam / 'kafka-identity-execution-policy.json').read_text())['Statement']
            passing, = [statement for statement in permissions if statement['Action'] == 'iam:PassRole']
            self.assertEqual(passing['Resource'], role['arn'])
            self.assertEqual(passing['Condition'], {'StringEquals': {'iam:PassedToService': 'pods.eks.amazonaws.com'}})

    def test_existing_iam_role_requires_no_write_and_conflict_stops(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state = software_fixture()
            state.update(software_identity_reviewed=True, software_create_role=False, cluster_binding='irsa')
            state['eks']['identity'] = {'oidc': {'issuer': 'https://oidc.eks.us-east-1.amazonaws.com/id/TEST'}}
            export_software(root, state)
            plan = read_plan(root)
            iam = root / 'iam'
            preparation = workload_preparation(iam, plan)
            with patch('deployment_preparation.aws', side_effect=[
                {'Account': plan['account']},
                {'cluster': {**plan['cluster'], 'status': 'ACTIVE', **state['eks']}},
                {'Role': {'Arn': plan['role']}},
            ]) as aws:
                prepare_workload_identity(preparation, iam)
            self.assertEqual([call.args[2] for call in aws.call_args_list],
                             ['get-caller-identity', 'describe-cluster', 'get-role'])
            self.assertIsNone(owned_workload_identity(iam, plan))
            (iam / 'cluster-permissions.json').write_text('{}')
            with self.assertRaisesRegex(PreparationError, 'differs from the preparation plan'):
                workload_preparation(iam, plan)

    def test_direct_route_uses_shared_kafka_steps_and_skips_console(self):
        with tempfile.TemporaryDirectory() as temp:
            wizard = AWSWizard(Path(temp) / 'deployment')
            wizard.enable_configuration_modes()
            wizard.state.update(software_fixture())
            for node in ('software_target', 'software_wal', 'network', 'eks_target', 'eks_capacity',
                         'eks_prerequisites', 'eks_schedule', 'software_review'):
                self.assertTrue(wizard.enabled_step(node), node)
            for node in ('home', 'deployment', 'wal', 'lb_subnets', 'console_eks', 'console_storage',
                         'cluster_binding', 'console_binding', 'console_identity', 'review'):
                self.assertFalse(wizard.enabled_step(node), node)
            self.assertLess(wizard.nodes.index('layout'), wizard.nodes.index('software_wal'))
            self.assertLess(wizard.nodes.index('software_wal'), wizard.nodes.index('eks_capacity'))
            self.assertTrue(wizard.enabled_step('software_metadata_storage'))
            self.assertEqual(wizard.nodes.index('software_metadata_storage'), wizard.nodes.index('software_storage') + 1)
            from eks import eks_components, eks_component_options

            self.assertFalse(eks_components('S3WAL', **eks_component_options(wizard.state)).needs_load_balancer)

    def efs_nodepool_evidence(self, wizard, group_id):
        wizard.state.update(capacity_mode='karpenter', karpenter_nodepool='kafka-test')
        wizard.state['automq-eks_evidence'] = {
            'clusterArn': wizard.state['eks']['arn'],
            'nodepools': {'items': [{'metadata': {'name': 'kafka-test'},
                                    'spec': {'template': {'spec': {'nodeClassRef': {'name': 'kafka-class'}}}}}]},
            'nodeclasses': {'items': [{'metadata': {'name': 'kafka-class'},
                                       'status': {'securityGroups': [{'id': group_id}]}}]},
        }

    def test_new_efs_wal_recommends_only_the_security_group_of_the_selected_nodepool(self):
        vpc = 'vpc-abc'
        selected = 'sg-00000000000000001'
        with tempfile.TemporaryDirectory() as temp:
            answers = iter(['efs', 'create', 'auto', ''])
            messages = []
            ui = UI(read=lambda _: next(answers), show=messages.append)
            wizard = AWSWizard(Path(temp) / 'deployment', ui)
            wizard.state.update(software_fixture(), configuration_mode='automatic', az_count=3, peak=15)
            wizard.aws = Mock(region='us-east-1')
            wizard.aws.read.return_value = {'SecurityGroups': [
                {'GroupName': 'kafka-nodes', 'GroupId': selected, 'VpcId': vpc},
            ]}

            wizard.software_wal()
            wizard.aws.read.assert_not_called()
            self.assertNotIn('securityGroup', wizard.state['software_efs'])
            self.efs_nodepool_evidence(wizard, selected)
            wizard.complete_software_efs_source_group()

            self.assertEqual(wizard.state['software_efs']['securityGroup'], selected)
            wizard.aws.read.assert_called_once_with('ec2', 'describe-security-groups', '--group-ids', selected)
            output = '\n'.join(messages)
            self.assertIn(f'kafka-nodes | {selected} (recommended)', output)

    def test_managed_efs_groups_include_only_groups_shared_across_selected_kafka_zones(self):
        from test_console_node_network import COMMON, FIRST, ONLY_FIRST, SECOND, instance, node

        vpc = 'vpc-abc'
        selected_subnets = software_fixture()['subnets'][:2]
        zones = [subnet['AvailabilityZone'] for subnet in selected_subnets]
        with tempfile.TemporaryDirectory() as temp:
            wizard = AWSWizard(Path(temp) / 'deployment')
            wizard.state.update(software_fixture(), subnets=selected_subnets)
            nodes = [node(FIRST, zones[0]), node(SECOND, zones[1])]
            for row in nodes:
                row['metadata']['labels'].update({'eks.amazonaws.com/nodegroup': 'kafka-group',
                                                  'node.kubernetes.io/instance-type': 'm7g.xlarge'})
            wizard.state['automq-eks_evidence'] = {'clusterArn': wizard.state['eks']['arn'],
                                                  'nodes': {'items': nodes}}
            instances = [instance(FIRST, zones[0], [COMMON, ONLY_FIRST]), instance(SECOND, zones[1], [COMMON])]
            for row in instances:
                row['VpcId'] = vpc
            wizard.aws = Mock(region='us-east-1')
            wizard.aws.read.side_effect = [
                {'Reservations': [{'Instances': instances}]},
                {'SecurityGroups': [{'GroupName': 'common', 'GroupId': COMMON, 'VpcId': vpc}]},
            ]

            self.assertEqual(wizard.verified_software_efs_source_groups(vpc)[0]['GroupId'], COMMON)
            wizard.aws.read.assert_any_call('ec2', 'describe-security-groups', '--group-ids', COMMON)

    def test_new_efs_wal_allows_manual_security_group_without_discovery_access(self):
        selected = 'sg-00000000000000001'
        for mode in ('manual', 'automatic'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temp:
                choices = ['efs', 'create']
                if mode == 'automatic':
                    choices += ['auto', 'm']
                answers = iter([*choices, selected, 'verified'])
                ui = UI(read=lambda _: next(answers), show=lambda _: None)
                wizard = AWSWizard(Path(temp) / 'deployment', ui)
                wizard.state.update(software_fixture(), configuration_mode=mode, az_count=3, peak=15)
                wizard.aws = Mock(region='us-east-1')
                wizard.aws.read.side_effect = AWSReadError('ec2', 'describe-security-groups', 'UnauthorizedOperation')

                wizard.software_wal()
                self.efs_nodepool_evidence(wizard, selected)
                wizard.complete_software_efs_source_group()

                self.assertEqual(wizard.state['software_efs']['securityGroup'], selected)
                self.assertEqual(wizard.aws.read.call_count, 0 if mode == 'manual' else 1)
                self.assertIn('Kafka node security group for EFS', wizard.state['manual_confirmations'])

    def test_exports_reviewed_software_bundle_without_cmp_request(self):
        state = software_fixture()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'deployment'
            directory = create_bundle(root)
            export_software(directory, state)
            plan = read_plan(directory)
            values_path = root / 'helm' / 'values.json'
            values = json.loads(values_path.read_text())
            self.assertEqual(plan['release'], state['name'])
            self.assertFalse((root / 'state' / 'cluster' / 'cluster-request.json').exists())
            self.assertIn('automq-software', values['global']['image']['repository'])
            self.assertIn('s3.wal.path=0@s3://dedicated-data-bucket', values['global']['config'])
            self.assertFalse(values['controller']['persistence']['wal']['enabled'])
            self.assertEqual(values['broker']['replicas'], 3)
            scheduling_text = (root / 'kafka-scheduling.yaml').read_text()
            scheduling = yaml.safe_load(scheduling_text)
            term, = scheduling['affinity']['nodeAffinity']['requiredDuringSchedulingIgnoredDuringExecution']['nodeSelectorTerms']
            self.assertEqual(term['matchExpressions'], [dict(row, operator='In') for row in values['global']['nodeAffinities']])
            self.assertEqual(scheduling['tolerations'], values['global']['tolerations'])
            reported_globals = yaml.safe_load('\n'.join(line[2:] for line in scheduling_text.splitlines()
                                                       if line.startswith('# ')))['global']
            self.assertEqual(reported_globals, {key: values['global'][key] for key in (
                'zoneSpreadConstraints', 'topologySpreadWhenUnsatisfiable',
            )})
            self.assertTrue(reported_globals['zoneSpreadConstraints'])
            rbac = (root / 'EKS-RBAC.md').read_text()
            self.assertNotIn('AmazonEKSClusterAdminPolicy', rbac)
            self.assertIn('| Cluster scope | `storageclasses.storage.k8s.io` | `get`', rbac)
            self.assertIn('| Namespace `software-test` | `jobs.batch` | `get, create, delete`', rbac)
            guide = (root / 'README.md').read_text()
            self.assertIn('(kafka-scheduling.yaml)', guide)
            self.assertFalse((root / 'service-account.yaml').exists())
            self.assertIn('Helm creates the service account during installation.', guide)
            self.assertIn('aws eks create-pod-identity-association ', guide)
            self.assertIn('--cluster-name test-eks --namespace software-test --service-account automq-sa', guide)
            (directory / PLAN).write_text(json.dumps({**plan, 'placement': None}))
            with self.assertRaisesRegex(SetupError, 'invalid placement field'):
                read_plan(directory)
            (directory / PLAN).write_text(json.dumps(plan))
            values_path.write_text('{}')
            with self.assertRaises(SetupError):
                read_plan(directory)
            values_path.unlink()
            with self.assertRaisesRegex(SetupError, 'Restore the file and retry'):
                read_plan(directory)

    def test_denied_bucket_check_can_continue_with_scoped_manual_commands(self):
        with tempfile.TemporaryDirectory() as temp:
            answers = iter(['1', '', '', 'later', 'gp3', 'later'])
            wizard = AWSWizard(Path(temp) / 'deployment', UI(read=lambda _: next(answers), show=lambda _: None))
            wizard.state.update(software_fixture(), configuration_mode='automatic', manual_groups=['eks'])
            wizard.option = Mock(return_value='existing')
            wizard.aws = Mock()
            wizard.aws.read.side_effect = [
                {'Buckets': [{'Name': 'dedicated-data-bucket'}]},
                AWSReadError('s3api', 'get-bucket-location', 'AccessDenied'),
            ]
            wizard.ui.retry_after_error = Mock(side_effect=ManualEntry)
            wizard.ui.confirm = Mock()

            wizard.software_storage()
            wizard.software_metadata_storage()
            export_software(wizard.directory, wizard.state)

            wizard.ui.retry_after_error.assert_called_once()
            wizard.ui.confirm.assert_not_called()
            self.assertTrue(all(check['pending'] for check in wizard.state['manual_confirmations'].values()))
            self.assertIn('buckets', wizard.state['manual_groups'])
            checks = wizard.state['manual_confirmations']['Kafka S3 buckets']['commands']
            self.assertEqual(len(checks), 2)
            self.assertIn('--expected-bucket-owner 123456789012', checks[0].command)
            self.assertIn(checks[1].command, (wizard.directory / 'manual-verification/README.md').read_text())
            storage_check, = wizard.state['manual_confirmations']['Kafka Kubernetes storage']['commands']
            self.assertIn('--context ' + wizard.state['eks']['arn'], storage_check.command)
            self.assertIn('get storageclass gp3', storage_check.command)
            self.assertIn('WaitForFirstConsumer', storage_check.expected)

    def test_bucket_inventory_excludes_the_data_bucket_and_known_wrong_region(self):
        with tempfile.TemporaryDirectory() as temp:
            wizard = AWSWizard(Path(temp) / 'deployment', UI(show=lambda _: None))
            wizard.state.update(software_fixture(), configuration_mode='automatic')
            wizard.aws = Mock()
            wizard.aws.read.side_effect = [
                {'Buckets': [{'Name': 'dedicated-data-bucket'}, {'Name': 'other-region', 'BucketRegion': 'us-east-2'},
                             {'Name': 'dedicated-ops-bucket', 'BucketRegion': 'us-east-1'}]},
                {'LocationConstraint': None},
            ]

            def choose(title, fetch, *_args, **_options):
                row, = fetch()
                self.assertEqual(row['Name'], 'dedicated-ops-bucket')
                return row

            wizard.ui.choose = choose
            wizard.select_software_bucket('software_ops_bucket', 'Operations bucket', 'us-east-1',
                                          '123456789012', ('dedicated-data-bucket',))
            wizard.aws.read.assert_called_with('s3api', 'get-bucket-location', '--bucket', 'dedicated-ops-bucket',
                                               '--expected-bucket-owner', '123456789012')

    def test_bad_manual_bucket_name_keeps_the_user_at_the_bucket_field(self):
        with tempfile.TemporaryDirectory() as temp:
            answers = iter(['', 's3://dedicated-data-bucket', 'dedicated-data-bucket',
                            'dedicated-data-bucket', 'dedicated-ops-bucket', 'later'])
            messages = []
            wizard = AWSWizard(Path(temp) / 'deployment', UI(read=lambda _: next(answers), show=messages.append))
            wizard.state.update(software_fixture())
            wizard.state.pop('data_bucket')
            wizard.state.pop('software_ops_bucket')
            wizard.option = Mock(return_value='manual')
            wizard.ui.confirm = Mock()
            wizard.aws = Mock()

            wizard.software_storage()

            wizard.aws.read.assert_not_called()
            transcript = '\n'.join(messages)
            self.assertIn('The S3 bucket name is required.', transcript)
            self.assertIn('Paste only the bucket name', transcript)
            self.assertIn('The operations bucket is the same as the data bucket.', transcript)
            self.assertIn('Amazon S3', transcript)
            self.assertEqual(wizard.state['software_ops_bucket'], 'dedicated-ops-bucket')

    def test_new_bucket_plan_exports_commands_and_tracks_only_created_buckets(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / 'deployment'
            directory = create_bundle(root)
            wizard = AWSWizard(directory, UI(read=lambda _: 'gp3', show=lambda _: None), resume=True)
            wizard.state.update(software_fixture())
            wizard.option = Mock(return_value='create')
            wizard.ui.confirm = Mock()
            wizard.aws = Mock()
            wizard.software_storage()
            wizard.aws.read.assert_not_called()
            export_software(directory, wizard.state)
            plan = read_plan(directory)
            self.assertEqual((plan['dataBucket'], plan['opsBucket']), software_bucket_names(plan['instance']))
            commands = root / 'aws-cli'
            subprocess.run(['bash', '-n', str(commands / 'prepare-kafka-buckets.sh')], check=True)
            self.assertIn('bash aws-cli/prepare-kafka-buckets.sh', (root / 'README.md').read_text())
            execution = SoftwareExecution.__new__(SoftwareExecution)
            execution.plan, execution.root, execution.env = plan, root, {}

            with patch('cleanup_storage.inspect_bucket', side_effect=lambda _aws, name, *_: name) as inspect:
                self.assertEqual(owned_software_buckets(Mock(), root, plan), [])
                inspect.assert_not_called()
                records = dict(planned_bucket_records(plan))

                def run_bucket(command, **_options):
                    path = Path(command[-1])
                    purpose = path.stem.removeprefix('prepare-')
                    self.assertIn(f'--bucket {records[purpose]["bucket"]}', path.read_text())
                    self.assertIn('put-public-access-block', path.read_text())
                    for status in ('creation', 'ready'):
                        (commands / f'{purpose}-{status}.json').write_text(json.dumps(records[purpose]))

                with patch('software_deployment.run', side_effect=run_bucket) as run:
                    execution.prepare_buckets()
                    execution.prepare_buckets()
                    self.assertEqual(run.call_count, 2)
                self.assertEqual(owned_software_buckets(Mock(), root, plan),
                                 [plan['dataBucket'], plan['opsBucket']])
                self.assertEqual(owned_software_buckets(Mock(), root, {**plan, 'createBuckets': False}), [])
                self.assertEqual(inspect.call_args.args[-1]['automq-purpose'], 'ops-bucket')

    def test_deploy_requires_confirmation_for_the_reviewed_target(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = create_bundle(Path(temp) / 'deployment')
            export_software(directory, software_fixture())
            ui = UI(show=lambda _: None)
            ui.choose = Mock(return_value=('install', 'Deploy'))
            ui.confirm_dialog = Mock(return_value=False)
            with patch('software_deployment.SoftwareExecution') as execution:
                self.assertEqual(deploy_software(ui, directory, offer_export=True), 0)
            execution.assert_not_called()
            message = ui.confirm_dialog.call_args.args[1]
            self.assertIn('Helm release software-test in namespace software-test of EKS cluster test-eks', message)
            self.assertIn('Kubernetes Job', message)

    def test_fresh_software_handoff_shows_saved_guide_and_original_resume(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / 'deployment'
            directory = create_bundle(root)
            export_software(directory, software_fixture())
            messages = []
            ui = UI(show=messages.append)
            ui.choose = Mock(return_value=('export', ''))
            with patch('software_deployment.SoftwareExecution') as execution:
                self.assertEqual(deploy_software(ui, directory, offer_export=True), 0)
            execution.assert_not_called()
            self.assertIn('Manual deployment handoff', messages)
            self.assertIn('Deployment and verification are not confirmed by this handoff.', messages)
            self.assertIn(f'Deployment file guide: {root / "README.md"}', messages)
            self.assertTrue((root / "README.md").is_file())
            from final_deployment import resume_command
            self.assertIn(resume_command(directory), messages)

    def test_existing_handoff_reports_guide_status_without_changing_resume(self):
        for offer_export in (False, True):
            for contents in (None, '', 'Guide'):
                with self.subTest(offer_export=offer_export, contents=contents), tempfile.TemporaryDirectory() as temp:
                    root = Path(temp).resolve() / 'deployment'
                    directory = create_bundle(root)
                    export_software(directory, software_fixture())
                    guide = root / 'README.md'
                    if contents is None:
                        guide.unlink()
                    else:
                        guide.write_text(contents)
                    messages = []
                    ui = UI(show=messages.append)
                    ui.choose = Mock(return_value=('export', ''))
                    with patch('software_deployment.select_software_resume_action', return_value='export'), \
                         patch('software_deployment.SoftwareExecution') as execution:
                        self.assertEqual(deploy_software(ui, directory, offer_export=offer_export), 0)
                    execution.assert_not_called()
                    status = ('Deployment file guide was not found' if contents is None else
                              'Deployment file guide is empty' if not contents else 'Deployment file guide')
                    self.assertIn(f'{status}: {guide}', messages)
                    if not contents:
                        self.assertNotIn(f'Deployment file guide: {guide}', messages)
                    self.assertEqual('Deployment paused. Check the saved state before continuing.' in messages,
                                     not offer_export)
                    from final_deployment import resume_command
                    self.assertIn(resume_command(directory), messages)
                    self.assertNotIn('Deployment passed its required checks.', messages)

    def test_cli_resumes_direct_deployment_without_cloud_access_when_keeping_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / 'deployment'
            export_software(create_bundle(root), software_fixture())
            command = [sys.executable, str(Path(__file__).resolve().parents[1] / 'setup.py'),
                       '--ui', 'plain', '--deploy-from', str(root)]
            result = subprocess.run(command, input='export\n', text=True, capture_output=True, timeout=10,
                                    env={**os.environ, 'PATH': ''})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('Deployment files saved to ' + str(root.resolve()), result.stdout)
            self.assertFalse((root / 'state' / 'records' / 'software-result.json').exists())

    def test_denied_existing_efs_lookup_provides_reviewable_checks(self):
        with tempfile.TemporaryDirectory() as temp:
            wizard = AWSWizard(Path(temp) / 'deployment', UI(show=lambda _: None))
            wizard.enable_configuration_modes()
            wizard.state.update(software_fixture(), az_count=3, peak=5, configuration_mode='automatic')
            wizard.option = Mock(side_effect=['efs', 'existing', 'list'])
            wizard.ui.prompt = Mock(side_effect=['fs-0123456789abcdef0', 'fsap-0123456789abcdef0'])
            wizard.aws = Mock()
            wizard.aws.read.side_effect = AWSReadError('efs', 'describe-file-systems', 'AccessDenied')
            wizard.ui.retry_after_error = Mock(side_effect=ManualEntry)
            wizard.ui.choose = Mock(return_value=('later', 'Defer verification'))

            wizard.software_wal()

            record = wizard.state['manual_confirmations']['Existing EFS for Kafka']
            self.assertTrue(record['pending'])
            checks = record['commands']
            self.assertEqual(len(checks), 3)
            self.assertIn('--file-system-id fs-0123456789abcdef0', checks[0].command)
            self.assertIn('POSIX UID and GID 1000', checks[1].expected)
            self.assertIn('us-east-1a, us-east-1b, us-east-1c', checks[2].expected)

    def test_missing_kubernetes_storage_class_is_a_configuration_error(self):
        get = Mock(return_value=None)
        with self.assertRaisesRegex(SetupError, 'StorageClass gp3 does not exist'):
            verify_kubernetes_storage(get, 'gp3', 3, 's3')
        get.assert_called_once_with('storageclass', 'gp3', namespaced=False, optional=True)

    def test_metadata_storage_recommends_a_verified_class_without_assuming_its_name(self):
        with tempfile.TemporaryDirectory() as temp:
            messages = []
            wizard = AWSWizard(Path(temp) / 'deployment', UI(read=lambda _: '', show=messages.append))
            wizard.state.update(software_fixture(), configuration_mode='automatic')
            supported = {'metadata': {'name': 'kafka-gp3'}, 'provisioner': 'ebs.csi.aws.com',
                         'parameters': {'type': 'gp3'}, 'volumeBindingMode': 'WaitForFirstConsumer'}
            wrong_mode = {**supported, 'metadata': {'name': 'gp3'}, 'volumeBindingMode': 'Immediate'}
            other_driver = {**supported, 'metadata': {'name': 'shared-efs'}, 'provisioner': 'efs.csi.aws.com'}
            with patch('deployment_preparation.verify_eks_api', return_value={}), patch(
                'eks.get_kubernetes', side_effect=[{'items': [wrong_mode, other_driver, supported]}, supported]
            ) as get:
                wizard.verify_software_storage()
            self.assertEqual(wizard.state['software_metadata_class'], 'kafka-gp3')
            self.assertIn('Use kafka-gp3 (recommended)', '\n'.join(messages))
            self.assertNotIn('Use gp3 (recommended)', '\n'.join(messages))
            self.assertNotIn('Use shared-efs', '\n'.join(messages))
            self.assertEqual(get.call_args.args[-2:], ('storageclass', 'kafka-gp3'))

    def test_storage_class_list_denial_uses_named_read_access(self):
        with tempfile.TemporaryDirectory() as temp:
            wizard = AWSWizard(Path(temp) / 'deployment', UI(read=lambda _: '', show=lambda _: None))
            wizard.state.update(software_fixture(), configuration_mode='automatic')
            verified = {'metadata': {'name': 'gp3'}, 'provisioner': 'ebs.csi.aws.com',
                        'parameters': {'type': 'gp3'}, 'volumeBindingMode': 'WaitForFirstConsumer'}
            with patch('deployment_preparation.verify_eks_api', return_value={}), patch(
                'eks.get_kubernetes', side_effect=[PreparationError('Forbidden'), verified, verified]
            ) as get:
                wizard.verify_software_storage()
            self.assertEqual(wizard.state['software_metadata_class_source'], 'existing')
            self.assertEqual(wizard.state['software_metadata_class'], 'gp3')
            self.assertEqual(get.call_count, 3)

    def test_planned_metadata_class_exports_manifest_and_records_only_its_created_uid(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / 'deployment'
            directory = create_bundle(root)
            wizard = AWSWizard(directory, UI(show=lambda _: None), resume=True)
            wizard.state.update(software_fixture())
            wizard.option = Mock(return_value='create')
            wizard.verify_software_storage()
            export_software(directory, wizard.state)
            plan = read_plan(directory)
            name = metadata_class_name(plan['instance'])
            self.assertTrue(plan['createMetadataClass'])
            manifest = yaml.safe_load((root / METADATA_CLASS_YAML).read_text())
            self.assertEqual(manifest['metadata']['name'], name)
            self.assertEqual(manifest['parameters'], {'type': 'gp3', 'encrypted': 'true'})
            self.assertEqual(manifest['volumeBindingMode'], 'WaitForFirstConsumer')
            self.assertNotIn('annotations', manifest['metadata'])
            self.assertIn(f'create -f {METADATA_CLASS_YAML}', (root / 'README.md').read_text())
            self.assertIn(f'mv {METADATA_CLASS_UID}.tmp {METADATA_CLASS_UID}', (root / 'README.md').read_text())

            execution = SoftwareExecution.__new__(SoftwareExecution)
            execution.plan, execution.root, execution.kube, execution.env = plan, root, ['kubectl'], {}
            execution.get = Mock(return_value=None)
            with patch('software_deployment.run', return_value='reviewed-class-uid') as run:
                execution.prepare_metadata_class()
                self.assertIn(str(root / METADATA_CLASS_YAML), run.call_args.args[0])
                current = {**manifest, 'metadata': {**manifest['metadata'], 'uid': 'reviewed-class-uid'}}
                execution.get.return_value = current
                execution.prepare_metadata_class()
                run.assert_called_once()
            self.assertEqual(owned_metadata_class(execution), (name, 'reviewed-class-uid'))
            current['metadata']['uid'] = 'replacement-class-uid'
            with self.assertRaisesRegex(SetupError, 'could not be matched'):
                owned_metadata_class(execution)
            execution.plan = {**plan, 'createMetadataClass': False}
            self.assertIsNone(owned_metadata_class(execution))

    def test_uninstall_deletes_only_the_reviewed_kubernetes_uid(self):
        execution = SoftwareExecution.__new__(SoftwareExecution)
        execution.kube, execution.env, execution.namespace = ['kubectl'], {}, 'kafka-test'
        execution.get = Mock(return_value=None)
        with patch('cleanup.run_command') as run_command:
            execution.delete_owned_object('pvc', 'wal', 'reviewed-uid', timeout=1)
        self.assertIn('--raw=/api/v1/namespaces/kafka-test/persistentvolumeclaims/wal',
                      run_command.call_args.args[0])
        self.assertEqual(json.loads(run_command.call_args.kwargs['input_text'])['preconditions'],
                         {'uid': 'reviewed-uid'})
        execution.get.return_value = {'metadata': {'uid': 'different-uid'}}
        with patch('cleanup.run_command'), self.assertRaisesRegex(SetupError, 'was replaced'):
            execution.delete_owned_object('pvc', 'wal', 'reviewed-uid', timeout=1)

    def test_self_managed_service_account_exports_scoped_creation_and_irsa_binding(self):
        state = software_fixture()
        state['eks']['identity'] = {'oidc': {'issuer': 'https://oidc.eks.us-east-1.amazonaws.com/id/test'}}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / 'deployment'
            directory = create_bundle(root)
            messages = []
            answers = iter(['existing', 'kafka-runtime', 'export'])
            wizard = AWSWizard(directory, UI(read=lambda _: next(answers), show=messages.append), resume=True)
            wizard.state.update(state, cluster_binding='irsa')
            wizard.workload_serviceaccount()
            manifest_path = root / 'service-account.yaml'
            self.assertIn('When you confirm the deployment plan, the wizard will generate these files', '\n'.join(messages))
            self.assertIn(f'Service account configuration: {manifest_path}', '\n'.join(messages))
            self.assertFalse(manifest_path.exists())
            self.assertNotIn('create namespace software-test', '\n'.join(messages))
            export_software(directory, wizard.state)
            guide = (root / 'README.md').read_text()
            self.assertIn('[service-account.yaml](service-account.yaml)', guide)
            self.assertIn('bash ./bind-kafka-service-account.sh', guide)
            binding_path = root / 'bind-kafka-service-account.sh'
            binding = binding_path.read_text()
            subprocess.run(['bash', '-n', str(binding_path)], check=True)
            self.assertIn('create namespace software-test', binding)
            self.assertIn('-n software-test create serviceaccount kafka-runtime', binding)
            self.assertIn('--context ' + state['eks']['arn'], binding)
            self.assertIn('annotate serviceaccount kafka-runtime eks.amazonaws.com/role-arn=' + state['software_role'], binding)
            self.assertNotIn('--overwrite', binding)
            manifest = yaml.safe_load(manifest_path.read_text())
            self.assertEqual(manifest, {
                'apiVersion': 'v1', 'kind': 'ServiceAccount',
                'metadata': {'name': 'kafka-runtime', 'namespace': 'software-test',
                             'annotations': {'eks.amazonaws.com/role-arn': state['software_role']}},
            })
            plan = read_plan(directory)
            self.assertEqual(chart_values(plan, wizard.state)['global']['serviceAccount'],
                             {'create': False, 'name': 'kafka-runtime'})
            self.assertEqual(deploy_software(wizard.ui, directory, offer_export=True), 0)
            self.assertIn(f'Service account configuration: {manifest_path}', '\n'.join(messages))
            self.assertIn(f'Instructions to create the account and connect its AWS role: {root / "README.md"}', '\n'.join(messages))

    def test_mounts_file_system_wal_and_uses_storage_specific_tuning(self):
        state = software_fixture()
        for mode in ('efs', 'fsx'):
            with self.subTest(mode=mode):
                state.update(software_fs=mode, software_efs={'source': 'existing'}, software_pvc='fsx-claim')
                plan = software_plan(state)
                values = chart_values(plan, state)
                self.assertEqual(values['extraVolumes'][0]['persistentVolumeClaim']['claimName'], plan['pvc'])
                self.assertIn('s3.wal.path=0@nfs:///mnt/automq-wal', values['global']['config'])
                self.assertEqual('sharding=12' in values['global']['config'], mode == 'efs')
                self.assertFalse(values['broker']['persistence']['wal']['enabled'])

    def test_nlb_exposes_only_client_port_and_preserves_access_scope(self):
        state = software_fixture()
        state.update(software_access_mode='nlb', lb_subnets=state['subnets'],
                     software_client_cidrs=['10.0.0.0/16'])
        plan = software_plan(state)
        values = chart_values(plan, state)
        self.assertNotIn('externalAccess', values)
        service = nlb_manifest(plan)
        self.assertEqual([port['port'] for port in service['spec']['ports']], [9092])
        self.assertEqual(service['spec']['loadBalancerSourceRanges'], ['10.0.0.0/16'])
        self.assertEqual(service['metadata']['annotations']['service.beta.kubernetes.io/aws-load-balancer-scheme'],
                         'internal')
