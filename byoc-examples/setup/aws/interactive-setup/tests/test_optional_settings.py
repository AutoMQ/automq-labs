"""Optional Kafka settings through the normal CLI and pre-save editor."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from configuration_checkpoint import ConfigurationCheckpoint
from core import Back
from flows import AWSWizard
from native_terraform_delivery import load
from setup import UI
from step_info import summary_lines
from test_configuration_modes import ACCOUNT, REGION
from test_native_delivery import journey, unexpected
from test_resource_strategy import Answers

WORKSPACE = 'ws-01234567-89ab-cdef-0123-456789abcdef'
ARN = f'arn:aws:aps:{REGION}:{ACCOUNT}:workspace/{WORKSPACE}'
URL = 'https://metrics.example.invalid/write'
ROUTES = [('IAAS', 'new'), ('IAAS', 'existing'), ('K8S', 'new'), ('K8S', 'existing')]


class Settings(Answers):
    def __init__(self, platform='IAAS', console='new', edits=(), mode='create'):
        super().__init__(platform, console, mode, edits)
        self.menu = []
        self.questions = []

    def choose(self, title, fetch, label, identity, *args, **kwargs):
        if title == 'Customize resources':
            self.menu = [identity(row) for row in fetch()]
        row = super().choose(title, fetch, label, identity, *args, **kwargs)
        if title == 'Customize resources' and identity(row) == 'custom_tags':
            self.changing = False
        return row

    def confirm(self, text, **kwargs):
        if kwargs.get('edit_label'):
            kwargs['details']()  # Also exercise the actual technical details.
        self.questions.append(text)
        return super().confirm(text, **kwargs)

    def prompt(self, title, current=None, **kwargs):
        if title == 'AWS resource tags (optional)':
            return self.edits.pop(0)
        if title == 'Remote Write URL' and self.edits[:1] == ['cancel']:
            self.edits.pop(0)
            raise Back()
        answers = {'Remote Write URL': URL, 'Metrics labels as JSON (optional)': '',
                   'Username': 'fixture-monitor-user', 'AMP workspace ARN': ARN,
                   'Prometheus endpoint from AMP workspace details': 'https://metrics.example.invalid/' + WORKSPACE}
        if title in answers:
            return answers[title]
        return super().prompt(title, current, **kwargs)

    def secret(self, title):
        if title in ('Password', 'Bearer token'):
            return 'fixture-monitor-credential'
        return super().secret(title)


class OptionalSettingsTests(unittest.TestCase):
    def export(self, ui):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name).resolve() / 'out'
        with patch('core.AWS._run', side_effect=unexpected), patch('subprocess.Popen', side_effect=unexpected):
            code, screen = journey(directory, ui.selections['Choose the deployment platform for Kafka'],
                                   ui.selections['How do you want to deploy AutoMQ?'], ui)
        self.assertEqual(code, 0, screen[-400:])
        self.assertFalse(ui.edits)
        self.screen = screen + str(ui.questions)
        root = directory / 'terraform'
        load(root)
        return root

    def ordinary(self, root, stage='kafka'):
        return json.loads((root / stage / 'ordinary.auto.tfvars.json').read_text())['ordinary']

    def check_default(self, root):
        ordinary = self.ordinary(root)
        self.assertIs(ordinary['features']['schema_registry_enabled'], False)
        self.assertFalse(ordinary.get('tags'))
        self.assertFalse((root.parent / 'secrets/kafka/features.json').exists())
        if (root / 'runtime-iam').exists():
            roles = self.ordinary(root, 'runtime-iam')['roles']
            self.assertNotIn('aps:RemoteWrite', str(roles))
            self.assertEqual(roles['cluster']['tags']['automq-origin'], 'setup-command')
        if (root / 'cluster-sg').exists():
            self.assertNotIn(8081, [r['from_port'] for r in self.ordinary(root, 'cluster-sg')['rules']])
        instance = json.loads((root / 'kafka/main.tf.json').read_text())['resource']['automq_kafka_instance']['kafka']
        self.assertNotIn('metrics_exporter', instance['features'])
        if (root / 'cluster-sg').exists():
            checks = [item['condition'] for item in instance['lifecycle']['precondition']]
            if load(root)['mode'] == 'existing_console':
                # Reused Consoles constrain prepared inputs with an exact key allowlist.
                self.assertIn('${try(length(setsubtract(toset(keys(var.prepared_features)), '
                              'toset(["security", "instance_configs"]))) == 0, false)}', checks)
            else:
                self.assertIn('${contains(keys(var.prepared_features), "metrics_exporter") == false}', checks)

    def test_default_five_routes_have_no_questions_or_summary_noise(self):
        for route in ROUTES + [('K8S', 'software')]:
            with self.subTest(route=route):
                ui = Settings(*route)
                root = self.export(ui)
                self.assertFalse(set(ui.prompts) & {'Schema Registry', 'Prometheus Remote Write',
                                                     'AWS resource tags (optional)', 'Remote Write URL'})
                self.assertNotRegex(self.screen, 'Kafka features and tags|Schema Registry|Kafka metrics export')
                if route[1] != 'software':
                    self.check_default(root)
                else:
                    self.assertFalse(ui.saved)

    def test_schema_and_tags_reach_each_console_root(self):
        for route in ROUTES:
            with self.subTest(route=route):
                ui = Settings(*route, edits=['schema', 'on', 'custom_tags', 'Team=platform'])
                root = self.export(ui)
                self.assertEqual('metrics_mode' in ui.menu, route == ('IAAS', 'new'))
                self.assertTrue(self.ordinary(root)['features']['schema_registry_enabled'])
                self.assertEqual(self.ordinary(root)['tags'], {'Team': 'platform'})
                self.assertIn('Team=platform', self.screen)
                if (root / 'cluster-sg').exists():
                    self.assertIn(8081, [r['from_port'] for r in self.ordinary(root, 'cluster-sg')['rules']])
                    self.assertIn('automq-deployment', (root / 'cluster-sg/main.tf.json').read_text())

    def test_auth_is_pinned_and_credentials_are_private_on_cancel(self):
        for auth in ('basic', 'bearer', 'noauth'):
            with self.subTest(auth=auth):
                ui = Settings(edits=['metrics_mode', auth, 'metrics_mode', 'basic', 'cancel'])
                root = self.export(ui)
                secret = root.parent / 'secrets/kafka/features.json'
                self.assertEqual(secret.stat().st_mode & 0o777, 0o600)
                params = json.loads(secret.read_text())['metrics_exporter']['prometheus']
                self.assertEqual(params['auth_type'], auth)
                self.assertEqual(params['endpoint'], URL)
                self.assertEqual(set(params) - {'auth_type', 'endpoint'},
                                 {'basic': {'username', 'password'}, 'bearer': {'token'}, 'noauth': set()}[auth])
                main = json.loads((root / 'kafka/main.tf.json').read_text())
                instance = main['resource']['automq_kafka_instance']['kafka']
                self.assertEqual(instance['features']['metrics_exporter']['prometheus']['auth_type'], auth)
                self.assertIn('.prometheus.auth_type == "' + auth + '"', str(instance['lifecycle']))
                public = self.screen + ''.join(p.read_text() for p in root.rglob('*') if p.is_file())
                for value in ('fixture-monitor-credential', 'fixture-monitor-user', URL):
                    self.assertNotIn(value, public)

    def test_amp_permission_scoped_to_selected_workspace(self):
        root = self.export(Settings(edits=['metrics_mode', 'sigv4']))
        roles = self.ordinary(root, 'runtime-iam')['roles']
        statements = [s for s in roles['cluster']['policy']['Statement'] if 'aps:RemoteWrite' in s['Action']]
        self.assertEqual(len(statements), 1)
        self.assertIn(statements[0]['Resource'], [ARN, [ARN]])
        self.assertNotIn('aps:RemoteWrite', str(roles['console']))

    def test_disabling_removes_credentials_permissions_and_only_custom_tags(self):
        root = self.export(Settings(edits=['schema', 'on', 'custom_tags', 'Team=platform',
                                           'metrics_mode', 'sigv4', 'metrics_mode', 'basic',
                                           'metrics_mode', 'off', 'custom_tags', '[]', 'schema', 'off']))
        self.check_default(root)
        for path in root.parent.rglob('*'):
            if path.is_file():
                content = path.read_bytes()
                for value in ('fixture-monitor-credential', 'fixture-monitor-user', ARN, URL,
                              'aps:RemoteWrite', 'Team=platform'):
                    self.assertFalse(value.encode() in content, path.relative_to(root.parent))

    def test_legacy_partial_exporter_can_go_back_and_disable(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / 'out'
            first = AWSWizard(path, UI(show=lambda _: None))
            first.nodes = ['metrics_mode', 'metrics_target', 'last']
            first.state = dict(resource_strategy='create', console_mode='new', deploy_type='IAAS',
                               console_deploy='IAAS', metrics_auth='basic')
            first.snapshots = [deepcopy(first.state)]
            ConfigurationCheckpoint(path).save(first, {}, 1)
            after = AWSWizard(path, UI(show=lambda _: None), resume=True)
            after.nodes = first.nodes
            after.metrics_target = Mock(side_effect=Back())
            after.option = Mock(return_value='off')
            after.last = Mock()
            after.run(persist=True, resume=True)
            after.option.assert_called_once()
            self.assertEqual(after.state['metrics_auth'], 'off')
            self.assertNotIn('metrics', after.state)
            after.last.assert_called_once()

    def test_old_checkpoint_back_skips_hidden_nodes_and_preserves_explicit_values(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / 'out'
            lines = []
            nodes = ['before', 'schema', 'metrics_mode', 'metrics_target', 'custom_tags', 'last']
            state = dict(resource_strategy='create', console_mode='new', deploy_type='IAAS',
                         schema=True, metrics_auth='noauth', tags=[dict(name='Team', value='one')],
                         metrics=dict(enabled=True, authType='noauth', endPoint=URL, labels=[]))
            first = AWSWizard(path, UI(show=lines.append))
            first.nodes = nodes
            first.snapshots = [deepcopy(state) for _ in nodes[:-1]]
            for field in ('schema', 'metrics_auth', 'tags', 'metrics'):
                first.snapshots[0].pop(field)
            first.state = deepcopy(state)
            ConfigurationCheckpoint(path).save(first, {}, len(first.snapshots))
            after = AWSWizard(path, UI(show=lines.append), resume=True)
            after.nodes = nodes
            after.before = Mock()
            after.last = Mock(side_effect=[Back(), None])
            after.run(persist=True, resume=True)
            after.before.assert_called_once()
            self.assertEqual(after.state, state)
            self.assertNotIn(URL, str(summary_lines(after.state)))
            self.assertNotIn('Step 3', str(lines))
