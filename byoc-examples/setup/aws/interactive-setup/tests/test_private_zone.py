import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from core import AWS, RetryNode, SetupError, track_generated_files
from flows import AWSWizard
from progress import ReportingAWS
from setup import UI
from test_setup import fixture


class PrivateZoneRunner:
    def __init__(self, directory, failure):
        self.directory = directory
        self.failure = failure
        self.created = False
        self.writes = []
        self.caller_reference = None

    def __call__(self, command, **kwargs):
        op = command[2]
        if op in ('create-hosted-zone', 'change-tags-for-resource'):
            self.writes.append(op)
        responses = {
            'get-caller-identity': {'Account': '999999999999' if self.failure == 'account' else '123456789012'},
            'describe-vpcs': {'Vpcs': [{'VpcId': 'vpc-123', 'State': 'available'}]},
            'list-hosted-zones-by-vpc': {'HostedZoneSummaries': [
                {'HostedZoneId': 'ZOLD', 'Name': 'existing.internal.', 'Owner': {'OwningAccount': '123456789012'}},
            ] + ([{'HostedZoneId': 'ZNEW', 'Name': 'test-123.automq.internal.',
                    'Owner': {'OwningAccount': '123456789012'}}] if self.created else [])},
            'list-tags-for-resources': {'ResourceTagSets': [
                {'ResourceId': zone_id, 'Tags': []} for zone_id in command[command.index('--resource-ids') + 1:]
            ]} if '--resource-ids' in command else {},
            'list-tags-for-resource': {'ResourceTagSet': {'Tags': []}},
        }
        if op in responses:
            return subprocess.CompletedProcess(command, 0, json.dumps(responses[op]), '')
        if op == 'get-hosted-zone':
            zone_id = command[-1]
            vpcs = {
                'missing-association': [],
                'wrong-vpc': [{'VPCId': 'vpc-other', 'VPCRegion': 'us-east-1'}],
                'wrong-region': [{'VPCId': 'vpc-123', 'VPCRegion': 'us-west-2'}],
            }.get(self.failure, [{'VPCId': 'vpc-123', 'VPCRegion': 'us-east-1'}])
            response = {'HostedZone': {'Id': zone_id, 'Config': {'PrivateZone': True}, 'CallerReference': self.caller_reference},
                        'VPCs': vpcs}
            return subprocess.CompletedProcess(command, 0, json.dumps(response), '')
        if op == 'create-hosted-zone':
            if self.failure == 'create':
                return subprocess.CompletedProcess(command, 254, '', 'An error occurred (AccessDenied) when calling CreateHostedZone: test')
            self.created = True
            self.caller_reference = command[command.index('--caller-reference') + 1]
            if self.failure == 'duplicate':
                return subprocess.CompletedProcess(command, 254, '', 'An error occurred (HostedZoneAlreadyExists) when calling CreateHostedZone: test')
            return subprocess.CompletedProcess(command, 0, '{"HostedZone":{"Id":"/hostedzone/ZNEW"}}', '')
        if op == 'change-tags-for-resource':
            receipt, = (self.directory / 'private-zone-receipts').glob('*.json')
            assert json.loads(receipt.read_text())['hostedZoneId'] == 'ZNEW'
            assert command[command.index('--resource-id') + 1] == 'ZNEW'
            if self.failure == 'tag' and self.writes.count(op) == 1:
                return subprocess.CompletedProcess(command, 254, '', 'An error occurred (AccessDenied) when calling ChangeTagsForResource: test')
            return subprocess.CompletedProcess(command, 0, '', '')
        raise AssertionError(command)


class PrivateZonePreparationTests(unittest.TestCase):
    def test_reuse_rejects_a_zone_without_the_exact_vpc_and_region_association(self):
        for failure in ('missing-association', 'wrong-vpc', 'wrong-region'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp) / 'bundle'
                answers = iter(['reuse', '1'])
                wizard = AWSWizard(directory, UI(lambda _: next(answers), lambda _: None))
                wizard.state.update(fixture(), dns_mode='private')
                wizard.state.pop('zone', None)
                runner = PrivateZoneRunner(directory, failure)
                wizard.aws = AWS('us-east-1', runner)

                with self.assertRaisesRegex(SetupError, r'Hosted zone ZOLD .* VPC vpc-123 in us-east-1'):
                    wizard.dns()

                self.assertNotIn('zone', wizard.state)
                self.assertEqual(runner.writes, [])

    def test_create_requires_confirmation_then_verifies_the_new_zone(self):
        self.exercise('', ['create', '1', 'yes'], ['create-hosted-zone', 'change-tags-for-resource'], 'ZNEW')

    def test_cancel_returns_to_existing_zones_without_writes(self):
        self.exercise('', ['create', '1', 'b', 'reuse', '1'], [], 'ZOLD')

    def test_wrong_account_and_write_denial_offer_account_scoped_admin_script(self):
        for failure in ('account', 'create'):
            with self.subTest(failure=failure):
                confirm = ['yes'] if failure == 'create' else []
                writes = ['create-hosted-zone'] if failure == 'create' else []
                self.exercise(failure, ['create', '1', *confirm, 'b', 'reuse', '1'], writes, 'ZOLD')

    def test_failed_tagging_preserves_receipt_and_retries_only_tagging(self):
        self.exercise('tag', ['create', '1', 'yes', 'b', 'create', '1', 'yes'],
                      ['create-hosted-zone', 'change-tags-for-resource', 'change-tags-for-resource'], 'ZNEW')

    def test_conflicting_response_recovers_zone_by_the_same_caller_reference(self):
        self.exercise('duplicate', ['create', '1', 'yes'], ['create-hosted-zone', 'change-tags-for-resource'], 'ZNEW')

    def exercise(self, failure, inputs, expected_writes, selected):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / 'bundle'
            answers = iter(inputs)
            messages = []
            wizard = AWSWizard(directory, UI(lambda _: next(answers), messages.append))
            wizard.state.update(fixture(), dns_mode='private')
            runner = PrivateZoneRunner(directory, failure)
            wizard.aws = ReportingAWS(AWS('us-east-1', runner), wizard.ui.show)
            with track_generated_files() as tracked:
                for _ in range(len(inputs)):
                    try:
                        wizard.dns()
                        break
                    except RetryNode:
                        continue

            self.assertEqual(wizard.state['zone']['Id'], selected)
            self.assertEqual(runner.writes, expected_writes)
            output = '\n'.join(messages)
            self.assertLess(output.index('Have the wizard create a private hosted zone'), output.index('test-123.automq.internal'))
            if selected == 'ZNEW':
                receipt, = (directory / 'private-zone-receipts').glob('*.json')
                self.assertEqual(json.loads(receipt.read_text())['hostedZoneId'], 'ZNEW')
                self.assertNotIn(receipt, tracked)
            if failure in ('account', 'create', 'tag'):
                script = directory / 'prepare-private-zone.sh'
                policy = json.loads((directory / 'prepare-private-zone-policy.json').read_text())['Statement']
                subprocess.run(['bash', '-n', str(script)], check=True)
                self.assertIn('123456789012', script.read_text())
                if failure == 'tag':
                    self.assertIn('SETUP_ZONE_ID=ZNEW', script.read_text())
                    self.assertNotIn('create-hosted-zone', script.read_text())
                    self.assertEqual(policy, [{'Effect': 'Allow', 'Action': ['route53:ChangeTagsForResource'],
                                               'Resource': 'arn:aws:route53:::hostedzone/ZNEW'}])
                else:
                    self.assertIn('create-hosted-zone', script.read_text())
                    self.assertEqual(policy[0]['Condition'],
                                     {'ForAnyValue:StringEquals': {'route53:VPCs': 'VPCId=vpc-123,VPCRegion=us-east-1'}})
