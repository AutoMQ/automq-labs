"""Instance-local Console initialization. Terraform receives references only."""
import json
from pathlib import Path
import re


def references(review):
    return dict(runtime_secret_arn='arn:aws:secretsmanager:' + review['region'] + ':' + review['account']
                + r':secret:[A-Za-z0-9/_+=.@-]{1,512}-[A-Za-z0-9]{6}',
                runtime_secret_version=r'[A-Za-z0-9-]{32,64}')


RECEIVER = '/usr/local/sbin/automq-receive-runtime'
DROP = '/var/lib/automq-transfer/runtime.env'
# SCP may open the destination before all bytes arrive. Watch close, verify
# the bound digest and install exactly once. Only root controls the directory.
TRANSFER = """[Unit]
Description=Check the Console runtime file after transfer
ConditionFileNotEmpty=/var/lib/automq-transfer/runtime.env

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/automq-receive-runtime --file
"""
CHANGED = """[Path]
PathChanged=/var/lib/automq-transfer/runtime.env

[Install]
WantedBy=multi-user.target
"""

RECEIVE = r"""#!/usr/bin/python3 -I
import hashlib
import os
import stat
import sys
import tempfile

directory = "/etc/automq-console"
expected = "@HASH@"


def require(condition):
    if not condition:
        sys.exit(1)


def matches(data):
    return 0 < len(data) <= 49152 and hashlib.sha256(data).hexdigest() == expected


os.umask(0o077)
os.makedirs(directory, mode=0o700, exist_ok=True)
meta = os.lstat(directory)
require(stat.S_ISDIR(meta.st_mode) and meta.st_uid == 0 and stat.S_IMODE(meta.st_mode) == 0o700)
dest = directory + "/runtime.env"
if sys.argv[1:] != ["--check"]:
    upload = sys.argv[1:] == ["--file"]
    if upload:
        inbox = "/var/lib/automq-transfer/runtime.env"
        fd = os.open(inbox, os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY)
        meta = os.fstat(fd)
        require(stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1 and meta.st_uid == 0 and stat.S_IMODE(meta.st_mode) == 0o620)
        with os.fdopen(fd, "rb") as stream:
            data = stream.read(49153)
            if not data:
                sys.exit(0)
            os.truncate(inbox, 0)
    else:
        require(len(sys.argv) == 1)
        data = sys.stdin.buffer.read(49153)
    require(matches(data))
    with tempfile.NamedTemporaryFile(dir=directory) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
        try:
            os.link(tmp.name, dest)
        except FileExistsError:
            pass
meta = os.lstat(dest)
require(stat.S_ISREG(meta.st_mode) and meta.st_uid == 0 and stat.S_IMODE(meta.st_mode) == 0o600)
with open(dest, "rb") as stream:
    require(matches(stream.read(49153)))
"""
WATCH = """[Unit]
Description=Wait for verified AutoMQ Console configuration

[Path]
PathExists=/etc/automq-console/runtime.env
Unit=automq-console.service

[Install]
WantedBy=multi-user.target
"""


def configure(root, review, unit, runtime_hash, legacy=False):
    """AL2023 cloud-init. Keep the old reader only to verify historical packages."""
    if not re.fullmatch('[a-f0-9]{64}', runtime_hash):
        raise ValueError('runtime digest')
    templates = Path(__file__).with_name('templates')
    original = (templates / 'automq-console.service').read_text()
    before, after = original.split('<home-console-image>')
    if (not unit.startswith(before) or not unit.endswith(after)
            or not re.fullmatch(r'[a-zA-Z0-9./_-]+:[a-zA-Z0-9_.-]+', unit[len(before):-len(after)])):
        raise ValueError('unexpected Console image or service')
    disk = (templates / 'console-data-disk.sh').read_text()
    disk = disk.replace('Pass DataVolumeId from prepare-console-ec2.sh', 'Missing Terraform Console volume ID')
    disk = disk.replace('DataVolumeId in console-launch.json', 'data_volume_id in the Console Terraform outputs')
    mount = (templates / 'automq-console-check-mount').read_text()
    # Only the precise volume created by this root is eligible. Terraform can
    # attach it after boot starts. Reuse the existing serial and signature checks.
    legacy_read = r'''test ! -e /etc/automq-console/runtime.env
install -d -m 0700 /etc/automq-console
tmp=$(mktemp /run/automq-runtime.XXXXXXXX)
trap 'rm -f "$tmp"' EXIT
timeout 90 aws secretsmanager get-secret-value --region '@REGION@' --secret-id '@ARN@' --version-id '@VERSION@' --no-cli-pager --query 'SecretBinary || SecretString' --output text | base64 --decode > "$tmp"
echo '@HASH@  '"$tmp" | sha256sum -c - --status
'''
    boot = 'set -euo pipefail\numask 077\n' + (
        legacy_read if legacy else 'install -d -m 0700 /etc/automq-console\n') + r'''systemctl enable --now docker
if docker container inspect automq-console >/dev/null 2>&1; then exit 1; fi
set -- '@VOLUME@'
serial=$(printf '%s' "$1" | tr -d '-')
for attempt in {1..120}; do
  if lsblk -dnro SERIAL | grep -Fxq "$serial"; then break; fi
  sleep 3
done
''' + disk + r'''
printf '%s\n' "$SETUP_UUID" > /etc/automq-console/data.uuid
'''
    if review.get('efs'):
        from native_storage import binding
        fs, point = binding(review['storage'])
        mount = (templates / 'automq-console-check-efs').read_text()
        script = (templates / 'console-data-efs.sh').read_text().split('\n', 1)[1]
        script = script.replace('mountpoint -q /data || sudo mount /data',
                                'for attempt in {1..30}; do mountpoint -q /data && break; '
                                'timeout 20 mount /data && break; sleep 4; done')
        boot = (boot[:boot.index("set -- '@VOLUME@'")] + "SETUP_EFS='@FS@'\nSETUP_ACCESS_POINT='@POINT@'\n"
                + script + '\nprintf "%s\\n" "$SETUP_UUID" > /etc/automq-console/data.uuid\n')
    if legacy:
        boot += 'install -m 0600 "$tmp" /etc/automq-console/runtime.env\n'
    else:
        # The path unit handles delivery on either side of the volume mount.
        unit = unit.replace('ExecStartPre=', 'ExecStartPre=/usr/local/sbin/automq-receive-runtime --check\nExecStartPre=')
    boot += ('systemctl daemon-reload\nsystemctl enable --now automq-console'
             + ('' if legacy else '.path') + '\n/usr/local/libexec/automq-console-check-mount\n')
    if not legacy:
        boot += '''install -d -o root -g ec2-user -m 0710 /var/lib/automq-transfer
install -o root -g ec2-user -m 0620 /dev/null /var/lib/automq-transfer/runtime.env
systemctl enable --now automq-transfer.path
'''
    # JSON is valid YAML. Escape shell expansions before inserting the three
    # explicitly validated Terraform expressions, never arbitrary shell inputs.
    config = dict(packages=['docker', 'xfsprogs'], write_files=[
        dict(path='/usr/local/libexec/automq-console-check-mount', permissions='0755', content=mount),
        dict(path='/etc/systemd/system/automq-console.service', permissions='0644', content=unit)],
        runcmd=[['/bin/bash', '-ec', boot]])
    if review.get('efs'):
        config['packages'] = ['docker', 'amazon-efs-utils']
    if not legacy:
        config['packages'].append('openssh-clients')  # SCP sink for Terraform file delivery
        config['write_files'].extend([
            dict(path=RECEIVER, permissions='0700', content=RECEIVE),
            dict(path='/etc/systemd/system/automq-transfer.service', permissions='0644', content=TRANSFER),
            dict(path='/etc/systemd/system/automq-transfer.path', permissions='0644', content=CHANGED),
            dict(path='/etc/systemd/system/automq-console.path', permissions='0644', content=WATCH)])
    if not legacy or review['access_mode'] == 'public-ssh':
        from native_console_host import PUBLISH
        config['runcmd'][0][-1] = (boot.replace('umask 077\n', 'umask 077\n' + PUBLISH, 1)
                                   if legacy else boot + PUBLISH)
    data = '#cloud-config\n' + json.dumps(config, separators=(',', ':'))
    data = data.replace('$' + '{', '$$' + '{').replace('%{', '%%{')
    for marker, value in {'@REGION@': review['region'], '@HASH@': runtime_hash,
                          '@ARN@': '${var.runtime_secret_arn}', '@VERSION@': '${var.runtime_secret_version}',
                          '@VOLUME@': '${aws_ebs_volume.console_data.id}'}.items():
        data = data.replace(marker, value)
    if review.get('efs'):
        data = data.replace('@FS@', fs).replace('@POINT@', point)
    elif review.get('storage'):
        from native_storage import retained
        data = data.replace('${aws_ebs_volume.console_data.id}', retained('data_volume_id'))
    if len(data.encode()) > 14500:
        raise ValueError('EC2 user data length')
    instance = root['resource']['aws_instance']['console']
    instance.update(user_data=data, user_data_replace_on_change=True)
    if not legacy:
        return
    for name, pattern in references(review).items():
        condition = 'can(regex("^' + pattern + '$", var.' + name + '))'
        root['variable'][name] = dict(type='string', nullable=False, validation=[dict(
            condition='$' + '{' + condition + '}',
            error_message='Supply the reviewed Secrets Manager reference and exact version in this account and Region.')])
