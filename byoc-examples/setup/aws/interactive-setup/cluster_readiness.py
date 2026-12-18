"""Follow the accepted instance and verify its advertised Kafka listeners."""
from deployment_layout import section_directory
from contextlib import nullcontext
import json
import logging
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import time

from cleanup import CMP, CMPRequestError
from cmp_sign import CREATE_PATH, service_credentials
from i18n import tr
from deployment_preparation import PreparationError
from core import SetupError
from eks import KafkaJobCleanupError
from eks_kafka_probe import check_from_eks, saved_kafka_eks_target
from progress import operation
from readiness_wait import Observation, Policy, State, wait
from wizard_diagnostics import record_wait_progress


WAIT_SECONDS = 10 * 60
POLL_SECONDS = 10
PROTOCOLS = ('PLAINTEXT', 'SSL', 'SASL_PLAINTEXT', 'SASL_SSL')


def saved_kafka_connection(directory, name, instance_id):
    try:
        report = json.loads((directory / 'kafka-connection.json').read_text())
        endpoints = report['endpoints']
        if (not instance_id or report['instanceId'] != instance_id or report['name'] != name
                or not isinstance(endpoints, list) or not endpoints
                or any(not isinstance(row, dict) or row.get('protocol') not in PROTOCOLS
                       or not isinstance(row.get('bootstrapServers'), str) or not row['bootstrapServers'].strip()
                       or not row['bootstrapServers'].isprintable() for row in endpoints)):
            return None
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return report


def kafka_cli_check(endpoint):
    args = ['kafka-broker-api-versions.sh', '--bootstrap-server', endpoint['bootstrapServers']]
    if endpoint['protocol'] != 'PLAINTEXT':
        args += ['--command-config', 'client.properties']
    return shlex.join(args)


def minutes_seconds(seconds):
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    return f'{minutes:02}:{seconds:02}'


def wait_for_endpoints(ui, client, response, timeout, *, expected_protocols=None, deadline=None):
    instance_id, name = response['instanceId'], response['name']
    if not isinstance(instance_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', instance_id):
        raise ValueError('Invalid instance ID')
    duration = tr('{0} minutes', timeout // 60) if timeout % 60 == 0 else tr('{0} seconds', timeout)
    ui.explain(tr('Checking Kafka cluster {0} ({1}) for up to {2}. Waiting {3}s between checks. Resuming uses this cluster ID.',
                  name, instance_id, duration, POLL_SECONDS))
    started = time.monotonic() if deadline is None else deadline - timeout
    limit = minutes_seconds(timeout)
    # Rich refreshes on another thread. Resolve translations in the caller's language.
    template = tr('Polling · elapsed {0} / limit {1} · checks: {2} · {3}')
    observation = (0, tr('Checking Console'))
    interactive = getattr(ui.show, 'interactive', False) is True and hasattr(ui.show, 'live_line')

    def render():
        count, status = observation
        elapsed = minutes_seconds(min(timeout, time.monotonic() - started))
        return template.format(elapsed, limit, count, ' '.join(str(status).split()))

    def report(status):
        nonlocal observation
        count, previous = observation
        observation = count + 1, status
        if not interactive and (count == 0 or status != previous):
            ui.show(tr('Kafka cluster {0}: {1}', instance_id, status))

    # Close the transient row before writing terminal diagnostics.
    notes = []
    with ui.show.live_line(render) if interactive else nullcontext():
        result = _poll_endpoints(notes.append, client, instance_id, name, started + timeout, report, expected_protocols)
    for note in notes:
        ui.explain(note)
    return result


def _poll_endpoints(explain, client, instance_id, name, deadline, report, expected_protocols=None):
    path = CREATE_PATH + '/' + instance_id
    def probe(budget):
        try:
            cluster = client.request('GET', path, missing_ok=True, timeout=budget.timeout())
            if cluster is None:
                status = tr('Waiting for Console to report the new cluster')
            elif not isinstance(cluster, dict) or cluster.get('instanceId') != instance_id or cluster.get('name') != name:
                explain(tr('The Console response does not match the receipt for Kafka cluster {0} ({1}). The status check stopped. Open the Console that accepted this request, confirm the cluster name and ID, then resume from the original deployment folder.', name, instance_id))
                return Observation(State.FAILED)
            else:
                raw_state = cluster.get('state')
                status = raw_state if raw_state in (
                    'Creating', 'Pending', 'Running', 'Updating', 'Starting', 'Abnormal', 'Deleting', 'Error', 'Failed'
                ) else tr('Unknown state')
                if status in ('Abnormal', 'Deleting', 'Error', 'Failed'):
                    explain(tr('Console reports Kafka cluster {0} in state {1}. The wizard stopped waiting for its Kafka address. Open this cluster’s deployment task in Console to find the failed or pending operation. Keep the existing receipt for the next status check.', instance_id, status))
                    return Observation(State.FAILED)
                if status == 'Running':
                    result = client.request('GET', path + '/endpoints', missing_ok=True, timeout=budget.timeout())
                    rows = (result or {}).get('list', [])
                    endpoints = [dict(protocol=r['protocol'], bootstrapServers=r['bootstrapServers'])
                                 for r in (rows if isinstance(rows, list) else [])
                                 if isinstance(r, dict) and isinstance(r.get('bootstrapServers'), str)
                                 and r['bootstrapServers'].strip()
                                 and r.get('protocol') in PROTOCOLS]
                    if expected_protocols and endpoints:
                        observed = {row['protocol'] for row in endpoints}
                        if len(rows) != len(endpoints) or observed - expected_protocols or len(observed) != len(rows):
                            explain(tr('The Kafka listeners differ from the reviewed protocols. Check the recorded cluster and listener settings in Console.'))
                            return Observation(State.FAILED)
                        if observed != expected_protocols:
                            report(tr('Waiting for all reviewed Kafka listeners'))
                            return Observation(State.PENDING)
                    if endpoints:
                        return Observation(State.READY, (cluster, endpoints))
                    if not isinstance(rows, list) or rows:
                        explain(tr('Console reports Kafka cluster {0} as Running but returned a listener list the wizard cannot read. Keep the creation receipt, check the cluster’s listeners in the target Console, then resume from the original deployment folder.', instance_id))
                        return Observation(State.UNKNOWN)
                    status = tr('Running; waiting for Kafka endpoints')
        except CMPRequestError as error:
            if not error.retryable:
                if re.search(r'\bHTTP (?:401|403)\b', str(error)):
                    explain(tr('Console rejected the read-only status check for Kafka cluster {0}. The creation receipt is saved. Ask the Console administrator to check that the service account in cmp-credentials.json can read this cluster and its endpoints. Then resume from the original folder.', instance_id))
                else:
                    explain(tr('Console could not return the status or endpoints for Kafka cluster {0}. The creation receipt is saved. Open the target Console and check this cluster by ID, then verify the Console URL and resume using the same receipt.', instance_id))
                return Observation(State.FAILED)
            report(tr('The Console status check did not complete. Retrying the read-only check.'))
            return Observation(State.RETRYABLE)
        report(status)
        return Observation(State.PENDING)

    remaining = deadline - time.monotonic()
    if remaining > 0:
        result = wait(probe, Policy(remaining, POLL_SECONDS, 30), deadline=deadline,
                      on_progress=lambda progress: record_wait_progress('kafka_endpoints', progress))
        if result.state == State.READY:
            return result.last.value
        if result.state != State.TIMED_OUT:
            return
        if result.last and result.last.state == State.RETRYABLE:
            explain(tr('The last status read failed. Check Console access before retrying.'))
    if expected_protocols:
        explain(tr('Kafka readiness timed out. Check the task for {0} and all selected listeners in Console.', instance_id))
        return
    explain(tr('The wait timed out before the wizard obtained Kafka addresses for {0}. The creation receipt is saved. Check the cluster’s task in Console, or resume from the original folder to keep checking the same cluster. The wizard continues when Console reports Running and returns an address.', instance_id))


def probe_kafka(endpoint, config, expected_id):
    from confluent_kafka import KafkaException
    from confluent_kafka.admin import AdminClient
    options = dict(config)
    options.update({'bootstrap.servers': endpoint['bootstrapServers'], 'security.protocol': endpoint['protocol'],
                    'allow.auto.create.topics': False})
    try:
        client = AdminClient(options, logger=logging.getLogger(__name__))
        metadata = client.list_topics(timeout=8)
    except KafkaException:
        raise ValueError('Kafka metadata unavailable') from None
    if not metadata.brokers or (expected_id and metadata.cluster_id != expected_id):
        raise ValueError('unexpected Kafka metadata')
    return len(metadata.brokers)


def verify_endpoints(ui, directory, cluster, endpoints, *, automatic_eks_check=False):
    notes = []
    config = {}
    config_file = os.environ.get('AUTOMQ_KAFKA_CLIENT_CONFIG')
    if config_file:
        try:
            config = json.loads(Path(config_file).expanduser().read_text())
            if not isinstance(config, dict):
                raise ValueError()
        except (ValueError, OSError):
            notes.append(tr('The Kafka client could not read the file set in AUTOMQ_KAFKA_CLIENT_CONFIG. Point that variable to a readable librdkafka JSON object.'))
            config = None
    verified = False
    for row in endpoints:
        protocol = row['protocol']
        row['verified'] = False
        row['verifiedFromThisMachine'] = False
        if config is None or protocol != str(config.get('security.protocol', 'PLAINTEXT')).upper():
            continue
        try:
            count = probe_kafka(row, config, cluster.get('kafkaClusterId'))
        except ImportError:
            notes.append(tr('Install the wizard requirements in its Python environment to run the local Kafka client check.'))
        except (RuntimeError, TypeError, ValueError):
            # Some client errors include local paths or authentication configuration.
            notes.append(tr('Kafka is Running, but this machine could not verify the {0} address. Test from the network your application uses. Check that the bootstrap hostname resolves and its port is reachable there, then use matching Kafka client settings to read broker metadata.', protocol))
        else:
            row['verified'] = row['verifiedFromThisMachine'] = verified = True
            notes.append(tr('Kafka client connected using {0} and found {1} brokers.', protocol, count))
    plain = next((row for row in endpoints if row['protocol'] == 'PLAINTEXT'), None)
    if (not verified and plain and cluster.get('kafkaClusterId')
            and ((directory / 'automq-eks-evidence.json').is_file() or saved_kafka_eks_target(directory))):
        check_from_cluster = automatic_eks_check
        if not check_from_cluster:
            ui.explain(tr('This machine could not verify the listener. The wizard can read the Kafka cluster ID from a temporary Job in EKS and removes the Job after the check.'))
            choices = [('check', tr('Test the private address from EKS')),
                       ('save', tr('Save the addresses for testing from my application network'))]
            action = ui.choose(tr('Where will you verify Kafka connectivity?'), lambda: choices,
                               lambda row: row[1], lambda row: row[0], choices[0], refresh=False)
            check_from_cluster = action[0] == 'check'
        if check_from_cluster:
            job_cleanup_error = None
            try:
                with operation(ui.show, tr('Verifying the Kafka endpoint from EKS'), stage='deploy.kafka_eks_probe'):
                    plain['verifiedFromEks'] = check_from_eks(directory, cluster, plain)
            except KafkaJobCleanupError as error:
                job_cleanup_error = error
                plain['verifiedFromEks'] = False
            except (PreparationError, SetupError, subprocess.SubprocessError, OSError, ValueError, KeyError):
                plain['verifiedFromEks'] = False
            if plain['verifiedFromEks']:
                plain['verified'] = True
                notes.append(tr('The Kafka client in EKS verified this Kafka cluster. Applications need network access to the advertised endpoints.'))
            elif job_cleanup_error:
                notes.extend((job_cleanup_error.message, *job_cleanup_error.recovery))
                ui.explain(job_cleanup_error.message)
            else:
                notes.append(tr('The EKS test could not confirm the Kafka cluster ID. Ask the EKS operator to verify access to the Kafka namespace, permission to create Jobs and read their logs, and whether the test Pod can start. After that, check DNS and connectivity to the Kafka address from the Pod network.'))
    destination = directory / 'kafka-connection.json'
    temporary = None
    try:
        with tempfile.NamedTemporaryFile('w', dir=directory, delete=False, encoding='utf-8') as out:
            temporary = Path(out.name)
            json.dump({'instanceId': cluster['instanceId'], 'name': cluster['name'], 'endpoints': endpoints,
                       'checkNotes': list(dict.fromkeys(notes))}, out, indent=2)
            out.write('\n')
        temporary.replace(destination)
    except OSError:
        if temporary:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        ui.explain(tr('The wizard could not save {0}. The creation receipt is saved. Restore write access to the original deployment directory, then resume to check and save this cluster’s Kafka connection details.', destination.name))
        return False
    return verified or bool(plain and plain.get('verifiedFromEks'))


def follow_cluster(ui, directory, url, response, *, automatic_eks_check=False, direct=False):
    client = CMP(url, service_credentials(section_directory(directory, 'credentials') / 'cmp-credentials.json'), direct=direct)
    ready = wait_for_endpoints(ui, client, response, WAIT_SECONDS)
    if not ready:
        return False
    verify_endpoints(ui, directory, *ready, automatic_eks_check=automatic_eks_check)
    return saved_kafka_connection(directory, response['name'], response['instanceId']) is not None
