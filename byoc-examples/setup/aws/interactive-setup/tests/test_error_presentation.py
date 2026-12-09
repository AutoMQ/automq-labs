"""Renderer parity for the shared ordinary error presentation."""

import unittest

from error_presentation import ErrorPresentation
from i18n import tr, use_language
from setup import UI


class ErrorPresentationTests(unittest.TestCase):
    def test_plain_and_card_share_order_and_recovery(self):
        for language in ('en', 'zh-CN'):
            with self.subTest(language=language), use_language(language):
                presentation = ErrorPresentation.create(
                    'Operation failed', reason='First reason\nSecond reason',
                    impact='Known status', recovery=('Retry', 'Retry', 'Continue later'),
                    code='example-code')
                card = presentation.card()
                sections = card['sections']
                self.assertEqual(sections[0]['summary'], 'First reason')
                self.assertEqual(sections[0]['detail'],
                                 'Second reason\n' + tr('Diagnostic code: {0}', 'example-code'))
                self.assertEqual(sections[1]['summary'], 'Known status\nRetry')
                self.assertEqual(sections[1]['detail'], 'Continue later')
                lines = []
                presentation.show_plain(UI(show=lines.append))
                content = '\n'.join(lines)
                cursor = 0
                for value in ('First reason', 'Second reason', tr('Diagnostic code: {0}', 'example-code'),
                              'Known status', 'Retry', 'Continue later'):
                    cursor = content.index(value, cursor) + len(value)
                self.assertEqual(content.count('Retry'), 1)
                self.assertTrue(all(part['plainDetail'] == part['detail'] for part in sections))

    def test_empty_reason_and_recovery_are_explicit_in_both_renderers(self):
        for language in ('en', 'zh-CN'):
            with self.subTest(language=language), use_language(language):
                presentation = ErrorPresentation.create('Operation failed', reason=' ',
                                                        impact='', recovery=())
                card = presentation.card()
                self.assertEqual(card['sections'][0]['summary'], tr('The cause is unknown.'))
                self.assertEqual(card['sections'][1]['summary'], tr('No specific recovery instructions are available.'))
                lines = []
                presentation.show_plain(UI(show=lines.append))
                self.assertIn(tr('No specific recovery instructions are available.'), lines)
