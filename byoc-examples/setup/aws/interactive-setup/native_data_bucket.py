"""A retained Terraform root. Kafka consumes the reviewed name, never owns the bucket."""
from hashlib import sha256
import json
import re

from i18n import tr
from native_terraform_foundation import VERSION

KIND = 'native_terraform_retained_data'
ADDRESSES = ['aws_s3_bucket.data', 'aws_s3_bucket_public_access_block.data',
             'aws_s3_bucket_server_side_encryption_configuration.data']


def _text(value):
    return json.dumps(value, sort_keys=True, indent=2) + '\n'


def create_policy(name):
    # This is a reference for the operator, not a grant to Console or Kafka.
    actions = ['CreateBucket', 'GetBucketLocation', 'ListBucket', 'GetBucketAcl',
               'GetBucketPolicy', 'GetBucketLogging', 'GetBucketTagging', 'GetBucketWebsite',
               'GetBucketVersioning', 'GetBucketCORS', 'GetBucketRequestPayment',
               'GetAccelerateConfiguration', 'GetLifecycleConfiguration', 'GetReplicationConfiguration',
               'GetBucketObjectLockConfiguration', 'GetBucketPublicAccessBlock', 'PutBucketPublicAccessBlock',
               'GetEncryptionConfiguration', 'PutEncryptionConfiguration']
    return {'Version': '2012-10-17', 'Statement': [
        {'Effect': 'Allow', 'Action': ['s3:' + action for action in actions], 'Resource': 'arn:aws:s3:::' + name}
    ]}


def export_bucket(root, state, info):
    from native_terraform_bundle import _write
    from core import write_private
    from native_terraform_lifecycle import _digest
    name = state['terraform_data_bucket']
    if (not re.fullmatch(r'automq-data-[0-9a-f]{32}', name) or name != state['data_bucket']
            or name == state['home']['opsBucket']['bucketName']
            or state['_choices']['kafka.bucket.source'] != 'terraform'):
        raise ValueError('Unexpected dedicated bucket')
    directory = root / 'data'
    directory.mkdir(mode=0o700)
    ordinary = dict(name=name, account=info['account'], region=info['region'])
    guard = {'prevent_destroy': True}
    ref = '${aws_s3_bucket.data.id}'
    config = {
        'terraform': {'required_version': '>= 1.9.0, < 2.0.0',
                      'required_providers': {'aws': {'source': 'hashicorp/aws', 'version': '= ' + VERSION}}},
        'provider': {'aws': {'region': info['region'], 'allowed_account_ids': [info['account']]}},
        'variable': {'ordinary': {'type': 'any', 'nullable': False}},
        'resource': {
            'aws_s3_bucket': {'data': {'bucket': name, 'force_destroy': False, 'lifecycle': guard}},
            'aws_s3_bucket_public_access_block': {'data': {
                'bucket': ref, 'block_public_acls': True, 'block_public_policy': True,
                'ignore_public_acls': True, 'restrict_public_buckets': True, 'lifecycle': guard}},
            'aws_s3_bucket_server_side_encryption_configuration': {'data': {
                'bucket': ref, 'rule': [{'apply_server_side_encryption_by_default': [{'sse_algorithm': 'AES256'}]}],
                'lifecycle': guard}},
        },
        'output': {'bucket_name': {'value': ref, 'depends_on': ADDRESSES[1:]}},
    }
    files = {'main.tf.json': _text(config), 'ordinary.auto.tfvars.json': _text({'ordinary': ordinary}),
             'README.md': tr('Keep this root and its state after uninstall. Do not destroy, import or replace the bucket.') + '\n'}
    manifest = dict(schema_version=1, kind=KIND, provider_version=VERSION, owned_resource=ADDRESSES,
                    required_external_inputs=[], status='requires_prepared_target',
                    file_sha256={k: sha256(v.encode()).hexdigest() for k, v in files.items()})
    for path, content in files.items():
        _write(directory / path, content)
    _write(directory / 'manifest.json', _text(manifest))
    write_private(root.parent / 'iam' / 'create-data-bucket.json', create_policy(name))
    info['retained_data_bucket'] = dict(name=name, root='data', provider_version=VERSION,
                                        manifest_sha256=_digest(directory / 'manifest.json'))
    check_binding(root, info)


def check_binding(root, info):
    from native_terraform_lifecycle import _package, _json
    directory = root / 'data'
    bucket = info['retained_data_bucket']
    if directory.is_symlink() or _package(directory) != (ADDRESSES, bucket['manifest_sha256']):
        raise ValueError('Dedicated bucket package changed')
    spec = _json((root / 'kafka/main.tf.json').read_bytes())['resource']['automq_kafka_instance']['kafka']
    if spec['compute_specs']['data_buckets'] != [{'bucket_name': bucket['name']}]:
        raise ValueError('Kafka bucket reference changed')


def installed(root, info):
    from native_terraform_bundle import _status
    from native_terraform_lifecycle import _json
    check_binding(root, info)
    directory = root / 'data'
    if _status(directory) != 'installed':
        return False
    outputs = _json((directory / 'terraform.tfstate').read_bytes())['outputs']
    if outputs['bucket_name']['value'] != info['retained_data_bucket']['name']:
        raise ValueError('Unexpected bucket output')
    return True


def retirement_template(root, info):
    """Separate, opt-in decommission phase. Not an uninstall or a general destroy override.

    The operator must still establish live ownership, review the exact saved
    plan and separately authorize irreversible object disposal. No state copy.
    """
    from native_terraform_bundle import _status
    from native_terraform_delivery import load
    from native_terraform_lifecycle import _json
    directory = root / 'data'
    if (load(root) != info or info['mode'] != 'new_console' or info['platform'] != 'ec2'
            or set(info['terraform_groups']) != {'cluster-sg'}
            or set(info['runtime_iam']['names']) != {'console', 'cluster'}
            or [s['name'] for s in info['stages']] != ['console', 'kafka']
            or any(_status(root / name) != 'destroyed'
                   for name in ('kafka', 'console', 'runtime-iam', 'cluster-sg',
                                *(('console-init',) if info.get('console_init_sha256') else ()),
                                *(('dns',) if info.get('private_zone') else ())))
            or not installed(root, info)):
        raise ValueError('Dedicated data retirement requires completed removal of all consumers')
    name = info['retained_data_bucket']['name']
    approved = _json((directory / 'main.tf.json').read_bytes())
    data = approved['resource']
    ordinary = _json((directory / 'ordinary.auto.tfvars.json').read_bytes())
    if (not re.fullmatch(r'automq-data-[0-9a-f]{32}', name)
            or ordinary != {'ordinary': dict(name=name, account=info['account'], region=info['region'])}
            or set(approved) != {'terraform', 'provider', 'variable', 'resource', 'output'}
            or approved['provider'] != {'aws': dict(region=info['region'], allowed_account_ids=[info['account']])}
            or 'backend' in approved['terraform'] or 'cloud' in approved['terraform']
            or sorted(f'{kind}.{key}' for kind in data for key in data[kind]) != sorted(ADDRESSES)
            or data['aws_s3_bucket']['data']['bucket'] != name or data['aws_s3_bucket']['data']['force_destroy'] is not False
            or any(r['data']['lifecycle'] != {'prevent_destroy': True} for r in data.values())):
        raise ValueError('Unexpected dedicated data ownership or template')
    # Dedicated retirement root: the original provider and original state,
    # with no desired resources. Never edit the installation configuration.
    return {'terraform': dict(approved['terraform'], backend={'local': {'path': str(directory / 'terraform.tfstate')}}),
            'provider': approved['provider']}
