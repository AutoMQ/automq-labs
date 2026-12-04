"""Prove claim ownership before delegating removal to the EBS CSI Delete policy."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from cleanup import CleanupError, EKSConsole
from cleanup_kafka_storage import RECORD, cleanup_kafka_storage
from cleanup_owned_resources import OwnedResources


ACCOUNT = '123456789012'
REGION = 'us-east-1'
CLUSTER = 'test-eks'
ARN = f'arn:aws:eks:{REGION}:{ACCOUNT}:cluster/{CLUSTER}'
INSTANCE = 'kf-example'
NAMESPACE = 'automq-test'
NAMESPACE_UID = '00000000-1111-2222-3333-444444444444'
CLAIM_UID = '11111111-2222-3333-4444-555555555555'
PV_UID = '22222222-3333-4444-5555-666666666666'
CLAIM = f'{INSTANCE}-automq-enterprise-controller-metadata-{INSTANCE}-automq-enterprise-controller-0'
PV = 'pvc-' + CLAIM_UID
VOLUME = 'vol-0123456789abcdef0'


class KafkaStorageCleanupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.owned = OwnedResources.__new__(OwnedResources)
        self.owned.bundle = self.root
        self.owned.review = {'account': ACCOUNT, 'region': REGION, 'eks': CLUSTER}
        self.owned.cluster_id = INSTANCE
        self.owned.console = Mock(spec=EKSConsole)
        self.owned.console.identity = {'context': ARN}
        self.owned.emit = Mock()
        self.owned.aws = Mock()
        self.owned.aws.call.side_effect = self.aws
        self.owned.kube = Mock(side_effect=self.kube)
        self.owned.kube_get = Mock(side_effect=self.kube_get)
        self.owned.kube_delete = Mock(side_effect=self.kube_delete)
        self.binding = {'namespace': NAMESPACE, 'cluster': {'arn': ARN}, 'serviceAccount': 'automq-sa'}
        self.item = ('cluster-role', self.binding)
        receipt = self.owned.binding_receipt('cluster-role', 'namespace')
        receipt.parent.mkdir(parents=True)
        receipt.write_text(NAMESPACE_UID)
        (self.root / 'cluster-request.json').write_text(json.dumps({'spec': {
            'kubernetesClusterId': CLUSTER, 'kubernetesNamespace': NAMESPACE,
            'networks': [{'zone': 'us-east-1a'}],
        }}))
        self.namespace = {'metadata': {'uid': NAMESPACE_UID}}
        self.claim = {'metadata': {'name': CLAIM, 'uid': CLAIM_UID, 'namespace': NAMESPACE,
            'labels': {'app.kubernetes.io/instance': INSTANCE + '-automq-enterprise',
                       'app.kubernetes.io/name': 'automq-enterprise',
                       'app.kubernetes.io/component': 'controller'}},
            'spec': {'volumeName': PV}, 'status': {'phase': 'Bound'}}
        self.pv = {'metadata': {'name': PV, 'uid': PV_UID}, 'spec': {
            'claimRef': {'namespace': NAMESPACE, 'name': CLAIM, 'uid': CLAIM_UID},
            'persistentVolumeReclaimPolicy': 'Delete',
            'csi': {'driver': 'ebs.csi.aws.com', 'volumeHandle': VOLUME}},
            'status': {'phase': 'Bound'}}
        self.disk = {'VolumeId': VOLUME, 'AvailabilityZone': 'us-east-1a',
            'State': 'available', 'Attachments': [], 'Tags': [
                {'Key': key, 'Value': value} for key, value in {
                    'CSIVolumeName': PV, 'kubernetes.io/created-for/pv/name': PV,
                    'kubernetes.io/created-for/pvc/name': CLAIM,
                    'kubernetes.io/created-for/pvc/namespace': NAMESPACE,
                    f'kubernetes.io/cluster/{CLUSTER}': 'owned',
                    'ebs.csi.aws.com/cluster-name': CLUSTER,
                }.items()]}
        self.pods = []
        self.finish_csi_on_delete = True

    def aws(self, service, action, *args, **kwargs):
        if action == 'get-caller-identity':
            return {'Account': ACCOUNT}
        self.assertEqual((service, action), ('ec2', 'describe-volumes'))
        self.assertEqual(args, ('--volume-ids', VOLUME))
        self.assertEqual(kwargs, {'missing': 'InvalidVolume.NotFound'})
        return {'Volumes': [copy.deepcopy(self.disk)]} if self.disk else None

    def kube(self, *args, **kwargs):
        if args == ('api-resources', '--namespaced=true', '--verbs=list', '-o', 'name'):
            self.assertEqual(kwargs, {'parse_json': False})
            return 'serviceaccounts\nconfigmaps\npods\npersistentvolumeclaims\n'
        self.assertEqual(kwargs, {})
        if args == ('-n', NAMESPACE, 'get', 'pvc', '-o', 'json'):
            return {'items': [copy.deepcopy(self.claim)] if self.claim else []}
        if args == ('get', 'pv', '-o', 'json'):
            return {'items': [copy.deepcopy(self.pv)] if self.pv else []}
        if args == ('-n', NAMESPACE, 'get', 'pods', '-o', 'json'):
            return {'items': copy.deepcopy(self.pods)}
        if args == ('-n', NAMESPACE, 'get', 'serviceaccounts,configmaps,pods,persistentvolumeclaims', '-o', 'json'):
            return {'items': []}
        self.fail(str(args))

    def kube_get(self, resource, name, *scope):
        if (resource, name, scope) == ('namespace', NAMESPACE, ()):
            return copy.deepcopy(self.namespace)
        if (resource, name, scope) == ('pvc', CLAIM, ('-n', NAMESPACE)):
            return copy.deepcopy(self.claim)
        if (resource, name, scope) == ('pv', PV, ()):
            return copy.deepcopy(self.pv)
        self.fail(str((resource, name, scope)))

    def kube_delete(self, path, uid):
        self.assertEqual(path, f'/api/v1/namespaces/{NAMESPACE}/persistentvolumeclaims/{CLAIM}')
        self.assertEqual(uid, CLAIM_UID)
        saved = json.loads((self.root / RECORD).read_text())
        self.assertEqual(saved['clusterId'], INSTANCE)
        self.assertEqual(saved['namespaceUid'], NAMESPACE_UID)
        self.assertEqual(saved['disks'][0]['volume'], VOLUME)
        self.claim = None
        if self.finish_csi_on_delete:
            self.finish_csi()

    def finish_csi(self, *_):
        self.claim = self.pv = self.disk = None

    def preview(self):
        return cleanup_kafka_storage(self.owned, self.item)

    def test_preview_is_read_only_and_apply_deletes_only_the_uid_guarded_claim(self):
        scope = self.preview()
        self.assertEqual(scope.disks[0].volume, VOLUME)
        self.owned.kube_delete.assert_not_called()
        self.assertFalse((self.root / RECORD).exists())
        self.assertEqual(cleanup_kafka_storage(self.owned, self.item, approved=scope), scope)
        self.owned.kube_delete.assert_called_once()
        self.assertTrue(all(call.args[1] in ('get-caller-identity', 'describe-volumes')
                            for call in self.owned.aws.call.call_args_list))
        self.assertIsNone(self.preview())

    def test_csi_deletion_is_waited_for_without_forcing_a_pv_or_finalizer(self):
        scope = self.preview()
        self.finish_csi_on_delete = False
        with patch('cleanup_kafka_storage.time.sleep', side_effect=self.finish_csi) as wait:
            cleanup_kafka_storage(self.owned, self.item, approved=scope)
        wait.assert_called_once_with(3)
        self.owned.kube_delete.assert_called_once()

    def test_resume_after_claim_removal_verifies_the_same_pv_and_cloud_tags(self):
        self.claim = None
        self.pv['status']['phase'] = 'Released'
        scope = self.preview()
        with patch('cleanup_kafka_storage.time.sleep', side_effect=self.finish_csi):
            cleanup_kafka_storage(self.owned, self.item, approved=scope)
        self.owned.kube_delete.assert_not_called()

    def test_retain_policy_is_kept_without_deleting_claim_or_volume(self):
        self.pv['spec']['persistentVolumeReclaimPolicy'] = 'Retain'
        with self.assertRaisesRegex(CleanupError, 'Retain policy'):
            self.preview()
        self.owned.kube_delete.assert_not_called()

    def test_namespace_uid_claim_labels_pv_binding_and_cloud_ownership_each_block_deletion(self):
        cases = ('namespace_uid', 'claim_labels', 'pv_binding', 'cloud_tags', 'wrong_account', 'wrong_zone')
        original = (copy.deepcopy(self.namespace), copy.deepcopy(self.claim), copy.deepcopy(self.pv), copy.deepcopy(self.disk))
        for case in cases:
            with self.subTest(case=case):
                self.namespace, self.claim, self.pv, self.disk = copy.deepcopy(original)
                self.owned.aws.call.side_effect = self.aws
                if case == 'namespace_uid':
                    self.namespace['metadata']['uid'] = PV_UID
                elif case == 'claim_labels':
                    self.claim['metadata']['labels']['app.kubernetes.io/instance'] = 'kf-foreign'
                elif case == 'pv_binding':
                    self.pv['spec']['claimRef']['uid'] = PV_UID
                elif case == 'cloud_tags':
                    self.disk['Tags'] = []
                elif case == 'wrong_account':
                    self.owned.aws.call.side_effect = lambda *_args, **_kwargs: {'Account': '999999999999'}
                else:
                    self.disk['AvailabilityZone'] = 'us-west-2a'
                with self.assertRaises(CleanupError):
                    self.preview()
                self.owned.kube_delete.assert_not_called()

    def test_live_pod_reference_or_attachment_blocks_removal_after_preview(self):
        scope = self.preview()
        for attached in (False, True):
            with self.subTest(attached=attached):
                self.pods = [] if attached else [{'spec': {'volumes': [{'persistentVolumeClaim': {'claimName': CLAIM}}]}}]
                self.disk.update(State='in-use' if attached else 'available', Attachments=[{}] if attached else [])
                with self.assertRaises(CleanupError):
                    cleanup_kafka_storage(self.owned, self.item, approved=scope)
                self.owned.kube_delete.assert_not_called()

    def test_volume_uid_change_after_preview_blocks_removal(self):
        scope = self.preview()
        self.pv['metadata']['uid'] = NAMESPACE_UID
        with self.assertRaisesRegex(CleanupError, 'changed after'):
            cleanup_kafka_storage(self.owned, self.item, approved=scope)
        self.owned.kube_delete.assert_not_called()

    def test_timeout_preserves_namespace_protection_and_reports_a_resume(self):
        scope = self.preview()
        self.finish_csi_on_delete = False
        with patch('cleanup_kafka_storage.time.monotonic', side_effect=(0, 301)):
            with self.assertRaisesRegex(CleanupError, 'still in progress'):
                cleanup_kafka_storage(self.owned, self.item, approved=scope)
        self.assertIsNotNone(self.pv)
        self.assertIsNotNone(self.disk)

    def test_resume_tracks_the_disk_after_both_claim_and_pv_have_disappeared(self):
        scope = self.preview()

        def remove_claim_and_pv(path, uid):
            self.kube_delete(path, uid)
            self.pv = None

        self.finish_csi_on_delete = False
        self.owned.kube_delete.side_effect = remove_claim_and_pv
        with patch('cleanup_kafka_storage.time.monotonic', side_effect=(0, 301)):
            with self.assertRaisesRegex(CleanupError, 'still in progress'):
                cleanup_kafka_storage(self.owned, self.item, approved=scope)
        self.assertIsNone(self.claim)
        self.assertIsNone(self.pv)
        self.assertIsNotNone(self.disk)
        self.owned.kube_delete.reset_mock()
        resumed = self.preview()
        self.assertEqual(resumed, scope)
        with self.assertRaisesRegex(CleanupError, 'Keep the namespace'):
            self.owned.workload_object(('cluster-role', 'namespace', self.binding), approved=NAMESPACE_UID)
        self.owned.kube_delete.assert_not_called()
        with patch('cleanup_kafka_storage.time.sleep', side_effect=self.finish_csi):
            cleanup_kafka_storage(self.owned, self.item, approved=resumed)
        self.owned.kube_delete.assert_not_called()
        self.assertIsNone(self.preview())

    def test_a_changed_cleanup_record_is_rejected(self):
        scope = self.preview()
        cleanup_kafka_storage(self.owned, self.item, approved=scope)
        path = self.root / RECORD
        saved = json.loads(path.read_text())
        saved['clusterId'] = 'kf-foreign'
        path.write_text(json.dumps(saved))
        with self.assertRaisesRegex(CleanupError, 'record does not match'):
            self.preview()

    def test_malformed_resource_shapes_are_safe_errors(self):
        request = self.root / 'cluster-request.json'
        original = (copy.deepcopy(self.claim), copy.deepcopy(self.pv), copy.deepcopy(self.disk), request.read_text())
        for case in ('request', 'claim-spec', 'pv-csi', 'volume-tags'):
            with self.subTest(case=case):
                self.claim, self.pv, self.disk, raw = copy.deepcopy(original)
                request.write_text(raw)
                if case == 'request':
                    request.write_text('{"spec":null}')
                elif case == 'claim-spec':
                    self.claim['spec'] = None
                elif case == 'pv-csi':
                    self.pv['spec']['csi'] = None
                else:
                    self.disk['Tags'] = None
                with self.assertRaises(CleanupError):
                    self.preview()
                self.owned.kube_delete.assert_not_called()

    def test_namespace_is_kept_while_any_pv_still_references_it(self):
        self.claim = None
        with self.assertRaisesRegex(CleanupError, 'Persistent volumes still refer'):
            self.owned.workload_object(('cluster-role', 'namespace', self.binding), approved=NAMESPACE_UID)
        self.owned.kube_delete.assert_not_called()

    def test_storage_action_precedes_namespace_removal(self):
        self.owned.review.update(name='deployment', vpc='vpc-test', consoleStorage={'source': 'existing'})
        self.owned.role_plans = Mock(return_value=[('cluster-role', {'binding': self.binding, 'create': False})])
        labels = [label for label, _, _ in self.owned.actions()]
        self.assertLess(labels.index('Kafka persistent claims, volumes and EBS disks'),
                        labels.index('Kubernetes namespace ' + NAMESPACE))


if __name__ == '__main__':
    unittest.main()
