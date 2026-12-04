import json
import unittest
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

from deployment_preparation import PreparationError
import eks_endpoint_access as endpoint


class EndpointAccess(unittest.TestCase):
    def setUp(self):
        arn = 'arn:aws:eks:us-east-1:123456789012:cluster/team'
        self.plan = {'region': 'us-east-1', 'account': '123456789012',
                     'roles': [{'binding': {'cluster': {'name': 'team', 'arn': arn}}}]}
        self.cluster = {'arn': arn, 'status': 'ACTIVE', 'resourcesVpcConfig': {
            'endpointPublicAccess': True, 'endpointPrivateAccess': False,
            'publicAccessCidrs': ['1.2.3.4/32', '2001:4860:1234::/64']}}
        self.calls = []
        self.updates = ['InProgress', 'Successful']
        stack = ExitStack()
        self.addCleanup(stack.close)
        for name, options in [('verify_preparation_account', {}), ('aws', {'side_effect': self.aws}),
                              ('current_public_ipv4', {'return_value': endpoint.ipaddress.ip_address('8.8.4.4')})]:
            stack.enter_context(patch.object(endpoint, name, **options))
        stack.enter_context(patch.object(endpoint.time, 'sleep'))

    def aws(self, region, service, operation, *args, **kwargs):
        self.calls.append(operation)
        self.assertEqual((region, service), ('us-east-1', 'eks'))
        self.assertEqual(args[args.index('--name') + 1], 'team')
        if operation == 'describe-cluster':
            return {'cluster': self.cluster}
        if operation == 'update-cluster-config':
            self.request = json.loads(args[args.index('--resources-vpc-config') + 1])
            return {'update': {'id': 'update-1'}}
        self.assertEqual(operation, 'describe-update')
        status = self.updates.pop(0)
        if status == 'Successful':
            self.cluster['resourcesVpcConfig'].update(self.request)
        return {'update': {'id': 'update-1', 'status': status}}

    def preview(self):
        return endpoint.propose_endpoint_access(self.plan, 'team')

    def test_only_confirmed_address_is_added_and_verified_after_async_update(self):
        proposal = self.preview()
        self.assertEqual(proposal.cidr, '8.8.4.4/32')
        self.assertEqual(self.calls, ['describe-cluster'])
        progress = []
        endpoint.apply_endpoint_access(self.plan, proposal, progress.append)
        self.assertEqual(self.request, {'publicAccessCidrs': ['1.2.3.4/32', '2001:4860:1234::/64', '8.8.4.4/32']})
        self.assertEqual(self.calls, ['describe-cluster', 'describe-cluster', 'update-cluster-config',
                                     'describe-update', 'describe-update', 'describe-cluster'])
        self.assertEqual(progress, ['update-1', 'update-1'])
        endpoint.apply_endpoint_access(self.plan, proposal)
        self.assertEqual(self.calls.count('update-cluster-config'), 1)

    def test_revocation_removes_only_the_owned_address(self):
        proposal = self.preview()
        access = self.cluster['resourcesVpcConfig']
        access['publicAccessCidrs'].extend((proposal.cidr, '9.9.9.9/32'))

        def call(region, service, operation, *args, **kwargs):
            if service == 'sts':
                return {'Account': self.plan['account']}
            return self.aws(region, service, operation, *args, **kwargs)

        submitted = []
        endpoint.revoke_endpoint_access(self.plan, proposal, 'remove-token', call=call,
                                        on_submitted=submitted.append)
        self.assertEqual(submitted, ['update-1'])
        sources = access['publicAccessCidrs']
        self.assertCountEqual(sources, [*proposal.previous_cidrs, '9.9.9.9/32'])
        self.assertEqual(self.request, {'publicAccessCidrs': sources})

    def test_private_only_open_unknown_and_already_permitted_do_not_offer_change(self):
        config = self.cluster['resourcesVpcConfig']
        for public, cidrs in [(False, ['1.2.3.4/32']), (True, []), (True, ['invalid']),
                              (True, ['0.0.0.0/1', '128.0.0.0/1']), (True, ['8.8.0.0/16'])]:
            with self.subTest(public=public, cidrs=cidrs):
                config.update(endpointPublicAccess=public, publicAccessCidrs=cidrs)
                self.assertIsNone(self.preview())
        self.assertEqual(set(self.calls), {'describe-cluster'})

    def test_race_with_another_change_does_not_remove_or_override_it(self):
        proposal = self.preview()
        self.cluster['resourcesVpcConfig']['publicAccessCidrs'].append('9.9.9.9/32')
        with self.assertRaises(PreparationError) as failure:
            endpoint.apply_endpoint_access(self.plan, proposal)
        self.assertEqual(failure.exception.category, 'endpoint_changed')
        self.assertNotIn('update-cluster-config', self.calls)

    def test_egress_rotation_and_plan_mismatch_cannot_apply_the_preview(self):
        proposal = self.preview()
        with patch.object(endpoint, 'current_public_ipv4', return_value=endpoint.ipaddress.ip_address('8.8.8.8')):
            with self.assertRaises(PreparationError) as failure:
                endpoint.apply_endpoint_access(self.plan, proposal)
            self.assertEqual(failure.exception.category, 'endpoint_changed')
        self.cluster['arn'] += '-other'
        with self.assertRaises(PreparationError):
            endpoint.apply_endpoint_access(self.plan, proposal)
        self.assertNotIn('update-cluster-config', self.calls)

    def test_failed_or_unknown_update_never_repeats_the_write(self):
        for status, category in [('Failed', 'endpoint_failed'), ('Unknown', 'endpoint_unknown')]:
            with self.subTest(status=status):
                proposal = self.preview()
                self.calls.clear()
                self.updates = [status]
                with self.assertRaises(PreparationError) as failure:
                    endpoint.apply_endpoint_access(self.plan, proposal)
                self.assertEqual(failure.exception.category, category)
                self.assertEqual(self.calls.count('update-cluster-config'), 1)

    def test_async_timeout_returns_without_submitting_again(self):
        proposal = self.preview()
        with patch.object(endpoint.time, 'monotonic', side_effect=[0, 0, 601]):
            with self.assertRaises(PreparationError) as failure:
                endpoint.apply_endpoint_access(self.plan, proposal)
        self.assertEqual(failure.exception.category, 'endpoint_unknown')
        self.assertEqual(self.calls.count('update-cluster-config'), 1)

    def test_write_rejection_and_unknown_write_outcome_are_reported_separately(self):
        proposal = self.preview()
        for cause, expected in [('aws_access', 'aws_access'), ('aws_credentials', 'aws_credentials'),
                                ('aws_network', 'endpoint_unknown'), (None, 'endpoint_unknown')]:
            with self.subTest(cause=cause):
                reads = {'cluster': self.cluster}
                rejected = PreparationError('Write did not complete.', category=cause)
                with patch.object(endpoint, 'aws', side_effect=[reads, rejected]) as aws:
                    with self.assertRaises(PreparationError) as failure:
                        endpoint.apply_endpoint_access(self.plan, proposal)
                self.assertEqual(failure.exception.category, expected)
                self.assertEqual([call.args[2] for call in aws.call_args_list],
                                 ['describe-cluster', 'update-cluster-config'])
                if expected == 'endpoint_unknown':
                    self.assertIsNone(failure.exception.update_id)
                else:
                    self.assertIs(failure.exception, rejected)

    def test_failed_update_status_or_final_cluster_read_preserves_acknowledged_id(self):
        proposal = self.preview()
        cluster = {'cluster': self.cluster}
        accepted = {'update': {'id': 'update-1'}}
        successful = {'update': {'id': 'update-1', 'status': 'Successful'}}
        error = PreparationError('AWS denied the read.', category='aws_access')
        for responses in ([cluster, accepted, error], [cluster, accepted, successful, error]):
            with self.subTest(reads=len(responses)), patch.object(endpoint, 'aws', side_effect=responses) as aws:
                with self.assertRaises(endpoint.EndpointUpdateUnknown) as failure:
                    endpoint.apply_endpoint_access(self.plan, proposal)
                self.assertEqual(failure.exception.category, 'endpoint_unknown')
                self.assertEqual(failure.exception.update_id, 'update-1')
                self.assertIn('update-1', str(failure.exception))
                self.assertEqual([call.args[2] for call in aws.call_args_list].count('update-cluster-config'), 1)


class DirectIPv4(unittest.TestCase):
    def test_uses_a_direct_tls_connection_to_aws_and_accepts_only_public_ipv4(self):
        for value in (b'8.8.4.4\n', b'127.0.0.1', b'10.0.0.1', b'224.0.0.1', b'2606:4700:4700::1111',
                      b'8.8.4.4/24', b'8.8.4.4\n8.8.8.8'):
            with self.subTest(value=value):
                connection = MagicMock()
                response = connection.getresponse.return_value
                response.status = 200
                response.read.return_value = value
                with patch.object(endpoint, 'HTTPSConnection', return_value=connection) as factory:
                    if value == b'8.8.4.4\n':
                        self.assertEqual(str(endpoint.current_public_ipv4()), '8.8.4.4')
                    else:
                        with self.assertRaises(PreparationError):
                            endpoint.current_public_ipv4()
                factory.assert_called_once_with('checkip.amazonaws.com', timeout=6, source_address=('0.0.0.0', 0))
                connection.close.assert_called_once()
