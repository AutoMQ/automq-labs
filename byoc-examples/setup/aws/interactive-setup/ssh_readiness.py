"""Readiness of the single reviewed EC2 SSH target, before installation."""
import ipaddress
import re
import subprocess
import sys

from readiness_wait import Observation, Policy, State, wait

SSH_POLICY = Policy(180, 5, 25)


def check_ssh(target, args, *, run=subprocess.run, clock=None, sleep=None,
              cancelled=None, on_progress=None, policy=SSH_POLICY):
    """Run only a no-op on the existing authenticated connection.

    Retry only a precise OpenSSH connection-establishment failure for this
    address. An overall process timeout is ambiguous (e.g. a login prompt), so
    it is terminal, as are all other unknown failures. Never return raw output.
    """
    if not target.startswith('ec2-user@'):
        raise ValueError('Expected the reviewed EC2 SSH target')
    address = str(ipaddress.IPv4Address(target[len('ec2-user@'):]))
    if target != 'ec2-user@' + address:
        raise ValueError('Expected the reviewed EC2 IPv4 target')
    transient = re.compile(r'ssh: connect to host ' + re.escape(address)
                           + r' port 22: (?:Connection refused|Connection timed out)')

    def observe(budget):
        try:
            result = run(['ssh', *args, target, 'true'], stdout=subprocess.DEVNULL,
                         stderr=subprocess.PIPE, text=True, errors='replace', timeout=budget.timeout())
        except (subprocess.TimeoutExpired, OSError):
            return Observation(State.UNKNOWN, 'unknown')
        if result.returncode == 0:
            return Observation(State.READY)
        report = (result.stderr or '').strip()
        lower = report.lower()
        if ('host key verification failed' in lower or 'remote host identification has changed' in lower):
            return Observation(State.FAILED, 'host-key')
        if 'permission denied (' in lower or 'authentication failed' in lower:
            return Observation(State.FAILED, 'authentication')
        if result.returncode == 255 and transient.fullmatch(report):
            return Observation(State.RETRYABLE)
        return Observation(State.UNKNOWN, 'unknown')

    return wait(observe, policy, clock=clock, sleep=sleep, cancelled=cancelled, on_progress=on_progress)


def main(target, args):
    def progress(value):
        if value.attempts == 1 or value.state not in (State.PENDING, State.RETRYABLE) or value.attempts % 6 == 0:
            print(f'Console SSH readiness: {value.state.value}; checks={value.attempts}; '
                  f'elapsed={value.elapsed:.0f}s; remaining={value.remaining:.0f}s', file=sys.stderr)
    try:
        result = check_ssh(target, args, on_progress=progress)
    except KeyboardInterrupt:
        print('Console SSH readiness cancelled.', file=sys.stderr)
        return 130
    if result.state is State.READY:
        return 0
    if result.state is State.CANCELLED:
        print('Console SSH readiness cancelled.', file=sys.stderr)
        return 130
    if result.state is State.TIMED_OUT:
        print('Console SSH readiness deadline elapsed.', file=sys.stderr)
    elif result.last and result.last.value == 'host-key':
        print('Console SSH readiness failed: host key verification failed.', file=sys.stderr)
    elif result.last and result.last.value == 'authentication':
        print('Console SSH readiness failed: SSH authentication rejected.', file=sys.stderr)
    else:
        print('Console SSH readiness could not be confirmed; unknown connection failure.', file=sys.stderr)
    return 1
