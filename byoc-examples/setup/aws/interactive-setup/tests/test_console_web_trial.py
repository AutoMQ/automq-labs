"""Public browser access is independent of the protected provider channel."""
from contextlib import ExitStack, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from console_access import ConsoleProbeError, verified_web_origin
from core import tags
from native_terraform_delivery import load
from native_terraform_ec2_bootstrap import LAUNCH
from native_terraform_ec2_console import validate_ec2_review
from setup import main
from test_native_delivery import unexpected
from test_native_terraform_lifecycle import private
from test_verification_local import export_tls


class WebTrialTests(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        out = Path(stack.enter_context(TemporaryDirectory())).resolve() / 'deployment'
        mask = os.umask(0o022)
        try:
            self.root = export_tls(out, web=True)
        finally:
            os.umask(mask)
        self.info = load(self.root)
        stage = self.root / 'console'
        self.values = json.loads((stage / 'ordinary.auto.tfvars.json').read_bytes())['ordinary']
        launch = dict(InstanceId='i-12345678', PublicIp='8.8.4.4', PrivateIp='10.20.2.9')
        private(stage / LAUNCH, json.dumps(launch).encode())
        sg = 'sg-01234567'
        state = dict(resources=[dict(mode='managed', type='aws_security_group', name='console',
                                    instances=[dict(attributes={'id': sg})])],
                     outputs={'instance_id': {'value': launch['InstanceId']}, 'public_ip': {'value': launch['PublicIp']}})
        private(stage / 'terraform.tfstate', json.dumps(state).encode())
        self.target = dict(InstanceId=launch['InstanceId'], State={'Name': 'running'}, SecurityGroups=[{'GroupId': sg}],
                           PublicIpAddress=launch['PublicIp'], PrivateIpAddress=launch['PrivateIp'],
                           VpcId=self.info['vpc'], SubnetId=self.values['subnet'], KeyName=self.info['operator_key'],
                           Tags=tags(self.info['name'], 'console'))
        self.group = dict(GroupId=sg, GroupName=self.info['console_group'], VpcId=self.info['vpc'],
                          OwnerId=self.info['account'], Tags=tags(self.info['name'], 'console-sg'),
                          IpPermissions=[dict(FromPort=p, ToPort=p, IpProtocol='tcp',
                                              IpRanges=[dict(CidrIp=self.values['group_plan']['source'])])
                                         for p in [8080, 22]])
        self.url = 'http://8.8.4.4:8080/auth/login'
        def describe(args, timeout):
            return {'get-caller-identity': dict(Account=self.info['account']),
                    'describe-instances': dict(Reservations=[dict(OwnerId=self.info['account'], Instances=[self.target])]),
                    'describe-security-groups': dict(SecurityGroups=[self.group])}[args[2]]
        for name in ['subprocess.Popen', 'socket.create_connection', 'console.public_console_tunnel',
                     'native_terraform_ec2_bootstrap.console_connection', 'native_terraform_delivery.bundle_lifecycle']:
            stack.enter_context(patch(name, side_effect=unexpected))
        stack.enter_context(patch('native_terraform_bundle._status', return_value='installed'))
        stack.enter_context(patch('native_terraform_ec2_bootstrap.bootstrap_status', return_value='completed'))
        stack.enter_context(patch('verification_runners.read', side_effect=describe))
        self.page = stack.enter_context(patch('console_access.verify_console_page'))
        self.browser = stack.enter_context(patch('console_access.webbrowser.open'))
        self.ui = Mock()
        self.ui.read.side_effect = unexpected
        stack.enter_context(patch('setup.UI', return_value=self.ui))
        stack.enter_context(redirect_stdout(StringIO()))

    def open(self, lang='zh-CN'):
        return main(['--lang', lang, '--open-console-from', str(self.root.parent)])

    def test_browser_opens_once_without_tunnel_or_wait(self):
        ordinary = self.root / 'console/ordinary.auto.tfvars.json'
        self.assertEqual(ordinary.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.open(), 0)
        self.page.assert_called_once_with('http://8.8.4.4:8080', direct=True)
        self.browser.assert_called_once_with(self.url)
        self.ui.show.assert_called_once_with(self.url)
        self.assertIn('明文', str(self.ui.explain.call_args_list))
        self.ui.read.assert_not_called()

    def test_broader_input_permissions_block_browser(self):
        (self.root / 'console/ordinary.auto.tfvars.json').chmod(0o644)
        self.assertEqual(self.open(), 1)
        self.page.assert_not_called()
        self.browser.assert_not_called()

    def test_reject_changed_target_or_additional_origin(self):
        for key, value in [('InstanceId', 'i-22334455'), ('PublicIpAddress', '1.1.1.1'), ('Tags', []),
                           ('SecurityGroups', [*self.target['SecurityGroups'], {'GroupId': 'sg-abcdabcd'}])]:
            with patch.dict(self.target, {key: value}):
                self.assertEqual(self.open('en'), 1)
        for extra in [dict(IpRanges=[dict(CidrIp='0.0.0.0/0')]), dict(Ipv6Ranges=[dict(CidrIpv6='::/0')]),
                      dict(UserIdGroupPairs=[dict(GroupId='sg-11223344')]), dict(ToPort=8081)]:
            with patch.dict(self.group['IpPermissions'][0], extra):
                with self.assertRaises(ConsoleProbeError):
                    verified_web_origin(self.root, self.info)
        self.page.assert_not_called()
        self.browser.assert_not_called()

    def test_changed_during_page_load_or_redirect(self):
        self.page.side_effect = lambda *a, **kw: self.target.update(PublicIpAddress='1.1.1.1')
        self.assertEqual(self.open(), 1)
        self.target['PublicIpAddress'] = '8.8.4.4'
        self.page.side_effect = ConsoleProbeError('redirect')
        self.assertEqual(self.open(), 1)
        self.browser.assert_not_called()

    def test_exact_group_and_separate_api(self):
        cfg = deepcopy(self.values)
        del cfg['name']
        validate_ec2_review(cfg)
        for source in ['8.8.8.8', '8.8.8.8/24', '8.8.8.0/24', '0.0.0.0/0', '::/0', '10.20.2.3/32']:
            with self.assertRaises(ValueError):
                validate_ec2_review(dict(cfg, group_plan=dict(cfg['group_plan'], source=source)))
        for change in [dict(generated_key=False), dict(generated_group=False), dict(security_group='sg-01020304'),
                       dict(access_mode='public-ssh')]:
            with self.assertRaises(ValueError):
                validate_ec2_review(dict(cfg, **change))
        resource = json.loads((self.root / 'console/main.tf.json').read_bytes())['resource']
        instance = resource['aws_instance']['console']
        self.assertIs(instance['associate_public_ip_address'], True)
        self.assertIn('--network=host', instance['user_data'])
        self.assertNotIn('SERVER_ADDRESS=127.0.0.1', instance['user_data'])
        rules = resource['aws_security_group']['console']['ingress']
        self.assertEqual([(r['from_port'], r['to_port']) for r in rules], [(22, 22), (8080, 8080)])
        for rule in rules:
            self.assertEqual(rule['cidr_blocks'], ['${var.ordinary.group_plan.source}'])
            self.assertFalse(rule['ipv6_cidr_blocks'] or rule['security_groups'] or rule['prefix_list_ids'] or rule['self'])
        self.assertIn('http://127.0.0.1:18080', (self.root / 'console-init/main.tf.json').read_text())
        guide = (self.root / 'README.md').read_text()
        self.assertIn('http://<public_ip>:8080/auth/login', guide)
        self.assertNotIn('Keep the Web UI on loopback only', guide)
