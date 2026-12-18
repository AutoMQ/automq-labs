"""Order the roots declared by an already verified delivery. No state or provider reads."""
from native_eks_resources import ORDER, RETAIN
from native_terraform_foundation import PURPOSES


RETAINED = ('data', 'storage', *RETAIN)


def sequence(info, *, managed_secret=False):
    # Older installations can own a separate runtime secret outside delivery.json.
    names = ['runtime-secret'] if managed_secret else []
    if info.get('retained_data_bucket'):
        names.append('data')
    if info.get('private_zone'):
        names.append('dns')
    names.extend(n for n in ('storage', 'mounts') if n in info.get('storage_roots', {}))
    names.extend(n for n in ORDER if n in info.get('eks_roots', {}))
    groups = info.get('terraform_groups', {})
    if not set(groups).issubset(PURPOSES):
        raise ValueError('Unknown security group stage')
    names.extend(n for n in PURPOSES if n in groups)
    if info.get('runtime_iam'):
        names.append('runtime-iam')
    names.extend(stage['name'] for stage in info['stages'])
    if info.get('console_init_sha256'):
        if names[-2:] != ['console', 'kafka']:
            raise ValueError('Invalid initialization order')
        names.insert(-1, 'console-init')
    if len(names) != len(set(names)):
        raise ValueError('Duplicate deployment stage')
    return names


def removal_order(names):
    return [name for name in reversed(names) if name not in RETAINED]
