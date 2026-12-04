"""Preview and remove resources recorded as dedicated to one deployment."""
from deployment_layout import section_directory
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import re
import subprocess
import time
from urllib.parse import unquote

from cleanup import AWS, CleanupError, EC2Console, EKSConsole, document, owns, require, run_command
from cleanup_storage import delete_bucket, delete_console_efs, inspect_bucket, inspect_console_efs
from deployment_preparation import PreparationError, load_policy_files
from i18n import tr


ACTIVE_INSTANCES = 'Name=instance-state-name,Values=pending,running,shutting-down,stopping,stopped'


def instance_ids(aws, *filters):
    return {instance['InstanceId'] for reservation in aws.call('ec2', 'describe-instances', '--filters',
            ACTIVE_INSTANCES, *filters)['Reservations'] for instance in reservation['Instances']}


def policy_document(raw):
    return json.loads(unquote(raw)) if isinstance(raw, str) else raw


class OwnedResources:
    def __init__(self, bundle, review, console, emit, *, cluster_id=None):
        require(console is not None and review.get('consoleMode') == 'new',
                tr('Created-resource cleanup requires the installation record for a dedicated Console.'))
        self.bundle, self.review, self.console, self.emit = bundle, review, console, emit
        self.aws = console.aws if isinstance(console, EC2Console) else AWS(review['region'], **console.environment)
        require(self.aws.call('sts', 'get-caller-identity')['Account'] == review['account'],
                tr('The current AWS identity does not match the cleanup account.'))
        self.cluster_id = cluster_id
        self.approved = []
        self.retained = False

    def actions(self):
        summary = self.review.get('configurationSummary') or {}
        name = self.review['name']
        if isinstance(self.console, EKSConsole):
            if self.review.get('consoleStorage'):
                yield tr('Console EFS persistent volume binding'), self.console_efs_binding, None
            else:
                yield tr('Console persistent volume and EBS data disk'), self.console_disk, None
            yield tr('Console Secret'), self.console_manifest, ('console-secret.json', 'secret')
            if not self.review.get('consoleStorage'):
                yield tr('Console StorageClass'), self.console_manifest, ('console-storageclass.json', 'storageclass')
        if (self.review.get('consoleStorage') or {}).get('source') == 'create':
            yield tr('Console EFS and its data'), self.console_efs, None
        nodegroup = f'automq-setup-{name}-nodes'
        if isinstance(self.console, EKSConsole) and summary.get('nodeGroup') == nodegroup:
            yield tr('Kafka EKS node group {0}', nodegroup), self.nodegroup, nodegroup
        if isinstance(self.console, EC2Console):
            if group := summary.get('consoleSecurityGroupPlan'):
                yield tr('Console security group {0}', group), self.security_group, (group, 'console-sg', None)
            if summary.get('consoleKeyPairGenerated') and (key := summary.get('consoleKeyPair')):
                yield tr('Console SSH key pair {0}', key), self.ssh_key, key
        try:
            roles = self.role_plans()
        except (CleanupError, PreparationError, OSError, ValueError, KeyError, TypeError) as error:
            self.retained = True
            self.emit(tr('Keep {0} · {1}', tr('IAM roles and instance profiles'), self.reason(error)))
        else:
            for purpose, role in roles:
                if role.get('create'):
                    label = (tr('IAM role and instance profile {0}', role['name']) if role.get('instanceProfile') else
                             tr('IAM role, policies and EKS bindings for {0}', role['name']))
                    yield label, self.iam_role, (purpose, role)
            namespaces = {}
            for purpose, role in roles:
                if isinstance(self.console, EKSConsole):
                    binding = role['binding']
                    namespace, account = binding['namespace'], binding['serviceAccount']
                    yield tr('Kubernetes service account {0}/{1}', namespace, account), self.workload_object, (
                        purpose, 'serviceaccount', binding)
                    if namespace not in namespaces or self.binding_receipt(purpose, 'namespace').is_file():
                        namespaces[namespace] = (purpose, binding)
            for namespace, (purpose, binding) in namespaces.items():
                if (purpose == 'cluster-role' and self.cluster_id
                        and re.fullmatch(r'kf-[a-z0-9]+', self.cluster_id)
                        and self.binding_receipt(purpose, 'namespace').is_file()):
                    yield tr('Kafka persistent claims, volumes and EBS disks'), self.kafka_storage, (purpose, binding)
                yield tr('Kubernetes namespace {0}', namespace), self.workload_object, (purpose, 'namespace', binding)
        spec = document(section_directory(self.bundle, 'cluster') / 'cluster-request.json').get('spec') or {}
        if (self.cluster_id and re.fullmatch(r'kf-[a-z0-9]+', self.cluster_id)
                and 'dataBuckets' in spec and spec['dataBuckets'] == []):
            bucket = f'automq-data-{self.cluster_id}-0'
            yield tr('Kafka S3 data bucket {0} and its data', bucket), self.data_bucket, (
                bucket, {'automqInstanceID': self.cluster_id, 'automqVendor': 'automq'})
        receipt = self.bundle / 'data-bucket-creation.json'
        expected_bucket = f'automq-setup-{name}-{self.review["account"]}-{self.review["region"]}'
        if receipt.is_file() and any(bucket.get('bucketName') == expected_bucket
                                     for bucket in (spec.get('dataBuckets') or [])):
            yield tr('Kafka S3 data bucket {0} and its data', expected_bucket), self.prepared_bucket, (expected_bucket, receipt)
        access = self.review.get('vpcServiceAccess') or {}
        for endpoint in access.get('s3Gateways', []):
            if owns(endpoint, name, 's3-endpoint'):
                yield tr('S3 VPC endpoint {0}', endpoint['VpcEndpointId']), self.s3_endpoint, endpoint
        for purpose, config in [('cluster-sg', spec), ('fs-sg', spec.get('fileSystemForFsWal'))]:
            if isinstance(config, dict) and (group_ids := config.get('securityGroups')):
                group = f'automq-setup-{name}-{purpose}'
                yield tr('Kafka security group {0}', group), self.security_group, (group, purpose, group_ids)
        root = self.bundle / 'private-zone-receipts'
        reference = f'automq-setup-{self.review["account"]}-{self.review["region"]}-{self.review["vpc"]}-{name}'
        file = root / f'{reference}.json'
        if file.is_file():
            yield tr('Private hosted zone for {0}', name), self.hosted_zone, file

    @staticmethod
    def reason(error):
        return str(error).splitlines()[0] if isinstance(error, CleanupError) else tr('The saved record or AWS response could not be read.')

    def preview(self):
        self.emit(tr('Additional resources created by this deployment'))
        for label, action, argument in self.actions():
            try:
                identity = action(argument)
            except (CleanupError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                self.retained = True
                self.emit(tr('Keep {0} · {1}', label, self.reason(error)))
                continue
            if identity:
                self.approved.append((label, action, argument, identity))
                self.emit(tr('Check and remove {0} after Kafka and Console are gone.', label))
            else:
                self.emit(tr('Already absent · {0}', label))
        if not self.approved:
            self.emit(tr('No additional resources are eligible for cleanup.'))
        return bool(self.approved)

    def remove(self):
        complete = not self.retained
        for label, action, argument, identity in self.approved:
            try:
                result = action(argument, approved=identity)
            except (CleanupError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                complete = False
                self.emit(tr('Cleanup of {0} stopped · {1}', label, self.reason(error)))
            else:
                self.emit(tr('Removed · {0}', label) if result else tr('Already absent · {0}', label))
        return complete

    def kube(self, *args, **kwargs):
        return run_command(self.console.kubectl + ['--request-timeout=15s', *args],
                           **self.console.environment, **kwargs)

    def kube_get(self, resource, name, *scope):
        return self.kube(*scope, 'get', resource, name, '--ignore-not-found', '-o', 'json')

    def kube_delete(self, path, uid):
        request = {'apiVersion': 'v1', 'kind': 'DeleteOptions', 'preconditions': {'uid': uid}}
        self.kube('delete', '--raw=' + path, '-f', '-', input_text=json.dumps(request), parse_json=False)

    def binding_receipt(self, purpose, resource):
        return self.bundle / 'deployment-preparation' / '.binding-receipts' / f'{purpose}-{resource}.uid'

    def kafka_storage(self, item, *, approved=None):
        from cleanup_kafka_storage import cleanup_kafka_storage

        return cleanup_kafka_storage(self, item, approved=approved)

    def workload_object(self, item, *, approved=None):
        purpose, resource, binding = item
        namespace = binding['namespace']
        if resource == 'serviceaccount':
            name = binding['serviceAccount']
            scope = ('-n', namespace)
            path = f'/api/v1/namespaces/{namespace}/serviceaccounts/{name}'
        else:
            name, scope = namespace, ()
            path = f'/api/v1/namespaces/{namespace}'
        meta = self.kube_get(resource, name, *scope)
        if not meta:
            return None
        receipt = self.binding_receipt(purpose, resource)
        uid = meta['metadata']['uid']
        require(not receipt.parent.is_symlink() and receipt.is_file() and not receipt.is_symlink()
                and receipt.read_text().strip() == uid,
                tr('The original Kubernetes creation UID is missing or differs from the current object.'))
        if approved is not None:
            require(approved == uid, tr('The resource changed after the uninstall preview.'))
            if resource == 'serviceaccount':
                self.require_no_role_pods(binding)
                if binding['method'] == 'pod':
                    associations = self.aws.call('eks', 'list-pod-identity-associations',
                                                 '--cluster-name', binding['cluster']['name'],
                                                 '--namespace', namespace, '--service-account', name)['associations']
                    require(not associations, tr('A Pod Identity association still refers to this service account.'))
                require(not meta['metadata'].get('annotations'),
                        tr('The service account still has an identity binding or other annotations.'))
            else:
                resources = self.kube('api-resources', '--namespaced=true', '--verbs=list', '-o', 'name', parse_json=False)
                kinds = [kind for kind in resources.splitlines() if kind.split('.')[0] != 'events']
                require({'serviceaccounts', 'configmaps', 'pods'}.issubset(kinds),
                        tr('Kubernetes resource discovery was incomplete.'))
                contents = self.kube('-n', namespace, 'get', ','.join(kinds), '-o', 'json')['items']
                defaults = {('ConfigMap', 'kube-root-ca.crt'), ('ServiceAccount', 'default')}
                require(all((row['kind'], row['metadata']['name']) in defaults for row in contents),
                        tr('The namespace still contains resources beyond Kubernetes defaults.'))
                response = self.kube('get', 'pv', '-o', 'json')
                require(isinstance(response, dict) and isinstance(response.get('items'), list)
                        and all(isinstance(row, dict) and isinstance(row.get('spec'), dict)
                                and isinstance(row['spec'].get('claimRef', {}), dict) for row in response['items']),
                        tr('Kubernetes persistent volume discovery was incomplete. Retry cleanup after checking cluster access.'))
                volumes = response['items']
                require(not any(row['spec'].get('claimRef', {}).get('namespace') == namespace for row in volumes),
                        tr('Persistent volumes still refer to this namespace. Complete storage cleanup before removing it.'))
                if purpose == 'cluster-role' and (self.bundle / 'kafka-storage-cleanup.json').is_file():
                    from cleanup_kafka_storage import inspect_kafka_storage

                    require(inspect_kafka_storage(self, purpose, binding) is None,
                            tr('Kafka storage cleanup is still in progress. Keep the namespace until its disks are gone.'))
            self.kube_delete(path, uid)
            if self.kube_get(resource, name, *scope):
                self.kube(*scope, 'wait', '--for=delete', f'{resource}/{name}', '--timeout=30s', parse_json=False)
                require(not self.kube_get(resource, name, *scope),
                        tr('Kubernetes still reports the resource. Rerun uninstall after it disappears.'))
        return uid

    def console_manifest(self, item, *, approved=None):
        filename, resource = item
        namespaced = resource == 'secret'
        namespace = self.console.namespace
        name = 'automq-console-config' if namespaced else f'automq-setup-{self.review["name"]}-console-gp3'
        actual = self.kube_get(resource, name)
        if not actual:
            return None
        manifest = document(section_directory(self.bundle, 'console') / filename)
        receipt = section_directory(self.bundle, 'console') / (filename + '.uid')
        uid = actual['metadata']['uid']
        require(receipt.is_file() and not receipt.is_symlink() and receipt.read_text().strip() == uid
                and manifest['metadata']['name'] == name
                and (not namespaced or actual['metadata'].get('namespace') == manifest['metadata'].get('namespace') == namespace),
                tr('The Kubernetes resource does not match its installation UID.'))
        if approved is not None:
            require(approved == uid, tr('The resource changed after the uninstall preview.'))
            if namespaced:
                require(not self.kube('get', 'pods', '-o', 'json')['items'],
                        tr('The Console namespace still has Pods.'))
                path = f'/api/v1/namespaces/{namespace}/secrets/{name}'
            else:
                for kind, scope in (('pv', ()), ('pvc', ('-A',))):
                    require(not any(row['spec'].get('storageClassName') == name
                                    for row in self.kube('get', kind, *scope, '-o', 'json')['items']),
                            tr('A volume or claim still uses this StorageClass.'))
                path = f'/apis/storage.k8s.io/v1/storageclasses/{name}'
            self.kube_delete(path, uid)
            require(not self.kube_get(resource, name), tr('Kubernetes still reports the resource. Rerun uninstall after it disappears.'))
        return uid

    def console_efs(self, _, *, approved=None):
        install = section_directory(self.bundle, 'console')
        scope = inspect_console_efs(self.aws, install, self.review)
        if scope is None:
            return None
        if approved is None:
            self.emit(tr('Console EFS file system {0} · access point {1} · mount targets {2} · security group {3}',
                         scope.file_system, scope.access_point or '-', ', '.join(scope.mount_targets) or '-',
                         scope.security_group or '-'))
        else:
            require(scope == approved, tr('The resource changed after the uninstall preview.'))
            if isinstance(self.console, EKSConsole):
                volumes = self.kube('get', 'pv', '-o', 'json')['items']
                require(not any(row['spec'].get('csi', {}).get('volumeHandle', '').split(':', 1)[0] == scope.file_system
                                for row in volumes),
                        tr('A Kubernetes persistent volume still refers to the Console EFS file system.'))
            delete_console_efs(self.aws, scope)
        return scope

    def data_bucket(self, item, *, approved=None):
        bucket, expected_tags = item
        account, region = self.review['account'], self.review['region']
        name = inspect_bucket(self.aws, bucket, account, region, expected_tags)
        if name and approved is not None:
            require(name == approved, tr('The resource changed after the uninstall preview.'))
            delete_bucket(self.aws, name, account)
        return name

    def prepared_bucket(self, item, *, approved=None):
        name, receipt = item
        owner = {'bucket': name, 'deployment': self.review['name'], 'account': self.review['account'],
                 'region': self.review['region']}
        require(not receipt.is_symlink() and document(receipt) == owner,
                tr('The S3 bucket creation receipt does not identify this deployment.'))
        return self.data_bucket((name, {'automq-origin': 'setup-command', 'automq-deployment': self.review['name'],
                                        'automq-purpose': 'data-bucket'}), approved=approved)

    def nodegroup(self, name, *, approved=None):
        cluster = self.review['eks']
        account, region = self.review['account'], self.review['region']
        require(self.console.identity['context'] == f'arn:aws:eks:{region}:{account}:cluster/{cluster}',
                tr('The Console kubeconfig does not identify the Kafka EKS cluster.'))
        role_name = name + '-role'
        role_arn = f'arn:aws:iam::{account}:role/{role_name}'
        args = ('--cluster-name', cluster, '--nodegroup-name', name)

        def read_group():
            result = self.aws.call('eks', 'describe-nodegroup', *args, missing='ResourceNotFoundException')
            return result['nodegroup'] if result else None

        group = read_group()
        role_data = self.aws.call('iam', 'get-role', '--role-name', role_name, missing='NoSuchEntity')
        role = role_data.get('Role') if role_data else None
        if group:
            arn = group['nodegroupArn']
            prefix = f'arn:aws:eks:{region}:{account}:nodegroup/{cluster}/{name}/'
            tags = [{'Key': key, 'Value': value} for key, value in group['tags'].items()]
            require(arn.startswith(prefix) and group['nodeRole'] == role_arn
                    and owns({'Tags': tags}, self.review['name'], 'nodegroup'),
                    tr('The EKS node group does not match this deployment and its creation tags.'))
        if role:
            require(role['Arn'] == role_arn and owns(role, self.review['name'], 'nodegroup'),
                    tr('The EKS node group role does not match the deployment.'))
        identity = (group['nodegroupArn'] if group else None, role['RoleId'] if role else None)
        if identity == (None, None):
            return None
        if approved is not None:
            require(approved == identity, tr('The resource changed after the uninstall preview.'))
            if group:
                if group['status'] != 'DELETING':
                    nodes = self.kube('get', 'nodes', '-l', f'eks.amazonaws.com/nodegroup={name}', '-o', 'json')['items']
                    node_names = {node['metadata']['name'] for node in nodes}
                    pods = self.kube('get', 'pods', '-A', '-o', 'json')['items']
                    require(not any(pod['spec'].get('nodeName') in node_names
                                    and pod['status']['phase'] not in ('Succeeded', 'Failed')
                                    and not (pod['metadata']['namespace'] == 'kube-system' and any(
                                        owner['kind'] == 'DaemonSet' for owner in pod['metadata'].get('ownerReferences', [])))
                                    for pod in pods),
                            tr('The Kafka EKS node group still runs other workloads.'))
                    self.aws.call('eks', 'delete-nodegroup', *args, missing='ResourceNotFoundException')
                deadline = time.monotonic() + 300
                while read_group():
                    require(time.monotonic() < deadline,
                            tr('EKS node group deletion is still in progress. Rerun uninstall to resume.'))
                    time.sleep(5)
            if role:
                self.remove_nodegroup_role(role_name, role)
        return identity

    def remove_nodegroup_role(self, name, expected):
        args = ('--role-name', name)
        result = self.aws.call('iam', 'get-role', *args, missing='NoSuchEntity')
        if not result:
            return
        require(result['Role']['RoleId'] == expected['RoleId'],
                tr('The resource changed after the uninstall preview.'))
        require(not self.aws.call('iam', 'list-instance-profiles-for-role', *args)['InstanceProfiles']
                and not self.aws.call('iam', 'list-role-policies', *args)['PolicyNames'],
                tr('The EKS node group role is still associated with an instance profile or custom policy.'))
        attached = {row['PolicyArn'] for row in self.aws.call('iam', 'list-attached-role-policies', *args)['AttachedPolicies']}
        standard = {'arn:aws:iam::aws:policy/' + policy for policy in (
            'AmazonEKSWorkerNodePolicy', 'AmazonEC2ContainerRegistryPullOnly', 'AmazonEKS_CNI_Policy')}
        require(attached <= standard, tr('The EKS node group role is still associated with an instance profile or custom policy.'))
        for arn in sorted(attached):
            self.aws.call('iam', 'detach-role-policy', *args, '--policy-arn', arn)
        self.aws.call('iam', 'delete-role', *args, missing='NoSuchEntity')

    def s3_endpoint(self, saved, *, approved=None):
        endpoint_id = saved['VpcEndpointId']
        vpc, region = self.review['vpc'], self.review['region']
        args = ('--vpc-endpoint-ids', endpoint_id)

        def read_endpoints():
            result = self.aws.call('ec2', 'describe-vpc-endpoints', *args,
                                   missing='InvalidVpcEndpointId.NotFound')
            return [row for row in (result or {}).get('VpcEndpoints', []) if row.get('State') != 'deleted']

        rows = read_endpoints()
        if not rows:
            return None
        endpoint = rows[0]
        route_tables = sorted(endpoint['RouteTableIds'])
        require(len(rows) == 1 and endpoint['VpcEndpointId'] == endpoint_id
                and endpoint['VpcId'] == vpc and endpoint['ServiceName'] == f'com.amazonaws.{region}.s3'
                and endpoint['VpcEndpointType'] == 'Gateway' and owns(endpoint, self.review['name'], 's3-endpoint')
                and route_tables == sorted(saved['RouteTableIds']),
                tr('The S3 endpoint differs from the recorded deployment or serves additional route tables.'))
        identity = (endpoint_id, tuple(route_tables))
        if approved is not None:
            require(approved == identity, tr('The resource changed after the uninstall preview.'))
            for route_table in route_tables:
                table, = self.aws.call('ec2', 'describe-route-tables', '--route-table-ids', route_table)['RouteTables']
                associations = table['Associations']
                require(all(item.get('SubnetId') for item in associations),
                        tr('The S3 endpoint serves a shared VPC route table.'))
                for association in associations:
                    interfaces = self.aws.call('ec2', 'describe-network-interfaces', '--filters',
                                               f'Name=subnet-id,Values={association["SubnetId"]}')['NetworkInterfaces']
                    require(not interfaces, tr('The S3 endpoint route tables still serve active network interfaces.'))
            if endpoint.get('State') != 'deleting':
                result = self.aws.call('ec2', 'delete-vpc-endpoints', *args,
                                       missing='InvalidVpcEndpointId.NotFound') or {}
                require(not result.get('Unsuccessful'), tr('AWS did not delete the S3 endpoint.'))
            deadline = time.monotonic() + 300
            while read_endpoints():
                require(time.monotonic() < deadline,
                        tr('S3 endpoint deletion is still in progress. Rerun uninstall to resume.'))
                time.sleep(5)
        return identity

    def console_efs_binding(self, _, *, approved=None):
        from eks_console import efs_volume_name
        from templates.console_efs import PLAN, PV, RECEIPT, persistent_volume

        install = section_directory(self.bundle, 'console')
        name = efs_volume_name(self.console.namespace, self.review['name'])
        actual = self.kube_get('pv', name)
        if not actual:
            return None
        plan = install / PLAN
        saved = document(install / RECEIPT)
        marker = install / (PV + '.uid')
        uid = actual['metadata']['uid']
        expected = persistent_volume(name, self.console.namespace, saved['fileSystemId'], saved['accessPointId'])
        require(document(plan) == self.review['consoleStorage'] and saved['planSha256'] == sha256(plan.read_bytes()).hexdigest()
                and marker.is_file() and not marker.is_symlink() and marker.read_text().strip() == uid
                and document(install / PV) == expected,
                tr('The Console EFS volume does not match its reviewed installation receipt.'))
        live = actual['spec']
        target = expected['spec']
        require(all(live.get('csi', {}).get(key) == value for key, value in target['csi'].items())
                and all(live.get('claimRef', {}).get(key) == value for key, value in target['claimRef'].items())
                and live['persistentVolumeReclaimPolicy'] == 'Retain',
                tr('The Console EFS volume binding differs from the reviewed installation.'))
        if approved is not None:
            require(approved == uid, tr('The resource changed after the uninstall preview.'))
            require(not self.kube_get('pvc', 'automq-console', '-n', self.console.namespace)
                    and actual['status']['phase'] in ('Released', 'Available'),
                    tr('The Console EFS volume still has a claim. Retry after Helm releases it.'))
            self.kube_delete('/api/v1/persistentvolumes/' + name, uid)
            require(not self.kube_get('pv', name), tr('Kubernetes still reports the resource. Rerun uninstall after it disappears.'))
        return uid

    def console_disk(self, _, *, approved=None):
        namespace = self.console.namespace
        storage_class = f'automq-setup-{self.review["name"]}-console-gp3'
        cluster = self.console.identity['context'].rsplit('/', 1)[-1]
        claim_name = 'automq-console'
        claim = self.kube_get('pvc', claim_name)
        rows = self.kube('get', 'pv', '-o', 'json')['items']
        matches = [row for row in rows if (ref := row['spec'].get('claimRef', {})).get('namespace') == namespace
                   and ref.get('name') == claim_name]
        if not matches and not claim:
            return None
        require(len(matches) == 1, tr('The Console claim could not be matched to a unique persistent volume.'))
        pv, = matches
        spec, metadata = pv['spec'], pv['metadata']
        volume = spec.get('csi', {}).get('volumeHandle')
        pv_name, pv_uid = metadata['name'], metadata['uid']
        claim_uid = spec['claimRef'].get('uid')
        require(isinstance(volume, str) and re.fullmatch(r'vol-(?:[a-f0-9]{8}|[a-f0-9]{17})', volume)
                and re.fullmatch(r'pvc-[a-f0-9-]{36}', pv_name) and pv_name == f'pvc-{claim_uid}'
                and spec.get('storageClassName') == storage_class
                and spec.get('persistentVolumeReclaimPolicy') == 'Retain'
                and spec['csi'].get('driver') == 'ebs.csi.aws.com'
                and sum(row['spec'].get('csi', {}).get('volumeHandle') == volume for row in rows) == 1
                and (not claim or (claim['metadata']['uid'] == claim_uid and claim['spec'].get('volumeName') == pv_name
                                    and claim['metadata'].get('annotations', {}).get('meta.helm.sh/release-name') == 'automq-console'
                                    and claim['metadata']['annotations'].get('meta.helm.sh/release-namespace') == namespace)),
                tr('The Console volume does not match the installation and its original claim.'))
        if self.kube_get('storageclass', storage_class):
            self.console_manifest(('console-storageclass.json', 'storageclass'))
        volume_data = self.aws.call('ec2', 'describe-volumes', '--volume-ids', volume, missing='InvalidVolume.NotFound')
        if volume_data:
            disk, = volume_data['Volumes']
            tags = {tag['Key']: tag['Value'] for tag in disk.get('Tags', [])}
            required_tags = {'CSIVolumeName': pv_name, 'kubernetes.io/created-for/pvc/name': claim_name,
                             'kubernetes.io/created-for/pvc/namespace': namespace,
                             f'kubernetes.io/cluster/{cluster}': 'owned'}
            require(disk['VolumeId'] == volume and owns(disk, self.review['name'], 'console-data')
                    and all(tags.get(key) == value for key, value in required_tags.items()),
                    tr('The EBS disk ownership tags do not match the Console volume.'))
        identity = (pv_name, pv_uid, volume)
        if approved is None:
            self.emit(tr('Console disk {0} and persistent volume {1} will be deleted permanently.', volume, pv_name))
            return identity
        require(identity == approved, tr('The resource changed after the uninstall preview.'))
        require(not claim and pv.get('status', {}).get('phase') == 'Released',
                tr('The Console persistent volume is still bound or has not been released.'))
        if volume_data:
            require(disk['State'] in ('available', 'deleting') and not disk['Attachments'],
                    tr('The Console EBS disk is still attached or is not ready for deletion.'))
            if disk['State'] == 'available':
                self.aws.call('ec2', 'delete-volume', '--volume-id', volume, missing='InvalidVolume.NotFound')
            self.aws.call('ec2', 'wait', 'volume-deleted', '--volume-ids', volume, timeout=150)
        self.kube_delete('/api/v1/persistentvolumes/' + pv_name, pv_uid)
        require(not self.kube_get('pv', pv_name), tr('Kubernetes still reports the resource. Rerun uninstall after it disappears.'))
        return identity

    def require_no_role_pods(self, binding):
        pods = self.kube('-n', binding['namespace'], 'get', 'pods', '-o', 'json')['items']
        require(not any(pod['spec'].get('serviceAccountName', 'default') == binding['serviceAccount'] for pod in pods),
                tr('Pods still use the dedicated service account.'))

    def eks_bindings(self, role):
        binding = role['binding']
        cluster = binding['cluster']['name']
        scope = ('--cluster-name', cluster)
        namespace, name = binding['namespace'], binding['serviceAccount']
        arn = role['arn']
        result = []
        if binding['method'] == 'pod':
            associations = self.aws.call('eks', 'list-pod-identity-associations', *scope,
                                         '--namespace', namespace, '--service-account', name)['associations']
            require(len(associations) <= 1, tr('EKS returned ambiguous Pod Identity associations.'))
            if associations:
                association_id = associations[0]['associationId']
                args = (*scope, '--association-id', association_id)
                described = self.aws.call('eks', 'describe-pod-identity-association', *args,
                                          missing='ResourceNotFoundException')
                if described:
                    record = described['association']
                    require(record['associationId'] == association_id and record['clusterName'] == cluster
                            and record['namespace'] == namespace and record['serviceAccount'] == name
                            and record['roleArn'] == arn and not record.get('ownerArn') and not record.get('targetRoleArn'),
                            tr('The current Pod Identity association differs from the deployment plan.'))
                    result.append((association_id, 'delete-pod-identity-association', args))
        else:
            account = self.kube_get('serviceaccount', name, '-n', namespace)
            if account:
                meta = account['metadata']
                actual_role = meta.get('annotations', {}).get('eks.amazonaws.com/role-arn')
                require(actual_role in (None, arn), tr('The current IRSA association differs from the deployment plan.'))
                if actual_role:
                    result.append((meta['uid'], 'irsa', (namespace, name, meta['uid'], meta['resourceVersion'])))
        access = role.get('access')
        args = (*scope, '--principal-arn', arn)
        entry = self.aws.call('eks', 'describe-access-entry', *args, missing='ResourceNotFoundException')
        if entry:
            entry = entry['accessEntry']
            policies = self.aws.call('eks', 'list-associated-access-policies', *args)['associatedAccessPolicies']
            require(access and entry['principalArn'] == arn and entry['clusterName'] == cluster
                    and entry['type'] == 'STANDARD' and not entry.get('kubernetesGroups')
                    and all(row['policyArn'] == access['policyArn'] and row['accessScope']['type'] == 'cluster'
                            for row in policies),
                    tr('The current EKS access entry has permissions outside the deployment plan.'))
            result.append((entry['accessEntryArn'], 'delete-access-entry', args))
        return result

    def security_group(self, item, *, approved=None):
        name, purpose, expected_ids = item
        vpc = self.review['vpc']
        rows = self.aws.call('ec2', 'describe-security-groups', '--filters', f'Name=vpc-id,Values={vpc}',
                             f'Name=group-name,Values={name}')['SecurityGroups']
        if not rows:
            return None
        group = rows[0]
        group_id = group['GroupId']
        require(len(rows) == 1 and group['GroupName'] == name and group['VpcId'] == vpc
                and group['OwnerId'] == self.review['account'] and owns(group, self.review['name'], purpose)
                and (expected_ids is None or group_id in expected_ids),
                tr('The security group does not match the recorded deployment and its ownership tags.'))
        if approved is not None or purpose == 'console-sg':
            interfaces = self.aws.call('ec2', 'describe-network-interfaces', '--filters',
                                       f'Name=group-id,Values={group_id}')['NetworkInterfaces']
            require(all(approved is None and row.get('Attachment', {}).get('InstanceId') == self.console.instance_id
                        for row in interfaces), tr('The security group still has network interfaces attached.'))
        if approved is not None:
            require(approved == group_id, tr('The resource changed after the uninstall preview.'))
            self.aws.call('ec2', 'delete-security-group', '--group-id', group_id, missing='InvalidGroup.NotFound')
        return group_id

    def ssh_key(self, name, *, approved=None):
        rows = self.aws.call('ec2', 'describe-key-pairs', '--include-public-key', '--filters',
                             f'Name=key-name,Values={name}')['KeyPairs']
        if not rows:
            return None
        key = section_directory(self.bundle, 'console') / '.console-ssh-key'
        require(key.is_file() and not key.is_symlink(), tr('The original local SSH key is needed to verify this AWS key pair.'))
        try:
            result = subprocess.run(['ssh-keygen', '-y', '-P', '', '-f', str(key)], capture_output=True,
                                    text=True, timeout=10)
        except subprocess.TimeoutExpired:
            raise CleanupError(tr('The original local SSH public key could not be verified.')) from None
        require(result.returncode == 0, tr('The original local SSH public key could not be verified.'))
        public = result.stdout.split()[:2]
        record = rows[0]
        key_id = record['KeyPairId']
        require(public and len(rows) == 1 and record['KeyName'] == name
                and public == record.get('PublicKey', '').split()[:2],
                tr('The AWS public key does not match the original Console key.'))
        users = instance_ids(self.aws, f'Name=key-name,Values={name}')
        require(not users.difference({self.console.instance_id} if approved is None else set()),
                tr('The SSH key pair is still recorded on a live EC2 instance.'))
        if approved is not None:
            require(approved == key_id, tr('The resource changed after the uninstall preview.'))
            self.aws.call('ec2', 'delete-key-pair', '--key-pair-id', key_id, missing='InvalidKeyPair.NotFound')
        return key_id

    def role_plans(self):
        root = self.bundle / 'deployment-preparation'
        plan = document(root / 'preparation-plan.json')
        receipt = document(root / 'preparation-result.json')
        expected = sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
        require(receipt == {'planSha256': expected, 'status': 'prepared'}
                and all(plan.get(key) == self.review[key] for key in ('account', 'region')),
                tr('The saved IAM plan does not match its preparation result.'))
        eks = isinstance(self.console, EKSConsole)
        versioned = 'version' in plan
        plan = load_policy_files(plan, root)
        if eks:
            require(len(plan['roles']) == 2, tr('The saved EKS IAM plan is incomplete.'))
        roles = []
        for purpose, key, role in zip(('cluster-role', 'console-role'), ('clusterRole', 'consoleRole'), plan['roles']):
            if eks:
                if not role.get('binding') or (
                        not role.get('create') and not any(self.binding_receipt(purpose, kind).is_file()
                                                           for kind in ('namespace', 'serviceaccount'))):
                    continue
            elif not role.get('create') or not role.get('instanceProfile'):
                continue
            name, arn = role['name'], role['arn']
            account = self.review['account']
            if eks:
                binding = role['binding']
                target = binding['cluster']
                context = self.console.identity['context']
                cluster_name = context.rsplit('/', 1)[-1]
                spec = document(section_directory(self.bundle, 'cluster') / 'cluster-request.json')['spec']
                expected_target = (self.console.namespace, 'automq-console') if purpose == 'console-role' else (
                    spec.get('kubernetesNamespace'), spec.get('kubernetesServiceAccount'))
                require(arn == self.review[key] == f'arn:aws:iam::{account}:role/{name}'
                        and owns({'Tags': role['tags']}, self.review['name'], purpose)
                        and target == {'name': cluster_name, 'arn': context}
                        and context == f'arn:aws:eks:{self.review["region"]}:{account}:cluster/{cluster_name}'
                        and (binding['namespace'], binding['serviceAccount']) == expected_target
                        and all(re.fullmatch(r'[a-z0-9][a-z0-9.-]*', value) for value in expected_target)
                        and binding['method'] in ('pod', 'irsa'),
                        tr('The EKS role and its workload do not match the reviewed deployment.'))
                access = plan.get('accessCluster') if purpose == 'console-role' else None
                require(not access or access['name'] == cluster_name and access['arn'] == context,
                        tr('The EKS access entry belongs to a different cluster.'))
                roles.append((purpose, {**role, 'access': access}))
                continue
            require(name == f'automq-setup-{self.review["name"]}-{purpose}'
                    and arn == self.review[key] == f'arn:aws:iam::{account}:role/{name}'
                    and role['instanceProfile'] == {'name': name, 'arn': f'arn:aws:iam::{account}:instance-profile/{name}'},
                    tr('The role and instance profile do not match the reviewed EC2 deployment.'))
            trust = role['trust']
            if not versioned:
                path = (root / trust['file']).resolve()
                require(path.is_relative_to(root.resolve()) and sha256(path.read_bytes()).hexdigest() == trust['sha256'],
                        tr('The original reviewed trust policy could not be verified.'))
                trust = document(path)
            roles.append((purpose, {**role, 'trust': trust}))
        return roles

    def iam_role(self, item, *, approved=None):
        purpose, role = item
        name, arn = role['name'], role['arn']
        deployment = self.review['name']
        profile_plan = role.get('instanceProfile')
        role_result = self.aws.call('iam', 'get-role', '--role-name', name, missing='NoSuchEntity')
        profile_result = self.aws.call('iam', 'get-instance-profile', '--instance-profile-name', name,
                                       missing='NoSuchEntity') if profile_plan else None
        actual = role_result['Role'] if role_result else None
        profile = profile_result['InstanceProfile'] if profile_result else None
        attached = set()
        if actual:
            require(actual['Arn'] == arn and owns(actual, deployment, purpose) and not actual.get('PermissionsBoundary')
                    and policy_document(actual['AssumeRolePolicyDocument']) == role['trust'],
                    tr('The IAM role ownership, trust or permissions boundary differs from the deployment plan.'))
            profiles = self.aws.call('iam', 'list-instance-profiles-for-role', '--role-name', name)['InstanceProfiles']
            require(all(profile_plan and row['Arn'] == profile_plan['arn'] for row in profiles),
                    tr('The IAM role is attached to a different instance profile.'))
            attached = {row['PolicyArn'] for row in self.aws.call(
                'iam', 'list-attached-role-policies', '--role-name', name)['AttachedPolicies']}
            require(not self.aws.call('iam', 'list-role-policies', '--role-name', name)['PolicyNames']
                    and attached.issubset({row['arn'] for row in role['policies']}),
                    tr('The IAM role has permissions that were added outside this deployment.'))
        if profile:
            require(profile['Arn'] == role['instanceProfile']['arn'] and owns(profile, deployment, purpose)
                    and all(row['Arn'] == arn for row in profile['Roles']),
                    tr('The instance profile ownership or its role differs from the deployment plan.'))
        policies = self.owned_policies(role, purpose, attached)
        entries = self.eks_bindings(role) if role.get('binding') else ()
        identity = (actual['RoleId'] if actual else None, profile['InstanceProfileId'] if profile else None,
                    tuple(row['PolicyId'] for row in policies), tuple(item[0] for item in entries))
        if not any(identity):
            return None
        if approved is None:
            return identity
        require(identity == approved, tr('The resource changed after the uninstall preview.'))
        if role.get('binding'):
            self.require_no_role_pods(role['binding'])
            for _, command, arguments in entries:
                if command == 'irsa':
                    namespace, name, uid, revision = arguments
                    data = json.dumps([
                        {'op': 'test', 'path': '/metadata/uid', 'value': uid},
                        {'op': 'test', 'path': '/metadata/resourceVersion', 'value': revision},
                        {'op': 'remove', 'path': '/metadata/annotations/eks.amazonaws.com~1role-arn'},
                    ])
                    self.kube('-n', namespace, 'patch', 'serviceaccount', name, '--type=json', '-p', data, '-o', 'json')
                else:
                    self.aws.call('eks', command, *arguments, missing='ResourceNotFoundException')
            require(not self.eks_bindings(role), tr('EKS still reports a role binding. Rerun uninstall after it disappears.'))
        if profile:
            self.require_idle_profile(profile['Arn'])
            if profile['Roles']:
                self.aws.call('iam', 'remove-role-from-instance-profile', '--instance-profile-name', name, '--role-name', name)
            self.aws.call('iam', 'delete-instance-profile', '--instance-profile-name', name, missing='NoSuchEntity')
        if actual:
            for policy in sorted(attached):
                self.aws.call('iam', 'detach-role-policy', '--role-name', name, '--policy-arn', policy)
            self.aws.call('iam', 'delete-role', '--role-name', name, missing='NoSuchEntity')
        for row in policies:
            # IAM rejects deletion if the policy is in use or has additional versions.
            self.aws.call('iam', 'delete-policy', '--policy-arn', row['Arn'], missing='NoSuchEntity')
        return identity

    def owned_policies(self, role, purpose, attached):
        policies = []
        for row in role['policies']:
            arn = row['arn']
            result = self.aws.call('iam', 'get-policy', '--policy-arn', arn, missing='NoSuchEntity')
            if not result:
                require(arn not in attached, tr('A policy attached to the role could not be verified.'))
                continue
            policy = result['Policy']
            tags = self.aws.call('iam', 'list-policy-tags', '--policy-arn', arn)['Tags']
            require(owns({'Tags': tags}, self.review['name'], purpose) and policy['Arn'] == arn
                    and policy['AttachmentCount'] == int(arn in attached) and policy['PermissionsBoundaryUsageCount'] == 0,
                    tr('A managed policy is in use elsewhere or its ownership could not be verified.'))
            versions = self.aws.call('iam', 'list-policy-versions', '--policy-arn', arn)['Versions']
            require(len(versions) == 1 and versions[0]['VersionId'] == 'v1',
                    tr('A managed policy has versions that were added outside this deployment.'))
            if isinstance(row.get('document'), dict):
                version = self.aws.call('iam', 'get-policy-version', '--policy-arn', arn, '--version-id', 'v1')
                require(policy_document(version['PolicyVersion']['Document']) == row['document'],
                        tr('The managed policy differs from the reviewed policy document.'))
            policies.append(policy)
        return policies

    def enabled_regions(self):
        regions = [row['RegionName'] for row in self.aws.call('ec2', 'describe-regions')['Regions']]
        require(self.review['region'] in regions, tr('The enabled AWS Regions could not be verified.'))
        return regions

    def require_idle_profile(self, arn):
        regions = self.enabled_regions()
        with ThreadPoolExecutor(max_workers=6) as pool:
            users = list(pool.map(lambda region: instance_ids(AWS(region), f'Name=iam-instance-profile.arn,Values={arn}'), regions))
        require(not any(users), tr('The instance profile is still attached to a live EC2 instance.'))

    def hosted_zone(self, file, *, approved=None):
        review = self.review
        saved = document(file)
        zone_id = saved['hostedZoneId']
        zone_name = f'{review["name"]}.automq.internal'
        require(re.fullmatch(r'Z[A-Z0-9]+', zone_id) and zone_id == (review.get('dnsZone') or '').removeprefix('/hostedzone/')
                and all(saved[key] == review[key] for key in ('account', 'region'))
                and saved['vpcId'] == review['vpc'] and saved['domain'] == zone_name,
                tr('The hosted zone creation record does not match this deployment.'))
        result = self.aws.call('route53', 'get-hosted-zone', '--id', zone_id, missing='NoSuchHostedZone')
        if result is None:
            return None
        zone = result['HostedZone']
        tags = self.aws.call('route53', 'list-tags-for-resource', '--resource-type', 'hostedzone',
                             '--resource-id', zone_id)['ResourceTagSet']
        require(zone['Id'].removeprefix('/hostedzone/') == zone_id and zone['Name'].rstrip('.') == zone_name
                and zone['CallerReference'] == file.stem and zone['Config']['PrivateZone'] is True
                and owns(tags, review['name'], 'private-dns')
                and result['VPCs'] == [{'VPCId': review['vpc'], 'VPCRegion': review['region']}],
                tr('The hosted zone ownership or VPC associations differ from the creation record.'))
        authorizations = self.aws.call('route53', 'list-vpc-association-authorizations', '--hosted-zone-id', zone_id)['VPCs']
        require(not authorizations, tr('The hosted zone has pending VPC association authorizations.'))
        if approved is None:
            try:
                run_command(['aws', 'route53globalresolver', 'list-hosted-zone-associations',
                             '--generate-cli-skeleton', 'input'], timeout=10)
            except (CleanupError, OSError, subprocess.SubprocessError):
                raise CleanupError(tr('The local AWS CLI cannot check Route 53 Global Resolver associations.')) from None
        if approved is not None:
            require(approved == zone_id, tr('The resource changed after the uninstall preview.'))
            records = self.aws.call('route53', 'list-resource-record-sets', '--hosted-zone-id', zone_id)['ResourceRecordSets']
            require(all(row['Type'] in ('SOA', 'NS') and row['Name'].rstrip('.') == zone_name for row in records),
                    tr('The hosted zone still has DNS records beyond the defaults.'))
            self.require_unshared_zone(zone_id)
            self.aws.call('route53', 'delete-hosted-zone', '--id', zone_id, missing='NoSuchHostedZone')
        return zone_id

    def require_unshared_zone(self, zone_id):
        zone_arn = f'arn:aws:route53:::hostedzone/{zone_id}'

        def profile_uses_zone(region):
            aws = AWS(region)
            for profile in aws.call('route53profiles', 'list-profiles').get('ProfileSummaries', []):
                result = aws.call('route53profiles', 'list-profile-resource-associations', '--profile-id', profile['Id'],
                                  '--resource-arn', zone_arn)
                if result.get('ProfileResourceAssociations'):
                    return True
            return False

        regions = self.enabled_regions()
        with ThreadPoolExecutor(max_workers=6) as pool:
            used_by_profiles = any(pool.map(profile_uses_zone, regions))
        require(not used_by_profiles, tr('The hosted zone is associated with a Route 53 Profile.'))
        resolver = AWS('us-east-2').call('route53globalresolver', 'list-hosted-zone-associations')
        require(not any(row['hostedZoneId'].removeprefix('/hostedzone/') == zone_id
                        for row in resolver.get('hostedZoneAssociations', [])),
                tr('The hosted zone is associated with Route 53 Global Resolver.'))
