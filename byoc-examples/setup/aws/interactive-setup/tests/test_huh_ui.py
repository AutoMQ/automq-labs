"""Exercise the compiled Huh frontend with real terminal keystrokes."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest

SETUP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SETUP))
from huh_ui import HELPER
from test_terminal import TerminalSession


@unittest.skipUnless(HELPER.is_file() and os.access(HELPER, os.X_OK), 'Build the optional Huh executable to test its terminal UI.')
class HuhTerminalTests(TerminalSession):
    def test_ctrl_c_in_second_step_resumes_at_that_menu(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / 'out'
            process, expect, send, output = self.terminal([
                str(SETUP / 'setup.py'), '--ui', 'huh', '--output', str(folder)], no_color=True)
            expect('Press Enter to start')
            send(b'\r')
            expect('Discover AWS resources')
            expect('Enter resources manually')
            send(b'\r')
            expect('Use an existing Console')
            send(b'\x03')
            expect('--deploy-from')
            self.assertEqual(process.wait(timeout=5), 130)
            self.assertNotIn(b'--open-console-from', output)
            second, expect, send, output = self.terminal([
                str(SETUP / 'setup.py'), '--ui', 'huh', '--deploy-from', str(folder)], no_color=True)
            expect('Use an existing Console')
            self.assertNotIn(b'How should the wizard get your AWS resources?', output)
            self.assertNotIn(b'How will you enter AWS resources?', output)
            self.assertNotIn(b'Welcome to the AutoMQ setup wizard', output)
            send(b'\x03')
            expect('--deploy-from')
            self.assertEqual(second.wait(timeout=5), 130)

    def test_console_menu_distinguishes_heading_overview_and_controls(self):
        for mode, no_color in (('huh', False), ('huh', True), ('plain', False), ('plain', True)):
            with self.subTest(mode=mode, no_color=no_color), tempfile.TemporaryDirectory() as directory:
                process, expect, send, output = self.terminal([
                    str(SETUP / 'setup.py'), '--lang', 'zh-CN', '--ui', mode,
                    '--output', str(Path(directory) / 'out'),
                ], columns=48, no_color=no_color)
                expect('按 Enter 开始')
                send(b'\r')
                expect('你想用哪种方式填写 AWS 资源？')
                if mode == 'plain':
                    expect('> ')
                else:
                    expect('自动发现（有只读权限时推荐）')
                send(b'\r')
                expect('第 2 步')
                expect('你想如何部署 AutoMQ？')
                expect('官方文档')
                if mode == 'plain':
                    expect('> ')

                raw = output.decode(errors='replace')
                screen = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', raw).replace('\r', '')
                step = screen[screen.index('第 2 步'):]
                self.assertIn('第 2 步 · 选择部署方式\n\n步骤说明', step)
                self.assertIn('你想如何部署 AutoMQ？', step)
                self.assertNotIn('Software', step)
                self.assertNotIn('BYOC', step)
                self.assertIn('无需安装 Console（直接部署到 EKS）', step)
                self.assertNotIn('│', step)
                if mode == 'huh':
                    self.assertIn('\n  > 安装新的 Console（推荐首次搭建时使用）\n', step)
                    self.assertIn('无需安装 Console（直接部署到 EKS）\n\n快捷键', step)
                    self.assertRegex(step, r'\[Esc\] 返回\n[ \t]+\[F2\] 查看摘要')
                else:
                    self.assertIn('你想如何部署 AutoMQ？\n\n  1. 安装新的 Console', step)
                    self.assertIn('\n\nb. 返回\n快捷键', step)
                if not no_color:
                    for label in ('自动发现', '手动填写'):
                        self.assertIn(f'\x1b[1;36m{label}\x1b[0m', raw)
                    self.assertIn('\x1b[1;34m第 2 步 · 选择部署方式', raw)
                    self.assertIn('\x1b[1;36m步骤说明\x1b[0m\r\n\x1b[2mAutoMQ Console 是', raw)
                    self.assertIn(('\x1b[36;1m' if mode == 'huh' else '\x1b[1;36m') + '你想如何部署 AutoMQ？', raw)
                    if mode == 'huh':
                        self.assertIn('\x1b[34;1m  > 安装新的 Console', raw)
                        self.assertIn('[Enter] \x1b[2m选择', raw)
                    else:
                        self.assertIn('\x1b[0mF2 \x1b[2m查看摘要', raw)
                else:
                    self.assertNotIn('\x1b[2m', raw[raw.index('第 2 步'):])

                send(b'\r')
                expect('输入内容会隐藏。')
                expect('官方文档')
                expect('> ')
                send(b'\x04')
                self.assertEqual(process.wait(timeout=5), 130)

    def test_no_console_dialog_defaults_to_back_and_requires_confirmation(self):
        with tempfile.TemporaryDirectory() as directory:
            process, expect, send, output = self.terminal([
                str(SETUP / 'setup.py'), '--lang', 'zh-CN', '--ui', 'huh',
                '--output', str(Path(directory) / 'out'),
            ], columns=48, no_color=True)
            expect('按 Enter 开始')
            send(b'\r')
            expect('自动发现（有只读权限时推荐）')
            send(b'\r')

            for action in (b'\r', b'\x1b', b'\x1b[C\r'):
                expect('无需安装 Console（直接部署到 EKS）')
                expect('快捷键')
                send(b'\x1b[B\x1b[B\r')
                expect('确认无需 Console，直接部署 Kafka？')
                expect('此方式适合有高度定制')
                expect('通过 Helm 将 Kafka')
                expect('如果希望获得托管式体验')
                expect('继续配置 EKS')
                expect('返回选择')
                expect('╯')
                self.assertNotIn('第 3 步'.encode(), output)
                self.assertNotIn('已选：无需安装 Console'.encode(), output)
                send(action)

            expect('已选：无需安装 Console')
            expect('第 3 步')
            expect('Kafka 部署区域')
            self.stop(process)

    def test_network_details_are_opened_on_request(self):
        code = '''
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
from huh_ui import HuhForms
from i18n import use_language
from setup import UI, Wizard
from test_endpoints import FakeAWS, gateway

with use_language('zh-CN'), TemporaryDirectory() as temp:
    wizard = Wizard(Path(temp) / 'bundle', UI(forms=HuhForms.for_terminal('huh')))
    wizard.ui.preparation_target = {'account': '123456789012', 'region': 'us-east-1'}
    wizard.aws = FakeAWS([gateway(RouteTableIds=[])])
    wizard.state.update(home={'region': 'us-east-1'}, name='test', vpc={'VpcId': 'vpc-test'})

    def modify(command, **kwargs):
        assert '--add-route-table-ids rtb-main' in Path(command[1]).read_text()
        wizard.aws.endpoints[0]['RouteTableIds'].append('rtb-main')

    with patch('deployment_preparation.verify_preparation_account'), patch('deployment_preparation.run', side_effect=modify):
        wizard.check_service_access(['subnet-b'])
    print('VERIFICATION=' + wizard.state['service_access']['verification'], flush=True)
'''
        process, expect, send, output = self.terminal(['-c', code, str(SETUP / 'tests')], columns=110, no_color=True)
        expect('核对部署网络')
        expect('> 由向导修复 S3 路由并重新检查网络')
        expect('查看 S3 修复命令')
        expect('[d] 查看网络详情')
        self.assertNotIn(b'rtb-main', output)
        send(b'd')
        expect('网络配置对部署的影响')
        expect('管理 Kafka 客户端用于解析接入地址的 DNS 记录。')
        expect('subnet-b → rtb-main')
        expect('> 由向导修复 S3 路由并重新检查网络')
        send(b'\x1b[B\r')
        expect('aws ec2 modify-vpc-endpoint')
        expect('> 由向导修复 S3 路由并重新检查网络')
        send(b'\r')
        expect('待关联的路由表 · rtb-main')
        expect('确认并执行')
        send(b'\x1b[A\r')
        expect('S3 路由检查通过')
        expect('VERIFICATION=configuration-checked')
        self.assertEqual(process.wait(timeout=5), 0)

    def test_recommended_sizing_and_schema_focus_in_both_languages(self):
        code = """
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
from flows import AWSWizard
from huh_ui import HuhForms
from i18n import use_language
from setup import UI

with TemporaryDirectory() as directory, use_language(sys.argv[1]):
    wizard = AWSWizard(Path(directory) / 'out', UI(forms=HuhForms.for_terminal('huh')))
    wizard.sizing()
    print('SIZING=' + wizard.state['sizing_mode'], flush=True)
    wizard.schema()
    print('SCHEMA=' + str(wizard.state['schema']), flush=True)
"""
        from option_details import recommendation_label
        from i18n import tr, use_language

        for language in ('en', 'zh-CN'):
            with self.subTest(language=language), use_language(language):
                sizing = recommendation_label('Quick start with three nodes', tr('a trial has no workload estimates'))
                schema = recommendation_label('Disabled', tr('your applications do not need a schema registry'))
                process, expect, send, _ = self.terminal(['-c', code, language], columns=120, no_color=True)
                expect('> ' + sizing)
                send(b'\r')
                expect('SIZING=quick')
                expect('> ' + schema)
                send(b'\r')
                expect('SCHEMA=False')
                self.assertEqual(process.wait(timeout=5), 0)

    def test_narrow_menu_displays_alternatives_before_enter(self):
        code = """
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
from flows import AWSWizard
from huh_ui import HuhForms
from i18n import use_language
from setup import UI

with TemporaryDirectory() as directory, use_language(sys.argv[1]):
    wizard = AWSWizard(Path(directory) / 'out', UI(forms=HuhForms.for_terminal('huh')))
    wizard.sizing()
    print('SIZING=' + wizard.state['sizing_mode'], flush=True)
    wizard.state.update(console_mode='new', console_deploy='IAAS', deploy_type='IAAS', configuration_mode='manual')
    wizard.data_bucket()
"""
        for language in ('en', 'zh-CN'):
            zh = language == 'zh-CN'
            with self.subTest(language=language):
                process, expect, send, output = self.terminal(['-c', code, language], columns=48, rows=24, no_color=True)
                expect('快速开始' if zh else 'Quick start')
                expect('按业务流量规划' if zh else 'Plan capacity')
                send(b'\r')
                expect('SIZING=quick')
                expect('由 Console 代建桶' if zh else 'Console-managed')
                expect('不支持' if zh else 'Unavailable')
                expect('填写已有 Kafka 数据桶名称' if zh else 'Enter an existing Kafka data bucket name')
                self.stop(process)

    def test_invalid_saved_planning_choice_requires_huh_selection(self):
        code = '''
from pathlib import Path
from tempfile import TemporaryDirectory
import sys

from flows import AWSWizard
from huh_ui import HuhForms
from i18n import use_language
from setup import UI

with TemporaryDirectory() as directory, use_language(sys.argv[1]):
    wizard = AWSWizard(Path(directory) / 'out', UI(forms=HuhForms.for_terminal('huh')))
    wizard.state['_choices'] = {'fixture.display': 'removed'}
    value = wizard.option('Display preference', [('compact', 'Compact'), ('detailed', 'Detailed')],
                          option_id='fixture.display')
    print('CHOICE=' + value, flush=True)
    print('SAVED=' + wizard.state['_choices']['fixture.display'], flush=True)
'''
        for language, notice in (
                ('en', 'Your saved selection is no longer available.'),
                ('zh-CN', '此前保存的选项已不可用。')):
            with self.subTest(language=language):
                process, expect, send, output = self.terminal(
                    ['-c', code, language], columns=100, no_color=True)
                expect(notice)
                expect('Display preference')
                expect('Compact')
                expect('Detailed')
                self.assertIsNone(process.poll())
                self.assertNotIn(b'CHOICE=', output)
                self.assertNotIn(b'SAVED=', output)

                self.assertNotIn(b'> Compact', output)
                send(b'\r\x1b[B')
                expect('> Compact')
                send(b'\x1b[B')
                expect('> Detailed')
                send(b'\r')
                expect('CHOICE=detailed')
                expect('SAVED=detailed')
                self.assertEqual(process.wait(timeout=5), 0)

    def test_option_details_show_current_options_and_preserve_selection(self):
        code = '''
from huh_ui import HuhForms
from setup import UI

ui = UI(forms=HuhForms.for_terminal('huh'))
options = [('url', 'Use an existing HTTPS address'), ('local', 'Open a temporary connection'),
           ('api', 'Use OpenAPI only')]
choice = ui.choose('How will you open Console?', lambda: options, lambda row: row[1],
                   lambda row: row[0], options[0], refresh=False)
print('CHOICE=' + choice[0], flush=True)
'''
        process, expect, send, output = self.terminal(['-c', code], columns=108, no_color=True)
        expect('[F3] Option details')
        send(b'\x1b[B')
        expect('> Open a temporary connection')
        send(b'\x1bOR')
        expect('Options for How will you open Console?')
        expect('▾ Open a temporary connection')
        expect('When to choose it')
        expect('What happens next')
        self.assertNotIn(b'Application Load Balancer', output)
        send(b'\x1b[B')
        expect('▾ Use OpenAPI only')
        send(b'\x1b')
        expect('> Open a temporary connection')
        send(b'\r')
        expect('CHOICE=local')
        self.assertEqual(process.wait(timeout=5), 0)

    def test_planning_guidance_tracks_reordered_options_with_duplicate_labels(self):
        code = '''
from huh_ui import HuhForms
from setup import UI

ui = UI(forms=HuhForms.for_terminal('huh'))
options = [('fsx', 'Same label'), ('efs', 'Same label'), ('s3', 'Same label')]
choice = ui.choose('Kafka WAL storage', lambda: options, lambda row: row[1],
                   lambda row: row[0], options[0], refresh=False)
print('CHOICE=' + choice[0], flush=True)
'''
        process, expect, send, output = self.terminal(['-c', code], columns=110, no_color=True)
        expect('[F3] Option details')
        send(b'\x1b[B')
        expect('> Same label')
        send(b'\x1bOR')
        expect('Options for Kafka WAL storage')
        expect('The wizard calculates EFS throughput')
        send(b'\x1b[B')
        expect('Kafka does not need a shared file system for the WAL.')
        send(b'\x1b')
        expect('> Same label')
        send(b'\r')
        expect('CHOICE=efs')
        self.assertEqual(process.wait(timeout=5), 0)

    def test_browsing_multiselect_guidance_preserves_checked_values(self):
        code = '''
from huh_ui import HuhForms
from setup import UI

ui = UI(forms=HuhForms.for_terminal('huh'))
with ui.option_view('Kafka transport', [('plaintext', 'Plaintext'), ('tls', 'TLS')]):
    value = ui.multi('Kafka transport', ['Plaintext', 'TLS'], '1', None, [])
print('CHECKED=' + value, flush=True)
'''
        process, expect, send, _ = self.terminal(['-c', code], columns=64, no_color=True)
        expect('[F3] Option details')
        send(b'\x1b[B')
        send(b'\x1bOR')
        expect('▾ TLS')
        send(b'\x1b[A')
        expect('▾ Plaintext')
        send(b'\x1b')
        expect('[F3] Option details')
        send(b'\r')
        expect('CHECKED=1')
        self.assertEqual(process.wait(timeout=5), 0)

    def test_summary_and_reference_views_keep_form_input(self):
        code = '''
import hashlib
from huh_ui import HuhForms
from setup import UI

ui = UI(forms=HuhForms.for_terminal('huh'))
summary = ['Kafka cluster name: existing-choice', *[f'Choice {index}' for index in range(40)], 'Last confirmed choice']
ui.set_step_info(summary, ['AWS EKS', 'https://docs.aws.amazon.com/eks/'])
print('VALUE=' + ui.prompt('Enter name'), flush=True)
print('DIGEST=' + hashlib.sha256(ui.secret('Enter password').encode()).hexdigest(), flush=True)
'''
        process, expect, send, output = self.terminal(['-c', code], columns=100, no_color=True)
        expect('Enter name')
        expect('Keyboard shortcuts  [Enter] Submit')
        expect('[F2] View summary')
        # Send one paste event so Huh renders the prefix in one frame.
        # Per-key redraws can emit only the changed suffix in the PTY stream.
        send(b'\x1b[200~before-\x1b[201~')
        expect('before-')
        send(b'\x1bOQ')
        expect('╭─')
        expect('Current deployment summary')
        expect('Review the deployment settings you have confirmed so far.')
        expect('Kafka cluster name: existing-choice')
        expect('Esc return to the step')
        expect('╰─')
        self.assertNotIn(b'Last confirmed choice', output)
        send(b'\x1b[6~')
        expect('Last confirmed choice')
        send(b'\x0c')
        expect('Official documentation for this step')
        expect('Use these guides to check the requirements and configuration for this step.')
        expect('https://docs.aws.amazon.com/eks/')
        send(b'\x1b')
        expect('before-')
        send(b'after\r')
        expect('VALUE=before-after')
        expect('Enter password')
        secret = b'local-fixture-password'
        send(b'\x1b[200~' + secret + b'\x1b[201~')
        expect('Paste received. Press Enter to submit.')
        send(b'\x1bOQ')
        expect('Current deployment summary')
        send(b'\x1b')
        expect('Enter password')
        send(b'\r')
        expect('DIGEST=' + hashlib.sha256(secret).hexdigest())
        self.assertNotIn(secret, output)
        self.assertEqual(process.wait(timeout=5), 0)

    def test_eks_checks_can_run_locally_without_prompting_for_a_file(self):
        code = '''
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
from flows import AWSWizard
from huh_ui import HuhForms
from i18n import use_language
from setup import UI
from test_complete import cluster, evidence
from test_setup import fixture

with use_language('zh-CN'), TemporaryDirectory() as temp:
    wizard = AWSWizard(Path(temp) / 'bundle', UI(forms=HuhForms.for_terminal('huh')))
    wizard.state.update(fixture(), wal='FSWAL')
    with (patch('eks.run_evidence_check', return_value=json.dumps(evidence())),
          patch.object(wizard, 'precheck_eks_access', return_value=True),
          patch.object(wizard, '_eks_access_env', None, create=True)):
        result = wizard.collect_evidence(cluster(), 'automq-eks')
    print('READY=' + str(result['readyNodes']), flush=True)
'''
        process, expect, send, output = self.terminal(['-c', code, str(SETUP / 'tests')], columns=110, no_color=True)
        expect('> 由本机查询 EKS 集群 test-eks 的节点和插件')
        expect('导入已有 EKS 检查结果')
        send(b'\r')
        expect('READY=1')
        self.assertNotIn('确认并继续'.encode(), output)
        self.assertNotIn('EKS 检查结果文件路径'.encode(), output)
        self.assertEqual(process.wait(timeout=5), 0)

    def test_plaintext_kafka_authentication_accepts_anonymous_default(self):
        code = '''
from pathlib import Path
from tempfile import TemporaryDirectory
from flows import AWSWizard
from huh_ui import HuhForms
from i18n import use_language
from setup import UI

with use_language('zh-CN'), TemporaryDirectory() as temp:
    wizard = AWSWizard(Path(temp) / 'bundle', UI(forms=HuhForms.for_terminal('huh')))
    wizard.state['transport'] = ['plaintext']
    wizard.authentication()
    print('AUTH=' + ','.join(wizard.state['auth']), flush=True)
'''
        process, expect, send, _ = self.terminal(['-c', code], columns=100, no_color=True)
        expect('Kafka 认证方式')
        expect('匿名访问（无需凭据）')
        send(b'\r')
        expect('PLAINTEXT：TCP 9092')
        expect('AUTH=anonymous')
        self.assertEqual(process.wait(timeout=5), 0)

    def test_private_zone_creation_confirms_then_selects_the_new_zone(self):
        code = '''
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
sys.path.insert(0, sys.argv[1])
from core import AWS
from flows import AWSWizard
from huh_ui import HuhForms
from i18n import use_language
from setup import UI
from test_private_zone import PrivateZoneRunner
from test_setup import fixture

with use_language('zh-CN'), TemporaryDirectory() as temp:
    directory = Path(temp) / 'bundle'
    runner = PrivateZoneRunner(directory, '')
    wizard = AWSWizard(directory, UI(forms=HuhForms.for_terminal('huh')))
    wizard.state.update(fixture(), dns_mode='private')
    wizard.aws = AWS('us-east-1', runner)
    wizard.dns()
    print('SELECTED=' + wizard.state['zone']['Id'], flush=True)
'''
        process, expect, send, output = self.terminal(['-c', code, str(SETUP / 'tests')], columns=110, no_color=True)
        expect('> 复用已有私有托管区域')
        expect('由向导新建私有托管区域')
        self.assertNotIn(b'test-123.automq.internal', output)
        send(b'\x1b[B\r')
        expect('私有托管区：test-123.automq.internal')
        expect('> 用当前 AWS 身份在 Route 53 创建私有托管区')
        send(b'\r')
        expect('确认后，向导会立即使用当前 AWS 身份创建 Route 53 私有托管区域')
        expect('确认并继续')
        self.assertNotIn('已创建私有托管区'.encode(), output)
        send(b'\x1b[D\r')
        expect('已创建私有托管区 test-123.automq.internal')
        expect('SELECTED=ZNEW')
        self.assertEqual(process.wait(timeout=5), 0)

    def test_eks_blocker_is_visible_and_recheck_enables_a_valid_cluster(self):
        code = '''
from pathlib import Path
from tempfile import TemporaryDirectory
from flows import AWSWizard
from huh_ui import HuhForms
from i18n import use_language
from setup import UI

class AWS:
    region = 'us-east-1'
    checks = 0

    def read(self, service, operation, *args):
        if operation == 'list-clusters':
            self.checks += 1
            return {'clusters': ['test-eks']}
        name = args[-1]
        return {'cluster': {'name': name, 'status': 'ACTIVE' if self.checks > 1 else 'CREATING',
                'resourcesVpcConfig': {'vpcId': 'vpc-case'}, 'accessConfig': {'authenticationMode': 'API'},
                'arn': 'arn:aws:eks:us-east-1:123456789012:cluster/' + name, 'version': '1.35'}}

with use_language('zh-CN'), TemporaryDirectory() as temp:
    wizard = AWSWizard(Path(temp) / 'bundle', UI(forms=HuhForms.for_terminal('huh')))
    wizard.state['vpc'] = {'VpcId': 'vpc-case'}
    wizard.aws = AWS()
    wizard.ui.manual_available = True
    print('SELECTED=' + wizard.choose_eks()['name'], flush=True)
'''
        process, expect, send, output = self.terminal(['-c', code], columns=110, no_color=True)
        expect('无法继续 · 当前 VPC 没有符合要求的 EKS 集群')
        expect('此步骤要求 EKS 集群同时满足以下条件。')
        expect('当前 VPC 有 1 个集群正在创建或更新。')
        expect('在当前 VPC 准备 EKS 集群。')
        expect('选中通过校验的 EKS 集群后才能继续。')
        expect('> 重新检查 EKS 集群')
        self.assertNotIn('查看资源未列出的原因'.encode(), output)
        self.assertNotIn('手动填写资源信息'.encode(), output)
        send(b'\r')
        expect('> test-eks')
        send(b'\r')
        expect('SELECTED=test-eks')
        self.assertEqual(process.wait(timeout=5), 0)

    def test_eks_error_menu_offers_direct_vpc_selection_when_another_vpc_can_work(self):
        code = '''
from pathlib import Path
from tempfile import TemporaryDirectory
from core import Back
from flows import AWSWizard
from huh_ui import HuhForms
from i18n import use_language
from setup import UI

class AWS:
    region = 'us-east-1'

    def read(self, service, operation, *args):
        if operation == 'list-clusters':
            return {'clusters': ['test-eks']}
        return {'cluster': {'name': 'test-eks', 'status': 'ACTIVE', 'version': '1.35',
                            'resourcesVpcConfig': {'vpcId': 'vpc-other'},
                            'accessConfig': {'authenticationMode': 'API'},
                            'arn': 'arn:aws:eks:us-east-1:123456789012:cluster/test-eks'}}

with use_language('zh-CN'), TemporaryDirectory() as temp:
    wizard = AWSWizard(Path(temp) / 'bundle', UI(forms=HuhForms.for_terminal('huh')))
    wizard.state['vpc'] = {'VpcId': 'vpc-current'}
    wizard.aws = AWS()
    try:
        wizard.choose_eks()
    except Back as back:
        print('RETURN=' + back.target, flush=True)
'''
        process, expect, send, _ = self.terminal(['-c', code], columns=110, no_color=True)
        expect('选择「重新选择 VPC」')
        expect('> 重新检查 EKS 集群')
        send(b'\x1b[A\r')
        expect('RETURN=context')
        self.assertEqual(process.wait(timeout=5), 0)

    def test_bucket_focus_and_restore_use_only_real_choices(self):
        code = """
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from flows import AWSWizard
from huh_ui import HuhForms
from i18n import use_language
from setup import UI

with TemporaryDirectory() as directory, use_language(sys.argv[1]):
    w = AWSWizard(Path(directory) / 'out', UI(forms=HuhForms.for_terminal('huh')))
    w.delivery = True
    w.ui.native_delivery = True
    w.state.update(console_mode='new', deploy_type='IAAS')
    w.resource = lambda *args: None
    for _ in range(3):
        w.data_bucket()
        print('SAVED=' + w.state['_choices']['kafka.bucket.source'], flush=True)
"""
        from i18n import tr, use_language
        for language in ('zh-CN', 'en'):
            for width in (54, 80):
                with self.subTest(language=language, width=width), use_language(language):
                    process, expect, send, output = self.terminal(['-c', code, language], columns=width, no_color=True)
                    create = tr('Create a dedicated S3 bucket (recommended)')
                    existing = tr('Use an existing S3 data bucket')
                    expect('> ' + create)
                    expect(existing)
                    expect('[F3]')
                    screen = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', output.decode()).replace('\r', '')
                    menu = screen.split(tr('Data Bucket') + '\n', 1)[1].split(tr('Keyboard shortcuts'), 1)[0]
                    self.assertEqual([line.strip() for line in menu.rstrip().splitlines()], ['> ' + create, existing])
                    send(b'\r')
                    expect('SAVED=terraform')
                    expect('> ' + create)
                    send(b'\x1b[B')
                    expect('> ' + existing)
                    send(b'\x1bOR')
                    expect('▾ ' + existing)
                    send(b'\x1b')
                    expect('> ' + existing)
                    send(b'\r')
                    expect('SAVED=existing')
                    expect('> ' + existing)
                    send(b'\r')
                    expect('SAVED=existing')
                    self.assertEqual(process.wait(timeout=5), 0)

    def test_unfocused_filesystem_navigation_and_filtered_choice(self):
        code = """
from pathlib import Path
from tempfile import TemporaryDirectory
from flows import AWSWizard
from huh_ui import HuhForms
from setup import UI
with TemporaryDirectory() as directory:
    w = AWSWizard(Path(directory) / 'out', UI(forms=HuhForms.for_terminal('huh')))
    w.delivery = True
    w.ui.native_delivery = True
    w.confirm_deferred_permissions = lambda message: None
    w.state.update(deploy_type='IAAS', az_count=3, peak=10, wal='FSWAL')
    w.fs_type()
    print('FS=' + w.state['filesystem']['fileSystemType'], flush=True)
"""
        for keys in (b'\r\x1b[A', b'/FSx'):
            with self.subTest(keys=keys):
                process, expect, send, output = self.terminal(['-c', code], columns=54, no_color=True)
                expect('EFS · P50')
                expect('FSx for NetApp')
                expect('[F3]')
                self.assertNotIn(b'> EFS', output)
                send(keys)
                expect('> FSx for NetApp')
                send(b'\r')
                expect('FS=ONTAP_V2')
                self.assertEqual(process.wait(timeout=5), 0)

    def test_direct_wal_enter_keeps_ebs_and_multizone_needs_movement(self):
        code = """
from pathlib import Path
from tempfile import TemporaryDirectory
from flows import AWSWizard
from huh_ui import HuhForms
from setup import UI

with TemporaryDirectory() as temp:
    wizard = AWSWizard(Path(temp) / 'out', UI(forms=HuhForms.for_terminal('huh')))
    wizard.state.update(console_mode='software', deploy_type='K8S', az_count=1, sizing_mode='quick')
    wizard.software_wal()
    print('SINGLE=' + wizard.state['software_fs'], flush=True)
    wizard.state['az_count'] = 3
    wizard.software_wal()
    print('MULTI=' + wizard.state['software_fs'], flush=True)
"""
        process, expect, send, output = self.terminal(['-c', code], columns=48, rows=24, no_color=True)
        expect('> EBS WAL (recommended)')
        send(b'\r')
        expect('SINGLE=ebs')
        expect('Your saved selection is no longer available')
        expect('S3 WAL')
        expect('[F3]')
        self.assertNotIn(b'> S3 WAL', output)
        send(b'\r\x1b[B')
        expect('> S3 WAL')
        send(b'\r')
        expect('MULTI=s3')
        self.assertNotIn(b'S3 WAL (recommended', output)
        self.assertEqual(process.wait(timeout=5), 0)

    def test_script_entrypoint_returns_from_automatic_wal_confirmation(self):
        code = '''
import runpy
import sys
from unittest.mock import patch
from flows import AWSWizard

class FixtureWizard(AWSWizard):
    def run(self, **options):
        self.state.update(deploy_type='K8S', sizing_mode='plan', az_count=3, peak=11)
        self.nodes = ['wal', 'fs_type']
        state = super().run(**options)
        assert 'filesystem' not in state
        print('WAL=' + state['wal'], flush=True)

script = sys.argv.pop(1)
with patch('flows.AWSWizard', FixtureWizard):
    runpy.run_path(script, run_name='__main__')
'''
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory) / 'bundle'
            process, expect, send, output = self.terminal([
                '-c', code, str(SETUP / 'setup.py'), '--ui', 'huh', '--lang', 'zh-CN',
                '--output', str(output_dir),
            ], columns=100, no_color=True)
            expect('按 Enter 开始')
            send(b'\r')
            expect('S3 WAL')
            expect('> EFS WAL（推荐）')
            expect('[F3]')
            self.assertNotIn(b'EBS WAL', output)
            self.assertNotIn(b'> S3 WAL', output)
            send(b'\r')
            expect('已选：EFS WAL（推荐） · P50 20–50 ms')
            expect('确认并继续')
            send(b'\x1b')
            expect('已返回上一步')
            expect('> EFS WAL（推荐）')
            send(b'\x1b[A\r')
            expect('WAL=S3WAL')
            self.assertNotIn(b'Traceback', output)
            self.assertEqual(process.wait(timeout=5), 0)

    def test_cli_accepts_bracketed_home_paste_after_huh_without_echo(self):
        code = """
import sys
import setup

def stop_after_parse(wizard):
    print('PARSED=' + wizard.state['home']['region'], flush=True)
    raise EOFError

setup.Wizard.check_subscription = stop_after_parse
sys.exit(setup.main(sys.argv[1:]))
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'output'
            process, expect, send, output = self.terminal([
                '-c', code, '--ui', 'huh', '--output', str(path),
            ])
            expect('Press Enter to start')
            self.assertFalse(path.exists())
            send(b'\r')
            expect('How should the wizard get your AWS resources?')
            expect('Discover AWS resources')
            expect('Enter resources manually')
            send(b'\r')
            expect('the web interface in your AWS account')
            expect('Use an existing Console')
            send(b'\x1b[B\r')
            expect('Selected: Use an existing Console')
            expect('Get the Console installation command')
            expect('https://console.automq.cloud')
            expect('under Installation Script')
            expect('Ops Bucket')
            expect('Your input is hidden.')
            expect('> ')

            send(b'\x1b[200~https://console.automq.cloud/environment\x1b[201~')
            expect('The installation command could not be accepted')
            expect('Tab  Focus error details')
            expect('> ')
            self.assertNotIn(b'PARSED=', output)
            send(b'\t\r')
            expect('▶ → How to continue')
            expect('Paste it at the hidden prompt.')
            send(b'\r')
            expect('▸ Expand')
            send(b'\x1b')
            expect('> ')
            config = base64.b64encode(json.dumps({
                'environmentId': 'env-fixture', 'clientId': 'fixture', 'clientSecret': 'test-secret',
                'region': 'us-west-2', 'opsBucket': {'bucketName': 'fixture-ops'},
            }).encode())
            command = b'\r\n'.join((b'docker run -d', b'', b'  -e CONFIG=' + config,
                                    b'  -e CLOUD_PROVIDER=aws',
                                    b'  automq.azurecr.io/automq/automq-byoc-console:8.4.13-aws', b''))
            send(b'\x1b[200~' + command + b'\x1b[201~')
            expect('\x1b[?2004l')
            expect('PARSED=us-west-2')
            self.assertNotIn(config, output)
            self.assertNotIn(b'Paste received. Press Enter to submit.', output)
            self.assertEqual(process.wait(timeout=5), 130)

    def test_home_error_details_return_to_the_same_hidden_draft(self):
        code = '''
import hashlib
from core import SetupError
from setup import UI, read_home_command
ui = UI()
ui.show_error('Clipboard rejected', SetupError('Invalid command', recovery=('Copy again.', 'Expanded recovery text')), raw_input=True)
value = read_home_command(ui.show_step_shortcut, retry=True,
                          error_input=ui.show.error_input(ui.error_notice, 'Paste installation command'))
print('DIGEST=' + hashlib.sha256(value.encode()).hexdigest(), flush=True)
'''
        process, expect, send, output = self.terminal(['-c', code], no_color=True)
        expect('Tab  Focus error details')
        expect('> ')
        prefix = b'docker run -e CONFIG=hidden-draft'
        remainder = b' -e CLOUD_PROVIDER=aws \\\r\n\tautomq.azurecr.io/automq/automq-byoc-console:8.4.7-aws'
        send(prefix + b'\t')
        expect('▶ → How to continue')
        send(b'\r')
        expect('Expanded recovery text')
        send(b'\x1b')
        expect('> ')
        send(remainder + b'\r')
        command = (prefix + remainder).replace(b'\r\n', b'\n')
        expect('DIGEST=' + hashlib.sha256(command).hexdigest())
        self.assertEqual(process.wait(timeout=5), 0)
        self.assertNotIn(b'hidden-draft', output)

    def test_helper_without_error_details_shows_recovery_inline(self):
        code = '''
import sys
from unittest.mock import patch
from core import SetupError
from huh_ui import HuhForms
from i18n import use_language
from setup import UI
with use_language(sys.argv[1]), patch.object(HuhForms, 'supports_error_card', return_value=False):
    UI(forms=HuhForms.for_terminal('huh')).show_error(
        'Clipboard rejected', SetupError('Invalid command', recovery=('Copy again.', 'Expanded recovery text'),
                                       details=('SYNTHETIC_PRIVATE_DETAIL',), diagnostic_code='bootstrap-dns'))
'''
        for language, diagnostic in (
                ('en', 'Diagnostic code: bootstrap-dns'),
                ('zh-CN', '诊断代码：bootstrap-dns')):
            with self.subTest(language=language):
                process, expect, _, output = self.terminal(['-c', code, language], no_color=True)
                expect(diagnostic)
                expect('Expanded recovery text')
                self.assertEqual(process.wait(timeout=5), 0)
                self.assertNotIn(b'SYNTHETIC_PRIVATE_DETAIL', output)
                self.assertNotIn(b'Tab  Focus error details', output)

    def test_error_card_pages_details_and_returns_to_focused_input(self):
        code = '''
from core import SetupError
from huh_ui import HuhForms
from setup import UI
ui = UI(forms=HuhForms.for_terminal('huh'))
ui.show_error('Resource validation failed', SetupError('The resource is unavailable.\\n' + '\\n'.join(f'{"CHECK" if number < 20 else "NEXT"}-{number:02}' for number in range(1, 61)),
    details=('SYNTHETIC_PRIVATE_DETAIL',),
    recovery=('Check the resource state.', 'Run the validation again.')))
print('RESULT=' + ui.prompt('Resource identifier', initial='existing-'), flush=True)
'''
        process, expect, send, output = self.terminal(['-c', code], columns=70, no_color=True)
        expect('Resource identifier')
        self.assertNotIn(b'CHECK-01', output)
        send(b'\t')
        expect('▶ • What caused it')
        send(b'\r')
        expect('CHECK-01')
        expect('Page 1 of')
        send(b'\x1b[6~')
        expect('NEXT-20')
        send(b'\x1b')
        expect('Resource identifier')
        send(b'demo\r')
        expect('RESULT=existing-demo')
        self.assertEqual(process.wait(timeout=5), 0)
        self.assertNotIn(b'SYNTHETIC_PRIVATE_DETAIL', output)

    def test_vpc_query_recovery_shows_error_then_resource_labels(self):
        code = '''
from pathlib import Path
from tempfile import TemporaryDirectory
from core import AWSReadError
from flows import AWSWizard
from huh_ui import HuhForms
from i18n import use_language
from setup import UI

class Inventory:
    region = 'us-east-1'
    attempts = 0

    def read(self, service, operation, *args):
        if operation == 'get-caller-identity':
            return {'Account': '123456789012', 'Arn': 'arn:aws:iam::123456789012:role/wizard-operator'}
        if operation == 'describe-vpc-attribute':
            return {'EnableDnsSupport': {'Value': True}, 'EnableDnsHostnames': {'Value': True}}
        self.attempts += 1
        if self.attempts == 1:
            raise AWSReadError('ec2', 'describe-vpcs', 'UnauthorizedOperation',
                               'aws ec2 describe-vpcs --region us-east-1')
        return {'Vpcs': [
            {'VpcId': 'vpc-prod', 'State': 'available', 'CidrBlock': '10.0.0.0/16', 'Tags': [{'Key': 'Name', 'Value': 'vpc-prod-name'}]},
            {'VpcId': 'vpc-dev', 'State': 'available', 'CidrBlock': '10.1.0.0/16'},
            {'VpcId': 'vpc-empty', 'State': 'available', 'CidrBlock': '10.2.0.0/16', 'Tags': [{'Key': 'Name', 'Value': ''}]},
        ]}

with use_language('zh-CN'), TemporaryDirectory() as tmp:
    ui = UI(forms=HuhForms.for_terminal('huh'))
    inventory = Inventory()
    wizard = AWSWizard(Path(tmp) / 'bundle', ui, aws_factory=lambda _: inventory)
    wizard.state.update(home={'region': 'us-east-1'}, console_mode='new')
    wizard.context()
    print('SELECTED=' + wizard.state['vpc']['VpcId'], flush=True)
'''
        process, expect, send, output = self.terminal(['-c', code], columns=100, no_color=True)
        expect('无法读取 us-east-1 的 VPC 列表')
        expect('失败原因')
        expect('AWS 拒绝了向导当前身份的查询。')
        expect('ec2:DescribeVpcs')
        expect('如何继续')
        expect('查看诊断详情和核验命令')
        self.assertNotIn(b'aws ec2 describe-vpcs --region us-east-1', output)
        send(b'd')
        expect('aws sts get-caller-identity --region us-east-1')
        expect('arn:aws:iam::123456789012:role/wizard-operator')
        expect('UnauthorizedOperation')
        expect('aws ec2 describe-vpcs --region us-east-1')
        expect('> 重试')
        send(b'r')
        expect('找到 3 个 VPC。每行对应一个 VPC。')
        expect('VPC ID vpc-prod · Name 标签 vpc-prod-name · IPv4 网段 10.0.0.0/16')
        expect('VPC ID vpc-dev · 未设置 Name 标签 · IPv4 网段 10.1.0.0/16')
        expect('VPC ID vpc-empty · Name 标签为空 · IPv4 网段 10.2.0.0/16')
        expect('快捷键')
        send(b'\x1b[B\r')
        expect('SELECTED=vpc-dev')
        self.assertEqual(process.wait(timeout=5), 0)

    def test_invalid_kafka_name_can_be_edited_in_place(self):
        code = '''
from pathlib import Path
from tempfile import TemporaryDirectory
from huh_ui import HuhForms
from i18n import use_language
from setup import UI, Wizard

with use_language('zh-CN'), TemporaryDirectory() as temp:
    wizard = Wizard(Path(temp) / 'out', UI(forms=HuhForms.for_terminal('huh')))
    wizard.cluster_name()
    print('SAVED=' + wizard.state['name'], flush=True)
'''
        process, expect, send, _ = self.terminal(['-c', code], no_color=True)
        expect('[Enter]')
        send(b'Orders\r')
        expect('可输入 orders-test，再按 Enter。')
        expect('Orders')
        expect('[Enter]')
        send(b'\x15orders-test\r')
        expect('SAVED=orders-test')
        self.assertEqual(process.wait(timeout=5), 0)

    def test_preparation_refresh_search_and_back(self):
        code = """
from pathlib import Path
from tempfile import TemporaryDirectory
from core import Back
from setup import UI
from huh_ui import HuhForms
ui = UI(forms=HuhForms.for_terminal('huh'))
inventories = iter([['other'], ['group-dev', 'group-demo']])
with TemporaryDirectory() as temp:
    command = Path(temp) / 'prepare.sh'
    command.write_text('echo prepare-test\\n')
    result = ui.choose('Managed node group', lambda: next(inventories), str, str, prepare=lambda: command)
    print('RESULT=' + result, flush=True)
try:
    ui.prompt('Additional notes')
except Back:
    print('BACK', flush=True)
"""
        process, expect, send, _ = self.terminal(['-c', code], no_color=True)
        expect('other')
        send(b'c')
        expect('[d] View script contents')
        send(b'd')
        expect('echo prepare-test')
        expect('Back to resource list')
        send(b'\x1b')
        expect('other')
        send(b'c')
        expect('Back to resource list')
        send(b'r')
        expect('group-demo')
        send(b'/\x1b[200~group-demo\x1b[201~\r')
        expect('RESULT=group-demo')
        expect('Additional notes')
        send(b'\x1b')
        expect('BACK')
        self.assertEqual(process.wait(timeout=5), 0)

    def test_resource_actions_are_menu_choices_for_roles_and_shortcuts_for_subnets(self):
        code = '''
from pathlib import Path
from tempfile import TemporaryDirectory
from eks import trust
from flows import AWSWizard
from huh_ui import HuhForms
from i18n import use_language
from setup import UI
from core import ManualEntry

with TemporaryDirectory() as temp, use_language('zh-CN'):
    ui = UI(forms=HuhForms.for_terminal('huh'))
    wizard = AWSWizard(Path(temp) / 'bundle', ui)
    account = '123456789012'
    target = {'name': 'test-eks', 'arn': f'arn:aws:eks:us-east-1:{account}:cluster/test-eks'}
    wizard.state.update(name='priority-test', account=account, deploy_type='K8S', eks=target,
                        namespace='automq', service_account='automq-sa', cluster_binding='pod',
                        configuration_mode='automatic')
    expected_trust = trust(wizard.state, target, 'automq', 'automq-sa', 'pod')

    class AWS:
        region = 'us-east-1'
        subnets = [{'SubnetId': f'subnet-{i:02x}', 'VpcId': 'vpc-test', 'State': 'available',
                    'AvailabilityZone': 'us-east-1a', 'AvailableIpAddressCount': 100,
                    'CidrBlock': f'10.0.{i}.0/24', 'Tags': [{'Key': 'Name', 'Value': f'existing-subnet-{i:02d}'}]}
                   for i in range(30)]

        def read(self, service, operation, *args):
            if (service, operation) == ('ec2', 'describe-subnets'):
                return {'Subnets': self.subnets}
            assert (service, operation) == ('iam', 'list-roles')
            return {'Roles': [{'RoleName': f'existing-role-{i:02d}', 'Arn': f'arn:aws:iam::{account}:role/existing-role-{i:02d}',
                               'AssumeRolePolicyDocument': expected_trust} for i in range(30)]}

    wizard.aws = AWS()
    wizard.identity('cluster_role', 'cluster-role')
    print('CREATE=' + str(wizard.state['cluster_role']['create_on_prepare']), flush=True)
    ui.manual_available = True
    wizard.state['vpc'] = {'VpcId': 'vpc-test'}
    try:
        wizard.discover_subnets('选择测试子网', 1, None, None)
    except ManualEntry:
        print('MANUAL', flush=True)
    wizard.aws.subnets = [wizard.aws.subnets[0], dict(wizard.aws.subnets[1], AvailabilityZone='us-east-1b')]
    try:
        wizard.discover_subnets('选择测试子网', 3, ('us-east-1a', 'us-east-1b', 'us-east-1c'), 8)
    except ManualEntry:
        print('EMPTY_MANUAL', flush=True)
'''
        process, expect, send, output = self.terminal(['-c', code], columns=110, no_color=True)
        expect('准备部署时创建')
        expect('手动填写资源信息')
        expect('existing-role-00')
        send(b'\r')
        expect('CREATE=True')
        role_screen = output.decode(errors='replace').split('CREATE=True', 1)[0]
        self.assertNotIn('[m] 手动填写资源信息', role_screen)
        self.assertNotIn('[c] 准备部署时创建', role_screen)
        expect('选择测试子网')
        expect('[ ] existing-subnet-00')
        expect('[r] 刷新资源')
        expect('[m] 手动填写资源信息')
        send(b'm')
        expect('MANUAL')
        expect('可用区 us-east-1c 缺少符合要求的子网。')
        expect('下一步操作')
        expect('手动填写资源信息')
        send(b'\x1b[A\x1b[A\r')
        expect('EMPTY_MANUAL')
        subnet_screen = output.decode(errors='replace').split('CREATE=True', 1)[1]
        self.assertNotIn('[c]', subnet_screen)
        self.assertNotIn('[ ] 手动填写资源信息', subnet_screen)
        self.assertNotIn('没有找到资源。', subnet_screen)
        empty_screen = subnet_screen.split('下一步操作', 1)[1]
        self.assertNotIn('[m] 手动填写资源信息', empty_screen)
        self.assertEqual(process.wait(timeout=5), 0)

    def test_multiselect_paste_filters_before_accepting_the_search(self):
        code = '''
from huh_ui import HuhForms
from setup import UI
ui = UI(forms=HuhForms.for_terminal('huh'))
print('MULTI=' + ui.multi('Choose node group', ['node-dev', 'enter'], '', 1, ()), flush=True)
'''
        process, expect, send, _ = self.terminal(['-c', code], no_color=True)
        expect('node-dev')
        # A search string that matches a key name must still be treated as text.
        send(b'/\x1b[200~enter\x1b[201~\r \r')
        expect('MULTI=2')
        self.assertEqual(process.wait(timeout=5), 0)

    def test_multiselect_remains_usable_after_navigation_with_no_matches(self):
        code = '''
from huh_ui import HuhForms
from setup import UI
ui = UI(forms=HuhForms.for_terminal('huh'))
print('MULTI=' + ui.multi('Choose node group', ['node-dev', 'node-prod'], '', 1, ()), flush=True)
'''
        process, expect, send, _ = self.terminal(['-c', code], no_color=True)
        expect('node-dev')
        send(b'/\x1b[200~no-match\x1b[201~')
        expect('No matches. Edit the search or press Esc to return to the list.')
        send(b'\x1b[B\r \r')
        expect('MULTI=1')
        self.assertEqual(process.wait(timeout=5), 0)

    def test_huh_multiline_json_and_file_paths(self):
        code = '''
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from flows import AWSWizard
from huh_ui import HuhForms
from setup import UI
ui = UI(forms=HuhForms.for_terminal('huh'))
with TemporaryDirectory() as temp:
    wizard = AWSWizard(Path(temp) / 'out', ui)
    wizard.custom_tags()
    print('TAGS=' + json.dumps(wizard.state['tags']), flush=True)
    wizard.custom_tags()
    print('TAG=' + json.dumps(wizard.state['tags']), flush=True)
    wizard.custom_tags()
    print('CORRECTED=' + json.dumps(wizard.state['tags']), flush=True)
print('PATH=' + ui.prompt('Certificate path'), flush=True)
'''
        process, expect, send, _ = self.terminal(['-c', code], no_color=True)
        expect('{"name":"Environment","value":"dev"}')
        expect('AWS resource tags (optional)')
        tags = [{'name': 'team', 'value': 'a b'}]
        send(b'\x1b[200~' + json.dumps(tags, indent=2).encode() + b'\x1b[201~\r')
        expect('TAGS=' + json.dumps(tags))
        expect('AWS resource tags (optional)')
        send(b'\x1b[200~{"name":"...","value":"..."}\x1b[201~\r')
        expect('TAG=' + json.dumps([{'name': '...', 'value': '...'}]))
        expect('AWS resource tags (optional)')
        send(b'\x1b[200~Team=platform#\x1b[201~\r')
        expect('remove')
        expect('Team=platform#')
        send(b'\x05\x7f\r')
        expect('CORRECTED=' + json.dumps([{'name': 'Team', 'value': 'platform'}]))
        expect('Certificate path')
        send(b'\x1b[200~/tmp/My certificate.pem\x1b[201~\r')
        expect('PATH=/tmp/My certificate.pem')
        self.assertEqual(process.wait(timeout=5), 0)

    def test_huh_hidden_paste_preserves_spaces_and_rejects_multiline(self):
        code = '''
import hashlib
from huh_ui import HuhForms
from setup import UI
ui = UI(forms=HuhForms.for_terminal('huh'))
value = ui.secret('Console password')
print('DIGEST=' + hashlib.sha256(value.encode()).hexdigest(), flush=True)
'''
        process, expect, send, output = self.terminal(['-c', code], no_color=True)
        expect('Console password')
        send(b'\x1b[200~invalid-fixture\r\ntail\x1b[201~\r')
        expect('Paste a single-line value without control characters.')
        secret = b'  huh-fixture-42  '
        send(b'\x1b[200~' + secret + b'\x1b[201~')
        expect('Paste received. Press Enter to submit.')
        self.assertNotIn(b'DIGEST=', output)
        send(b'\r')
        expect('DIGEST=' + hashlib.sha256(secret).hexdigest())
        self.assertNotIn(b'invalid-fixture', output)
        self.assertNotIn(secret, output)
        self.assertEqual(process.wait(timeout=5), 0)

    @unittest.skipUnless(sys.platform == 'darwin', 'This test supplies synthetic text through macOS pbpaste.')
    def test_huh_hidden_clipboard_shortcut_uses_the_same_validation(self):
        code = '''
from huh_ui import HuhForms
from setup import UI
ui = UI(forms=HuhForms.for_terminal('huh'))
assert ui.secret('Console password') == 'valid-fixture'
print('ACCEPTED', flush=True)
'''
        with tempfile.TemporaryDirectory() as directory:
            command = Path(directory) / 'pbpaste'
            command.write_text("#!/bin/sh\nprintf 'shortcut-fixture\\ntail'\n")
            command.chmod(0o700)
            process, expect, send, output = self.terminal(['-c', code], no_color=True,
                extra_env={'PATH': directory + os.pathsep + os.environ.get('PATH', os.defpath)})
            expect('Console password')
            send(b'\x16\r')
            expect('Paste a single-line value without control characters.')
            send(b'valid-fixture\r')
            expect('ACCEPTED')
            self.assertNotIn(b'shortcut-fixture', output)
            self.assertNotIn(b'valid-fixture', output)
            self.assertEqual(process.wait(timeout=5), 0)

    def test_chinese_multiselect_explicit_confirmation_and_hidden_input(self):
        code = """
import hashlib
from i18n import use_language
from setup import UI, RetryNode
from huh_ui import HuhForms
with use_language('zh-CN'):
    ui = UI(forms=HuhForms.for_terminal('huh'))
    print('MULTI=' + ui.multi('选择子网', ['us-east-1a', 'us-east-1b', 'us-east-1c'], '', 2, ()), flush=True)
    try:
        ui.confirm('核对权限')
    except RetryNode:
        print('DEFAULT_BACK', flush=True)
    ui.confirm('核对权限')
    print('CONFIRMED', flush=True)
    print('NOTE=' + ui.prompt('集群描述', '默认说明'), flush=True)
    value = ui.secret('密码输入')
    print('DIGEST=' + hashlib.sha256(value.encode()).hexdigest(), flush=True)
"""
        process, expect, send, output = self.terminal(['-c', code], columns=45, no_color=True)
        expect('us-east-1c')
        send(b'\r')
        expect('请选择 2 个选项。')
        send(b' \x1b[B \r')
        expect('MULTI=1,2')
        expect('确认并继续')
        send(b'\r')
        expect('DEFAULT_BACK')
        expect('确认并继续')
        send(b'\x1b[D\r')
        expect('CONFIRMED')
        expect('认说明')
        send(b'\r')
        expect('NOTE=默认说明')
        expect('密码输入')
        secret = b'huh-private-test-A9!'
        send(secret + b'\r')
        expect('DIGEST=' + hashlib.sha256(secret).hexdigest())
        self.assertNotIn(secret, output)
        self.assertNotRegex(output, rb'\x1b\[(?:[0-9]+;)*(?:3[0-8]|9[0-7])(?:;[0-9]+)*m')
        self.assertEqual(process.wait(timeout=5), 0)
