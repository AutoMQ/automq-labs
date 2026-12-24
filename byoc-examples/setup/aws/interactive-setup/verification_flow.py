"""Readiness and independent operations for wizard-owned native deployments."""
from contextlib import contextmanager
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path

from core import Back
from cluster_readiness import wait_for_endpoints, WAIT_SECONDS
from configuration_checkpoint import locked
from i18n import current_language, tr
from native_terraform_bundle import _status, _write
from native_terraform_lifecycle import NativeError, _control, _runner, _private_regular, _json, _digest, CONTROL, _read_journal
from readiness_wait import Observation, State
from verification import run, load_run, success
from verification_runners import (context, document, program, poll, read, require,
                                  validate_config, digest, DOCUMENT, LOCAL, TEMPORARY, POD,
                                  MANAGED_ACCESS, supports_local, supports_temporary, supports_pods)


def test_identity_hint(root, info):
    from certificates import test_client_directory
    import stat
    reference = info.get('test_mtls')
    if not reference:
        return ''
    try:
        directory = test_client_directory(root.parent, reference['id'])
        metadata = directory.lstat()
        path = directory / 'SSL.json'
        if (stat.S_ISDIR(metadata.st_mode) and metadata.st_uid == os.getuid()
                and not metadata.st_mode & 0o077 and _private_regular(path).st_size <= 1024 * 1024
                and _digest(path, private=True) == reference['sha256']):
            return tr('Test client CN: automq-test-{0}. Mount only {1} as /run/automq-client/SSL.json through your approved secret channel. The wizard does not upload it or grant Kafka permissions.', reference['id'], path)
    except (KeyError, TypeError, ValueError, NativeError, OSError):
        pass
    return tr('The original local test identity is missing or changed. Use the approved client mount. A CA alone cannot authenticate the client.')


def write_materials(root, info):
    folder = root / 'verification'
    folder.mkdir(mode=0o700)
    _write(folder / 'verification_client.py', program().decode())
    _write(folder / 'requirements.txt', 'confluent-kafka==2.16.1\n')
    if info['platform'] == 'eks':
        template = {'namespace': None, 'image': None, 'secret': ''}
        if info['mode'] == 'direct_eks':
            template['cluster_id'] = None
    else:
        _write(folder / (DOCUMENT + '.json'), json.dumps(document(), indent=2))
        common = dict(document_version=None, document_sha256=None)
        template = dict(common, ami=None, group=None, subnet=None, profile=None)
        _write(folder / 'reuse.example.json', json.dumps(dict(common, instance=None), indent=2))
    _write(folder / 'runner.example.json', json.dumps(template, indent=2))
    from native_operator_guide import client_guide, independent_client, wizard_reports
    if info.get('runtime_delivery'):
        _write(folder / 'README.md', client_guide(info))
        return
    _write(folder / 'README.md', '\n\n'.join([
        '# ' + tr('Verify Kafka from your client network'),
        *independent_client(info),
        *wizard_reports(info),
        '### ' + tr('For a separate managed client or EKS Job, follow the instructions below.'),
        tr('Copy runner.example.json to runner.json here. Supply approved resource references only. Do not put credentials in this file.'),
        tr('Install the pinned client library in /opt/automq/bin/python and place verification_client.py at /opt/automq/verification_client.py in your approved image. Client SHA-256: {0}', digest(program())),
        tr('For EKS, select an existing namespace and an approved image pinned by digest. Use an optional Secret with listener files. For direct EKS, supply the independently confirmed Kafka cluster ID.')
        if info['platform'] == 'eks' else
        tr('For EC2, provide an approved private subnet, client-only group, profile and AMI with SSM and Kafka access. Supply the registered document version and SHA-256. For reuse, start from reuse.example.json and a dedicated managed instance tagged AutoMQVerificationClient=dedicated.'),
        *([tr('The test client file SSL.json is private and separate from this export. Use the original approved file on the runner. The test certificate CN is automq-test-{0}. Grant no access beyond your approved test scope.', info['test_mtls']['id'])] if info.get('test_mtls') else []),
        tr('Mount approved test identities under /run/automq-client. SASL_SSL.json needs username, password, mechanism and ca. SSL.json needs certificate, key and ca. Use a client key, never the CA key. SASL_PLAINTEXT.json omits ca.'),
        tr('A separate topic is used for each listener. Each client sends 100 records and checks offsets and contents. Only that client network is tested. Inspect the report before retrying.'),
    ]) + '\n')


def runner_config(root, info):
    path = root / 'verification' / 'runner.json'
    require(_private_regular(path).st_size <= 8192)
    config = _json(path.read_bytes())
    require(config not in MANAGED_ACCESS)  # A runner file cannot authorize identity management.
    validate_config(info, config)
    require(_digest(path.parent / 'verification_client.py') == digest(program()))
    return config


PENDING = 'verification-pending'


def review(ui, info, cfg):
    ui.section(tr('Deployment resources'))
    ui.explain(tr('AWS account {0} · {1} · Kafka {2} · {3}',
                  info['account'], info['region'], info['name'], ', '.join(info['listeners'])))
    if cfg is not None:
        review_client(ui, info, cfg)


def review_client(ui, info, cfg):
    ui.section(tr('Client verification') if cfg else tr('Deployment only'))
    if cfg == PENDING:
        ui.explain(tr('Client verification is pending. Finish client setup and approve the check separately after deployment.'))
        return
    if cfg == POD:
        ui.explain('• ' + tr('This computer → EKS API → Kafka Pods in {0}. No image or Secret upload. This does not test the external load balancer or your application network.', info['namespace']))
        ui.explain('• ' + tr('Advanced · For an approved Job, use --verify-from with --verification-client custom.'))
        return
    if cfg in (LOCAL, TEMPORARY):
        ui.explain('• ' + tr('This machine will use the verified Console SSH connection. No new instance or SSM document is required. Only the network path from Console to Kafka is tested.'))
        if cfg == TEMPORARY:
            ui.explain(temporary_scope(info))
            ui.explain('• ' + tr('Console needs permission to manage this test access and remove test topics. Each listener sends and checks 100 messages. Failed cleanup stays in the report.'))
            return
        ui.explain('• ' + tr('Each listener needs permission to create, write, read and delete one temporary topic with 100 messages. The wizard checks the contents and removes its own topics.'))
        if info.get('test_mtls'):
            ui.explain('• ' + tr('mTLS uses the original local test identity. Authorize only the required Kafka test access for CN automq-test-{0}.', info['test_mtls']['id']))
        if 'SASL_SSL' in info['listeners']:
            ui.explain('• ' + tr('Have a Kafka SASL test username and password ready. Console credentials cannot be used.'))
        return
    if not cfg:
        ui.explain(tr('Skip client checks. No test client, test topic or verification permissions are needed.'))
        return
    if info['platform'] == 'eks':
        ui.explain('• ' + tr('One short-lived Job in {0} / {1}. Image: {2}', info['context'], cfg['namespace'], cfg['image']))
        keys = sorted(p + '.json' for p in info['listeners'] if p != 'PLAINTEXT')
        if keys:
            if cfg['secret']:
                ui.explain('• ' + tr('Mount only these keys from Secret {0} in the approved image: {1}. Use dedicated test identities only.', cfg['secret'], ', '.join(keys)))
            else:
                ui.explain('! ' + tr('No client Secret. These identities must already be available to the client or their checks will remain unverified: {0}', ', '.join(keys)))
        if info['mode'] == 'direct_eks':
            ui.explain('• ' + tr('Kafka cluster ID: {0}', cfg['cluster_id']))
    elif 'instance' in cfg:
        ui.explain('• ' + tr('Use dedicated managed client {0}. The wizard will not remove it.', cfg['instance']))
    else:
        ui.explain('• ' + tr('One private t3.small test instance in {0}. AMI {1}, group {2}, profile {3}. EC2 and storage charges apply.',
                      cfg['subnet'], cfg['ami'], cfg['group'], cfg['profile']))
    if info['platform'] == 'ec2':
        ui.explain('• ' + tr('SSM document {0} · version {1} · SHA-256 {2}', DOCUMENT, cfg['document_version'], cfg['document_sha256']))
    if set(info['listeners']) & {'PLAINTEXT', 'SASL_PLAINTEXT'}:
        ui.explain('! ' + tr('Plaintext listeners do not encrypt Kafka traffic. No new anonymous grants.'))
    ui.explain('• ' + tr('Each listener needs topic creation, read, write and deletion access. The client checks 100 records and removes its topics. Temporary compute may incur charges until cleanup succeeds.'))


def local_runner(ui, root, info, *, replacement=False):
    """Only collect approved resource references. No test credentials or grants."""
    path = root / 'verification' / 'runner.json'
    if replacement or not os.path.lexists(path):
        if not replacement and supports_local(info):
            return dict(LOCAL)
        if not replacement and supports_pods(info):
            return dict(POD)
        if info.get('test_mtls'):
            ui.explain(test_identity_hint(root, info))
        ui.explain(tr('Enter approved client references only. Keep passwords and client keys on the test client.'))
        def ask(label, current=None):
            return ui.prompt(label, current=current, remember=False)
        if info['platform'] == 'eks':
            cfg = dict(namespace=ask(tr('Test Job namespace'), info['namespace']),
                       image=ask(tr('Approved client image with @sha256 digest')),
                       secret=(ask(tr('Client Secret name, or leave blank for no mount'))
                               if set(info['listeners']) - {'PLAINTEXT'} else ''))
            if info['mode'] == 'direct_eks':
                cfg['cluster_id'] = ask(tr('Independently verified Kafka cluster ID'))
        else:
            from verification_runners import registered_document
            cfg = registered_document(info)
            if not cfg:
                ui.explain(tr('Could not verify the default SSM document. Use a version and hash approved by your administrator.'))
                cfg = dict(document_version=ask(tr('Approved SSM verification document version')),
                           document_sha256=ask(tr('SHA-256 of the approved SSM document')))
            instance = ask(tr('Dedicated managed test instance ID, or leave blank for a temporary client'))
            if instance:
                cfg['instance'] = instance
            else:
                cfg.update(ami=ask(tr('Approved test client AMI ID')),
                           group=ask(tr('Client security group ID')),
                           subnet=ask(tr('Client subnet in the reviewed network'),
                                      info['subnets'][0] if len(info['subnets']) == 1 else None),
                           profile=ask(tr('Approved client instance profile name')))
        validate_config(info, cfg)
        require(_digest(path.parent / 'verification_client.py') == digest(program()))
        return cfg
    return runner_config(root, info)


def deploy_only(ui, root, info):
    ui.explain(tr('No test resources will be created. Verify later from the same folder without deploying again.'))
    ui.show(verification_command(root, info))


def verification_command(root, info=None):
    from deployment_files import wizard_command
    from native_terraform_delivery import _aws_command
    command = shlex.join([*wizard_command(), '--lang', current_language(),
                          '--verify-from', str(root.absolute().parent)])
    return _aws_command(info, command) if info else command


def temporary_scope(info):
    if supports_pods(info):
        lines = [tr('Kafka {0} · {1} · {2}', info['name'], info['namespace'], ', '.join(info['listeners'])),
                 tr('Allow a local test through kubectl port forwarding. Test access is limited to this run’s topics from Pod loopback (127.0.0.1).')]
        if any(p.startswith('SASL') for p in info['listeners']):
            lines.append(tr('Create and remove a temporary SCRAM user for each SASL listener.'))
        if 'SSL' in info['listeners']:
            lines.append(tr('Use the original mTLS test certificate locally. Do not upload its key.') if info.get('test_mtls')
                         else tr('No local mTLS test certificate. This listener will remain unverified. Use an approved client for mTLS.'))
        lines.append(tr('Send and read 100 records per listener. Clean up this run’s topics and exact topic grants afterward.'))
        if set(info['listeners']) & {'PLAINTEXT', 'SASL_PLAINTEXT'}:
            lines.append(tr('Plaintext listeners do not encrypt Kafka traffic. No new anonymous grants.'))
        return '\n'.join(lines)
    lines = []
    if 'SASL_SSL' in info['listeners']:
        lines.append(tr('Create a temporary SASL user and remove it after the check.'))
    if 'SSL' in info['listeners']:
        lines.append(tr('Use the original test certificate for mTLS. Keep the certificate.'))
    lines.append(tr('Grant access only from Console to one test topic per listener. Remove these topics and grants afterward.'))
    return '\n'.join(lines)


def access_choice(ui, root, info, cfg, *, automatic=False):
    if (cfg not in (LOCAL, TEMPORARY) or not supports_temporary(info)
            or (not automatic and os.path.lexists(root / 'verification/runner.json'))):
        return dict(LOCAL) if cfg == TEMPORARY else cfg
    options = [('verify', tr('Use existing test access')),
               ('temporary', tr('Let Console prepare temporary access for this check'))]
    ui.explain(tr('Use a dedicated test identity, or authorize Console to prepare test access for this run.'))
    if 'SASL_SSL' in info['listeners']:
        ui.explain(tr('Temporary access requires permission to manage a test user, topic ACLs and test topics.'))
    else:
        ui.explain(tr('Temporary access uses the original mTLS certificate and requires permission to manage topic ACLs and test topics.'))
    selected = ui.choose(tr('How should the wizard access Kafka for verification?'), lambda: options,
                         lambda r: r[1], lambda r: r[0], options[0], refresh=False)[0]
    require(selected in ('verify', 'temporary'))
    return dict(TEMPORARY if selected == 'temporary' else LOCAL)


def deployment_choice(ui, root, info):
    return access_choice(ui, root, info, choose(ui, root, info))


def choose(ui, root, info):
    ui.explain(tr('Check that clients can write and read Kafka messages. Each listener uses its own temporary topic. You will review the scope before the check.'))
    options = [('verify', tr('Include a Kafka client check after deployment')),
               ('skip', tr('Deploy only and verify later'))]
    decision = ui.choose(tr('Check Kafka reads and writes?'), lambda: options, lambda r: r[1], lambda r: r[0],
                         options[1], refresh=False)[0]
    require(decision in ('verify', 'skip'))
    if decision == 'skip':
        if root:
            deploy_only(ui, root, info)
        return None
    if not os.path.lexists(root / 'verification/runner.json'):
        if supports_local(info):
            return dict(LOCAL)
        return PENDING
    try:
        return runner_config(root, info)
    except (NativeError, OSError, ValueError, TypeError, KeyError, RuntimeError):
        ui.explain(tr('The saved client configuration could not be verified. Keep it for review. Restore the approved configuration or move it aside before starting a new independent check.'))
        return PENDING


def check_choice(root, info, cfg):
    if cfg == POD:
        validate_config(info, cfg)
    elif cfg == TEMPORARY:
        require(supports_temporary(info) and not os.path.lexists(root / 'verification/runner.json'))
    elif cfg == LOCAL and not os.path.lexists(root / 'verification/runner.json'):
        require(supports_local(info))
    else:
        require(runner_config(root, info) == cfg)


def checked_output(stage, key, *, remaining=None):
    require(_status(stage) == 'installed')
    run = _runner(stage, _control(stage))
    value = run(['output', '-json', key], min(15, remaining()) if remaining else 15)
    require(_status(stage) == 'installed')
    return _json(value)


def original_vars(root, name):
    path = root.parent / 'state' / 'records' / (name + '.inputs.json')
    journal = _read_journal(root / name / CONTROL)
    require(journal and _digest(path, private=True) == journal['variables_sha256'])
    return _json(path.read_bytes())


def approved_kubeconfig(root, info):
    if not info.get('stages'):
        return None
    stage = ('kafka' if info['mode'] == 'direct_eks' else
             'console' if info['mode'] == 'new_console' else
             'accounts' if 'accounts' in info.get('eks_roots', {}) else None)
    return original_vars(root, stage)['kubeconfig_path'] if stage else None


def service_identity(info, root):
    if info.get('eks_forward'):
        from native_eks_forward import credentials
        return credentials(root, info)
    if info['mode'] == 'new_console':
        from cmp_sign import service_credentials
        return service_credentials(root.parent / 'state' / 'credentials' / 'cmp-credentials.json')
    return (os.environ.get('AUTOMQ_BYOC_ACCESS_KEY'), os.environ.get('AUTOMQ_BYOC_SECRET_KEY'))


@contextmanager
def console_client(root, info):
    from cleanup import CMP
    from console_access import https_origin
    if info.get('eks_forward'):
        from native_eks_forward import connection, endpoint
        require(original_vars(root, 'kafka')['console_endpoint'] == endpoint(info))
        with connection(root, info) as url:
            yield CMP(url, service_identity(info, root))
    elif info['mode'] == 'new_console' and info['platform'] == 'ec2':
        from native_terraform_ec2_bootstrap import console_connection, verify_source
        from cmp_sign import service_credentials
        binding = _json((root / 'bundle.json').read_bytes())['bootstrap']
        require(binding['source'] == '..')
        binding['source'] = str(root.parent)
        _, paths = verify_source(binding)
        with console_connection(root, binding) as url:
            yield CMP(url, service_credentials(paths['cmp-credentials']))
    else:
        url = https_origin(original_vars(root, 'kafka')['console_endpoint'])
        require(not info.get('console_origin') or info['console_origin'] == url)
        credentials = service_identity(info, root)
        require(all(credentials))
        yield CMP(url, credentials)


class ReadinessReported(ValueError):
    """A terminal diagnosis is already on screen."""


def ready(ui, root, info, cfg, token):
    stage = root / 'kafka'
    deadline = time.monotonic() + WAIT_SECONDS

    def remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError()
        return left

    if info['mode'] == 'direct_eks':
        require(checked_output(stage, 'release_name', remaining=remaining) == info['name'])
        require(checked_output(stage, 'release_status', remaining=remaining) == 'deployed')
        require(info['access'] != 'nlb')

        def bounded_read(args, timeout, *a, **kw):
            return read(args, min(timeout, remaining()), *a, **kw)

        kube, _ = context(info, info['context'], info['namespace'], bounded_read,
                          config=approved_kubeconfig(root, info))
        service = info['workload'] + '-controller-headless'

        def probe(timeout):
            obj = bounded_read(kube + ['get', 'endpoints', service, '--ignore-not-found', '-o', 'json'], timeout)
            if not obj:
                return Observation(State.PENDING)
            require(obj['metadata']['name'] == service and obj['metadata']['namespace'] == info['namespace'])
            for item in obj.get('subsets', []):
                if (any(row.get('ip') for row in item.get('addresses', [])) and
                        any(p.get('port') == 9092 and p.get('protocol', 'TCP') == 'TCP' for p in item.get('ports', []))):
                    remaining()
                    return Observation(State.READY)
            return Observation(State.PENDING)

        ui.explain(tr('Waiting up to 10 minutes for ready Kafka endpoints in namespace {0}.', info['namespace']))

        def progress(update):
            if update.attempts % 15 == 1:
                ui.explain(tr('Checking Kafka service endpoints · {0}s elapsed', int(update.elapsed)))
        try:
            poll(probe, remaining(), progress, deadline=deadline)
        except TimeoutError:
            ui.explain(tr('Kafka service endpoints were not ready within 10 minutes. Check the workload and Service in the selected namespace.'))
            raise ReadinessReported() from None
        return dict(run_id=token, cluster_id=cfg.get('cluster_id') if cfg else None,
                    endpoints={info['listeners'][0]: service + '.' + info['namespace'] + '.svc:9092'})
    if info.get('private_zone'):
        from native_private_zone import installed
        from native_terraform_ec2_bootstrap import KAFKA_VARS
        path = root.parent / 'state/records' / (KAFKA_VARS if info.get('initialization') else 'kafka.inputs.json')
        record = _read_journal(stage / CONTROL)
        require(record and _digest(path, private=True) == record['variables_sha256'])
        require(_json(path.read_bytes())['prepared_compute_specs']['dns_zone'] == installed(root, info))
    instance = checked_output(stage, 'instance_id', remaining=remaining)
    with console_client(root, info) as client:
        response = wait_for_endpoints(ui, client, dict(instanceId=instance, name=info['name']),
                                      WAIT_SECONDS, expected_protocols=set(info['listeners']), deadline=deadline)
    if not response:
        raise ReadinessReported()
    cluster, rows = response
    endpoints = {}
    for row in rows:
        protocol = row['protocol']
        for address in row['bootstrapServers'].split(','):
            require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,252}:[1-9]\d{0,4}', address.strip())
                    and int(address.rsplit(':', 1)[1]) <= 65535)
        if info.get('private_zone'):
            suffix = '.' + info['private_zone']['name']
            require(all(host.rsplit(':', 1)[0].strip().lower().rstrip('.').endswith(suffix)
                        for host in row['bootstrapServers'].split(',')))
        require(protocol not in endpoints)
        endpoints[protocol] = row['bootstrapServers']
    require(set(endpoints) == set(info['listeners']))
    remaining()
    return dict(run_id=token, cluster_id=cluster.get('kafkaClusterId'), endpoints=endpoints)


def cleanup_command(output, run_id):
    return shlex.join([sys.executable, str(Path(__file__).with_name('setup.py').absolute()),
                       '--verify-from', str(output), '--verification-action', 'cleanup', '--run-id', run_id])


def present(ui, log, *, deployment=False, info=None):
    data = log.data
    ui.result_heading(tr('Kafka client verification'))
    if data['ready'] and not deployment:
        ui.explain(tr('Kafka is ready. Check the client results below.'))
    if not data['ready']:
        ui.explain(tr('Kafka readiness is unconfirmed. Check the recorded cluster ID, service status and addresses before retrying verification.'))
    elif data['config'] == POD and data.get('failure'):
        ui.explain(tr('Check the original EKS context, private DNS, pods/portforward access and Console test permissions. Do not redeploy Kafka.'))
    elif data.get('failure') == 'verify' and data['config'] == TEMPORARY:
        ui.explain(tr('Check the original Console connection, cluster ID and test permissions. No further access was requested.'))
    elif data.get('failure') == 'client' and data['config'] in (LOCAL, TEMPORARY):
        ui.explain(tr('Check OpenSSH, the original Console key, the verified host record and the deployment folder. Do not replace the host key.'))
    elif data.get('failure') == 'client':
        ui.explain(tr('The test client was not ready. Check the approved image, client network and runner permissions.'))
    labels = {'passed': tr('Passed'), 'failed': tr('Failed'), 'unverified': tr('Not verified'),
              'clean': tr('Clean'), 'incomplete': tr('Incomplete'), 'not_needed': tr('Not needed')}
    for protocol in (data.get('target') or {}).get('endpoints', {}):
        row = data['listeners'].get(protocol)
        if not row:
            ui.explain('• ' + tr('{0} · No verified result. Inspect the runner and its network.', protocol))
            continue
        ui.explain('• ' + tr('{0} · {1} · {2}/100 records · Topic cleanup: {3}', protocol, labels[row['status']],
                      row['count'], labels[row['cleanup']]))
        if data['config'] == POD and row['status'] != 'passed':
            if row['phase'] == 'identity':
                ui.explain(tr('Check the original CA, mTLS test identity and Console permissions for temporary users and grants.'))
            elif row['phase'] == 'metadata':
                ui.explain(tr('Check the advertised broker names, ports, Pod mapping, TLS names and Kafka cluster ID.'))
            else:
                ui.explain(tr('Last client phase: {0}. Check the listener, cluster ID, topic permissions and message integrity.', row['phase']))
            if protocol == 'PLAINTEXT':
                ui.explain(tr('Anonymous access was not changed. Check the existing Kafka policy.'))
        elif data['config'] == TEMPORARY and row['phase'] == 'identity':
            ui.explain(tr('Check the local test certificate and CA, conflicting access and Console permissions. You can retry with an approved test identity.'))
        elif data['config'] == LOCAL and row['phase'] == 'identity':
            ui.explain(tr('Restore the approved mTLS client certificate, private key and CA for this deployment.') if protocol == 'SSL'
                       else tr('Provide the authorized Kafka SASL test user, mechanism, password and trusted server CA.'))
        elif data['config'] in (LOCAL, TEMPORARY) and row['phase'] == 'metadata':
            ui.explain(tr('Check the SSH connection, private DNS and listener access from Console, TLS trust, Kafka credentials and cluster ID.'))
        elif row['phase'] == 'identity':
            ui.explain(tr('For mTLS, mount SSL.json with the client certificate, client key and trust chain. A CA alone is insufficient.')
                       if protocol == 'SSL' else tr('Provide the approved listener identity on the client, then retry.'))
        elif row['status'] != 'passed':
            if row['phase'] == 'identity':
                ui.explain(tr('Check the original CA, mTLS test identity and Console permissions for temporary users and grants.'))
            elif row['phase'] == 'metadata':
                ui.explain(tr('Check the advertised broker names, ports, Pod mapping, TLS names and Kafka cluster ID.'))
            else:
                ui.explain(tr('Last client phase: {0}. Check the listener, cluster ID, topic permissions and message integrity.', row['phase']))
    ui.section(tr('Cleanup and report'))
    for key, value in data.get('access', {}).items():
        if key != 'scope':
            label = tr('Temporary SASL user') if key in ('user', 'plain_user') else tr('{0} test ACLs', key)
            result = tr('Access denied. Check Console permissions.') if value == 'denied' else (
                labels['clean'] if value == 'clean' else labels['incomplete'])
            ui.explain('• ' + tr('{0} · {1}', label, result))
    ui.explain(tr('Verification cleanup: {0}', labels[data['cleanup']]))
    ui.show(tr('Report: {0}', log.path.absolute() / 'report.json'))
    if data['cleanup'] == 'clean' and not success(data):
        ui.section(tr('Retry client verification'))
        ui.show(verification_command(log.path.parents[1], info))
    if data['cleanup'] != 'clean':
        ui.section(tr('Review remaining test resources'))
        if 'pending' in data.get('access', {}).values():
            ui.explain(tr('Console did not confirm a change. Check this run in Console before cleanup. Do not delete by name alone.'))
        if any(row['cleanup'] == 'incomplete' and 'topic_id' not in row for row in data['listeners'].values()):
            ui.explain(tr('Kafka did not confirm the topic ID. Check this run in Console before cleanup. The wizard will not delete by name alone.'))
        ui.explain(tr('Keep the deployment folder. Review ownership before retrying cleanup.'))
        ui.show(cleanup_command(log.path.parents[2], data['run_id']))


def verify(ui, root, info, cfg, *, action='run', previous=None, deployment=False, reviewed=None):
    require(action in ('run', 'retry', 'status', 'cleanup') and (action == 'run') == (previous is None))
    if action == 'status':
        require(re.fullmatch('[a-f0-9]{32}', previous))
        log = load_run(root / 'verification-runs' / previous, info)
        present(ui, log)
        return 0 if success(log.data) else 1
    def resolve(options, token):
        from native_eks_forward import ForwardError
        try:
            target = ready(ui, root, info, options, token)
        except ForwardError as error:
            ui.explain(error.message)
            raise
        if deployment:
            from native_terraform_delivery import _ready_page
            _ready_page(ui, root, info)
        return target

    log = run(ui, root, info, cfg, resolve, previous=previous, cleanup=action == 'cleanup',
              **({'reviewed': reviewed} if reviewed is not None else {}))
    if deployment and not log.data['ready']:
        from native_terraform_delivery import recheck_hint
        recheck_hint(ui, root)
    present(ui, log, deployment=deployment, info=info)
    return 0 if (log.data['cleanup'] == 'clean' if action == 'cleanup' else success(log.data)) else 1


def independent(ui, source, action, token, *, client=None):
    from native_terraform_delivery import folder, load
    root = folder(source)
    info = None
    try:
        with locked(root.parent), locked(root):
            info = load(root)
            result = _independent_locked(ui, root, info, action, token, client=client)
            if result is None and action == 'run':
                deploy_only(ui, root, info)
            return result or 0
    except (Back, EOFError):
        deploy_only(ui, root, info)
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception:
        ui.explain(tr('Verification stopped. Check the original delivery, runner.json, run ID and any pending cleanup. No deployment plan was applied.'))
        return 1


def offer_external(ui, root, info):
    if info['platform'] == 'eks':
        ui.explain(tr('This path needs an approved verification image and test identities in EKS. The server image cannot substitute for a client.'))
        if info['mode'] == 'direct_eks':
            ui.explain(tr('Direct Helm also requires the Kafka protocol cluster ID from an independent trusted source.'))
    else:
        ui.explain(tr('This path needs the approved SSM document and a dedicated test instance or an approved AMI, profile and security group.'))
    ui.show(str(root / 'verification/README.md'))
    options = [('later', tr('Verify later')), ('custom', tr('Use an approved client'))]
    if ui.choose(tr('Is a test client available?'), lambda: options, lambda r: r[1], lambda r: r[0],
                 options[0], refresh=False, allow_manual_entry=False)[0] != 'custom':
        return False
    return True


def _independent_locked(ui, root, info, action, token, *, client=None):
    """Both callers hold the deployment and Terraform locks. None means declined."""
    cfg = None
    saved = root / 'verification/runner.json'
    existing = os.path.lexists(saved)
    new_client = False
    if action != 'status':
        if action == 'run':
            require(token is None)
            automatic = supports_pods(info) or supports_local(info)
            if client == 'auto':
                if not automatic:
                    ui.explain(tr('Automatic verification needs a reviewed EKS Pod route or a supported Console SSH route. Use an approved client instead.'))
                    return 1
                cfg = dict(POD if supports_pods(info) else LOCAL)
            elif existing and not client:
                try:
                    cfg = runner_config(root, info)
                except (NativeError, OSError, ValueError, TypeError, KeyError):
                    ui.explain(tr('The saved client configuration could not be verified. Keep it for review. Restore the approved configuration or move it aside before starting a new independent check.'))
                    if not ui.confirm_dialog(tr('Set up a new check for this run?'),
                            tr('Keep the saved file unchanged. Review the new client and access before starting.'),
                            accept=tr('Set up verification'), decline=tr('Keep the files and stop')):
                        ui.show(verification_command(root, info))
                        return 1
                    client = 'auto' if automatic else 'custom'
            if existing and not client:
                ui.explain(tr('To choose a different approved client for one check, decline and run:'))
                ui.show(verification_command(root, info) + ' --verification-client custom')
            if existing and automatic and not client:
                ui.explain(tr('Using the saved client. To switch to the built-in client, decline and run:'))
                ui.show(verification_command(root, info) + ' --verification-client auto')
            if not cfg and (client == 'custom' or not automatic):
                if client != 'custom' and not offer_external(ui, root, info):
                    return None
                try:
                    cfg = local_runner(ui, root, info, replacement=True)
                except (ValueError, NativeError, OSError):
                    ui.explain(tr('Check the approved client references in {0}. Nothing was started.', root / 'verification/README.md'))
                    ui.show(verification_command(root, info))
                    return 1
                new_client = not existing
            if not cfg:
                cfg = dict(POD if supports_pods(info) else LOCAL)
        else:
            require(token and re.fullmatch('[a-f0-9]{32}', token))
            cfg = load_run(root / 'verification-runs' / token, info).data['config']
        if action != 'cleanup':
            cfg = access_choice(ui, root, info, cfg, automatic=client == 'auto')
        if action == 'cleanup' and cfg in MANAGED_ACCESS:
            ui.explain(tr('Remove only the recorded test topics, grants and temporary user from this run. Do not create new access.'))
        else:
            review(ui, info, cfg)
        if not ui.confirm_dialog(tr('Clean up only this verification run?') if action == 'cleanup'
                                 else tr('Start an independent client check?'),
                                 temporary_scope(info) if cfg in MANAGED_ACCESS and action != 'cleanup'
                                 else tr('This operation will not apply or destroy the deployment.'),
                                 accept=tr('Confirm and continue'), decline=tr('Keep the files and stop')):
            return None
    if action in ('run', 'retry'):
        if cfg == POD:
            require(_digest(root / 'verification/verification_client.py') == digest(program()))
        if new_client:
            from native_terraform_ec2_bootstrap import _write_private
            _write_private(saved, cfg)
        if cfg in MANAGED_ACCESS:
            validate_config(info, cfg)
        if action == 'run' and (existing or new_client) and not client:
            require(runner_config(root, info) == cfg)
    return verify(ui, root, info, cfg, action=action, previous=token)


def offer_after_deployment(ui, root, info):
    from wizard_diagnostics import record_event

    ui.section(tr('Deployment succeeded · {0}', info['name']))
    ui.set_step_info([info['name'], info['region'], ', '.join(info['listeners'])], [])
    ui.explain(tr('Each listener gets a temporary topic for 100 messages. Review test access and any temporary client costs before starting. The wizard attempts cleanup afterward.'))
    available = supports_local(info) or supports_pods(info) or os.path.lexists(root / 'verification/runner.json')
    options = [('verify', tr('Verify now (recommended)') if available else tr('Use an approved client')),
               ('skip', tr('Verify later'))]
    try:
        choice = ui.choose(tr('Verify Kafka message delivery now?'), lambda: options,
                           lambda row: row[1], lambda row: row[0], options[0 if available else 1],
                           refresh=False, allow_manual_entry=False)[0]
        require(choice in ('verify', 'skip'))
        if choice == 'verify':
            record_event('post_deployment_verification', outcome='requested')
            result = _independent_locked(ui, root, info, 'run', None, client=None if available else 'custom')
            if result is not None:
                record_event('post_deployment_verification', outcome='failed' if result else 'passed')
                return result
    except (Back, EOFError):
        pass
    except KeyboardInterrupt:
        record_event('post_deployment_verification', outcome='interrupted')
        ui.explain(tr('Verification interrupted. Check the run report and cleanup status before retrying.'))
        ui.show(verification_command(root, info))
        return 130
    except Exception:
        record_event('post_deployment_verification', outcome='failed')
        ui.explain(tr('Check client access, the saved configuration and any unfinished cleanup. Retry verification without redeploying.'))
        ui.show(verification_command(root, info))
        return 1
    record_event('post_deployment_verification', outcome='not_started')
    ui.explain(tr('Message verification was not started. Run this command later without redeploying.'))
    ui.show(verification_command(root, info))
    return 0
