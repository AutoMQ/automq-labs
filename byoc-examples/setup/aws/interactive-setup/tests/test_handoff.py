"""Handoff presentation preserves supplied paths and commands in both languages."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from handoff import show_deployment_handoff
from i18n import tr, use_language
from setup import UI


class HandoffTests(unittest.TestCase):
    def test_handoff_order_and_literal_command_in_both_languages(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        guide = Path(temp.name) / 'README.md'
        guide.write_text('Deployment instructions')
        resume = "wizard --deploy-from '/example/deployment folder'"
        for language in ('en', 'zh-CN'):
            with self.subTest(language=language), use_language(language):
                messages = []
                guidance = tr('Review the deployment guide before handing the files to an operator.')
                show_deployment_handoff(UI(show=messages.append), guide=guide,
                                        guidance=guidance, resume=resume)
                self.assertEqual([line for line in messages if line], [
                    tr('Manual deployment handoff'),
                    tr('Deployment and verification are not confirmed by this handoff.'),
                    tr('Deployment file guide: {0}', guide),
                    guidance,
                    tr('Resume this deployment from its saved choices with the following command.'),
                    resume,
                ])

    def test_missing_empty_and_paused_handoff_states(self):
        for language in ('en', 'zh-CN'):
            for paused in (False, True):
                for contents in (None, '', 'Guide'):
                    with self.subTest(language=language, paused=paused, contents=contents), TemporaryDirectory() as temp, use_language(language):
                        guide = Path(temp) / 'README.md'
                        if contents is not None:
                            guide.write_text(contents)
                        messages = []
                        resume = "wizard --deploy-from 'example folder'"
                        show_deployment_handoff(UI(show=messages.append), guide=guide,
                                                guidance='Review guidance', resume=resume, paused=paused)
                        self.assertIn(tr('Deployment paused. Check the saved state before continuing.') if paused else
                                      tr('Deployment and verification are not confirmed by this handoff.'), messages)
                        if contents:
                            self.assertIn(tr('Deployment file guide: {0}', guide), messages)
                            self.assertIn('Review guidance', messages)
                        else:
                            message = 'Deployment file guide is empty: {0}' if contents == '' else 'Deployment file guide was not found: {0}'
                            self.assertIn(tr(message, guide), messages)
                            self.assertNotIn('Review guidance', messages)
                            self.assertNotIn(tr('Deployment file guide: {0}', guide), messages)
                        self.assertEqual(messages[-1], resume)
