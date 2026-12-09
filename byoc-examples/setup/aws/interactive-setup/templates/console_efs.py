"""Prepare the reviewed Console EFS volume on the deployment machine."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from readiness_wait import Observation, Policy, State, stderr_progress, wait


PLAN = 'console-efs-plan.json'
SCRIPT = 'console-efs.py'
RECEIPT = 'console-efs-result.json'
PV = 'console-efs-pv.json'
FILE_SYSTEM = r'fs-(?:[0-9a-f]{8}|[0-9a-f]{17})'
ACCESS_POINT = r'fsap-(?:[0-9a-f]{8}|[0-9a-f]{17})'
SECURITY_GROUP = r'sg-(?:[0-9a-f]{8}|[0-9a-f]{17})'
SQLITE_JOURNAL = 'journal_mode=delete&busy_timeout=30000'
UID = 1000


class EFSError(RuntimeError):
    def __init__(self, message, *values):
        super().__init__(message.format(*values) if values else message)
        self.message = message
        self.values = values


def require(condition, message, *values):
    if not condition:
        raise EFSError(message, *values)


def save(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode='w') as temp:
        tmp = Path(temp.name)
        try:
            json.dump(value, temp, indent=2)
            temp.write('\n')
            temp.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def standalone_source():
    # Keep the exported helper self-contained for handoff, using the same
    # polling implementation as the in-process EFS workflow.
    source = Path(__file__).read_text()
    wait_source = Path(__file__).parents[1].joinpath('readiness_wait.py').read_text()
    return source.replace('from readiness_wait import Observation, Policy, State, stderr_progress, wait', wait_source, 1)


def wait_for(call, read, message):
    def probe(budget):
        def bounded(service, action, *args):
            return call(service, action, *args, timeout=budget.timeout())
        result = read(bounded)
        return Observation(State.PENDING) if result is None else Observation(State.READY, result)

    outcome = wait(probe, Policy(480, 5, 30),
                   on_progress=lambda value: stderr_progress('EFS readiness', value))
    require(outcome.state is State.READY, message)
    return outcome.last.value

def encrypted_regional_file_system(fs, account):
    return (fs.get('OwnerId') == account and fs.get('Encrypted')
            and not fs.get('AvailabilityZoneName') and not fs.get('AvailabilityZoneId'))


def meets_provisioned_throughput(fs, throughput):
    return (fs.get('ThroughputMode') == 'provisioned'
            and fs.get('ProvisionedThroughputInMibps', 0) >= throughput)


def access_point_is_usable(point):
    path = point.get('RootDirectory', {}).get('Path', '')
    identity = point.get('PosixUser', {})
    return path.startswith('/') and path != '/' and identity.get('Uid') == UID and identity.get('Gid') == UID


def same_fs(plan, read, identifier, *, pending=False, token=None):
    rows = read('efs', 'describe-file-systems', '--file-system-id', identifier)['FileSystems']
    require(len(rows) == 1, 'The selected EFS file system could not be verified.')
    fs = rows[0]
    require(fs['FileSystemId'] == identifier and encrypted_regional_file_system(fs, plan['account']),
            'Use an encrypted Regional EFS file system in the reviewed AWS account.')
    if token:
        require(fs.get('CreationToken') == token and tagged(fs, plan),
                'The EFS file system does not match the reviewed Console deployment.')
    if pending and fs['LifeCycleState'] == 'creating':
        return None
    require(fs['LifeCycleState'] == 'available', 'The selected EFS file system is unavailable.')
    if plan.get('purpose') == 'kafka-wal-efs':
        require(meets_provisioned_throughput(fs, plan['throughput']),
                'Kafka EFS WAL needs at least {0} MiB/s of provisioned throughput.', plan['throughput'])
    return fs


def same_access_point(read, identifier, fs, *, pending=False, owned_path=None, plan=None):
    rows = read('efs', 'describe-access-points', '--access-point-id', identifier)['AccessPoints']
    require(len(rows) == 1 and rows[0]['FileSystemId'] == fs,
            'The selected EFS Access Point belongs to a different file system.')
    ap = rows[0]
    require(ap['AccessPointId'] == identifier and access_point_is_usable(ap),
            'Use a dedicated EFS Access Point with a non-root directory and POSIX UID/GID 1000.')
    if owned_path:
        require(ap['RootDirectory']['Path'] == owned_path and tagged(ap, plan), 'The Console EFS Access Point ownership changed.')
    if pending and ap['LifeCycleState'] == 'creating':
        return None
    require(ap['LifeCycleState'] == 'available', 'The selected EFS Access Point is unavailable.')
    return ap


def targets(read, fs):
    return read('efs', 'describe-mount-targets', '--file-system-id', fs)['MountTargets']


def check_targets(plan, rows, *, group=None, read=None, pending=False):
    needed = {subnet['zone']: subnet['id'] for subnet in plan['subnets']}
    require(all(row.get('VpcId') == plan['vpc'] for row in rows),
            'The EFS mount targets must belong to the deployment VPC.')
    by_zone = {row['AvailabilityZoneName']: row for row in rows}
    if group:
        for zone, row in by_zone.items():
            mismatch = 'A Console EFS mount target differs from the reviewed subnet or security group.'
            require(needed.get(zone) == row['SubnetId'], mismatch)
            if row['LifeCycleState'] == 'available':
                groups = read('efs', 'describe-mount-target-security-groups', '--mount-target-id', row['MountTargetId'])
                require(groups['SecurityGroups'] == [group], mismatch)
    if pending and any(zone not in by_zone or by_zone[zone]['LifeCycleState'] == 'creating' for zone in needed):
        return None
    missing = [zone for zone in needed if zone not in by_zone or by_zone[zone]['LifeCycleState'] != 'available']
    require(not missing, 'EFS needs an available mount target in each selected availability zone. Missing: {0}', ', '.join(missing))
    return rows


def check_existing(plan, read):
    same_fs(plan, read, plan['fileSystemId'])
    same_access_point(read, plan['accessPointId'], plan['fileSystemId'])
    check_targets(plan, targets(read, plan['fileSystemId']))


def tags(plan):
    purpose = plan.get('purpose', 'console-efs')
    return [{'Key': key, 'Value': value} for key, value in {
        'Name': f'automq-setup-{plan["name"]}-{purpose}',
        'automq-origin': 'setup-command', 'automq-deployment': plan['name'], 'automq-purpose': purpose,
    }.items()]


def tagged(resource, plan):
    return all(tag in resource.get('Tags', []) for tag in tags(plan))


def resource_token(plan, digest):
    prefix = 'automq-kafka-wal' if plan.get('purpose') == 'kafka-wal-efs' else 'automq-console'
    return f'{prefix}-{digest[:32]}'


def access_point_path(plan):
    prefix = '/automq-kafka-wal/' if plan.get('purpose') == 'kafka-wal-efs' else '/automq-console/'
    return prefix + plan['name']


def cli(region):
    def call(service, action, *arguments, acceptable=(), timeout=80):
        result = subprocess.run(
            ['aws', service, action, '--region', region, '--output', 'json', '--no-cli-pager',
             '--cli-connect-timeout', '10', '--cli-read-timeout', '30', *arguments],
            text=True, capture_output=True, timeout=timeout, env={**os.environ, 'AWS_CLI_AUTO_PROMPT': 'off'},
        )
        if result.returncode:
            code = re.search(r'\(([A-Za-z0-9._-]+)\) when calling', result.stderr)
            if code and code[1] in acceptable:
                return {}
            raise EFSError(f'AWS {service} {action} failed' + (f' ({code[1]}).' if code else '.')
                           + ' Check the AWS identity and the reviewed Console EFS settings, then retry.')
        return json.loads(result.stdout) if result.stdout.strip() else {}
    return call


def ensure_group(plan, call, source):
    name = tags(plan)[0]['Value']
    call('ec2', 'create-security-group', '--group-name', name, '--vpc-id', plan['vpc'],
         '--description', 'Dedicated AutoMQ EFS mount target security group',
         '--tag-specifications', json.dumps([{'ResourceType': 'security-group', 'Tags': tags(plan)}]),
         acceptable=('InvalidGroup.Duplicate',))
    rows = call('ec2', 'describe-security-groups', '--filters', f'Name=vpc-id,Values={plan["vpc"]}',
                f'Name=group-name,Values={name}')['SecurityGroups']
    require(len(rows) == 1 and tagged(rows[0], plan), 'The EFS mount target security group is not owned by this deployment.')
    group = rows[0]['GroupId']
    require(group != source, 'The EFS mount targets need their own security group.')
    rules = [{'IpProtocol': 'tcp', 'FromPort': 2049, 'ToPort': 2049, 'UserIdGroupPairs': [{'GroupId': source}]}]
    call('ec2', 'authorize-security-group-ingress', '--group-id', group, '--ip-permissions', json.dumps(rules),
         acceptable=('InvalidPermission.Duplicate',))
    return group


def create(plan, call, digest, source):
    require(isinstance(source, str) and re.fullmatch(SECURITY_GROUP, source),
            'Provide the reviewed Console client security group for the EFS mount targets.')
    groups = call('ec2', 'describe-security-groups', '--group-ids', source)['SecurityGroups']
    require(len(groups) == 1 and groups[0]['VpcId'] == plan['vpc'], 'The Console client security group is outside its VPC.')
    group = ensure_group(plan, call, source)
    purpose = plan.get('purpose', 'console-efs')
    token = resource_token(plan, digest)
    throughput = ('--throughput-mode', 'provisioned', '--provisioned-throughput-in-mibps',
                  str(plan['throughput'])) if purpose == 'kafka-wal-efs' else ()
    fs = call('efs', 'create-file-system', '--creation-token', token, '--encrypted', '--performance-mode',
              'generalPurpose', *throughput, '--tags', json.dumps(tags(plan)), acceptable=('FileSystemAlreadyExists',))
    if not fs:
        rows = call('efs', 'describe-file-systems', '--creation-token', token)['FileSystems']
        require(len(rows) == 1, 'Could not identify the Console EFS file system for this deployment.')
        fs, = rows
    identifier = fs['FileSystemId']
    wait_for(call, lambda read: same_fs(plan, read, identifier, pending=True, token=token),
             'The Console EFS file system is still being prepared. Rerun the same installation to resume.')
    rows = targets(call, identifier)
    if rows:
        check_targets(plan, rows, group=group, read=call, pending=True)
    existing = {row['AvailabilityZoneName'] for row in rows}
    for subnet in plan['subnets']:
        if subnet['zone'] not in existing:
            call('efs', 'create-mount-target', '--file-system-id', identifier, '--subnet-id', subnet['id'],
                 '--security-groups', group, acceptable=('MountTargetConflict',))
    wait_for(call, lambda read: check_targets(plan, targets(read, identifier), group=group, read=read, pending=True),
             'The Console EFS mount targets are still being prepared. Rerun the same installation to resume.')
    path = access_point_path(plan)
    point = call('efs', 'create-access-point', '--file-system-id', identifier, '--client-token', token,
                 '--posix-user', f'Uid={UID},Gid={UID}', '--root-directory',
                 json.dumps({'Path': path, 'CreationInfo': {'OwnerUid': UID, 'OwnerGid': UID, 'Permissions': '0700'}}),
                 '--tags', json.dumps(tags(plan)), acceptable=('AccessPointAlreadyExists',))
    if not point:
        matches = [row for row in call('efs', 'describe-access-points', '--file-system-id', identifier)['AccessPoints']
                   if row['ClientToken'] == token]
        require(len(matches) == 1, 'Could not identify the EFS Access Point for this Console deployment.')
        point, = matches
    point_id = point['AccessPointId']
    wait_for(call, lambda read: same_access_point(read, point_id, identifier, pending=True, owned_path=path, plan=plan),
             'The Console EFS Access Point is still being prepared. Rerun installation to resume.')
    return identifier, point_id


def persistent_volume(name, namespace, fs, point):
    return {'apiVersion': 'v1', 'kind': 'PersistentVolume', 'metadata': {'name': name},
            'spec': {'capacity': {'storage': '20Gi'}, 'volumeMode': 'Filesystem',
                     'accessModes': ['ReadWriteMany'], 'persistentVolumeReclaimPolicy': 'Retain',
                     'storageClassName': '', 'mountOptions': ['tls'],
                     'claimRef': {'namespace': namespace, 'name': 'automq-console'},
                     'csi': {'driver': 'efs.csi.aws.com', 'volumeHandle': f'{fs}::{point}'}}}


def prepare(plan_path, group=None, namespace=None, volume=None):
    raw = plan_path.read_bytes()
    plan = json.loads(raw)
    require(plan['source'] in ('create', 'existing'), 'The reviewed Console EFS plan has an unknown provisioning mode.')
    call = cli(plan['region'])
    require(call('sts', 'get-caller-identity')['Account'] == plan['account'],
            'Use the AWS profile for the reviewed Console EFS deployment.')
    digest = hashlib.sha256(raw).hexdigest()
    path = plan_path.parent / RECEIPT
    prior = json.loads(path.read_text()) if path.exists() else None
    if prior:
        require(prior.get('planSha256') == digest, 'The saved EFS receipt does not match this Console plan.')
    if plan['source'] == 'existing':
        check_existing(plan, call)
        fs, point = plan['fileSystemId'], plan['accessPointId']
    else:
        fs, point = create(plan, call, digest, group or plan.get('securityGroup'))
    receipt = {'planSha256': digest, 'fileSystemId': fs, 'accessPointId': point}
    require(not prior or prior == receipt, 'The EFS resources changed after this deployment was first prepared.')
    save(path, receipt)
    if namespace and volume:
        save(plan_path.parent / PV, persistent_volume(volume, namespace, fs, point))


def main():
    command = argparse.ArgumentParser(description=__doc__)
    command.add_argument('plan', type=Path)
    command.add_argument('--client-security-group')
    command.add_argument('--namespace')
    command.add_argument('--volume-name')
    args = command.parse_args()
    try:
        prepare(args.plan, args.client_security_group, args.namespace, args.volume_name)
    except (EFSError, OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError) as error:
        command.exit(1, f'Console EFS: {error}\n')


if __name__ == '__main__':
    main()
