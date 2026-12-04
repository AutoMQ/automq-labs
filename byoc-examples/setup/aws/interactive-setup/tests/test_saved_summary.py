import json
import tempfile
import unittest
from pathlib import Path

from core import export
from final_deployment import finish_reviewed_deployment
from deployment_preparation import PLAN_FILE, RESULT_FILE, receipt_for
from i18n import use_language
from saved_summary import deployment_summary_lines
from setup import UI
from test_setup import fixture


class SavedSummaryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.state = fixture()
        self.state.update(configuration_mode='manual', console_mode='new', console_deploy='K8S',
                          deploy_type='K8S', eks={'name': 'demo'}, namespace='kafka', service_account='broker',
                          lb_subnets=[self.state['subnet']], subnets=[self.state['subnet']],
                          console_namespace='management', node_count=3, sizing_mode='quick',
                          console_eks_subnets=[self.state['subnet']], nodegroup={'nodegroupName': 'workers'},
                          schema=False, auth=['sasl'], transport=['plaintext'], console_password='PRIVATE-password',
                          metrics_auth='bearer', metrics={'enabled': True, 'authType': 'bearer', 'token': 'PRIVATE-token'},
                          instance_configs={'example': 'PRIVATE-client-config'})
        self.target = 'arn:aws:eks:us-east-1:123456789012:cluster/demo'
        self.state['console_eks'] = {'name': 'demo', 'arn': self.target}
        self.state["eks"] = self.state["console_eks"]
        self.state['home']['clientSecret'] = 'PRIVATE-client-secret'
        self.state['zone']['Name'] = 'private.example.'
        self.state['vpc']['CidrBlock'] = '10.0.0.0/16'
        export(self.directory, self.state)
        self.review = self.read('review.json')
        self.request = self.read('cluster-request.json')
        self.plan = {'region': self.review['region'], 'roles': []}

    def read(self, name):
        return json.loads((self.directory / name).read_text())

    def test_resume_from_export_restores_the_full_f2_in_both_languages(self):
        self.assertNotIn('PRIVATE-', json.dumps(self.review))
        prep = self.directory / 'deployment-preparation'
        prep.mkdir()
        (prep / PLAN_FILE).write_text(json.dumps(self.plan))
        (prep / RESULT_FILE).write_text(json.dumps(receipt_for(self.plan)))
        for lang in ('en', 'zh-CN'):
            with self.subTest(lang=lang), use_language(lang):
                answers = iter(['later'])
                ui = UI(lambda _: next(answers), lambda _: None)
                ui.set_step_info(['other deployment'], [])
                finish_reviewed_deployment(ui, self.directory, start_local=False)
                text = '\n'.join(ui.step_views['summary'])
                for value in ('env-test', '10.0.0.0/16', 'r6i.large', 'workers', 'private.example.', 'automq-ops-test',
                              'SASL', 'management', 'subnet-123'):
                    self.assertIn(value, text)
                for value in ('PRIVATE-', 'other deployment'):
                    self.assertNotIn(value, text)

    def test_old_identity_copy_uses_effective_roles_and_resource_names(self):
        self.review.pop('configurationSummary')
        self.review.update(consoleNamespace='console-revised', identityRecovery={'originalManualResources': ['VPC']})
        self.request['spec']['kubernetesNamespace'] = 'kafka-revised'
        self.request['spec']['kubernetesServiceAccount'] = 'broker-revised'
        self.plan['roles'] = [{'arn': self.review['consoleRole'], 'binding': {
            'method': 'pod', 'namespace': 'console-revised', 'serviceAccount': 'console-revised-sa'}}]
        text = '\n'.join(deployment_summary_lines(self.directory, self.review, self.request, self.plan))
        for value in ('r6i.large', 'subnet-123', 'kafka-revised', 'broker-revised', 'console-revised-sa', 'EKS Pod Identity'):
            self.assertIn(value, text)
        self.assertNotIn('private.example.', text)
        self.assertNotIn('PRIVATE-', text)
