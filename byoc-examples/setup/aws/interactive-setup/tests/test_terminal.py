import hashlib
import errno
import fcntl
import io
import json
import os
from pathlib import Path
import pty
import select
import shlex
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from unittest.mock import patch

from rich.cells import cell_len
from rich.text import Text

SCRIPT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPT))
from core import SetupError
from setup import UI, Wizard, main


class StepProseTests(unittest.TestCase):
    def test_callouts_keep_labels_and_hanging_indent_without_color(self):
        from display import Display
        from rich.console import Console

        for tty, mono in ((True, False), (True, True), (False, False)):
            with self.subTest(tty=tty, mono=mono):
                stream = io.StringIO()
                view = Display(Console(file=stream, width=36, force_terminal=tty, no_color=mono))
                view.prose('• 自动发现 · 只读查询已有资源，选择 VPC 和子网。')
                view.prose('  只向 AWS 上传 SSH 公钥。请备份本机私钥。')
                view.prose('! Data retention · Keep the bucket after uninstall.')
                view.prose('→ 下一步：检查原目录中的部署记录。')
                raw = stream.getvalue()
                if tty and not mono:
                    for label, code in [('自动发现', 36), ('Data retention', 33), ('下一步', 32)]:
                        self.assertIn(f'\033[1;{code}m{label}\033[0m', raw)
                else:
                    self.assertNotIn('\033', raw)
                lines = Text.from_ansi(raw).plain.splitlines()
                self.assertEqual([line[0] for line in lines if not line.startswith('  ')], ['•', '!', '→'])
                self.assertGreater(len(lines), 3)
                self.assertTrue(all(cell_len(line) <= 36 for line in lines))


    def test_chinese_prose_wraps_without_splitting_english_or_touching_literal_output(self):
        from display import Display
        from rich.console import Console

        paragraph = 'AutoMQ Console 是用来创建和管理 Kafka 集群的网页工具，运行在你的 AWS 账号中。'
        for width in (32, 48, 80):
            stream = io.StringIO()
            display = Display(Console(file=stream, width=width, force_terminal=True, color_system=None))
            display.prose(paragraph)
            rows = stream.getvalue().splitlines()
            self.assertTrue(all(cell_len(row) <= width for row in rows))
            self.assertIn('Kafka', stream.getvalue())
            self.assertNotEqual(rows[0].strip(), 'AutoMQ Console')
            self.assertEqual(''.join(rows).replace(' ', ''), paragraph.replace(' ', ''))
            display(paragraph)
            self.assertEqual(stream.getvalue().splitlines()[-1], paragraph)


class TerminalSession(unittest.TestCase):
    def terminal(self, args, columns=80, no_color=False, extra_env=None, rows=32):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', rows, columns, 0, 0))
        env = dict(os.environ, TERM='xterm-256color', PYTHONPATH=str(SCRIPT))
        if no_color:
            env['NO_COLOR'] = '1'
        else:
            env.pop('NO_COLOR', None)
        env.update(extra_env or {})
        try:
            process = subprocess.Popen([sys.executable, *args], stdin=slave, stdout=slave,
                                       stderr=slave, env=env)
        finally:
            os.close(slave)
        self.addCleanup(self.stop, process)
        output = bytearray()
        offset = 0

        def expect(text):
            nonlocal offset
            needle = text.encode()
            deadline = time.monotonic() + 8
            while True:
                position = output.find(needle, offset)
                if position >= 0:
                    offset = position + len(needle)
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([master], [], [], remaining)[0]:
                    self.fail(f'Missing {text!r} in terminal output: {output.decode(errors="replace")}')
                try:
                    chunk = os.read(master, 65536)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    chunk = b''
                if not chunk:
                    self.fail(f'Terminal closed before {text!r}: {output.decode(errors="replace")}')
                output.extend(chunk)

        return process, expect, lambda keys: os.write(master, keys), output

    @staticmethod
    def stop(process):
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)


class PlainPasteTests(TerminalSession):
    def test_no_console_requires_yes_in_plain_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            process, expect, send, output = self.terminal([
                str(SCRIPT / 'setup.py'), '--ui', 'plain',
                '--output', str(Path(directory) / 'out'),
            ], no_color=True)
            expect('Press Enter to start')
            send(b'\r')
            expect('> ')
            send(b'2\r')
            for action in (b'b\r', b'yes\r'):
                expect('Deploy to EKS without Console')
                expect('> ')
                send(b'3\r')
                expect('Deploy Kafka without Console?')
                expect('This option is for advanced teams')
                expect('increases your operations')
                expect('governance costs')
                expect('If you want a managed experience')
                expect('b. Back to choices')
                expect('yes. Continue to EKS configuration')
                expect('> ')
                send(b'\r')
                expect('Explicit confirmation is required')
                expect('> ')
                self.assertNotIn(b'Step 3', output)
                send(action)
            expect('Step 3')
            expect('AWS Region for Kafka')
            expect('> ')
            send(b'\r')
            expect('Check the data plane release notes for the latest version.')
            expect('https://docs.automq.com/automq-cloud/release-notes#historical-versions-of-data-plane-cluster')
            expect('Helm Chart and image version')
            expect('Current/default: 5.5.16 (Enter to keep)')
            expect('> ')
            send(b'\x0c')
            expect('AutoMQ data plane release notes')
            self.stop(process)

    def test_blank_paste_can_retry_and_bracketed_paste_submits_without_enter(self):
        code = '''
import hashlib
from setup import read_home_command
value = read_home_command()
print('DIGEST=' + hashlib.sha256(value.encode()).hexdigest(), flush=True)
'''
        process, expect, send, output = self.terminal(['-c', code], no_color=True)
        expect('> ')
        previous = b'docker run -e CONFIG=hidden-first-command'
        send(previous)
        send(b'\x1b[200~  \r\n\x1b[201~')
        expect('No command received. Paste the full Docker command.')
        send(b'\r')
        expect('No command received. Paste the full Docker command.')
        replacement = b'docker run -e CONFIG=hidden-replacement-command'
        send(b'\x1b[200~' + replacement + b'\x1b[201~')
        expect('DIGEST=' + hashlib.sha256(replacement).hexdigest())
        self.assertEqual(process.wait(timeout=5), 0)
        self.assertNotIn(previous, output)
        self.assertNotIn(replacement, output)
        self.assertNotIn(b'Press Enter to submit.', output)

    def test_step_shortcut_keeps_hidden_installation_paste(self):
        code = '''
import hashlib
from setup import UI, read_home_command
ui = UI()
ui.set_step_info(['Confirmed Console choice'], ['AWS setup', 'https://docs.automq.com/'])
value = read_home_command(ui.show_step_shortcut)
print('DIGEST=' + hashlib.sha256(value.encode()).hexdigest(), flush=True)
'''
        process, expect, send, output = self.terminal(['-c', code])
        expect('> ')
        secret = b'docker run -e CONFIG=hidden-fixture automq.azurecr.io/automq/automq-byoc-console:8.4.7-aws'
        send(secret)
        send(b'\x1bOQ')
        expect('╭─')
        expect('Current deployment summary')
        expect('Review the deployment settings you have confirmed so far.')
        expect('Confirmed Console choice')
        expect('╰─')
        send(b'\x0c')
        expect('Official documentation for this step')
        expect('Use these guides to check the requirements and configuration for this step.')
        expect('https://docs.automq.com/')
        send(b'\r')
        expect('DIGEST=' + hashlib.sha256(secret).hexdigest())
        self.assertNotIn(secret, output)
        self.assertEqual(process.wait(timeout=5), 0)

    def test_unframed_installation_paste_validates_queued_trailing_text_together(self):
        code = '''
from core import SetupError, parse_home
from setup import read_home_command
try:
    parse_home(read_home_command())
except SetupError as error:
    print(error.message, flush=True)
'''
        process, expect, send, output = self.terminal(['-c', code], no_color=True, extra_env={'TERM': 'dumb'})
        expect('> ')
        send(b'docker run -e CLOUD_PROVIDER=aws -e CONFIG=test \\\r\n'
             b'automq.azurecr.io/automq/automq-byoc-console:8.4.7-aws\r\n'
             b'echo hidden-queued-content\r\n')
        expect('followed by extra text')
        self.assertEqual(process.wait(timeout=5), 0)
        self.assertNotIn(b'hidden-queued-content', output)

    def test_plain_f2_encodings_preserve_current_input(self):
        code = """
from setup import UI
ui = UI()
ui.set_step_info(['confirmed choice'], [])
print('RESULT=' + ui.prompt('Cluster name'), flush=True)
"""
        process, expect, send, output = self.terminal(['-c', code], no_color=True)
        expect('F2 View summary')
        send(b'kafka\x07-')
        expect('kafka-')
        self.assertNotIn(b'Current deployment summary', output)
        for key in (b'\x1bOQ', b'\x1b[12~', b'\x1b[[B'):
            send(key)
            expect('confirmed choice')
            expect('> kafka-')
        send(b'demo\r')
        expect('RESULT=kafka-demo')
        self.assertEqual(process.wait(timeout=5), 0)

    def test_plain_multiline_json_stays_in_one_prompt_until_enter(self):
        code = '''
import json
from setup import UI
ui = UI()
print('PARSED=' + json.dumps(json.loads(ui.prompt('Tags'))), flush=True)
print('PATH=' + ui.prompt('File path'), flush=True)
'''
        process, expect, send, output = self.terminal(['-c', code], no_color=True)
        expect('> ')
        tags = [{'name': 'test', 'value': 'a b'}]
        paste = json.dumps(tags, indent=2).replace('\n', '\r\n')
        send(b'\x1b[200~' + paste.encode() + b'\r\n\x1b[201~')
        expect('} ] ')
        self.assertNotIn(b'PARSED=', output)
        self.assertNotIn(b'^[[200~', output)
        send(b'\r')
        expect('PARSED=' + json.dumps(tags))
        expect('> ')
        send(b'\x1b[200~/tmp/My certificate.pem\x1b[201~\r')
        expect('PATH=/tmp/My certificate.pem')
        self.assertEqual(process.wait(timeout=5), 0)

    def test_plain_hidden_paste_rejects_multiline_without_echo(self):
        code = '''
import hashlib
from setup import UI
value = UI().secret('Console password')
print('DIGEST=' + hashlib.sha256(value.encode()).hexdigest(), flush=True)
'''
        process, expect, send, output = self.terminal(['-c', code])
        expect('> ')
        secret = b'  plain-fixture-42  '
        send(b'\x1b[200~bad-fixture\r\ntail\x1b[201~\r')
        expect('Paste a single-line value without control characters.')
        expect('> ')
        send(b'\x1b[200~' + secret + b'\x1b[201~')
        expect('Paste received. Press Enter to submit.')
        self.assertNotIn(b'DIGEST=', output)
        send(b'\r')
        expect('DIGEST=' + hashlib.sha256(secret).hexdigest())
        self.assertNotIn(b'bad-fixture', output)
        self.assertNotIn(secret, output)
        self.assertEqual(process.wait(timeout=5), 0)

    def test_plain_hidden_input_refuses_an_echoing_pipe(self):
        code = '''
from core import SetupError
from setup import UI
try:
    UI().secret('Console password')
except SetupError as error:
    print(error)
    raise SystemExit(9)
'''
        completed = subprocess.run([sys.executable, '-c', code], cwd=SCRIPT, input='pipe-fixture-42\n',
                                   capture_output=True, text=True, start_new_session=True, timeout=5)
        self.assertEqual(completed.returncode, 9)
        self.assertIn('Use an interactive terminal to enter a password or token securely.', completed.stdout)
        self.assertNotIn('pipe-fixture-42', completed.stdout + completed.stderr)

    def test_file_prompt_accepts_known_default_in_plain_and_huh_forms(self):
        from unittest.mock import Mock
        from flows import AWSWizard

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fixture cert.pem'
            path.write_text('fixture')
            for forms in (None, Mock()):
                with self.subTest(forms=forms is not None):
                    if forms is not None:
                        forms.input.return_value = ''
                    ui = UI(read=lambda _: '', show=lambda _: None, forms=forms)
                    wizard = AWSWizard(Path(directory) / ('huh' if forms else 'plain'), ui)
                    self.assertEqual(wizard.file('Certificate path', current=str(path)), (path, 'fixture'))
                    if forms is not None:
                        forms.input.assert_called_once_with('Certificate path', placeholder=str(path), initial='')

    def test_file_prompt_accepts_terminal_quoted_and_escaped_paths(self):
        from flows import AWSWizard

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fixture cert.pem'
            literal = Path(directory) / "customer's cert.pem"
            for file in (path, literal):
                file.write_text('fixture')
            inputs = (str(path), shlex.quote(str(path)), str(path).replace(' ', '\\ '), str(literal))
            for index, value in enumerate(inputs):
                with self.subTest(value=value):
                    ui = UI(read=lambda _: value, show=lambda _: None)
                    wizard = AWSWizard(Path(directory) / f'out-{index}', ui)
                    self.assertEqual(wizard.file('Certificate path'), (literal if value == str(literal) else path, 'fixture'))


class WelcomeTests(TerminalSession):
    def test_welcome_fits_and_restores_the_terminal_before_step_one(self):
        for language, title, prompt, first, choice in (
            ('en', 'AutoMQ AWS setup wizard', 'Press Enter to start setup', 'Step 1', 'Discover AWS resources'),
            ('zh-CN', 'AutoMQ AWS 安装向导', '按 Enter 开始配置', '第 1 步', '自动发现（有只读权限时推荐）'),
        ):
            for columns in (80, 48, 40):
                with self.subTest(language=language, columns=columns), tempfile.TemporaryDirectory() as folder:
                    target = Path(folder) / 'out'
                    process, expect, send, output = self.terminal([
                        str(SCRIPT / 'setup.py'), '--lang', language, '--ui', 'plain', '--output', str(target),
                    ], columns=columns, rows=24, extra_env={'COLUMNS': str(columns), 'LINES': '24'})
                    expect('\x1b[?1049h')
                    expect(title)
                    expect(prompt)
                    self.assertFalse(target.exists())
                    if columns == 80:
                        labels = (('导出 Terraform 配置 · 无需 AWS 权限', '由向导部署 · 需要 AWS 权限')
                                  if language == 'zh-CN' else
                                  ('Export Terraform files · No AWS access needed', 'Let the wizard deploy · AWS access required'))
                        for label in labels:
                            self.assertIn(('\x1b[1;36m' + label + '\x1b[0m').encode(), output)
                        self.assertIn(('\x1b[1;32m→ ' + prompt).encode(), output)
                        self.assertNotIn('┬─'.encode(), output)
                        self.assertNotIn(('欢迎使用' if language == 'zh-CN' else 'Welcome to').encode(), output)
                        handoff = ('交给管理员，或获得 AWS 权限后自行部署' if language == 'zh-CN'
                                   else 'to an administrator, or deploy with AWS permissions.')
                        self.assertIn(handoff, ' '.join(Text.from_ansi(output.decode()).plain.split()))
                    self.assertIn(b'\x1b[1;34m', output)
                    page = Text.from_ansi(output.decode()).plain
                    rows = sum(max(1, (cell_len(line) + columns - 1) // columns) for line in page.splitlines())
                    self.assertLessEqual(rows, 24, page)
                    send(b'\r')
                    expect('\x1b[?1049l')
                    expect(first)
                    expect('> ')
                    step = output.decode().split('\x1b[?1049l', 1)[1]
                    visible = Text.from_ansi(step).plain
                    self.assertIn('1. ' + choice, visible)
                    self.assertIn('2. ' + ('手动填写' if language == 'zh-CN' else 'Enter resources manually'), visible)
                    if language == 'zh-CN':
                        self.assertIn('\x1b[1;32m推荐\x1b[0m', step)
                        self.assertIn('当前值或默认值：' + choice, ''.join(visible.split()))
                    self.assertEqual(output.count(prompt.encode()), 1)
                    self.assertNotIn(b'\x1b[3J', output)
                    process.send_signal(signal.SIGINT)
                    self.assertEqual(process.wait(timeout=5), 130)

    def test_cancel_welcome_restores_terminal_without_starting_setup(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / 'out'
            process, expect, send, output = self.terminal([
                str(SCRIPT / 'setup.py'), '--ui', 'plain', '--output', str(target)], no_color=True)
            expect('\x1b[?1049h')
            expect('Press Enter to start setup')
            process.send_signal(signal.SIGINT)
            expect('\x1b[?1049l')
            self.assertEqual(process.wait(timeout=5), 130)
            self.assertNotIn(b'Step 1', output)
            self.assertFalse(target.exists())


class TerminalTests(unittest.TestCase):
    def test_introduction_precedes_output_creation(self):
        from display import Display
        from rich.console import Console

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'out'
            stream = io.StringIO()
            display = Display(Console(file=stream, force_terminal=False, width=48))

            def cancel(prompt):
                self.assertEqual(prompt.strip(), '按 Enter 开始配置')
                self.assertFalse(output.exists())
                overview = stream.getvalue()
                overview_text = ''.join(overview.split())
                for text in ('AutoMQ AWS 安装向导', '兼容 Apache Kafka', '导出 Terraform 配置 · 无需 AWS 权限',
                             '使用流程', '推荐', '生成 Terraform 配置', '自行部署', '由向导部署',
                             '需要 AWS 权限', '管理员', '确认', '首次使用 AutoMQ'):
                    self.assertIn(text.replace(' ', ''), overview_text)
                link = 'https://docs.automq.com/automq/what-is-automq/overview'
                self.assertLess(overview.index('首次使用 AutoMQ'), overview.index(link))
                self.assertNotIn('--lang', overview)
                self.assertNotIn('bootstrap.servers', overview)
                self.assertNotIn('BYOC', overview_text)
                self.assertNotIn('Software', overview_text)
                self.assertNotIn('\x1b', overview)
                raise EOFError

            with patch('setup.UI', return_value=UI(cancel, display)), \
                 patch('sys.stdin.isatty', return_value=True), patch('sys.stdout.isatty', return_value=True), \
                 patch('sys.stderr', new=io.StringIO()):
                self.assertEqual(main(['--lang', 'zh-CN', '--output', str(output)]), 130)
            self.assertFalse(output.exists())

    def test_redirected_startup_reaches_first_choice_without_pause(self):
        with tempfile.TemporaryDirectory() as directory:
            completed = subprocess.run([sys.executable, str(SCRIPT / 'setup.py'), '--output', directory + '/out'],
                                       input='', capture_output=True, text=True, timeout=10)
        self.assertEqual(completed.returncode, 130)
        self.assertLess(completed.stdout.index('AutoMQ AWS setup wizard'), completed.stdout.index('Step 1'))
        overview = ' '.join(completed.stdout.split('Step 1')[0].split())
        for text in ('Export Terraform files · No AWS access needed', 'Apache Kafka', 'How it works', 'recommendations',
                     'Generate Terraform', 'deploy with AWS permissions', 'Let the wizard deploy', 'AWS access required',
                     'administrator', 'supported', 'runs Terraform locally after you confirm deployment', 'New to AutoMQ?'):
            self.assertIn(text, overview)
        self.assertNotIn('bootstrap.servers', overview)
        self.assertNotIn('Amazon S3', overview)
        self.assertNotIn('Choose a deployment method', overview)
        self.assertLess(overview.index('New to AutoMQ?'), overview.index('https://docs.automq.com/automq/what-is-automq/overview'))
        self.assertNotIn('BYOC', completed.stdout)
        self.assertNotIn('Software', completed.stdout)
        self.assertIn('1. Discover AWS resources (recommended with read access)', completed.stdout)
        self.assertIn('2. Enter resources manually', completed.stdout)
        self.assertEqual(completed.stdout.count('without AWS access'), 1)
        self.assertIn('Deployment requires separate permissions and confirmation.', completed.stdout)
        self.assertNotIn('cannot grant access', completed.stdout)
        self.assertNotIn('Press Enter to start', completed.stdout)
        self.assertNotIn('\x1b', completed.stdout)

    def test_multiline_paste_preserves_all_lines_without_echo(self):
        command = 'sudo docker run -d \\\n  -e CONFIG=' + 'S' * 1200 + ' \\\n  -e CLOUD_PROVIDER=aws \\\n  automq.azurecr.io/automq/automq-byoc-console:8.4.7-aws'
        master, slave = pty.openpty()
        original = termios.tcgetattr(slave)
        code = ('import sys,hashlib; sys.path.insert(0,sys.argv[1]); '
                'from setup import read_home_command; '
                'v=read_home_command(); print("DIGEST="+hashlib.sha256(v.encode()).hexdigest())')
        process = subprocess.Popen([sys.executable, '-c', code, str(SCRIPT)], stdin=slave, stdout=slave, stderr=slave)
        received = b''
        sent = False
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if select.select([master], [], [], .1)[0]:
                    received += os.read(master, 65536)
                if not sent and b'> ' in received:
                    os.write(master, (command + '\n').encode())
                    sent = True
                if process.poll() is not None:
                    while select.select([master], [], [], 0)[0]:
                        received += os.read(master, 65536)
                    break
            self.assertEqual(process.poll(), 0, received.decode())
            self.assertIn(('DIGEST='+hashlib.sha256(command.encode()).hexdigest()).encode(), received)
            self.assertNotIn(b'CONFIG=', received)
            restored = termios.tcgetattr(slave)
            # macOS may set the kernel-maintained PENDIN bit after mode changes.
            restored[3] &= ~getattr(termios, 'PENDIN', 0)
            original[3] &= ~getattr(termios, 'PENDIN', 0)
            self.assertEqual(restored, original)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            os.close(master)
            os.close(slave)

    def test_bad_command_retries_paste_without_reselecting_console(self):
        output, prompts = [], []
        def read(prompt):
            prompts.append(prompt)
            return '1'
        with tempfile.TemporaryDirectory() as directory, \
             patch('setup.read_home_command', side_effect=['incomplete', 'complete']) as paste, \
             patch('setup.parse_home', side_effect=[SetupError('Missing image'), {'region': 'us-east-1'}]):
            wizard = Wizard(Path(directory)/'out', UI(read, output.append), lambda _: type("Client", (), {"region": "us-east-1"})(),
                            home_reader=lambda _: {'available': True})
            wizard.console_choice()
            wizard.home()
            self.assertEqual(len(prompts), 1)
            self.assertEqual(paste.call_count, 2)
            self.assertEqual(wizard.state['console_mode'], 'new')
            self.assertIn('https://console.automq.cloud', output)
            self.assertTrue(any('select Create Environment' in line for line in output))
            visible = [line for line in output if line]
            start = visible.index('! The installation command could not be accepted')
            self.assertEqual(visible[start:start + 4], [
                '! The installation command could not be accepted',
                '• What caused it',
                'Missing image',
                '→ How to continue',
            ])
            self.assertTrue(any('Environment Details → Installation Script' in line for line in visible[start:]))
            self.assertEqual([call.kwargs['retry'] for call in paste.call_args_list], [False, True])

    def test_piped_installation_command_stops_at_the_hidden_input(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, str(SCRIPT / 'setup.py'), '--ui', 'plain',
                                     '--output', str(Path(directory) / 'out')],
                                    input='1\n1\nsensitive-clipboard-example\n', text=True,
                                    capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertIn('Use an interactive terminal to paste the installation command securely.', result.stderr)
        self.assertNotIn('sensitive-clipboard-example', result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
