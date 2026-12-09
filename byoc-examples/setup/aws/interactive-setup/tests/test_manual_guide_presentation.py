"""Non-executing checks for generated manual verification guidance."""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core import export, export_preparation
from deployment_files import write_deployment_files
from deployment_layout import create_bundle
from final_deployment import resume_command
from i18n import tr, use_language
from manual_verification import VerificationCommand, export_manual_verification
from test_setup import fixture


class ManualGuidePresentationTests(unittest.TestCase):
    def test_preserve_saved_check_wording_and_explain_language_switch(self):
        notice = ('Check descriptions retain the wording used when they were recorded. '
                  'If you change the wizard language, some descriptions may remain in the earlier language.')
        for mode in ('new', 'existing', 'software'):
            for source, target in (('zh-CN', 'en'), ('en', 'zh-CN')):
                with self.subTest(mode=mode, source=source), TemporaryDirectory() as tmp:
                    directory = create_bundle(Path(tmp) / 'deployment')
                    with use_language(source):
                        label = tr('Manual resource verification')
                        expected = tr('Compare the output with the listed requirements for this resource.')
                    command = "printf '%s\\n' fixture"
                    state = {
                        'console_mode': mode,
                        'home': {'region': 'us-east-1'},
                        'account': '123456789012',
                        'manual_confirmations': {
                            label: {'label': label, 'requirements': [expected],
                                    'commands': [VerificationCommand(command, expected, expected_output='fixture')],
                                    'owner_account': '123456789012', 'pending': True}
                        },
                    }
                    before = deepcopy(state)
                    with use_language(target):
                        guide, script = export_manual_verification(directory, state)
                        self.assertIn(tr(notice), guide.read_text())
                    self.assertEqual(state, before)
                    self.assertIn('## ' + label, guide.read_text())
                    self.assertIn(expected, guide.read_text())
                    self.assertIn(command, guide.read_text())
                    self.assertIn(command, script.read_text())

    def test_console_root_links_only_to_an_existing_nonempty_manual_guide(self):
        for mode in ('new', 'existing'):
            for language in ('en', 'zh-CN'):
                with self.subTest(mode=mode, language=language), TemporaryDirectory() as tmp, use_language(language):
                    root = Path(tmp) / 'deployment'
                    directory = create_bundle(root)
                    state = fixture()
                    state.update(console_mode=mode, deploy_type='IAAS', console_deploy='IAAS')
                    for key in ('cluster_role', 'console_role'):
                        state[key]['AssumeRolePolicyDocument'] = {'Version': '2012-10-17', 'Statement': []}
                    export(directory, state)
                    export_preparation(directory, state)
                    path = directory / 'manual-verification' / 'README.md'
                    relative = 'state/records/manual-verification/README.md'

                    def read_guide():
                        return write_deployment_files(directory, resume=resume_command(directory)).read_text()

                    self.assertNotIn(relative, read_guide())
                    path.parent.mkdir()
                    path.mkdir()
                    self.assertNotIn(relative, read_guide())
                    path.rmdir()
                    path.write_text('')
                    self.assertNotIn(relative, read_guide())
                    path.write_text('Synthetic check guidance')
                    self.assertIn(f'[{tr("Manual resource verification")}]({relative})', read_guide())
                    self.assertTrue((root / relative).is_file())
