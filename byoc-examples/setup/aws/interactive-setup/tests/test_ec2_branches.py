from http.client import IncompleteRead
from itertools import product
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from urllib.error import HTTPError
from unittest.mock import MagicMock, patch

from test_setup import fixture, grants_for, resources_for
from certificates import verify_server_chain
from core import AWS, SetupError, policies, request_body
from flows import AWSWizard
from home import prepare_public_dns, read_subscription, subscription_status
from model import listeners
from resources import sg_command, sg_rules, validate_sg
from setup import UI


class EC2CreateBranches(unittest.TestCase):
    def test_bucket_dns_and_security_matrix(self):
        security_modes = [
            (['plaintext'], ['anonymous'], ['PLAINTEXT']),
            (['plaintext'], ['sasl'], ['BROKER_SASL']),
            (['plaintext'], ['sasl', 'anonymous'], ['BROKER_SASL', 'PLAINTEXT']),
            (['tls'], ['sasl'], ['BROKER_SASL_SSL']),
            (['tls'], ['mtls'], ['BROKER_MTLS']),
            (['tls'], ['sasl', 'mtls'], ['BROKER_SASL_SSL', 'BROKER_MTLS']),
            (['plaintext', 'tls'], ['sasl'], ['BROKER_SASL', 'BROKER_SASL_SSL']),
            (['plaintext', 'tls'], ['sasl', 'anonymous'], ['BROKER_SASL', 'PLAINTEXT', 'BROKER_SASL_SSL']),
            (['plaintext', 'tls'], ['anonymous', 'mtls'], ['PLAINTEXT', 'BROKER_MTLS']),
            (['plaintext', 'tls'], ['sasl', 'mtls'],
             ['BROKER_SASL', 'BROKER_SASL_SSL', 'BROKER_MTLS']),
            (['plaintext', 'tls'], ['sasl', 'anonymous', 'mtls'],
             ['BROKER_SASL', 'PLAINTEXT', 'BROKER_SASL_SSL', 'BROKER_MTLS']),
        ]
        for bucket, dns, existing_sg, (transport, auth, names) in product(
                (None, 'user-data'), ('private', 'public'), (False, True), security_modes):
            with self.subTest(bucket=bucket, dns=dns, existing_sg=existing_sg, transport=transport, auth=auth):
                state = fixture()
                state.update(data_bucket=bucket, dns_mode=dns, transport=transport, auth=auth,
                             client_cidrs=['10.0.0.0/16', '172.16.1.0/24'])
                state['cluster_security_groups'] = [{'GroupId': 'sg-test'}] if existing_sg else []
                role = 'arn:aws:iam::999999999999:role/home-dns'
                state['public_dns'] = {'crossAccountRole': role}
                state['tls_material'] = {'certificateChain': 'test-leaf', 'privateKey': 'test-key',
                                         'certificateAuthority': 'test-ca'}
                body = request_body(state)
                spec, features = body['spec'], body['features']
                self.assertEqual(spec['dataBuckets'], [{'bucketName': bucket}] if bucket else [])
                self.assertEqual(spec.get('dnsZoneType'), 'PUBLIC' if dns == 'public' else None)
                self.assertEqual(spec.get('dnsZone'), 'ZTEST' if dns == 'private' else None)
                security = features['security']
                self.assertEqual('certificateChain' in security, dns == 'private' and 'tls' in transport)
                self.assertEqual('privateKey' in security, dns == 'private' and 'tls' in transport)
                self.assertEqual('certificateAuthority' in security,
                                 'tls' in transport and (dns == 'private' or 'mtls' in auth))
                if existing_sg:
                    self.assertEqual(spec['securityGroups'], ['sg-test'])
                    self.assertNotIn('inboundRules', features)
                else:
                    self.assertNotIn('securityGroups', spec)
                    self.assertEqual(features['inboundRules'], [
                        {'listenerName': name, 'cidrs': state['client_cidrs']} for name in names
                    ])
                cluster, console = policies(state)
                self.assertEqual(bool(grants_for(console, 'ec2:CreateSecurityGroup')), not existing_sg)
                ops_bucket = 'arn:aws:s3:::' + state['home']['opsBucket']['bucketName']
                data_bucket = 'arn:aws:s3:::' + (bucket or 'automq-data-*')
                self.assertEqual(resources_for(console, 's3:ListBucket'), {ops_bucket, data_bucket})
                self.assertEqual(resources_for(console, 's3:CreateBucket'),
                                 {ops_bucket} if bucket else {ops_bucket, data_bucket})
                zone = 'arn:aws:route53:::hostedzone/ZTEST'
                self.assertEqual(resources_for(console, 'route53:ChangeResourceRecordSets'),
                                 {zone} if dns == 'private' else set())
                self.assertEqual(resources_for(console, 'sts:AssumeRole'), {role} if dns == 'public' else set())
                expected_role = {role} if dns == 'public' else set()
                if dns == 'private' and 'tls' in transport:
                    expected_role = {state['cluster_role']['Arn']}
                self.assertEqual(resources_for(cluster, 'sts:AssumeRole'), expected_role)
                for action in ('route53:GetHostedZone', 'route53:ListResourceRecordSets', 'route53:ChangeResourceRecordSets'):
                    self.assertEqual(resources_for(cluster, action), {zone} if dns == 'private' or 'tls' in transport else set())

    def test_incomplete_tls_inputs_are_rejected_before_serializing(self):
        state = dict(fixture(), transport=['tls'], auth=['sasl'], dns_mode='private')
        with self.assertRaisesRegex(SetupError, 'server certificate'):
            request_body(state)
        state.update(auth=['mtls'], dns_mode='public')
        with self.assertRaisesRegex(SetupError, 'mutual TLS enabled without a client CA bundle'):
            request_body(state)

    def test_existing_sg_uses_selected_cidrs_and_does_not_override_them(self):
        state = dict(fixture(), client_cidrs=['10.0.0.0/16'], auth=['sasl'],
                     transport=['plaintext', 'tls'], dns_mode='private')
        state['vpc']['CidrBlock'] = '10.0.0.0/16'
        state['listeners'] = listeners(state['transport'], state['auth'])
        state['tls_material'] = {'certificateChain': 'test-leaf', 'privateKey': 'test-key'}
        state['cluster_security_groups'] = [{'GroupId': 'sg-test'}]
        rules = sg_rules(state)
        self.assertEqual(sum(port == 9102 for port, _, _ in rules), 1)
        self.assertTrue(all(source == '10.0.0.0/16' for _, source, _ in rules))
        self.assertEqual(request_body(state)['spec']['securityGroups'], ['sg-test'])
        self.assertNotIn('inboundRules', request_body(state)['features'])
        wrong = {'VpcId': state['vpc']['VpcId'], 'IpPermissions': [
            {'IpProtocol': '-1', 'IpRanges': [{'CidrIp': '192.0.2.0/24'}]}]}
        with self.assertRaisesRegex(SetupError, 'Missing inbound rules'):
            validate_sg(wrong, state['vpc']['VpcId'], rules)
        with tempfile.TemporaryDirectory() as temp:
            command = sg_command(Path(temp), state, 'cluster-sg', rules).read_text()
        self.assertEqual(command.count('--port 9102 --cidr 10.0.0.0/16'), 1)
        self.assertNotIn('0.0.0.0/0', command)

    def test_public_dns_preparation_skips_certificate_issuance(self):
        reply = {'hostedZoneId': '/hostedzone/ZTEST', 'crossAccountRole': 'arn:aws:iam::999999999999:role/home-dns',
                 'tlsCertificate': {'certificateChain': 'unused', 'privateKey': 'unused'}}
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = json.dumps(reply).encode()
        with patch('home.urllib.request.build_opener', return_value=opener):
            prepared = prepare_public_dns({'clientId': 'test-client', 'clientSecret': 'test-secret'})
        self.assertEqual(json.loads(opener.open.call_args.args[0].data), {'enableTls': False})
        self.assertEqual(prepared, {'hostedZoneId': 'ZTEST', 'crossAccountRole': reply['crossAccountRole']})

    def test_home_errors_distinguish_subscription_auth_from_unconfirmed_dns(self):
        home = {'clientId': 'demo', 'clientSecret': 'private-fixture-data'}
        opener = MagicMock()
        opener.open.side_effect = [
            HTTPError('https://console.example.com', 403, 'private-fixture-data', None, None),
            TimeoutError('private-fixture-data'),
        ]
        with patch('home.urllib.request.build_opener', return_value=opener):
            with self.assertRaisesRegex(SetupError, 'Replace installation command') as denied:
                read_subscription(home)
            with self.assertRaisesRegex(SetupError, 'DNS zone or role may already exist') as pending:
                prepare_public_dns(home)
        self.assertNotIn(home['clientSecret'], str(denied.exception))
        self.assertNotIn(home['clientSecret'], str(pending.exception))

    def test_partial_home_response_is_a_transport_error_not_a_missing_subscription(self):
        home = {'clientId': 'demo', 'clientSecret': 'private-fixture-data'}
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.side_effect = IncompleteRead(b'private-fixture-data')
        with patch('home.urllib.request.build_opener', return_value=opener):
            with self.assertRaisesRegex(SetupError, 'could not complete the subscription request') as read_error:
                read_subscription(home)
            with self.assertRaisesRegex(SetupError, 'DNS zone or role may already exist') as write_error:
                prepare_public_dns(home)
        for error in (read_error.exception, write_error.exception):
            self.assertNotIn('private-fixture-data', str(error))
        with self.assertRaisesRegex(SetupError, 'did not return a readable subscription record'):
            subscription_status([])

    def test_buckets_tagged_as_managed_are_rejected(self):
        reader = MagicMock(spec=AWS)
        reader.region = 'us-east-1'
        reader.read.side_effect = [
            {'LocationConstraint': None},
            {'TagSet': [{'Key': 'automqVendor', 'Value': 'automq'}]},
        ]
        ui = MagicMock()
        ui.choose.return_value = {'Name': 'old-managed-data'}
        with tempfile.TemporaryDirectory() as temp:
            wizard = AWSWizard(Path(temp) / 'out', ui=ui)
            wizard.state = fixture()
            wizard.aws = reader
            wizard.option = MagicMock(return_value='existing')
            with self.assertRaisesRegex(SetupError, 'old-managed-data is tagged as managed by AutoMQ Console'):
                wizard.data_bucket()

    def test_bucket_reuse_requires_same_region_and_safe_lifecycle(self):
        cases = [
            ('existing-data is in us-west-2. Kafka requires a data bucket in us-east-1', [{'LocationConstraint': 'us-west-2'}]),
            ('enabled lifecycle actions that can affect Kafka data: Expiration', [{'LocationConstraint': None}, {'TagSet': []},
                                  {'Rules': [{'Status': 'Enabled', 'Expiration': {'Days': 1}}]}]),
            ('AWS did not return a usable Rules list', [{'LocationConstraint': None}, {'TagSet': []}, {}]),
        ]
        for message, responses in cases:
            with self.subTest(message=message), tempfile.TemporaryDirectory() as temp:
                wizard = AWSWizard(Path(temp) / 'out', ui=MagicMock())
                wizard.state = dict(fixture(), data_bucket='previously-verified')
                wizard.option = MagicMock(return_value='existing')
                wizard.ui.choose.return_value = {'Name': 'existing-data'}
                wizard.aws = MagicMock(spec=AWS, region='us-east-1')
                wizard.aws.read.side_effect = responses
                with self.assertRaisesRegex(SetupError, message):
                    wizard.data_bucket()
                self.assertEqual(wizard.state['data_bucket'], 'previously-verified')

    def test_private_zone_reuse_requires_vpc_association(self):
        with tempfile.TemporaryDirectory() as temp:
            wizard = AWSWizard(Path(temp) / 'out', ui=MagicMock())
            wizard.state = dict(fixture(), dns_mode='private')
            wizard.ui.choose.side_effect = [('reuse', 'Reuse an existing private hosted zone'),
                                           {'HostedZoneId': 'ZOTHER'}]
            wizard.aws = MagicMock(spec=AWS, region='us-east-1')
            wizard.aws.read.return_value = {
                'HostedZone': {'Id': 'ZOTHER', 'Config': {'PrivateZone': True}},
                'VPCs': [{'VPCId': 'vpc-other', 'VPCRegion': 'us-east-1'}],
            }
            with self.assertRaisesRegex(SetupError, 'ZOTHER is not a private zone associated with VPC vpc-123'):
                wizard.dns()

    def test_zones_tagged_as_managed_are_rejected(self):
        reader = MagicMock(spec=AWS)
        reader.region = 'us-east-1'
        reader.read.side_effect = [
            {'HostedZone': {'Id': '/hostedzone/ZTEST', 'Config': {'PrivateZone': True}},
             'VPCs': [{'VPCId': 'vpc-123', 'VPCRegion': 'us-east-1'}]},
            {'ResourceTagSet': {'Tags': [{'Key': 'automqVendor', 'Value': 'automq'}]}},
        ]
        ui = MagicMock()
        ui.choose.side_effect = [('reuse', 'Reuse an existing private hosted zone'),
                                 {'HostedZoneId': '/hostedzone/ZTEST'}]
        with tempfile.TemporaryDirectory() as temp:
            wizard = AWSWizard(Path(temp) / 'out', ui=ui)
            wizard.state = dict(fixture(), dns_mode='private')
            wizard.aws = reader
            with self.assertRaisesRegex(SetupError, 'ZTEST is tagged as managed by AutoMQ'):
                wizard.dns()
        reader.read.assert_called_with('route53', 'list-tags-for-resource', '--resource-type', 'hostedzone',
                                       '--resource-id', 'ZTEST')

    def test_private_zone_mtls_verifies_ca_chain_and_expiry_with_openssl(self):
        def openssl(*args):
            subprocess.run(['openssl', *args], check=True, capture_output=True)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            root_ca, ca_key = root / 'ca.pem', root / 'ca.key'
            openssl('req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '60',
                    '-subj', '/CN=Lab CA', '-addext', 'basicConstraints=critical,CA:TRUE',
                    '-keyout', str(ca_key), '-out', str(root_ca))
            csr = root / 'server.csr'
            openssl('req', '-new', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=*.test.internal',
                    '-keyout', str(root / 'server.key'), '-out', str(csr))
            extension = root / 'server.conf'
            extension.write_text('subjectAltName=DNS:*.test.internal\nextendedKeyUsage=serverAuth\n')
            for days, filename in [(60, 'server.pem'), (1, 'expires.pem')]:
                openssl('x509', '-req', '-in', str(csr), '-CA', str(root_ca), '-CAkey', str(ca_key),
                        '-set_serial', str(days), '-days', str(days), '-extfile', str(extension), '-out', str(root / filename))
            verify_server_chain((root / 'server.pem').read_text(), root_ca.read_text(), 'test.internal.')
            answers = iter(['1', str(root / 'server.pem'), str(root / 'server.key'), str(root_ca)])
            wizard = AWSWizard(root / 'out', ui=UI(lambda _: next(answers), lambda _: None))
            wizard.state = dict(fixture(), dns_mode='private', deploy_type='IAAS', auth=['mtls'], transport=['tls'])
            wizard.state['zone']['Name'] = 'test.internal.'
            for step in ('certificate', 'private_key', 'client_ca'):
                self.assertTrue(wizard.node_enabled(step))
                getattr(wizard, step)()
            security = request_body(wizard.state)['features']['security']
            self.assertEqual(security['certificateAuthority'], root_ca.read_text())
            self.assertEqual(security['privateKey'], (root / 'server.key').read_text())
            with self.assertRaisesRegex(SetupError, '30 days'):
                verify_server_chain((root / 'expires.pem').read_text(), root_ca.read_text(), 'test.internal.')
