"""Shared Terraform delivery receipt. No AWS provider or remote shell commands."""
from hashlib import sha256
import json

from native_terraform_bundle import _write
from native_terraform_cloud_init import DROP


def render(root, info, runtime_hash, *, legacy=False):
    public = info['runtime_delivery'] == 'ssh-stdin-v1'
    ip = 'public_ip' if public else 'private_ip'
    source = '${path.module}/../../secrets/console/runtime.env'
    template = root / 'kafka/inputs.example.json'
    state = {}

    def outputs(name):
        state[name] = dict(backend='local', config={'path': '${path.module}/../' + name + '/terraform.tfstate'})
        return 'data.terraform_remote_state.' + name + '.outputs'

    console = outputs('console')
    checks = [
        (console + '.instance_id == var.instance_id', 'Check the original Console instance ID.'),
        ('can(regex("^ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43}$", var.host_key))',
         'Pin the verified Ed25519 public host key without a comment.'),
        ('filesha256("' + source + '") == "' + runtime_hash + '"', 'Restore the original runtime file.'),
        ('filesha256("${path.module}/../kafka/inputs.example.json") == "' +
         sha256(template.read_bytes()).hexdigest() + '"', 'Restore the reviewed Kafka template.'),
    ]
    if info.get('retained_data_bucket'):
        checks.append((outputs('data') + '.bucket_name == ' + json.dumps(info['retained_data_bucket']['name']),
                       'Check the data bucket output.'))
    if info.get('runtime_iam'):
        profiles = outputs('runtime-iam')
        for kind, name in sorted(info['runtime_iam']['names'].items()):
            arn = 'arn:aws:iam::' + info['account'] + ':instance-profile/' + name
            checks.append((profiles + '.' + kind + '_profile == ' + json.dumps(arn), 'Check the instance profile.'))
    endpoint = '"http://127.0.0.1:18080"' if public else '"http://${' + console + '.private_ip}:8080"'
    fields = ['console_endpoint = ' + endpoint]
    compute = []
    if info.get('private_zone'):
        dns = outputs('dns')
        checks.append(('trimsuffix(' + dns + '.zone_name, ".") == ' + json.dumps(info['private_zone']['name'])
                       + ' && can(regex("^Z[A-Z0-9]+$", ' + dns + '.zone_id))', 'Check the private DNS zone.'))
        compute.append('dns_zone = ' + dns + '.zone_id')
    for group in sorted(info.get('terraform_groups', {})):
        key = {'cluster-sg': 'prepared_compute_specs', 'fs-sg': 'prepared_filesystem'}[group]
        ref = outputs(group) + '.group_id'
        checks.append(('can(regex("^sg-([a-f0-9]{8}|[a-f0-9]{17})$", ' + ref + '))',
                       'Check the dedicated security group output.'))
        if group == 'cluster-sg':
            compute.append('security_groups = [' + ref + ']')
        else:
            fields.append(key + ' = merge(local.template.' + key + ', {security_groups = [' + ref + ']})')
    if compute:
        fields.append('prepared_compute_specs = merge(local.template.prepared_compute_specs, {' + ', '.join(compute) + '})')
    receipt = {
        'input': {'instance': '${var.instance_id}', 'host': '${' + console + '.' + ip + '}',
                  'host_key': '${var.host_key}', 'digest': runtime_hash},
        'lifecycle': {'precondition': [{'condition': '${' + expr + '}', 'error_message': msg}
                                       for expr, msg in checks]},
        'connection': {'type': 'ssh', 'user': 'ec2-user', 'agent': True, 'host': '${' + console + '.' + ip + '}',
                       'host_key': '${var.host_key}', 'timeout': '3m'},
        'provisioner': [{'file': {'source': source, 'destination': DROP}}],
    }
    # File provisioners only run on creation. Bind a replacement to any
    # target change and make it visible in the administrator's saved plan.
    receipt['triggers_replace'] = receipt.pop('input')
    spec = {
        'terraform': {'required_version': '>= 1.9.0, < 2.0.0'},
        'variable': {name: {'type': 'string', 'nullable': False} for name in ('instance_id', 'host_key')},
        'locals': {'template': '${jsondecode(file("${path.module}/../kafka/inputs.example.json"))}'},
        'data': {'terraform_remote_state': state},
        'resource': {'terraform_data': {'delivery': receipt}},
        'output': {'kafka_inputs': {'value': '${merge(local.template, {' + ', '.join(fields) + '})}'}},
    }
    if not legacy:
        # Keep the EC2 trust anchor separate from Go SSH's negotiated host key.
        spec['variable']['transfer_host_key'] = {'type': 'string', 'nullable': False}
        receipt['connection']['host_key'] = '${var.transfer_host_key}'
        receipt['triggers_replace']['transfer_host_key'] = '${var.transfer_host_key}'
        receipt['lifecycle']['precondition'].append(dict(
            condition='${var.transfer_host_key == var.host_key || can(regex("^ecdsa-sha2-nistp256 [A-Za-z0-9+/]{139}=$", var.transfer_host_key))}',
            error_message='Pin the transfer key verified via the EC2-published Ed25519 host key.'))
    return json.dumps(spec, sort_keys=True, indent=2) + '\n'


def emit(root, info, runtime_hash, say):
    stage = root / 'console-init'
    stage.mkdir(mode=0o700)
    _write(stage / 'main.tf.json', render(root, info, runtime_hash))
    _write(stage / 'README.md', say(
        'Follow [Console initialization](../README.md). Terraform transfers the approved file once. Confirm service readiness separately. Removing this local receipt does not remove Console.',
        '按[部署说明](../README.md)初始化 Console。Terraform 投递文件后还需确认服务就绪。删除本地投递记录不会删除 Console。') + '\n')
