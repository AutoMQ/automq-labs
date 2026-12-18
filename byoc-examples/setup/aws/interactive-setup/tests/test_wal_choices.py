"""Offline WAL menu contracts. No cloud or deployment inputs."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from configuration_checkpoint import ConfigurationCheckpoint
from flows import AWSWizard
from i18n import tr, use_language
from native_terraform_handoff import ask_request
from setup import UI
from step_info import summary_lines


class WalChoices(unittest.TestCase):
    def wizard(self, answers, zones=1, mode='new', platform='IAAS'):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        messages = []
        source = iter(answers)
        wizard = AWSWizard(Path(tmp.name) / 'out', UI(lambda _: next(source), messages.append))
        wizard.state.update(console_mode=mode, deploy_type=platform, az_count=zones, sizing_mode='quick')
        return wizard, messages

    def test_single_zone_defaults_to_ebs_for_both_sizing_modes(self):
        for mode in ('new', 'existing', 'software'):
            for platform in (('K8S',) if mode == 'software' else ('IAAS', 'K8S')):
                for sizing in ('quick', 'plan'):
                    with self.subTest(mode=mode, platform=platform, sizing=sizing):
                        wizard, messages = self.wizard([''], 1, mode, platform)
                        wizard.state['sizing_mode'] = sizing
                        (wizard.software_wal if mode == 'software' else wizard.wal)()
                        self.assertEqual(wizard.state['wal'], 'EBSWAL')
                        if mode == 'software':
                            self.assertEqual(wizard.state['software_fs'], 'ebs')
                        self.assertIn('EBS WAL (recommended)', '\n'.join(messages))
                        self.assertNotIn('S3 WAL (recommended', '\n'.join(messages))
                        self.assertIn('EBS WAL', '\n'.join(summary_lines(wizard.state)))

    def test_ebs_capacity_in_menu_and_selected_value(self):
        for lang, label, note in (
            ('zh-CN', 'EBS WAL（推荐） · P99 < 10 ms · 每节点 1 个 20 GiB 卷（固定）', '保留更多消息不会增加 WAL 卷的容量'),
            ('en', 'EBS WAL (recommended) · P99 < 10 ms · one fixed 20 GiB volume per node', 'retaining more messages does not increase the WAL volume size'),
        ):
            for mode in ('new', 'existing', 'software'):
                for platform in (('K8S',) if mode == 'software' else ('IAAS', 'K8S')):
                    with self.subTest(lang=lang, mode=mode, platform=platform), use_language(lang):
                        wizard, messages = self.wizard([''], 1, mode, platform)
                        (wizard.software_wal if mode == 'software' else wizard.wal)()
                        number = 2 if mode == 'software' else 1
                        index = messages.index(f'{number}. {label}')
                        self.assertTrue(any(note in line and 'S3' in line for line in messages[:index]))
                        self.assertIn(tr('\nSelected: {0}', label), messages)
                        self.assertEqual(wizard.state['wal'], 'EBSWAL')

    def test_multiple_zones_require_an_explicit_answer_even_in_quick_start(self):
        for language in ('en', 'zh-CN'):
            for mode, platform in (('new', 'IAAS'), ('existing', 'K8S'), ('software', 'K8S')):
                with self.subTest(language=language, mode=mode, platform=platform), use_language(language):
                    wizard, messages = self.wizard([''], 3, mode, platform)
                    with self.assertRaises(StopIteration):
                        (wizard.software_wal if mode == 'software' else wizard.wal)()
                    self.assertNotIn('wal', wizard.state)
                    output = '\n'.join(messages)
                    self.assertNotIn('推荐' if language == 'zh-CN' else 'recommended', output)
                    self.assertIn('500 ms+', output)
                    self.assertIn('P50 20–50 ms', output)
                    self.assertEqual('P99 < 10 ms' in output, mode != 'software')
                    self.assertEqual('20 GiB' in output, mode != 'software')
                    self.assertEqual('P99 ≈ 10 ms' in output, mode == 'software' or platform == 'IAAS')

    def test_native_eks_recommends_eligible_efs_and_preserves_an_explicit_s3_choice(self):
        for language in ('en', 'zh-CN'):
            for mode in ('new', 'existing'):
                with self.subTest(language=language, mode=mode), use_language(language):
                    wizard, lines = self.wizard(['', '1', ''], 3, mode, 'K8S')
                    wizard.delivery = True
                    wizard.state['peak'] = 10
                    wizard.wal()
                    self.assertEqual(wizard.state['wal'], 'FSWAL')
                    self.assertIn('2. ' + tr('{0} (recommended)', 'EFS WAL') + ' · ' +
                                  tr('P50 20–50 ms · shared storage'), lines)
                    wizard.wal()
                    self.assertEqual(wizard.state.pop('wal'), 'S3WAL')
                    wizard.wal()
                    self.assertEqual(wizard.state['wal'], 'S3WAL')

                    restricted, lines = self.wizard([], 3, mode, 'K8S')
                    restricted.delivery = True
                    restricted.state.update(peak=500, wal='FSWAL')
                    restricted.wal()
                    self.assertEqual(restricted.state['wal'], 'S3WAL')
                    self.assertNotIn(tr('{0} (recommended)', 'EFS WAL'), '\n'.join(lines))

    def test_huh_unfocused_menu_has_only_real_rows_and_matches_f3(self):
        wizard, messages = self.wizard([], 3)
        forms = wizard.ui.forms = Mock()
        def select(title, options, current, **kwargs):
            self.assertIsNone(current)
            self.assertEqual([key for key, _ in options], ['1', '2', '3'])
            entries = forms.option_guide.entries
            self.assertEqual([e['value'] for e in entries], ['1', '2', '3'])
            self.assertIn('500 ms+', entries[1]['label'])
            return '2'
        forms.select.side_effect = select
        wizard.wal()
        self.assertEqual(forms.select.call_count, 1)
        self.assertEqual(wizard.state['wal'], 'S3WAL')
        self.assertEqual(wizard.state['_choices']['kafka.console.wal'], 'S3WAL')

    def test_file_system_and_direct_efs_source_have_no_default(self):
        wizard, messages = self.wizard(['', '2', 'yes'], 3)
        wizard.state.update(wal='FSWAL', peak=10)
        wizard.fs_type()
        self.assertEqual(wizard.state['filesystem']['fileSystemType'], 'ONTAP_V2')
        self.assertIn('P99 ≈ 10 ms', '\n'.join(messages))
        self.assertIn('P50 20–50 ms', '\n'.join(messages))
        wizard, messages = self.wizard(['efs', ''], 3, 'software', 'K8S')
        wizard.state['peak'] = 10
        with self.assertRaises(StopIteration):
            wizard.software_wal()
        self.assertNotIn('recommended', '\n'.join(messages))
        self.assertNotIn('software_efs', wizard.state)

    def test_restore_legacy_s3_and_invalid_filesystem_choice(self):
        for value in ('S3WAL', 'FSWAL'):
            with self.subTest(value=value):
                wizard, _ = self.wizard([])
                wizard.nodes = ['wal']
                scope = wizard.input_scope('wal', wizard.state)
                with use_language('zh-CN'):
                    wizard.input_drafts[scope] = {('option', tr('WAL storage')): value}
                    checkpoint = ConfigurationCheckpoint(wizard.directory)
                    checkpoint.save(wizard, wizard.state, 0)
                answers = iter(['', '2'])
                lines = []
                restored = AWSWizard(wizard.directory, UI(lambda _: next(answers), lines.append), resume=True)
                restored.nodes = ['wal']
                checkpoint.restore(restored)
                restored.ui.step_inputs = restored.input_drafts[scope]
                restored.wal()
                self.assertEqual(restored.state['wal'], 'S3WAL')
                self.assertEqual('no longer available' in '\n'.join(lines), value == 'FSWAL')
                self.assertEqual(list(answers), [] if value == 'FSWAL' else ['2'])

    def test_switch_to_three_zones_revisits_instead_of_accepting_single_zone_default(self):
        # Enter accepts single-zone EBS. Return twice, select three zones, then
        # try an empty answer before explicitly choosing S3.
        wizard, messages = self.wizard(['1', '', 'b', 'b', '2', '', '2', '1'])
        wizard.nodes = ['layout', 'wal', 'schema']
        wizard.run()
        self.assertEqual(wizard.state['az_count'], 3)
        self.assertIn('No option selected. Enter a number from the list.', messages)
        self.assertEqual(wizard.state['wal'], 'S3WAL')

    def test_saved_direct_choice_kept_only_when_available(self):
        for zones, previous, replies, expected in (
            (1, 's3', [''], 's3'), (3, 'ebs', ['', 'fsx'], 'fsx'),
            (1, 'efs', ['', 's3'], 's3'), (1, 'unknown', ['', 'ebs'], 'ebs'),
        ):
            with self.subTest(zones=zones, previous=previous):
                wizard, lines = self.wizard(replies, zones, 'software', 'K8S')
                wizard.state.update(peak=10, _choices={'kafka.direct_eks.wal': previous})
                wizard.software_wal()
                self.assertEqual(wizard.state['software_fs'], expected)
                self.assertEqual('no longer available' in '\n'.join(lines), previous != expected)

    def test_efs_source_is_chosen_before_any_resource_lookup(self):
        wizard, _ = self.wizard(['efs', '', 'existing'], 3, 'software', 'K8S')
        wizard.state.update(peak=10, software_instance='test', home={'region': 'fixture'},
                            account='fixture', vpc={'VpcId': 'fixture'}, subnets=[])
        wizard.select_software_efs = Mock(return_value={})
        wizard.software_wal()
        self.assertEqual(wizard.state['software_efs']['source'], 'existing')
        wizard.select_software_efs.assert_called_once()

    def test_f3_wal_option_details_and_eof_leave_choice_unset(self):
        wizard, messages = self.wizard([], 3)
        wizard.ui.read = Mock(side_effect=[':options', '', EOFError()])
        with self.assertRaises(EOFError):
            wizard.wal()
        self.assertNotIn('wal', wizard.state)
        self.assertNotIn('kafka.console.wal', wizard.state['_choices'])
        details = messages[messages.index('Options for WAL storage'):messages.index('No option selected. Enter a number from the list.')]
        for metric in ('P99 < 10 ms', '500 ms+', 'P50 20–50 ms', 'P99 ≈ 10 ms'):
            self.assertIn(metric, '\n'.join(details))

    def test_interactive_ordinary_export_respects_zones_and_template_limits(self):
        for platform, zones, replies, expected in (
            ('ec2', '1', [''], 'ebs'), ('ec2', '3', ['', 's3'], 's3'),
            ('eks', '1', ['', 's3'], 's3'),
        ):
            with self.subTest(platform=platform, zones=zones):
                wizard, messages = self.wizard(['existing_console', platform, zones, *replies,
                                                'fixture', '5.5.16', '3', 'm7g.xlarge', 'yes'])
                self.assertEqual(ask_request(wizard.ui)['wal'], expected)
                self.assertEqual('EBS WAL (recommended)' in '\n'.join(messages), expected == 'ebs')
