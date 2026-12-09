"""Handoff presentation preserves supplied paths and commands in both languages."""

from pathlib import Path
import unittest

from handoff import show_deployment_handoff
from i18n import tr, use_language
from setup import UI


class HandoffTests(unittest.TestCase):
    def test_handoff_order_and_literal_command_in_both_languages(self):
        guide = Path('/example/deployment folder/README.md')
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
