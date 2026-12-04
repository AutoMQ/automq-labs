"""Exercise storage ownership and deletion with AWS-shaped responses."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from cleanup import AWS, CleanupError, EC2Console, EKSConsole
from cleanup_owned_resources import OwnedResources
from cleanup_storage import delete_bucket, delete_console_efs, inspect_bucket, inspect_console_efs
from core import tags as setup_tags
from templates.console_efs import PLAN, RECEIPT, tags


ACCOUNT = '123456789012'
REGION = 'us-east-1'
FS = 'fs-0123456789abcdef0'
AP = 'fsap-0123456789abcdef0'
GROUP = 'sg-0123456789abcdef0'
MT = 'fsmt-0123456789abcdef0'


class StorageCleanupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.bundle = Path(directory.name)
        plan = {'name': 'kafka-test', 'account': ACCOUNT, 'region': REGION, 'vpc': 'vpc-123',
                'source': 'create', 'subnets': [{'id': 'subnet-123', 'zone': 'us-east-1a'}]}
        self.review = {**plan, 'consoleStorage': plan}
        raw = json.dumps(plan).encode()
        digest = sha256(raw).hexdigest()
        token = f'automq-console-{digest[:32]}'
        (self.bundle / PLAN).write_bytes(raw)
        (self.bundle / RECEIPT).write_text(json.dumps({'planSha256': digest, 'fileSystemId': FS,
                                                      'accessPointId': AP}))
        self.aws = Mock()
        self.aws.call.side_effect = self.efs_api
        self.writes = []
        self.filesystems = [{'FileSystemId': FS, 'OwnerId': ACCOUNT, 'CreationToken': token,
                             'LifeCycleState': 'available', 'Tags': tags(plan)}]
        self.points = [{'AccessPointId': AP, 'FileSystemId': FS, 'ClientToken': token, 'OwnerId': ACCOUNT,
                        'RootDirectory': {'Path': '/automq-console/kafka-test'},
                        'LifeCycleState': 'available', 'Tags': tags(plan)}]
        self.targets = [{'MountTargetId': MT, 'FileSystemId': FS, 'OwnerId': ACCOUNT, 'VpcId': plan['vpc'],
                         'AvailabilityZoneName': 'us-east-1a', 'SubnetId': 'subnet-123',
                         'LifeCycleState': 'available', 'NetworkInterfaceId': 'eni-123'}]
        self.groups = [{'GroupId': GROUP, 'OwnerId': ACCOUNT, 'VpcId': plan['vpc'], 'Tags': tags(plan)}]

    def efs_api(self, service, action, *args, **kwargs):
        if action.startswith('delete-'):
            self.writes.append(action)
            {
                'delete-access-point': self.points, 'delete-mount-target': self.targets,
                'delete-file-system': self.filesystems, 'delete-security-group': self.groups,
            }[action].clear()
            return None
        return {
            'describe-file-systems': {'FileSystems': self.filesystems},
            'describe-access-points': {'AccessPoints': self.points},
            'describe-mount-targets': {'MountTargets': self.targets},
            'describe-mount-target-security-groups': {'SecurityGroups': [GROUP]},
            'describe-security-groups': {'SecurityGroups': self.groups},
            'describe-network-interfaces': {'NetworkInterfaces': [
                {'NetworkInterfaceId': row['NetworkInterfaceId']} for row in self.targets]},
        }[action]

    def test_preview_legacy_receipt_and_remove_in_dependency_order(self):
        scope = inspect_console_efs(self.aws, self.bundle, self.review)
        self.assertEqual((scope.file_system, scope.access_point, scope.mount_targets, scope.security_group),
                         (FS, AP, (MT,), GROUP))
        self.assertEqual(self.writes, [])
        delete_console_efs(self.aws, scope)
        self.assertEqual(self.writes, ['delete-access-point', 'delete-mount-target',
                                       'delete-file-system', 'delete-security-group'])
        self.assertIsNone(inspect_console_efs(self.aws, self.bundle, self.review))

    def test_resumes_when_access_point_and_mount_target_are_already_gone(self):
        self.points.clear()
        self.targets.clear()
        scope = inspect_console_efs(self.aws, self.bundle, self.review)
        delete_console_efs(self.aws, scope)
        self.assertEqual(self.writes, ['delete-file-system', 'delete-security-group'])

    def test_refuses_an_unrelated_access_point_or_subnet(self):
        self.points.append({**self.points[0], 'AccessPointId': 'fsap-1234567890abcdef0'})
        with self.assertRaisesRegex(CleanupError, 'unverified access point'):
            inspect_console_efs(self.aws, self.bundle, self.review)
        self.points.pop()
        self.targets[0]['SubnetId'] = 'subnet-456'
        with self.assertRaisesRegex(CleanupError, 'reviewed subnet'):
            inspect_console_efs(self.aws, self.bundle, self.review)
        self.assertFalse(self.writes)

    def test_uninstall_refuses_to_remove_efs_referenced_by_any_eks_pv(self):
        owned = OwnedResources.__new__(OwnedResources)
        owned.aws = self.aws
        owned.bundle = self.bundle
        owned.review = self.review
        owned.console = Mock(spec=EKSConsole)
        owned.kube = Mock(return_value={'items': [{'spec': {'csi': {'volumeHandle': f'{FS}::another-point'}}}]})
        scope = inspect_console_efs(self.aws, self.bundle, self.review)
        with self.assertRaisesRegex(CleanupError, 'persistent volume still refers'):
            owned.console_efs(None, approved=scope)
        self.assertFalse(self.writes)

    def test_uninstall_does_not_plan_removal_of_reused_storage(self):
        owned = OwnedResources.__new__(OwnedResources)
        owned.bundle = self.bundle
        owned.review = {**self.review, 'consoleStorage': {'source': 'existing'}}
        owned.console = Mock(spec=EC2Console)
        owned.cluster_id = 'kf-example'
        owned.role_plans = Mock(return_value=[])
        request = self.bundle / 'cluster-request.json'
        request.write_text(json.dumps({'spec': {'dataBuckets': [{'bucketName': 'existing-bucket'}]}}))
        self.assertEqual(list(owned.actions()), [])
        request.write_text(json.dumps({'spec': {'dataBuckets': []}}))
        self.assertEqual([label for label, _, _ in owned.actions()],
                         ['Kafka S3 data bucket automq-data-kf-example-0 and its data'])

    def test_s3_endpoint_is_retained_when_shared_and_waited_on_when_dedicated(self):
        endpoint = {'VpcEndpointId': 'vpce-123', 'VpcId': self.review['vpc'], 'State': 'available',
                    'ServiceName': f'com.amazonaws.{REGION}.s3', 'VpcEndpointType': 'Gateway',
                    'RouteTableIds': ['rtb-123'], 'Tags': setup_tags(self.review['name'], 's3-endpoint')}
        owned = OwnedResources.__new__(OwnedResources)
        owned.aws = self.aws
        owned.review = self.review
        snapshot = {'VpcEndpoints': [endpoint]}
        self.aws.call.side_effect = [
            snapshot, snapshot, {'RouteTables': [{'Associations': [{'Main': True}]}]},
        ]
        approved = owned.s3_endpoint(endpoint)
        with self.assertRaisesRegex(CleanupError, 'shared VPC route table'):
            owned.s3_endpoint(endpoint, approved=approved)
        self.assertNotIn('delete-vpc-endpoints', [entry.args[1] for entry in self.aws.call.call_args_list])
        self.aws.call.reset_mock()
        self.aws.call.side_effect = [
            snapshot, {'RouteTables': [{'Associations': [{'SubnetId': 'subnet-123'}]}]},
            {'NetworkInterfaces': []}, {}, {'VpcEndpoints': [{**endpoint, 'State': 'deleting'}]},
            {'VpcEndpoints': [{**endpoint, 'State': 'deleted'}]},
        ]
        with patch('cleanup_owned_resources.time.sleep') as sleep:
            owned.s3_endpoint(endpoint, approved=approved)
        sleep.assert_called_once_with(5)
        self.assertEqual([entry.args[1] for entry in self.aws.call.call_args_list][-3:],
                         ['delete-vpc-endpoints', 'describe-vpc-endpoints', 'describe-vpc-endpoints'])

    def test_empties_the_owned_bucket_including_versions_and_delete_markers(self):
        bucket = 'automq-data-kf-example-0'
        object_version = {'Key': 'table/partition', 'VersionId': 'v1'}
        delete_marker = {'Key': 'table/partition', 'VersionId': 'v2'}
        lists = [
            {'Uploads': [{'Key': 'upload', 'UploadId': 'upload-id'}]}, {}, {'Status': 'Suspended'},
            {'Versions': [object_version], 'DeleteMarkers': [delete_marker]}, {},
        ]
        deleted = []

        def s3_call(service, action, *args, **kwargs):
            self.assertEqual(service, 's3api')
            self.assertEqual(args[:4], ('--bucket', bucket, '--expected-bucket-owner', ACCOUNT))
            if action == 'get-bucket-tagging':
                return {'TagSet': [{'Key': 'automqInstanceID', 'Value': 'kf-example'}]}
            if action == 'get-bucket-location':
                return {'LocationConstraint': None}
            if action.startswith(('list-', 'get-')):
                return lists.pop(0)
            if action == 'delete-objects':
                path = args[-1].removeprefix('file://')
                self.assertEqual(json.loads(Path(path).read_text())['Objects'], [object_version, delete_marker])
            deleted.append(action)
            return {}

        self.aws.call.side_effect = s3_call
        with self.assertRaisesRegex(CleanupError, 'tags do not identify'):
            inspect_bucket(self.aws, bucket, ACCOUNT, REGION, {'automqInstanceID': 'kf-foreign'})
        self.assertEqual(inspect_bucket(self.aws, bucket, ACCOUNT, REGION, {'automqInstanceID': 'kf-example'}),
                         bucket)
        self.assertFalse(deleted)
        delete_bucket(self.aws, bucket, ACCOUNT)
        self.assertEqual(deleted, ['abort-multipart-upload', 'delete-objects', 'delete-bucket'])

    def test_delete_objects_error_stops_before_bucket_deletion(self):
        self.aws.call.side_effect = [
            {}, {}, {'Contents': [{'Key': 'object'}]}, {'Errors': [{'Code': 'AccessDenied'}]},
        ]
        with self.assertRaisesRegex(CleanupError, 'objects could not be deleted'):
            delete_bucket(self.aws, 'bucket', ACCOUNT)
        self.assertNotIn('delete-bucket', [entry.args[1] for entry in self.aws.call.call_args_list])

    def test_real_cli_empty_versioning_and_quiet_delete_output_are_successful(self):
        for status in (None, 'Enabled', 'Suspended'):
            with self.subTest(status=status):
                calls, requests = [], []
                reads = 0

                def runner(command, **kwargs):
                    nonlocal reads
                    action = command[2]
                    calls.append(action)
                    self.assertEqual(command[command.index('--expected-bucket-owner') + 1], ACCOUNT)
                    if action == 'list-multipart-uploads':
                        data = {'Uploads': []}
                    elif action == 'get-bucket-versioning':
                        data = {'Status': status} if status else None
                    elif action in ('list-objects-v2', 'list-object-versions'):
                        reads += 1
                        if reads == 1:
                            data = ({'Versions': [{'Key': 'data', 'VersionId': 'v1'}],
                                     'DeleteMarkers': [{'Key': 'data', 'VersionId': 'v2'}]} if status else
                                    {'Contents': [{'Key': 'data'}]})
                        else:
                            data = {'IsTruncated': False}
                    elif action == 'delete-objects':
                        path = command[command.index('--delete') + 1].removeprefix('file://')
                        requests.append(json.loads(Path(path).read_text()))
                        data = None  # Quiet=True suppresses successful per-object results.
                    elif action == 'delete-bucket':
                        data = None
                    else:
                        self.fail(action)
                    return subprocess.CompletedProcess(command, 0, '' if data is None else json.dumps(data), '')

                with patch('cleanup.subprocess.run', side_effect=runner):
                    delete_bucket(AWS(REGION), 'owned-bucket', ACCOUNT)
                self.assertEqual(calls[-1], 'delete-bucket')
                self.assertIn('list-object-versions' if status else 'list-objects-v2', calls)
                self.assertTrue(requests[0]['Quiet'])
                self.assertEqual(requests[0]['Objects'],
                                 [{'Key': 'data', 'VersionId': 'v1'}, {'Key': 'data', 'VersionId': 'v2'}]
                                 if status else [{'Key': 'data'}])

    def test_malformed_s3_reads_stop_before_deleting_objects_or_bucket(self):
        cases = [
            ('list-multipart-uploads', None), ('list-multipart-uploads', []),
            ('list-multipart-uploads', {'Uploads': None}),
            ('list-multipart-uploads', {'Uploads': [{'Key': 'object'}]}),
            ('get-bucket-versioning', []), ('get-bucket-versioning', 'unexpected'),
            ('get-bucket-versioning', {'Status': 'Disabled'}),
            ('get-bucket-versioning', {'Status': None}),
            ('list-objects-v2', None), ('list-objects-v2', []),
            ('list-objects-v2', {'Contents': None}), ('list-objects-v2', {'Contents': [{}]}),
            ('list-objects-v2', {'IsTruncated': True}),
            ('list-object-versions', None), ('list-object-versions', {'Versions': [{'Key': 'data'}]}),
            ('list-object-versions', {'DeleteMarkers': 'unexpected'}),
        ]
        for action, invalid in cases:
            with self.subTest(action=action, response=invalid):
                calls = []

                def call(service, operation, *args, **kwargs):
                    calls.append(operation)
                    if operation == action:
                        return invalid
                    if operation == 'list-multipart-uploads':
                        return {'Uploads': []}
                    if operation == 'get-bucket-versioning':
                        return {'Status': 'Enabled'} if action == 'list-object-versions' else {}
                    self.fail(operation)

                self.aws.call.side_effect = call
                with self.assertRaisesRegex(CleanupError, 'invalid S3 response'):
                    delete_bucket(self.aws, 'owned-bucket', ACCOUNT)
                self.assertFalse(any(operation.startswith(('delete-', 'abort-')) for operation in calls))

    def test_malformed_quiet_delete_response_does_not_delete_the_bucket(self):
        for invalid in ([], 'unexpected', {'Errors': None}):
            with self.subTest(response=invalid):
                self.aws.call.reset_mock()
                self.aws.call.side_effect = [{}, {}, {'Contents': [{'Key': 'object'}]}, invalid]
                with self.assertRaisesRegex(CleanupError, 'invalid S3 response'):
                    delete_bucket(self.aws, 'owned-bucket', ACCOUNT)
                self.assertNotIn('delete-bucket', [entry.args[1] for entry in self.aws.call.call_args_list])

    def test_no_such_bucket_during_versioning_read_is_not_an_unversioned_success(self):
        calls = []

        def runner(command, **kwargs):
            action = command[2]
            calls.append(action)
            if action == 'list-multipart-uploads':
                return subprocess.CompletedProcess(command, 0, '{"Uploads": []}', '')
            self.assertEqual(action, 'get-bucket-versioning')
            return subprocess.CompletedProcess(command, 255, '',
                'An error occurred (NoSuchBucket) when calling the GetBucketVersioning operation: Missing')

        with patch('cleanup.subprocess.run', side_effect=runner):
            with self.assertRaisesRegex(CleanupError, 'did not succeed'):
                delete_bucket(AWS(REGION), 'owned-bucket', ACCOUNT)
        self.assertEqual(calls, ['list-multipart-uploads', 'get-bucket-versioning'])
