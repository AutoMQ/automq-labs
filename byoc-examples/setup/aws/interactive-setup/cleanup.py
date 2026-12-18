#!/usr/bin/env python3
"""Remove the cluster and new Console recorded by one setup bundle."""
import argparse
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from cmp_sign import CREATE_PATH, console_origin, creation_instance_id, public_http_console_origin, service_credentials, signature
from deployment_operation import DeploymentBusy, operation_lock


# This file is also exported as a standalone cleanup entry point.
MARKER = '.bundle-v1'
CLEANUP_ENTRY = 'cleanup-entry.json'


def records_directory(path):
    path = Path(path).expanduser()
    state = path / 'state'
    return state / 'records' if (state / MARKER).is_file() else path


def bundle_root(directory):
    directory = Path(directory)
    if (directory.name == 'records' and directory.parent.name == 'state'
            and (directory.parent / MARKER).is_file()):
        return directory.parent.parent
    return directory


def section_directory(directory, section):
    directory = Path(directory)
    root = bundle_root(directory)
    return root / 'state' / section if root != directory else directory


class CleanupError(Exception):
    pass


@contextmanager
def deployment_operation_lock(directory):
    try:
        with operation_lock(records_directory(directory), legacy_mutation=True):
            yield
    except DeploymentBusy as error:
        raise CleanupError(str(error)) from error


class CMPRequestError(CleanupError):
    def __init__(self, message, retryable=False, *, status=None):
        super().__init__(message)
        self.retryable = retryable
        self.status = status


def document(path):
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise CleanupError(f'{path.name} must contain a JSON object.')
    return value


def require(condition, message):
    if not condition:
        raise CleanupError(message)


def kube_delete_request(path, uid, *, propagation_policy=None):
    require(isinstance(uid, str) and bool(uid), 'Kubernetes deletion requires the reviewed resource UID.')
    options = {'apiVersion': 'v1', 'kind': 'DeleteOptions', 'preconditions': {'uid': uid}}
    if propagation_policy:
        options['propagationPolicy'] = propagation_policy
    return ['delete', '--raw=' + path, '-f', '-'], json.dumps(options)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class CMP:
    def __init__(self, origin, credentials, *, direct=False):
        self.origin, self.credentials = origin, credentials
        handlers = [NoRedirect()]
        if direct or urlsplit(origin).hostname in ('127.0.0.1', 'localhost', '::1'):
            handlers.append(urllib.request.ProxyHandler({}))
        self.client = urllib.request.build_opener(*handlers)

    def request(self, method, path, *, missing_ok=False, timeout=30, payload=None):
        uri, _, query = path.partition('?')
        raw = None
        if payload is not None:
            require(method == 'POST' and not query and re.fullmatch(
                r'/api/v1/instances/kf-[a-z0-9]+/(users|acls|acls/batch:delete)', path),
                'Unexpected verification endpoint.')
            raw = json.dumps(payload, separators=(',', ':')).encode()
        stamp, auth = signature(raw or b'', *self.credentials, datetime.now(timezone.utc), method, uri,
                                canonical_query=query)
        request = urllib.request.Request(self.origin + path, method=method, data=raw,
                                         headers={'Authorization': auth, 'X-automq-date': stamp})
        try:
            if raw is not None:
                request.add_header('Content-Type', 'application/json')
            with self.client.open(request, timeout=timeout) as response:
                if raw is not None and response.status not in (200, 201, 204):
                    raise ValueError()
                body = response.read()
                document = json.loads(body) if body else {}
                if not isinstance(document, dict):
                    raise ValueError()
                return document
        except urllib.error.HTTPError as error:
            try:
                body = json.load(error)
                codes = [body.get('code'), (body.get('error') or {}).get('code')]
                code = next((code for code in codes if isinstance(code, str)), None)
            except (ValueError, TypeError, AttributeError):
                code = None
            if (missing_ok == 'verification-topic' and method == 'GET' and error.code == 404
                    and code == 'Topic.TopicNotFound' and re.fullmatch(
                        r'/api/v1/instances/kf-[a-z0-9]+/topics/[a-zA-Z0-9_-]{22}', path)):
                return None
            if missing_ok is True and error.code == 404 and code == 'Instance.InstanceNotFound':
                return None
            detail = f' ({code})' if code and re.fullmatch(r'[A-Za-z0-9._-]+', code) else ''
            if error.code in (401, 403):
                recovery = ('AutoMQ Console denied this request. Ask the Console administrator to verify that '
                            'the service account for this deployment can read the target and, if deleting it, '
                            'can delete the Kafka cluster.')
            elif method == 'DELETE':
                recovery = ('Console did not confirm the Kafka deletion request. Check the current cluster state '
                            'from the original deployment directory in read-only preview before continuing.')
            else:
                recovery = ('Cleanup could not read the target state from Console. Verify that the Console URL '
                            'belongs to this deployment and that the service account can read it.')
            raise CMPRequestError(f'{recovery}\nTechnical details: CMP {method} {path} returned HTTP {error.code}{detail}.',
                                  error.code in (408, 429) or error.code >= 500, status=error.code) from None
        except ValueError:
            if method == 'DELETE':
                recovery = ('Console did not return a usable deletion result. It may already have accepted the request. '
                            'Run the read-only preview from the original deployment directory to check current state before continuing.')
            else:
                recovery = ('The target address did not return the expected Console response. Open the deployment’s Console '
                            'to verify the address and target, then retry the read-only check.')
            raise CMPRequestError(f'{recovery}\nTechnical details: CMP {method} {path} returned an unreadable response.') from None
        except (OSError, HTTPException):
            if method == 'DELETE':
                recovery = ('The deletion request did not return a result. Console may have accepted it. '
                            'Run the read-only preview from the original deployment directory to check current state '
                            'before continuing.')
            else:
                recovery = ('Cleanup received no response from Console. Verify that this machine can reach this '
                            'deployment\'s Console URL, then run the read-only preview again.')
            raise CMPRequestError(f'{recovery}\nTechnical details: CMP {method} {path} did not complete.',
                                  retryable=True) from None


def run_command(command, *, missing=None, timeout=45, parse_json=True, env=None, input_text=None):
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout,
                            **({'input': input_text} if input_text is not None else {}),
                            **({'env': env} if env is not None else {}))
    if result.returncode:
        code = re.search(r'\(([A-Za-z0-9._-]+)\) when calling', result.stderr)
        if missing and code and code[1] == missing:
            return None
        if (missing == 'NotFound' and command[0] == 'kubectl'
                and 'Error from server (NotFound):' in result.stderr):
            return None
        detail = f' · AWS error code {code[1]}' if code else ''
        tool = command[0]
        if tool == 'aws':
            service, operation = command[1:3]
            target = f'aws {service} {operation}'
            if code and code[1] in ('AccessDenied', 'AccessDeniedException', 'UnauthorizedOperation'):
                iam_service = {'efs': 'elasticfilesystem', 's3api': 's3'}.get(service, service)
                permission = ''.join(part.capitalize() for part in operation.split('-'))
                if service == 's3api':
                    permission = {
                        'list-objects-v2': 'ListBucket',
                        'list-object-versions': 'ListBucketVersions',
                        'list-multipart-uploads': 'ListBucketMultipartUploads',
                        'delete-objects': 'DeleteObject and, for versioned data, s3:DeleteObjectVersion',
                    }.get(operation, permission)
                action = f'{iam_service}:{permission}'
                recovery = (f'AWS denied the {target} request. Run aws sts get-caller-identity with the same '
                            f'AWS CLI configuration and ask the administrator to check {action} for this deployment.')
            elif code and code[1] in ('ExpiredToken', 'ExpiredTokenException'):
                recovery = 'The AWS session expired. Sign in again using the AWS CLI configuration for this deployment.'
            else:
                recovery = (f'The {target} request did not succeed. Use the details below to check the AWS request, '
                            'then verify the resource state in the original deployment preview.')
        else:
            target = tool
            output = result.stderr.lower()
            if 'forbidden' in output or 'unauthorized' in output:
                namespace = command[command.index('--namespace') + 1] if '--namespace' in command else 'automq-console'
                recovery = (f'Kubernetes denied the {tool} request. Ask the platform team to verify access to the '
                            f'recorded EKS cluster and permissions in the {namespace} namespace.')
            elif any(value in output for value in ('unable to connect', 'deadline exceeded', 'connection refused', 'eof')):
                recovery = (f'{tool} could not reach the recorded Kubernetes API. Run the original deployment preview '
                            'from a machine with access to that EKS cluster.')
            else:
                recovery = (f'{tool} could not confirm the EKS Console operation. Ask the platform team to check the '
                            'automq-console release and StatefulSet in the recorded cluster, then run the preview.')
        raise CleanupError(f'{recovery}\nTechnical details: {target} exited with code {result.returncode}{detail}.')
    if not parse_json:
        return result.stdout
    return json.loads(result.stdout) if result.stdout.strip() else None


class AWS:
    def __init__(self, region, *, env=None):
        self.region = region
        self.env = env

    def call(self, service, action, *args, missing=None, timeout=45):
        return run_command(['aws', service, action, '--region', self.region, '--output', 'json',
                         '--no-cli-pager', '--no-cli-auto-prompt', *args], missing=missing, timeout=timeout,
                           **({'env': self.env} if self.env is not None else {}))


def owns(resource, deployment, purpose, *, allow_missing=False):
    tags = {tag['Key']: tag['Value'] for tag in resource.get('Tags', [])}
    expected = {'automq-origin': 'setup-command', 'automq-deployment': deployment, 'automq-purpose': purpose}
    return all(tags.get(key, value if allow_missing else None) == value for key, value in expected.items())


class EC2Console:
    def __init__(self, aws, review, receipt, *, verified_removal=False):
        self.aws, self.review = aws, review
        self.instance_id = receipt['InstanceId']
        self.volume_id = receipt.get('DataVolumeId')
        if review.get('consoleStorage'):
            require(not self.volume_id, 'The EFS Console launch receipt unexpectedly lists a dedicated EBS data volume.')
        require(re.fullmatch(r'i-(?:[a-f0-9]{8}|[a-f0-9]{17})', self.instance_id), 'Invalid Console EC2 instance ID.')
        self.instance = self.describe()
        if self.instance:
            state = self.instance['State']['Name']
            # EC2 can omit ownership fields on a terminated instance that is still visible.
            allow_missing = verified_removal and state == 'terminated'
            vpc = self.instance.get('VpcId', review['vpc'] if allow_missing else None)
            require(self.instance.get('InstanceId') == self.instance_id and vpc == review['vpc'] and
                    owns(self.instance, review['name'], 'console', allow_missing=allow_missing),
                    'The EC2 instance does not match the setup deployment and VPC.')
            if state not in ('shutting-down', 'terminated'):
                mapped = next((mapping['Ebs']['VolumeId'] for mapping in self.instance.get('BlockDeviceMappings', [])
                               if mapping['DeviceName'] == '/dev/sdf'), None)
                if review.get('consoleStorage'):
                    require(not mapped, 'The EFS Console unexpectedly has a dedicated EBS data volume.')
                else:
                    require(mapped and (not self.volume_id or self.volume_id == mapped),
                            'The EC2 data-volume mapping does not match its launch receipt.')
                self.volume_id = mapped
        require(not self.volume_id or re.fullmatch(r'vol-(?:[a-f0-9]{8}|[a-f0-9]{17})', self.volume_id),
                'Invalid Console data-volume ID.')
        self.data_volume = self.volume()
        self.identity = {'kind': 'EC2', 'instanceId': self.instance_id, 'volumeId': self.volume_id}
        self.label = (f'EC2 {self.instance_id}' if self.review.get('consoleStorage') else
                      f'EC2 {self.instance_id} and its dedicated data volume {self.volume_id or "(already absent)"}')

    def describe(self):
        data = self.aws.call('ec2', 'describe-instances', '--instance-ids', self.instance_id,
                             missing='InvalidInstanceID.NotFound') or {}
        rows = [instance for reservation in data.get('Reservations', []) for instance in reservation['Instances']]
        return rows[0] if rows else None

    def volume(self):
        if not self.volume_id:
            return None
        data = self.aws.call('ec2', 'describe-volumes', '--volume-ids', self.volume_id,
                             missing='InvalidVolume.NotFound') or {}
        rows = data.get('Volumes', [])
        if not rows:
            return None
        volume = rows[0]
        require(owns(volume, self.review['name'], 'console-volume') and
                all(attachment['InstanceId'] == self.instance_id for attachment in volume.get('Attachments', [])),
                'The EBS volume does not belong to this Console or is attached to a different instance.')
        return volume

    def shutting_down(self):
        return self.instance is None or self.instance['State']['Name'] in ('shutting-down', 'terminated')

    def removal_state(self):
        if not self.shutting_down():
            return 'live'
        if self.data_volume or self.instance and self.instance['State']['Name'] != 'terminated':
            return 'removing'
        return 'absent'

    def matches_metadata(self, metadata):
        return metadata.get('instanceId') == self.instance_id

    def delete(self, timeout):
        if not self.shutting_down():
            self.aws.call('ec2', 'terminate-instances', '--instance-ids', self.instance_id)
        deadline = time.monotonic() + timeout
        while True:
            instance = self.describe()
            if instance is None or instance['State']['Name'] == 'terminated':
                break
            require(time.monotonic() < deadline, 'EC2 termination is still in progress. Run cleanup again to resume.')
            time.sleep(5)
        while True:
            volume = self.volume()
            if not volume:
                return
            if volume['State'] == 'available' and not volume.get('Attachments'):
                self.aws.call('ec2', 'delete-volume', '--volume-id', self.volume_id, missing='InvalidVolume.NotFound')
                return
            require(time.monotonic() < deadline, 'The Console data volume has not detached. Run cleanup again to resume.')
            time.sleep(5)


class EKSConsole:
    def __init__(self, context, uid, kubeconfig=None, namespace='automq-console'):
        require(re.fullmatch(r'arn:aws:eks:[a-z0-9-]+:\d{12}:cluster/[A-Za-z0-9_-]+', context or '') and
                re.fullmatch(r'[a-f0-9-]{36}', uid), 'Invalid EKS Console installation receipt.')
        if kubeconfig:
            require(kubeconfig.is_file(), 'The bundle kubeconfig is missing. Run access-console.sh on a host with EKS access.')
        config_args = ['--kubeconfig', str(kubeconfig)] if kubeconfig else []
        require(isinstance(namespace, str) and re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', namespace),
                'Invalid EKS Console namespace in the installation record.')
        self.helm = ['helm', *config_args, '--kube-context', context, '--namespace', namespace]
        self.kubectl = ['kubectl', *config_args, '--context', context, '--namespace', namespace]
        self.uid = uid
        self.namespace = namespace
        self.environment = {}
        self.identity = {'kind': 'EKS', 'context': context, 'uid': uid}
        if namespace != 'automq-console':
            self.identity['namespace'] = namespace
        self.label = f'Helm release {namespace}/automq-console in {context}'

    def removal_state(self):
        releases = run_command(self.helm + ['list', '--all', '--filter', '^automq-console$', '--output', 'json'],
                               **self.environment)
        statefulset = run_command(self.kubectl + ['get', 'statefulset', 'automq-console', '--ignore-not-found', '-o', 'json'],
                                  **self.environment)
        if not releases and statefulset is None:
            return 'absent'
        require(releases and statefulset and statefulset['metadata'].get('uid') == self.uid,
                'The EKS Console release does not match its installation receipt.')
        removing = releases[0].get('status') == 'uninstalling' or statefulset['metadata'].get('deletionTimestamp')
        return 'removing' if removing else 'live'

    def matches_metadata(self, metadata):
        return metadata.get('instancePlatform') == 'K8S'

    def delete(self, timeout):
        if self.removal_state() != 'absent':
            run_command(self.helm + ['uninstall', 'automq-console', '--wait', '--timeout', f'{timeout}s'],
                        timeout=timeout + 30, parse_json=False, **self.environment)
            require(self.removal_state() == 'absent', 'The EKS Console release still exists. Run cleanup again to resume.')

    def retained_volumes(self):
        raw = run_command(self.kubectl + ['get', 'pv', '-o', 'json'], timeout=15, **self.environment)
        return [row['metadata']['name'] for row in (raw or {}).get('items', [])
                if row['spec'].get('persistentVolumeReclaimPolicy') == 'Retain'
                and row['spec'].get('claimRef', {}).get('namespace') == self.namespace]


def receipt_instance_id(receipt, requested):
    require(not (receipt / 'create-rejected').is_file(), 'The signed request was rejected. Choose the directory with a successful create response.')
    require(document(receipt / 'request.json') == requested, 'The signed request snapshot differs from this setup bundle.')
    instance_id = creation_instance_id(document(receipt / 'create-response.json'), requested['name'])
    require(instance_id,
            'The create response does not identify the cluster from this setup bundle.')
    return instance_id


def find_receipt(bundle, override, requested=None):
    if override:
        return override
    if requested is None:
        requested = document(section_directory(bundle, 'cluster') / 'cluster-request.json')
    matches = {}
    for path in sorted(bundle.glob('*/create-response.json')):
        try:
            instance_id = receipt_instance_id(path.parent, requested)
        except (CleanupError, OSError, ValueError, KeyError):
            continue
        matches.setdefault(instance_id, path.parent)
    require(matches, 'No successful cluster receipt matches this deployment. Restore its signed request and create-response.json, then retry.')
    require(len(matches) == 1, 'Multiple cluster IDs match this deployment. Provide --receipt with the signed directory for the cluster you intend to delete.')
    return next(iter(matches.values()))


def require_no_other_clusters(cmp, instance_id):
    data = cmp.request('GET', CREATE_PATH)
    rows = data.get('list')
    require(isinstance(rows, list) and type(data.get('total')) is int and data['total'] == len(rows)
            and all(isinstance(row, dict) and isinstance(row.get('instanceId'), str)
                    and row['instanceId'] for row in rows),
            'The Console cluster list was incomplete. Uninstalling Console is blocked until the service account can verify that it manages no other clusters. Ask the Console administrator to check list access, then preview again. Use --cluster-only to retain Console.')
    require(all(row.get('instanceId') == instance_id for row in rows),
            'Console manages other clusters. Use --cluster-only to delete this cluster and keep Console.')
    return not rows


def is_reviewed_public_http_console(directory, review, origin):
    if (review.get('consoleMode') != 'new' or review.get('consoleDeploy') != 'IAAS'
            or (review.get('consoleAccess') or {}).get('mode') != 'public-http'):
        return False
    install = section_directory(directory, 'console')
    receipt = install / 'console-launch.json'
    if not receipt.is_file():
        receipt = install / 'console-installed.json'
    try:
        return origin == public_http_console_origin(document(receipt).get('PublicIp'))
    except (CleanupError, OSError, ValueError):
        return False


def cleanup(args, *, connect=None, emit=print, confirm=None, translate=str.format, prepare_eks=None,
            report_stage=None, prepare_owned=None):
    bundle = records_directory(args.bundle)
    install = section_directory(bundle, 'console')
    review = document(bundle / 'review.json')
    if getattr(args, 'include_created_resources', False):
        require(not args.cluster_only and review.get('consoleMode') == 'new',
                translate('Created-resource cleanup requires the installation record for a dedicated Console.'))
    requested = document(section_directory(bundle, 'cluster') / 'cluster-request.json')
    require(requested['name'] == review['name'],
            'The create response does not identify the cluster from this setup bundle.')
    receipt = find_receipt(bundle, args.receipt, requested)
    instance_id = receipt_instance_id(receipt, requested)
    progress_path = bundle / 'cleanup-progress.json'
    progress = document(progress_path) if progress_path.exists() else {}

    console = None
    if not args.cluster_only and review.get('consoleMode') != 'existing':
        launch = args.console_launch or install / 'console-launch.json'
        if args.console_launch or review.get('consoleDeploy') == 'IAAS' or (install / 'prepare-console-ec2.sh').is_file():
            aws = AWS(review['region'])
            require(aws.call('sts', 'get-caller-identity')['Account'] == review['account'],
                    'The active AWS identity belongs to a different account than this setup bundle.')
            launch_record = document(launch)
            previous_console = progress.get('console')
            previous_volume = previous_console.get('volumeId') if isinstance(previous_console, dict) else None
            volume_id = launch_record.get('DataVolumeId') or previous_volume
            verified_removal = progress == {
                'environmentId': review['environmentId'], 'clusterId': instance_id,
                'console': {'kind': 'EC2', 'instanceId': launch_record['InstanceId'], 'volumeId': volume_id},
            }
            if verified_removal:
                launch_record['DataVolumeId'] = volume_id
            console = EC2Console(aws, review, launch_record, verified_removal=verified_removal)
        elif review.get('consoleDeploy') == 'K8S' or (install / 'install-console-eks.sh').is_file():
            filename = review.get('consoleKubeconfig')
            require(not filename or re.fullmatch(r'eks-[A-Za-z0-9_-]+\.kubeconfig', filename),
                    'Invalid EKS kubeconfig name in the installation receipt.')
            console = EKSConsole(review.get('consoleEksArn'), (install / 'console-eks.uid').read_text().strip(),
                                 (install / filename).resolve() if filename else None,
                                 namespace=review.get('consoleNamespace', 'automq-console'))

    if report_stage:
        report_stage('inspect', instance_id, review)
    if prepare_eks:
        env = prepare_eks(bundle, review, receipt, isinstance(console, EKSConsole))
        if isinstance(console, EKSConsole) and env is not None:
            console.environment = {'env': env}
    checkpoint = {'environmentId': review['environmentId'], 'clusterId': instance_id,
                  'console': console.identity if console else None}
    console_state = console.removal_state() if console else None
    resume_console = console_state in ('absent', 'removing') and progress == checkpoint
    path = CREATE_PATH + '/' + instance_id
    with ExitStack() as connection:
        cluster = cmp = None
        if not resume_console:
            if connect is not None:
                origin = connection.enter_context(connect(bundle, review, receipt))
            else:
                origin = args.console_url or document(receipt / 'create-target.json')['consoleUrl']
            origin = console_origin(origin)
            credentials = service_credentials(section_directory(bundle, 'credentials') / 'cmp-credentials.json')
            cmp = CMP(origin, credentials, direct=is_reviewed_public_http_console(bundle, review, origin))
            metadata = cmp.request('GET', '/api/v1/system/metadata')
            require(all(metadata.get(key) == value for key, value in {
                'provider': 'aws', 'environmentId': review['environmentId'], 'scope': review['account'],
                'region': review['region'], 'vpc': review['vpc'],
            }.items()), 'The reachable Console does not match the deployment environment in review.json. This run stopped before submitting deletion. Verify the Console URL against the AWS account, Region, VPC and environment, then rerun the read-only preview.')
            if console:
                require(console.matches_metadata(metadata), 'The reachable Console does not match its installation receipt. Locate the Console installed by this deployment, restore the original receipt, then rerun the read-only preview.')
                require_no_other_clusters(cmp, instance_id)
            cluster = cmp.request('GET', path, missing_ok=True)
            if cluster is not None:
                require(cluster.get('instanceId') == instance_id and cluster.get('name') == review['name'],
                        'The live Kafka cluster does not match the name and ID in the creation receipt. No deletion was submitted in this run. Find the original signed request and matching create-response.json, then rerun the read-only preview.')

        message = ('Kafka cluster {0} ({1}): delete through Console.' if cluster is not None else
                   'Kafka cluster {0} ({1}) is already absent.')
        emit(translate(message, review['name'], instance_id))
        if console_state == 'absent':
            emit(translate('Console is already absent.'))
        elif console:
            emit(translate('Remove {0} after the Kafka cluster is absent.', console.label))
        else:
            emit(translate('Console will be retained.'))
        storage = review.get('consoleStorage')
        if console and storage and (storage['source'] == 'existing' or not prepare_owned):
            emit(translate('Keep the Console EFS file system, Access Point and mount targets with their recovery records.'))
        changes_pending = cluster is not None or console_state in ('live', 'removing')
        owned = prepare_owned(bundle, review, console, emit, cluster_id=instance_id) if prepare_owned and console else None
        if owned and owned.preview():
            changes_pending = True
        if confirm is not None and changes_pending:
            if isinstance(console, EKSConsole) and not owned:
                emit(translate('The EKS cluster and the Console data volume are kept.'))
            if owned:
                emit(translate('The EKS cluster, shared network resources and existing S3 buckets are kept.')
                     if isinstance(console, EKSConsole) else translate('Shared network resources and existing S3 buckets are kept.'))
            else:
                emit(translate('The AWS network, IAM roles, hosted zones and S3 buckets are kept.'))
        if not args.apply:
            if confirm is not None:
                emit(translate('Preview only. Rerun without --preview to uninstall.'))
            else:
                emit(translate('Preview only. Use --apply to execute these deletions.'))
            return
        if changes_pending and confirm is not None and not confirm(review['name'], instance_id):
            return

        if cmp is not None:
            if cluster is not None:
                if report_stage:
                    report_stage('kafka', instance_id, review)
                if cluster.get('state') != 'Deleting':
                    cmp.request('DELETE', path, missing_ok=True)
                deadline = time.monotonic() + args.timeout
                emit(translate('Waiting for Console to finish deleting the Kafka cluster.'))
                while True:
                    remaining = deadline - time.monotonic()
                    require(remaining > 0, translate(
                        'Console has not confirmed deletion of Kafka cluster {0} within {1} seconds. '
                        'Run uninstall preview from the original deployment folder to check its current state before continuing.',
                        instance_id, args.timeout))
                    try:
                        current = cmp.request('GET', path, missing_ok=True, timeout=min(30, remaining))
                    except CMPRequestError as error:
                        if not error.retryable:
                            raise
                        # A temporary read failure is not proof that the
                        # cluster is gone. Retry only the status query.
                        emit(translate('The Console status check did not complete. Retrying the read-only check.'))
                    else:
                        if current is None:
                            break
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        time.sleep(min(5, remaining))
                emit(translate('Console confirmed that Kafka cluster {0} ({1}) is gone.', review['name'], instance_id))
            if console:
                require(require_no_other_clusters(cmp, instance_id), 'CMP still lists the cluster. Run cleanup again after it disappears.')
                pending = progress_path.with_suffix('.tmp')
                pending.write_text(json.dumps(checkpoint, indent=2) + '\n')
                pending.replace(progress_path)

    if console_state in ('live', 'removing'):
        if report_stage:
            report_stage('console', instance_id, review)
        emit(translate('Uninstalling {0}.', console.label))
        console.delete(args.timeout)
        emit(translate('Console is already absent.'))
        if isinstance(console, EKSConsole) and report_stage and not owned:
            try:
                retained = console.retained_volumes()
            except (CleanupError, OSError, ValueError, subprocess.SubprocessError):
                emit(translate('Console was removed. Check retained data volumes in the target EKS cluster.'))
            else:
                if retained:
                    emit(translate('Retained Console persistent volumes: {0}', ', '.join(retained)))
    if owned and not owned.remove():
        emit(translate('Kafka and Console cleanup finished. Review the remaining resources above, then rerun the uninstall preview from this folder.'))
        return False
    else:
        emit(translate('Cleanup complete.'))


def run_cleanup(args, *, finish=None, **options):
    """Run a read-only preview or a serialized cleanup, optionally with wizard callbacks."""
    require(args.timeout > 0, '--timeout must be positive.')
    if not args.apply:
        cleanup(args, **options)
        return
    with deployment_operation_lock(args.bundle):
        try:
            return cleanup(args, **options)
        finally:
            if finish:
                finish()


def run_exported_cleanup(entry, args):
    launch = document(entry)
    executable = os.environ.get('AUTOMQ_SETUP_EXECUTABLE')
    source = os.environ.get('AUTOMQ_SETUP_SOURCE')
    command = [executable] if executable else ['python3', source] if source else launch['command']
    require(isinstance(command, list) and command and all(isinstance(value, str) and value for value in command),
            'Restore cleanup-entry.json from the original deployment.')
    flags = ['--lang', launch['language'], '--cleanup-from', str(args.bundle), '--cleanup-timeout', str(args.timeout)]
    if not args.apply:
        flags.append('--preview')
    if args.cluster_only:
        flags.append('--cluster-only')
    for flag, value in (('--receipt', args.receipt), ('--console-url', args.console_url),
                        ('--legacy-console-launch', args.console_launch)):
        if value is not None:
            flags.extend((flag, str(value)))
    try:
        return subprocess.call([*command, *flags])
    except FileNotFoundError:
        raise CleanupError('Run with AutoMQ setup installed. Set AUTOMQ_SETUP_EXECUTABLE to the setup executable '
                           'or AUTOMQ_SETUP_SOURCE to the path of setup.py, then run the same cleanup command.') from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', type=Path, default=Path(__file__).resolve().parent, help='Setup output directory')
    parser.add_argument('--receipt', type=Path, help='Signed create directory containing its request and response')
    parser.add_argument('--console-url', help='Override the saved Console origin, including for legacy signed bundles')
    parser.add_argument('--console-launch', type=Path, help='EC2 launch JSON from a legacy bundle')
    parser.add_argument('--cluster-only', action='store_true', help='Delete only the cluster and retain Console')
    parser.add_argument('--apply', action='store_true', help='Execute deletions (default is read-only preview)')
    parser.add_argument('--timeout', type=int, default=900, help='Max seconds for each deletion stage')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        entry = Path(__file__).resolve().with_name(CLEANUP_ENTRY)
        if entry.is_file():
            return run_exported_cleanup(entry, args)
        run_cleanup(args, emit=lambda message: print(message, flush=True))
    except KeyboardInterrupt:
        print('Cleanup interrupted. A deletion already submitted may still be in progress. Keep the original deployment '
              'directory and run the same command without --apply to check current state before continuing.',
              file=sys.stderr)
        return 130
    except CleanupError as error:
        print(error, file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired:
        print('A cleanup command exceeded its wait limit. A request may already be in progress. '
              'Keep the original deployment directory and run the same command without --apply to check '
              'the current resource state before continuing.', file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        print('Cleanup stopped before it could verify the result. From the original deployment directory, check '
              'that review.json, cluster-request.json and the matching signed request and response are readable. '
              'If a local command failed, verify the tools needed for the recorded platform. Run the same command '
              'without --apply to verify the current state before continuing.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
