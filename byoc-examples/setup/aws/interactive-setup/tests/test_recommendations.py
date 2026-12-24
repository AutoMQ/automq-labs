"""Offline recommendation presentation, defaults and remembered choices."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from core import Back
from flows import AWSWizard
from i18n import tr, use_language
from option_details import option_guide, recommendation_label
from setup import UI
from test_setup import fixture


class RecommendationTests(unittest.TestCase):
    def test_handoff_and_verification_help_distinguish_approval_and_retry(self):
        for language, boundary, mtls in [('zh-CN', '不会授权变更', '独立的客户端证书'),
                                         ('en', 'does not authorize any changes', 'separate client identity')]:
            with self.subTest(language=language), use_language(language):
                for title, key, expected in [
                        ('How do you want to use this Terraform bundle?', 'local', boundary),
                        ('Check Kafka reads and writes?', 'skip', '--verify-from'),
                        ('TLS server certificate', 'test', mtls)]:
                    detail = option_guide(tr(title), [(key, key)])
                    self.assertIn(expected, ' '.join(detail.text_lines()))

    def wizard(self, directory, renderer):
        lines = []
        menus = []
        forms = Mock() if renderer == 'huh' else None
        if forms:
            def select(title, rows, *, current, **kwargs):
                menus.append((title, rows, current))
                return current
            forms.select.side_effect = select
        ui = UI(read=lambda _: '', show=lines.append, forms=forms)
        wizard = AWSWizard(directory, ui)
        wizard.enable_configuration_modes()
        return wizard, lines, menus

    def assert_menu(self, renderer, lines, menus, expected, number):
        if renderer == 'huh':
            _, rows, current = menus[-1]
            self.assertEqual(current, str(number))
            self.assertIn(expected, [label for _, label in rows])
        else:
            self.assertIn(f'{number}. {expected}', lines)
            self.assertIn(tr('Current/default: {0} (Enter to keep)', expected), lines)

    def test_first_trial_choices_use_existing_defaults_and_explain_when_to_use_them(self):
        for language in ('en', 'zh-CN'):
            for renderer in ('plain', 'huh'):
                for mode in ('new', 'existing', 'software'):
                    with self.subTest(language=language, renderer=renderer, mode=mode), TemporaryDirectory() as tmp, use_language(language):
                        wizard, lines, menus = self.wizard(Path(tmp) / 'out', renderer)
                        wizard.state.update(console_mode=mode)
                        if mode != 'software':
                            wizard.console_choice()
                            self.assertEqual(wizard.state['console_mode'], mode)
                            label = ('Install a new Console (recommended for first setup)' if mode == 'new'
                                     else 'Use an existing Console (team-managed)')
                            self.assert_menu(renderer, lines, menus, tr(label), 1 if mode == 'new' else 2)
                            wizard.deployment()
                            self.assertEqual(wizard.state['deploy_type'], 'IAAS')
                        wizard.layout()
                        self.assertEqual(wizard.state['az_count'], 1)
                        self.assert_menu(renderer, lines, menus,
                                         recommendation_label('Single AZ', tr('a trial can tolerate a zone outage')), 1)
                        wizard.sizing()
                        self.assertEqual(wizard.state['sizing_mode'], 'quick')
                        self.assert_menu(renderer, lines, menus,
                                         recommendation_label('Quick start with three nodes', tr('a trial has no workload estimates')), 1)
                        if mode == 'software':
                            wizard.software_wal()
                            self.assertEqual(wizard.state['software_fs'], 'ebs')
                            number = 2
                        else:
                            wizard.wal()
                            number = 1
                        self.assertEqual(wizard.state['wal'], 'EBSWAL')
                        self.assert_menu(renderer, lines, menus,
                                         recommendation_label('EBS WAL') + ' · ' + tr('P99 < 10 ms · one fixed 20 GiB volume per node'),
                                         number)
                        if mode != 'software':
                            wizard.schema()
                            self.assertFalse(wizard.state['schema'])
                            self.assert_menu(renderer, lines, menus,
                                             recommendation_label('Disabled', tr('your applications do not need a schema registry')), 1)
                            wizard.metrics_mode()
                            self.assertEqual(wizard.state['metrics_auth'], 'off')
                            self.assert_menu(renderer, lines, menus,
                                             recommendation_label('Disabled', tr('you do not need an external metrics destination')), 1)

    def test_first_steps_distinguish_read_access_and_deployment_without_restart(self):
        for language in ('en', 'zh-CN'):
            zh = language == 'zh-CN'
            for renderer in ('plain', 'huh'):
                with self.subTest(language=language, renderer=renderer), TemporaryDirectory() as tmp, use_language(language):
                    wizard, lines, menus = self.wizard(Path(tmp) / 'out', renderer)
                    wizard.configuration_mode()
                    wizard.console_choice()
                    text = '\n'.join(lines)
                    for phrase in (('从列表', '无需复制', '部署需要另行授权', '无需 AWS 权限', 'Terraform', '日常运维')
                                   if zh else ('from lists', 'copying IDs', 'separate permissions', 'without AWS access',
                                               'Terraform', 'upgrades and scaling')):
                        self.assertIn(phrase, text)
                    self.assertNotIn('--terraform-handoff', text)
                    self.assertEqual(wizard.state['configuration_mode'], 'automatic')
                    self.assertEqual(wizard.state['console_mode'], 'new')

    def test_ec2_terraform_limits_have_alternatives_and_no_conflicting_recommendation(self):
        from option_details import option_guide

        for language in ('en', 'zh-CN'):
            zh = language == 'zh-CN'
            for method in ('manual', 'automatic'):
                with self.subTest(language=language, method=method), TemporaryDirectory() as tmp, use_language(language):
                    wizard, lines, _ = self.wizard(Path(tmp) / 'out', 'plain')
                    wizard.state.update(configuration_mode=method, console_mode='new', console_deploy='IAAS',
                                        deploy_type='IAAS', transport=['plaintext'])
                    class MenuShown(Exception):
                        pass

                    wizard.option = Mock(side_effect=MenuShown)
                    cases = [
                        (wizard.data_bucket, ['managed', 'existing'], {'managed'}, '专用桶' if zh else 'dedicated Kafka bucket'),
                        (wizard.dns_mode, ['private', 'public'], {'public'}, '私有 DNS' if zh else 'Private DNS'),
                        (wizard.console_web, ['url', 'private', 'public-https', 'public-ssh', 'public-http', 'api'],
                         {'url', 'public-https', 'public-http', 'api'}, 'SSH 隧道' if zh else 'SSH tunnel'),
                    ]
                    for page, ids, unsupported, alternative in cases:
                        lines.clear()
                        with self.assertRaises(MenuShown):
                            page()
                        title, choices, *_ = wizard.option.call_args.args
                        self.assertEqual([key for key, _ in choices], ids)
                        text = '\n'.join(lines)
                        self.assertIn(alternative, text)
                        self.assertNotIn('选第二项' if zh else 'second option', text)
                        for key, label in choices:
                            label = tr(label)
                            limited = '不支持' in label if zh else ('Not supported' in label or 'Unavailable' in label)
                            self.assertEqual(limited, key in unsupported, label)
                            if key in unsupported:
                                self.assertNotIn('推荐' if zh else 'recommended', label)
                    # Native EC2 now supports EFS. The global strategy selects its source.
                    wizard.delivery = Mock()
                    for policy, label in (
                        ('create', 'Create dedicated EFS storage at deployment'),
                        ('reuse', 'Use an existing EFS file system and Access Point'),
                    ):
                        wizard.state['resource_strategy'] = policy
                        with self.assertRaises(MenuShown):
                            wizard.console_storage()
                        _, choices, default = wizard.option.call_args.args
                        self.assertEqual(default, 'ebs')
                        self.assertEqual(choices, [
                            ('ebs', recommendation_label('Use the default EBS data volume',
                                                         tr('you do not need shared Console storage'))),
                            ('efs', tr(label)),
                        ])
                    guide = option_guide(tr('Security group preparation'), [('terraform', 'Terraform')])
                    self.assertIn('Terraform', guide.entries[0]['effect'])

    def test_trial_web_requires_explicit_choice_and_preserves_old_tunnel(self):
        for language in ('en', 'zh-CN'):
            for renderer in ('plain', 'huh'):
                for previous in ('new', 'saved', 'draft', 'access'):
                    with self.subTest(language=language, renderer=renderer, previous=previous), \
                            TemporaryDirectory() as tmp, use_language(language):
                        wizard, lines, menus = self.wizard(Path(tmp) / 'out', renderer)
                        wizard.delivery = True
                        wizard.state.update(console_mode='new', console_deploy='IAAS', deploy_type='IAAS',
                                            console_key_pair={'CreateAtInstall': True},
                                            console_security_group={'CreateAtInstall': True})
                        if previous == 'saved':
                            wizard.state['_choices'] = {'console.web': 'public-ssh'}
                        elif previous == 'draft':
                            wizard.ui.step_inputs = {('option', 'console.web'): 'public-ssh'}
                        elif previous == 'access':
                            wizard.state['console_web_access'] = {'mode': 'public-ssh'}
                        wizard.public_console_access = Mock(side_effect=lambda old, mode: {'mode': mode})
                        wizard.console_web()
                        shown = str(menus if renderer == 'huh' else lines)
                        self.assertIn(tr('Direct public IP access (testing only)'), shown)
                        self.assertEqual(tr('Keep the previous SSH tunnel (no public web access)') in shown,
                                         previous != 'new')
                        self.assertEqual(wizard.state['console_web_access']['mode'],
                                         'private' if previous == 'new' else 'public-ssh')

    def test_saved_preferences_survive_recommendation_display(self):
        for language in ('en', 'zh-CN'):
            for renderer in ('plain', 'huh'):
                with TemporaryDirectory() as tmp, use_language(language):
                    wizard, lines, menus = self.wizard(Path(tmp) / 'out', renderer)
                    wizard.state['_choices'] = {
                        'kafka.sizing': 'plan', 'kafka.schema_registry': 'on',
                        tr('Prometheus Remote Write'): 'basic',
                    }
                    wizard.sizing()
                    wizard.schema()
                    wizard.metrics_mode()
                    self.assertEqual(wizard.state['sizing_mode'], 'plan')
                    self.assertTrue(wizard.state['schema'])
                    self.assertEqual(wizard.state['metrics_auth'], 'basic')

    def test_test_certificates_remain_explicit_choices_even_for_quick_sizing(self):
        for language in ('en', 'zh-CN'):
            for renderer in ('plain', 'huh'):
                for state_choice in (None, 'test'):
                    with self.subTest(language=language, renderer=renderer, saved=state_choice), TemporaryDirectory() as tmp, use_language(language):
                        wizard, lines, menus = self.wizard(Path(tmp) / 'out', renderer)
                        wizard.state = dict(fixture(), dns_mode='private', transport=['tls'], auth=['sasl'], sizing_mode='quick')
                        wizard.state['zone']['Name'] = 'demo.internal'
                        if state_choice:
                            wizard.state['_choices'] = {'kafka.tls_server_certificate': state_choice}
                        with patch.object(wizard, 'file', side_effect=Back()), \
                             patch('certificates.local_test_tls', side_effect=Back()) as generate:
                            with self.assertRaises(Back):
                                wizard.certificate()
                        self.assertEqual(generate.called, bool(state_choice))
                        label = tr('Generate test certificates automatically (test only)')
                        if renderer == 'huh':
                            self.assertIn(label, [text for _, text in menus[-1][1]])
                            self.assertEqual(menus[-1][2], '3' if state_choice else '1')
                        else:
                            self.assertIn(f'3. {label}', lines)
                            self.assertIn(tr('Current/default: {0} (Enter to keep)',
                                             label if state_choice else tr('Use existing certificate files')), lines)

    def test_conditional_recommendations_for_console_and_eks_resources(self):
        for language in ('en', 'zh-CN'):
            for renderer in ('plain', 'huh'):
                with self.subTest(language=language, renderer=renderer), TemporaryDirectory() as tmp, use_language(language):
                    wizard, lines, menus = self.wizard(Path(tmp) / 'out', renderer)
                    wizard.configuration_mode()
                    self.assertEqual(wizard.state['configuration_mode'], 'automatic')
                    self.assert_menu(renderer, lines, menus,
                                     tr('Discover AWS resources (recommended with read access)'), 1)
                    manual = '手动填写' if language == 'zh-CN' else 'Enter resources manually'
                    if renderer == 'huh':
                        _, rows, _ = menus[-1]
                        self.assertEqual(rows[1][1], manual)
                    else:
                        self.assertIn(f'2. {manual}', lines)
                    wizard.state.update(console_mode='new', console_deploy='K8S')
                    wizard.console_web()
                    self.assertEqual(wizard.state['console_web_access']['mode'], 'local')
                    self.assert_menu(renderer, lines, menus,
                                     recommendation_label('Open a temporary Console connection with EKS port forwarding',
                                                          tr('a trial uses one machine with EKS port-forward access')), 3)
                    wizard.console_storage()
                    self.assert_menu(renderer, lines, menus,
                                     recommendation_label('Use the default EBS data volume',
                                                          tr('you do not need shared Console storage')), 1)
                    self.assertEqual(wizard.choose_eks_capacity_mode(), 'managed')
                    self.assert_menu(renderer, lines, menus,
                                     recommendation_label('AWS managed node group',
                                                          tr('you have a compatible managed node group with enough nodes')), 1)
                    subnet = {'SubnetId': 'subnet-fixture', 'VpcId': 'vpc-fixture', 'AvailabilityZone': 'us-east-1a',
                              'AvailableIpAddressCount': 20}
                    wizard.state.update(vpc={'VpcId': 'vpc-fixture'}, subnets=[subnet], node_count=3)
                    wizard.console_subnet()
                    self.assertEqual(wizard.state['console_subnet'], subnet)
                    self.assert_menu(renderer, lines, menus,
                                     recommendation_label('Reuse the suggested Kafka subnet',
                                                          tr('your network team allows both workloads in one subnet')), 1)
                    wizard.lb_subnets()
                    self.assertEqual(wizard.state['lb_subnets'], [subnet])
                    self.assert_menu(renderer, lines, menus,
                                     recommendation_label('Reuse the Kafka node subnets',
                                                          tr('the network team allows shared subnets')), 1)
                    # The recommendation is unavailable when the recorded subnet capacity is insufficient.
                    lines.clear()
                    menus.clear()
                    subnet['AvailableIpAddressCount'] = 1
                    replacement = dict(subnet, SubnetId='subnet-other', AvailableIpAddressCount=20)
                    wizard.state['az_count'] = 1
                    with patch.object(wizard, 'subnets', return_value=[replacement]):
                        wizard.lb_subnets()
                    self.assertEqual(wizard.state['lb_subnets'], [replacement])
                    self.assertFalse(menus)
                    self.assertNotIn(recommendation_label('Reuse the Kafka node subnets',
                                                          tr('the network team allows shared subnets')), '\n'.join(lines))

    def test_direct_eks_test_credentials_are_not_the_unknown_default(self):
        for language in ('en', 'zh-CN'):
            for renderer in ('plain', 'huh'):
                for saved in (None, 'auto'):
                    with self.subTest(language=language, renderer=renderer, saved=saved), TemporaryDirectory() as tmp, use_language(language):
                        wizard, lines, menus = self.wizard(Path(tmp) / 'out', renderer)
                        wizard.state.update(namespace='test', eks={'name': 'eks'}, home={'region': 'us-east-1', 'softwareVersion': '5.5.16'},
                                            software_protocol='SASL_SSL', software_access_mode='cluster', sizing_mode='quick')
                        if saved:
                            wizard.state['software_client_security_source'] = saved
                        # Inspect the real menu, then back out before any preparation.
                        if renderer == 'huh':
                            def stop(title, rows, *, current, **kwargs):
                                menus.append((title, rows, current))
                                raise Back()
                            wizard.ui.forms.select.side_effect = stop
                        else:
                            wizard.ui.read = Mock(side_effect=Back())
                        with self.assertRaises(Back):
                            wizard.software_client_security()
                        label = tr('Generate certificates and credentials for a quick EKS-only test')
                        default = label if saved else tr('Show commands to prepare the Kafka TLS and authentication Secrets')
                        self.assert_menu(renderer, lines, menus, default, 1 if saved else 2)
                        if renderer == 'huh':
                            self.assertIn(label, [text for _, text in menus[-1][1]])
                        else:
                            self.assertIn(f'1. {label}', lines)
