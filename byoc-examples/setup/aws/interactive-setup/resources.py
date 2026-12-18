"""Resource preparation commands; no automatic cloud mutations."""
import json
import shlex
from i18n import tr
from core import aws_command, tags, write_private, SetupError


def read_aws_list(aws, service, operation, field, *args, required=None, item_type=dict):
    """Keep unreadable inventory different from an empty AWS inventory."""
    result = aws.read(service, operation, *args)
    rows = result.get(field) if isinstance(result, dict) else None
    if not isinstance(rows, list) or any(not isinstance(row, item_type) or any(
        not isinstance(row.get(key), expected) for key, expected in (required or {}).items()
    ) for row in rows):
        raise SetupError(tr('AWS did not return a usable {0} list in {1}. Verify the response with the read-only command, then retry the check.',
                            field, aws.region),
                         details=(aws_command(aws.region, service, operation, *args),))
    return rows


def vm_subnet_coverage(aws, vpcs):
    """Count candidate subnets per AZ. A partial inventory cannot rule out a VPC."""
    result = aws.read('ec2', 'describe-subnets')  # AWS CLI aggregates all pages.
    rows = result.get('Subnets') if isinstance(result, dict) else None
    if not isinstance(rows, list) or result.get('NextToken'):
        return {}
    coverage = {vpc['VpcId']: {} for vpc in vpcs}
    seen = set()
    for row in rows:
        vpc = row.get('VpcId') if isinstance(row, dict) else None
        if not isinstance(vpc, str) or not vpc:
            return {}
        if vpc not in coverage or row.get('Ipv6Native') is True:
            continue
        subnet, zone, free = row.get('SubnetId'), row.get('AvailabilityZone'), row.get('AvailableIpAddressCount')
        if (not all(isinstance(value, str) and value for value in (subnet, zone, row.get('CidrBlock')))
                or subnet in seen or row.get('State') not in ('available', 'pending', 'unavailable')
                or type(free) is not int or free < 0):
            coverage.pop(vpc)  # Unknown, distinct from an empty set of zones.
            continue
        seen.add(subnet)
        if row['State'] == 'available' and free:
            zones = coverage[vpc]
            zones[zone] = zones.get(zone, 0) + 1
    return coverage


def s3_bucket_choices(aws, *, excluded=(), region=None, ui=None):
    from candidate_filter import inventory
    rows = read_aws_list(aws, 's3api', 'list-buckets', 'Buckets', required={'Name': str})
    def reason(row):
        if row['Name'] in excluded:
            return tr('Already used for another bucket purpose')
        if region and row.get('BucketRegion') and row['BucketRegion'] != region:
            return tr('Bucket in another Region')
    choices = (inventory(ui, rows, reason, unknown=lambda row: not row.get('BucketRegion'))
               if ui else [row for row in rows if not reason(row)])
    return sorted(choices, key=lambda row: (not bool(row.get('BucketRegion')), row['Name'])) if region else choices


def script(directory, name, lines, *, failure=None):
    path = directory / name
    program = ['#!/usr/bin/env bash', 'set -euo pipefail', 'umask 077', 'cd -- "$(dirname -- "$0")"']
    if failure:
        report = 'printf "%s\\n" ' + shlex.quote(failure) + ' >&2'
        program.append('trap ' + shlex.quote(report) + ' ERR')
    write_private(path, '\n'.join((*program, *lines)) + '\n')
    return path


def bucket_command(directory, state, *, name=None, purpose='data-bucket', record_ready=False):
    region = state['home']['region']
    name = name or f'automq-setup-{state["name"]}-{state["account"]}-{region}'
    args = ['--bucket', name]
    if region != 'us-east-1': args += ['--create-bucket-configuration', f'LocationConstraint={region}']
    # CreateBucket can succeed against a pre-existing bucket in us-east-1.
    # Check its absence before recording ownership for a later uninstall.
    receipt = {'bucket': name, 'account': state['account'], 'region': region, 'deployment': state['name']}
    saved = f'{purpose}-creation.json'
    ready = f'{purpose}-ready.json'
    probe = aws_command(region, 's3api', 'head-bucket', '--bucket', name)
    verify_account = aws_command(region, 'sts', 'get-caller-identity', '--query', 'Account', '--output', 'text')
    check_receipt = f'[ "$(cat {saved})" = {shlex.quote(json.dumps(receipt))} ] || {{ echo "The saved S3 bucket receipt changed." >&2; exit 1; }}'
    return script(directory, f'prepare-{purpose}.sh', [
        'export AWS_CLI_ERROR_FORMAT=legacy AWS_CLI_AUTO_PROMPT=off',
        f'[ "$({verify_account})" = {shlex.quote(state["account"])} ] || {{ echo "Use the reviewed AWS account." >&2; exit 1; }}',
        *([
            f'if [ -s {ready} ]; then',
            '  ' + check_receipt,
            f'  cmp -s {saved} {ready} || {{ echo "The saved S3 bucket completion record changed." >&2; exit 1; }}',
            f'  {probe} --expected-bucket-owner {shlex.quote(state["account"])}',
            '  exit 0',
            'fi',
        ] if record_ready else []),
        f'if [ -s {saved} ]; then',
        '  ' + check_receipt,
        'else',
        f'  if message=$({probe} 2>&1); then echo "The S3 bucket already exists. Select it as an existing bucket." >&2; exit 1; fi',
        '  case "$message" in *"(404)"*|*"(NoSuchBucket)"*|*"(NotFound)"*) ;; *) printf "%s\\n" "$message" >&2; exit 1 ;; esac',
        '  ' + aws_command(region,'s3api','create-bucket',*args),
        f'  printf "%s\\n" {shlex.quote(json.dumps(receipt))} > {saved}.tmp',
        f'  mv {saved}.tmp {saved}',
        'fi',
        aws_command(region,'s3api','put-bucket-tagging','--bucket',name,'--expected-bucket-owner',state['account'],
                    '--tagging',json.dumps({'TagSet':tags(state['name'],purpose)})),
        aws_command(region,'s3api','put-public-access-block','--bucket',name,'--expected-bucket-owner',state['account'],
                    '--public-access-block-configuration','BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true'),
        aws_command(region,'s3api','put-bucket-encryption','--bucket',name,'--expected-bucket-owner',state['account'],
                    '--server-side-encryption-configuration',json.dumps({'Rules':[{'ApplyServerSideEncryptionByDefault':{'SSEAlgorithm':'AES256'}}]})),
        *([f'cp {saved} {ready}.tmp', f'mv {ready}.tmp {ready}'] if record_ready else [])],
        failure=tr('Could not finish preparing S3 bucket {0} in {1}. A bucket may already exist. Ask its owner to check its Region, tags, public access block and encryption before retrying. After the bucket is ready, refresh the data bucket list in the wizard.', name, region))


def sg_rules(state, filesystem=False):
    cidr = state['vpc']['CidrBlock']
    if filesystem:
        if state.get('deploy_type') == 'K8S' and state.get('efs_node_source') and state['filesystem']['fileSystemType'] == 'EFS_PROVISIONED':
            return [(2049, state['efs_node_source'], 'AutoMQ to file system')]
        ports = [2049] if state['filesystem']['fileSystemType']=='EFS_PROVISIONED' else [22,111,443,635,2049,4045,4046]
        return [(p,cidr,'AutoMQ to file system') for p in ports]
    client_cidrs = state.get('client_cidrs', ['0.0.0.0/0'])
    result = [(r['port'], source, r['protocol']+' client access') for r in state['listeners'] for source in client_cidrs]
    result += [(22,cidr,'Console SSH management'),(9090,cidr,'Metrics collection'),(9102,cidr,'Internal broker communication'),(9103,cidr,'Internal controller communication')]
    if 'anonymous' in state.get('auth',[]): result.append((9093,cidr,'Plaintext controller communication'))
    if state.get('schema'):
        result.extend((8081, source, 'Schema Registry clients') for source in client_cidrs)
    # A client listener and an internal listener can share a port and CIDR.
    unique = {}
    for port, source, purpose in result:
        unique.setdefault((port, source), (port, source, purpose))
    return list(unique.values())


def sg_command(directory, state, purpose, rules):
    region = state['home']['region']; name = f'automq-setup-{state["name"]}-{purpose}'
    spec = [{'ResourceType':'security-group','Tags':[{'Key':'Name','Value':name}]+tags(state['name'],purpose)}]
    create = aws_command(region,'ec2','create-security-group','--group-name',name,'--description',f'AutoMQ {purpose}',
        '--vpc-id',state['vpc']['VpcId'],'--tag-specifications',json.dumps(spec),'--query','GroupId','--output','text')
    lines = ['SETUP_SG_ID=$('+create+')']
    for port,cidr,_ in rules:
        lines.append(aws_command(region,'ec2','authorize-security-group-ingress','--protocol','tcp','--port',str(port),'--cidr',cidr)+' --group-id "$SETUP_SG_ID"')
    lines.append('printf "%s\\n" "$SETUP_SG_ID"')
    return script(directory,f'prepare-{purpose}.sh',lines,
                  failure=tr('Could not finish preparing security group {0} in VPC {1}. The group or some rules may already exist. Ask the network administrator to complete the missing rules before refreshing the security group list in the wizard.',
                             name, state['vpc']['VpcId']))


def validate_sg(group, vpc, rules):
    if group['VpcId'] != vpc:
        raise SetupError(tr('The security group belongs to VPC {0}. Select a security group in deployment VPC {1}.',
                            group['VpcId'], vpc))
    from candidate_filter import coverage
    missing = []
    for port, cidr, purpose in rules:
        if not coverage(group.get('IpPermissions', []), port, cidr)[1]:
            missing.append(tr('TCP {0} from {1} ({2})', port, cidr, purpose))
    if missing:
        raise SetupError('\n'.join((
            tr('Missing inbound rules for the selected security groups. Choose other groups, or ask the network administrator to add these rules and select the groups again.'),
            *missing,
        )))
