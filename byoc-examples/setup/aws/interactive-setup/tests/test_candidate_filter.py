"""Small offline checks using the same selectors as the interactive wizard."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from candidate_filter import security_groups
from core import SetupError, validate_console_sg
from flows import AWSWizard
from huh_ui import HELPER
from resources import validate_sg, sg_rules
from setup import UI
from test_terminal import TerminalSession


VPC = 'vpc-12345678'
CIDR = '10.0.0.0/16'


def group(name, ports, source=CIDR):
    peer = (dict(UserIdGroupPairs=[dict(GroupId=source)]) if source.startswith('sg-')
            else dict(IpRanges=[dict(CidrIp=source)]))
    return dict(GroupId=name, VpcId=VPC, GroupName=name, IpPermissions=[
        dict(IpProtocol='tcp', FromPort=port, ToPort=port, **peer) for port in ports])


class Candidates(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.lines = []
        self.inputs = iter(())
        self.ui = UI(read=lambda _: next(self.inputs), show=self.lines.append)
        self.w = AWSWizard(Path(temp.name) / 'draft', self.ui)
        self.w.delivery = True
        self.w.state.update(vpc=dict(VpcId=VPC, CidrBlock=CIDR), configuration_mode='automatic')
        self.w.aws = Mock(region='us-east-1')

    def test_fsxn_complementary_ports_and_split_networks(self):
        self.w.state['filesystem'] = dict(fileSystemType='ONTAP_V2')
        rules = sg_rules(self.w.state, True)
        ports = [p for p, *_ in rules]
        good = [group('a', ports, '10.0.0.0/17'), group('b', ports[:-1], '10.0.128.0/17'),
                group('c', ports[-1:], '10.0.128.0/17')]
        self.w.aws.read.return_value = dict(SecurityGroups=[group('bad', [23]), *good])
        self.inputs = iter(['1,2,3'])
        self.assertEqual(self.w.discover_security_groups(True, rules), good)
        self.assertIn('Checked 4 · Selectable 3 · Excluded 1', self.lines)
        self.assertEqual(security_groups(self.ui, good[:2], VPC, rules), [])
        self.assertIn('TCP 4046', '\n'.join(self.lines))
        with self.assertRaises(SetupError):
            validate_sg(good[0], VPC, rules)

    def test_single_group_and_exact_source_or_incomplete_inventory(self):
        rows = [group('a', [22]), group('b', [8080]), group('ok', [22, 8080]), dict(VpcId=VPC)]
        rules = [(22, CIDR), (8080, CIDR)]
        self.assertEqual(security_groups(self.ui, rows, VPC, rules, single=True), [rows[2]])
        validate_console_sg(rows[2], VPC, CIDR)
        with self.assertRaises(SetupError):
            validate_console_sg(rows[0], VPC, CIDR)
        target = group('target', [2049], 'sg-node')
        self.assertEqual(security_groups(self.ui, [group('public', [2049], '0.0.0.0/0'),
                         group('wrong', [2049], 'sg-other'), target], VPC, [(2049, 'sg-node')]), [target])
        self.assertIn('cannot verify', '\n'.join(self.lines))

    def test_no_groups_then_all_excluded_then_refresh(self):
        good = group('fs', [2049])
        self.w.aws.read.side_effect = [dict(SecurityGroups=items) for items in ([], [group('a', [22])], [good])]
        self.inputs = iter(['r', 'r', '1'])
        self.assertEqual(self.w.discover_security_groups(True, [(2049, CIDR, 'efs')]), [good])
        text = '\n'.join(self.lines)
        self.assertIn('No resources returned', text)
        self.assertIn('Selectable 0 · Excluded 1', text)

    def test_nat_filters_before_display_and_rechecks_selected(self):
        def row(name, free):
            return dict(SubnetId=name, AvailabilityZone='zone-a', State='available',
                        AvailableIpAddressCount=free, CidrBlock=CIDR, VpcId=VPC)
        good = row('good', 10)
        self.w.aws.read.return_value = dict(Subnets=[row('public', 11), good, row('low', 2), row('unknown', None)])
        self.inputs = iter(['1'])
        with patch('flows.validate_network'), patch('endpoints.inspect_eks_subnet_nat',
                side_effect=[[dict(subnetIds=['public'])], []]) as check:
            result = self.w.discover_subnets('pick', 1, None, 3, require_nat=True)
        self.assertEqual(result, [good])
        self.assertEqual([c.args[2] for c in check.call_args_list], [['public', 'good'], ['good']])
        self.assertIn('Checked 4 · Selectable 1 · Excluded 3', self.lines)

    def test_managed_active_and_subnets_and_karpenter_zero_ready(self):
        self.w.state.update(wal='S3WAL', eks=dict(name='demo'), subnets=[dict(SubnetId='s', AvailabilityZone='a')])
        valid = dict(status='ACTIVE', subnets=['s'], instanceTypes=['m7g.xlarge'], scalingConfig=dict(maxSize=3))
        self.assertIsNone(self.w.node_group_exclusion(valid))
        for change in [dict(status='DELETING'), dict(subnets=['other']), dict(scalingConfig=dict(maxSize=1))]:
            self.assertTrue(self.w.node_group_exclusion(dict(valid, **change)))
        pools = [dict(metadata=dict(name=name), spec=dict(template=dict(spec=dict(nodeClassRef=dict(name=name)))))
                 for name in ('stale', 'workers')]
        data = dict(nodes=dict(items=[]), nodeclasses=dict(items=[
            dict(metadata=dict(name='workers'), status=dict(subnets=[dict(id='s')]))]))
        self.inputs = iter(['1'])
        with patch.object(self.w, 'offered_instance_types',return_value=self.w.instance_catalog()) as offers:
            pool, _ = self.w.choose_nodepool(pools, data)
        self.assertEqual(pool, pools[1])
        offers.assert_called_once()
        self.assertIn('Checked 2 · Selectable 1 · Excluded 1', self.lines)

    def test_amp_and_ec2_role_filter_still_refetch(self):
        self.inputs = iter(['1', '1'])
        def role(name, svc):
            return dict(RoleName=name, Arn='arn:'+name, AssumeRolePolicyDocument=dict(Statement=dict(
                Action='sts:AssumeRole', Effect='Allow', Principal=dict(Service=svc))))
        good = role('worker', 'ec2.amazonaws.com')
        amp = dict(workspaceId='ok', arn='test', status=dict(statusCode='ACTIVE'),
                   prometheusEndpoint='https://example.com/')
        self.w.aws.read.side_effect = [
            dict(workspaces=[dict(amp, workspaceId='busy', status=dict(statusCode='DELETING')), amp]),
            dict(workspace=amp), dict(Roles=[role('wrong', 'lambda.amazonaws.com'), good]),
            dict(Role=good), dict(InstanceProfiles=[dict(Arn='profile')])]
        self.w.discover_metrics_workspace()
        from setup import Wizard
        Wizard.identity(self.w, 'cluster_role', 'cluster-role')
        self.assertEqual(self.w.state['cluster_role'], good)
        self.assertEqual([c.args[1] for c in self.w.aws.read.call_args_list],
                         ['list-workspaces','describe-workspace','list-roles','get-role','list-instance-profiles-for-role'])


class RefreshTerminal(TerminalSession):
    def test_removed_group_never_replaced_by_enter(self):
        code = """
from candidate_filter import security_groups
from setup import UI
from i18n import use_language
from huh_ui import HuhForms
import sys
with use_language('zh-CN'):
    ui = UI(forms=HuhForms.for_terminal(sys.argv[1]))
    cidr = '10.0.0.0/16'
    def row(name, ports):
        return dict(GroupId=name, VpcId='v', IpPermissions=[dict(IpProtocol='tcp', FromPort=p,
                    ToPort=p, IpRanges=[dict(CidrIp=cidr)]) for p in ports])
    old = row('old', [22,8080])
    batches = iter([[old], [row('old', [22]), row('first', [22,8080]), row('second', [22,8080])]])
    def fetch():
        return security_groups(ui, next(batches), 'v', [(22,cidr),(8080,cidr)], single=True)
    key = lambda r: r['GroupId']
    selected = ui.choose('选择安全组', fetch, key, key, current=old, default_first=True)
    print('RESULT=' + key(selected), flush=True)
"""
        for mode in ['plain', 'huh']:
            if mode == 'huh' and not (HELPER.is_file() and os.access(HELPER, os.X_OK)):
                self.skipTest('Huh helper is not installed')
            with self.subTest(mode=mode):
                process, expect, send, output = self.terminal(['-B', '-c', code, mode], columns=54, no_color=True)
                expect('old')
                send(b'r' if mode == 'huh' else b'r\r')
                expect('本次检查 3 项')
                expect('上次选择已不可用')
                expect('second')
                send(b'\r\x1b[B\x1b[B\r' if mode == 'huh' else b'\r2\r')
                expect('RESULT=second')
                self.assertNotIn(b'RESULT=first', output)
                self.assertEqual(process.wait(timeout=5), 0)
