"""Exercise the post-install authorization choice without any deployment."""
import os
import unittest

from huh_ui import HELPER
from test_terminal import TerminalSession

PROGRAM = '''
from i18n import use_language
from huh_ui import HuhForms
from setup import UI
from verification_flow import choose
from verification_runners import LOCAL
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch

with use_language({lang!r}):
    ui = UI(forms=HuhForms.for_terminal({mode!r}))
    ui.set_step_info(['fixture-cluster', 'SASL_SSL', 'SSL'], [])
    with patch('verification_flow.runner_config', side_effect=AssertionError('unexpected client')):
        with TemporaryDirectory() as output:
            info = dict(platform='ec2', region='us-east-1', mode='new_console', runtime_delivery='ssh-stdin-v1',
                        listeners=['SASL_SSL', 'SSL'])
            selected = choose(ui, Path(output), info)
            print('LOCAL=' + str(selected == LOCAL) + ' SKIP=' + str(selected is None), flush=True)
'''


class VerificationTerminal(TerminalSession):
    def screen(self, mode, default=False):
        for lang in ('en', 'zh-CN'):
            for columns in (80, 46):
                with self.subTest(lang=lang, mode=mode, columns=columns):
                    code = PROGRAM.format(lang=lang, mode=mode)
                    process, expect, send, output = self.terminal(['-c', code], columns=columns, no_color=True)
                    expect('Deploy only' if lang == 'en' else '仅部署')
                    if default:
                        expect('[F3]' if mode == 'huh' else '> ')
                        send(b'\r')
                        expect('LOCAL=False SKIP=True')
                        self.assertEqual(process.wait(timeout=5), 0)
                        continue
                    if mode == 'huh':
                        expect('[F3]')
                        send(b'\x1bOR')
                        expect('▾')
                        send(b'\x1b')
                        expect('Deploy only' if lang == 'en' else '仅部署')
                        expect('[F3]')
                        send(b'\x1b[A')
                        expect('> Include' if lang == 'en' else '> 部署后')
                        send(b'\r')
                    else:
                        expect('> ')
                        send(b'1\r')
                    expect('LOCAL=True SKIP=False')
                    self.assertEqual(process.wait(timeout=5), 0)

    def test_access_requires_active_selection_in_both_languages(self):
        for mode in ('plain', 'huh'):
            if mode == 'huh' and not (HELPER.is_file() and os.access(HELPER, os.X_OK)):
                continue
            for lang in ('en', 'zh-CN'):
                for grant in (False, True):
                    with self.subTest(lang=lang, mode=mode, grant=grant):
                        code = PROGRAM.format(lang=lang, mode=mode).replace(
                            'selected = choose(ui, Path(output), info)',
                            "from verification_flow import access_choice, TEMPORARY\n"
                            "            info['test_mtls'] = dict(id='c'*32)\n"
                            "            selected = access_choice(ui, Path(output), info, LOCAL)\n"
                            "            print('TEMP=' + str(selected == TEMPORARY), flush=True)")
                        process, expect, send, _ = self.terminal(['-c', code], columns=54, no_color=True)
                        expect('Use existing test' if lang == 'en' else '使用已有测试身份')
                        expect('[F3]' if mode == 'huh' else '> ')
                        if grant:
                            send(b'\x1b[B' if mode == 'huh' else b'2')
                            if mode == 'huh':
                                expect('> Let Console' if lang == 'en' else '> 由 Console')
                        send(b'\r')
                        expect('TEMP=' + str(grant))
                        self.assertEqual(process.wait(timeout=5), 0)

    def test_enter_deploys_without_client(self):
        self.screen('plain', default=True)
        if HELPER.is_file() and os.access(HELPER, os.X_OK):
            self.screen('huh', default=True)

    def test_plain_explicit_client(self):
        self.screen('plain')

    @unittest.skipUnless(HELPER.is_file() and os.access(HELPER, os.X_OK), 'Optional Huh executable')
    def test_huh_details_and_explicit_client(self):
        self.screen('huh')
