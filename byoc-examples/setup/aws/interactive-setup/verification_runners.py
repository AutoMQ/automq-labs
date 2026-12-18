"""One private client per verification run. No shell or cloud creation via CLI."""
import base64
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import uuid

from native_terraform_bundle import _status, _write
from native_terraform_check import VERIFY_KIND, preflight
from native_terraform_foundation import VERSION
from native_terraform_lifecycle import _control, _package, _runner, lifecycle
from readiness_wait import wait, Observation, Policy, State
import verification_client

DOCUMENT = 'AutoMQ-VerifyKafka-v1'
CLIENT = '/opt/automq/verification_client.py'
DNS = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
INSTANCE = r'i-[a-f0-9]{8,17}'
UUID = r'[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}'
DIGEST = r'[a-f0-9]{64}'
IMAGE = r'[a-z0-9][a-z0-9./_-]+@sha256:' + DIGEST


def require(condition):
    if not condition:
        raise ValueError('binding')


def digest(data):
    return sha256(data).hexdigest()


def program():
    return Path(verification_client.__file__).read_bytes()


def document():
    # Provisioned independently by the operator. SSM accepts only the encoded
    # data envelope. The command itself is never taken from an input file.
    return {'schemaVersion': '2.2', 'description': 'AutoMQ listener verification',
            'parameters': {'Payload': {'type': 'String', 'interpolationType': 'ENV_VAR',
                                       'allowedPattern': '^[A-Za-z0-9+/=]+$'}},
            'mainSteps': [{'action': 'aws:runShellScript', 'name': 'VerifyKafka', 'inputs': {
                'timeoutSeconds': '390', 'runCommand': [
                    'set -eu', f'echo "{digest(program())}  {CLIENT}" | sha256sum -c - --status',
                    f'exec /opt/automq/bin/python -I {CLIENT} "$SSM_Payload"']}}]}


def read(args, timeout, data=None, *, text=False):
    raw = subprocess.run(args, input=None if data is None else json.dumps(data).encode(),
                         timeout=timeout, capture_output=True, check=True).stdout
    require(len(raw) <= 1024 * 1024)
    if text:
        return raw.decode('utf-8')
    return json.loads(raw) if raw.strip() else None


def aws(region, service, action, *args):
    return ['aws', service, action, '--region', region, '--no-cli-pager', '--output', 'json', *args]


class AccountMismatch(ValueError):
    pass


def account(info, call):
    value = call(aws(info['region'], 'sts', 'get-caller-identity'), 10)['Account']
    require(isinstance(value, str) and re.fullmatch('[0-9]{12}', value))
    if value != info['account']:
        raise AccountMismatch()


def registered_document(info):
    """Suggest only the exact registered client. The review still authorizes its use."""
    try:
        account(info, read)
        doc = read(aws(info['region'], 'ssm', 'describe-document', '--name', DOCUMENT), 10)['Document']
        version, checksum = doc['DefaultVersion'], doc['Hash']
        require(doc['Name'] == DOCUMENT and doc['Owner'] == info['account'] and doc['DocumentVersion'] == version
                and doc['Status'] == 'Active' and doc['HashType'] == 'Sha256'
                and re.fullmatch(DIGEST, checksum) and re.fullmatch('[1-9][0-9]*', version))
        current = read(aws(info['region'], 'ssm', 'get-document', '--name', DOCUMENT,
                           '--document-version', version, '--document-format', 'JSON'), 10)
        require(current['Status'] == 'Active' and current['DocumentVersion'] == version
                and json.loads(current['Content']) == document())
        return dict(document_version=version, document_sha256=checksum)
    except AccountMismatch:
        raise
    except (ValueError, KeyError, TypeError, subprocess.SubprocessError, OSError):
        return None


def context(info, kube, namespace, call, config=None, *, allow_missing=False):
    name = kube.split('/')[-1]
    require(re.fullmatch(r'arn:aws(?:-cn|-us-gov)?:eks:[a-z0-9-]+:[0-9]{12}:cluster/[A-Za-z0-9_-]+', kube))
    remote = call(aws(info['region'], 'eks', 'describe-cluster', '--name', name,
                      '--query', 'cluster.{arn:arn,endpoint:endpoint,status:status}'), 12)
    require(remote['arn'] == kube and remote['status'] == 'ACTIVE' and re.fullmatch(DNS, namespace))
    prefix = ['kubectl', '--context', kube, '--namespace', namespace]
    if config:
        prefix.extend(['--kubeconfig', config])
    local = call(prefix + ['config', 'view', '--minify', '-o',
                           'jsonpath={.clusters[0].cluster.server}'], 10, None, text=True)
    require(local.strip() == remote['endpoint'])
    ns = call(prefix + ['get', 'namespace', namespace, '-o', 'json'] +
              (['--ignore-not-found'] if allow_missing else []), 10)
    if allow_missing and ns is None:
        require(call(prefix + ['auth', 'can-i', 'create', 'namespaces'], 10, text=True).strip() == 'yes')
        return prefix, None
    require(ns['metadata']['name'] == namespace and ns['status']['phase'] == 'Active')
    return prefix, ns['metadata']['uid']


LOCAL = {'transport': 'pinned-ssh-tls-v1'}
TEMPORARY = dict(LOCAL, access='temporary-topic-v1')


POD = {'transport': 'eks-pod-forward-v1', 'access': 'temporary-topic-v1'}
MANAGED_ACCESS = (TEMPORARY, POD)
IN_PROCESS = (LOCAL, *MANAGED_ACCESS)


def supports_pods(info):
    return (info['platform'] == 'eks' and info['mode'] in ('new_console', 'existing_console')
            and bool(info.get('private_zone') and info.get('context') and info.get('namespace')
                     and info.get('workloads', {}).get('cluster', {}).get('serviceAccount'))
            and (info['mode'] == 'new_console' or 'accounts' in info.get('eks_roots', {}))
            and bool(info['listeners']) and set(info['listeners']) <= set(verification_client.PROTOCOLS))


def supports_temporary(info):
    return (supports_local(info) and ('SSL' not in info['listeners'] or
            bool(re.fullmatch('[a-f0-9]{32}', (info.get('test_mtls') or {}).get('id', '')))))


def supports_local(info):
    return (info['platform'] == 'ec2' and info['mode'] == 'new_console'
            and info.get('runtime_delivery') == 'ssh-stdin-v1'
            and bool(info['listeners']) and set(info['listeners']) <= {'SSL', 'SASL_SSL'})


def validate_config(info, cfg):
    if cfg == POD:
        require(supports_pods(info))
        return
    if cfg == TEMPORARY:
        require(supports_temporary(info))
        return
    if cfg == LOCAL:
        require(supports_local(info))
        return
    if info['platform'] == 'eks':
        fields = {'namespace': DNS, 'image': IMAGE, 'secret': DNS + '|'}
        if info['mode'] == 'direct_eks':
            fields['cluster_id'] = r'[A-Za-z0-9_-]{1,128}'
    else:
        fields = {'document_version': '[1-9][0-9]*', 'document_sha256': DIGEST}
        if 'instance' in cfg:
            fields.update(instance=INSTANCE)
        else:
            fields.update(ami='ami-[a-f0-9]{8,17}', subnet='subnet-[a-f0-9]{8,17}',
                          group='sg-[a-f0-9]{8,17}', profile=r'[A-Za-z0-9_+=,.@-]{1,128}')
            require(cfg.get('subnet') in info['subnets'])
    require(set(cfg) == set(fields))
    for key, pattern in fields.items():
        require(type(cfg[key]) is str and re.fullmatch(pattern, cfg[key]))


def ec2_files(info, cfg, run):
    validate_config(info, cfg)
    require(re.fullmatch('[a-f0-9]{32}', run))
    ordinary = dict(name='automq-verify-' + run, region=info['region'], account=info['account'],
                    **{key: cfg[key] for key in ('ami', 'subnet', 'group', 'profile')})
    values = json.dumps({'ordinary': ordinary}, sort_keys=True)
    root = {
        'terraform': {'required_version': '>= 1.9.0, < 2.0.0',
                      'required_providers': {'aws': {'source': 'hashicorp/aws', 'version': '= ' + VERSION}}},
        'variable': {'ordinary': {'type': 'any', 'nullable': False}},
        'provider': {'aws': {'region': info['region'], 'allowed_account_ids': [info['account']]}},
        'resource': {'aws_instance': {'verifier': {
            'ami': cfg['ami'], 'instance_type': 't3.small', 'subnet_id': cfg['subnet'],
            'vpc_security_group_ids': [cfg['group']], 'iam_instance_profile': cfg['profile'],
            'associate_public_ip_address': False, 'metadata_options': {'http_tokens': 'required'},
            'root_block_device': {'encrypted': True, 'delete_on_termination': True},
            'tags': {'Name': ordinary['name'], 'AutoMQVerificationRun': run},
        }}},
        'output': {'client_id': {'value': '${aws_instance.verifier.id}'}}}
    files = {'main.tf.json': json.dumps(root, sort_keys=True), 'ordinary.auto.tfvars.json': values,
             'README.md': 'Temporary private client. This state belongs only to run ' + run + '.\n'}
    files['manifest.json'] = json.dumps(dict(schema_version=1, kind=VERIFY_KIND,
        provider_version=VERSION, status='requires_prepared_target', owned_resource='aws_instance.verifier',
        required_external_inputs=[], file_sha256={k: digest(v.encode()) for k, v in files.items()}), sort_keys=True)
    return files


def job(cfg, name, payload, listeners=verification_client.PROTOCOLS):
    user = {'allowPrivilegeEscalation': False, 'capabilities': {'drop': ['ALL']},
            'readOnlyRootFilesystem': True, 'runAsNonRoot': True, 'runAsUser': 65532}
    container = dict(name='verify', image=cfg['image'], command=['/opt/automq/bin/python', '-I', CLIENT],
                     args=[payload], securityContext=user,
                     resources={'limits': {'cpu': '1', 'memory': '384Mi'}})
    pod = dict(automountServiceAccountToken=False, restartPolicy='Never', containers=[container],
               securityContext={'seccompProfile': {'type': 'RuntimeDefault'}})
    keys = sorted(set(listeners) - {'PLAINTEXT'})
    if cfg['secret'] and keys:
        container['volumeMounts'] = [dict(name='identity', mountPath='/run/automq-client', readOnly=True)]
        pod['volumes'] = [dict(name='identity', secret={
            'secretName': cfg['secret'], 'optional': True,
            'items': [{'key': p + '.json', 'path': p + '.json'} for p in keys]})]
    return dict(apiVersion='batch/v1', kind='Job', metadata=dict(name=name, namespace=cfg['namespace']),
                spec=dict(activeDeadlineSeconds=390, ttlSecondsAfterFinished=600, backoffLimit=0,
                          template={'spec': pod}))


def poll(probe, seconds, progress, *, deadline=None):
    def observe(budget):
        try:
            return probe(budget.timeout())
        except subprocess.TimeoutExpired:
            return Observation(State.RETRYABLE)
    result = wait(observe, Policy(seconds, 4, 12), on_progress=progress, deadline=deadline)
    if result.state != State.READY:
        raise TimeoutError() if result.state == State.TIMED_OUT else ValueError('not ready')
    return result.last.value


class Runner:
    def __init__(self, info, cfg, path, ui, call=read):
        validate_config(info, cfg)
        self.info, self.cfg, self.path, self.ui = info, cfg, path, ui
        self.call = call

    def progress(self, update):
        if update.attempts == 1 or update.attempts % 5 == 0:
            from i18n import tr
            self.ui.explain(tr('Verification client · {0}s elapsed, {1}s remaining',
                               int(update.elapsed), int(update.remaining)))

    def start(self, journal):
        account(self.info, self.call)
        self.prepare(journal)

    def submit(self, journal, cleanup):
        request = dict(target=journal.data['target'], cleanup=cleanup)
        payload = base64.b64encode(json.dumps(request).encode()).decode()
        require(len(payload) <= 14000)
        self.launch(journal, payload)


class JobRunner(Runner):
    def prepare(self, journal):
        config = None
        if self.info.get('context') and 'stages' in self.info:
            from verification_flow import approved_kubeconfig
            config = approved_kubeconfig(self.path.parent.parent, self.info)
        self.kube, uid = context(self.info, self.info['context'], self.cfg['namespace'], self.call, config=config)
        if 'namespace_uid' in journal.data:
            require(journal.data['namespace_uid'] == uid)
        journal.update(namespace_uid=uid)

    def launch(self, journal, payload):
        name = 'automq-test-' + uuid.uuid4().hex
        journal.update(job=name, uid=None)
        created = self.call(self.kube + ['create', '-f', '-', '-o', 'json'], 20, job(self.cfg, name, payload, self.info['listeners']))
        meta = created['metadata']
        require(meta['name'] == name and meta['namespace'] == self.cfg['namespace'] and re.fullmatch(UUID, meta['uid']))
        journal.update(uid=meta['uid'])

        self.collect(journal)

    def collect(self, journal):
        name = journal.data['job']

        def inspect(timeout):
            current = self.lookup(journal, timeout)
            if not current:
                return Observation(State.FAILED)
            status = current.get('status', {})
            if status.get('failed') or status.get('succeeded'):
                return Observation(State.READY, status.get('succeeded') == 1)
            return Observation(State.PENDING)

        success = poll(inspect, 410, self.progress)
        raw = self.call(self.kube + ['logs', 'job/' + name, '-c', 'verify'], 10, None, text=True)
        journal.capture(raw)
        require(success)

    def lookup(self, journal, timeout):
        name = journal.data['job']
        require(re.fullmatch('automq-test-[a-f0-9]{32}', name))
        current = self.call(self.kube + ['get', 'job', name, '--ignore-not-found', '-o', 'json'], timeout)
        if current:
            require(current['metadata']['uid'] == journal.data['uid'] and journal.data['uid'])
        return current

    def cleanup(self, journal):
        if not journal.data.get('job'):
            return
        self.start(journal)
        if self.lookup(journal, 10):
            if journal.data['pending']:
                try:
                    self.collect(journal)
                except Exception:
                    # A prior submit may have stopped before a complete
                    # receipt. The Job is still ours; don't adopt any topic.
                    pass
            path = '/apis/batch/v1/namespaces/' + self.cfg['namespace'] + '/jobs/' + journal.data['job']
            self.call(self.kube + ['delete', '--raw', path, '-f', '-'], 15,
                      dict(apiVersion='v1', kind='DeleteOptions', propagationPolicy='Foreground',
                           preconditions={'uid': journal.data['uid']}))
            poll(lambda t: Observation(State.PENDING if self.lookup(journal, t) else State.READY), 60, self.progress)
        journal.update(job=None, uid=None)


class ManagedClient(Runner):
    def api(self, service, action, *args, timeout=12):
        return self.call(aws(self.info['region'], service, action, *args), timeout)

    def root(self, journal, create=False):
        directory = self.path / 'client'
        files = ec2_files(self.info, self.cfg, journal.data['run_id'])
        if create:
            directory.mkdir(mode=0o700)
            for name, text in files.items():
                _write(directory / name, text)
        require(not directory.is_symlink() and directory.resolve() == directory)
        for name, text in files.items():
            require(not (directory / name).is_symlink() and (directory / name).read_text() == text)
        _package(directory)
        return directory

    def apply(self, journal, operation):
        """Only the pre-authorized isolated client may use this admission check."""
        directory = self.root(journal)

        def check(action, change):
            require(journal.path == self.path and journal.data['run_id'] == self.path.name
                    and journal.data['config'] == self.cfg and journal.data['root_reserved'])
            expected = json.loads(ec2_files(self.info, self.cfg, self.path.name)['main.tf.json'])
            instance = expected['resource']['aws_instance']['verifier']
            deleting = operation == 'uninstall'
            require(action == ('delete' if deleting else 'create'))
            fields = change['before' if deleting else 'after']
            require(not change.get('after' if deleting else 'before'))
            for key in ('ami', 'subnet_id', 'instance_type', 'iam_instance_profile', 'associate_public_ip_address'):
                require(fields[key] == instance[key])
            require(fields['vpc_security_group_ids'] == instance['vpc_security_group_ids']
                    and all(fields['tags'].get(k) == v for k, v in instance['tags'].items())
                    and not any(fields.get(k) for k in ('key_name', 'user_data', 'user_data_base64', 'launch_template')))
            if deleting:
                require(re.fullmatch(INSTANCE, fields['id']) and fields['id'] == journal.data['instance'])
            else:
                for name in ('metadata_options', 'root_block_device'):
                    block = fields[name]
                    if isinstance(block, list):
                        require(len(block) == 1)
                        block = block[0]
                    require(all(block.get(k) == v for k, v in instance[name].items()))
            self.root(journal)  # compare to generated files again after plan inspection

        require(lifecycle(self.ui, directory, operation, verification_owner=self.path,
                          verify_client_plan=check) == 0)

    def temporary(self, journal):
        first = not journal.data.get('root_reserved')
        journal.update(root_reserved=True)
        directory = self.root(journal, first)
        if first:
            if preflight(directory)[0] == 'dependency_unprepared':
                _runner(directory, _control(directory))(['init', '-input=false', '-no-color'], 180)
            self.apply(journal, 'deploy')
        require(_status(directory) == 'installed')
        raw = _runner(directory, _control(directory))(['output', '-json', 'client_id'], 15)
        client = json.loads(raw)
        require(re.fullmatch(INSTANCE, client) and journal.data.get('instance', client) == client)
        journal.update(instance=client)
        return client

    def instance(self, client, run):
        require(re.fullmatch(INSTANCE, client))
        rows = self.api('ec2', 'describe-instances', '--instance-ids', client,
                        '--query', 'Reservations[].Instances[].{id:InstanceId,vpc:VpcId,subnet:SubnetId,'
                        'tags:Tags,state:State.Name,ami:ImageId,public:PublicIpAddress,profile:IamInstanceProfile.Arn,'
                        'groups:SecurityGroups[].GroupId}')
        require(len(rows) == 1 and rows[0]['id'] == client and rows[0]['vpc'] == self.info['vpc'])
        item = rows[0]
        tags = {row['Key']: row['Value'] for row in item['tags']}
        if 'instance' in self.cfg:
            require(client == self.cfg['instance'] and tags.get('AutoMQVerificationClient') == 'dedicated')
        else:
            require(tags.get('AutoMQVerificationRun') == run and item['ami'] == self.cfg['ami']
                    and item['subnet'] == self.cfg['subnet'] and not item.get('public')
                    and item['groups'] == [self.cfg['group']]
                    and item['profile'].endswith('/' + self.cfg['profile']))
        return item['state']

    def check_document(self):
        doc = self.api('ssm', 'get-document', '--name', DOCUMENT, '--document-version',
                       self.cfg['document_version'], '--document-format', 'JSON')
        require(doc['Status'] == 'Active' and doc['DocumentVersion'] == self.cfg['document_version']
                and json.loads(doc['Content']) == document())
        if 'Hash' in doc:
            require(doc['HashType'] == 'Sha256' and doc['Hash'] == self.cfg['document_sha256'])

    def prepare(self, journal):
        self.check_document()
        client = self.cfg.get('instance') or self.temporary(journal)
        journal.update(instance=client)
        require(self.instance(client, journal.data['run_id']) in ('pending', 'running'))

        def probe(timeout):
            rows = self.api('ssm', 'describe-instance-information', '--filters',
                            'Key=InstanceIds,Values=' + client, timeout=timeout)['InstanceInformationList']
            if not rows:
                return Observation(State.PENDING)
            require(len(rows) == 1 and rows[0]['InstanceId'] == client)
            status = rows[0]['PingStatus']
            if status == 'Online':
                return Observation(State.READY)
            return Observation(State.PENDING if status == 'ConnectionLost' else State.FAILED)

        poll(probe, 240, self.progress)

    def launch(self, journal, payload):
        instance = journal.data['instance']
        require(self.instance(instance, journal.data['run_id']) == 'running')
        journal.update(command_pending=True, command=None)
        reply = self.api('ssm', 'send-command', '--instance-ids', instance, '--document-name', DOCUMENT,
                         '--document-version', self.cfg['document_version'], '--document-hash-type', 'Sha256',
                         '--document-hash', self.cfg['document_sha256'], '--timeout-seconds', '60',
                         '--parameters', json.dumps({'Payload': [payload]}))['Command']
        require(reply['InstanceIds'] == [instance] and re.fullmatch(UUID, reply['CommandId']))
        journal.update(command=reply['CommandId'])
        self.collect(journal)

    def collect(self, journal):
        instance, command = journal.data['instance'], journal.data['command']
        require(re.fullmatch(INSTANCE, instance) and re.fullmatch(UUID, command))

        def probe(timeout):
            result = self.api('ssm', 'list-command-invocations', '--command-id', command,
                              '--instance-id', instance, '--details', timeout=timeout)['CommandInvocations']
            if not result:
                return Observation(State.PENDING)
            require(len(result) == 1 and result[0]['CommandId'] == command and result[0]['InstanceId'] == instance
                    and result[0]['DocumentName'] == DOCUMENT)
            if result[0]['Status'] in ('Pending', 'InProgress', 'Delayed', 'Cancelling'):
                return Observation(State.PENDING)
            return Observation(State.READY, result[0]['Status'])

        status = poll(probe, 460, self.progress)
        result = self.api('ssm', 'get-command-invocation', '--command-id', command, '--instance-id', instance)
        require(result['CommandId'] == command and result['InstanceId'] == instance)
        journal.update(command_pending=False)
        journal.capture(result['StandardOutputContent'])
        require(status == 'Success' and result['ResponseCode'] == 0)

    def cleanup(self, journal):
        if not journal.data.get('root_reserved') and not journal.data.get('command_pending'):
            return
        account(self.info, self.call)
        if journal.data.get('command_pending'):
            try:
                self.collect(journal)
            except Exception:
                if journal.data.get('command_pending'):
                    raise
        if 'instance' in self.cfg:
            return
        directory = self.root(journal)
        status = _status(directory)
        if status in ('new', 'planned_create', 'destroyed'):
            return
        require(status in ('installed', 'planned_destroy'))
        instance = journal.data.get('instance')
        if not instance:
            instance = self.temporary(journal)
        self.instance(instance, journal.data['run_id'])
        self.apply(journal, 'uninstall')
        require(_status(directory) == 'destroyed')


def adapter(info, config, path, ui):
    if config in IN_PROCESS:
        from verification_local import LocalClient
        validate_config(info, config)
        return LocalClient(info, path, ui)
    runner = JobRunner if info['platform'] == 'eks' else ManagedClient
    return runner(info, config, path, ui)
