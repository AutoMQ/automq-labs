"""Record a shareable wizard timeline from an explicit set of safe fields."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import fcntl
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import re
import stat
import sys
from time import monotonic
from uuid import uuid4

from i18n import current_language, tr


FILENAME = 'automq-diagnostics.jsonl'
SUPPORT_URL = 'https://go.automq.com/slack'
SUPPORT_EMAIL = 'support@automq.com'
SCHEMA = 1
SOURCE = Path(__file__).resolve().parent
ACTIVE = ContextVar('wizard_diagnostics', default=None)

# Only values assigned by wizard branches or chosen from the public instance
# catalog. Never add fields that contain resource names or free-form input.
CHOICES = {
    'configuration_mode': {'automatic', 'manual'},
    'console_mode': {'new', 'existing', 'software'},
    'deploy_type': {'IAAS', 'K8S'},
    'console_deploy': {'IAAS', 'K8S'},
    'capacity_mode': {'managed', 'karpenter'},
    'sizing_mode': {'quick', 'plan'},
    'wal': {'S3WAL', 'FSWAL', 'EBSWAL'},
    'software_fs': {'s3', 'ebs', 'efs', 'fsx'},
    'software_access_mode': {'cluster', 'nlb'},
    'software_protocol': {'PLAINTEXT', 'SASL_SSL', 'SSL'},
    'cluster_binding': {'pod', 'irsa'},
    'console_binding': {'pod', 'irsa'},
    'software_bucket_source': {'create', 'existing', 'manual'},
    'software_metadata_class_source': {'create', 'existing'},
    'software_service_account_source': {'create', 'existing'},
    'software_client_security_source': {'auto', 'prepare', 'existing'},
}
AWS_CODES = {
    'AccessDenied', 'AccessDeniedException', 'UnauthorizedOperation', 'ExpiredToken',
    'ExpiredTokenException', 'NoCredentials', 'InvalidClientTokenId', 'UnrecognizedClientException',
    'EndpointConnectionError', 'UnexpectedResponse', 'ResourceNotFoundException', 'NotFound',
    'NoSuchEntity', 'NoSuchBucket', 'Throttling', 'ThrottlingException', 'TooManyRequestsException',
    'InvalidParameterException', 'InvalidVpcID.NotFound', 'InvalidSubnetID.NotFound',
}
OPTION_KEYS = {
    'new', 'existing', 'software', 'automatic', 'manual', 'auto', 'create', 'list', 'import',
    'eks', 'K8S', 'IAAS', 'managed', 'karpenter', 'quick', 'plan', '1', '3', 's3', 'ebs', 'efs', 'fsx',
    'EBSWAL', 'S3WAL', 'FSWAL', 'EFS_PROVISIONED', 'ONTAP_V2', 'cluster', 'nlb',
    'PLAINTEXT', 'SSL', 'SASL_SSL', 'irsa', 'pod', 'prepare', 'local', 'export', 'handoff',
    'retry', 'verified', 'later', 'current', 'reuse', 'public', 'private', 'select',
}
VERIFY_CODES = {'bootstrap-dns', 'bootstrap-tcp', 'wal', 'create-topic', 'produce', 'consume', 'access-service-missing',
                'test-cleanup', 'job-cleanup'}
DEPLOYMENT_CHECK_CODES = {
    'karpenter-cpu-capacity', 'helm-readiness-timeout',
    'console-install-unknown', 'console-install-unconfirmed', 'console-ec2-startup',
    'console-ec2-launch-record', 'console-ssh-refused', 'console-ssh-network',
    'console-ssh-readiness-timeout', 'console-ssh-readiness-unknown', 'console-ssh-readiness-cancelled',
    'console-ssh-initialization', 'console-ssh-copy', 'console-remote-install',
    'console-ssh-host-key', 'console-ssh-authentication', 'console-ssh-key-registration',
    'console-ssh-key-mismatch', 'console-security-group', 'console-efs-preparation',
    'console-target-mismatch', 'console-tool-missing', 'console-install-denied',
    'console-eks-storage-driver', 'console-eks-service-account',
    'console-eks-readiness', 'console-eks-install', 'console-eks-render', 'console-eks-resource-unconfirmed',
}
ERROR_CATEGORIES = {
    'aws_error', 'aws_access', 'aws_auth', 'aws_network', 'aws_timeout', 'aws_credentials',
    'kube_access', 'kube_network', 'kube_error', 'kube_login', 'kube_tls',
    'missing_aws', 'missing_kubectl', 'cluster_mismatch', 'cluster_not_ready',
    'access_denied', 'credentials', 'denied', 'expired', 'connection', 'timeout', 'response', 'other',
}
@lru_cache(maxsize=1)
def instance_types():
    try:
        return frozenset(item['type'] for item in json.loads((SOURCE / 'instance-catalog.json').read_text()))
    except (OSError, ValueError, KeyError, TypeError):
        return frozenset()


def safe_choices(state):
    choices = {
        key: value for key, supported in CHOICES.items()
        if isinstance(value := state.get(key), str) and value in supported
    }
    if type(state.get('az_count')) is int and state['az_count'] in (1, 3):
        choices['az_count'] = state['az_count']
    if type(state.get('node_count')) is int and 0 < state['node_count'] <= 10000:
        choices['node_count'] = state['node_count']
    instance = state.get('instance_type')
    if isinstance(instance, str) and instance in instance_types():
        choices['instance_type'] = instance
    if state.get('software_identity_reviewed') and type(state.get('software_create_role')) is bool:
        choices['create_kafka_role'] = state['software_create_role']
    home = state.get('home')
    version = home.get('softwareVersion') if isinstance(home, dict) else None
    if isinstance(version, str) and re.fullmatch(r'[0-9]{1,4}(?:\.[0-9]{1,4}){2}', version):
        choices['helm_version'] = version
    return choices


def error_fields(error):
    from core import AWSReadError, AWSWriteError, SetupError
    from deployment_preparation import PreparationError

    if isinstance(error, (EOFError, KeyboardInterrupt)):
        return {'error': 'interrupted'}
    if isinstance(error, (AWSReadError, AWSWriteError)):
        result = {'error': 'aws_read' if isinstance(error, AWSReadError) else 'aws_write'}
    elif isinstance(error, PreparationError):
        result = {'error': 'preparation'}
    elif isinstance(error, SetupError):
        result = {'error': 'validation'}
    elif isinstance(error, OSError):
        result = {'error': 'local_io'}
    else:
        result = {'error': 'unexpected'}

    code = getattr(error, 'code', None)
    if isinstance(code, str) and code in AWS_CODES and isinstance(error, (AWSReadError, AWSWriteError, PreparationError)):
        result['aws_code'] = code
    category = getattr(error, 'category', None) or getattr(error, 'reason', None)
    if isinstance(category, str) and category in ERROR_CATEGORIES:
        result['category'] = category
    code = getattr(error, 'diagnostic_code', None)
    if isinstance(code, str) and code in VERIFY_CODES:
        result['verification_phase'] = code
    elif isinstance(code, str) and code in DEPLOYMENT_CHECK_CODES:
        result['diagnostic_code'] = code

    # A code location helps support find validation messages without storing
    # the message, its interpolation arguments or a traceback.
    location = None
    trace = getattr(error, '__traceback__', None)
    while trace:
        path = Path(trace.tb_frame.f_code.co_filename)
        if path.parent in (SOURCE, SOURCE / 'templates') and path.suffix == '.py':
            location = f'{path.name}:{trace.tb_lineno}'
        trace = trace.tb_next
    if location:
        result['location'] = location
    return result


def source_fingerprint():
    # Frozen distributions may omit source files. The schema and host
    # metadata still identify the report format in that case.
    digest = sha256()
    for name in ('setup.py', 'flows.py', 'software_flow.py', 'software_deployment.py', 'wizard_diagnostics.py'):
        try:
            digest.update((SOURCE / name).read_bytes())
        except OSError:
            return None
    return digest.hexdigest()


class DiagnosticSession:
    def __init__(self):
        self.path = None
        self.session = uuid4().hex
        self.step = None
        self.sequence = 0
        self.reported_outcome = None
        self.operation_failed = False
        self.failed = False
        self.has_written = False
        self.concise_failure = False
        self.verification_incomplete = False
        self.terraform_changes = {}
        self.last_terraform_step = None

    def start(self, root, command):
        if not root.is_dir():
            return
        self.path = root / FILENAME
        system = platform.system()
        machine = platform.machine()
        self.event('session_started', command=command, language=current_language(), source_sha256=source_fingerprint(),
                   python=f'{sys.version_info.major}.{sys.version_info.minor}',
                   os=system if system in ('Linux', 'Darwin') else 'other',
                   architecture=machine if machine in ('aarch64', 'arm64', 'x86_64') else 'other')

    def event(self, event, **fields):
        if self.path is None or self.failed:
            return
        self.sequence += 1
        row = {'schema': SCHEMA, 'session': self.session, 'sequence': self.sequence,
               'time': datetime.now(timezone.utc).isoformat(timespec='milliseconds'), 'event': event}
        if self.step is not None:
            row['step'] = self.step
        row.update(fields)
        try:
            self.append(row)
        except OSError:
            self.failed = True

    def append(self, row):
        flags = os.O_CREAT | os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(self.path, flags, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
                raise OSError('Unsafe diagnostics file')
            fcntl.flock(fd, fcntl.LOCK_EX)
            size = os.fstat(fd).st_size
            if not self.has_written and size:
                try:
                    header = json.loads(os.pread(fd, 2048, 0).split(b'\n', 1)[0])
                except (ValueError, UnicodeError):
                    header = {}
                if not isinstance(header, dict) or header.get('schema') != SCHEMA or header.get('event') != 'session_started':
                    raise OSError('Unrecognized diagnostics file')
            os.fchmod(fd, 0o600)
            data = (json.dumps(row, separators=(',', ':'), ensure_ascii=True) + '\n').encode('ascii')
            if os.write(fd, data) != len(data):
                os.ftruncate(fd, size)
                raise OSError('Incomplete diagnostic event')
            self.has_written = True
        finally:
            os.close(fd)

    def exit_status(self, result):
        # Preserve interruption and existing nonzero statuses. An operation
        # already marked as failed must not be reported as successful.
        return result or (1 if self.operation_failed else 0)

    def finish(self, result):
        result = self.exit_status(result)
        if result == 130:
            outcome = 'interrupted'
        elif self.operation_failed or result:
            outcome = 'failed'
        else:
            outcome = self.reported_outcome or 'finished'
        messages = {
            'finished': tr('Session result: Finished. No deployment completion was reported.'),
            'prepared': tr('Session result: Prepared. Deployment files are saved; deployment completion has not been verified.'),
            'completed': tr('Session result: Completed.'),
            'paused': tr('Session result: Paused. Keep the original directory and check the saved progress before continuing.'),
            'failed': tr('Session result: Failed. Check the cause and next steps above before retrying.'),
            'interrupted': tr('Session result: Interrupted. Check the last saved state before you resume.'),
        }
        # Only style human-readable summaries. Keep paths, URLs and captured
        # diagnostic output literal for support tools and non-interactive use.
        line = print
        if sys.stdout.isatty():
            from display import Display
            line = Display().prose
        if self.verification_incomplete:
            line(tr('Deployment succeeded. Kafka message verification or cleanup did not finish successfully.'))
        elif outcome in ('failed', 'interrupted') and self.last_terraform_step:
            name, action = self.last_terraform_step
            print()
            line(tr('Last Terraform step: {0} · {1}', name, action))
            for state, label in [('installed', tr('Created')), ('destroyed', tr('Removed')),
                                 ('uncertain', tr('Result unknown. Verify ownership and state before retrying'))]:
                stages = [stage for stage, value in self.terraform_changes.items() if value == state]
                if stages:
                    line('• ' + label + ' · ' + ', '.join(stages))
            if not self.terraform_changes:
                line(tr('This run did not start a Terraform apply.'))
        print()
        if not self.verification_incomplete and not (outcome == 'failed' and self.concise_failure):
            line(messages[outcome])
        if self.path is None:
            return result
        self.event('session_finished', outcome=outcome, exit_code=result)
        if self.failed:
            print(tr('Could not save the complete diagnostic log. Check local disk space and output folder permissions.'), file=sys.stderr)
        if outcome != 'failed':
            return result
        if not self.failed:
            print(tr('Shareable diagnostic log saved to {0}', self.path))
            if self.concise_failure:
                return result
            print(tr('If you need help, review this file and include it when you contact AutoMQ Support.'))
        print(tr('AutoMQ Slack community · {0}', SUPPORT_URL) + '  ·  ' + SUPPORT_EMAIL)
        return result


@contextmanager
def diagnostic_session():
    report = DiagnosticSession()
    token = ACTIVE.set(report)
    try:
        yield report
    except BaseException as error:
        report.event('error', **error_fields(error))
        report.finish(130 if isinstance(error, (EOFError, KeyboardInterrupt)) else 1)
        raise
    finally:
        ACTIVE.reset(token)


def begin_step(key, number, state):
    if report := ACTIVE.get():
        report.step = key
        report.event('step_started', number=number, configuration=safe_choices(state))


def complete_step(state):
    if report := ACTIVE.get():
        report.event('step_completed', configuration=safe_choices(state))
        report.step = None


def record_event(event, **fields):
    if report := ACTIVE.get():
        report.event(event, **fields)


def terraform_step(directory, action, result=None):
    """Only fixed phase names, never paths, provider output or resource IDs."""
    report = ACTIVE.get()
    if not report or action not in ('plan', 'show', 'apply', 'state'):
        return
    name = directory.name
    if name not in ('data', 'cluster-sg', 'fs-sg', 'runtime-iam', 'runtime-secret', 'console', 'console-init', 'dns', 'dns-records', 'kafka'):
        name = 'other'
    report.last_terraform_step = name, action
    if result in ('uncertain', 'installed', 'destroyed'):
        report.terraform_changes[name] = result
    report.event('terraform_step', stage=name, action=action, outcome=report.terraform_changes.get(name, 'checking'))


def record_wait_progress(stage, progress):
    """Record only bounded readiness observations, never probe payloads."""
    from readiness_wait import Progress, State

    if stage not in ('console_metadata', 'kafka_endpoints', 'kafka_nlb_address',
                     'kafka_metadata_job', 'kafka_traffic_job', 's3_route_propagation') or not isinstance(progress, Progress):
        return
    if not isinstance(progress.state, State):
        return
    record_event('readiness_wait', stage=stage, outcome=progress.state.value,
                 attempts=progress.attempts, elapsed_ms=round(progress.elapsed * 1000),
                 remaining_ms=round(progress.remaining * 1000))


def record_choice(rows, selected, current):
    if report := ACTIVE.get():
        frame = sys._getframe(2)
        path = Path(frame.f_code.co_filename)
        location = f'{path.name}:{frame.f_lineno}' if path.parent == SOURCE else None
        report.event('choice', index=next(i for i, row in enumerate(rows, 1) if row is selected),
                     options=len(rows), default=selected is current, location=location)


def record_named_choice(value):
    if isinstance(value, str) and value in OPTION_KEYS:
        record_event('option_selected', option=value)


def record_error(error):
    if report := ACTIVE.get():
        report.event('error', **error_fields(error))


def pause():
    if report := ACTIVE.get():
        report.reported_outcome = 'paused'


def mark_prepared():
    if report := ACTIVE.get():
        report.reported_outcome = 'prepared'


def mark_completed():
    if report := ACTIVE.get():
        report.reported_outcome = 'completed'


def verification_incomplete():
    if report := ACTIVE.get():
        report.verification_incomplete = True


def fail_operation():
    if report := ACTIVE.get():
        report.operation_failed = True


@contextmanager
def check(stage, *, service=None, action=None):
    report = ACTIVE.get()
    if report is None or stage is None:
        yield
        return
    fields = {'check': stage}
    if service is not None:
        fields.update(service=service, action=action)
    report.event('check_started', **fields)
    start = monotonic()
    try:
        yield
    except BaseException as error:
        report.event('check_finished', outcome='stopped' if isinstance(error, (EOFError, KeyboardInterrupt)) else 'failed',
                     duration_ms=round((monotonic() - start) * 1000), **fields, **error_fields(error))
        raise
    else:
        report.event('check_finished', outcome='completed', duration_ms=round((monotonic() - start) * 1000), **fields)
