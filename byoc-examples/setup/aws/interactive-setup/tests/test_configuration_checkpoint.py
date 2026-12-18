"""Stop and resume the configuration process without any AWS or Kubernetes calls."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from configuration_checkpoint import ConfigurationCheckpoint, FILENAME, locked
from core import Back, SetupError, request_body, write_private
from flows import AWSWizard
from i18n import current_language, tr, use_language
from manual_verification import VerificationCommand
from setup import UI, Wizard, main
from step_info import summary_lines
from test_setup import fixture


class ConfigurationRecovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve() / 'output'
        self.lines = []

    def wizard(self, *, resume=False):
        wizard = Wizard(self.directory, UI(show=self.lines.append), resume=resume)
        wizard.nodes = ['first', 'second', 'last']
        return wizard

    def test_back_after_resume_skips_automatic_step_but_forward_still_runs_it(self):
        first = self.wizard()
        first.first = Mock()
        first.second = lambda: setattr(first, '_fixed_step', True)
        first.last = Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            first.run(persist=True)
        retry = self.wizard(resume=True)
        calls = []
        retry.first = lambda: calls.append('first')
        retry.second = lambda: calls.append('second')
        retry.last = Mock(side_effect=[Back(), None])
        retry.run(persist=True, resume=True)
        self.assertEqual(calls, ['first', 'second'])

    def test_inserted_step_restarts_at_the_change_and_keeps_prior_inputs(self):
        before = self.wizard()
        before.snapshots = [{'confirmed': True}, {'confirmed': True, 'later': 'old choice'}]
        checkpoint = ConfigurationCheckpoint(self.directory)
        checkpoint.save(before, {}, 2)
        record = json.loads(checkpoint.path.read_text())
        for version in (1, 2):
            with self.subTest(version=version):
                write_private(checkpoint.path, {**record, 'version': version})
                after = self.wizard(resume=True)
                after.nodes.insert(1, 'inserted')
                _, index = checkpoint.restore(after)
                self.assertEqual(index, 1)
                self.assertEqual(after.nodes[index], 'inserted')
                self.assertEqual(after.snapshots, [{'confirmed': True}])
                self.assertEqual(after.state, {'confirmed': True})

    def test_step_with_new_checks_is_reopened_even_if_its_name_did_not_change(self):
        before = self.wizard()
        before.snapshots = [{'confirmed': True}, {'confirmed': True, 'storage_checked': True}]
        checkpoint = ConfigurationCheckpoint(self.directory)
        checkpoint.save(before, {}, 2)
        with patch('configuration_checkpoint.STEP_REVISIONS', {'second': 1}):
            after = self.wizard(resume=True)
            _, index = checkpoint.restore(after)
            self.assertEqual(index, 1)
            self.assertEqual(after.state, {'confirmed': True})
            checkpoint.save(after, {}, index)
            _, index = checkpoint.restore(self.wizard(resume=True))
            self.assertEqual(index, 1)
        self.assertEqual(sum('The configuration steps changed.' in line for line in self.lines), 1)

    def test_old_automatic_eks_identity_resumes_before_manual_binding(self):
        before = self.wizard()
        before.nodes = ['placement', 'cluster_binding', 'cluster_identity']
        saved = dict(console_mode='new', deploy_type='K8S', resource_strategy='create', namespace='automq')
        before.state = dict(saved, cluster_binding='irsa')
        before.snapshots = [saved, before.state]
        checkpoint = ConfigurationCheckpoint(self.directory)
        with use_language('zh-CN'):
            with patch('configuration_checkpoint.STEP_REVISIONS', {}):
                checkpoint.save(before, {}, 2)
            after = self.wizard(resume=True)
            after.nodes = before.nodes
            _, index = checkpoint.restore(after)
        self.assertEqual(after.nodes[index], 'cluster_binding')
        self.assertEqual(after.state, saved)

    def test_previous_console_storage_id_prompt_resumes_at_same_step(self):
        before = self.wizard()
        before.nodes = ['placement', 'console_storage', 'review']
        before.state = dict(console_mode='new', console_deploy='K8S', resource_strategy='create',
                            console_eks_subnets=[{'AvailabilityZone': 'us-east-1b'}])
        before.snapshots = [before.state]
        checkpoint = ConfigurationCheckpoint(self.directory)
        with use_language('zh-CN'):
            with patch('configuration_checkpoint.STEP_REVISIONS', {}):
                checkpoint.save(before, {}, 1)
            after = self.wizard(resume=True)
            after.nodes = before.nodes
            _, index = checkpoint.restore(after)
        self.assertEqual(after.nodes[index], 'console_storage')
        self.assertEqual(after.state, before.state)

    def test_interrupted_field_reopens_and_accepted_values_stay_private(self):
        first = self.wizard()
        def accept():
            first.state.update(console_password='secret-from-earlier-step', configuration_mode='manual')
            check = VerificationCommand('aws ec2 describe-vpcs', 'Check the CIDR')
            first.state['manual_confirmations'] = {'VPC': {'commands': [check]}}
            first.ui.remember_input('text', 'cluster', 'previous')
        def partial():
            first.state['incomplete'] = 'unsubmitted-field'
            raise KeyboardInterrupt
        first.first, first.second = accept, partial
        with use_language('zh-CN'), self.assertRaises(KeyboardInterrupt):
            first.run(persist=True)
        path = self.directory / FILENAME
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertIn('secret-from-earlier-step', path.read_text())
        self.assertNotIn('unsubmitted-field', path.read_text())
        self.assertNotIn('secret-from-earlier-step', '\n'.join(self.lines))
        self.assertTrue(any('--lang zh-CN --deploy-from' in line and str(self.directory) in line for line in self.lines))
        self.assertTrue(any('second' in line and '配置已暂停' in line for line in self.lines))
        second = self.wizard(resume=True)
        def resumed():
            self.assertEqual(current_language(), 'en')
            self.assertEqual(second.state['console_password'], 'secret-from-earlier-step')
            self.assertNotIn('incomplete', second.state)
            command = second.state['manual_confirmations']['VPC']['commands'][0]
            self.assertEqual(command.expected, 'Check the CIDR')
            second.state['confirmed'] = True
        second.second, second.last = resumed, lambda: None
        self.assertTrue(second.run(persist=True, resume=True)['confirmed'])
        self.assertFalse(path.exists())

    def test_resume_at_legacy_ec2_purchase_step_uses_on_demand(self):
        wizard = AWSWizard(self.directory, UI(show=self.lines.append))
        wizard.nodes = ['payment', 'payment_term', 'client_network']
        wizard.state.update(fixture(), deploy_type='IAAS', configuration_mode='manual')
        wizard.node_enabled = Mock(return_value=True)
        wizard.payment = lambda: wizard.state.update(payment={'paymentType': 'RESERVED'})
        wizard.payment_term = Mock(side_effect=KeyboardInterrupt)
        with use_language('en'), self.assertRaises(KeyboardInterrupt):
            wizard.run(persist=True)

        resumed = AWSWizard(self.directory, UI(show=self.lines.append), resume=True)
        resumed.nodes = wizard.nodes
        resumed.client_network = Mock()
        state = resumed.run(persist=True, resume=True)
        resumed.client_network.assert_called_once_with()
        self.assertNotIn('payment', state)
        self.assertIn('Kafka EC2 purchase option: On demand', summary_lines(state))
        self.assertEqual(request_body(state)['spec']['nodeConfig'],
                         {'paymentType': 'ON_DEMAND', 'instanceTypes': ['r6i.large']})

    def test_back_then_interrupt_reopens_earlier_step_with_defaults(self):
        one = self.wizard()
        visits = []
        def first_step():
            visits.append(1)
            if len(visits) == 2:
                raise EOFError
            one.state['first'] = 'old'
            one.ui.remember_input('text', 'name', 'old')
        def second_step():
            one.state['later'] = 'stale'
            raise Back
        one.first, one.second = first_step, second_step
        with self.assertRaises(EOFError):
            one.run(persist=True)
        two = self.wizard(resume=True)
        def edit():
            self.assertEqual(two.ui.remembered_input('text', 'name'), 'old')
            self.assertNotIn('later', two.state)
            two.state['first'] = 'changed'
        two.first, two.second, two.last = edit, lambda: None, lambda: None
        self.assertEqual(two.run(persist=True, resume=True)['first'], 'changed')

    def test_changed_output_reopens_its_producer_and_rechecks_dependencies(self):
        source = self.wizard()
        source.first = lambda: write_private(self.directory / 'prepare-data-bucket.sh', 'original')
        source.second = lambda: source.state.update(confirmed_later=True)
        source.last = lambda: (_ for _ in ()).throw(EOFError())
        with self.assertRaises(EOFError):
            source.run(persist=True)
        generated = self.directory / 'prepare-data-bucket.sh'
        generated.write_text('changed')
        restored = self.wizard(resume=True)
        def rewind():
            self.assertNotIn('confirmed_later', restored.state)
            write_private(generated, 'regenerated')
        restored.first, restored.second, restored.last = rewind, lambda: None, lambda: None
        restored.run(persist=True, resume=True)
        self.assertEqual(generated.read_text(), 'regenerated')

    def test_untrusted_path_insecure_mode_and_concurrent_resume_are_rejected(self):
        first = self.wizard()
        first.first = lambda: (_ for _ in ()).throw(EOFError())
        with self.assertRaises(EOFError):
            first.run(persist=True)
        path = self.directory / FILENAME
        external = self.directory.parent / 'outside'
        external.write_text('kept')
        data = json.loads(path.read_text())
        data['artifacts'] = [['../outside', 0, '0' * 64]]
        path.write_text(json.dumps(data))
        with self.assertRaises(SetupError):
            self.wizard(resume=True).run(persist=True, resume=True)
        self.assertEqual(external.read_text(), 'kept')
        path.chmod(0o644)
        with self.assertRaises(SetupError):
            self.wizard(resume=True).run(persist=True, resume=True)
        with locked(self.directory), self.assertRaises(SetupError):
            self.wizard(resume=True).run(persist=True, resume=True)
        path.unlink()
        path.symlink_to(external)
        with self.assertRaises(SetupError):
            self.wizard(resume=True).run(persist=True, resume=True)
        self.assertEqual(external.read_text(), 'kept')

    def test_legacy_preflight_escape_does_not_start_discovery(self):
        previous = self.wizard()
        previous.nodes = ['first', 'discovery_preflight']
        previous.snapshots = [dict(home={'region': 'us-east-1'}, configuration_mode='automatic',
                                   deploy_type='IAAS', console_mode='new')]
        checkpoint = ConfigurationCheckpoint(self.directory)
        checkpoint.save(previous, {}, 1)
        record = json.loads(checkpoint.path.read_text())
        record.pop('fixedNodes')
        write_private(checkpoint.path, record)
        aws = Mock()
        retry = Wizard(self.directory, UI(read=lambda _: 'b', show=self.lines.append),
                       aws_factory=lambda _: aws, resume=True)
        retry.nodes = previous.nodes
        retry.first = Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            retry.run(persist=True, resume=True)
        retry.first.assert_called_once()
        aws.read.assert_not_called()
        self.assertTrue(any('Start read-only discovery' in line for line in self.lines))

    def test_automatic_resume_checks_target_account_before_continuing(self):
        nodes = ['discovery_preflight', 'last']
        first = self.wizard()
        first.nodes = nodes
        first.state.update(home={'region': 'us-east-1'}, account='123456789012', configuration_mode='automatic')
        first.discovery_preflight = lambda: None
        first.last = lambda: (_ for _ in ()).throw(KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            first.run(persist=True)
        aws = Mock()
        for account in ('000000000000', '123456789012'):
            aws.read.return_value = {'Account': account}
            retry = Wizard(self.directory, UI(show=self.lines.append), aws_factory=lambda _: aws, resume=True)
            retry.nodes = nodes
            retry.last = Mock()
            if account == first.state['account']:
                retry.run(persist=True, resume=True)
                retry.last.assert_called_once()
            else:
                with self.assertRaisesRegex(SetupError, first.state['account']):
                    retry.run(persist=True, resume=True)
                retry.last.assert_not_called()
            aws.read.assert_called_with('sts', 'get-caller-identity')

    def test_cli_accepts_same_output_and_deploy_from_but_not_an_old_unfinished_folder(self):
        def answers(menu):
            def show(message):
                self.lines.append(message)
            show.introduction = lambda: None
            return UI(read=lambda _: next(menu), show=show)
        with patch('setup.UI', side_effect=lambda **kw: answers(iter(['2', '1']))), \
                patch('setup.read_home_command', side_effect=KeyboardInterrupt), \
                redirect_stderr(StringIO()), redirect_stdout(StringIO()):
            self.assertEqual(main(['--lang', 'zh-CN', '--output', str(self.directory)]), 130)
        for flag, language in (('--deploy-from', 'en'), ('--output', 'en'), ('--deploy-from', 'zh-CN')):
            self.lines.clear()
            flags = ['--lang', language] if language == 'zh-CN' else []
            with self.subTest(flag=flag, language=language), patch('setup.UI', side_effect=lambda **kw: answers(iter([]))), \
                    patch('setup.read_home_command', side_effect=KeyboardInterrupt), \
                    redirect_stderr(StringIO()), redirect_stdout(StringIO()):
                self.assertEqual(main([*flags, flag, str(self.directory)]), 130)
                with use_language(language):
                    self.assertIn(tr('Get the Console installation command'), '\n'.join(self.lines))
                    self.assertIn(tr('Keep the original language option when resuming. Changing --lang may leave recorded check descriptions in the earlier language.'), '\n'.join(self.lines))
                    self.assertNotIn(tr('How should the wizard get your AWS resources?'), '\n'.join(self.lines))
                if not flags:
                    self.assertNotRegex('\n'.join(self.lines), r'[\u3400-\u4dbf\u4e00-\u9fff]')
        old = self.directory.parent / 'old'
        old.mkdir()
        with redirect_stderr(StringIO()) as output:
            self.assertEqual(main(['--deploy-from', str(old)]), 1)
        self.assertIn('Earlier wizard versions', output.getvalue())
