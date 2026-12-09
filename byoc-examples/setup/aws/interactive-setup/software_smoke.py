"""Verify that the installed Software release can actually produce and consume."""
import json
from uuid import uuid4

from core import SetupError
from deployment_preparation import PreparationError, run
from eks import temporary_kafka_job
from i18n import tr
from readiness_wait import Observation, Policy, State, wait
from wizard_diagnostics import record_wait_progress


BOOTSTRAP_WAIT_SECONDS = 120
JOB_DEADLINE_SECONDS = 120 + BOOTSTRAP_WAIT_SECONDS


SCRIPT = r"""
set -euo pipefail
broker="$1"
topic="$2"
bootstrap_wait="$3"
bin=/opt/automq/kafka/bin
set --
if [ -f /client/client.properties ]; then
  config=/client/client.properties
  set -- --command-config "$config"
fi
phase=wal
topic_created=
probe=
cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then
    printf 'AUTOMQ_SMOKE_FAILED %s\n' "$phase" >&2
  fi
  if [ -n "$probe" ] && ! rm -f -- "$probe"; then
    printf 'AUTOMQ_SMOKE_CLEANUP_FAILED wal\n' >&2
    status=1
  fi
  if [ -n "$topic_created" ]; then
    if ! timeout 15 "$bin/kafka-topics.sh" --bootstrap-server "$broker" "$@" --delete --topic "$topic" >/dev/null 2>&1; then
      printf 'AUTOMQ_SMOKE_CLEANUP_FAILED topic\n' >&2
      status=1
    fi
  fi
  exit "$status"
}
trap 'cleanup "$@"' EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

if [ -d /wal ]; then
  probe="/wal/.$topic"
  printf '%s\n' "$topic" > "$probe"
  [ "$(cat "$probe")" = "$topic" ]
  rm -f "$probe"
  probe=
fi

host="${broker%:*}"
host="${host#\[}"
host="${host%\]}"
port="${broker##*:}"
deadline=$((SECONDS + bootstrap_wait))
while :; do
  phase=bootstrap-dns
  if timeout 3 getent ahosts "$host" >/dev/null 2>&1; then
    phase=bootstrap-tcp
    if timeout 3 bash -c 'exec 3<>"/dev/tcp/$1/$2"' smoke "$host" "$port" >/dev/null 2>&1; then
      break
    fi
  fi
  [ "$SECONDS" -lt "$deadline" ] || exit 1
  sleep 5
done

phase=create-topic
timeout 25 "$bin/kafka-topics.sh" --bootstrap-server "$broker" "$@" --create --topic "$topic" \
  --partitions 1 --replication-factor 1
topic_created=1
if [ -n "${config:-}" ]; then
  phase=produce
  printf '%s\n' "$topic" | timeout 25 "$bin/kafka-console-producer.sh" --bootstrap-server "$broker" --topic "$topic" --producer.config "$config"
  phase=consume
  received=$(timeout 25 "$bin/kafka-console-consumer.sh" --bootstrap-server "$broker" --topic "$topic" \
    --consumer.config "$config" --consumer-property enable.auto.commit=false --from-beginning --max-messages 1 --timeout-ms 20000)
else
  phase=produce
  printf '%s\n' "$topic" | timeout 25 "$bin/kafka-console-producer.sh" --bootstrap-server "$broker" --topic "$topic"
  phase=consume
  received=$(timeout 25 "$bin/kafka-console-consumer.sh" --bootstrap-server "$broker" --topic "$topic" \
    --consumer-property enable.auto.commit=false --from-beginning --max-messages 1 --timeout-ms 20000)
fi
[ "$received" = "$topic" ]
"""


def verify_kafka_traffic(execution, endpoint):
    from software_deployment import DEPLOYMENT_LABEL, IMAGE_REGISTRY, IMAGE_REPOSITORY

    plan = execution.plan
    name = plan['release'] + '-check-' + uuid4().hex[:8]
    container = {'name': 'kafka-client',
                 'image': f'{IMAGE_REGISTRY}/{IMAGE_REPOSITORY}:{plan["artifactVersion"]}',
                 'command': ['bash', '-c', SCRIPT, 'smoke', endpoint, name, str(BOOTSTRAP_WAIT_SECONDS)],
                 'env': [{'name': 'KAFKA_HEAP_OPTS', 'value': '-Xms16m -Xmx96m'}],
                 'resources': {'requests': {'cpu': '50m', 'memory': '128Mi'},
                               'limits': {'cpu': '500m', 'memory': '512Mi'}}}
    pod = {'restartPolicy': 'Never', 'automountServiceAccountToken': False, 'containers': [container]}
    workload = json.loads((execution.chart_dir / 'values.json').read_text())['global']
    pod['tolerations'] = workload['tolerations']
    pod['affinity'] = {'nodeAffinity': {'requiredDuringSchedulingIgnoredDuringExecution': {
        'nodeSelectorTerms': [{'matchExpressions': [
            {**rule, 'operator': 'In'} for rule in workload['nodeAffinities']
        ]}],
    }}}
    if plan.get('clientSecret'):
        pod.setdefault('volumes', []).append({'name': 'client', 'secret': {'secretName': plan['clientSecret']}})
        container.setdefault('volumeMounts', []).append({'name': 'client', 'mountPath': '/client', 'readOnly': True})
    if plan.get('pvc'):
        pod.setdefault('volumes', []).append({'name': 'wal', 'persistentVolumeClaim': {'claimName': plan['pvc']}})
        container.setdefault('volumeMounts', []).append({'name': 'wal', 'mountPath': '/wal'})
    manifest = {'apiVersion': 'batch/v1', 'kind': 'Job',
                'metadata': {'name': name, 'labels': {DEPLOYMENT_LABEL: plan['instance']}},
                'spec': {'backoffLimit': 0, 'activeDeadlineSeconds': JOB_DEADLINE_SECONDS, 'ttlSecondsAfterFinished': 120,
                         'template': {'spec': pod}}}
    with temporary_kafka_job(execution.kube, execution.namespace, manifest, env=execution.env) as resource:
        check_traffic_result(execution, endpoint, name, resource)


def check_traffic_result(execution, endpoint, name, resource):
    def probe(budget):
        status = execution.get('job', name, timeout=budget.timeout()).get('status', {})
        if status.get('succeeded', 0) >= 1:
            return Observation(State.READY)
        if any(row.get('type') == 'Failed' and row.get('status') == 'True' for row in status.get('conditions', [])):
            return Observation(State.FAILED)
        return Observation(State.PENDING)

    result = wait(probe, Policy(JOB_DEADLINE_SECONDS + 15, 3, 30),
                  on_progress=lambda progress: record_wait_progress('kafka_traffic_job', progress))
    if result.state is State.READY:
        return
    log_args = ('-n', execution.namespace, 'logs', resource, '--container', 'kafka-client', '--tail=60')
    try:
        logs = run([*execution.kube, *log_args], timeout=10, env=execution.env)
    except PreparationError:
        logs = ''
    phases = {
        'bootstrap-dns': tr('The test Pod could not resolve Kafka address {0}.', endpoint),
        'bootstrap-tcp': tr('The test Pod could resolve {0} but could not connect to it.', endpoint),
        'wal': tr('The test Pod could not write to or read from the Kafka WAL volume.'),
        'create-topic': tr('The test Pod could not create the Kafka test topic. Check the Kafka connection and topic permissions.'),
        'produce': tr('The test Pod could not produce a message to the Kafka test topic.'),
        'consume': tr('The test Pod did not read back the expected message from the Kafka test topic.'),
    }
    phase = next((line.removeprefix('AUTOMQ_SMOKE_FAILED ') for line in reversed(logs.splitlines())
                  if line.startswith('AUTOMQ_SMOKE_FAILED ')), '')
    cleanup_failures = []
    if 'AUTOMQ_SMOKE_CLEANUP_FAILED topic' in logs.splitlines():
        cleanup_failures.append(tr('Kafka did not confirm removal of the temporary Topic {0}.', name))
    if 'AUTOMQ_SMOKE_CLEANUP_FAILED wal' in logs.splitlines():
        cleanup_failures.append(tr('The test could not remove its temporary WAL file {0}.', f'.{name}'))
    if not phase and cleanup_failures:
        raise SetupError('\n'.join(cleanup_failures), diagnostic_code='test-cleanup')
    failure = phases.get(phase)
    if failure is None:
        if result.state is State.TIMED_OUT:
            failure = tr('Kafka traffic verification did not finish within {0} seconds in namespace {1}.',
                         JOB_DEADLINE_SECONDS + 15, execution.namespace)
        else:
            failure = tr('Kafka traffic verification did not succeed in namespace {0}.', execution.namespace)
    raise SetupError(failure, diagnostic_code=phase, recovery=tuple(cleanup_failures))
