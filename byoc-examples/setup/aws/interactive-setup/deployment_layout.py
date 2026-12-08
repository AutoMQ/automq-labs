"""Paths for organized deployments and compatibility with earlier flat bundles."""
from pathlib import Path
from typing import NamedTuple

from cleanup import MARKER, bundle_root, records_directory, section_directory

SECTIONS = ('console', 'cluster', 'credentials', 'records', 'diagnostics')
CONSOLE_RECORDS = (
    'console-install.tgz', 'console-installed.json', 'console-launch.json', 'console-rendered.yaml',
    'console-install-verification.json', 'console-eks.uid', 'console-eks.pending.uid',
    'console-efs-result.json',
)


class DeploymentArtifact(NamedTuple):
    filename: str
    contents: str

    def path(self, directory):
        return bundle_root(directory) / self.filename

    def write(self, directory):
        from core import write_private

        path = self.path(directory)
        write_private(path, self.contents)
        return path


def create_bundle(root):
    root = Path(root).resolve()
    root.mkdir(mode=0o700, parents=True)
    state = root / 'state'
    state.mkdir(mode=0o700)
    for name in SECTIONS:
        (state / name).mkdir(mode=0o700)
    (state / MARKER).touch(mode=0o600)
    return state / 'records'
