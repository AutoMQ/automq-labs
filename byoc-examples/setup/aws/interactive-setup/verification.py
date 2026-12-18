"""Run-scoped journal. Verification never owns an application or deployment root."""
from hashlib import sha256
import json
import os
import re
import tempfile
import uuid

from configuration_checkpoint import locked
from i18n import tr
from native_console_ssh import ConsoleSSHError
from native_terraform_lifecycle import _json, _private_regular
from verification_client import COUNT, validate, valid_id
from verification_runners import LOCAL, MANAGED_ACCESS, IN_PROCESS, adapter, require, validate_config

PHASES = ('identity', 'metadata', 'create', 'roundtrip', 'integrity', 'complete', 'cleanup')
REPORT = 'report.json'


def fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def private_folder(path):
    if not path.exists():
        path.mkdir(mode=0o700)
    require(path.resolve() == path and path.is_dir() and not path.stat().st_mode & 0o077
            and path.stat().st_uid == os.getuid())
    return path


def safe_row(row):
    require(set(row) <= {'phase', 'count', 'status', 'cleanup', 'topic_id'})
    require(row['phase'] in PHASES and row['status'] in ('passed', 'failed', 'unverified')
            and row['cleanup'] in ('incomplete', 'clean', 'not_needed')
            and type(row['count']) is int and row['count'] in (0, COUNT))
    if 'topic_id' in row:
        require(valid_id(row['topic_id']) and row['cleanup'] != 'not_needed')
    if row['status'] == 'passed':
        require(row['phase'] == 'complete' and row['count'] == COUNT and 'topic_id' in row)
    if row['cleanup'] == 'clean':
        require('topic_id' in row)
    return row


class Journal:
    def __init__(self, path, data):
        self.path, self.data = path, data

    def update(self, **changes):
        pending = {**self.data, **changes}
        with tempfile.NamedTemporaryFile(mode='w', dir=self.path, delete=False) as stream:
            json.dump(pending, stream, indent=2, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stream.name, self.path / REPORT)
        fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        self.data = pending

    def capture(self, raw):
        # Persist only the allow-listed protocol fields, including the last
        # recoverable topic ID if the client stopped before its final message.
        done = False
        expected = set(self.data['pending'])
        for line in raw.splitlines():
            if not line.startswith('{'):
                continue
            value = _json(line.encode())
            require(not done and value['run_id'] == self.data['run_id'])
            rows = value['listeners']
            require(type(rows) is dict and set(rows) <= expected)
            result = dict(self.data['listeners'])
            for protocol, row in rows.items():
                safe_row(row)
                old = result.get(protocol, {})
                if 'topic_id' in old:
                    require(old['topic_id'] == row.get('topic_id'))
                if self.data['phase'] == 'reclaim':
                    require(row['status'] == 'unverified')
                    result[protocol] = {**old, 'cleanup': row['cleanup']}
                else:
                    result[protocol] = row
            done = value['done'] is True
            require(not done or set(rows) == expected)
            self.update(listeners=result, pending=[] if done else sorted(expected))
        require(done)


def load_run(path, info):
    require(re.fullmatch('[0-9a-f]{32}', path.name) and path.resolve() == path)
    record = path / REPORT
    require(_private_regular(record).st_size < 65536)
    data = _json(record.read_bytes())
    require(data['schema'] == 1 and data['run_id'] == path.name
            and data['delivery'] == fingerprint(info))
    validate_config(info, data['config'])
    target = data.get('target')
    if target:
        validate(target)
        require(target['run_id'] == path.name and set(target['endpoints']) == set(info['listeners']))
    require(data['phase'] in ('readiness', 'client', 'verify', 'finished', 'reclaim'))
    require(data['cleanup'] in ('clean', 'incomplete') and set(data['pending']) <= set(info['listeners']))
    require(data['binding'] == fingerprint([data['config'], target, data['delivery']]))
    require(set(data['listeners']) <= set(info['listeners']))
    for row in data['listeners'].values():
        safe_row(row)
    if 'access' in data:
        require(data['config'] in MANAGED_ACCESS and data['ready'])
        state = data['access']
        require(re.fullmatch('[0-9a-f]{64}', state['scope'])
                and set(state) <= {'scope', 'user', 'plain_user', *info['listeners']}
                and ('plain_user' not in state or 'SASL_PLAINTEXT' in info['listeners'])
                and ('user' not in state or 'SASL_SSL' in info['listeners'])
                and all(v in ('pending', 'owned', 'clean', 'denied') for k, v in state.items() if k != 'scope')
                and (data['cleanup'] != 'clean' or released(data)))
    return Journal(path, data)


def unfinished_runs(root, info):
    """Re-read under the deployment lock, both on entry and before removal."""
    folder = root / 'verification-runs'
    if not os.path.lexists(folder):
        return {}
    require(folder.is_dir() and not folder.is_symlink())
    pending = {}
    for path in folder.iterdir():
        require(not path.is_symlink())
        if path.is_dir():
            log = load_run(path, info)
            if log.data['cleanup'] != 'clean':
                pending[path.name] = log.data
            else:
                require(not log.data['pending'] and not log.data.get('command_pending')
                        and log.data.get('environment') in ('clean', 'not_needed')
                        and all(r['cleanup'] != 'incomplete' for r in log.data['listeners'].values()))
    return pending


def released(data):
    return all(k == 'scope' or v in ('clean', 'denied') for k, v in data.get('access', {}).items())


def success(data):
    return (released(data) and not data.get('failure') and data['phase'] in ('finished', 'reclaim') and data['cleanup'] == 'clean' and not data['pending']
            and data['ready'] and data['target']
            and set(data['listeners']) == set(data['target']['endpoints'])
            and all(row['status'] == 'passed' and row['cleanup'] == 'clean' for row in data['listeners'].values()))


def compensate(log, client):
    rows = log.data['listeners']
    unresolved = {key: row['topic_id'] for key, row in rows.items()
                  if row['cleanup'] == 'incomplete' and 'topic_id' in row}
    interrupted = False
    try:
        # Temporary SASL credentials never survive a restart. The Console
        # adapter compensates by immutable topic ID without requesting them.
        if (unresolved and log.data['config'] not in MANAGED_ACCESS
                and not log.data.get('command_pending') and not log.data['pending']):
            if log.data.get('job'):
                client.cleanup(log)
            client.start(log)
            log.update(phase='reclaim', pending=[] if log.data['config'] == LOCAL else sorted(unresolved))
            client.submit(log, unresolved)
    except (Exception, KeyboardInterrupt) as exc:
        interrupted = isinstance(exc, KeyboardInterrupt)
    try:
        client.cleanup(log)
        log.update(environment='clean')
    except (Exception, KeyboardInterrupt) as exc:
        interrupted |= isinstance(exc, KeyboardInterrupt)
        log.update(environment='incomplete')
    complete = (released(log.data) and not log.data['pending'] and log.data['environment'] == 'clean'
                and all(row['cleanup'] != 'incomplete' for row in log.data['listeners'].values()))
    log.update(cleanup='clean' if complete else 'incomplete')
    if interrupted:
        raise KeyboardInterrupt()


def run(ui, root, info, cfg, resolve, *, factory=adapter, previous=None, cleanup=False, reviewed=None):
    base = private_folder(root / 'verification-runs')
    with locked(base):
        if reviewed is not None:
            require(cleanup and previous and cfg in MANAGED_ACCESS and reviewed['config'] == cfg
                    and unfinished_runs(root, info) == {previous: reviewed})
        if previous:
            require(re.fullmatch('[a-f0-9]{32}', previous))
            old = load_run(base / previous, info)
            if cleanup:
                require(reviewed is None or old.data == reviewed)
                if old.data['cleanup'] != 'clean':
                    if any(v['cleanup'] == 'incomplete' and v.get('topic_id') for v in old.data['listeners'].values()):
                        require(resolve(old.data['config'], previous) == old.data['target'])
                    compensate(old, factory(info, old.data['config'], old.path, ui))
                return old
            require(old.data['cleanup'] == 'clean')
            if old.data['config'] in IN_PROCESS:
                require(cfg in IN_PROCESS)  # A retry uses today's explicit choice.
            else:
                cfg = old.data['config']
        require(not cleanup)
        validate_config(info, cfg)
        require(not unfinished_runs(root, info))
        token = uuid.uuid4().hex
        path = base / token
        path.mkdir(mode=0o700)
        log = Journal(path, {})
        delivery = fingerprint(info)
        log.update(schema=1, run_id=token, delivery=delivery, config=cfg, phase='readiness',
                   binding=fingerprint([cfg, None, delivery]), ready=False, listeners={}, pending=[],
                   cleanup='clean', environment='not_needed')
        ui.show(tr('Verification run {0}. Report: {1}', token, path.absolute() / REPORT))
        client = factory(info, cfg, path, ui)
        interrupted = False
        try:
            target = resolve(cfg, token)
            validate(target)
            require(set(target['endpoints']) == set(info['listeners']) and target['run_id'] == token)
            if previous and old.data.get('target'):
                require(target == {**old.data['target'], 'run_id': token})
            log.update(phase='client', target=target, ready=True, cleanup='incomplete',
                       environment='pending', binding=fingerprint([cfg, target, delivery]))
            client.start(log)
            # Local sockets have no asynchronous job. Log ownership per topic instead.
            log.update(phase='verify', pending=[] if cfg in IN_PROCESS else sorted(target['endpoints']))
            client.submit(log, None)
            require(not log.data['pending'])
            log.update(phase='finished')
        except (Exception, KeyboardInterrupt) as exc:
            log.update(failure=log.data['phase'])
            if isinstance(exc, ConsoleSSHError):
                ui.show_error(tr('Console SSH check failed'), exc)
                ui.explain(tr('Kafka installation is recorded. Retry verification with --verify-from after restoring SSH access.'))
            if isinstance(exc, KeyboardInterrupt):
                interrupted = True
                raise
        finally:
            if log.data['cleanup'] != 'clean':
                compensate(log, client)
            if interrupted and cfg in IN_PROCESS:
                from verification_flow import present
                present(ui, log)
        return log
