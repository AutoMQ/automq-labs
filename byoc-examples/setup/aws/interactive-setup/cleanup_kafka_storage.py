"""Remove proven Kafka EBS claims through their reviewed CSI Delete policy."""
from dataclasses import asdict, dataclass
import re
import time

from cleanup import document, require
from deployment_layout import section_directory
from i18n import tr
from templates.console_efs import save


_UUID = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
_VOLUME = r'vol-(?:[0-9a-f]{8}|[0-9a-f]{17})'
RECORD = 'kafka-storage-cleanup.json'


@dataclass(frozen=True)
class KafkaDisk:
    claim: str
    claim_uid: str
    pv: str
    pv_uid: str
    volume: str


@dataclass(frozen=True)
class KafkaStorage:
    namespace: str
    namespace_uid: str
    zones: tuple[str, ...]
    disks: tuple[KafkaDisk, ...]


def _items(response):
    require(isinstance(response, dict) and isinstance(response.get('items'), list)
            and all(isinstance(item, dict) for item in response['items']),
            tr('Kafka storage discovery did not return a complete Kubernetes resource list.'))
    return response['items']


def _mapping(value):
    require(isinstance(value, dict),
            tr('Kafka storage discovery did not return a complete Kubernetes resource list.'))
    return value


def _uid(value):
    metadata = _mapping(_mapping(value).get('metadata'))
    uid = metadata.get('uid')
    require(isinstance(uid, str) and re.fullmatch(_UUID, uid),
            tr('Kafka storage discovery did not return a complete Kubernetes resource list.'))
    return uid


def _record(owned, scope):
    return {'version': 1, 'account': owned.review['account'], 'region': owned.review['region'],
            'eks': owned.review['eks'], 'clusterId': owned.cluster_id,
            'namespace': scope.namespace, 'namespaceUid': scope.namespace_uid,
            'zones': list(scope.zones), 'disks': [asdict(disk) for disk in scope.disks]}


def _saved(owned, namespace, namespace_uid, zones):
    path = owned.bundle / RECORD
    if not path.exists() and not path.is_symlink():
        return None
    message = tr('The Kafka storage cleanup record does not match this deployment. Keep the records and review the retained disks.')
    require(not path.is_symlink(), message)
    data = document(path)
    try:
        scope = KafkaStorage(data['namespace'], data['namespaceUid'], tuple(data['zones']),
                             tuple(KafkaDisk(**disk) for disk in data['disks']))
        require(data == _record(owned, scope) and scope.namespace == namespace
                and scope.namespace_uid == namespace_uid and scope.zones == zones
                and scope.disks and len({disk.claim for disk in scope.disks}) == len(scope.disks)
                and len({disk.volume for disk in scope.disks}) == len(scope.disks)
                and all(all(isinstance(value, str) for value in asdict(disk).values())
                        and disk.claim.startswith(owned.cluster_id + '-automq-enterprise-')
                        and re.fullmatch(_UUID, disk.claim_uid) and disk.pv == 'pvc-' + disk.claim_uid
                        and re.fullmatch(_UUID, disk.pv_uid) and re.fullmatch(_VOLUME, disk.volume)
                        for disk in scope.disks), message)
    except (KeyError, TypeError, ValueError):
        require(False, message)
    return scope


def _disk(owned, identifier, expected, namespace, zones, *, removing=False):
    response = owned.aws.call('ec2', 'describe-volumes', '--volume-ids', identifier,
                              missing='InvalidVolume.NotFound')
    if response is None:
        return None
    rows = response.get('Volumes') if isinstance(response, dict) else None
    require(isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict),
            tr('The Kafka EBS disk could not be verified.'))
    disk = rows[0]
    tag_rows = disk.get('Tags')
    require(isinstance(tag_rows, list) and all(
        isinstance(entry, dict) and isinstance(entry.get('Key'), str) and isinstance(entry.get('Value'), str)
        for entry in tag_rows), tr('The EBS disk ownership tags do not match this Kafka claim.'))
    tags = {entry['Key']: entry['Value'] for entry in tag_rows}
    cluster = owned.review['eks']
    required = {
        'CSIVolumeName': expected.pv,
        'kubernetes.io/created-for/pv/name': expected.pv,
        'kubernetes.io/created-for/pvc/name': expected.claim,
        'kubernetes.io/created-for/pvc/namespace': namespace,
        f'kubernetes.io/cluster/{cluster}': 'owned',
    }
    require(disk.get('VolumeId') == identifier
            and disk.get('AvailabilityZone') in zones
            and all(tags.get(key) == value for key, value in required.items())
            and tags.get('ebs.csi.aws.com/cluster-name', tags.get('KubernetesCluster')) == cluster,
            tr('The EBS disk ownership tags do not match this Kafka claim.'))
    if removing:
        require(disk.get('State') in ('available', 'deleting') and disk.get('Attachments') == [],
                tr('A Kafka EBS disk is still attached or is not ready for deletion. Rerun uninstall after it detaches.'))
    return disk


def inspect_kafka_storage(owned, purpose, binding):
    binding = _mapping(binding)
    namespace = binding.get('namespace')
    require(isinstance(namespace, str) and namespace,
            tr('The Kafka storage namespace does not match the reviewed EKS deployment.'))
    require(_mapping(owned.aws.call('sts', 'get-caller-identity')).get('Account') == owned.review['account'],
            tr('The current AWS identity does not match the cleanup account.'))
    cluster_id = owned.cluster_id
    require(purpose == 'cluster-role' and isinstance(cluster_id, str)
            and re.fullmatch(r'kf-[a-z0-9]+', cluster_id),
            tr('The saved Kafka cluster identity is not valid for storage cleanup.'))
    request = _mapping(document(section_directory(owned.bundle, 'cluster') / 'cluster-request.json').get('spec'))
    arn = f'arn:aws:eks:{owned.review["region"]}:{owned.review["account"]}:cluster/{owned.review["eks"]}'
    require(_mapping(binding.get('cluster')).get('arn') == _mapping(owned.console.identity).get('context') == arn
            and request.get('kubernetesClusterId') == owned.review['eks']
            and request.get('kubernetesNamespace') == namespace,
            tr('The Kafka storage namespace does not match the reviewed EKS deployment.'))
    receipt = owned.binding_receipt(purpose, 'namespace')
    require(not receipt.parent.is_symlink() and receipt.is_file() and not receipt.is_symlink(),
            tr('The original Kafka namespace creation UID is required for storage cleanup.'))
    expected_namespace_uid = receipt.read_text().strip()
    require(re.fullmatch(_UUID, expected_namespace_uid),
            tr('The original Kafka namespace creation UID is required for storage cleanup.'))
    networks = request.get('networks')
    require(isinstance(networks, list) and networks and all(
        isinstance(network, dict) and isinstance(network.get('zone'), str) and network['zone'] for network in networks),
            tr('The Kafka storage namespace does not match the reviewed EKS deployment.'))
    zones = tuple(sorted({network['zone'] for network in networks}))
    saved = _saved(owned, namespace, expected_namespace_uid, zones)
    meta = owned.kube_get('namespace', namespace)
    require(meta is None or _uid(meta) == expected_namespace_uid,
            tr('The Kafka namespace no longer matches its original creation UID.'))
    claims = _items(owned.kube('-n', namespace, 'get', 'pvc', '-o', 'json')) if meta else []
    volumes = _items(owned.kube('get', 'pv', '-o', 'json'))
    for pv in volumes:
        _mapping(pv.get('metadata'))
        spec = _mapping(pv.get('spec'))
        for key in ('claimRef', 'csi'):
            if key in spec:
                _mapping(spec[key])
    matches = [pv for pv in volumes if pv['spec'].get('claimRef', {}).get('namespace') == namespace]
    if not claims and not matches and saved is None:
        return None
    require(meta is not None or saved is not None,
            tr('The Kafka namespace is absent while its volumes remain. Restore the original cleanup records and review the retained volumes.'))
    prefix = cluster_id + '-automq-enterprise'
    claims_by_name = {}
    for claim in claims:
        metadata = _mapping(claim.get('metadata'))
        _mapping(claim.get('spec'))
        labels = _mapping(metadata.get('labels', {}))
        require(metadata.get('namespace') == namespace and isinstance(metadata.get('name'), str)
                and metadata['name'].startswith(prefix + '-') and _uid(claim)
                and labels.get('app.kubernetes.io/instance') == prefix
                and labels.get('app.kubernetes.io/name') == 'automq-enterprise'
                and labels.get('app.kubernetes.io/component') in ('controller', 'broker'),
                tr('The Kafka namespace contains a persistent claim that is not verified as belonging to this cluster.'))
        require(metadata['name'] not in claims_by_name,
                tr('Kafka storage discovery did not return a complete Kubernetes resource list.'))
        claims_by_name[metadata['name']] = claim
    seen_claims, seen_disks = set(), set()
    result = []
    for pv in matches:
        spec, metadata = pv['spec'], pv['metadata']
        ref = spec['claimRef']
        name, uid = ref.get('name'), ref.get('uid')
        volume = spec.get('csi', {}).get('volumeHandle')
        require(isinstance(name, str) and name.startswith(prefix + '-')
                and isinstance(uid, str) and re.fullmatch(_UUID, uid)
                and metadata.get('name') == 'pvc-' + uid and _uid(pv)
                and spec.get('csi', {}).get('driver') == 'ebs.csi.aws.com'
                and isinstance(volume, str) and re.fullmatch(_VOLUME, volume)
                and name not in seen_claims and volume not in seen_disks
                and sum(row['spec'].get('csi', {}).get('volumeHandle') == volume for row in volumes) == 1,
                tr('The Kafka persistent volume does not match its original claim and EBS disk.'))
        require(spec.get('persistentVolumeReclaimPolicy') == 'Delete',
                tr('A Kafka persistent volume has a Retain policy. Its claim and disk are kept for explicit storage review.'))
        if claim := claims_by_name.get(name):
            require(_uid(claim) == uid and claim['spec'].get('volumeName') == metadata['name'],
                    tr('The Kafka persistent volume does not match its original claim and EBS disk.'))
        identity = KafkaDisk(name, uid, metadata['name'], metadata['uid'], volume)
        _disk(owned, volume, identity, namespace, zones)
        result.append(identity)
        seen_claims.add(name)
        seen_disks.add(volume)
    require(set(claims_by_name) <= seen_claims,
            tr('A Kafka persistent claim has no verified EBS volume. Review its provisioning state before cleanup.'))
    if saved:
        require(set(result) <= set(saved.disks), tr('The resource changed after the uninstall preview.'))
        remaining = bool(claims or matches)
        for disk in saved.disks:
            references = [pv for pv in volumes if pv['spec'].get('csi', {}).get('volumeHandle') == disk.volume]
            require(len(references) <= 1 and all(
                pv['metadata']['name'] == disk.pv and pv['metadata']['uid'] == disk.pv_uid
                and pv['spec'].get('claimRef', {}).get('namespace') == namespace
                and pv['spec']['claimRef'].get('name') == disk.claim
                and pv['spec']['claimRef'].get('uid') == disk.claim_uid for pv in references),
                tr('The resource changed after the uninstall preview.'))
            remaining |= _disk(owned, disk.volume, disk, namespace, zones) is not None
        return saved if remaining else None
    return KafkaStorage(namespace, expected_namespace_uid, zones, tuple(sorted(result, key=lambda row: row.claim)))


def cleanup_kafka_storage(owned, item, *, approved=None):
    purpose, binding = item
    scope = inspect_kafka_storage(owned, purpose, binding)
    if scope is None:
        return None
    if approved is None:
        owned.emit(tr('Kafka claims {0} and EBS disks {1} will be deleted through their CSI Delete policy.',
                      ', '.join(disk.claim for disk in scope.disks), ', '.join(disk.volume for disk in scope.disks)))
        return scope
    require(scope == approved, tr('The resource changed after the uninstall preview.'))
    namespace_exists = owned.kube_get('namespace', scope.namespace) is not None
    pods = _items(owned.kube('-n', scope.namespace, 'get', 'pods', '-o', 'json')) if namespace_exists else []
    names = {disk.claim for disk in scope.disks}
    pod_volumes = []
    for pod in pods:
        volumes = _mapping(pod.get('spec')).get('volumes', [])
        require(isinstance(volumes, list) and all(isinstance(volume, dict) for volume in volumes),
                tr('Kafka storage discovery did not return a complete Kubernetes resource list.'))
        for volume in volumes:
            if 'persistentVolumeClaim' in volume:
                pod_volumes.append(_mapping(volume['persistentVolumeClaim']))
    require(not any(volume.get('claimName') in names for volume in pod_volumes),
            tr('Pods still use a Kafka persistent claim. Retry cleanup after the Kafka workloads stop.'))
    for disk in scope.disks:
        _disk(owned, disk.volume, disk, scope.namespace, scope.zones, removing=True)
    # Save proven identities before the first deletion so an interrupted CSI
    # reclaim can still be reconciled after its PVC or PV has disappeared.
    save(owned.bundle / RECORD, _record(owned, scope))
    for disk in scope.disks:
        claim = owned.kube_get('pvc', disk.claim, '-n', scope.namespace) if namespace_exists else None
        if claim:
            require(_uid(claim) == disk.claim_uid,
                    tr('The resource changed after the uninstall preview.'))
            owned.kube_delete(f'/api/v1/namespaces/{scope.namespace}/persistentvolumeclaims/{disk.claim}', disk.claim_uid)
    deadline = time.monotonic() + 300
    while True:
        remaining = False
        for disk in scope.disks:
            claim = owned.kube_get('pvc', disk.claim, '-n', scope.namespace) if namespace_exists else None
            pv = owned.kube_get('pv', disk.pv)
            require(claim is None or _uid(claim) == disk.claim_uid,
                    tr('The resource changed after the uninstall preview.'))
            require(pv is None or _uid(pv) == disk.pv_uid,
                    tr('The resource changed after the uninstall preview.'))
            cloud_disk = _disk(owned, disk.volume, disk, scope.namespace, scope.zones, removing=True)
            remaining |= bool(claim or pv or cloud_disk)
        if not remaining:
            return scope
        require(time.monotonic() < deadline,
                tr('Kafka CSI storage deletion is still in progress. Keep the cleanup records and rerun uninstall to resume.'))
        time.sleep(3)
