"""Run setup.py in a PTY with only local, allowlisted discovery responses."""
import os
from pathlib import Path
import tempfile
import unittest

from huh_ui import HELPER
from test_terminal import SCRIPT, TerminalSession


# Loaded in the child only. Never call AWS CLI, the subscription service or Terraform.
FIXTURE = r'''
import base64, json, os, socket, sys
from pathlib import Path
from core import AWS, AWSReadError
from discovery_permissions import _reads
import setup

trace = Path(os.environ['DISCOVERY_TRACE'])
def record(name):
    with trace.open('a') as f:
        print(name, file=f)

def guard(event, args):
    if event == 'socket.connect' or (event == 'subprocess.Popen' and
                                     Path(args[0]).resolve() != HELPER.resolve()):
        record('unexpected')
        raise AssertionError(event)

from huh_ui import HELPER
sys.addaudithook(guard)
home = {'environmentId': 'env-fixture', 'clientId': 'fixture', 'clientSecret': 'fixture',
        'region': 'us-east-1', 'opsBucket': {'bucketName': 'fixture-ops'}}
config = base64.b64encode(json.dumps(home).encode()).decode()
setup.read_home_command = lambda *a, **k: (
    f'docker run -e CONFIG={config} -e CLOUD_PROVIDER=aws automq.azurecr.io/automq/automq-byoc-console:8.4.7-aws')
original_init = setup.Wizard.__init__
def init(self, *args, **kwargs):
    original_init(self, *args, **kwargs)
    self.home_reader = lambda home: record('subscription') or {'available': True}
setup.Wizard.__init__ = init

def read(self, service, operation, *args, **kwargs):
    record(operation)
    if (service, operation) == ('sts', 'get-caller-identity'):
        return {'Account': '123456789012', 'Arn': 'arn:aws:iam::123456789012:role/example'}
    assert operation in AWS.ALLOWED[service]
    check = next(r for r in _reads('IAAS', 'new', ()) if r.field and (r.service, r.operation) == (service, operation))
    if operation == 'describe-vpcs':
        if os.environ['DISCOVERY_CASE'] == 'denied':
            raise AWSReadError(service, operation, 'UnauthorizedOperation')
        return {'Vpcs': [{'VpcId': 'vpc-0123456789abcdef0', 'CidrBlock': '10.0.0.0/16',
                          'Tags': [{'Key': 'Name', 'Value': 'sample-vpc'}]}]}
    if operation == 'describe-subnets':
        return {'Subnets': [dict(VpcId='vpc-0123456789abcdef0', SubnetId='subnet-12345678',
                                 State='available', AvailabilityZone='us-east-1a',
                                 CidrBlock='10.0.1.0/24', AvailableIpAddressCount=10)]}
    return {check.field: {'Value': 'ami-123abc'} if check.scope == 'public-ami' else []}

AWS.read = read
'''


class DiscoveryTerminalTests(TerminalSession):
    def journey(self, mode, lang, case):
        zh = lang == 'zh-CN'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            trace = root / 'calls'
            trace.touch()
            (root / 'sitecustomize.py').write_text(FIXTURE)
            process, expect, send, output = self.terminal([
                str(SCRIPT / 'setup.py'), '--lang', lang, '--ui', mode, '--output', str(root / 'export'),
            ], no_color=True, columns=80, extra_env={
                'PYTHONPATH': os.pathsep.join((folder, str(SCRIPT))),
                'DISCOVERY_TRACE': str(trace), 'DISCOVERY_CASE': case, 'HOME': folder,
                'AWS_EC2_METADATA_DISABLED': 'true',
            })
            try:
                def select(title, second=False, *, shortcut=None):
                    expect(title)
                    expect('> ' if mode == 'plain' else ('官方文档' if zh else 'Official docs'))
                    if shortcut:
                        send(shortcut + (b'\r' if mode == 'plain' else b''))
                    elif second:
                        send(b'2\r' if mode == 'plain' else b'\x1b[B\r')
                    else:
                        send(b'\r')

                expect('按 Enter 开始配置' if zh else 'Press Enter to start setup')
                send(b'\r')
                select('你想用哪种方式填写 AWS 资源？' if zh else 'How should the wizard get your AWS resources?',
                       case == 'manual', shortcut=b'i' if case.startswith('review') else None)
                select('你想如何部署 AutoMQ？' if zh else 'How do you want to deploy AutoMQ?')
                platform = 'Kafka 和 Console 部署在哪里？' if zh else 'Choose the deployment platform for Kafka and Console'
                select(platform)
                if case.startswith('review'):
                    expect('目标 AWS 账号 ID' if zh else '12-digit AWS account ID')
                    send(b'123456789012\r')
                    expect('discovery-read-policy.json')
                    select('显示完整策略 JSON' if zh else 'Show the complete policy JSON', second=True)
                    self.assertEqual(trace.read_text(), '')
                    select('开始只读查询' if zh else 'Start read-only discovery', second=case == 'review_manual')
                if case in ('manual', 'review_manual'):
                    if case == 'manual':
                        expect('目标 AWS 账号 ID' if zh else '12-digit AWS account ID')
                        send(b'123456789012\r')
                    expect('VPC ID')
                    self.assertEqual(trace.read_text(), '')
                elif case == 'denied':
                    select('接下来如何处理？' if zh else 'How do you want to resolve the AWS check?')
                    expect('VPC ID')
                    self.assertEqual(trace.read_text().splitlines().count('describe-vpcs'), 1)
                else:
                    expect('sample-vpc')
                    calls = trace.read_text()
                    self.assertEqual(calls.splitlines().count('subscription'), 1)
                    self.assertEqual(calls.splitlines().count('describe-vpcs'), 2)  # fresh inventory after preflight
                    send(b'b\r' if mode == 'plain' else b'\x1b')
                    expect(platform)
                    self.assertEqual(trace.read_text(), calls)
                self.assertNotIn('unexpected', trace.read_text())
                for old in ('如何继续配置 AWS 资源', 'How do you want to continue configuring AWS resources'):
                    self.assertNotIn(old.encode(), output)
            finally:
                self.stop(process)

    def test_plain(self):
        for case, lang in [('automatic', 'en'), ('manual', 'zh-CN'), ('denied', 'en'), ('review', 'zh-CN'),
                           ('review_manual', 'en')]:
            with self.subTest(case=case):
                self.journey('plain', lang, case)

    @unittest.skipUnless(os.access(HELPER, os.X_OK), 'Build the optional Huh executable first')
    def test_huh(self):
        for case, lang in [('automatic', 'zh-CN'), ('manual', 'en'), ('denied', 'zh-CN'), ('review', 'en'),
                           ('review_manual', 'zh-CN')]:
            with self.subTest(case=case):
                self.journey('huh', lang, case)
