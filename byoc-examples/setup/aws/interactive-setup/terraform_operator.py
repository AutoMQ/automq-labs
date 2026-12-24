"""Portable, standard-library-only input preparation for a fresh EC2 export."""
import argparse
from hashlib import sha256
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import uuid

BASE = Path(__file__).resolve().parent
TF = BASE / 'terraform'
PRIVATE = BASE / 'secrets'
TLS_FILES = {'certificate_chain': 'server.pem', 'private_key': 'server.key', 'certificate_authority': 'ca.pem'}


class CheckFailed(ValueError):
    # Only constant messages, never provider exceptions or file contents.
    pass


def require(ok, reason):
    if not ok:
        raise CheckFailed(reason)


def read(path):
    require(path.resolve() == path and BASE in path.parents, 'Unexpected path')
    for folder in path.parents:
        info = folder.lstat()
        require(info.st_uid == os.getuid() and not info.st_mode & (0o077 if folder == BASE or
                folder == PRIVATE or PRIVATE in folder.parents else 0o022), 'Unsafe directory')
        if folder == BASE:
            break
    meta = path.lstat()
    private = PRIVATE in path.parents or path.suffix == '.tfplan'
    require(stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid() and meta.st_nlink == 1
            and not meta.st_mode & (0o077 if private else 0o022), 'Unsafe file')
    return path.read_bytes()


def write(path, data):
    if os.path.lexists(path):
        require(read(path) == data, 'Restore the matching original file')
        return
    require(path.parent.resolve() == path.parent, 'Unexpected destination')
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.link(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def checked_files():
    inventory = json.loads(read(PRIVATE / 'inventory.json'))
    require(inventory['version'] == 1 and isinstance(inventory['supplied_key'], bool), 'Unsupported inventory')
    files = inventory['files']
    require({'prepare.py', 'terraform/delivery.json', 'terraform/verification/verification_client.py',
             'secrets/console/runtime.env', 'terraform/kafka/inputs.example.json'} <= files.keys(), 'Incomplete inventory')
    for name, digest in files.items():
        require(not Path(name).is_absolute() and '..' not in Path(name).parts, 'Unexpected filename')
        require(sha256(read(BASE / name)).hexdigest() == digest, 'File mismatch')
    for directory in ('console', 'kafka', 'verification'):
        path = PRIVATE / directory
        require(path.resolve() == path and path.is_dir() and path.stat().st_uid == os.getuid()
                and not path.stat().st_mode & 0o077, 'Unsafe secrets directory')
    for name in files:
        if name.endswith('/main.tf.json'):
            for entry in (BASE / name).parent.iterdir():
                require(not entry.is_symlink() and entry.name != 'terraform.tfstate.d', 'Unexpected stage path')
                if entry.name.endswith(('.tf', '.tf.json', '.tfvars', '.tfvars.json')):
                    require(str(entry.relative_to(BASE)) in files, 'Unexpected Terraform configuration')
    return inventory


def pack(destination, inventory, with_client, with_server_key):
    require(not inventory['supplied_key'] or with_server_key, 'Server key transfer requires explicit approval')
    files = inventory['files']
    destination = Path(os.path.abspath(destination))
    require(destination.resolve() == destination and BASE not in destination.parents, 'Use a new directory')
    for name in files:
        if name.endswith('/main.tf.json'):
            root = (BASE / name).parent
            require(not any(p.name.startswith(('.terraform', 'terraform.tfstate', '.automq-'))
                            or p.suffix in ('.tfplan', '.pub') for p in root.iterdir()), 'Already in use')
    require(not with_client or 'secrets/verification/SSL.json' in files, 'No generated test client')
    destination.mkdir(mode=0o700)
    (destination / 'secrets/verification').mkdir(mode=0o700, parents=True)
    files = dict(files)
    if not with_client:
        files.pop('secrets/verification/SSL.json', None)
    for name in files:
        path = destination / name
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        data = read(BASE / name)
        require(sha256(data).hexdigest() == files[name], 'File changed while copying')
        write(path, data)
    write(destination / 'secrets/inventory.json',
          json.dumps(dict(inventory, files=files), indent=2, sort_keys=True).encode())


def output(stage, name):
    process = subprocess.run(['terraform', '-chdir=' + str(TF / stage), 'output', '-json', name],
                             stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=True)
    return json.loads(process.stdout)


def groups(info):
    result = {}
    if 'retained_data_bucket' in info:
        require(output('data', 'bucket_name') == info['retained_data_bucket']['name'], 'Wrong data bucket')
    for name in info.get('terraform_groups', {}):
        value = output(name, 'group_id')
        require(re.fullmatch(r'sg-(?:[0-9a-f]{8}|[0-9a-f]{17})', value) and value not in result.values(),
                'Wrong security group')
        result[name] = value
    return result


def inputs(info, stage, files, port):
    ids = groups(info)
    roles = info.get('runtime_iam', {}).get('names', {})
    zone = {}
    if info.get('private_zone'):
        zone['zone_id'] = output('dns', 'zone_id')
        require(output('dns', 'zone_name').rstrip('.') == info['private_zone']['name']
                and re.fullmatch('Z[A-Z0-9]+', zone['zone_id']), 'Wrong private zone')
    if stage == 'runtime-iam':
        if info.get('runtime_iam', {}).get('group_output'):
            require('console' in roles and 'cluster-sg' in ids, 'Missing IAM security group')
            return zone
        if 'console' in roles and 'cluster-sg' in ids:
            zone['cluster_group_id'] = ids['cluster-sg']
        require(roles and zone, 'No IAM inputs required')
        return zone
    for part, name in roles.items():
        profile = 'arn:aws:iam::' + info['account'] + ':instance-profile/' + name
        require(output('runtime-iam', part + '_profile') == profile, 'Wrong IAM profile')
    data = json.loads(read(TF / 'kafka/inputs.example.json'))
    for key, field in [('cluster-sg', 'prepared_compute_specs'), ('fs-sg', 'prepared_filesystem')]:
        if key in ids:
            require(data[field]['security_groups'] is None, 'Unexpected security group binding')
            data[field]['security_groups'] = [ids[key]]
    if zone:
        require(data['prepared_compute_specs']['dns_zone'] is None, 'Unexpected private zone binding')
        data['prepared_compute_specs']['dns_zone'] = zone['zone_id']
    feature = data['prepared_features']
    security = feature['security']
    for key, filename in TLS_FILES.items():
        if key in security:
            require('secrets/kafka/' + filename in files, 'Missing TLS file')
            security[key] = read(PRIVATE / 'kafka' / filename).decode()
    if 'secrets/kafka/features.json' in files:
        options = json.loads(read(PRIVATE / 'kafka/features.json'))
        require(set(options) <= {'instance_configs', 'metrics_exporter'}, 'Unexpected settings')
        feature.update(options)
    if info['runtime_delivery'] == 'ssh-stdin-v1':
        require(port and 1024 <= port <= 65535, 'Specify your verified loopback tunnel port')
        data['console_endpoint'] = 'http://127.0.0.1:' + str(port)
    else:
        address = ipaddress.IPv4Address(output('console', 'private_ip'))
        require(not port and address.is_private and not address.is_loopback and not address.is_link_local
                and not address.is_unspecified and not address.is_reserved, 'Check the Console private IP')
        data['console_endpoint'] = 'http://' + str(address) + ':8080'
    return data


def terraform(args, info, files):
    # Only the provider process gets the Console service identity. Never source runtime.env.
    env = dict(os.environ)
    current = json.loads(read(PRIVATE / 'kafka.inputs.json'))
    port = None
    if info['runtime_delivery'] == 'ssh-stdin-v1':
        port = int(current['console_endpoint'].rsplit(':', 1)[-1])
    require(current == inputs(info, 'kafka', files, port), 'Kafka inputs changed')
    if args[0] == 'apply':
        read(TF / 'kafka/review.tfplan')
    runtime = dict(line.split('=', 1) for line in read(PRIVATE / 'console/runtime.env').decode().splitlines())
    for key in ('ACCESS_KEY', 'SECRET_KEY'):
        env['AUTOMQ_BYOC_' + key] = runtime['CONSOLE_INITIAL_' + key]
    os.execvpe('terraform', ['terraform', '-chdir=terraform/kafka', *args], env)


def verify(info, instance_id, cluster_id):
    # Run the shipped client with its own ACLs. Never pass Console credentials to it.
    import runpy
    client = runpy.run_path(str(TF / 'verification/verification_client.py'))
    require(instance_id and output('kafka', 'instance_id') == instance_id, 'Wrong AutoMQ instance')
    endpoints = {}
    for item in output('kafka', 'endpoints'):
        protocol = item['protocol']
        require(protocol not in endpoints, 'Ambiguous listener')
        endpoints[protocol] = item['bootstrap_servers']
    require(set(endpoints) == set(info['listeners']), 'Listener mismatch')
    require(output('kafka', 'instance_id') == instance_id, 'Instance changed')
    target = dict(run_id=uuid.uuid4().hex, cluster_id=cluster_id, endpoints=endpoints)
    client['validate'](target)
    report = PRIVATE / 'verification' / (target['run_id'] + '.json')

    def connect(protocol, servers):
        identity = {}
        if protocol != 'PLAINTEXT':
            path = PRIVATE / 'verification' / (protocol + '.json')
            if not os.path.lexists(path):
                raise client['MissingIdentity']()
            identity = json.loads(read(path))
            # Only the wizard's paired test certificates have a known common issuer.
            if protocol == 'SASL_SSL' and info.get('test_mtls') and 'ca' not in identity:
                identity['ca'] = read(PRIVATE / 'kafka/ca.pem').decode()
        return client['Kafka'](client['settings'](protocol, servers, identity))

    def save(rows):
        with tempfile.NamedTemporaryFile(dir=report.parent, delete=False) as stream:
            stream.write(json.dumps(dict(instance_id=instance_id, target=target, listeners=rows)).encode())
        os.replace(stream.name, report)

    print(report.relative_to(BASE), flush=True)
    save({})
    rows = client['verify'](target, factory=connect, emit=save)
    for protocol, row in rows.items():
        print(protocol, row['status'], row['count'], row['phase'], row['cleanup'])
    return 0 if all(row['status'] == 'passed' and row['cleanup'] == 'clean' for row in rows.values()) else 1


def main():
    os.umask(0o077)
    os.chdir(BASE)
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest='action', required=True)
    copying = commands.add_parser('pack')
    copying.add_argument('destination', type=Path)
    copying.add_argument('--with-client', action='store_true')
    copying.add_argument('--with-server-key', action='store_true')
    commands.add_parser('check')
    commands.add_parser('runtime-iam')
    commands.add_parser('kafka').add_argument('--port', type=int)
    checking = commands.add_parser('verify')
    checking.add_argument('--confirmed-cluster-id', required=True)
    checking.add_argument('--kafka-id', required=True)
    commands.add_parser('tf').add_argument('args', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.action not in ('check', 'pack'):
        require(not any(k.startswith(('TF_LOG', 'TF_CLI_ARGS', 'TF_VAR_', 'TF_DATA_DIR', 'TF_WORKSPACE'))
                        for k in os.environ), 'Disable Terraform logging and overrides')
    inventory = checked_files()
    files = inventory['files']
    info = json.loads(read(TF / 'delivery.json'))
    if args.action == 'pack':
        pack(args.destination, inventory, args.with_client, args.with_server_key)
    elif args.action == 'tf':
        plan = ['-var-file=../../secrets/kafka.inputs.json', '-out=review.tfplan']
        require(args.args[:2] == ['terraform', '-chdir=terraform/kafka'] and
                args.args[2:] in (['plan', *plan], ['plan', '-destroy', *plan], ['apply', 'review.tfplan']),
                'Use the exact Terraform command in the guide')
        terraform(args.args[2:], info, files)
    elif args.action == 'verify':
        return verify(info, args.confirmed_cluster_id, args.kafka_id)
    elif args.action != 'check':
        values = inputs(info, args.action, files, getattr(args, 'port', None))
        write(PRIVATE / (args.action + '.inputs.json'), (json.dumps(values, sort_keys=True) + '\n').encode())
    print('OK', args.action)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except CheckFailed as exc:
        sys.exit('Stopped. ' + str(exc) + '. See terraform/README.md.')
    except (ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError, ImportError, RuntimeError):
        sys.exit('Stopped. Check package integrity, private permissions, dependencies and prior stage outputs. See terraform/README.md.')
