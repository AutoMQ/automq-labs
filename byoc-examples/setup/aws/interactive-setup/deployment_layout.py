"""Paths for organized deployments and compatibility with earlier flat bundles."""
from pathlib import Path

from cleanup import MARKER, bundle_root, records_directory, section_directory

SECTIONS = ('console', 'cluster', 'credentials', 'records', 'diagnostics')
CONSOLE_RECORDS = (
    'console-install.tgz', 'console-installed.json', 'console-launch.json', 'console-rendered.yaml',
    'console-install-verification.json', 'console-eks.uid', 'console-eks.pending.uid',
    'console-efs-result.json',
)


def create_bundle(root):
    root = Path(root).resolve()
    root.mkdir(mode=0o700, parents=True)
    state = root / 'state'
    state.mkdir(mode=0o700)
    for name in SECTIONS:
        (state / name).mkdir(mode=0o700)
    (state / MARKER).touch(mode=0o600)
    return state / 'records'
