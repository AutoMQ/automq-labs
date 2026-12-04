import tempfile
import unittest
from pathlib import Path

from setup import UI, Wizard
from step_info import reference_lines, summary_lines


class StepInfoTests(unittest.TestCase):
    def test_summary_uses_confirmed_state_after_going_back(self):
        class TwoSteps(Wizard):
            NODE_TITLES = {'cluster_name': 'Name', 'other': 'Other'}

            def cluster_name(self):
                self.state['name'] = self.ui.prompt('Cluster name')

            def other(self):
                self.ui.prompt('Next choice')

        messages = []
        answers = iter(['previous', ':summary', 'b', ':summary', 'updated', ':summary', 'done'])
        with tempfile.TemporaryDirectory() as directory:
            wizard = TwoSteps(Path(directory) / 'out', UI(lambda _: next(answers), messages.append))
            wizard.run()
        panels = '\n'.join(messages).split('Current deployment summary')[1:]
        self.assertEqual(len(panels), 3)
        self.assertIn('Kafka cluster name: previous', panels[0])
        self.assertNotIn('Kafka cluster name: previous', panels[1])
        self.assertIn('No deployment choices are confirmed yet', panels[1])
        self.assertIn('Kafka cluster name: updated', panels[2])

    def test_summary_keeps_secrets_and_certificate_contents_out(self):
        result = '\n'.join(summary_lines({
            'name': 'example', 'account': '123456789012',
            'home': {'region': 'us-east-1', 'config': 'bootstrapSecret', 'clientSecret': 'clientSecret'},
            'console_password': 'consoleSecret', 'tls_material': {'certificateChain': 'certificateContent', 'privateKey': 'privateKeyContent'},
            'metrics_auth': 'bearer', 'metrics': {'token': 'metricSecret', 'endPoint': 'https://example.org/write?key=secret'},
            'api_credentials': {'secretKey': 'apiSecret'},
        }))
        self.assertIn('example', result)
        self.assertIn('Server private key: Provided', result)
        for secret in ('bootstrapSecret', 'clientSecret', 'consoleSecret', 'certificateContent',
                       'privateKeyContent', 'metricSecret', 'key=secret', 'apiSecret'):
            self.assertNotIn(secret, result)

    def test_reference_links_match_selected_eks_or_ec2_identity(self):
        eks = reference_lines('console_identity', {'console_binding': 'pod'})
        ec2 = reference_lines('console_identity', {'console_deploy': 'IAAS'})
        self.assertTrue(eks[1].startswith('https://docs.aws.amazon.com/eks/'))
        self.assertTrue(ec2[1].startswith('https://docs.aws.amazon.com/AWSEC2/'))
        endpoint_doc = 'https://docs.aws.amazon.com/eks/latest/userguide/cluster-endpoint.html'
        self.assertIn(endpoint_doc, reference_lines('service_access', {'deploy_type': 'K8S'}))
        self.assertNotIn(endpoint_doc, reference_lines('service_access', {'deploy_type': 'IAAS'}))
        self.assertEqual(reference_lines('description', {}), [])

    def test_numbered_prompt_can_show_step_docs_without_changing_answer(self):
        messages = []
        answers = iter([':docs', 'confirmed'])
        ui = UI(lambda _: next(answers), messages.append)
        ui.set_step_info(['confirmed selection'], reference_lines('context', {}))
        self.assertEqual(ui.prompt('Choose VPC'), 'confirmed')
        self.assertIn('Official documentation for this step', messages)
        self.assertTrue(any(line.startswith('https://docs.automq.com/') for line in messages))
