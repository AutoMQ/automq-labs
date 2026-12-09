import argparse
from contextlib import contextmanager, redirect_stdout
from hashlib import sha256
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cleanup import (CMP, CMPRequestError, CleanupError, EC2Console, EKSConsole, cleanup, is_reviewed_public_http_console,
                     require_no_other_clusters, run_cleanup)
from cleanup_owned_resources import OwnedResources
from final_deployment import deployment_lock


INSTANCE = 'i-0123456789abcdef0'
VOLUME = 'vol-0123456789abcdef0'
CLUSTER = 'kf-test-cluster'
NAME = 'cleanup-test'
ACCOUNT = '123456789012'
VPC = 'vpc-test'
ENVIRONMENT = 'env-test'


def tags(purpose):
    return [{'Key': key, 'Value': value} for key, value in {
        'automq-origin': 'setup-command', 'automq-deployment': NAME, 'automq-purpose': purpose,
    }.items()]


class FakeDeployment:
    def __init__(self):
        self.events = []
        self.cluster_state = 'Running'
        self.console_state = 'running'
        self.volume_exists = True
        self.other_clusters = False
        self.delete_error = None
        self.owner_tags = tags('console')

    def request(self, method, path, missing_ok=False, timeout=30):
        self.events.append((method, path))
        if path == '/api/v1/system/metadata':
            return {'provider': 'aws', 'environmentId': ENVIRONMENT, 'scope': ACCOUNT, 'region': 'us-east-1',
                    'vpc': VPC, 'instanceId': INSTANCE}
        if path == '/api/v1/instances':
            rows = [{'instanceId': CLUSTER}] if self.cluster_state else []
            if self.other_clusters:
                rows.append({'instanceId': 'kf-neighbor'})
            return {'total': len(rows), 'list': rows}
        if method == 'DELETE':
            if self.delete_error:
                raise self.delete_error
            self.cluster_state = None
            return {}
        if self.cluster_state is None:
            return None
        return {'name': NAME, 'instanceId': CLUSTER, 'state': self.cluster_state}

    def call(self, service, action, *args, **kwargs):
        self.events.append((service, action))
        if action == 'get-caller-identity':
            return {'Account': ACCOUNT}
        if action == 'describe-instances':
            return {'Reservations': [{'Instances': [{'InstanceId': INSTANCE, 'VpcId': VPC, 'Tags': self.owner_tags,
                'State': {'Name': self.console_state},
                'BlockDeviceMappings': [{'DeviceName': '/dev/sdf', 'Ebs': {'VolumeId': VOLUME}}]}]}]}
        if action == 'describe-volumes':
            if not self.volume_exists:
                return None
            attached = self.console_state != 'terminated'
            return {'Volumes': [{'Tags': tags('console-volume'), 'State': 'in-use' if attached else 'available',
                                 'Attachments': [{'InstanceId': INSTANCE}] if attached else []}]}
        if action == 'terminate-instances':
            assert args == ('--instance-ids', INSTANCE)
            self.console_state = 'terminated'
        elif action == 'delete-volume':
            assert args == ('--volume-id', VOLUME)
            assert self.console_state == 'terminated'
            self.volume_exists = False
        else:
            raise AssertionError(action)


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bundle = Path(self.tmp.name)
        self.receipt = self.bundle / 'signed-create'
        self.receipt.mkdir()
        for path, data in {
            self.bundle / 'review.json': {'name': NAME, 'environmentId': ENVIRONMENT, 'account': ACCOUNT, 'region': 'us-east-1',
                                          'vpc': VPC, 'consoleMode': 'new', 'consoleDeploy': 'IAAS'},
            self.bundle / 'cluster-request.json': {'name': NAME},
            self.receipt / 'request.json': {'name': NAME},
            self.receipt / 'create-response.json': {'name': NAME, 'instanceId': CLUSTER},
            self.receipt / 'create-target.json': {'consoleUrl': 'http://127.0.0.1:8080'},
            self.bundle / 'console-launch.json': {'InstanceId': INSTANCE, 'DataVolumeId': VOLUME},
            self.bundle / 'cmp-credentials.json': {'accessKey': 'TestAccess', 'secretKey': 'TestSecret'},
        }.items():
            path.write_text(json.dumps(data))
        self.args = argparse.Namespace(bundle=self.bundle, receipt=None, console_url=None, console_launch=None,
                                       cluster_only=False, apply=False, timeout=5)
        self.deployment = FakeDeployment()
        self.checkpoint = self.bundle / 'cleanup-progress.json'

    def run_cleanup(self):
        with patch('cleanup.AWS', return_value=self.deployment), patch('cleanup.CMP', return_value=self.deployment):
            with redirect_stdout(io.StringIO()) as output:
                cleanup(self.args)
            return output.getvalue()

    def test_default_preview_only_reads(self):
        output = self.run_cleanup()
        self.assertIn(CLUSTER, output)
        self.assertIn(INSTANCE, output)
        self.assertIn(VOLUME, output)
        self.assertIn('Preview only', output)
        self.assertFalse(self.checkpoint.exists())
        self.assertNotIn(('DELETE', '/api/v1/instances/' + CLUSTER), self.deployment.events)
        self.assertNotIn(('ec2', 'terminate-instances'), self.deployment.events)

    def test_apply_uses_the_deployment_lock_and_preview_remains_read_only(self):
        with deployment_lock(self.bundle), patch('cleanup.cleanup') as execute:
            self.args.apply = True
            with self.assertRaisesRegex(CleanupError, 'already running'):
                run_cleanup(self.args)
            execute.assert_not_called()
            self.args.apply = False
            run_cleanup(self.args)
            execute.assert_called_once_with(self.args)

    def test_proxy_bypass_matches_only_the_reviewed_public_http_console(self):
        review = json.loads((self.bundle / 'review.json').read_text())
        review['consoleAccess'] = {'mode': 'public-http'}
        launch = self.bundle / 'console-launch.json'
        launch.write_text(json.dumps({'PublicIp': '203.0.113.1'}))
        self.assertFalse(is_reviewed_public_http_console(self.bundle, review, 'http://203.0.113.1:8080'))
        launch.write_text(json.dumps({'PublicIp': '8.8.8.8'}))
        self.assertTrue(is_reviewed_public_http_console(self.bundle, review, 'http://8.8.8.8:8080'))
        self.assertFalse(is_reviewed_public_http_console(self.bundle, review, 'http://8.8.4.4:8080'))
        self.assertFalse(is_reviewed_public_http_console(self.bundle, review, 'https://8.8.8.8:8080'))
        self.assertFalse(is_reviewed_public_http_console(self.bundle, {**review, 'consoleMode': 'existing'}, 'http://8.8.8.8:8080'))

        with patch('cleanup.urllib.request.getproxies', return_value={'http': 'http://proxy.example.net:3128'}):
            proxied = CMP('http://8.8.8.8:8080', ('test', 'test'))
            direct = CMP('http://8.8.8.8:8080', ('test', 'test'), direct=True)
        self.assertTrue(any(isinstance(handler, urllib.request.ProxyHandler) and handler.proxies
                            for handler in proxied.client.handlers))
        self.assertFalse(any(isinstance(handler, urllib.request.ProxyHandler) and handler.proxies
                             for handler in direct.client.handlers))

    def test_uninstall_from_organized_root_keeps_the_deployment_records(self):
        from deployment_layout import create_bundle, section_directory

        root = self.bundle / 'organized deployment'
        records = create_bundle(root)
        (root / 'README.md').write_text('Deployment instructions')
        for area, names in (
                ('records', ('review.json', 'signed-create')),
                ('console', ('console-launch.json',)),
                ('cluster', ('cluster-request.json',)),
                ('credentials', ('cmp-credentials.json',))):
            for name in names:
                (self.bundle / name).rename(section_directory(records, area) / name)
        self.args.bundle = root
        self.assertIn('Preview only', self.run_cleanup())
        self.args.apply = True
        self.assertIn('Cleanup complete', self.run_cleanup())
        self.assertTrue((records / 'cleanup-progress.json').is_file())
        self.assertTrue((records / 'signed-create/create-response.json').is_file())
        self.assertTrue((root / 'README.md').is_file())

    def test_extra_cleanup_previews_checks_usage_and_runs_after_console(self):
        from deployment_preparation import receipt_for

        review_path = self.bundle / 'review.json'
        review = json.loads(review_path.read_text())
        review['configurationSummary'] = {'consoleSecurityGroupPlan': 'console-group',
                                           'consoleKeyPairGenerated': True, 'consoleKeyPair': 'console-key'}
        review_path.write_text(json.dumps(review))
        prep = self.bundle / 'deployment-preparation'
        prep.mkdir()
        plan = {'account': ACCOUNT, 'region': 'us-east-1', 'roles': []}
        (prep / 'preparation-plan.json').write_text(json.dumps(plan))
        (prep / 'preparation-result.json').write_text(json.dumps(receipt_for(plan)))
        (self.bundle / '.console-ssh-key').touch()
        key_used_elsewhere = False

        original_call = self.deployment.call

        def aws(service, action, *args, **kwargs):
            console_running = self.deployment.console_state != 'terminated'
            if action == 'describe-security-groups':
                return {'SecurityGroups': [{'GroupId': 'sg-aaaa', 'GroupName': 'console-group', 'OwnerId': ACCOUNT,
                                            'VpcId': VPC, 'Tags': tags('console-sg')}]}
            if action == 'describe-network-interfaces':
                return {'NetworkInterfaces': [{'Attachment': {'InstanceId': INSTANCE}}] if console_running else []}
            if action == 'describe-key-pairs':
                return {'KeyPairs': [{'KeyPairId': 'key-aaaa', 'KeyName': 'console-key', 'PublicKey': 'ssh-ed25519 test'}]}
            if action == 'describe-instances' and args[0] == '--filters':
                names = ([INSTANCE] if console_running else []) + (['i-other'] if key_used_elsewhere else [])
                return {'Reservations': [{'Instances': [{'InstanceId': name} for name in names]}]}
            if action in ('delete-security-group', 'delete-key-pair'):
                self.assertFalse(console_running)
                self.assertIsNone(self.deployment.cluster_state)
                self.assertFalse(self.deployment.volume_exists)
                self.deployment.events.append((service, action))
                return None
            return original_call(service, action, *args, **kwargs)

        self.deployment.call = aws
        output = []
        with patch('cleanup.AWS', return_value=self.deployment), patch('cleanup.CMP', return_value=self.deployment), \
                patch('cleanup_owned_resources.subprocess.run', return_value=Mock(returncode=0, stdout='ssh-ed25519 test')):
            cleanup(self.args, emit=output.append, prepare_owned=OwnedResources)
            self.assertIn('Check and remove Console SSH key pair console-key after Kafka and Console are gone.', output)
            self.assertNotIn(('ec2', 'delete-security-group'), self.deployment.events)
            self.assertNotIn(('ec2', 'delete-key-pair'), self.deployment.events)

            self.args.apply = True

            def confirm(*_):
                nonlocal key_used_elsewhere
                key_used_elsewhere = True
                return True

            self.assertFalse(cleanup(self.args, emit=output.append, prepare_owned=OwnedResources, confirm=confirm))
        self.assertIn(('ec2', 'delete-security-group'), self.deployment.events)
        self.assertNotIn(('ec2', 'delete-key-pair'), self.deployment.events)
        self.assertIn('The SSH key pair is still recorded on a live EC2 instance.', '\n'.join(output))

    def test_dedicated_ec2_iam_cleanup_refuses_an_active_profile(self):
        review = json.loads((self.bundle / 'review.json').read_text())
        console = EC2Console.__new__(EC2Console)
        console.aws = Mock()
        name = f'automq-setup-{NAME}-cluster-role'
        role_arn = f'arn:aws:iam::{ACCOUNT}:role/{name}'
        profile_arn = f'arn:aws:iam::{ACCOUNT}:instance-profile/{name}'
        trust = {'Statement': [{'Effect': 'Allow', 'Principal': {'Service': 'ec2.amazonaws.com'},
                                'Action': 'sts:AssumeRole'}]}
        responses = {'get-caller-identity': {'Account': ACCOUNT},
                     'get-role': {'Role': {'Arn': role_arn, 'RoleId': 'role-id', 'Tags': tags('cluster-role'),
                                          'AssumeRolePolicyDocument': trust}},
                     'get-instance-profile': {'InstanceProfile': {
                         'Arn': profile_arn, 'InstanceProfileId': 'profile-id', 'Tags': tags('cluster-role'),
                         'Roles': [{'Arn': role_arn}]}},
                     'list-instance-profiles-for-role': {'InstanceProfiles': [{'Arn': profile_arn}]},
                     'list-attached-role-policies': {'AttachedPolicies': []},
                     'list-role-policies': {'PolicyNames': []},
                     'describe-regions': {'Regions': [{'RegionName': 'us-east-1'}, {'RegionName': 'us-west-2'}]}}
        console.aws.call.side_effect = lambda service, action, *args, **kwargs: responses.get(action)
        owned = OwnedResources(self.bundle, review, console, lambda _: None)
        item = ('cluster-role', {'name': name, 'arn': role_arn, 'trust': trust, 'policies': [],
                                'instanceProfile': {'name': name, 'arn': profile_arn}})
        approved = owned.iam_role(item)
        with patch('cleanup_owned_resources.instance_ids', return_value={'i-other'}):
            with self.assertRaisesRegex(CleanupError, 'still attached to a live EC2 instance'):
                owned.iam_role(item, approved=approved)
        self.assertFalse(any('-from-instance-profile' in call.args[1] or call.args[1].startswith('delete')
                             for call in console.aws.call.call_args_list))
        with patch('cleanup_owned_resources.instance_ids', return_value=set()) as associations:
            owned.iam_role(item, approved=approved)
        self.assertEqual(associations.call_count, 2)
        self.assertEqual([call.args[1] for call in console.aws.call.call_args_list[-3:]],
                         ['remove-role-from-instance-profile', 'delete-instance-profile', 'delete-role'])

    def test_ec2_cleanup_reads_and_verifies_reviewed_iam_policy_files(self):
        from deployment_preparation import PLAN_VERSION, PreparationError, receipt_for

        purpose = 'cluster-role'
        name = f'automq-setup-{NAME}-{purpose}'
        role_arn = f'arn:aws:iam::{ACCOUNT}:role/{name}'
        policy_arn = f'arn:aws:iam::{ACCOUNT}:policy/{name}'
        review = json.loads((self.bundle / 'review.json').read_text())
        review['clusterRole'] = role_arn
        prep = self.bundle / 'deployment-preparation'
        prep.mkdir()
        trust = {'Statement': [{'Effect': 'Allow', 'Principal': {'Service': 'ec2.amazonaws.com'},
                                'Action': 'sts:AssumeRole'}]}
        policy = {'Statement': [{'Effect': 'Allow', 'Action': 's3:ListBucket', 'Resource': 'arn:aws:s3:::example'}]}

        def save_reference(filename, data):
            raw = json.dumps(data).encode()
            (prep / filename).write_bytes(raw)
            return {'file': filename, 'sha256': sha256(raw).hexdigest()}

        plan = {'version': PLAN_VERSION, 'account': ACCOUNT, 'region': review['region'], 'accessCluster': None, 'roles': [{
            'name': name, 'arn': role_arn, 'create': True, 'trust': save_reference('trust.json', trust),
            'instanceProfile': {'name': name, 'arn': f'arn:aws:iam::{ACCOUNT}:instance-profile/{name}'},
            'policies': [{'arn': policy_arn, 'document': save_reference('policy.json', policy)}],
        }]}
        (prep / 'preparation-plan.json').write_text(json.dumps(plan))
        (prep / 'preparation-result.json').write_text(json.dumps(receipt_for(plan)))
        managed_policy = {'Arn': policy_arn, 'PolicyId': 'policy-id', 'AttachmentCount': 0,
                          'PermissionsBoundaryUsageCount': 0}
        version = {'PolicyVersion': {'Document': policy}}
        responses = {'get-caller-identity': {'Account': ACCOUNT}, 'get-policy': {'Policy': managed_policy},
                     'list-policy-tags': {'Tags': tags(purpose)}, 'list-policy-versions': {'Versions': [{'VersionId': 'v1'}]},
                     'get-policy-version': version}
        console = EC2Console.__new__(EC2Console)
        console.aws = Mock()
        console.aws.call.side_effect = lambda service, action, *args, **kwargs: responses[action]
        owned = OwnedResources(self.bundle, review, console, lambda _: None)
        [(actual_purpose, role)] = owned.role_plans()
        self.assertEqual(actual_purpose, purpose)
        self.assertEqual(role['trust'], trust)
        self.assertEqual(owned.owned_policies(role, purpose, set()), [managed_policy])
        version['PolicyVersion']['Document'] = {}
        with self.assertRaisesRegex(CleanupError, 'differs from the reviewed policy document'):
            owned.owned_policies(role, purpose, set())
        (prep / 'policy.json').write_text('{}')
        with self.assertRaisesRegex(PreparationError, 'differs from the preparation plan'):
            owned.role_plans()

    def test_eks_console_disk_requires_same_volume_and_a_released_claim(self):
        review = json.loads((self.bundle / 'review.json').read_text())
        namespace, cluster = 'console-test', 'test-eks'
        uid = '01234567-89ab-cdef-0123-456789abcdef'
        console = EKSConsole(f'arn:aws:eks:us-east-1:{ACCOUNT}:cluster/{cluster}', uid, namespace=namespace)
        pv_name = 'pvc-' + uid
        pv = {'metadata': {'name': pv_name, 'uid': uid}, 'status': {'phase': 'Released'}, 'spec': {
            'claimRef': {'name': 'automq-console', 'namespace': namespace, 'uid': uid},
            'persistentVolumeReclaimPolicy': 'Retain', 'storageClassName': f'automq-setup-{NAME}-console-gp3',
            'csi': {'driver': 'ebs.csi.aws.com', 'volumeHandle': VOLUME},
        }}
        disk_tags = tags('console-data') + [{'Key': key, 'Value': value} for key, value in {
            'CSIVolumeName': pv_name, 'kubernetes.io/created-for/pvc/name': 'automq-console',
            'kubernetes.io/created-for/pvc/namespace': namespace, f'kubernetes.io/cluster/{cluster}': 'owned',
        }.items()]
        disk = {'VolumeId': VOLUME, 'Tags': disk_tags, 'State': 'available', 'Attachments': []}
        events = []

        def aws(service, action, *args, **kwargs):
            if action == 'get-caller-identity':
                return {'Account': ACCOUNT}
            if action == 'describe-volumes':
                return {'Volumes': [disk]}
            events.append(action)

        with patch('cleanup_owned_resources.AWS') as client:
            client.return_value.call.side_effect = aws
            owned = OwnedResources(self.bundle, review, console, lambda _: None)
        with patch.object(owned, 'kube_get', return_value=None), \
                patch.object(owned, 'kube', return_value={'items': [pv]}), \
                patch.object(owned, 'kube_delete', side_effect=lambda *_: events.append('delete-pv')) as delete:
            approved = owned.console_disk(None)
            self.assertEqual(approved, (pv_name, uid, VOLUME))
            self.assertFalse(events)
            pv['status']['phase'] = 'Bound'
            with self.assertRaisesRegex(CleanupError, 'still bound'):
                owned.console_disk(None, approved=approved)
            pv['status']['phase'] = 'Released'
            disk['Attachments'] = [{'InstanceId': INSTANCE}]
            with self.assertRaisesRegex(CleanupError, 'still attached'):
                owned.console_disk(None, approved=approved)
            self.assertFalse(events)
            disk['Attachments'] = []
            owned.console_disk(None, approved=approved)
            self.assertEqual(events, ['delete-volume', 'wait', 'delete-pv'])
            delete.assert_called_once_with('/api/v1/persistentvolumes/' + pv_name, uid)

    def test_eks_role_is_removed_after_its_pod_identity_and_access_entry(self):
        review = json.loads((self.bundle / 'review.json').read_text())
        cluster, namespace, name = 'test-eks', 'console-test', f'automq-setup-{NAME}-console-role'
        context = f'arn:aws:eks:us-east-1:{ACCOUNT}:cluster/{cluster}'
        console = EKSConsole(context, '01234567-89ab-cdef-0123-456789abcdef', namespace=namespace)
        arn = f'arn:aws:iam::{ACCOUNT}:role/{name}'
        role = {'name': name, 'arn': arn, 'trust': {}, 'policies': [],
                'binding': {'cluster': {'name': cluster, 'arn': context}, 'namespace': namespace,
                            'serviceAccount': 'automq-console', 'method': 'pod'},
                'access': {'policyArn': 'test-policy'}}
        association = {'associationId': 'a-1', 'namespace': namespace, 'serviceAccount': 'automq-console',
                       'clusterName': cluster, 'roleArn': arn}
        entry = {'clusterName': cluster, 'principalArn': arn, 'accessEntryArn': 'access-entry', 'type': 'STANDARD'}
        events = []

        def aws(service, action, *args, **kwargs):
            if action.startswith('delete-'):
                events.append(action)
                return None
            return {
                'get-caller-identity': {'Account': ACCOUNT},
                'get-role': {'Role': {'Arn': arn, 'RoleId': 'role-id', 'Tags': tags('console-role'),
                                      'AssumeRolePolicyDocument': {}}},
                'list-instance-profiles-for-role': {'InstanceProfiles': []},
                'list-attached-role-policies': {'AttachedPolicies': []},
                'list-role-policies': {'PolicyNames': []},
                'list-pod-identity-associations': {'associations': [] if 'delete-pod-identity-association' in events else [association]},
                'describe-pod-identity-association': {'association': association},
                'describe-access-entry': None if 'delete-access-entry' in events else {'accessEntry': entry},
                'list-associated-access-policies': {'associatedAccessPolicies': [
                    {'policyArn': 'test-policy', 'accessScope': {'type': 'cluster'}}]},
            }[action]

        with patch('cleanup_owned_resources.AWS') as client:
            client.return_value.call.side_effect = aws
            owned = OwnedResources(self.bundle, review, console, lambda _: None)
        item = ('console-role', role)
        approved = owned.iam_role(item)
        self.assertFalse(events)
        with patch.object(owned, 'kube', return_value={'items': [{'spec': {'serviceAccountName': 'automq-console'}}]}) as kube:
            with self.assertRaisesRegex(CleanupError, 'Pods still use'):
                owned.iam_role(item, approved=approved)
            self.assertFalse(events)
            kube.return_value = {'items': []}
            owned.iam_role(item, approved=approved)
        self.assertEqual(events, ['delete-pod-identity-association', 'delete-access-entry', 'delete-role'])

    def test_eks_namespace_requires_creation_uid_and_only_default_objects(self):
        review = json.loads((self.bundle / 'review.json').read_text())
        namespace = 'console-test'
        uid = '01234567-89ab-cdef-0123-456789abcdef'
        console = EKSConsole(f'arn:aws:eks:us-east-1:{ACCOUNT}:cluster/test-eks', uid, namespace=namespace)
        with patch('cleanup_owned_resources.AWS') as client:
            client.return_value.call.return_value = {'Account': ACCOUNT}
            owned = OwnedResources(self.bundle, review, console, lambda _: None)
        item = ('console-role', 'namespace', {'namespace': namespace})
        receipt = owned.binding_receipt(*item[:2])
        receipt.parent.mkdir(parents=True)
        with patch.object(owned, 'kube_get', return_value={'metadata': {'uid': uid}}) as get, \
                patch.object(owned, 'kube_delete', side_effect=lambda *_: setattr(get, 'return_value', None)) as delete:
            with self.assertRaisesRegex(CleanupError, 'creation UID is missing'):
                owned.workload_object(item)
            receipt.write_text(uid)
            self.assertEqual(owned.workload_object(item), uid)
            kinds = 'serviceaccounts\nconfigmaps\npods\nevents.events.k8s.io\n'
            rows = [{'kind': 'Secret', 'metadata': {'name': 'user-config'}}]
            with patch.object(owned, 'kube', side_effect=[kinds, {'items': rows}]):
                with self.assertRaisesRegex(CleanupError, 'beyond Kubernetes defaults'):
                    owned.workload_object(item, approved=uid)
            delete.assert_not_called()
            rows = [{'kind': 'ServiceAccount', 'metadata': {'name': 'default'}}]
            with patch.object(owned, 'kube', side_effect=[kinds, {'items': rows}, {'items': []}]):
                owned.workload_object(item, approved=uid)
            delete.assert_called_once_with('/api/v1/namespaces/' + namespace, uid)

    def test_private_zone_is_rechecked_after_kafka_is_gone(self):
        review = json.loads((self.bundle / 'review.json').read_text())
        review['dnsZone'] = '/hostedzone/Z123'
        zone_name = f'{NAME}.automq.internal'
        zone_file = self.bundle / f'automq-setup-{ACCOUNT}-us-east-1-{VPC}-{NAME}.json'
        zone_file.write_text(json.dumps({'hostedZoneId': 'Z123', 'domain': zone_name,
                                         'account': ACCOUNT, 'vpcId': VPC, 'region': 'us-east-1'}))
        console = EC2Console.__new__(EC2Console)
        console.aws = Mock()
        records = [{'Name': f'{zone_name}.', 'Type': 'SOA'}, {'Name': f'broker.{zone_name}.', 'Type': 'A'}]
        responses = {'get-caller-identity': {'Account': ACCOUNT},
                     'get-hosted-zone': {'HostedZone': {'Id': review['dnsZone'], 'Name': f'{zone_name}.',
                                                       'CallerReference': zone_file.stem, 'Config': {'PrivateZone': True}},
                                         'VPCs': [{'VPCId': VPC, 'VPCRegion': 'us-east-1'}]},
                     'list-tags-for-resource': {'ResourceTagSet': {'Tags': tags('private-dns')}},
                     'list-vpc-association-authorizations': {'VPCs': []},
                     'list-resource-record-sets': {'ResourceRecordSets': records},
                     'describe-regions': {'Regions': [{'RegionName': 'us-east-1'}]}}
        console.aws.call.side_effect = lambda service, action, *args, **kwargs: responses.get(action)
        region_aws = Mock()
        associations = [{'ResourceArn': 'arn:aws:route53:::hostedzone/Z123'}]
        regional_responses = {'list-profiles': {'ProfileSummaries': [{'Id': 'rp-123'}]},
                              'list-profile-resource-associations': {'ProfileResourceAssociations': associations},
                              'list-hosted-zone-associations': {'hostedZoneAssociations': []}}
        region_aws.call.side_effect = lambda service, action, *args, **kwargs: regional_responses[action]
        owned = OwnedResources(self.bundle, review, console, lambda _: None)
        with patch('cleanup_owned_resources.run_command') as cli:
            cli.side_effect = CleanupError('unsupported service')
            with self.assertRaisesRegex(CleanupError, 'cannot check Route 53 Global Resolver'):
                owned.hosted_zone(zone_file)
            cli.side_effect = None
            approved = owned.hosted_zone(zone_file)
        self.assertEqual(approved, 'Z123')
        with self.assertRaisesRegex(CleanupError, 'DNS records beyond the defaults'):
            owned.hosted_zone(zone_file, approved=approved)
        records.pop()
        with patch('cleanup_owned_resources.AWS', return_value=region_aws):
            with self.assertRaisesRegex(CleanupError, 'associated with a Route 53 Profile'):
                owned.hosted_zone(zone_file, approved=approved)
            self.assertFalse(any(call.args[1] == 'delete-hosted-zone' for call in console.aws.call.call_args_list))
            associations.clear()
            owned.hosted_zone(zone_file, approved=approved)
        console.aws.call.assert_called_with('route53', 'delete-hosted-zone', '--id', 'Z123', missing='NoSuchHostedZone')

    def test_automatic_receipt_skips_failed_and_unrelated_attempts(self):
        for name, data in [
                ('signed-create-old', None),
                ('signed-create-unknown', {'name': 'other', 'instanceId': 'kf-other'}),
                ('signed-create-rejected', {'name': NAME, 'instanceId': 'kf-rejected'})]:
            attempt = self.bundle / name
            attempt.mkdir()
            (attempt / 'request.json').write_text((self.receipt / 'request.json').read_text())
            (attempt / 'create-response.json').write_text(json.dumps(data) if data else '')
            if name.endswith('rejected'):
                (attempt / 'create-rejected').touch()
        self.assertIn(CLUSTER, self.run_cleanup())

    def test_distinct_matching_receipts_require_an_explicit_selection(self):
        other = self.bundle / 'signed-create-2'
        other.mkdir()
        (other / 'request.json').write_text((self.receipt / 'request.json').read_text())
        (other / 'create-response.json').write_text(json.dumps({'name': NAME, 'instanceId': 'kf-second'}))
        with self.assertRaisesRegex(CleanupError, 'Multiple cluster IDs'):
            self.run_cleanup()
        self.assertEqual(self.deployment.events, [])
        self.args.receipt = self.receipt
        self.assertIn(CLUSTER, self.run_cleanup())

    def test_lazy_connection_stays_open_until_delete_or_cancellation(self):
        self.args.apply = True
        output = []
        stages = []

        @contextmanager
        def connect(bundle, review, receipt):
            self.assertEqual((bundle, review['name'], receipt), (self.bundle, NAME, self.receipt))
            stages.append('open')
            try:
                yield 'http://127.0.0.1:1234'
            finally:
                stages.append('close')

        def cancel(name, instance_id):
            self.assertEqual((name, instance_id), (NAME, CLUSTER))
            self.assertIn(CLUSTER, output[0])
            stages.append('confirm')
            return False

        with patch('cleanup.AWS', return_value=self.deployment), patch('cleanup.CMP', return_value=self.deployment) as cmp:
            run_cleanup(self.args, connect=connect, emit=output.append, confirm=cancel)
            cmp.assert_called_once_with('http://127.0.0.1:1234', ('TestAccess', 'TestSecret'), direct=False)
        self.assertEqual(stages, ['open', 'confirm', 'close'])
        self.assertTrue(all(event[0] != 'DELETE' for event in self.deployment.events))

    def test_already_uninstalled_eks_console_resumes_without_tunnel(self):
        context = 'arn:aws:eks:us-east-1:123456789012:cluster/test'
        uid = '01234567-89ab-cdef-0123-456789abcdef'
        review = json.loads((self.bundle / 'review.json').read_text())
        review.update(consoleDeploy='K8S', consoleEksArn=context)
        (self.bundle / 'review.json').write_text(json.dumps(review))
        (self.bundle / 'console-eks.uid').write_text(uid)
        self.checkpoint.write_text(json.dumps({'environmentId': ENVIRONMENT, 'clusterId': CLUSTER,
                                              'console': {'kind': 'EKS', 'context': context, 'uid': uid}}))
        self.args.apply = True
        output = []
        with patch('cleanup.run_command', side_effect=[[], None]), patch('cleanup.CMP') as cmp:
            run_cleanup(self.args, connect=lambda *args: self.fail('Unexpected Console connection'),
                        confirm=lambda *args: self.fail('No confirmation is needed for deleted resources'),
                        emit=output.append)
            cmp.assert_not_called()
        self.assertEqual(output[-2:], ['Console is already absent.', 'Cleanup complete.'])

    def test_uninstalling_eks_console_with_matching_uid_resumes_without_tunnel(self):
        context = 'arn:aws:eks:us-east-1:123456789012:cluster/test'
        uid = '01234567-89ab-cdef-0123-456789abcdef'
        review = json.loads((self.bundle / 'review.json').read_text())
        review.update(consoleDeploy='K8S', consoleEksArn=context)
        (self.bundle / 'review.json').write_text(json.dumps(review))
        (self.bundle / 'console-eks.uid').write_text(uid)
        self.checkpoint.write_text(json.dumps({'environmentId': ENVIRONMENT, 'clusterId': CLUSTER,
                                              'console': {'kind': 'EKS', 'context': context, 'uid': uid}}))
        self.args.apply = True
        release, statefulset = [{'status': 'uninstalling'}], {'metadata': {'uid': uid}}
        responses = [release, statefulset, release, statefulset, None, [], None]
        with patch('cleanup.run_command', side_effect=responses) as run:
            run_cleanup(self.args, connect=lambda *args: self.fail('Unexpected Console connection'),
                        confirm=lambda name, instance: (name, instance) == (NAME, CLUSTER),
                        emit=lambda message: None)
            self.assertIn('uninstall', run.call_args_list[4].args[0])

    def test_cluster_is_confirmed_absent_before_ec2_and_volume_deletion(self):
        self.args.apply = True
        self.run_cleanup()
        events = self.deployment.events
        delete = events.index(('DELETE', '/api/v1/instances/' + CLUSTER))
        terminate = events.index(('ec2', 'terminate-instances'))
        volume = events.index(('ec2', 'delete-volume'))
        self.assertLess(delete, terminate)
        self.assertIn(('GET', '/api/v1/instances/' + CLUSTER), events[delete:terminate])
        self.assertLess(terminate, volume)
        self.assertTrue(self.checkpoint.is_file())
        self.deployment.events.clear()
        self.run_cleanup()
        self.assertTrue(all(call[0] not in ('GET', 'DELETE') for call in self.deployment.events))

    def test_transient_delete_status_reads_retry_without_resubmitting_delete(self):
        self.args.apply = True
        self.args.timeout = 60
        path = '/api/v1/instances/' + CLUSTER
        original = self.deployment.request
        responses = iter([CMPRequestError('temporary no response', retryable=True),
                          {'name': NAME, 'instanceId': CLUSTER, 'state': 'Deleting'}, None])

        def request(method, target, **kwargs):
            if method == 'GET' and target == path and ('DELETE', path) in self.deployment.events:
                self.deployment.events.append((method, target))
                result = next(responses)
                if isinstance(result, Exception):
                    raise result
                return result
            return original(method, target, **kwargs)

        with patch.object(self.deployment, 'request', side_effect=request), patch('cleanup.time.sleep') as sleep:
            output = self.run_cleanup()
        self.assertIn('Retrying the read-only check', output)
        self.assertIn('Cleanup complete', output)
        events = self.deployment.events
        self.assertEqual(events.count(('DELETE', path)), 1)
        self.assertEqual(sleep.call_count, 2)
        delete_at = events.index(('DELETE', path))
        terminate_at = events.index(('ec2', 'terminate-instances'))
        self.assertEqual(events[delete_at + 1:terminate_at].count(('GET', path)), 3)
        self.assertTrue(self.checkpoint.is_file())

    def test_unreachable_delete_status_stops_at_deadline_and_keeps_console(self):
        self.args.apply = True
        self.args.timeout = 12
        path = '/api/v1/instances/' + CLUSTER
        original = self.deployment.request
        timeouts = []
        clock = [100.0]

        def request(method, target, **kwargs):
            if method == 'GET' and target == path and ('DELETE', path) in self.deployment.events:
                self.deployment.events.append((method, target))
                timeouts.append(kwargs.get('timeout'))
                raise CMPRequestError('temporary no response', retryable=True)
            return original(method, target, **kwargs)

        def sleep(seconds):
            clock[0] += seconds

        with patch.object(self.deployment, 'request', side_effect=request), \
                patch('cleanup.time.monotonic', side_effect=lambda: clock[0]), \
                patch('cleanup.time.sleep', side_effect=sleep), \
                self.assertRaisesRegex(CleanupError, 'has not confirmed.*12 seconds'):
            self.run_cleanup()
        self.assertEqual(timeouts, [12, 7, 2])
        self.assertEqual(clock[0], 112.0)
        self.assertEqual(self.deployment.events.count(('DELETE', path)), 1)
        self.assertFalse(self.checkpoint.exists())
        self.assertNotIn(('ec2', 'terminate-instances'), self.deployment.events)

    def test_nonretryable_delete_status_error_stops_without_repeating_delete(self):
        self.args.apply = True
        path = '/api/v1/instances/' + CLUSTER
        original = self.deployment.request

        def request(method, target, **kwargs):
            if method == 'GET' and target == path and ('DELETE', path) in self.deployment.events:
                self.deployment.events.append((method, target))
                raise CMPRequestError('permission denied', retryable=False)
            return original(method, target, **kwargs)

        with patch.object(self.deployment, 'request', side_effect=request), \
                patch('cleanup.time.sleep') as sleep, self.assertRaisesRegex(CleanupError, 'permission denied'):
            self.run_cleanup()
        sleep.assert_not_called()
        self.assertEqual(self.deployment.events.count(('DELETE', path)), 1)
        self.assertFalse(self.checkpoint.exists())
        self.assertNotIn(('ec2', 'terminate-instances'), self.deployment.events)

    def test_ec2_resume_accepts_terminated_instance_without_ownership_fields(self):
        self.args.apply = True
        self.run_cleanup()
        self.deployment.events.clear()
        original_call = self.deployment.call
        row = {'InstanceId': INSTANCE, 'State': {'Name': 'terminated'}}

        def aws(service, action, *args, **kwargs):
            if action == 'describe-instances':
                return {'Reservations': [{'Instances': [row]}]}
            return original_call(service, action, *args, **kwargs)

        self.deployment.call = aws
        self.assertIn('Cleanup complete', self.run_cleanup())
        self.assertTrue(all(call[0] not in ('GET', 'DELETE') for call in self.deployment.events))
        for field, value in [
            ('VpcId', 'vpc-other'),
            ('Tags', tags('a-different-purpose')),
            ('State', {'Name': 'running'}),
            ('InstanceId', 'i-aaaaaaaaaaaaaaaaa'),
        ]:
            with self.subTest(field=field):
                with patch.dict(row, {field: value}), self.assertRaisesRegex(CleanupError, 'does not match'):
                    self.run_cleanup()
        checkpoint = json.loads(self.checkpoint.read_text())
        for field, value in [('environmentId', 'env-other'), ('clusterId', 'kf-other'),
                             ('console', {**checkpoint['console'], 'volumeId': 'vol-aaaaaaaaaaaaaaaaa'})]:
            with self.subTest(checkpoint=field):
                self.checkpoint.write_text(json.dumps({**checkpoint, field: value}))
                with self.assertRaisesRegex(CleanupError, 'does not match'):
                    self.run_cleanup()
        self.checkpoint.unlink()
        with self.assertRaisesRegex(CleanupError, 'does not match'):
            self.run_cleanup()

    def test_failed_cluster_delete_leaves_console(self):
        self.args.apply = True
        self.deployment.delete_error = CleanupError('CMP rejected deletion.')
        with self.assertRaisesRegex(CleanupError, 'rejected'):
            self.run_cleanup()
        self.assertFalse(self.checkpoint.exists())
        self.assertNotIn(('ec2', 'terminate-instances'), self.deployment.events)

    def test_console_managing_other_clusters_requires_cluster_only(self):
        self.args.apply = True
        self.deployment.other_clusters = True
        with self.assertRaisesRegex(CleanupError, 'other clusters'):
            self.run_cleanup()
        self.assertFalse(any(event[0] == 'DELETE' for event in self.deployment.events))
        self.args.cluster_only = True
        self.run_cleanup()
        self.assertIsNone(self.deployment.cluster_state)
        self.assertEqual(self.deployment.console_state, 'running')

    def test_malformed_console_cluster_list_blocks_console_uninstall(self):
        cmp = Mock()
        for response in ({'total': 1, 'list': ['private-fixture-data']},
                         {'total': True, 'list': [{'instanceId': CLUSTER}]}):
            with self.subTest(response=response):
                cmp.request.return_value = response
                with self.assertRaisesRegex(CleanupError, 'cluster list was incomplete') as error:
                    require_no_other_clusters(cmp, CLUSTER)
                self.assertNotIn('private-fixture-data', str(error.exception))
                self.assertIn('--cluster-only', str(error.exception))

    def test_unowned_console_is_rejected_before_cluster_mutation(self):
        self.args.apply = True
        self.deployment.owner_tags = []
        with self.assertRaisesRegex(CleanupError, 'does not match'):
            self.run_cleanup()
        self.assertFalse(any(event[0] == 'DELETE' for event in self.deployment.events))

    def test_cmp_distinguishes_missing_cluster_from_other_404_responses(self):
        cmp = CMP('http://127.0.0.1:8080', ('TestAccess', 'TestSecret'))
        path = '/api/v1/instances/' + CLUSTER
        missing = urllib.error.HTTPError(cmp.origin + path, 404, 'Not Found', {},
                                        io.BytesIO(b'{"error":{"code":"Instance.InstanceNotFound"}}'))
        wrong_route = urllib.error.HTTPError(cmp.origin + path, 404, 'Not Found', {},
                                            io.BytesIO(b'{"error":{"code":"NotFound"}}'))
        with patch.object(cmp.client, 'open', side_effect=[missing, wrong_route]) as send:
            self.assertIsNone(cmp.request('GET', path, missing_ok=True))
            with self.assertRaisesRegex(CleanupError, 'HTTP 404'):
                cmp.request('DELETE', path, missing_ok=True)
        request = send.call_args.args[0]
        self.assertEqual(request.get_method(), 'DELETE')
        self.assertTrue(request.get_header('Authorization').startswith('AUTOMQ-HMAC-SHA256'))

    def test_unconfirmed_cmp_delete_asks_for_a_read_only_check(self):
        cmp = CMP('http://127.0.0.1:8080', ('TestAccess', 'TestSecret'))
        path = '/api/v1/instances/' + CLUSTER
        with patch.object(cmp.client, 'open', side_effect=OSError('Bearer test-token')):
            with self.assertRaises(CleanupError) as failure:
                cmp.request('DELETE', path, missing_ok=True)
        self.assertIn('Console may have accepted it', str(failure.exception))
        self.assertIn('read-only preview', str(failure.exception))
        self.assertIn(CLUSTER, str(failure.exception))
        self.assertNotIn('test-token', str(failure.exception))

    def test_unreadable_delete_response_keeps_outcome_unknown(self):
        cmp = CMP('http://127.0.0.1:8080', ('TestAccess', 'TestSecret'))
        path = '/api/v1/instances/' + CLUSTER
        with patch.object(cmp.client, 'open', return_value=io.BytesIO(b'<html>private-fixture-data</html>')):
            with self.assertRaisesRegex(CleanupError, 'may already have accepted') as failure:
                cmp.request('DELETE', path, missing_ok=True)
        self.assertIn('read-only preview', str(failure.exception))
        self.assertNotIn('private-fixture-data', str(failure.exception))

    def test_eks_helm_uninstall_checks_the_original_workload_uid(self):
        context = 'arn:aws:eks:us-east-1:123456789012:cluster/test'
        uid = '01234567-89ab-cdef-0123-456789abcdef'
        console = EKSConsole(context, uid)
        release = [{'name': 'automq-console'}]
        replacement = {'metadata': {'uid': '00000000-0000-0000-0000-000000000000'}}
        with patch('cleanup.run_command', side_effect=[release, replacement]) as run:
            with self.assertRaisesRegex(CleanupError, 'does not match'):
                console.delete(5)
            self.assertEqual(run.call_count, 2)
        original = {'metadata': {'uid': uid}}
        with patch('cleanup.run_command', side_effect=[release, original, None, [], None]) as run:
            console.delete(5)
        self.assertIn('uninstall', run.call_args_list[2].args[0])
        self.assertIn('--wait', run.call_args_list[2].args[0])
