"""Verify local EKS evidence checks inherit the API route already tested by the wizard."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from core import SetupError
from eks import evidence_command, run_evidence_check
from test_complete import cluster
from test_setup import fixture


class EvidenceRouteTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        tools = self.root / 'tools'
        tools.mkdir()
        self.log = self.root / 'route.log'
        self.endpoint = 'example.eks.amazonaws.com'
        self.env = {
            **os.environ,
            'PATH': f'{tools}:{os.environ["PATH"]}',
            'NO_PROXY': self.endpoint,
            'no_proxy': self.endpoint,
            'EKS_ROUTE_TEST_LOG': str(self.log),
            'AWS_SESSION_TOKEN': 'fixture-private-session-token',
        }
        for tool in ('aws', 'kubectl'):
            program = tools / tool
            program.write_text(f'#!{sys.executable}\n' + '''
import json
import os
from pathlib import Path
import subprocess
import sys

name = Path(sys.argv[0]).name
with Path(os.environ['EKS_ROUTE_TEST_LOG']).open('a') as output:
    output.write(name + ' ' + ' '.join(sys.argv[1:3]) + ' ' + os.environ.get('NO_PROXY', '') + '\\n')
if name == 'kubectl':
    # Kubernetes' AWS credential plugin is a child of the Kubernetes process.
    subprocess.run(['aws', 'eks', 'get-token'], capture_output=True, check=True)
    if os.environ.get('EKS_ROUTE_TEST_FAIL'):
        print('Unable to connect to the server: context deadline exceeded', file=sys.stderr)
        sys.exit(1)
    if 'nodes' in sys.argv:
        print(json.dumps({'items': [{'metadata': {'name': 'worker'},
            'spec': {'providerID': 'aws:///us-east-1a/i-0123456789abcdef0'},
            'status': {'conditions': [{'type': 'Ready', 'status': 'True'}]}}]}))
        sys.exit(0)
print(json.dumps({'items': []}))
''')
            program.chmod(0o700)
        self.script = evidence_command(self.root, fixture(), cluster(), 'automq-eks')
        self.output = self.root / 'automq-eks-evidence.json'

    def test_verified_route_reaches_collector_kubectl_and_aws_credential_plugin(self):
        before = os.environ.copy()
        raw = run_evidence_check(self.script, self.output, env=self.env)
        recorded = self.log.read_text().splitlines()
        self.assertTrue(any('aws eks update-kubeconfig' in line for line in recorded))
        self.assertEqual(sum('aws eks get-token' in line for line in recorded), 4)
        self.assertTrue(all(line.endswith(self.endpoint) for line in recorded), recorded)
        self.assertEqual(json.loads(raw)['clusterArn'], cluster()['arn'])
        self.assertEqual(json.loads(raw)['nodes']['items'][0]['spec']['providerID'],
                         'aws:///us-east-1a/i-0123456789abcdef0')
        self.assertNotIn('fixture-private-session-token', raw)
        self.assertEqual(os.environ, before)

    def test_failed_check_preserves_evidence_and_sanitizes_the_diagnostic(self):
        self.output.write_text('prior successful evidence')
        with self.assertRaisesRegex(SetupError, 'could not connect to the Kubernetes API') as error:
            run_evidence_check(self.script, self.output,
                               env={**self.env, 'EKS_ROUTE_TEST_FAIL': '1'})
        self.assertEqual(self.output.read_text(), 'prior successful evidence')
        self.assertNotIn('fixture-private-session-token', str(error.exception))
        self.assertIn('get --raw=/version', '\n'.join(error.exception.details))

    def test_legacy_call_inherits_the_terminal_environment(self):
        self.output.write_text('{}')
        result = subprocess.CompletedProcess([], 0, '', '')
        with patch('eks.subprocess.run', return_value=result) as run:
            run_evidence_check(self.script, self.output)
        self.assertNotIn('env', run.call_args.kwargs)


if __name__ == '__main__':
    unittest.main()
