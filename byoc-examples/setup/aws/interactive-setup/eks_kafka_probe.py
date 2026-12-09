"""Use a short-lived client Job to verify a private Kafka listener from EKS."""
from deployment_layout import section_directory
import json
import re
import subprocess
from uuid import uuid4

from deployment_preparation import local_eks_route
from eks import kubeconfig_name, temporary_kafka_job
from readiness_wait import Observation, Policy, State, wait
from wizard_diagnostics import record_wait_progress

EKS_ARN = re.compile(r'arn:[a-z0-9-]+:eks:([a-z0-9-]+):([0-9]{12}):cluster/([A-Za-z0-9_-]+)')


def saved_kafka_eks_target(directory):
    """Manual configuration can use the kubeconfig saved by installation on the same EKS cluster."""
    try:
        review = json.loads((directory / 'review.json').read_text())
        spec = json.loads((section_directory(directory, 'cluster') / 'cluster-request.json').read_text())['spec']
        arn = review['consoleEksArn']
        target = EKS_ARN.fullmatch(arn)
        if (target and review.get('consoleDeploy') == 'K8S' and spec.get('deployType') == 'K8S'
                and target.groups() == (review['region'], review['account'], spec['kubernetesClusterId'])
                and (spec['region'], spec['scope']) == (review['region'], review['account'])
                and (directory / kubeconfig_name({'name': target[3]})).is_file()):
            return arn
    except (KeyError, OSError, TypeError, ValueError):
        pass
    return None


def check_from_eks(directory, cluster, endpoint):
    from eks import kubectl_arguments

    spec = json.loads((section_directory(directory, 'cluster') / 'cluster-request.json').read_text())['spec']
    name = spec['kubernetesClusterId']
    evidence = directory / 'automq-eks-evidence.json'
    arn = json.loads(evidence.read_text())['clusterArn'] if evidence.is_file() else saved_kafka_eks_target(directory)
    target = EKS_ARN.fullmatch(arn) if isinstance(arn, str) else None
    if (not target or target.groups() != (spec['region'], spec['scope'], name)
            or spec.get('deployType') != 'K8S' or endpoint['protocol'] != 'PLAINTEXT'):
        raise ValueError('EKS context or listener mismatch')
    kube = kubectl_arguments({'name': name, 'arn': arn})
    kube[2] = str((directory / kube[2]).resolve())
    namespace = spec['kubernetesNamespace']
    base = [*kube, '-n', namespace]
    env = local_eks_route(arn)

    def invoke(*args, timeout=20):
        return subprocess.run([*base, *args], text=True, capture_output=True,
                              check=True, timeout=timeout, env=env).stdout.strip()

    # Use the exact Kafka image already deployed for this instance.
    image = invoke('get', 'statefulset', cluster['instanceId'] + '-automq-enterprise-controller',
                   '-o', 'jsonpath={.spec.template.spec.containers[0].image}')
    container = {'name': 'kafka-client', 'image': image, 'imagePullPolicy': 'IfNotPresent',
                 'command': ['sh', '-ec', '/opt/automq/kafka/bin/kafka-cluster.sh cluster-id --bootstrap-server "$1" && '
                             'exec /opt/automq/kafka/bin/kafka-broker-api-versions.sh --bootstrap-server "$1"',
                             'check-kafka', endpoint['bootstrapServers']],
                 'env': [{'name': 'KAFKA_HEAP_OPTS', 'value': '-Xms16m -Xmx80m'},
                         {'name': 'JAVA_TOOL_OPTIONS', 'value': '-XX:ActiveProcessorCount=1'}],
                 'resources': {'requests': {'cpu': '50m', 'memory': '128Mi'},
                               'limits': {'cpu': '500m', 'memory': '256Mi'}}}
    pod = {'restartPolicy': 'Never', 'automountServiceAccountToken': False, 'containers': [container]}
    job = {'apiVersion': 'batch/v1', 'kind': 'Job', 'metadata': {'name': 'automq-kafka-check-' + uuid4().hex[:12]},
           'spec': {'activeDeadlineSeconds': 90, 'ttlSecondsAfterFinished': 60,
                    'backoffLimit': 0, 'template': {'spec': pod}}}
    with temporary_kafka_job(kube, namespace, job, env=env) as resource:
        return check_probe_result(invoke, resource, cluster['kafkaClusterId'])


def check_probe_result(invoke, resource, cluster_id):
    def probe(budget):
        status = json.loads(invoke('get', resource, '-o', 'jsonpath={.status}', timeout=budget.timeout()) or '{}')
        if status.get('succeeded'):
            return Observation(State.READY)
        if status.get('failed') or any(c.get('type') == 'Failed' and c.get('status') == 'True'
                                       for c in status.get('conditions', [])):
            return Observation(State.FAILED)
        return Observation(State.PENDING)

    result = wait(probe, Policy(105, 3, 20),
                  on_progress=lambda progress: record_wait_progress('kafka_metadata_job', progress))
    if result.state is not State.READY:
        return False
    output = invoke('logs', resource)
    # A cluster ID identifies the deployment. At least one broker must also reply.
    if not any('(id: ' in line and ' -> (' in line for line in output.splitlines()):
        return False
    return any(line.strip() == 'Cluster ID: ' + cluster_id for line in output.splitlines())
