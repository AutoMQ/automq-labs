"""Verify and remove storage created for one deployment after its workloads stop."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import tempfile
import time

from cleanup import document, require
from i18n import tr
from templates.console_efs import (ACCESS_POINT, FILE_SYSTEM, PLAN, RECEIPT, SECURITY_GROUP,
                                   access_point_path, resource_token, tagged, tags)


@dataclass(frozen=True)
class ConsoleEfs:
    file_system: str
    access_point: str | None
    mount_targets: tuple[str, ...]
    security_group: str | None
    file_system_exists: bool


def _wait_for_absence(read, message):
    deadline = time.monotonic() + 300
    while read():
        require(time.monotonic() < deadline, message)
        time.sleep(3)


def inspect_console_efs(aws, install, review):
    return inspect_owned_efs(aws, install, review['consoleStorage'], review)


def inspect_owned_efs(aws, install, expected, review):
    plan_path = install / PLAN
    saved = document(install / RECEIPT)
    plan = document(plan_path)
    digest = sha256(plan_path.read_bytes()).hexdigest()
    fs_id, point_id = saved['fileSystemId'], saved['accessPointId']
    mismatch = tr('The Console EFS resources do not match their installation plan and receipt.')
    require(not plan_path.is_symlink() and not (install / RECEIPT).is_symlink()
            and plan == expected and plan['source'] == 'create'
            and all(plan[key] == review[key] for key in ('name', 'account', 'region', 'vpc'))
            and saved['planSha256'] == digest and re.fullmatch(FILE_SYSTEM, fs_id)
            and re.fullmatch(ACCESS_POINT, point_id), mismatch)

    group_name = tags(plan)[0]['Value']
    groups = aws.call('ec2', 'describe-security-groups', '--filters', f'Name=vpc-id,Values={plan["vpc"]}',
                      f'Name=group-name,Values={group_name}')['SecurityGroups']
    group_id = None
    if groups:
        require(len(groups) == 1, mismatch)
        group = groups[0]
        group_id = group['GroupId']
        require(re.fullmatch(SECURITY_GROUP, group_id) and group['VpcId'] == plan['vpc']
                and group['OwnerId'] == plan['account'] and tagged(group, plan), mismatch)

    rows = console_efs_file_systems(aws, fs_id)
    targets, points = [], []
    if rows:
        token = resource_token(plan, digest)
        require(len(rows) == 1 and rows[0]['FileSystemId'] == fs_id and rows[0]['OwnerId'] == plan['account']
                and rows[0]['CreationToken'] == token and tagged(rows[0], plan)
                and rows[0]['LifeCycleState'] in ('available', 'deleting'), mismatch)
        points = console_efs_access_points(aws, fs_id)
        require(len(points) <= 1 and all(
            row['AccessPointId'] == point_id and row['FileSystemId'] == fs_id
            and row['OwnerId'] == plan['account'] and row['ClientToken'] == token and tagged(row, plan)
            and row['RootDirectory']['Path'] == access_point_path(plan)
            and row['LifeCycleState'] in ('available', 'deleting') for row in points),
            tr('The Console EFS file system has an unverified access point.'))
        targets = console_efs_mount_targets(aws, fs_id)
        subnets = {subnet['zone']: subnet['id'] for subnet in plan['subnets']}
        for row in targets:
            require(row['FileSystemId'] == fs_id and row['OwnerId'] == plan['account'] and row['VpcId'] == plan['vpc']
                    and subnets.get(row['AvailabilityZoneName']) == row['SubnetId']
                    and row['LifeCycleState'] in ('available', 'deleting'),
                    tr('A Console EFS mount target does not match a reviewed subnet.'))
            if row['LifeCycleState'] == 'available':
                result = aws.call('efs', 'describe-mount-target-security-groups', '--mount-target-id', row['MountTargetId'])
                require(group_id and result['SecurityGroups'] == [group_id],
                        tr('A Console EFS mount target uses a different security group.'))
    if group_id:
        interfaces = aws.call('ec2', 'describe-network-interfaces', '--filters',
                              f'Name=group-id,Values={group_id}')['NetworkInterfaces']
        target_interfaces = {row['NetworkInterfaceId'] for row in targets}
        require(all(row['NetworkInterfaceId'] in target_interfaces for row in interfaces),
                tr('An unrelated network interface uses the Console EFS security group.'))
    if rows or group_id:
        return ConsoleEfs(fs_id, point_id if points else None, tuple(sorted(row['MountTargetId'] for row in targets)),
                          group_id, bool(rows))
    return None


def console_efs_file_systems(aws, fs_id):
    data = aws.call('efs', 'describe-file-systems', '--file-system-id', fs_id, missing='FileSystemNotFound') or {}
    return [row for row in data.get('FileSystems', []) if row['LifeCycleState'] != 'deleted']


def console_efs_access_points(aws, fs_id):
    data = aws.call('efs', 'describe-access-points', '--file-system-id', fs_id, missing='FileSystemNotFound') or {}
    return [row for row in data.get('AccessPoints', []) if row['LifeCycleState'] != 'deleted']


def console_efs_mount_targets(aws, fs_id):
    data = aws.call('efs', 'describe-mount-targets', '--file-system-id', fs_id, missing='FileSystemNotFound') or {}
    return [row for row in data.get('MountTargets', []) if row['LifeCycleState'] != 'deleted']


def delete_console_efs(aws, scope):
    if scope.access_point:
        points = console_efs_access_points(aws, scope.file_system)
        require(all(row['AccessPointId'] == scope.access_point for row in points),
                tr('The Console EFS file system has an unverified access point.'))
        if points and points[0]['LifeCycleState'] != 'deleting':
            aws.call('efs', 'delete-access-point', '--access-point-id', scope.access_point, missing='AccessPointNotFound')
        _wait_for_absence(lambda: console_efs_access_points(aws, scope.file_system),
                          tr('Console EFS access point deletion is still in progress. Rerun uninstall to resume.'))
    if scope.file_system_exists:
        targets = console_efs_mount_targets(aws, scope.file_system)
        require(all(row['MountTargetId'] in scope.mount_targets for row in targets),
                tr('The resource changed after the uninstall preview.'))
        for row in targets:
            if row['LifeCycleState'] != 'deleting':
                aws.call('efs', 'delete-mount-target', '--mount-target-id', row['MountTargetId'],
                         missing='MountTargetNotFound')
        _wait_for_absence(lambda: console_efs_mount_targets(aws, scope.file_system),
                          tr('Console EFS mount target deletion is still in progress. Rerun uninstall to resume.'))
        require(not console_efs_access_points(aws, scope.file_system),
                tr('The Console EFS file system has an unverified access point.'))
        file_systems = console_efs_file_systems(aws, scope.file_system)
        if file_systems and file_systems[0]['LifeCycleState'] != 'deleting':
            aws.call('efs', 'delete-file-system', '--file-system-id', scope.file_system, missing='FileSystemNotFound')
        _wait_for_absence(lambda: console_efs_file_systems(aws, scope.file_system),
                          tr('Console EFS file system deletion is still in progress. Rerun uninstall to resume.'))
    if scope.security_group:
        aws.call('ec2', 'delete-security-group', '--group-id', scope.security_group, missing='InvalidGroup.NotFound')


def inspect_bucket(aws, name, account, region, expected_tags):
    args = ('--bucket', name, '--expected-bucket-owner', account)
    result = aws.call('s3api', 'get-bucket-tagging', *args, missing='NoSuchBucket')
    if result is None:
        return None
    tags = {item['Key']: item['Value'] for item in result['TagSet']}
    require(all(tags.get(key) == value for key, value in expected_tags.items()),
            tr('The S3 bucket tags do not identify this deployment.'))
    location = aws.call('s3api', 'get-bucket-location', *args)['LocationConstraint']
    location = 'eu-west-1' if location == 'EU' else location or 'us-east-1'
    require(location == region, tr('The S3 bucket Region differs from the reviewed deployment.'))
    return name


def _s3_response(value, operation, *, allow_empty=False):
    # AWS CLI suppresses the empty JSON object returned for an unversioned bucket
    # and for a successful quiet DeleteObjects request. Other reads need a map.
    if value is None and allow_empty:
        return {}
    require(isinstance(value, dict), tr('AWS returned an invalid S3 response for {0}. Check the bucket and rerun uninstall.', operation))
    return value


def _s3_items(value, key, operation, fields):
    items = value.get(key, [])
    require(isinstance(items, list) and all(
        isinstance(item, dict) and all(isinstance(item.get(field), str) and item[field] for field in fields)
        for item in items), tr('AWS returned an invalid S3 response for {0}. Check the bucket and rerun uninstall.', operation))
    return items


def delete_bucket(aws, name, account):
    args = ('--bucket', name, '--expected-bucket-owner', account)
    deadline = time.monotonic() + 300
    while True:
        response = _s3_response(aws.call('s3api', 'list-multipart-uploads', *args, '--no-paginate'), 'list-multipart-uploads')
        uploads = _s3_items(response, 'Uploads', 'list-multipart-uploads', ('Key', 'UploadId'))
        if not uploads:
            break
        for upload in uploads:
            require(time.monotonic() < deadline, tr('S3 bucket cleanup is still in progress. Rerun uninstall to resume.'))
            aws.call('s3api', 'abort-multipart-upload', *args, '--key', upload['Key'], '--upload-id', upload['UploadId'],
                     missing='NoSuchUpload')
    response = _s3_response(aws.call('s3api', 'get-bucket-versioning', *args), 'get-bucket-versioning', allow_empty=True)
    require('Status' not in response or response['Status'] in ('Enabled', 'Suspended'),
            tr('AWS returned an invalid S3 response for {0}. Check the bucket and rerun uninstall.', 'get-bucket-versioning'))
    versioned = response.get('Status') in ('Enabled', 'Suspended')
    command = 'list-object-versions' if versioned else 'list-objects-v2'
    while True:
        result = _s3_response(aws.call('s3api', command, *args, '--max-keys', '1000', '--no-paginate'), command)
        fields = ('Key', 'VersionId') if versioned else ('Key',)
        items = (_s3_items(result, 'Versions', command, fields) + _s3_items(result, 'DeleteMarkers', command, fields)
                 if versioned else _s3_items(result, 'Contents', command, fields))
        require(items or not result.get('IsTruncated'),
                tr('AWS returned an invalid S3 response for {0}. Check the bucket and rerun uninstall.', command))
        if not items:
            break
        require(time.monotonic() < deadline, tr('S3 bucket cleanup is still in progress. Rerun uninstall to resume.'))
        objects = [{key: item[key] for key in fields} for item in items]
        # Use a file for the request body so long object keys stay within OS argument limits.
        with tempfile.TemporaryDirectory(prefix='automq-delete-s3-') as temp:
            request = Path(temp) / 'objects.json'
            request.write_text(json.dumps({'Objects': objects, 'Quiet': True}))
            deleted = _s3_response(aws.call('s3api', 'delete-objects', *args, '--delete', f'file://{request}'),
                                   'delete-objects', allow_empty=True)
        require(isinstance(deleted.get('Errors', []), list),
                tr('AWS returned an invalid S3 response for {0}. Check the bucket and rerun uninstall.', 'delete-objects'))
        require(not deleted.get('Errors'), tr('S3 reported that some objects could not be deleted.'))
    aws.call('s3api', 'delete-bucket', *args, missing='NoSuchBucket')
