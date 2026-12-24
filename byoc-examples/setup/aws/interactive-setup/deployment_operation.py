"""Serialize changes made through the wizard and its IAM preparation runner."""
from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import os
from pathlib import Path
import subprocess
import sys


LOCK_NAME = '.deployment.lock'
NATIVE_CLAIM = '.automq-native-ec2-claim.json'
LOCK_FD_ENV = 'AUTOMQ_DEPLOYMENT_LOCK_FD'
_held = ContextVar('deployment_lock', default=None)


class DeploymentBusy(Exception):
    pass


def held_descriptor(directory):
    held = _held.get()
    return held[1] if held and held[0] == Path(directory).resolve() / LOCK_NAME else None


def child_options(directory, env=None):
    fd = held_descriptor(directory)
    if fd is None:
        return {'env': env}
    return {'env': {**(os.environ if env is None else env), LOCK_FD_ENV: str(fd)}, 'pass_fds': (fd,)}


@contextmanager
def operation_lock(directory, *, inherit=False, legacy_mutation=False):
    path = Path(directory).resolve() / LOCK_NAME
    fd = None
    try:
        if inherit and LOCK_FD_ENV in os.environ:
            try:
                inherited = int(os.environ[LOCK_FD_ENV])
                if os.path.samestat(os.fstat(inherited), path.lstat()):
                    fd = os.dup(inherited)
                    os.set_inheritable(inherited, False)
            except (ValueError, OSError, OverflowError):
                pass
        if fd is None:
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DeploymentBusy('This deployment is already running in another terminal.') from None
        if legacy_mutation and (os.path.lexists(path.parent / NATIVE_CLAIM)
                                or os.path.lexists(path.parent / "native-foundation")):
            raise DeploymentBusy('This review belongs to a native Terraform bundle. Use the native bundle lifecycle instead.')
        token = _held.set((path, fd))
        try:
            yield
        finally:
            _held.reset(token)
    finally:
        if fd is not None:
            os.close(fd)


def submit_signed_request():
    try:
        with operation_lock(Path.cwd().parent, inherit=True, legacy_mutation=True):
            return subprocess.call(['bash', '-euo', 'pipefail', '-c', 'automq_submit_reviewed_cluster'])
    except (DeploymentBusy, OSError) as error:
        print(str(error), 'The signed request was not started. Rerun it after resolving the problem.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    if sys.argv[1:] != ['--submit-signed-request']:
        sys.exit('Expected --submit-signed-request from the signed Kafka submission script.')
    sys.exit(submit_signed_request())
