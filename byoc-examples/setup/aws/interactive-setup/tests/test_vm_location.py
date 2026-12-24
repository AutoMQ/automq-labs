"""VM placement menus use one paginated regional inventory per refresh."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from core import AWSReadError
from flows import AWSWizard
from huh_ui import HELPER
from setup import UI
from test_discovery_terminal import FIXTURE
from test_terminal import SCRIPT, TerminalSession


VM = FIXTURE + r'''
def query(self, service, op, *args, **kw):
    if op == 'describe-vpc-attribute':
        record(op)
        assert args[1] == 'vpc-11111111'
        return {args[-1][0].upper() + args[-1][1:]: {'Value': True}}
    if op == 'describe-vpcs' and not args:
        return {'Vpcs': [dict(VpcId='vpc-'+i*8, State='available', CidrBlock='10.'+i+'.0.0/16',
                              Tags=[{'Key':'Name','Value':name}])
                         for i,name in [('0','empty'),('1','orders'),('2','payments')]]}
    if op == 'describe-subnets' and not args:
        record('full-inventory')
        return {'Subnets': [dict(VpcId='vpc-'+i*8, State='available', SubnetId='subnet-'+str(n),
                                 AvailabilityZone='us-east-1'+zone, AvailableIpAddressCount=free,
                                 CidrBlock='10.'+i+'.'+str(n)+'.0/24')
                            for n,(i,zone,free) in enumerate([('0','a',0),('1','a',4),('1','a',7),('1','b',6),
                                                             ('2','a',3),('2','b',4),('2','c',5)])]}
    return read(self, service, op, *args, **kw)
AWS.read=query
'''


class PlacementTerminal(TerminalSession):
    def journey(self, zh):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            trace = root / 'calls'
            (root / 'sitecustomize.py').write_text(VM)
            process, expect, send, output = self.terminal([
                str(SCRIPT / 'setup.py'), '--lang', 'zh-CN' if zh else 'en', '--ui', 'huh' if zh else 'plain',
                '--output', str(root / 'out')], no_color=True, columns=54 if zh else 80, extra_env={
                    'PYTHONPATH': os.pathsep.join((folder, str(SCRIPT))),
                    'DISCOVERY_TRACE': str(trace), 'DISCOVERY_CASE': 'automatic', 'HOME': folder,
                    'AWS_EC2_METADATA_DISABLED': 'true'})
            try:
                def answer(key=b''):
                    expect('官方文档' if zh else '> ')
                    send(key + b'\r')

                expect('按 Enter 开始配置' if zh else 'Press Enter to start setup')
                send(b'\r')
                answer()
                answer(b'' if zh else b'2')
                expect('部署在哪里' if zh else 'Choose the deployment platform')
                answer()
                expect('已排除 1' if zh else 'available IPv4 subnets · 1')
                expect('vpc-11111111')
                expect('2 个可用区 · 3 个子网' if zh else 'AZs 2 · Subnets 3')
                expect('orders')
                expect('vpc-22222222')
                expect('3 个可用区 · 3 个子网' if zh else 'AZs 3 · Subnets 3')
                self.assertNotIn(b'vpc-00000000', output)
                answer(b'' if zh else b'1')
                expect('us-east-1a × 2')
                if not zh:
                    expect('Confirm the existing Console manages this VPC')
                    answer(b'yes')
                expect('输入集群名称' if zh else 'Enter cluster name')
                send(b'\r')
                expect('集群描述（可选）' if zh else 'Optional cluster description')
                send(b'\r')
                expect('返回选择 VPC' if zh else 'Return to VPC selection')
                self.assertNotIn(('三可用区' if zh else 'Three AZs').encode(), output)
                answer(b'\x1b[B' if zh else b'2')
                expect('vpc-22222222')
                calls = trace.read_text().splitlines()
                self.assertEqual(calls.count('full-inventory'), 2)
                self.assertEqual(calls.count('describe-vpc-attribute'), 2)
                self.assertNotIn('unexpected', calls)
            finally:
                self.stop(process)

    def test_existing_console_plain(self):
        self.journey(False)

    @unittest.skipUnless(os.access(HELPER, os.X_OK), 'Build the optional Huh executable first')
    def test_new_console_narrow_huh(self):
        self.journey(True)


class PlacementChecks(unittest.TestCase):
    def setUp(self):
        base = tempfile.TemporaryDirectory()
        self.addCleanup(base.cleanup)
        self.lines, self.answers = [], []
        self.aws = Mock(region='us-east-1')
        self.wizard = AWSWizard(Path(base.name) / 'out', UI(lambda _: self.answers.pop(0), self.lines.append),
                                aws_factory=lambda _: self.aws)
        self.wizard.state.update(configuration_mode='automatic', account='123456789012',
                                 home={'region': self.aws.region}, deploy_type='IAAS', console_mode='new')
        self.vpcs = {'Vpcs': [dict(VpcId='vpc-12345678', State='available', CidrBlock='10.0.0.0/16')]}
        self.dns = [{'EnableDnsSupport': {'Value': True}}, {'EnableDnsHostnames': {'Value': True}}]

    def test_unverified_does_not_block_or_reuse_old_counts(self):
        for partial in [AWSReadError('ec2', 'describe-subnets', 'AccessDenied'), {'Subnets': [], 'NextToken': 'next'},
                        {'Subnets': [{'VpcId': 'vpc-12345678'}]}]:
            with self.subTest(partial=type(partial)):
                self.lines.clear()
                self.wizard._vm_coverage = {('123456789012', self.aws.region, 'vpc-12345678'): 1}
                self.aws.read.side_effect = [{'Account': '123456789012'}, self.vpcs, partial, *self.dns]
                self.answers.extend(['1', '3'])
                self.wizard.context()
                self.wizard.layout()
                self.assertEqual(self.wizard.state['az_count'], 3)
                self.assertIn('Subnets unverified', '\n'.join(self.lines))
                self.assertNotIn('Subnets 0', '\n'.join(self.lines))

    def test_empty_keeps_manual_entry_available(self):
        self.aws.read.side_effect = [{'Account': '123456789012'}, self.vpcs, {'Subnets': []}]
        self.answers.extend(['m', 'vpc-abcdef01', '10.2.0.0/16', 'yes'])
        self.wizard.context()
        self.assertEqual(self.wizard.state['vpc']['VpcId'], 'vpc-abcdef01')
        self.assertTrue(self.wizard.manual_enabled('network'))
        self.assertEqual(self.aws.read.call_count, 3)

    def test_empty_can_refresh_and_select_three_zones(self):
        rows = [dict(VpcId='vpc-12345678', State='available', SubnetId=f'subnet-{n}', AvailabilityZone=zone,
                     AvailableIpAddressCount=5, CidrBlock=f'10.0.{n}.0/24') for n, zone in enumerate('abc')]
        self.aws.read.side_effect = [{'Account': '123456789012'}, self.vpcs, {'Subnets': []},
                                     self.vpcs, {'Subnets': rows}, *self.dns]
        self.answers.extend(['d', '', 'r', '1', '3'])
        self.wizard.context()
        self.wizard.layout()
        self.assertEqual(self.wizard.state['az_count'], 3)
        self.assertIn('No available subnet with a free IPv4 address', '\n'.join(self.lines))
        self.assertEqual(self.aws.read.call_count, 7)
