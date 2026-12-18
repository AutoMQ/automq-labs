"""Exercise local installation, delegated work and safe resume with offline tools."""
from contextlib import nullcontext
import json
import os
import shlex
import shutil
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from cmp_sign import generate_bundle
from console import (CONSOLE_SSH_KEY, PREPARE_CONSOLE_GROUP, PREPARE_SSH_KEY, ec2_install_entry,
                     generate_console, public_console_tunnel, write_console_group_preparation)
from core import received_script_command
from deployment_operation import child_options, operation_lock
from deployment_preparation import (EKS_CHECK_PREFIX, PLAN_FILE, RESULT_FILE, EKSPreparationCheckError,
                                    PreparationError, receipt_for)
from eks_console import eks_install_entry
from final_deployment import (EXECUTION_FILE, await_returned_receipt, console_tunnel, finish_console_delivery,
                              finish_deployment, prepare_permissions)
from i18n import use_language
from setup import UI
from test_setup import fixture


class FinalDeploymentTests(unittest.TestCase):
    console_uid = 'decafbad-0000-4000-8000-000000000001'

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='setup final ')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.tools = self.root / 'bin'
        self.tools.mkdir()
        self.patch = patch.dict(os.environ, PATH=str(self.tools) + os.pathsep + os.environ['PATH'],
                                HTTPS_PROXY='', https_proxy='')
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.prep = self.root / 'deployment-preparation'
        self.prep.mkdir()
        plan = {'roles': [], 'region': 'us-east-1'}
        (self.prep / PLAN_FILE).write_text(json.dumps(plan))
        (self.prep / RESULT_FILE).write_text(json.dumps(receipt_for(plan)))
        self.review = dict(name='demo', consoleMode='existing', consoleDeploy=None, region='us-east-1',
                           account='123456789012', vpc='vpc-test', environmentId='env-test', deployType='IAAS')
        (self.root / 'cmp-credentials.json').write_text('{"accessKey":"demoAK","secretKey":"demoSK"}')
        self.messages = []
        watcher = patch('final_deployment.follow_cluster')
        self.follow = watcher.start()
        self.addCleanup(watcher.stop)

    def tool(self, name, commands):
        binary = self.tools / name
        binary.write_text('#!/usr/bin/env bash\nset -eu\n' + commands + '\n')
        binary.chmod(0o700)

    def deploy(self, *steps, mode='staged'):
        (self.root / 'review.json').write_text(json.dumps(self.review))
        spec = dict(deployType=self.review['deployType'], provider='aws', region=self.review['region'],
                    scope=self.review['account'], vpc=self.review['vpc'])
        if self.review.get('eks'):
            spec['kubernetesClusterId'] = self.review['eks']
        request = {'name': 'demo', 'spec': spec}
        (self.root / 'cluster-request.json').write_text(json.dumps(request))
        if mode == 'staged':
            plan = json.loads((self.prep / PLAN_FILE).read_text())
            digest = receipt_for({'review': self.review, 'request': request, 'preparation': receipt_for(plan)})['planSha256']
            (self.root / EXECUTION_FILE).write_text(json.dumps({'reviewedPlanSha256': digest, 'mode': mode}))
        answers = iter(steps)
        finish_deployment(UI(lambda _: next(answers), self.messages.append), self.root)
        self.assertEqual(list(answers), [])

    def fake_curl(self, cmds, *, metadata=None):
        defaults = dict(instancePlatform=self.review['deployType'], provider='aws', region=self.review['region'],
                        scope=self.review['account'], vpc=self.review['vpc'], environmentId=self.review['environmentId'])
        response = shlex.quote(json.dumps(defaults if metadata is None else {**defaults, **metadata}))
        self.tool('curl', f'if [[ "$*" == *metadata.curl* ]]; then printf %s {response}; exit 0; fi\n'
                  'echo called >> curl-calls\n' + cmds)

    def test_one_local_choice_prepares_installs_waits_and_submits_then_resumes_by_receipt(self):
        from cleanup import CMPRequestError

        self.review.update(consoleMode='new', consoleDeploy='IAAS',
                           consoleAccess={'mode': 'public-ssh', 'sourceCidr': '192.0.2.1/32'},
                           configurationSummary={'consoleKeyPairGenerated': True})
        receipt = (self.prep / RESULT_FILE).read_text()
        (self.prep / RESULT_FILE).unlink()
        (self.prep / 'prepare-deployment.sh').write_text(
            f'cd -- "$(dirname -- "$0")"\nprintf %s {shlex.quote(receipt)} > {RESULT_FILE}\n')
        installed = {'InstanceId': 'i-01234567', 'DataVolumeId': 'vol-01234567', 'PrivateIp': '10.0.0.10'}
        (self.root / 'deploy-console-ec2.sh').write_text(
            f'cd -- "$(dirname -- "$0")"\nprintf %s {shlex.quote(json.dumps(installed))} > console-installed.json\n')
        metadata = dict(provider='aws', scope=self.review['account'], region=self.review['region'],
                        vpc=self.review['vpc'], instancePlatform='IAAS', environmentId='env-test')
        self.fake_curl('printf \'{"instanceId":"kf-example","name":"demo"}\' > create-response.json\nprintf 201')
        self.follow.return_value = False
        with patch('final_deployment.public_console_tunnel', side_effect=lambda _: nullcontext('http://127.0.0.1:18080')), \
                patch('cleanup.CMP.request', side_effect=[CMPRequestError('Connection refused', retryable=True), metadata]) as check, \
                patch('final_deployment.time.sleep') as wait:
            self.deploy('local', mode=None)
        wait.assert_called_once()
        self.assertEqual(check.call_count, 2)
        self.assertEqual((self.prep / RESULT_FILE).read_text(), receipt)
        self.assertTrue((self.root / 'console-installed.json').is_file())
        self.assertEqual(json.loads((self.root / EXECUTION_FILE).read_text())['mode'], 'local')
        self.assertEqual((self.root / EXECUTION_FILE).stat().st_mode & 0o777, 0o600)
        signed = self.root / 'signed-create'
        self.assertEqual((signed / 'curl-calls').read_text(), 'called\n')
        self.assertNotIn('How will you install AutoMQ Console?', self.messages)
        self.assertNotIn('How will you create Kafka cluster demo?', self.messages)
        with patch('final_deployment.public_console_tunnel', return_value=nullcontext('http://127.0.0.1:18081')):
            self.deploy(mode=None)
        self.assertEqual(self.follow.call_count, 2)
        self.assertEqual((signed / 'curl-calls').read_text(), 'called\n')

    def test_local_resume_uses_eks_connection_and_stops_on_console_metadata_mismatch(self):
        self.eks()
        (self.root / 'console-eks.uid').write_text(self.console_uid)
        metadata = dict(provider='aws', scope=self.review['account'], region=self.review['region'],
                        vpc='another-vpc', instancePlatform='K8S', environmentId='env-test')
        with patch('final_deployment.console_tunnel', side_effect=lambda _: nullcontext('http://127.0.0.1:18080')) as tunnel, \
                patch('cleanup.CMP.request', return_value=metadata) as check, \
                patch('final_deployment.generate_bundle') as sign:
            self.deploy('local', mode=None)
            self.deploy(mode=None)
        self.assertEqual(check.call_count, 2)
        self.assertEqual(tunnel.call_count, 2)
        sign.assert_not_called()
        self.assertEqual(self.messages.count('How will you run this deployment?'), 1)
        self.assertIn('Console metadata differs from the reviewed deployment in: vpc.', '\n'.join(self.messages))

    def test_interrupt_offers_console_command_only_after_installation(self):
        self.eks()
        self.review['consoleAccess'] = {'mode': 'local'}
        for installed in (False, True):
            with self.subTest(installed=installed):
                self.messages.clear()
                if installed:
                    (self.root / 'console-eks.uid').write_text(self.console_uid)
                stage = 'submit_cluster' if installed else 'install_console'
                with patch(f'final_deployment.{stage}', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                    self.deploy()
                resume = [shlex.split(line)[-2:] for line in self.messages if line.startswith('/') and '--deploy-from' in line]
                reopen = [shlex.split(line)[-2:] for line in self.messages if line.startswith('/') and '--open-console-from' in line]
                self.assertEqual(resume, [['--deploy-from', str(self.root.resolve())]])
                self.assertEqual(reopen, [['--open-console-from', str(self.root.resolve())]] if installed else [])
                self.assertFalse(any('--cleanup-from' in line for line in self.messages))
                self.assertEqual(any('Uninstall needs a matching Kafka creation receipt' in line
                                     for line in self.messages), installed)

    def test_interrupt_after_kafka_acceptance_shows_read_only_cleanup_for_the_deployment(self):
        self.eks()
        self.review['consoleAccess'] = {'mode': 'local'}
        (self.root / 'console-eks.uid').write_text(self.console_uid)
        self.fake_curl("""printf '{"instanceId":"kf-example","name":"demo"}' > create-response.json
printf 201""")
        with patch('final_deployment.console_tunnel', side_effect=lambda _: nullcontext('http://127.0.0.1:18080')), \
                patch('final_deployment.wait_for_console_metadata'), self.assertRaises(KeyboardInterrupt):
            self.follow.side_effect = KeyboardInterrupt
            self.deploy('local', mode=None)
        preview = next(shlex.split(line) for line in self.messages if '--cleanup-from' in line)
        self.assertEqual(preview[-3:], ['--cleanup-from', str(self.root.resolve()), '--preview'])

    def test_existing_roles_branch_uses_local_install_and_skips_permission_writes(self):
        (self.prep / RESULT_FILE).unlink()
        self.review.update(consoleMode='new', consoleDeploy='IAAS')
        with patch('deployment_execution_access.confirm_existing_roles', return_value=True) as check, \
                patch('final_deployment.prepare_permissions') as prepare, \
                patch('final_deployment.install_console', return_value=True) as install, \
                patch('final_deployment.submit_cluster', return_value=False) as submit:
            self.deploy('existing_roles', mode=None)
        self.assertFalse(check.call_args.kwargs['prepared'])
        self.assertTrue(check.call_args.kwargs['needs_installation'])
        prepare.assert_not_called()
        self.assertTrue(install.call_args.kwargs['start_local'])
        self.assertTrue(submit.call_args.kwargs['start_local'])
        self.assertEqual(json.loads((self.root / EXECUTION_FILE).read_text())['mode'], 'existing_roles')
        self.assertIn('IAM roles ready · Install Console and create Kafka', '\n'.join(self.messages))

    def test_self_deployment_shows_file_guide_without_starting_any_stage(self):
        with patch('final_deployment.prepare_permissions') as prepare, \
                patch('final_deployment.install_console') as install, patch('final_deployment.submit_cluster') as submit:
            self.deploy('later', mode=None)
        for action in (prepare, install, submit):
            action.assert_not_called()
        self.assertFalse((self.root / EXECUTION_FILE).exists())
        menu = '\n'.join(self.messages)
        self.assertIn('Configure IAM and create Kafka through the existing Console', menu)
        self.assertIn('Keep the files and deploy later or hand off', menu)
        self.assertIn(f'Deployment file guide: {self.root.resolve() / "deployment-files.md"}', self.messages)
        self.assertIn('Manual deployment handoff', self.messages)
        self.assertIn('Deployment and verification are not confirmed by this handoff.', self.messages)
        hint = self.messages.index('Resume this deployment from its saved choices with the following command.')
        self.assertEqual(shlex.split(self.messages[hint + 1])[-2:], ['--deploy-from', str(self.root.resolve())])

    def test_local_deployment_retries_only_a_definite_subscription_rejection(self):
        self.review.update(consoleMode='new', consoleDeploy='IAAS', consoleAccess={'mode': 'public-ssh'})
        (self.root / 'console-installed.json').write_text(json.dumps({
            'InstanceId': 'i-01234567', 'DataVolumeId': 'vol-01234567', 'PrivateIp': '10.0.0.10'}))
        metadata = dict(provider='aws', scope=self.review['account'], region=self.review['region'],
                        vpc=self.review['vpc'], instancePlatform='IAAS', environmentId='env-test')
        self.fake_curl('''if [[ "$PWD" != *signed-create-2 ]]; then
  printf '{"code":"Instance.NoAvailableSubscription"}' > create-response.json
  printf 403
  exit 22
fi
printf 000
exit 28''')
        with patch('final_deployment.public_console_tunnel', side_effect=lambda _: nullcontext('http://127.0.0.1:18080')), \
                patch('cleanup.CMP.request', return_value=metadata), patch('final_deployment.time.sleep') as wait:
            self.deploy('local', mode=None)
            self.deploy(mode=None)
        wait.assert_called_once()
        self.assertEqual((self.root / 'signed-create/create-rejected').read_text().strip(), 'subscription')
        self.assertTrue((self.root / 'signed-create-2/.create-attempt').exists())
        self.assertFalse((self.root / 'signed-create-3').exists())
        self.follow.assert_not_called()

    def test_first_install_names_the_target_and_only_offers_install_handoff_or_later(self):
        from final_deployment import pick

        cases = [('K8S', '由本机运行 Helm，将 Console 安装到 EKS 集群'),
                 ('IAAS', '由本机运行脚本，通过 SSH 将 Console 安装到 EC2 实例')]
        for mode, label in cases:
            with self.subTest(mode=mode), use_language('zh-CN'):
                self.messages.clear()
                self.review.update(consoleMode='new', consoleDeploy=mode, deployType=mode, eks='target',
                                   consoleEksArn='arn:aws:eks:us-east-1:123456789012:cluster/target')
                with patch('final_deployment.pick', wraps=pick) as menus:
                    self.deploy('later')
                (_, _, options), _ = menus.call_args
                self.assertEqual([key for key, _ in options], ['local', 'handoff', 'later'])
                output = '\n'.join(self.messages)
                self.assertIn(label, output)
                self.assertNotIn('先按以下条件核验', output)
                self.assertNotIn('数据 PVC 已 Bound', output)
                self.assertNotIn('systemctl is-active automq-console', output)

    def test_incomplete_preparation_stops_before_installation(self):
        (self.prep / RESULT_FILE).write_text('{"status":"prepared"}')
        self.deploy('handoff', 'later')
        command = self.prep / 'prepare-deployment.sh'
        self.assertIn(shlex.join(['bash', str(command.resolve())]), self.messages)
        self.assertIn(received_script_command(command.name), self.messages)
        self.assertFalse((self.root / 'signed-create').exists())

    def test_preparation_failure_only_shows_sanitized_diagnostics_on_request(self):
        (self.prep / RESULT_FILE).unlink()
        (self.prep / 'prepare-deployment.sh').write_text('''#!/usr/bin/env bash
printf '%s\n' 'Could not confirm IAM role console-test.' \
    'AWS iam get-role in us-east-1 did not complete.' \
    'AWS denied this request.' \
    'Technical details: AWS error code AccessDenied.' 'private-fixture-detail' >&2
exit 1
''')
        self.deploy('local', 'later')
        output = '\n'.join(self.messages)
        self.assertIn('Deployment permission preparation failed', output)
        self.assertIn('Steps requiring attention: IAM role console-test.', output)
        self.assertIn('How to continue', output)
        self.assertNotIn('Technical details: AWS error code AccessDenied.', output)
        self.assertNotIn('private-fixture-detail', output)
        self.messages.clear()
        self.deploy('local', 'details', 'later')
        output = '\n'.join(self.messages)
        self.assertIn('Check details', output)
        self.assertIn('aws sts get-caller-identity', output)
        self.assertIn('Technical details: AWS error code AccessDenied.', output)
        self.assertNotIn('private-fixture-detail', output)
        self.assertFalse((self.root / 'signed-create').exists())

    def test_eks_preparation_recovery_explains_the_checks_and_supports_older_bundles(self):
        name = 'target-eks'
        region = 'us-east-1'
        cluster = {'name': name, 'arn': f'arn:aws:eks:{region}:123456789012:cluster/{name}'}
        plan = {'region': region, 'roles': [{'binding': {'cluster': cluster}}]}
        script = self.prep / 'prepare-deployment.sh'
        for report, changed in [
            (EKS_CHECK_PREFIX + json.dumps({'category': 'kube_network', 'cluster': name, 'region': region}), False),
            ('Could not confirm Kubernetes service account target-eks · automq/automq-sa.\n'
             'Check access to the EKS Kubernetes API from this machine.', True),
        ]:
            with self.subTest(changed=changed):
                script.write_text(f'printf "%s\\n" {shlex.quote(report)} private-fixture-detail >&2\nexit 1\n')
                messages = []
                answers = iter(['local', 'details', 'later'])
                ui = UI(lambda _: next(answers), messages.append)
                with use_language('zh-CN'), patch('final_deployment.verify_preparation_account'), \
                        patch('final_deployment.prepare_eks_environment', return_value=None):
                    self.assertFalse(prepare_permissions(ui, script, receipt_for(plan), plan))
                log = '\n'.join(messages)
                self.assertIn('这台机器连不上 us-east-1 中 EKS 集群 target-eks', log)
                self.assertIn('由本机重试部署准备', log)
                self.assertIn('aws eks describe-cluster --name target-eks --region us-east-1', log)
                self.assertIn(f'--context {cluster["arn"]}', log)
                self.assertIn('get --raw=/version', log)
                self.assertIn('返回含 gitVersion', log)
                self.assertIn('Unauthorized 或 Forbidden', log)
                self.assertLess(log.index('查看诊断详情与核对命令'), log.index('aws eks describe-cluster'))
                self.assertEqual('尚未写入部署权限' in log, not changed)
                self.assertEqual('部分部署资源可能已配置' in log, changed)
                self.assertNotIn('private-fixture-detail', log)

    def test_local_legacy_package_receives_working_route_and_verifies_original_receipt(self):
        cluster = {'name': 'demo', 'arn': 'arn:aws:eks:us-east-1:123456789012:cluster/demo'}
        plan = {'region': 'us-east-1', 'roles': [{'binding': {'cluster': cluster}}]}
        receipt = receipt_for(plan)
        script = self.prep / 'prepare-deployment.sh'
        runner = self.prep / 'deployment_preparation.py'
        runner.write_text('# older reviewed runner\n')
        script.write_text('cd -- "$(dirname -- "$0")"\n'
                          'test "$NO_PROXY" = "target-eks.example" || exit 9\n'
                          f'printf %s {shlex.quote(json.dumps(receipt))} > {RESULT_FILE}\n')
        original = script.read_bytes()
        (self.prep / RESULT_FILE).unlink()
        answers = iter(['handoff', 'local'])
        ui = UI(lambda _: next(answers), self.messages.append)
        env = dict(os.environ, NO_PROXY='target-eks.example')
        with patch('final_deployment.verify_preparation_account') as verify, \
                patch('final_deployment.prepare_eks_environment', return_value=env) as prepare:
            self.assertTrue(prepare_permissions(ui, script, receipt, plan))
        verify.assert_called_once_with(plan)
        prepare.assert_called_once_with(plan)
        self.assertEqual(json.loads((self.prep / RESULT_FILE).read_text()), receipt)
        self.assertEqual(script.read_bytes(), original)
        self.assertEqual(runner.read_text(), '# older reviewed runner\n')

    def test_legacy_network_check_stops_before_the_preparation_script_runs(self):
        cluster = {'name': 'demo', 'arn': 'arn:aws:eks:us-east-1:123456789012:cluster/demo'}
        plan = {'region': 'us-east-1', 'roles': [{'binding': {'cluster': cluster}}]}
        script = self.prep / 'prepare-deployment.sh'
        script.write_text('touch "$0.started"\n')
        error = EKSPreparationCheckError('us-east-1', cluster, 'kube_network')
        answers = iter(['local', 'later'])
        ui = UI(lambda _: next(answers), self.messages.append)
        with patch('final_deployment.verify_preparation_account'), \
                patch('final_deployment.prepare_eks_environment', side_effect=error):
            self.assertFalse(prepare_permissions(ui, script, receipt_for(plan), plan))
        self.assertFalse(script.with_suffix('.sh.started').exists())
        self.assertIn('This machine could not reach the Kubernetes API for demo', '\n'.join(self.messages))

    def test_pod_identity_conflicts_identify_only_reviewed_accounts_and_show_both_blockers(self):
        from final_deployment import eks_preparation_failure
        region, name = 'us-east-1', 'target'
        cluster = {'arn': f'arn:aws:eks:{region}:123456789012:cluster/{name}', 'name': name}
        expected = 'arn:aws:iam::123456789012:role/demo-kafka'
        existing = 'arn:aws:iam::123456789012:role/previous-kafka'
        plan = {'version': 2, 'region': region, 'roles': [{'arn': expected, 'create': True, 'binding': {
            'cluster': cluster, 'target': f'{name} · automq/kafka', 'method': 'pod'}}]}
        conflict = dict(cluster=name, namespace='automq', serviceAccount='kafka',
                        expectedRole=expected, actualRole=existing)
        for category in ['pod_identity_conflict', 'kube_network']:
            with self.subTest(category=category), use_language('zh-CN'):
                error = EKSPreparationCheckError(region, cluster, category, {'endpointPublicAccess': True})
                error.diagnostic['conflicts'] = [
                    {**conflict, 'actualRole': '\x1b[31mprivate-fixture-detail'}, conflict,
                    {**conflict, 'serviceAccount': 'unreviewed-service', 'expectedRole': expected}]
                failure = eks_preparation_failure(error, plan)
                output = '\n'.join([str(failure), *failure.details])
                self.assertIn('服务账号 automq/kafka 已绑定 previous-kafka。', output)
                self.assertIn(existing, failure.details[0])
                self.assertNotIn('private-fixture-detail', output)
                self.assertNotIn('unreviewed-service', output)
        plan['roles'][0]['create'] = False
        failure = eks_preparation_failure(error, plan)
        self.assertFalse(failure.conflicts)
        self.assertIn('return to configuration', str(failure))

    def test_endpoint_preview_defaults_to_cancel_and_confirmation_retries_automatically(self):
        from eks_endpoint_access import EndpointAccessProposal
        from final_deployment import pick
        cluster = {'name': 'demo', 'arn': 'arn:aws:eks:us-east-1:123456789012:cluster/demo'}
        plan = {'region': 'us-east-1', 'roles': [{'binding': {'cluster': cluster}}]}
        receipt = receipt_for(plan)
        error = EKSPreparationCheckError('us-east-1', cluster, 'kube_network', {
            'endpointPublicAccess': True, 'publicAccessCidrs': ['192.0.2.1/32']})
        preview = EndpointAccessProposal('demo', cluster['arn'], 'us-east-1', '192.0.2.2/32',
                                         ('192.0.2.1/32',), True, 'test-request')
        script = self.prep / 'prepare-deployment.sh'
        script.write_text('cd -- "$(dirname -- "$0")"\n'
                          f'printf %s {shlex.quote(json.dumps(receipt))} > {RESULT_FILE}\n')
        for choices, checks, ready, writes, previews in [
            (['local', '', 'later'], [error], False, 0, 1),
            (['local', 'apply'], [error, None], True, 1, 1),
            (['local', 'cancel', 'repair', 'apply'], [error, error, None], True, 1, 2),
            (['local', 'cancel', 'repair'], [error, None], True, 0, 1),
        ]:
            with self.subTest(choices=choices):
                output = self.prep / RESULT_FILE
                output.unlink(missing_ok=True)
                self.messages.clear()
                answers = iter(choices)
                ui = UI(lambda _: next(answers), self.messages.append)
                with patch('final_deployment.verify_preparation_account'), \
                        patch('final_deployment.prepare_eks_environment', side_effect=checks) as route, \
                        patch('eks_endpoint_access.propose_endpoint_access', return_value=preview) as propose_endpoint, \
                        patch('identity_recovery.propose_identity_recovery') as propose_identity, \
                        patch('final_deployment.pick', wraps=pick) as menus, \
                        patch('eks_endpoint_access.apply_endpoint_access') as apply_access:
                    self.assertEqual(prepare_permissions(ui, script, receipt, plan), ready)
                self.assertEqual(list(answers), [])
                propose_identity.assert_not_called()
                self.assertEqual(propose_endpoint.call_count, previews)
                self.assertEqual(route.call_count, len(checks))
                self.assertEqual(apply_access.call_count, writes)
                self.assertEqual(output.exists(), ready)
                self.assertIn(preview.cidr, '\n'.join(self.messages))
                self.assertIn('stays in effect', '\n'.join(self.messages))
                for call in menus.call_args_list:
                    keys = dict(call.args[2])
                    self.assertFalse('local' in keys and 'repair' in keys)

    def test_identity_revision_requires_confirmation_and_reloads_the_selected_folder(self):
        from types import SimpleNamespace
        from final_deployment import eks_preparation_failure, review_local_repair
        from identity_recovery import PolicyAttachment
        destination = self.root.resolve() / 'revision'
        preview = SimpleNamespace(destination=destination, changes=['old/kafka → new/kafka'],
                                  policy_attachments=[PolicyAttachment('new-role', True, ('new-kafka-policy',)),
                                                      PolicyAttachment('retained-role', False,
                                                                       ('new-console-policy',), 'eks-arn')])
        plan, error = self.conflicted_plan(category='pod_identity_conflict')
        failure = eks_preparation_failure(error, plan)
        script = self.prep / 'prepare-deployment.sh'
        for answer, created in [('', False), ('apply', True)]:
            with self.subTest(answer=answer):
                self.messages.clear()
                ui = UI(lambda _: answer, self.messages.append)
                with patch('identity_recovery.propose_identity_recovery', return_value=preview), \
                        patch('eks_endpoint_access.propose_endpoint_access') as propose_endpoint, \
                        patch('identity_recovery.remember_selected_revision') as remember, \
                        patch('identity_recovery.create_identity_recovery', return_value=destination) as create:
                    revision = review_local_repair(ui, script, plan, failure)
                self.assertEqual(revision, destination if created else False)
                propose_endpoint.assert_not_called()
                self.assertEqual(create.called, created)
                self.assertEqual(remember.called, created)
        self.assertIn('old/kafka → new/kafka', self.messages)
        log = '\n'.join(self.messages)
        self.assertIn('new-kafka-policy', log)
        self.assertIn('new-console-policy', log)
        self.assertIn('Any workloads using this role also receive', log)
        self.assertIn('AmazonEKSClusterAdminPolicy', log)
        self.assertLess(log.index('new-console-policy'), log.index('Apply all changes and retry preparation'))

        (self.prep / RESULT_FILE).unlink()
        def prepare(ui, script, receipt, plan, *, start_local, allow_endpoint_repair=False):
            if not start_local:
                shutil.copytree(self.root, destination, ignore=shutil.ignore_patterns('revision', EXECUTION_FILE))
                return destination
            self.assertEqual(script.parent.parent, destination)
            return False
        with patch('final_deployment.prepare_permissions', side_effect=prepare) as preparation:
            self.deploy()
        self.assertEqual(preparation.call_count, 2)
        resume_lines = [message for message in self.messages if '--deploy-from' in message]
        self.assertEqual(len(resume_lines), 1)
        self.assertEqual(Path(shlex.split(resume_lines[0])[-1]), destination)

    def conflicted_plan(self, *, category='kube_network', private_only=False, can_replace_role=True):
        cluster = {'name': 'demo', 'arn': 'arn:aws:eks:us-east-1:123456789012:cluster/demo'}
        role = 'arn:aws:iam::123456789012:role/demo'
        plan = {'version': 2, 'region': 'us-east-1', 'account': '123456789012', 'roles': [
            {'arn': role, 'create': can_replace_role, 'binding': {
                'cluster': cluster, 'method': 'pod', 'target': 'demo · automq/kafka'}}]}
        error = EKSPreparationCheckError(plan['region'], cluster, category, {
            'endpointPublicAccess': not private_only, 'endpointPrivateAccess': True,
            'publicAccessCidrs': ['192.0.2.1/32']})
        error.diagnostic['conflicts'] = [dict(cluster='demo', namespace='automq', serviceAccount='kafka',
                                              expectedRole=role, actualRole=role + '-existing')]
        return plan, error

    def test_known_unrepairable_blocker_cannot_trigger_an_unrelated_partial_fix(self):
        script = self.prep / 'prepare-deployment.sh'
        (self.prep / RESULT_FILE).unlink()
        for private_only, can_replace_role in [(True, True), (False, False)]:
            with self.subTest(private_only=private_only, can_replace_role=can_replace_role):
                plan, error = self.conflicted_plan(private_only=private_only, can_replace_role=can_replace_role)
                answers = iter(['local', 'later'])

                def choose(_ui, _title, options):
                    self.assertTrue({'identities', 'endpoint', 'repair', 'apply'}.isdisjoint(dict(options)))
                    answer = next(answers)
                    self.assertIn(answer, dict(options))
                    return answer

                with (patch('final_deployment.load_policy_files', return_value=plan),
                      patch('final_deployment.verify_preparation_account'),
                      patch('final_deployment.prepare_eks_environment', side_effect=error),
                      patch('eks_endpoint_access.apply_endpoint_access') as apply_access,
                      patch('identity_recovery.create_identity_recovery') as create_revision,
                      patch('final_deployment.pick', side_effect=choose)):
                    done = prepare_permissions(UI(lambda _: self.fail('unexpected input'), self.messages.append),
                                               script, receipt_for(plan), plan)
                self.assertFalse(done)
                self.assertEqual(list(answers), [])
                apply_access.assert_not_called()
                create_revision.assert_not_called()
                self.assertFalse((self.prep / RESULT_FILE).exists())

    def test_egress_already_allowed_does_not_offer_or_apply_identity_change_alone(self):
        script = self.prep / 'prepare-deployment.sh'
        (self.prep / RESULT_FILE).unlink()
        plan, error = self.conflicted_plan()
        answers = iter(['local', 'later'])
        ui = UI(lambda _: next(answers), self.messages.append)
        with (patch('final_deployment.load_policy_files', return_value=plan),
              patch('final_deployment.verify_preparation_account'),
              patch('final_deployment.prepare_eks_environment', side_effect=error),
              patch('final_deployment.verify_eks_api', side_effect=error) as verify_connection,
              patch('eks_endpoint_access.propose_endpoint_access', return_value=None) as inspect_endpoint,
              patch('identity_recovery.propose_identity_recovery'),
              patch('eks_endpoint_access.apply_endpoint_access') as apply_access,
              patch('identity_recovery.create_identity_recovery') as create_revision):
            self.assertFalse(prepare_permissions(ui, script, receipt_for(plan), plan))
        inspect_endpoint.assert_called_once_with(plan, 'demo')
        verify_connection.assert_called_once()
        create_revision.assert_not_called()
        apply_access.assert_not_called()
        self.assertNotIn('Apply all changes and retry preparation', '\n'.join(self.messages))
        self.assertFalse((self.prep / RESULT_FILE).exists())

    def test_unknown_endpoint_result_after_revising_plan_does_not_repeat_write_or_start_install(self):
        from types import SimpleNamespace
        from eks_endpoint_access import EndpointAccessProposal
        script = self.prep / 'prepare-deployment.sh'
        (self.prep / RESULT_FILE).unlink()
        plan, error = self.conflicted_plan()
        cluster = plan['roles'][0]['binding']['cluster']
        endpoint = EndpointAccessProposal('demo', cluster['arn'], plan['region'], '192.0.2.2/32',
                                          ('192.0.2.1/32',), True, 'test-request')
        destination = self.root / 'revision'
        identity = SimpleNamespace(destination=destination, changes=['automq/kafka → demo/kafka'],
                                   policy_attachments=[])
        failure = PreparationError('Could not verify the AWS update.', category='endpoint_unknown')

        def save_revision(_identity):
            destination.mkdir()
            return destination

        def update_access(*_args, **_kwargs):
            self.assertTrue(destination.is_dir())
            raise failure

        answers = iter(['local', 'apply', 'later'])
        ui = UI(lambda _: next(answers), self.messages.append)
        with (patch('final_deployment.load_policy_files', return_value=plan),
              patch('final_deployment.verify_preparation_account'),
              patch('final_deployment.prepare_eks_environment', side_effect=error),
              patch('eks_endpoint_access.propose_endpoint_access', return_value=endpoint),
              patch('identity_recovery.propose_identity_recovery', return_value=identity),
              patch('identity_recovery.create_identity_recovery', side_effect=save_revision) as create_revision,
              patch('eks_endpoint_access.apply_endpoint_access', side_effect=update_access) as apply_access):
            self.assertFalse(prepare_permissions(ui, script, receipt_for(plan), plan))
        self.assertEqual(list(answers), [])
        create_revision.assert_called_once_with(identity)
        apply_access.assert_called_once()
        self.assertFalse((self.prep / RESULT_FILE).exists())
        self.assertFalse((destination / 'deployment-preparation' / RESULT_FILE).exists())
        output = '\n'.join(self.messages)
        resume = [message for message in self.messages if '--deploy-from' in message]
        self.assertEqual(len(resume), 1)
        self.assertEqual(Path(shlex.split(resume[0])[-1]), destination.resolve())
        self.assertIn('update history', output)

    def test_resume_imports_result_from_a_different_directory(self):
        original = self.prep / RESULT_FILE
        returned = self.root / 'returned result.json'
        original.rename(returned)
        self.deploy('import', str(returned), 'later')
        self.assertEqual(json.loads(original.read_text()), json.loads(returned.read_text()))
        self.assertIn('How will you create Kafka cluster demo?', self.messages)

    def test_local_submission_can_be_paused_and_cannot_repeat(self):
        url = 'https://console.example'
        self.deploy('local', url, 'later')
        signed = self.root / 'signed-create'
        self.assertFalse(signed.exists())
        self.fake_curl("""printf '{"instanceId":"kf-example","name":"demo"}' > create-response.json
printf 201""")
        self.deploy('local', url, 'go')
        self.assertIn('Console accepted demo (kf-example)', '\n'.join(self.messages))
        self.deploy()
        self.assertEqual(self.follow.call_count, 2)
        self.assertEqual(self.follow.call_args.args[2:], (url, {'name': 'demo', 'instanceId': 'kf-example'}))
        duplicate = subprocess.run(['bash', str(signed / 'create-cluster.sh')], capture_output=True)
        self.assertNotEqual(duplicate.returncode, 0)
        self.assertEqual((signed / 'curl-calls').read_text(), 'called\n')
        self.assertIn('already returned cluster', '\n'.join(self.messages))

    def test_signed_submission_in_original_folder_shares_the_deployment_lock(self):
        lock_module = Path(__file__).resolve().parents[1] / 'deployment_operation.py'
        shutil.copyfile(lock_module, self.root / lock_module.name)
        (self.root / 'review.json').write_text(json.dumps(self.review))
        request = self.root / 'cluster-request.json'
        request.write_text('{"name":"demo"}')
        signed = generate_bundle('https://console.example', request,
                                 self.root / 'cmp-credentials.json', self.root / 'signed-create')
        self.fake_curl('printf \'{"instanceId":"kf-example","name":"demo"}\' > create-response.json\nprintf 201')
        command = ['bash', str(signed / 'create-cluster.sh')]
        with operation_lock(self.root):
            blocked = subprocess.run(command, text=True, capture_output=True, timeout=5)
            self.assertEqual(blocked.returncode, 1)
            self.assertIn('already running in another terminal', blocked.stderr)
            self.assertFalse((signed / '.create-attempt').exists())
            allowed = subprocess.run(command, text=True, capture_output=True, timeout=5, **child_options(self.root))
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual((signed / 'curl-calls').read_text(), 'called\n')

    def test_verified_local_deployment_ends_with_dedicated_console_uninstall(self):
        self.eks()
        (self.root / 'console-eks.uid').write_text(self.console_uid)
        self.follow.return_value = True
        self.fake_curl("""printf '{"instanceId":"kf-example","name":"demo"}' > create-response.json
printf 201""")
        self.deploy('local', 'url', 'https://console.example', 'go')

        output = '\n'.join(self.messages)
        self.assertIn('Deployment result', output)
        self.assertNotIn('Uninstall this deployment', output)
        preview = next(shlex.split(line) for line in output.splitlines() if '--cleanup-from' in line)
        self.assertEqual(preview[-3:], ['--cleanup-from', str(self.root.resolve()), '--preview'])
        details = (self.root / 'deployment-details.md').read_text()
        self.assertIn('dedicated Console', details)
        command = shlex.split(next(line for line in details.splitlines() if '--cleanup-from' in line))
        self.assertEqual(command[-3:], ['--cleanup-from', str(self.root.resolve()), '--preview'])
        self.assertNotIn('--deploy-from', output)

    def test_console_delivery_requires_a_successful_browser_check(self):
        self.review['consoleAccess'] = {'mode': 'url', 'origin': 'https://console.example'}
        ui = UI(show=self.messages.append)
        with patch('console_access.open_console', return_value=1):
            finish_console_delivery(ui, self.root, self.review)
        failed = '\n'.join(self.messages)
        self.assertIn('Deployment result', failed)
        self.assertIn('https://console.example/auth/login', failed)
        self.assertIn('Console login page check pending.', failed)
        self.assertIn('--open-console-from', (self.root / 'deployment-details.md').read_text())
        self.assertIn('--open-console-from', failed)

        self.messages.clear()
        with patch('console_access.open_console', return_value=0):
            finish_console_delivery(ui, self.root, self.review)
        self.assertIn('Deployment result', self.messages)
        self.assertNotIn('Console login page check pending.', self.messages)

        self.review['consoleAccess'] = {'mode': 'api'}
        with patch('console_access.open_console') as browser:
            finish_console_delivery(ui, self.root, self.review)
        browser.assert_not_called()

    def test_saved_verified_kafka_result_resumes_at_the_browser_check(self):
        self.review['consoleAccess'] = {'mode': 'url', 'origin': 'https://console.example'}
        self.follow.return_value = False
        self.fake_curl("""printf '{"instanceId":"kf-example","name":"demo"}' > create-response.json
printf 201""")
        self.deploy('local', 'https://console.example', 'go')
        self.follow.reset_mock()
        (self.root / 'kafka-connection.json').write_text(json.dumps({
            'instanceId': 'kf-example', 'name': 'demo',
            'endpoints': [{'protocol': 'PLAINTEXT', 'bootstrapServers': 'broker.local:9092', 'verified': True}],
        }))
        with patch('console_access.open_console', return_value=1) as check:
            self.deploy()
        self.follow.assert_not_called()
        check.assert_called_once()
        self.assertIn('PLAINTEXT\nbootstrap.servers = broker.local:9092', '\n'.join(self.messages))
        self.assertEqual((self.root / 'signed-create' / 'curl-calls').read_text(), 'called\n')

    def test_unverified_kafka_does_not_hide_console_and_initial_credentials(self):
        from console_access import LOGIN_PATH

        class Terminal:
            interactive = True

            def __call__(_, value):
                self.messages.append(value)

        self.review.update(consoleMode='new', consoleDeploy='IAAS', consoleAccess={'mode': 'public-ssh'})
        (self.root / 'review.json').write_text(json.dumps(self.review))
        (self.root / 'runtime.env').write_text(
            'CONSOLE_INITIAL_USER=admin\nCONSOLE_INITIAL_PASSWORD=example=password\nCONFIG=private-config\n')
        request = {'name': 'demo'}
        (self.root / 'cluster-request.json').write_text(json.dumps(request))
        signed = self.root / 'signed-create'
        signed.mkdir()
        (signed / 'request.json').write_text(json.dumps(request))
        (signed / 'create-response.json').write_text('{"name":"demo","instanceId":"kf-created"}')
        (self.root / 'kafka-connection.json').write_text(json.dumps({
            'name': 'demo', 'instanceId': 'kf-created', 'checkNotes': ['Client tooling missing.'],
            'endpoints': [{'protocol': 'PLAINTEXT', 'bootstrapServers': 'broker.private:9092', 'verified': False}],
        }))
        connection_active = False

        from contextlib import contextmanager

        @contextmanager
        def tunnel(_):
            nonlocal connection_active
            connection_active = True
            try:
                yield 'http://127.0.0.1:18580'
            finally:
                connection_active = False

        def close(_):
            self.assertTrue(connection_active)
            login = next(line for line in self.messages if line.endswith(LOGIN_PATH))
            self.assertRegex(login, r'^http://127\.0\.0\.1:\d+/auth/login$')
            self.assertNotEqual(login, 'http://127.0.0.1:18580' + LOGIN_PATH)
            self.assertNotIn('example=password', '\n'.join(self.messages))
            self.assertIn('CONSOLE_INITIAL_PASSWORD', '\n'.join(self.messages))
            self.assertIn(str(self.root / 'runtime.env'), '\n'.join(self.messages))
            self.assertIn('Press Enter or Ctrl+C to close the local connection. Console and Kafka keep running.', self.messages)
            reopen = next(line for line in self.messages if '--open-console-from' in line)
            self.assertEqual(shlex.split(reopen)[-2:], ['--open-console-from', str(self.root.resolve())])
            sections = ['Deployment result', 'Console login', login, 'Initial username: admin',
                        'Kafka endpoints', 'Deployment files', 'Deployment details', 'Deployment file index',
                        'After deployment', 'Reopen Console', reopen, 'Preview uninstall', 'Temporary Console connection']
            positions = [self.messages.index(title) for title in sections]
            self.assertEqual(positions, sorted(positions))
            path_label = self.messages.index('Deployment details')
            self.assertEqual(self.messages[path_label + 1], str(self.root / 'deployment-details.md'))
            raise KeyboardInterrupt

        with patch('sys.stdin.isatty', return_value=True), patch('console.public_console_tunnel', tunnel), \
                patch('console_access.verify_console_page'), patch('console_access.verify_console_instance'):
            finish_console_delivery(UI(close, Terminal()), self.root, self.review)
            finish_console_delivery(UI(show=self.messages.append), self.root, self.review)
        self.assertFalse(connection_active)
        self.assertNotIn('example=password', '\n'.join(self.messages))
        self.assertIn('Initial username: admin', self.messages)
        self.assertIn('PLAINTEXT\nbootstrap.servers = broker.private:9092', '\n'.join(self.messages))
        self.assertIn('Kafka is running. Client access from this machine is not fully verified.', self.messages)
        output = '\n'.join(self.messages)
        self.assertIn('--cleanup-from', output)
        self.assertNotIn('Client tooling missing.', output)
        details = (self.root / 'deployment-details.md').read_text()
        self.assertIn('Client tooling missing.', details)
        self.assertIn('kafka-broker-api-versions.sh --bootstrap-server broker.private:9092', details)
        self.assertNotIn('example=password', details)
        self.assertNotIn('private-config', details)

    def test_verified_resume_explains_the_reused_console_scope(self):
        self.follow.return_value = False
        self.fake_curl("""printf '{"instanceId":"kf-example","name":"demo"}' > create-response.json
printf 201""")
        with patch('final_deployment.install_console') as install:
            self.deploy('local', 'https://console.example', 'go')
        install.assert_not_called()
        pending = '\n'.join(self.messages)
        self.assertNotIn('Deployment result', pending)
        self.assertIn('--deploy-from', pending)

        self.follow.return_value = True
        self.messages.clear()
        self.deploy()

        output = '\n'.join(self.messages)
        self.assertIn('Deployment result', output)
        self.assertNotIn('Uninstall this deployment', output)
        details = (self.root / 'deployment-details.md').read_text()
        self.assertIn('keeps the reused Console', details)
        command = shlex.split(next(line for line in details.splitlines() if '--cleanup-from' in line))
        self.assertIn('--cleanup-from', command)
        self.assertIn(str(self.root.resolve()), command)
        self.assertNotIn('--deploy-from', output)
        self.assertEqual((self.root / 'signed-create' / 'curl-calls').read_text(), 'called\n')

    def test_verified_deployment_without_console_install_receipt_offers_cluster_only(self):
        self.eks()
        self.follow.return_value = True
        self.fake_curl("""printf '{"instanceId":"kf-example","name":"demo"}' > create-response.json
printf 201""")
        self.deploy('handoff', 'later')
        archive = self.root / 'console-install.tgz'
        # A package from an older wizard has the reviewed files but no target header.
        with tarfile.open(archive) as current:
            names = current.getnames()
        with tarfile.open(archive, 'w:gz') as legacy:
            for name in names:
                legacy.add(self.root / name, arcname=name, recursive=False)
        self.assertNotIn('the Console Pod is Ready, and its data PVC is Bound', '\n'.join(self.messages))
        self.messages.clear()
        self.deploy('installed', 'verified', 'local', 'url', 'https://console.example', 'go')

        self.assertIn('the Console Pod is Ready, and its data PVC is Bound', '\n'.join(self.messages))
        details = (self.root / 'deployment-details.md').read_text()
        command = shlex.split(next(line for line in details.splitlines() if '--cleanup-from' in line))
        self.assertIn('--cleanup-from', command)
        self.assertIn('--cluster-only', command)

    def test_checked_external_ec2_install_only_proceeds_after_explicit_verification(self):
        self.review.update(consoleMode='new', consoleDeploy='IAAS')
        for filename in ('prepare-console-ec2.sh', 'console-devices.json', 'console-tags.json', 'install-console.sh',
                         'runtime.env', 'automq-console-check-mount', 'automq-console.service', 'CONSOLE-INSTALL.txt'):
            (self.root / filename).write_text('fixture')
        self.deploy('handoff', 'later')
        self.assertTrue((self.root / 'console-install.tgz').is_file())
        self.assertNotIn('systemctl is-active automq-console', '\n'.join(self.messages))
        self.messages.clear()
        self.deploy('installed', '', 'later')
        output = '\n'.join(self.messages)
        self.assertIn('systemctl is-active automq-console', output)
        self.assertNotIn('How will you create Kafka cluster demo?', output)
        self.messages.clear()
        self.deploy('installed', 'verified', 'later')
        self.assertIn('How will you create Kafka cluster demo?', self.messages)
        self.assertFalse((self.root / 'console-installed.json').exists())
        record = self.root / 'console-install-verification.json'
        self.assertEqual(record.stat().st_mode & 0o777, 0o600)
        self.messages.clear()
        self.deploy('later')
        self.assertIn('How will you create Kafka cluster demo?', self.messages)
        self.assertNotIn('How will you install AutoMQ Console?', self.messages)
        # A different target cannot reuse the attestation, even with the same archive.
        self.review['environmentId'] = 'env-other'
        self.messages.clear()
        with patch('final_deployment.submit_cluster') as submit:
            self.deploy()
        submit.assert_not_called()
        self.assertIn('does not match this deployment', '\n'.join(self.messages))

    def test_unrelated_or_broken_archive_cannot_enable_external_install_verification(self):
        from final_deployment import pick
        self.eks()
        archive = self.root / 'console-install.tgz'
        for broken in (True, False):
            with self.subTest(broken=broken):
                if broken:
                    archive.write_bytes(b'not a tar')
                else:
                    with tarfile.open(archive, 'w:gz') as bundle:
                        bundle.add(self.root / 'CONSOLE-INSTALL.md', arcname='CONSOLE-INSTALL.md')
                with patch('final_deployment.pick', wraps=pick) as menus:
                    self.deploy('later')
                options = dict(menus.call_args.args[2])
                self.assertNotIn('installed', options)

        self.deploy('handoff', 'later')
        self.review['environmentId'] = 'another-environment'
        with patch('final_deployment.pick', wraps=pick) as menus:
            self.deploy('later')
        self.assertNotIn('installed', dict(menus.call_args.args[2]))
        self.review['environmentId'] = 'env-test'
        (self.root / 'console-values.json').write_text('values for another deployment')
        with patch('final_deployment.pick', wraps=pick) as menus:
            self.deploy('later')
        self.assertNotIn('installed', dict(menus.call_args.args[2]))

    def test_install_failure_reports_safe_stage_and_launch_record_without_rerunning(self):
        from final_deployment import install_console
        from i18n import tr
        from wizard_diagnostics import diagnostic_session

        cases = (
            ('ssh: connect to host fixture port 22: Connection refused\n'
             'The SSH step could not prepare a private installation directory on fixture.', 'console-ssh-refused'),
            ('ssh: connect to host fixture port 22: Connection timed out', 'console-ssh-network'),
            ('Host key verification failed.', 'console-ssh-host-key'),
            ('Permission denied (publickey).', 'console-ssh-authentication'),
            ('Console SSH readiness failed: SSH authentication rejected.', 'console-ssh-authentication'),
            ('Console SSH readiness deadline elapsed.', 'console-ssh-readiness-timeout'),
            ('Console SSH readiness cancelled.', 'console-ssh-readiness-cancelled'),
            ('Console SSH readiness could not be confirmed; unknown connection failure.', 'console-ssh-readiness-unknown'),
            ('EC2 has not confirmed that the recorded Console instance is running.', 'console-ec2-startup'),
            ('The SSH step could not prepare a private installation directory on fixture.', 'console-ssh-initialization'),
            ('Copying the installation files did not complete.', 'console-ssh-copy'),
            ('Connection refused by application\nConsole installation on fixture did not finish.', 'console-remote-install'),
            ('Unknown synthetic failure', 'console-install-unknown'),
        )
        self.review.update(consoleMode='new', consoleDeploy='IAAS',
                           consoleAccess={'mode': 'public-ssh', 'sourceCidr': '192.0.2.1/32'},
                           configurationSummary={'consoleKeyPairGenerated': True})
        (self.root / 'console-launch.json').write_text(json.dumps({'InstanceId': 'i-01234567'}))
        for language in ('en', 'zh-CN'):
            for message, code in cases:
                with self.subTest(language=language, code=code), use_language(language), diagnostic_session() as report:
                    report.start(self.root, 'fixture')
                    lines = []
                    ui = UI(lambda _: 'later', lines.append)
                    with patch('final_deployment.run', side_effect=PreparationError(message + '\nPRIVATE_SYNTHETIC_DATA')) as run:
                        self.assertFalse(install_console(ui, self.root, self.review, start_local=True))
                    run.assert_called_once()
                    output = '\n'.join(lines)
                    self.assertIn(tr('Diagnostic code: {0}', code), output)
                    self.assertIn(tr('An EC2 instance ID is saved in console-launch.json. This is a launch record, not proof that SSH or Console is ready.'), output)
                    self.assertNotIn('PRIVATE_SYNTHETIC_DATA', output)
        log = (self.root / 'automq-diagnostics.jsonl').read_text()
        self.assertNotIn('PRIVATE_SYNTHETIC_DATA', log)
        for _, code in cases:
            self.assertIn(code, log)

    def test_eks_install_readiness_does_not_claim_release_failed_or_retry(self):
        from final_deployment import install_console

        self.eks()
        for message, code in (
            ('Helm did not confirm that Console is ready.', 'console-eks-readiness'),
            ('The Console StatefulSet rollout did not finish.', 'console-eks-readiness'),
            ('Helm could not install the reviewed Console release.', 'console-eks-install'),
        ):
            with self.subTest(code=code):
                lines = []
                with patch('final_deployment.run', side_effect=PreparationError(message + ' PRIVATE_SYNTHETIC_DATA')) as run, \
                     patch('final_deployment.local_eks_route', return_value=None):
                    self.assertFalse(install_console(UI(lambda _: 'later', lines.append), self.root, self.review, start_local=True))
                run.assert_called_once()
                self.assertIn('Diagnostic code: ' + code, '\n'.join(lines))
                self.assertNotIn('PRIVATE_SYNTHETIC_DATA', '\n'.join(lines))

    def test_local_installer_exit_zero_without_completion_receipt_cannot_continue(self):
        from final_deployment import install_console
        self.eks()
        answers = iter(['local', 'later'])
        ui = UI(lambda _: next(answers), self.messages.append)
        with patch('final_deployment.run') as script, patch('final_deployment.local_eks_route', return_value=None):
            self.assertFalse(install_console(ui, self.root, self.review))
        script.assert_called_once()
        self.assertFalse((self.root / 'console-eks.uid').exists())
        self.assertNotIn('Console installation completed.', '\n'.join(self.messages))

    def test_invalid_console_install_success_records_pause_without_installation_or_kafka_submission(self):
        for mode, marker, invalid in [
            ('K8S', 'console-eks.uid', 'oops'),
            ('IAAS', 'console-installed.json', '{}'),
        ]:
            with self.subTest(mode=mode):
                self.review.update(consoleMode='new', consoleDeploy=mode, deployType=mode, eks='target',
                                   consoleEksArn='arn:aws:eks:us-east-1:123456789012:cluster/target')
                (self.root / marker).write_text(invalid)
                self.messages.clear()
                with patch('final_deployment.install_console') as install, patch('final_deployment.submit_cluster') as submit:
                    self.deploy()
                install.assert_not_called()
                submit.assert_not_called()
                self.assertIn(marker, '\n'.join(self.messages))

    def test_timeout_keeps_ambiguous_outcome_across_resume(self):
        self.fake_curl('printf 000; echo private-transport-detail >&2; exit 28')
        self.deploy('local', 'https://console.example', 'go')
        initial = '\n'.join(self.messages)
        self.assertIn('Creation of Kafka cluster demo has not been confirmed', initial)
        self.assertIn('target Console', initial)
        self.assertIn('matching receipt', initial)
        self.assertNotIn('private-transport-detail', initial)
        self.messages.clear()
        self.deploy()
        self.assertTrue((self.root / 'signed-create/.create-attempt').is_dir())
        self.assertFalse((self.root / 'signed-create-2').exists())
        self.assertEqual((self.root / 'signed-create/curl-calls').read_text(), 'called\n')
        self.assertIn('may already have reached Console', '\n'.join(self.messages))

    def test_receipt_for_another_request_with_same_name_keeps_submission_on_hold(self):
        self.fake_curl('printf 000; exit 28')
        self.deploy('local', 'https://console.example', 'go')
        signed = self.root / 'signed-create'
        (signed / 'request.json').write_text('{"name":"demo","spec":{"vpc":"vpc-other"}}')
        (signed / 'create-response.json').write_text('{"name":"demo","instanceId":"kf-other"}')
        self.messages.clear()
        self.deploy()
        self.follow.assert_not_called()
        self.assertFalse((self.root / 'signed-create-2').exists())
        self.assertIn('matching receipt', '\n'.join(self.messages))

    def test_returned_receipt_must_be_readable_and_match_the_reviewed_request(self):
        self.deploy('later')
        signed = self.root / 'signed-create'
        signed.mkdir()
        receipt = signed / 'create-response.json'
        (signed / 'request.json').write_text('{"name":"demo","spec":{"vpc":"vpc-other"}}')
        for contents, reason in [('{incomplete', 'could not read the returned create-response.json'),
                                 ('{"name":"demo","instanceId":"kf-other"}', 'does not match this deployment')]:
            with self.subTest(reason=reason):
                receipt.write_text(contents)
                self.messages.clear()
                self.assertFalse(await_returned_receipt(UI(show=self.messages.append), self.root, self.review, signed))
                self.assertIn(reason, '\n'.join(self.messages))
        self.follow.assert_not_called()

    def test_resume_stops_when_two_different_cluster_ids_match_the_reviewed_request(self):
        self.deploy('later')
        for suffix, cluster_id in [('', 'kf-first'), ('-2', 'kf-second')]:
            signed = self.root / ('signed-create' + suffix)
            signed.mkdir()
            shutil.copyfile(self.root / 'cluster-request.json', signed / 'request.json')
            (signed / 'create-response.json').write_text(json.dumps({'name': 'demo', 'instanceId': cluster_id}))
        self.messages.clear()
        self.deploy()
        self.follow.assert_not_called()
        self.assertFalse((self.root / 'signed-create-3').exists())
        self.assertIn('more than one Kafka cluster ID', '\n'.join(self.messages))

    def test_invalid_console_port_never_marks_a_submission_attempt(self):
        self.deploy('local', 'https://console.example:65536', 'later')
        self.assertIn('a port from 1 to 65535', '\n'.join(self.messages))
        self.assertFalse((self.root / 'signed-create').exists())
        self.follow.assert_not_called()

    def test_signing_rejects_malformed_request_spec_and_credentials_before_export(self):
        request = self.root / 'cluster-request.json'
        credentials = self.root / 'cmp-credentials.json'
        signed = self.root / 'signed-create'
        request.write_text('{"name":"demo","spec":["malformed"]}')
        with self.assertRaisesRegex(ValueError, 'request spec must be a JSON object'):
            generate_bundle('https://console.example', request, credentials, signed)
        request.write_text('{"name":"demo"}')
        credentials.write_text('["malformed"]')
        with self.assertRaisesRegex(ValueError, 'credentials file must contain a JSON object'):
            generate_bundle('https://console.example', request, credentials, signed)
        self.assertFalse(signed.exists())

    def test_preparation_plan_for_another_account_does_not_run(self):
        plan = {'roles': [], 'region': 'us-east-1', 'account': '999999999999'}
        (self.prep / PLAN_FILE).write_text(json.dumps(plan))
        (self.prep / RESULT_FILE).write_text(json.dumps(receipt_for(plan)))
        with patch('final_deployment.prepare_permissions') as prepare, patch('final_deployment.install_console') as install:
            self.deploy()
        self.assertIn('preparation plan targets another AWS account', '\n'.join(self.messages))
        prepare.assert_not_called()
        install.assert_not_called()
        self.follow.assert_not_called()

    def test_denied_account_requires_the_sender_to_correct_access(self):
        self.fake_curl("""printf '{"message":"Forbidden"}' > create-response.json
printf 403; exit 22""")
        self.deploy('local', 'https://console.example', 'go', 'later')
        self.assertIn('Sign again after correcting access.', '\n'.join(self.messages))
        self.assertFalse((self.root / 'signed-create-2').exists())

    def test_unauthenticated_request_explains_which_credentials_to_check(self):
        self.fake_curl("""printf '{"message":"Unauthorized"}' > create-response.json
printf 401; exit 22""")
        self.deploy('local', 'https://console.example', 'go', 'later')
        output = '\n'.join(self.messages)
        self.assertIn('Console could not authenticate the request for Kafka cluster demo (HTTP 401)', output)
        self.assertIn('cmp-credentials.json on this machine', output)
        self.assertFalse((self.root / 'signed-create/.create-attempt').exists())
        self.assertFalse((self.root / 'signed-create-2').exists())

    def test_copy_confirms_only_after_the_command_reaches_the_clipboard_tool(self):
        self.tool('pbcopy', 'cat > "$CLIPBOARD_CAPTURE"')
        captured = self.root / 'clipboard'
        env = dict(CLIPBOARD_CAPTURE=str(captured), SSH_TTY='', SSH_CONNECTION='')
        with patch('final_deployment.sys.platform', 'darwin'), patch.dict(os.environ, env):
            self.deploy('handoff', 'https://reachable.example', 'copy', 'later')
        self.assertEqual(captured.read_text(), received_script_command('create-cluster.sh'))
        self.assertIn('Submission command copied to the clipboard.', self.messages)

    def test_failed_copy_keeps_command_available(self):
        self.tool('pbcopy', 'exit 1')
        with patch('final_deployment.sys.platform', 'darwin'), patch.dict(os.environ, SSH_TTY='', SSH_CONNECTION=''):
            self.deploy('handoff', 'https://reachable.example', 'copy', 'later')
        self.assertIn(received_script_command('create-cluster.sh'), self.messages)
        self.assertIn('Clipboard unavailable in this terminal.', '\n'.join(self.messages))
        self.assertNotIn('Submission command copied to the clipboard.', self.messages)

    def test_recipient_submits_with_one_command_and_no_credentials(self):
        self.deploy('handoff', 'http://10.0.1.25:8080', 'go', 'later')
        signed = self.root / 'signed-create'
        command = received_script_command('create-cluster.sh')
        self.assertIn(command, self.messages)
        self.assertIn('http://10.0.1.25:8080/api/v1/system/metadata', (signed / 'metadata.curl').read_text())
        with tempfile.TemporaryDirectory() as target:
            received = shutil.copytree(signed, Path(target) / 'relocated signing folder')
            self.assertIn('Credential=demoAK/', (received / 'request.curl').read_text())
            self.assertFalse((received / 'cmp-credentials.json').exists())
            self.fake_curl("""printf '{"name":"demo","instanceId":"kf-recipient"}' > create-response.json
printf 201""")
            script = received / 'create-cluster.sh'
            bad = subprocess.run(shlex.split(command), cwd=received, input=script.name + '\n',
                                 text=True, capture_output=True)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn('Script not found', bad.stderr)
            self.assertFalse((received / 'create-response.json').exists())
            subprocess.run(shlex.split(command), cwd=self.tools, input=str(script) + '\n', text=True, check=True)
            shutil.copyfile(received / 'create-response.json', signed / 'create-response.json')
        self.deploy()
        self.assertIn('kf-recipient', '\n'.join(self.messages))

    def test_local_existing_console_reads_metadata_before_sending_to_http_ip(self):
        from cmp_sign import METADATA_PATH, console_requirements

        address = 'http://10.0.1.25:8080'
        self.fake_curl("""printf '{"name":"demo","instanceId":"kf-local"}' > create-response.json
printf 201""")
        self.follow.return_value = False
        with patch('final_deployment.wait_for_console_metadata') as check:
            self.deploy('local', address, mode=None)
        request = json.loads((self.root / 'cluster-request.json').read_text())
        check.assert_called_once_with(
            unittest.mock.ANY, address, ('demoAK', 'demoSK'),
            console_requirements(request, self.review), new_console=False, direct=False)
        signed = self.root / 'signed-create'
        self.assertIn(address + METADATA_PATH, (signed / 'metadata.curl').read_text())
        self.assertNotIn('noproxy', (signed / 'metadata.curl').read_text())
        self.assertEqual(self.follow.call_args.args[2], address)
        self.assertNotIn('How will you open Console?', self.messages)

    def test_network_failure_can_sign_for_a_different_submission_machine(self):
        self.fake_curl('printf 000; exit 7')
        self.deploy('local', 'https://unreachable.example', 'go',
                    'handoff', 'https://reachable.example', 'go', 'later')
        signed = self.root / 'signed-create-2'
        self.assertIn('reachable.example', (signed / 'request.curl').read_text())
        self.assertNotIn('demoSK', (signed / 'request.curl').read_text())
        self.assertFalse((signed / 'curl-calls').exists())
        self.assertIn(received_script_command('create-cluster.sh'), self.messages)

    def test_local_submission_rejects_console_on_another_platform_before_post(self):
        self.fake_curl('touch post-must-not-run', metadata={'instancePlatform': 'K8S'})
        self.deploy('local', 'https://console.example', 'go', 'later')
        signed = self.root / 'signed-create'
        self.assertIn('Kafka requires Console on EC2', '\n'.join(self.messages))
        self.assertEqual((signed / 'create-rejected').read_text().strip(), 'console-target')
        self.assertFalse((signed / 'curl-calls').exists())
        self.assertFalse((signed / '.create-attempt').exists())

    def test_colleague_submission_rejects_console_in_another_environment_before_post(self):
        self.fake_curl('touch post-must-not-run', metadata={'environmentId': 'env-other'})
        self.deploy('handoff', 'https://console.example', 'go', 'later')
        signed = self.root / 'signed-create'
        result = subprocess.run(['bash', str(signed / 'create-cluster.sh')], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('does not match the reviewed AWS account, region, VPC and environment', result.stderr)
        self.assertFalse((signed / 'curl-calls').exists())

    def test_reused_eks_console_requires_confirmation_of_host_cluster(self):
        self.review.update(deployType='K8S', eks='kafka-eks')
        self.deploy('handoff', 'https://console.example', 'yes', 'go', 'later')
        self.assertIn('kafka-eks, the same EKS cluster as Kafka', '\n'.join(self.messages))
        self.assertIn('/api/v1/system/metadata', (self.root / 'signed-create/metadata.curl').read_text())

    def test_historical_mixed_platform_plan_refuses_work_but_resumes_an_accepted_cluster(self):
        self.review.update(consoleMode='new', consoleDeploy='IAAS', deployType='K8S', eks='kafka-eks')
        (self.prep / RESULT_FILE).unlink()
        self.deploy()
        self.assertIn('uses different Console and Kafka platforms', '\n'.join(self.messages))
        self.assertFalse((self.root / 'signed-create').exists())
        signed = self.root / 'signed-create'
        signed.mkdir()
        shutil.copyfile(self.root / 'cluster-request.json', signed / 'request.json')
        (signed / 'create-target.json').write_text('{"consoleUrl":"https://existing.example"}')
        (signed / 'create-response.json').write_text('{"instanceId":"kf-example","name":"demo"}')
        self.follow.return_value = True
        self.deploy()
        self.assertEqual(self.follow.call_args.args[2], 'https://existing.example')

    def test_new_eks_console_must_be_in_the_selected_kafka_cluster(self):
        self.eks()
        self.review['consoleEksArn'] = self.review['consoleEksArn'].replace('test-eks', 'another-eks')
        self.deploy()
        self.assertIn('different EKS clusters', '\n'.join(self.messages))
        self.assertFalse((self.root / 'signed-create').exists())

    def eks(self):
        arn = 'arn:aws:eks:us-east-1:123456789012:cluster/test-eks'
        self.review.update(consoleMode='new', consoleDeploy='K8S', deployType='K8S', consoleEksArn=arn, eks='test-eks')
        self.tool('aws', 'if [[ "$*" == *describe-cluster* ]]; then echo ' + arn + '; fi')
        for name in ['console-secret.json', 'console-values.json', 'console-storageclass.json',
                     'CONSOLE-INSTALL.md', 'access-console.sh']:
            (self.root / name).write_text('fixture')
        (self.root / 'console-chart').mkdir()
        self.tool('kubectl', f'''
echo "$*" >> calls
if [[ "$*" == *"create -f console-secret.json"* && ! -e grant ]]; then echo Forbidden >&2; exit 1; fi
printf {self.console_uid}''')
        self.tool('helm', 'echo "$*" >> calls')
        # An older bundle with reviewed manifests and a manual installer.
        (self.root / 'install-console-eks.sh').write_text('# legacy manual install\n')

    def test_eks_local_partial_install_handoff_and_resume(self):
        self.eks()
        self.tool('helm', 'test "$NO_PROXY" = routed.fixture || exit 1; echo "$*" >> calls')
        with patch('final_deployment.local_eks_route', return_value={**os.environ, 'NO_PROXY': 'routed.fixture'}) as route:
            self.deploy('local', 'handoff', 'later')
        route.assert_called_once_with(self.review['consoleEksArn'])
        self.tool('helm', 'echo "$*" >> calls')
        installer = self.root / 'deploy-console-eks.sh'
        self.assertIn(shlex.join(['bash', str(installer.resolve())]), self.messages)
        self.assertIn(received_script_command(installer.name), self.messages)
        with tarfile.open(self.root / 'console-install.tgz') as archive:
            names = archive.getnames()
            self.assertIn('deploy-console-eks.sh', names)
            self.assertIn('console-storageclass.json.uid', names)
            self.assertNotIn('cmp-credentials.json', names)
            self.assertNotIn('cluster-request.json', names)
        self.assertIn('An installation operation was denied.', '\n'.join(self.messages))
        self.assertIn('Kafka submission is paused.', '\n'.join(self.messages))
        (self.root / 'grant').touch()
        self.deploy('local', 'later')
        self.assertEqual((self.root / 'console-eks.uid').read_text(), self.console_uid)
        calls = (self.root / 'calls').read_text()
        self.assertEqual(calls.count('create -f console-storageclass.json'), 1)
        self.assertEqual(calls.count(' install automq-console'), 1)
        self.messages.clear()
        self.deploy('later')
        self.assertIn('How will you create Kafka cluster demo?', self.messages)
        self.assertNotIn('How will you install AutoMQ Console?', self.messages)
        self.assertEqual((self.root / 'calls').read_text(), calls)

    def test_eks_install_reveals_read_only_checks_only_on_request(self):
        self.eks()
        self.deploy('local', 'later')
        output = '\n'.join(self.messages)
        self.assertIn('Console installation failed on', output)
        self.assertIn('An installation operation was denied.', output)
        self.assertIn('How to continue', output)
        self.assertNotIn('get pvc,pods', output)
        self.messages.clear()
        self.deploy('local', 'details', 'later')
        output = '\n'.join(self.messages)
        self.assertIn('Check details', output)
        self.assertIn('status automq-console -n automq-console', output)
        self.assertIn('get pvc,pods', output)
        self.assertFalse((self.root / 'signed-create').exists())

    def test_eks_install_rejects_a_different_account_before_creating_resources(self):
        self.eks()
        self.tool('aws', 'echo arn:aws:eks:us-east-1:000000000000:cluster/test-eks')
        installer = eks_install_entry(self.root, self.review['region'],
                                      {'name': 'test-eks', 'arn': self.review['consoleEksArn']})
        result = subprocess.run(['bash', str(installer)], text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('another EKS cluster', result.stderr)
        self.assertFalse((self.root / 'calls').exists())

    def test_eks_installer_reports_secret_creation_denial_without_raw_tool_output(self):
        self.eks()
        self.tool('kubectl', '''
if [[ "$*" == *"create -f console-secret.json"* ]]; then
    echo "Forbidden: private-fixture-detail" >&2
    exit 7
fi
printf uid123''')
        installer = eks_install_entry(self.root, self.review['region'],
                                      {'name': 'test-eks', 'arn': self.review['consoleEksArn']})
        result = subprocess.run(['bash', str(installer)], text=True, capture_output=True)
        self.assertEqual(result.returncode, 7)
        self.assertIn('while creating console-secret.json', result.stderr)
        self.assertNotIn('private-fixture-detail', result.stderr)
        self.assertTrue((self.root / 'console-storageclass.json.uid').is_file())
        self.assertFalse((self.root / 'console-secret.json.uid').exists())

    def test_eks_handoff_discovers_target_without_asking_for_a_url(self):
        self.eks()
        (self.root / 'console-eks.uid').write_text(self.console_uid)
        self.deploy('handoff', 'tunnel', 'go', 'later')
        signed = self.root / 'signed-create'
        self.assertNotIn('automaticEksCheck', json.loads((signed / 'create-target.json').read_text()))
        self.assertIn('127.0.0.1:8080/api/v1/instances', (signed / 'request.curl').read_text())
        runner = ['bash', str(signed / 'create-cluster.sh')]
        self.tool('kubectl', 'echo "address already in use" >&2; exit 1')
        self.fake_curl("""[[ "$*" == *"127.0.0.1:8080:127.0.0.1:45821"* ]] || exit 2
printf '{"name":"demo","instanceId":"kf-demo"}' > create-response.json
printf 201""")
        failure = subprocess.run(runner, capture_output=True, text=True)
        self.assertNotEqual(failure.returncode, 0)
        self.assertIn('address already in use', failure.stderr)
        self.assertFalse((signed / 'curl-calls').exists())
        self.tool('kubectl', 'echo "Forwarding from 127.0.0.1:45821 -> 80"; exec sleep 30')
        subprocess.run(runner, check=True, stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        self.assertTrue((signed / 'create-response.json').exists())

    def test_local_eks_submission_authorizes_automatic_check_now_and_on_resume(self):
        self.eks()
        (self.root / 'console-eks.uid').write_text(self.console_uid)
        self.fake_curl("""printf '{"instanceId":"kf-example","name":"demo"}' > create-response.json
printf 201""")
        self.follow.return_value = False
        with patch('final_deployment.console_tunnel', side_effect=lambda _: nullcontext('http://127.0.0.1:18080')):
            self.deploy('local', 'tunnel', 'go')
            self.deploy()
        signed = self.root / 'signed-create'
        target = json.loads((signed / 'create-target.json').read_text())
        self.assertTrue(target['automaticEksCheck'])
        self.assertNotIn('localExecution', target)
        self.assertEqual([call.kwargs['automatic_eks_check'] for call in self.follow.call_args_list], [True, True])
        self.assertEqual((signed / 'curl-calls').read_text(), 'called\n')

    def test_ec2_handoff_offers_recorded_private_ip(self):
        self.review.update(consoleMode='new', consoleDeploy='IAAS')
        launch = json.dumps({'InstanceId': 'i-0123456789abcdef0', 'PrivateIp': '10.1.2.3',
                             'DataVolumeId': 'vol-0123456789abcdef0'})
        (self.root / 'console-installed.json').write_text(launch)
        (self.root / 'console-launch.json').write_text(launch)
        self.deploy('handoff', '', 'go', 'later')
        self.assertIn('http://10.1.2.3:8080/api/v1/instances',
                      (self.root / 'signed-create/request.curl').read_text())

    def test_port_forward_closes_when_the_user_leaves(self):
        arn = 'arn:aws:eks:us-east-1:123456789012:cluster/test-eks'
        (self.root / 'review.json').write_text(json.dumps({'consoleEksArn': arn}))
        (self.root / 'access-console.sh').write_text('test "$NO_PROXY" = routed.fixture || exit 1\necho "Forwarding from 127.0.0.1:45821 -> 80"\nexec sleep 30\n')
        with patch('final_deployment.local_eks_route', return_value={**os.environ, 'NO_PROXY': 'routed.fixture'}) as route:
            with console_tunnel(self.root) as url:
                self.assertEqual(url, 'http://127.0.0.1:45821')
        route.assert_called_once_with(arn)

    def test_ec2_install_resumes_from_the_recorded_instance(self):
        self.review.update(consoleMode='new', consoleDeploy='IAAS')
        launch = '{"InstanceId":"i-0123456789abcdef0","PrivateIp":"10.1.2.3","DataVolumeId":"vol-0123456789abcdef0"}'
        (self.root / 'console-launch.json').write_text(launch)
        self.tool('aws', f'''case "$*" in
  *get-caller-identity*) echo 123456789012;;
  *describe-instances*) echo '{launch}';;
esac''')
        self.tool('ssh', '''if [[ "$*" == *mktemp* ]]; then echo automq-install.ABC123; fi
echo "$*" >> ssh-calls''')
        self.tool('scp', 'echo "$*" >> ssh-calls')
        ec2_install_entry(self.root, self.review['region'], self.review['account'])
        self.deploy('local', '', 'later')
        self.assertIn("bash install-console.sh 'vol-0123456789abcdef0'", (self.root / 'ssh-calls').read_text())
        self.assertEqual(json.loads((self.root / 'console-installed.json').read_text()), json.loads(launch))
        self.messages.clear()
        self.deploy('later')
        self.assertIn('How will you create Kafka cluster demo?', self.messages)
        self.assertNotIn('How will you install AutoMQ Console?', self.messages)

    def test_ec2_installer_waits_for_ssh_before_installing_and_stops_on_terminal_errors(self):
        # Exercise the real generated entry with local stub tools only.
        for public in (False, True):
            for failure in ('waiter', 'unknown', 'authentication', 'host-key', 'ready', 'delayed'):
                with self.subTest(public=public, failure=failure):
                    launch = {'InstanceId': 'i-0123456789abcdef0',
                              'PrivateIp': '10.1.2.3', 'PublicIp': '192.0.2.44',
                              'DataVolumeId': 'vol-0123456789abcdef0'}
                    receipt = self.root / 'console-launch.json'
                    receipt.write_text(json.dumps(launch))
                    installed = self.root / 'console-installed.json'
                    installed.unlink(missing_ok=True)
                    events = self.root / 'install-events'
                    events.write_text('')
                    wait_exit = 255 if failure == 'waiter' else 0
                    self.tool('aws', f'''case "$2" in
  get-caller-identity) echo 123456789012;;
  wait) [[ "$*" == "ec2 wait --region us-east-1 --no-cli-pager instance-running --instance-ids {launch['InstanceId']}" ]] || exit 98
        echo wait >> install-events; exit {wait_exit};;
  describe-instances) [[ " $* " == *" --instance-ids {launch['InstanceId']} "* ]] || exit 98
        echo describe >> install-events; echo '{json.dumps(launch)}';;
  *) echo unexpected-aws >> install-events; exit 98;;
esac''')
                    message = {'waiter': 'unexpected SSH call',
                               'unknown': 'unclassified PRIVATE_SYNTHETIC_DATA',
                               'authentication': 'Permission denied (publickey). PRIVATE_SYNTHETIC_DATA',
                               'host-key': 'Host key verification failed. PRIVATE_SYNTHETIC_DATA',
                               'ready': '', 'delayed': ''}[failure]
                    address = launch['PublicIp' if public else 'PrivateIp']
                    check_options = '[[ " $* " == *" -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=.console-known-hosts "* ]]' if public else '[[ "$*" != *StrictHostKeyChecking* ]]'
                    check_options += ' || exit 98'
                    pending = (f'if [[ $(grep -c "^probe$" install-events) == 1 ]]; then echo "ssh: connect to host {address} port 22: Connection refused" >&2; exit 255; fi'
                               if failure == 'delayed' else ':')
                    ready = failure in ('ready', 'delayed')
                    self.tool('ssh', f'''[[ " $* " == *" ec2-user@{address} "* && " $* " == *" -o ConnectTimeout=10 "* ]] || exit 98
{check_options}
case "${{@: -1}}" in
  true) echo probe >> install-events
        {pending}
        echo {shlex.quote(message)} >&2; exit {0 if ready else 255};;
  *mktemp*) echo mkdir >> install-events; echo automq-install.ABC123;;
  *install-console.sh*) echo install >> install-events;;
  *) echo unexpected-ssh >> install-events; exit 98;;
esac''')
                    self.tool('scp', 'echo copy >> install-events')
                    installer = ec2_install_entry(self.root, 'us-east-1', '123456789012', public=public)
                    result = subprocess.run(['bash', str(installer)], text=True, capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, 0 if ready else 255 if failure == 'waiter' else 1, result.stderr)
                    expected = ['wait'] if failure == 'waiter' else ['wait', 'describe', 'probe']
                    if failure == 'delayed':
                        expected.append('probe')
                    if ready:
                        expected += ['mkdir', 'copy', 'install']
                    self.assertEqual(events.read_text().splitlines(), expected)
                    self.assertEqual(json.loads(receipt.read_text()), launch)
                    self.assertEqual(installed.exists(), ready)
                    self.assertNotIn('PRIVATE_SYNTHETIC_DATA', result.stderr)
                    if failure == 'waiter':
                        self.assertIn('instance is running', result.stderr)
                    elif failure == 'unknown':
                        self.assertIn('unknown connection failure', result.stderr)
                    elif failure == 'authentication':
                        self.assertIn('SSH authentication rejected', result.stderr)
                    elif failure == 'host-key':
                        self.assertIn('host key verification failed', result.stderr)

    def test_ec2_install_stops_on_an_invalid_launch_receipt(self):
        launch = self.root / 'console-launch.json'
        raw = 'private-fixture-detail'
        launch.write_text(raw)
        self.tool('aws', 'echo 123456789012')
        installer = ec2_install_entry(self.root, 'us-east-1', '123456789012')
        result = subprocess.run(['bash', str(installer)], text=True, capture_output=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn('Restore the launch receipt from this deployment', result.stderr)
        self.assertNotIn(raw, result.stderr)
        self.assertEqual(launch.read_text(), raw)

    def test_console_group_creation_retries_only_the_missing_rules(self):
        self.tool('aws', """exec python3 - "$@" <<'PY'
import json
import sys
from pathlib import Path
args = sys.argv[1:]
path = Path('group.json')
action = args[1]
def arg(label): return args[args.index(label) + 1]
if action == 'get-caller-identity':
    print(json.dumps({'Account': '123456789012'}))
elif action == 'describe-security-groups':
    print(json.dumps({'SecurityGroups': [json.loads(path.read_text())] if path.exists() else []}))
elif action == 'create-security-group':
    assert not path.exists()
    path.write_text(json.dumps({'GroupId': 'sg-0123', 'GroupName': arg('--group-name'),
                               'VpcId': arg('--vpc-id'), 'Tags': json.loads(arg('--tag-specifications'))[0]['Tags'],
                               'IpPermissions': []}))
elif action == 'authorize-security-group-ingress':
    group = json.loads(path.read_text())
    port = int(arg('--port'))
    assert port not in {rule['FromPort'] for rule in group['IpPermissions']}
    group['IpPermissions'].append({'IpProtocol': 'tcp', 'FromPort': port, 'ToPort': port,
                                 'IpRanges': [{'CidrIp': arg('--cidr')}]})
    path.write_text(json.dumps(group))
else:
    sys.exit(2)
PY""")
        for flags, source, ports in (({}, '10.20.0.0/24', [22, 8080]),
                                     ({'PublicSSH': True}, '8.8.4.4/32', [22]),
                                     ({'PublicSSH': True, 'PublicHTTP': True}, '8.8.4.4/32', [22, 8080]),
                                     ({'PublicSSH': True, 'PublicHTTPS': True}, '8.8.4.4/32', [22, 443])):
            with self.subTest(flags=flags):
                plan = {'GroupName': 'console-setup-demo', 'VpcId': 'vpc-123', 'SourceCidr': source, **flags}
                write_console_group_preparation(self.root, 'us-east-1', '123456789012', plan, 'demo')
                command = ['bash', str(self.root / PREPARE_CONSOLE_GROUP)]
                group_file = self.root / 'group.json'
                self.assertEqual(subprocess.check_output(command, text=True).strip(), 'sg-0123')
                group = json.loads(group_file.read_text())
                self.assertEqual([rule['FromPort'] for rule in group['IpPermissions']], ports)
                self.assertTrue(all(rule['IpRanges'] == [{'CidrIp': source}] for rule in group['IpPermissions']))
                self.assertEqual(subprocess.check_output(command, text=True).strip(), 'sg-0123')
                group['IpPermissions'][0]['IpRanges'] = [{'CidrIp': '0.0.0.0/0'}]
                group_file.write_text(json.dumps(group))
                result = subprocess.run(command, capture_output=True, text=True)
                self.assertEqual(result.returncode, 1)
                self.assertIn('unexpected inbound rules', result.stderr)
                group_file.unlink()
        for source in ('8.8.4.0/24', '10.0.0.1/32', '0.0.0.0/0'):
            plan = {'GroupName': 'console-setup-demo', 'VpcId': 'vpc-123', 'SourceCidr': source,
                    'PublicSSH': True, 'PublicHTTP': True}
            write_console_group_preparation(self.root, 'us-east-1', '123456789012', plan, 'demo')
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn('valid management source', result.stderr)
            self.assertFalse(group_file.exists())

    def test_public_console_tunnel_binds_only_to_loopback_and_uses_the_public_ip(self):
        (self.root / 'console-launch.json').write_text(json.dumps({'PublicIp': '8.8.4.4'}))
        (self.root / CONSOLE_SSH_KEY).write_text('fixture')
        self.tool('ssh', """while (( $# )); do
  if [[ "$1" == '-L' ]]; then
    shift
    [[ "$1" =~ ^127[.]0[.]0[.]1:([0-9]+):127[.]0[.]0[.]1:8080$ ]]
    port="${BASH_REMATCH[1]}"
  fi
  if (( $# == 1 )); then [[ "$1" == 'ec2-user@8.8.4.4' ]]; fi
  shift
done
echo "debug1: Local forwarding listening on 127.0.0.1 port $port."
sleep 15
""")
        with public_console_tunnel(self.root) as origin:
            self.assertRegex(origin, r'^http://127[.]0[.]0[.]1:\d+$')

    def test_public_ec2_bundle_uses_the_generated_group_and_public_address(self):
        self.check_public_ec2_bundle('public-ssh')

    def test_public_https_bundle_includes_private_tls_material_and_dns_instructions(self):
        self.check_public_ec2_bundle('public-https')

    def test_public_http_bundle_includes_the_direct_login_address(self):
        self.check_public_ec2_bundle('public-http')

    def check_public_ec2_bundle(self, mode):
        from console import CONSOLE_HTTPS_FILES

        https = mode == 'public-https'
        group = {'CreateAtInstall': True, 'GroupName': 'automq-console-demo-sg',
                 'VpcId': 'vpc-123', 'SourceCidr': '8.8.4.4/32', 'PublicSSH': True}
        access = {'mode': mode, 'sourceCidr': group['SourceCidr']}
        state = fixture()
        if https:
            group['PublicHTTPS'] = True
            access['origin'] = 'https://console.example.com'
            state['console_https_tls'] = {'host': 'console.example.com', 'chain': 'fixture-chain', 'key': 'fixture-key'}
        if mode == 'public-http':
            group['PublicHTTP'] = True
        state['home'].update(image='console:fixture', config='fixture')
        state.update(console_web_access=access, console_key_pair={'KeyName': 'automq-console-demo', 'CreateAtInstall': True},
                     console_config={'security_group': group, 'key_name': 'automq-console-demo',
                                     'ami': {'ImageId': 'ami-123', 'RootDeviceName': '/dev/xvda'}, 'password': 'fixture'},
                     console_role_profile={'Arn': 'arn:aws:iam::123456789012:instance-profile/fixture'},
                     api_credentials={'accessKey': 'fixture', 'secretKey': 'fixture'})
        self.review.update(consoleMode='new', consoleDeploy='IAAS', consoleAccess=access,
                           configurationSummary={'consoleKeyPairGenerated': True, 'consoleSecurityGroupPlan': group['GroupName']})
        generate_console(self.root, state)
        launch = (self.root / 'prepare-console-ec2.sh').read_text()
        self.assertIn(f'SETUP_SG_ID=$(bash {PREPARE_CONSOLE_GROUP})', launch)
        self.assertIn('--security-group-ids "$SETUP_SG_ID"', launch)
        self.assertIn('--associate-public-ip-address', launch)
        self.assertIn('PublicIp:PublicIpAddress', launch)
        installer = self.root / 'deploy-console-ec2.sh'
        self.assertIn('["PublicIp"]', installer.read_text())
        if https:
            self.assertIn('console-https-key.pem', installer.read_text())
            self.assertIn('Configure DNS A record', installer.read_text())
            self.assertEqual((self.root / 'console-https-key.pem').stat().st_mode & 0o777, 0o600)
            self.assertIn('proxy_pass http://127.0.0.1:8080;', (self.root / 'console-https.conf').read_text())
            for script in (installer, self.root / 'install-console-https.sh'):
                subprocess.run(['bash', '-n', str(script)], check=True)
        if mode == 'public-http':
            self.assertIn('http://%s:8080/auth/login', installer.read_text())
            self.assertNotIn('install-console-https.sh', installer.read_text())
            self.assertIn('without TLS encryption', (self.root / 'CONSOLE-INSTALL.txt').read_text())
            subprocess.run(['bash', '-n', str(installer)], check=True)
        self.deploy('handoff', 'later')
        with tarfile.open(self.root / 'console-install.tgz') as archive:
            self.assertIn(PREPARE_CONSOLE_GROUP, archive.getnames())
            self.assertIn(PREPARE_SSH_KEY, archive.getnames())
            self.assertNotIn(CONSOLE_SSH_KEY, archive.getnames())
            if https:
                self.assertTrue(set(CONSOLE_HTTPS_FILES).issubset(archive.getnames()))

    def test_public_http_uses_the_public_receipt_for_submission_reopen_and_cleanup(self):
        from console_access import access_target, open_console, show_console_access
        from deployment_cleanup import connect_console

        self.review.update(consoleMode='new', consoleDeploy='IAAS',
                           consoleAccess={'mode': 'public-http', 'sourceCidr': '8.8.4.4/32'})
        launch = {'InstanceId': 'i-0123456789abcdef0', 'DataVolumeId': 'vol-0123456789abcdef0',
                  'PrivateIp': '10.0.0.5', 'PublicIp': '8.8.8.8'}
        (self.root / 'console-installed.json').write_text(json.dumps(launch))
        address = 'http://8.8.8.8:8080'
        self.assertEqual(access_target(self.root, self.review), ('public-http', address))
        self.fake_curl("printf '{\"instanceId\":\"kf-example\",\"name\":\"demo\"}' > create-response.json\nprintf 201")
        self.follow.return_value = False
        with patch('final_deployment.public_console_tunnel') as tunnel:
            self.deploy('local', 'go')
        tunnel.assert_not_called()
        self.assertEqual(self.follow.call_args.args[2], address)
        self.assertTrue(self.follow.call_args.kwargs['direct'])
        for filename in ('metadata.curl', 'request.curl'):
            self.assertIn('noproxy = "8.8.8.8"', (self.root / 'signed-create' / filename).read_text())
        ui = UI(show=self.messages.append)
        with patch('console_access.verify_console_page') as check:
            self.assertEqual(open_console(ui, self.root, interactive=False), 0)
        check.assert_called_once_with(address, direct=True)
        show_console_access(ui, self.root, self.review, web_ready=True)
        self.assertIn(address + '/auth/login', self.messages)
        with connect_console(self.root, self.review, self.root / 'signed-create') as origin:
            self.assertEqual(origin, address)

    def test_public_https_submission_uses_dns_and_the_saved_https_address(self):
        from console_access import access_target

        address = 'https://console.example.com'
        self.review.update(consoleMode='new', consoleDeploy='IAAS',
                           consoleAccess={'mode': 'public-https', 'origin': address, 'sourceCidr': '8.8.4.4/32'})
        launch = {'InstanceId': 'i-0123456789abcdef0', 'DataVolumeId': 'vol-0123456789abcdef0',
                  'PrivateIp': '10.0.0.5', 'PublicIp': '8.8.4.4'}
        for name in ('console-launch.json', 'console-installed.json'):
            (self.root / name).write_text(json.dumps(launch))
        self.assertEqual(access_target(self.root, self.review), ('public-https', address))
        self.fake_curl("printf '{\"instanceId\":\"kf-example\",\"name\":\"demo\"}' > create-response.json\nprintf 201")
        self.follow.return_value = False
        with patch('console_access.socket.getaddrinfo', return_value=[]):
            self.deploy('local')
        self.assertIn('Set the DNS A record for console.example.com to 8.8.4.4.', '\n'.join(self.messages))
        self.assertFalse((self.root / 'signed-create').exists())
        with patch('console_access.socket.getaddrinfo', return_value=[(0, 0, 0, '', ('8.8.4.4', 443))]), \
                patch('final_deployment.public_console_tunnel') as tunnel:
            self.deploy('local', 'go')
        tunnel.assert_not_called()
        self.assertEqual(self.follow.call_args.args[2], address)

    def test_local_submission_uses_the_public_console_tunnel(self):
        self.review.update(consoleMode='new', consoleDeploy='IAAS',
                           consoleAccess={'mode': 'public-ssh', 'sourceCidr': '8.8.4.4/32'})
        (self.root / 'console-installed.json').write_text(json.dumps({
            'InstanceId': 'i-0123456789abcdef0', 'DataVolumeId': 'vol-0123456789abcdef0',
            'PrivateIp': '10.0.0.5', 'PublicIp': '8.8.4.4',
        }))
        self.fake_curl("printf '{\"instanceId\":\"kf-example\",\"name\":\"demo\"}' > create-response.json\nprintf 201")
        self.follow.return_value = False
        address = 'http://127.0.0.1:43123'
        with patch('final_deployment.public_console_tunnel', return_value=nullcontext(address)) as tunnel:
            self.deploy('local', 'go')
        tunnel.assert_called_once_with(self.root.resolve())
        self.assertEqual(self.follow.call_args.args[2], address)
        self.assertTrue((self.root / 'signed-create' / 'create-response.json').is_file())

    @unittest.skipUnless(shutil.which('ssh-keygen'), 'OpenSSH is required for this test')
    def test_generated_ec2_key_is_local_and_reused_for_installation(self):
        self.review.update(consoleMode='new', consoleDeploy='IAAS',
                           configurationSummary={'consoleKeyPairGenerated': True, 'consoleKeyPair': 'automq-console-demo'})
        state = fixture()
        state['home'].update(image='console:fixture', config='fixture')
        state.update(console_key_pair={'KeyName': 'automq-console-demo', 'CreateAtInstall': True},
                     console_config={'security_group': {'GroupId': 'sg-123'}, 'key_name': 'automq-console-demo',
                                     'ami': {'ImageId': 'ami-123', 'RootDeviceName': '/dev/xvda'}, 'password': 'fixture'},
                     console_role_profile={'Arn': 'arn:aws:iam::123456789012:instance-profile/fixture'},
                     api_credentials={'accessKey': 'fixture', 'secretKey': 'fixture'})
        generate_console(self.root, state)
        key = self.root / CONSOLE_SSH_KEY
        self.assertFalse(key.exists())
        self.deploy('handoff', 'later')
        with tarfile.open(self.root / 'console-install.tgz') as archive:
            self.assertIn(PREPARE_SSH_KEY, archive.getnames())
            self.assertNotIn(CONSOLE_SSH_KEY, archive.getnames())
        launch = '{"InstanceId":"i-0123456789abcdef0","PrivateIp":"10.0.0.5","DataVolumeId":"vol-0123456789abcdef0"}'
        self.tool('aws', f'''case "$2" in
  get-caller-identity) echo 123456789012;;
  describe-key-pairs) if [[ -f aws.pub ]]; then cat aws.pub; else echo None; fi;;
  import-key-pair) material="${{@: -1}}"
    cp -- "${{material#fileb://}}" aws.pub
    printf '%s\\n' imported >> import-calls;;
  run-instances) [[ "$*" == *'--key-name automq-console-demo '* && -f aws.pub ]]
    echo i-0123456789abcdef0;;
  wait) :;;
  describe-instances) echo '{launch}';;
  *) exit 2;;
esac''')
        self.tool('ssh', '''[[ "$*" == *' -i .console-ssh-key '* ]]
if [[ "$*" == *mktemp* ]]; then echo automq-install.ABC123; fi''')
        self.tool('scp', '''[[ "$*" == *' -i .console-ssh-key '* ]]''')
        self.deploy('local', 'later')
        self.assertTrue((self.root / 'console-installed.json').is_file(), '\n'.join(self.messages))
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        self.assertNotIn('BEGIN OPENSSH PRIVATE KEY', '\n'.join(self.messages))
        self.assertEqual((self.root / 'import-calls').read_text(), 'imported\n')
        prepare = ['bash', str(self.root / PREPARE_SSH_KEY)]
        subprocess.run(prepare, capture_output=True, check=True)
        self.assertEqual((self.root / 'import-calls').read_text(), 'imported\n')
        (self.root / 'aws.pub').write_text('ssh-ed25519 different-key\n')
        conflict = subprocess.run(prepare, capture_output=True, text=True)
        self.assertEqual(conflict.returncode, 1)
        self.assertIn('different public key', conflict.stderr)
        key.unlink()
        missing = subprocess.run(prepare, capture_output=True, text=True)
        self.assertIn('original Console SSH private key is missing', missing.stderr)
        self.assertFalse(key.exists())
