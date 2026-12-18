"""Real setup entry with synthetic operator answers and no cloud access."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from core import Back, SetupError
from flows import AWSWizard
from i18n import use_language, tr
from native_terraform_delivery import load
from resource_strategy import RESOURCES, update, verify
from setup import UI
from test_native_delivery import journey, ManualJourneyUI, unexpected


TITLE = 'How should the deployment resources be prepared?'
SOURCES = {'How should Kafka get a private hosted zone?', 'Data Bucket', 'Security group preparation',
           'How should Console get its security group?', 'How should Console get its SSH key pair?',
           'How should Kafka get its IAM role?', 'How should AutoMQ Console get its IAM role?'}


class Answers(ManualJourneyUI):
    def __init__(self, platform='IAAS', console='new', mode='create', edits=()):
        super().__init__(platform, console)
        self.selections[TITLE] = mode
        self.edits = list(edits)
        self.prompts = []
        self.saved = 0
        self.changing = False
        self.role_number = 0

    def choose(self, title, fetch, label, identity, current=None, *args, **kwargs):
        self.prompts.append(title)
        if title in SOURCES:
            raise AssertionError('Duplicate source prompt ' + title)
        if self.changing:
            value = self.edits.pop(0)
            if value == 'back':
                raise Back()
            if title != 'Customize resources':
                self.changing = False
            return next(row for row in fetch() if identity(row) == value)
        if title == 'How will you open Console?' and self.selections[TITLE] == 'reuse':
            assert 'public-ssh' not in [identity(row) for row in fetch()]
        return super().choose(title, fetch, label, identity, current, *args, **kwargs)

    def prompt(self, title, current=None, **kwargs):
        self.prompts.append(title)
        if title == 'Private domain for Kafka':
            return 'custom.internal'
        if title == 'IAM role ARN':
            self.role_number += 1
            return 'arn:aws:iam::123456789012:role/example' + str(self.role_number)
        return super().prompt(title, current, **kwargs)

    def confirm(self, text, **kwargs):
        if kwargs.get('edit_label') == 'Customize resources':
            self.saved += 1
            if self.edits:
                self.changing = True
                return 'edit'
        return super().confirm(text, **kwargs)


class StrategyTests(unittest.TestCase):
    def export(self, ui):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name).resolve() / 'new'
        with patch('core.AWS._run', side_effect=unexpected), patch('subprocess.Popen', side_effect=unexpected), \
                patch('eks_endpoint_access.current_public_ipv4', side_effect=unexpected):
            result, screen = journey(path, ui.selections['Choose the deployment platform for Kafka'],
                                     ui.selections['How do you want to deploy AutoMQ?'], ui)
        self.assertEqual(result, 0, screen[-500:])
        self.assertEqual(ui.prompts.count(TITLE), 1)
        return path / 'terraform', load(path / 'terraform')

    def test_five_routes_and_both_strategies(self):
        for platform, console in [('IAAS', 'new'), ('IAAS', 'existing'), ('K8S', 'new'),
                                  ('K8S', 'existing'), ('K8S', 'software')]:
            for mode in ('create', 'reuse'):
                with self.subTest(platform=platform, console=console, mode=mode):
                    ui = Answers(platform, console, mode)
                    root, info = self.export(ui)
                    create = mode == 'create' and console != 'software'
                    for stage in ('data', 'dns'):
                        self.assertEqual((root / stage).exists(), create)
                    self.assertEqual((root / 'runtime-iam').exists(), create and platform == 'IAAS')
                    self.assertEqual((root / 'cluster-sg').exists(), create and platform == 'IAAS')
                    self.assertEqual((root / 'workload-iam').exists(), platform == 'K8S' and mode == 'create')
                    self.assertEqual((root / 'buckets').exists(), console == 'software' and mode == 'create')
                    self.assertFalse((root / 'console-access').exists())
                    self.assertNotIn('Private domain for Kafka', ui.prompts)
                    if console == 'software':
                        continue
                    self.assertEqual(ui.saved, 1)
                    guide = (root / 'README.md').read_text()
                    if create:
                        self.assertIn(info['private_zone']['name'], guide)
                        self.assertIn(info['retained_data_bucket']['name'], guide)
                    else:
                        self.assertNotIn('operator_key', info)
                        self.assertNotIn('console_group', info)
                        self.assertIn('fixture-kafka-data', guide)
                        self.assertIn('ZFIXTURE', guide)
                    if platform == 'IAAS' and console == 'new':
                        self.assertEqual(bool(info.get('operator_key')), create)
                        self.assertEqual(bool(info.get('console_group')), create)
                        self.assertEqual(ui.prompts.count('IAM role ARN'), 0 if create else 2)
                        self.assertEqual(ui.prompts.count('Console security group ID'), 0 if create else 1)

    def test_review_changes_only_selected_dependencies(self):
        ui = Answers(edits=['dns', 'reuse', 'cluster_identity', 'existing', 'data_bucket', 'back'])
        root, info = self.export(ui)
        self.assertEqual(ui.saved, 4)
        self.assertNotIn('private_zone', info)
        self.assertIn('retained_data_bucket', info)
        self.assertEqual(set(info['runtime_iam']['names']), {'console'})
        self.assertEqual(ui.prompts.count('IAM role ARN'), 1)
        self.assertEqual(ui.prompts.count('Route 53 private hosted zone ID'), 1)
        self.assertEqual(ui.prompts.count('Amazon Linux 2023 x86_64 AMI ID for Console'), 1)
        data = json.loads((root / 'kafka/inputs.example.json').read_text())
        self.assertEqual(data['prepared_compute_specs']['dns_zone'], 'ZFIXTURE')
        self.assertIn('example1', data['prepared_compute_specs']['instance_role'])
        self.assertIn('ZFIXTURE', (root / 'runtime-iam/ordinary.auto.tfvars.json').read_text())

    def test_key_edit_preserves_reviewed_image(self):
        ui = Answers(edits=['console_key', 'existing', 'console_key', 'create'])
        root, info = self.export(ui)
        self.assertEqual(ui.prompts.count('Amazon Linux 2023 x86_64 AMI ID for Console'), 1)
        self.assertEqual(ui.prompts.count('EC2 SSH key pair name for Console'), 1)
        self.assertIn('ami-0123456789abcdef0', (root / 'console/ordinary.auto.tfvars.json').read_text())
        self.assertNotIn('test-key', (root / 'console/ordinary.auto.tfvars.json').read_text())
        self.assertEqual(ui.saved, 3)

    def test_change_domain_and_mixed_bucket(self):
        ui = Answers(edits=['dns', 'terraform', 'data_bucket', 'existing'])
        root, info = self.export(ui)
        self.assertEqual(ui.saved, 3)
        self.assertEqual(info['private_zone']['name'], 'custom.internal')
        self.assertFalse((root / 'data').exists())
        self.assertIn('fixture-kafka-data', (root / 'runtime-iam/ordinary.auto.tfvars.json').read_text())
        self.assertEqual(ui.prompts.count('Private domain for Kafka'), 1)

    def test_reuse_then_create_and_cancel(self):
        ui = Answers(mode='reuse', edits=['cluster_identity', 'terraform', 'dns', 'terraform',
                                          'data_bucket', 'terraform', 'dns', 'back'])
        root, info = self.export(ui)
        self.assertEqual(ui.saved, 5)
        self.assertEqual(set(info['runtime_iam']['names']), {'cluster'})
        self.assertEqual(info['private_zone']['name'], 'custom.internal')
        self.assertTrue((root / 'data').exists())
        self.assertNotIn('console_group', info)
        self.assertFalse((root / 'cluster-sg').exists())
        self.assertNotIn('ZFIXTURE', (root / 'kafka/inputs.example.json').read_text())
        self.assertEqual(ui.prompts.count('IAM role ARN'), 2)

    def test_zone_change_reissues_bound_tls_only(self):
        from certificates import local_test_tls, test_client_directory
        ui = Answers(edits=['dns', 'terraform'])
        ui.selections['TLS server certificate'] = 'test'
        ui.multi = lambda t, *a, **kw: {'Kafka transport': '2', 'Kafka authentication': '1,2'}.get(t, '1')
        ask = ui.prompt
        ui.prompt = lambda t, *a, **kw: 'orders' if t == 'Enter cluster name' else ask(t, *a, **kw)
        issued = {}
        with TemporaryDirectory() as tmp:
            fixtures = {d: local_test_tls(Path(tmp) / 'sample', d, client_id=c * 32)
                        for d, c in [('orders.automq.internal', 'a'), ('custom.internal', 'b')]}

            def issue(records, domain, client_id):
                source, tls = fixtures[domain]
                path = test_client_directory(records, client_id)
                source.rename(path)
                issued[domain] = client_id
                return path, tls

            with patch('certificates.local_test_tls', side_effect=issue):
                root, info = self.export(ui)
            self.assertEqual(list(issued), list(fixtures))
            self.assertEqual(info['private_zone']['name'], 'custom.internal')
            self.assertEqual(info['listeners'], ['SASL_SSL', 'SSL'])
            self.assertEqual(info['test_mtls']['id'], issued['custom.internal'])
            self.assertEqual(ui.prompts.count('TLS server certificate'), 2)
            self.assertEqual(ui.prompts.count('Amazon Linux 2023 x86_64 AMI ID for Console'), 1)

    def test_filesystem_group_is_independent_of_cluster_group(self):
        from test_native_terraform_foundation import state
        with TemporaryDirectory() as d:
            w = AWSWizard(Path(d) / 'fresh', Answers())
            w.delivery = unexpected
            w.state = dict(state(), configuration_mode='manual', resource_strategy='create',
                           deploy_type='IAAS', console_mode='new', console_deploy='IAAS',
                           wal='FSWAL', data_bucket='dedicated', dns_mode='private')
            w.aws = Mock(region='us-east-1', read=unexpected)
            w.cluster_sg()
            w.fs_sg()
            self.assertEqual(set(w.state['terraform_groups']), {'cluster-sg', 'fs-sg'})
            w.state['resource_overrides'] = {'fs_sg': 'existing'}
            w.ui.prompt = Mock(return_value='sg-01234567')
            w.fs_sg()
            self.assertEqual(set(w.state['terraform_groups']), {'cluster-sg'})
            self.assertEqual(w.state['filesystem']['securityGroups'], ['sg-01234567'])

    def test_checkpoint_edit_cancel_and_old_journey(self):
        from configuration_checkpoint import ConfigurationCheckpoint
        with TemporaryDirectory() as d:
            root = Path(d) / 'out'
            w = AWSWizard(root, Answers())
            w.delivery = unexpected
            w.nodes = ['resource_strategy', 'dns', 'review']
            w.aws = Mock(region='us-east-1', read=unexpected)
            w.state = dict(name='orders', configuration_mode='manual', account='123456789012',
                           home={'region': 'us-east-1'}, resource_strategy='create', console_mode='new',
                           deploy_type='IAAS', console_deploy='IAAS', dns_mode='private',
                           vpc=dict(VpcId='vpc-01234567'), transport=['plain'])
            w.snapshots = [deepcopy(w.state)]
            w.dns()
            w.snapshots.append(deepcopy(w.state))
            original = deepcopy(w.state)
            with patch.object(w.ui, 'prompt', side_effect=Back), self.assertRaises(Back):
                update(w, 'dns', 'reuse')
            self.assertEqual(w.state, original)
            self.assertEqual(w.snapshots[-1], original)
            update(w, 'dns', 'reuse')
            checkpoint = ConfigurationCheckpoint(root)
            checkpoint.save(w, {}, 2)
            recovered = AWSWizard(root, Answers(), resume=True)
            recovered.nodes = w.nodes.copy()
            with patch.object(recovered, 'configure_aws'):
                self.assertEqual(checkpoint.restore(recovered)[1], 2)
            self.assertEqual(recovered.state['zone']['Id'], 'ZFIXTURE')
            self.assertEqual(recovered.snapshots[0]['resource_overrides'], {'dns': 'reuse'})
            self.assertNotIn('zone', recovered.snapshots[0])
            self.assertNotIn('dns', recovered.fixed_nodes)
            # A pre-strategy record must not implicitly opt into dedicated creation.
            w.nodes = ['dns', 'review']
            w.state = dict(zone={'Id': 'ZFIXTURE', 'Name': 'old.internal.'})
            w.snapshots = [w.state]
            checkpoint.save(w, {}, 1)
            self.assertEqual(checkpoint.restore(recovered)[1], 1)
            self.assertEqual(recovered.nodes, w.nodes)
            self.assertNotIn('resource_strategy', recovered.state)

    def test_collision_reprompts_only_for_dns(self):
        with TemporaryDirectory() as d:
            w = AWSWizard(Path(d) / 'fresh', UI(show=lambda *a: None))
            w.delivery = unexpected
            w.state.update(name='orders', configuration_mode='automatic', resource_strategy='create',
                           console_mode='new', deploy_type='IAAS', console_deploy='IAAS',
                           dns_mode='private', vpc=dict(VpcId='vpc-01234567'))
            w.aws = Mock(region='us-east-1')
            w.aws.read.return_value = dict(HostedZoneSummaries=[dict(Name='orders.automq.internal.')])
            w.ui.prompt = Mock(return_value='other.automq.internal')
            w.dns()
            w.dns()
            w.ui.prompt.assert_called_once()
            self.assertEqual(w.state['zone']['Name'], 'other.automq.internal.')

    def test_discovery_does_not_default_to_inventory(self):
        with TemporaryDirectory() as d:
            w = AWSWizard(Path(d) / 'fresh', UI())
            w.delivery = unexpected
            w.state.update(name='trial', subnet={}, console_subnet={}, account='123456789012', configuration_mode='automatic', resource_strategy='reuse', console_mode='new',
                           deploy_type='IAAS', console_deploy='IAAS', dns_mode='private', vpc=dict(VpcId='vpc-01234567'),
                           home=dict(region='us-east-1', opsBucket=dict(bucketName='ops')), console_source='10.0.0.0/8')
            w.aws = Mock(region='us-east-1')
            def inventory(title, fetch, label, identity, *args, **kwargs):
                self.assertTrue(kwargs.get('require_selection'), title)
                self.assertFalse(any(args))
                raise Back()
            w.ui.choose = Mock(side_effect=inventory)
            w.ui.show = Mock()
            for node in (w.dns, w.data_bucket, w.console_sg, w.console_key, w.cluster_identity):
                with self.assertRaises(Back):
                    node()

    def test_policy_reset_and_confirmation_mismatch(self):
        with TemporaryDirectory() as tmp, use_language('zh-CN'):
            lines = []
            w = AWSWizard(Path(tmp) / 'out', UI(read=lambda *a: '2', show=lines.append))
            w.state.update(resource_strategy='create', resource_overrides={'dns': 'reuse'},
                           private_zone_override='other.internal', deploy_type='IAAS', console_mode='existing')
            w.resource_strategy()
            self.assertEqual(w.state['resource_strategy'], 'reuse')
            self.assertNotIn('resource_overrides', w.state)
            self.assertNotIn('private_zone_override', w.state)
            w.state['zone'] = dict(Name='x.internal.', terraform_owner='wrong')
            with self.assertRaises(SetupError):
                verify(w.state)
            self.assertIn(tr(TITLE), '\n'.join(lines))
