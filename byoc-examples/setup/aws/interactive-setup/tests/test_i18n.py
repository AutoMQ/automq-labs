"""Verify English and Chinese use the same commands and configuration keys."""

import ast
import inspect
import json
import os
from pathlib import Path
from string import Formatter
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

from test_setup import fixture
from core import AWS, AWSReadError, export
from flows import AWSWizard
from i18n import catalog, tr, use_language
from option_details import ACTION_GUIDES, CONSOLE_ACCESS, option_details, option_guide
from option_guides_config import GUIDES as CONFIG_GUIDES
from option_guides_deploy import GUIDES as DEPLOY_GUIDES
from setup import UI, Wizard


class LanguageTests(unittest.TestCase):
    def test_option_detail_copy_is_translated(self):
        messages = catalog('zh-CN')
        for guides in (CONFIG_GUIDES, DEPLOY_GUIDES, CONSOLE_ACCESS):
            for title, (intro, choices) in guides.items():
                for key, detail in choices.items():
                    self.assertEqual(len(detail), 2, (title, key))
                for message in (intro, *(line for detail in choices.values() for line in detail)):
                    if message:
                        self.assertIn(message, messages)
        for detail in ACTION_GUIDES.values():
            for message in detail:
                self.assertIn(message, messages)

    def test_planning_option_guidance_is_complete_in_both_renderers_and_languages(self):
        planning = {
            'How many availability zones should the Kafka cluster run in?': ('1', '3'),
            'How do you want to size Kafka?': ('quick', 'plan'),
            'WAL storage': ('EBSWAL', 'S3WAL', 'FSWAL'),
            'File system': ('EFS_PROVISIONED', 'ONTAP_V2'),
            'Schema Registry': ('off', 'on'),
            'Kafka WAL storage': ('s3', 'ebs', 'efs', 'fsx'),
        }
        for language in ('en', 'zh-CN'):
            with use_language(language):
                for title, identities in planning.items():
                    with self.subTest(language=language, title=title):
                        # Reorder identities and use the same label for every row.
                        options = [(identity, 'Same label') for identity in reversed(identities)]
                        guide = option_guide(tr(title), options)
                        self.assertIsNotNone(guide)
                        self.assertEqual(len(guide.entries), len(options))
                        for index, ((identity, _), entry) in enumerate(zip(options, guide.entries), 1):
                            original = option_guide(tr(title), [(identity, 'Same label')]).entries[0]
                            self.assertEqual(entry['value'], str(index))
                            self.assertEqual((entry['when'], entry['effect']), (original['when'], original['effect']))
                            self.assertTrue(entry['when'] and entry['effect'])
                        forms = Mock()
                        ui = UI(show=lambda _: None, forms=forms)
                        with ui.option_view(tr(title), options):
                            self.assertEqual(forms.option_guide.entries, guide.entries)
                            self.assertEqual(ui.step_views['options'], forms.option_guide.text_lines())

    def test_schema_overview_explains_the_feature_before_option_guidance(self):
        for language in ('en', 'zh-CN'):
            with self.subTest(language=language), use_language(language):
                overview = tr(AWSWizard.NODE_PURPOSES['schema'])
                self.assertEqual(overview, tr('Schema Registry stores descriptions of Kafka message formats for producers and consumers.'))
                guide = option_guide(tr('Schema Registry'), [('off', 'Disabled'), ('on', 'Enabled')])
                self.assertTrue(all(row['when'] and row['effect'] for row in guide.entries))
                self.assertNotIn(overview, guide.text_lines())

    def test_plain_direct_wal_guidance_uses_the_same_order_without_changing_choice(self):
        for language in ('en', 'zh-CN'):
            with self.subTest(language=language), use_language(language):
                options = [('fsx', 'Same label'), ('efs', 'Same label'), ('s3', 'Same label')]
                title = tr('Kafka WAL storage')
                guide = option_guide(title, options)
                lines = []
                answers = iter([':options', '2'])
                ui = UI(lambda _: next(answers), lines.append)
                selected, _ = ui.choose(title, lambda: options, lambda row: row[1],
                                        lambda row: row[0], options[0], refresh=False)
                self.assertEqual(selected, 'efs')
                rendered = '\n'.join(lines)
                for entry in guide.entries:
                    self.assertIn(entry['when'], rendered)
                    self.assertIn(entry['effect'], rendered)

    def test_option_details_for_dynamic_titles_and_shared_prompts(self):
        with use_language('zh-CN'):
            title = tr('How will you create Kafka cluster {0}?', 'test-kafka')
            details = option_details(title, [('handoff', '交接')])
            self.assertEqual(details[0], tr('Options for {0}', title))
            self.assertIn('交接', details)
            self.assertTrue(any(line.startswith('适用') or line.startswith('何时') for line in details))

        title = 'How do you want to continue?'
        retry = [('retry', 'Retry')]
        preflight = option_details('How do you want to resolve the AWS check?', retry)
        browser = option_details(title, [*retry, ('url', 'Use another URL')])
        self.assertTrue(any('repeats the identity check' in line for line in preflight))
        self.assertTrue(any('checks the login page' in line for line in browser))

    def test_option_details_follow_the_combined_repair_menu_and_confirmation(self):
        with use_language('zh-CN'):
            title = tr('Who will prepare the deployment?')
            normal = option_details(title, [('local', '由本机执行')])
            failed = option_details(title, [('repair', '查看修复方案')])
            self.assertNotIn('查看修复方案', normal)
            self.assertIn('查看修复方案', failed)
            self.assertTrue(any('看完每项改动的影响' in line for line in failed))
            confirm = option_details(tr('Apply the proposed repairs and retry deployment preparation?'),
                                     [('cancel', '返回'), ('apply', '应用')])
            self.assertIn('返回', confirm)
            self.assertIn('应用', confirm)
            self.assertTrue(any('自动重试部署准备' in line for line in confirm))
            self.assertTrue(any('交给管理员' in line for line in confirm))

    def test_console_installation_details_follow_handoff_and_manual_verification(self):
        with use_language('zh-CN'):
            title = tr('How will you install AutoMQ Console?')
            initial = [('local', '本机代执行'), ('handoff', '交接安装包'), ('later', '稍后安装')]
            before = option_details(title, initial)
            after = option_details(title, [*initial, ('installed', '核对本次安装')])
            self.assertNotIn('核对本次安装', before)
            self.assertIn('核对本次安装', after)
            self.assertTrue(any('与同事核对后' in line for line in after))
            checks = option_details(tr('Has your colleague verified this Console installation?'),
                                    [('back', '返回安装菜单'), ('verified', '已核验')])
            self.assertTrue(any('看到的是另一个 Console' in line for line in checks))
            self.assertTrue(any('根据你的确认继续配置 Kafka' in line for line in checks))

    def test_plain_option_details_return_to_the_same_menu(self):
        answers = iter([':options', 'api'])
        messages = []
        ui = UI(lambda _: next(answers), messages.append)
        title = 'How will you open Console?'
        options = [('url', 'Use an existing HTTPS address'), ('api', 'Use OpenAPI only')]
        choice = ui.choose(title, lambda: options, lambda row: row[1],
                           lambda row: row[0], options[0], refresh=False)
        self.assertEqual(choice[0], 'api')
        self.assertIn('Options for ' + title, messages)
        self.assertNotIn('options', ui.step_views)

    def test_cli_help_defaults_to_english_and_accepts_explicit_chinese(self):
        setup = Path(inspect.getfile(Wizard))
        environment = {**os.environ, 'LANG': 'zh_CN.UTF-8', 'LC_ALL': 'zh_CN.UTF-8'}
        en = subprocess.check_output([sys.executable, str(setup), '--help'], text=True, env=environment)
        zh = subprocess.check_output([sys.executable, str(setup), '--lang', 'zh-CN', '--help'], text=True)
        self.assertIn('Interactive AWS AutoMQ setup', en)
        self.assertNotRegex(en, r'[\u3400-\u4dbf\u4e00-\u9fff]')
        self.assertIn('AWS AutoMQ 安装向导', zh)
        self.assertIn('--instance-configs', zh)
        self.assertIn('fixed during a run', ' '.join(en.split()))
        self.assertIn('运行期间不可切换', ' '.join(zh.split()))

    def test_fresh_cli_keeps_the_launch_language_at_the_first_prompt(self):
        setup = Path(inspect.getfile(Wizard))
        with tempfile.TemporaryDirectory() as cwd:
            for language, section in (('en', 'Step 1'), ('zh-CN', '第 1 步')):
                with self.subTest(language=language):
                    result = subprocess.run(
                        [sys.executable, str(setup), '--lang', language, '--ui', 'plain',
                         '--output', str(Path(cwd) / language)],
                        input=':language\n', capture_output=True, text=True, timeout=10,
                    )
                    self.assertEqual(result.returncode, 130)
                    self.assertIn(section, result.stdout)
                    self.assertNotIn('Step 1' if language == 'zh-CN' else '第 1 步', result.stdout)
                    self.assertNotIn('Step 2' if language == 'en' else '第 2 步', result.stdout)
                    self.assertNotIn('--lang', result.stdout.split(section, 1)[0])
                    self.assertIn('--lang ' + language, result.stdout)
                    self.assertNotIn('You cannot switch languages', result.stdout)
                    self.assertNotIn('向导运行期间不可切换语言', result.stdout)
                    self.assertNotIn('1. English', result.stdout)
                    self.assertNotIn('1. 简体中文', result.stdout)

    def test_cli_quick_start_shows_commands_without_starting_setup(self):
        setup = Path(inspect.getfile(Wizard))
        environment = {**os.environ, 'LANG': 'zh_CN.UTF-8', 'LC_ALL': 'zh_CN.UTF-8'}
        with tempfile.TemporaryDirectory() as cwd:
            for flags, heading in (([], 'Start a new setup'), (['--lang', 'zh-CN'], '开始新配置')):
                with self.subTest(flags=flags):
                    result = subprocess.run([sys.executable, str(setup), *flags], cwd=cwd,
                                            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
                                            env=environment)
                    self.assertEqual(result.stderr, '')
                    self.assertIn(heading, result.stdout)
                    if flags:
                        self.assertIn('向导运行期间不可切换语言', result.stdout)
                        self.assertIn('新输出目录', result.stdout)
                    else:
                        self.assertIn('You cannot switch languages while the wizard is running.', result.stdout)
                        self.assertIn('start a new setup in a new output folder', result.stdout)
                    if flags:
                        self.assertIn('--lang zh-CN --output', result.stdout)
                    else:
                        self.assertNotRegex(result.stdout, r'[\u3400-\u4dbf\u4e00-\u9fff]')
                    for command in ('--output', '--deploy-from', '--open-console-from',
                                    '--cleanup-from ./automq-deployment', '--help'):
                        self.assertIn(command, result.stdout)
                    self.assertNotIn('--cleanup-from ./automq-deployment --preview', result.stdout)
                    self.assertEqual(list(Path(cwd).iterdir()), [])

    def test_menu_and_aws_error_preserve_ids_and_error_codes(self):
        messages = []
        with use_language('zh-CN'):
            answers = iter(['private', 'yes'])
            with tempfile.TemporaryDirectory() as temp:
                wizard = AWSWizard(Path(temp) / 'bundle', UI(lambda _: next(answers), messages.append))
                wizard.dns_mode()
                wizard.ui.confirm(tr('Confirm configuration and reviewed policies. Creating the cluster is a later user-executed operation.'))
            self.assertEqual(wizard.state['dns_mode'], 'private')
            aws = AWS('us-east-1', runner=lambda *a, **k: subprocess.CompletedProcess(
                [], 254, '', 'An error occurred (NoSuchEntity) when calling GetOpenIDConnectProvider: test'))
            with self.assertRaises(AWSReadError) as error:
                aws.read('iam', 'get-open-id-connect-provider')
            self.assertEqual(error.exception.code, 'NoSuchEntity')
            self.assertIn('失败', str(error.exception))
        self.assertIn('DNS 模式', messages)
        self.assertIn('yes. 确认并继续', messages)
        self.assertEqual(tr('DNS mode'), 'DNS mode')

    def test_cluster_payload_and_policy_artifacts_match_between_languages(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            for lang in ('en', 'zh-CN'):
                with use_language(lang):
                    export(directory / lang, fixture())
            for filename in ('cluster-request.json', 'review.json', 'cluster-role-policy.json',
                             'console-role-policy.json', 'generate-curl.sh'):
                self.assertEqual((directory / 'en' / filename).read_bytes(), (directory / 'zh-CN' / filename).read_bytes())

    def test_catalog_covers_marked_messages_and_preserves_format_parameters(self):
        messages = catalog('zh-CN')
        self.assertGreater(len(messages), 300)
        for title in (*Wizard.NODE_TITLES.values(), *AWSWizard.NODE_TITLES.values()):
            self.assertIn(title, messages)
        self.assertEqual(AWSWizard.NODE_TITLES.keys() - AWSWizard.RETIRED_NODES, AWSWizard.NODE_PURPOSES.keys())
        for purpose in AWSWizard.NODE_PURPOSES.values():
            self.assertTrue(purpose.strip())
            self.assertIn(purpose, messages)
            self.assertTrue(messages[purpose].strip())
        for path in Path(inspect.getfile(Wizard)).parent.glob('*.py'):
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'tr'
                        and node.args and isinstance(node.args[0], ast.Constant)):
                    continue
                message = node.args[0].value
                self.assertIn(message, messages, f'{path.name}:{node.lineno}')
                if len(node.args) > 1:
                    source = sorted(field for _, field, _, _ in Formatter().parse(message) if field is not None)
                    target = sorted(field for _, field, _, _ in Formatter().parse(messages[message]) if field is not None)
                    self.assertEqual(source, target, message)
