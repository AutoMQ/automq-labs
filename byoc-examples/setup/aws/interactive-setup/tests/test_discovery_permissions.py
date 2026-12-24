import unittest
from unittest.mock import Mock

from core import AWS, AWSReadError
from discovery_permissions import CONSOLE_AMI_PARAMETER, discovery_policy, run_discovery_preflight


REGION = 'us-east-1'
ACCOUNT = '123456789012'
IDENTITY = {'Account': ACCOUNT, 'Arn': f'arn:aws:sts::{ACCOUNT}:assumed-role/setup/session'}


def statements_by_action(platform, console_mode, features=()):
    policy = discovery_policy(REGION, platform, console_mode, account=ACCOUNT, features=features)
    return {action: statement for statement in policy['Statement'] for action in statement['Action']}


class DiscoveryPolicyTests(unittest.TestCase):
    def test_policy_uses_separate_statements_for_regional_inventory_and_known_resource_types(self):
        actions = statements_by_action('K8S', 'new')
        for action in ('ec2:DescribeVpcs', 'ec2:DescribeSubnets', 'ec2:DescribeNatGateways', 'eks:ListClusters'):
            self.assertEqual(actions[action]['Resource'], '*')
            self.assertEqual(actions[action]['Condition'], {'StringEquals': {'aws:RequestedRegion': REGION}})
        self.assertEqual(actions['ec2:DescribeVpcAttribute']['Resource'],
                         f'arn:aws:ec2:{REGION}:{ACCOUNT}:vpc/*')
        self.assertEqual(actions['eks:DescribeCluster']['Resource'],
                         f'arn:aws:eks:{REGION}:{ACCOUNT}:cluster/*')
        self.assertEqual(actions['eks:DescribeNodegroup']['Resource'],
                         f'arn:aws:eks:{REGION}:{ACCOUNT}:nodegroup/*')
        self.assertEqual(actions['iam:ListRoles']['Resource'], '*')
        self.assertNotIn('Condition', actions['iam:ListRoles'])
        self.assertEqual(actions['iam:GetRole']['Resource'], f'arn:aws:iam::{ACCOUNT}:role/*')
        self.assertEqual(actions['iam:GetRole'], actions['iam:ListAttachedRolePolicies'])
        self.assertNotIn('sts:GetCallerIdentity', actions)
        self.assertNotIn('ec2:DescribeKeyPairs', actions)
        self.assertNotIn('iam:ListInstanceProfilesForRole', actions)
        self.assertEqual(actions['ec2:DescribeInstances']['Condition'],
                         {'StringEquals': {'aws:RequestedRegion': REGION}})
        self.assertNotIn('ec2:DescribeInstances', statements_by_action('K8S', 'existing'))

    def test_new_ec2_console_grants_access_to_only_the_public_ami_parameter(self):
        new = statements_by_action('IAAS', 'new')
        existing = statements_by_action('IAAS', 'existing')
        self.assertEqual(set(new) - set(existing), {'ec2:DescribeKeyPairs', 'ssm:GetParameter'})
        self.assertEqual(new['ssm:GetParameter']['Resource'],
                         f'arn:aws:ssm:{REGION}::parameter{CONSOLE_AMI_PARAMETER}')
        self.assertEqual(new['iam:GetRole'], new['iam:ListInstanceProfilesForRole'])
        self.assertFalse(any(action.startswith('eks:') for action in new))
        self.assertNotIn('ec2:DescribeNatGateways', new)

    def test_optional_read_actions_use_service_specific_scope(self):
        base = statements_by_action('K8S', 'new')
        optional = statements_by_action('K8S', 'new', ('metrics', 'buckets', 'dns', 'acm'))
        self.assertEqual(set(optional) - set(base), {
            's3:ListAllMyBuckets', 's3:GetBucketLocation', 's3:GetBucketTagging', 's3:GetLifecycleConfiguration',
            'aps:ListWorkspaces', 'aps:DescribeWorkspace', 'acm:DescribeCertificate',
        })
        self.assertEqual(optional['s3:GetBucketTagging']['Condition'], {'StringEquals': {'s3:ResourceAccount': ACCOUNT}})
        self.assertEqual(base['route53:ListHostedZonesByVPC']['Condition'],
                         {'ForAnyValue:StringLike': {'route53:VPCs': f'VPCId=vpc-*,VPCRegion={REGION}'}})
        self.assertIn('route53:GetHostedZone', base)
        self.assertFalse(any('*' in action or not action.split(':')[1].startswith(('List', 'Describe', 'Get'))
                             for action in optional))
        self.assertNotIn('acm:DescribeCertificate', statements_by_action('IAAS', 'new', ('acm',)))

    def test_policy_inputs_cannot_broaden_resource_scope(self):
        with self.assertRaises(ValueError):
            discovery_policy(REGION, 'K8S', 'new', account='*')
        with self.assertRaises(ValueError):
            discovery_policy('*', 'K8S', 'new', account=ACCOUNT)
        with self.assertRaises(ValueError):
            discovery_policy(REGION, 'FARGATE', 'new', account=ACCOUNT)


class DiscoveryPreflightTests(unittest.TestCase):
    def setUp(self):
        self.aws = Mock(spec=AWS)
        self.aws.region = REGION

    def test_empty_list_is_ready_and_checks_requiring_a_target_are_deferred(self):
        fields = {
            'describe-vpcs': 'Vpcs', 'describe-subnets': 'Subnets', 'describe-route-tables': 'RouteTables',
            'describe-vpc-endpoints': 'VpcEndpoints', 'describe-security-groups': 'SecurityGroups',
            'describe-availability-zones': 'AvailabilityZones', 'list-roles': 'Roles',
            'describe-nat-gateways': 'NatGateways', 'list-clusters': 'clusters', 'list-workspaces': 'workspaces',
        }

        def read(service, operation, *args):
            self.assertIn(operation, AWS.ALLOWED[service])
            return IDENTITY if service == 'sts' else {fields[operation]: []}

        self.aws.read.side_effect = read
        result = run_discovery_preflight(self.aws, ACCOUNT, 'K8S', 'new', features=('dns', 'metrics', 'acm'))
        checks = {check['action']: check for check in result['checks']}
        self.assertEqual(result['identity'], IDENTITY)
        self.assertEqual(result['failed_groups'], [])
        self.assertEqual(checks['eks:ListClusters']['status'], 'ready')
        self.assertEqual(checks['aps:ListWorkspaces']['status'], 'ready')
        self.assertEqual(checks['eks:DescribeCluster']['status'], 'deferred')
        self.assertEqual(checks['route53:ListHostedZonesByVPC']['status'], 'deferred')
        self.assertEqual(checks['acm:DescribeCertificate']['status'], 'deferred')
        self.assertNotIn('s3:ListAllMyBuckets', checks)
        self.assertEqual(self.aws.read.call_count, len(fields) + 1)

    def test_aws_denial_and_unexpected_response_identify_group_and_next_read_only_command(self):
        def read(service, operation, *args):
            if service == 'sts':
                return IDENTITY
            if operation in ('describe-vpcs', 'describe-subnets'):
                raise AWSReadError(service, operation, 'UnauthorizedOperation')
            if service == 'ssm':
                return {'Parameter': {'Value': 'ami-0123456789abcdef0'}}
            return {}

        self.aws.read.side_effect = read
        result = run_discovery_preflight(self.aws, ACCOUNT, 'IAAS', 'new')
        checks = {check['action']: check for check in result['checks']}
        self.assertEqual(checks['ec2:DescribeKeyPairs']['status'], 'deferred')
        self.assertNotIn('describe-key-pairs', [call.args[1] for call in self.aws.read.call_args_list])
        denied = checks['ec2:DescribeVpcs']
        self.assertEqual(denied['status'], 'failed')
        self.assertEqual(denied['code'], 'UnauthorizedOperation')
        self.assertIn('aws ec2 describe-vpcs --region us-east-1', denied['command'])
        self.assertIn('denied', denied['reason'])
        self.assertEqual(checks['iam:ListRoles']['code'], 'UnexpectedResponse')
        self.assertEqual(checks['ssm:GetParameter']['status'], 'ready')
        self.assertEqual(result['failed_groups'], ['network', 'iam', 'ec2'])

    def test_identity_failures_are_classified_by_evidence_not_cli_exit_code(self):
        for message, expected in (
            ('Error loading SSO Token: Token has expired', 'expired'),
            ('Could not connect to the endpoint URL: https://example.invalid', 'connection'),
            ('Unable to locate credentials.', 'credentials'),
            ('An error occurred (AccessDenied) when calling GetCallerIdentity', 'denied'),
            ('Unknown failure', 'other'),
        ):
            with self.subTest(expected=expected):
                runner = Mock(return_value=Mock(returncode=255, stderr=message + ' fixture-private-text'))
                result = run_discovery_preflight(AWS(REGION, runner), None, 'IAAS', 'new')
                runner.assert_called_once()
                self.assertEqual(result['checks'], [])
                self.assertNotIn('fixture-private-text', repr(result))
                self.assertEqual(result['identity_category'], expected)

    def test_wrong_account_or_unusable_identity_prevents_inventory_reads(self):
        other = '210987654321'
        for reply in (
            {'Account': other, 'Arn': f'arn:aws:iam::{other}:role/other'},
            {'Account': ACCOUNT, 'Arn': 'arn:invalid'},
            AWSReadError('sts', 'get-caller-identity', 'ExpiredToken'),
        ):
            with self.subTest(reply=reply):
                self.aws.reset_mock()
                self.aws.read.side_effect = (reply,)
                result = run_discovery_preflight(self.aws, ACCOUNT, 'K8S', 'new')
                self.assertTrue(result['identity_error'])
                self.assertEqual(result['checks'], [])
                self.aws.read.assert_called_once_with('sts', 'get-caller-identity')


if __name__ == '__main__':
    unittest.main()
