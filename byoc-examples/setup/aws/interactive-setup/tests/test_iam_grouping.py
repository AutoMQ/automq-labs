"""Prove that service grouping and quota splitting preserve complete IAM grants."""

import json
import unittest
from unittest.mock import patch

from core import group_policy_by_service, policies, split_policy
from test_setup import fixture, resources_for


def values(value):
    return value if isinstance(value, list) else [value]


def grants(document):
    result = set()
    for statement in document['Statement']:
        condition = {
            operator: {key: sorted(values(value)) for key, value in operands.items()}
            for operator, operands in statement.get('Condition', {}).items()
        }
        for action in values(statement['Action']):
            for resource in values(statement['Resource']):
                result.add((statement['Effect'], action, resource, json.dumps(condition, sort_keys=True)))
    return result


class PolicyGroupingTests(unittest.TestCase):
    def test_only_merge_actions_with_matching_authorization_scope(self):
        scope = {'Effect': 'Allow', 'Resource': ['arn:a', 'arn:b'],
                 'Condition': {'StringEquals': {'aws:ResourceTag/team': ['data', 'ops']}}}
        other_scope = {'StringEqualsIfExists': {'aws:ResourceTag/team': 'data'}}
        original = {'Version': '2012-10-17', 'Statement': [
            {**scope, 'Sid': 'A', 'Action': ['ec2:DescribeTags', 'iam:GetRole']},
            {**scope, 'Sid': 'B', 'Resource': ['arn:b', 'arn:a'], 'Action': 'iam:ListRolePolicies',
             'Condition': {'StringEquals': {'aws:ResourceTag/team': ['ops', 'data']}}},
            {**scope, 'Sid': 'C', 'Resource': '*', 'Action': 'iam:ListRoles'},
            {**scope, 'Sid': 'D', 'Effect': 'Deny', 'Action': 'iam:GetRole'},
            {**scope, 'Sid': 'E', 'Condition': other_scope, 'Action': 'iam:TagRole'},
        ]}
        grouped = group_policy_by_service(original)
        self.assertEqual(grants(original), grants(grouped))
        self.assertEqual(group_policy_by_service(grouped), grouped)
        self.assertEqual(grouped, group_policy_by_service({**original, 'Statement': original['Statement'][::-1]}))
        self.assertIn(['iam:GetRole', 'iam:ListRolePolicies'], [s['Action'] for s in grouped['Statement']])

    def test_grouped_eks_console_fits_one_policy_and_larger_plans_split(self):
        state = fixture()
        state.update(deploy_type='K8S', eks={'name': 'example-eks', 'arn': 'arn:aws:eks:us-east-1:123456789012:cluster/example-eks'},
                     filesystem={'fileSystemType': 'EFS_PROVISIONED'})
        for name in ('EKS', 'EC2'):
            if name == 'EC2':
                state.update(deploy_type='IAAS', filesystem={'fileSystemType': 'FSX_ONTAP'})
                del state['eks']
            with self.subTest(name=name), patch('core.group_policy_by_service', wraps=group_policy_by_service) as grouping:
                result = policies(state)
                originals = [call.args[0] for call in grouping.call_args_list]
                self.assertEqual(len(originals), len(result))
                for original, grouped in zip(originals, result):
                    self.assertEqual(grants(original), grants(grouped))
                    services = []
                    for statement in grouped['Statement']:
                        prefixes = {action.split(':', 1)[0] for action in values(statement['Action'])}
                        self.assertEqual(len(prefixes), 1)
                        services.append(prefixes.pop())
                    self.assertEqual(services, sorted(services))
                    parts = split_policy(grouped)
                    self.assertEqual(grants(original), set.union(*(grants(part) for part in parts)))
                    for part in parts:
                        self.assertLessEqual(len(json.dumps(part, separators=(',', ':'))), 6144)
                if name == 'EKS':
                    self.assertGreater(len(json.dumps(originals[1], separators=(',', ':'))), 6144)
                    self.assertEqual(len(split_policy(result[1])), 1)
                else:
                    self.assertGreater(len(split_policy(result[1])), 1)

    def test_identical_actions_on_different_resources_merge_without_cross_grants(self):
        source = {'Version': '2012-10-17', 'Statement': [
            {'Effect': 'Allow', 'Resource': r, 'Action': a} for r, a in (
                ('bucket-a', ['s3:GetObject', 's3:PutObject']), ('bucket-b', ['s3:GetObject', 's3:PutObject']),
                ('bucket-c', 's3:GetObject'))
        ]}
        grouped = group_policy_by_service(source)
        self.assertEqual(grants(grouped), grants(source))
        self.assertEqual(len(grouped['Statement']), 2)
        self.assertEqual(resources_for(grouped, 's3:PutObject'), {'bucket-a', 'bucket-b'})
        self.assertEqual(group_policy_by_service(grouped), grouped)

    def test_ec2_security_groups_follow_broker_and_wal_choices_independently(self):
        for broker_managed in (True, False):
            for fs_mode in ('off', 'existing', 'managed'):
                with self.subTest(broker_managed=broker_managed, fs_mode=fs_mode):
                    state = fixture()
                    state['cluster_security_groups'] = [] if broker_managed else [{'GroupId': 'sg-existing'}]
                    if fs_mode != 'off':
                        state['filesystem'] = {'fileSystemType': 'EFS_PROVISIONED',
                                               'securityGroups': ['sg-filesystem'] if fs_mode == 'existing' else []}
                    _, console = policies(state)
                    prefix = 'arn:aws:ec2:us-east-1:123456789012:security-group/'
                    managed = broker_managed or fs_mode == 'managed'
                    launch = resources_for(console, 'ec2:RunInstances')
                    self.assertEqual(prefix + '*' in launch, broker_managed)
                    self.assertEqual(prefix + 'sg-existing' in launch, not broker_managed)
                    self.assertNotIn(prefix + 'sg-filesystem', launch)
                    for action in ('ec2:CreateTags', 'ec2:DeleteTags', 'ec2:DeleteSecurityGroup'):
                        self.assertEqual(prefix + '*' in resources_for(console, action), managed)
                    allowed_create = [s['Condition']['StringEquals']['ec2:CreateAction']
                                      for s in console['Statement']
                                      if 'ec2:CreateAction' in s.get('Condition', {}).get('StringEquals', {})]
                    self.assertEqual(any('CreateSecurityGroup' in values(v) for v in allowed_create), managed)
                    self.assertEqual(bool(resources_for(console, 'elasticfilesystem:CreateFileSystem')), fs_mode != 'off')

    def test_large_group_can_split_inside_one_service_without_changing_conditions(self):
        original = {'Version': '2012-10-17', 'Statement': [
            {'Effect': 'Allow', 'Action': ['iam:GetRole', 'iam:ListRolePolicies'],
             'Resource': [f'arn:aws:iam::123456789012:role/example-{i}' for i in range(20)],
             'Condition': {'StringEquals': {'aws:ResourceTag/team': 'data'}}},
        ]}
        parts = split_policy(group_policy_by_service(original), limit=380)
        self.assertGreater(len(parts), 1)
        self.assertEqual(grants(original), set.union(*(grants(part) for part in parts)))
        for part in parts:
            self.assertLessEqual(len(json.dumps(part, separators=(',', ':'))), 380)
