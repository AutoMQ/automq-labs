"""Fixed client for the verification image and managed-client document.

The only runtime inputs are an attested target, an operation and mounted test
identities. No shell, arbitrary client config, cloud SDK or deployment state.
"""
import base64
import json
import logging
import re
import secrets
import sys
import time
from pathlib import Path

PROTOCOLS = ('SASL_SSL', 'SSL', 'SASL_PLAINTEXT', 'PLAINTEXT')
COUNT = 100
IDENTITIES = Path('/run/automq-client')
LOGGER = logging.Logger('verification', level=logging.CRITICAL + 1)


class MissingIdentity(ValueError):
    pass


def deadline(seconds):
    end = time.monotonic() + seconds

    def remaining(cap=10):
        left = end - time.monotonic()
        if left <= 0:
            raise TimeoutError()
        return min(left, cap)
    return remaining


def validate(target):
    if (set(target) != {'run_id', 'cluster_id', 'endpoints'}
            or not re.fullmatch('[a-f0-9]{32}', target['run_id'])
            or not re.fullmatch(r'[a-zA-Z0-9_-]{1,128}', target['cluster_id'])
            or not isinstance(target['endpoints'], dict) or not target['endpoints']
            or not set(target['endpoints']) <= set(PROTOCOLS)):
        raise ValueError('target')
    for addresses in target['endpoints'].values():
        if len(addresses) > 2048:
            raise ValueError('addresses')
        for addr in addresses.split(','):
            if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}:[1-9]\d{0,4}', addr) or int(addr.split(':')[1]) > 65535:
                raise ValueError('address')


def settings(protocol, servers, identity):
    if protocol not in PROTOCOLS:
        raise ValueError('protocol')
    cfg = {'bootstrap.servers': servers, 'security.protocol': protocol,
           'allow.auto.create.topics': False, 'socket.timeout.ms': 8000, 'log_level': 0}
    allowed = set()
    if protocol.endswith('SSL'):
        allowed.add('ca')
    if protocol == 'SSL':
        allowed.update(('certificate', 'key'))
    if protocol.startswith('SASL'):
        allowed.update(('mechanism', 'username', 'password'))
    if not isinstance(identity, dict) or set(identity) - allowed:
        raise ValueError('unexpected client options')
    if any(not isinstance(identity.get(k), str) or not identity[k].strip() for k in allowed):
        raise MissingIdentity()
    if 'ca' in allowed:
        cfg.update({'ssl.ca.pem': identity['ca'], 'enable.ssl.certificate.verification': True,
                    'ssl.endpoint.identification.algorithm': 'https'})
    if 'certificate' in allowed:
        cfg.update({'ssl.certificate.pem': identity['certificate'], 'ssl.key.pem': identity['key']})
    if 'mechanism' in allowed:
        if identity['mechanism'] not in ('SCRAM-SHA-256', 'SCRAM-SHA-512', 'PLAIN'):
            raise ValueError('mechanism')
        cfg.update({'sasl.mechanism': identity['mechanism'], 'sasl.username': identity['username'],
                    'sasl.password': identity['password']})
    return cfg


def connect(protocol, servers):
    identity = {}
    if protocol != 'PLAINTEXT':
        try:
            identity = json.loads((IDENTITIES / (protocol + '.json')).read_bytes())
        except (OSError, ValueError):
            raise MissingIdentity() from None
    return Kafka(settings(protocol, servers, identity))


class Kafka:
    def __init__(self, config):
        from confluent_kafka.admin import AdminClient
        self.config = config
        self.admin = AdminClient(config, logger=LOGGER)

    def metadata(self, timeout):
        from confluent_kafka import KafkaException
        left = deadline(timeout)
        pause = 0.25
        while True:
            try:
                info = self.admin.list_topics(timeout=left(3))
                return info.cluster_id if info.brokers else None
            except KafkaException as exc:
                if not exc.args[0].retriable():
                    raise
                time.sleep(left(pause))
                pause = min(pause * 2, 2)

    def create(self, topic, timeout):
        from confluent_kafka.admin import NewTopic
        item = NewTopic(topic, num_partitions=1, replication_factor=-1,
                        config={'retention.ms': '600000', 'cleanup.policy': 'delete'})
        self.admin.create_topics([item], request_timeout=timeout)[topic].result(timeout)

    def describe(self, topic, timeout):
        from confluent_kafka import KafkaError, KafkaException, TopicCollection
        try:
            info = self.admin.describe_topics(TopicCollection([topic]), request_timeout=timeout)[topic].result(timeout)
        except KafkaException as exc:
            if exc.args[0].code() == KafkaError.UNKNOWN_TOPIC_OR_PART:
                return None
            raise
        value = str(info.topic_id)
        if (info.name != topic or len(info.partitions) != 1 or
                not valid_id(value)):
            raise ValueError('topic identity')
        return value

    def delete(self, topic, timeout):
        self.admin.delete_topics([topic], request_timeout=timeout)[topic].result(timeout)

    def exchange(self, topic, payloads, remaining):
        from confluent_kafka import Producer, Consumer, TopicPartition
        producer = Producer({**self.config, 'acks': 'all', 'enable.idempotence': True,
                             'message.timeout.ms': int(remaining(20) * 1000)}, logger=LOGGER)
        offsets = []

        def ack(error, record):
            if not error and record.partition() == 0 and record.topic() == topic:
                offsets.append(record.offset())

        for payload in payloads:
            producer.produce(topic, partition=0, value=payload, on_delivery=ack)
        if producer.flush(remaining(21)) or sorted(offsets) != list(range(len(payloads))):
            raise ValueError('ack')
        # Manual assignment. No group joins or offset commits.
        reader = Consumer({**self.config, 'group.id': 'ephemeral-' + secrets.token_hex(16),
                           'enable.auto.commit': False, 'enable.auto.offset.store': False,
                           'auto.offset.reset': 'error'}, logger=LOGGER)
        try:
            partition = TopicPartition(topic, 0, 0)
            reader.assign([partition])
            received = []
            while len(received) < len(payloads):
                record = reader.poll(remaining(1))
                if record is None:
                    continue
                if record.error() or record.topic() != topic or record.partition() != 0:
                    raise ValueError('read')
                received.append((record.offset(), record.value()))
            if reader.get_watermark_offsets(partition, timeout=remaining()) != (0, len(payloads)):
                raise ValueError('unexpected range')
            return offsets, received
        finally:
            reader.close()


def records():
    nonce = secrets.token_hex(24)
    return [f'{nonce}:{number}'.encode('ascii') for number in range(COUNT)]


def valid_id(value):
    return bool(isinstance(value, str) and re.fullmatch('[A-Za-z0-9_-]{22}', value) and value != 'A' * 22)


def topic_name(run_id, protocol):
    return 'automq-verify-' + run_id + '-' + protocol.lower()


def remove(client, cluster_id, topic, topic_id, remaining):
    if not valid_id(topic_id) or client.metadata(remaining()) != cluster_id:
        raise ValueError('ownership')
    current = client.describe(topic, remaining())
    if current is None:
        return
    if current != topic_id:
        raise ValueError('replacement')
    client.delete(topic, remaining())
    while client.describe(topic, remaining()) is not None:
        time.sleep(remaining(0.5))


def verify(target, factory=connect, *, cleanup=None, emit=None):
    validate(target)
    if cleanup is not None and (not cleanup or not set(cleanup) <= set(target['endpoints'])
                                or not all(map(valid_id, cleanup.values()))):
        raise ValueError('cleanup')
    result = {}
    for protocol, servers in target['endpoints'].items():
        if cleanup is not None and protocol not in cleanup:
            continue
        topic = topic_name(target['run_id'], protocol)
        row = {'status': 'failed', 'phase': 'identity', 'cleanup': 'not_needed', 'count': 0}
        result[protocol] = row
        remaining = deadline(65)
        if cleanup is not None:
            row.update(topic_id=cleanup[protocol], cleanup='incomplete', status='unverified')
        client = None
        matched = False
        try:
            client = factory(protocol, servers)
            row['phase'] = 'metadata'
            if client.metadata(remaining()) != target['cluster_id']:
                continue
            matched = True
            if cleanup is not None:
                row.update(phase='cleanup')
                continue
            row.update(phase='create', cleanup='incomplete')
            client.create(topic, remaining())
            # A successful CreateTopics response can precede metadata propagation.
            # Wait only for visibility. Never resubmit a creation or retry a
            # conflicting identity, authentication failure or unknown response.
            visibility = deadline(remaining(12))
            pause = 0.25
            topic_id = client.describe(topic, visibility())
            while topic_id is None:
                time.sleep(visibility(pause))
                pause = min(pause * 2, 2)
                topic_id = client.describe(topic, visibility())
            if not valid_id(topic_id):
                continue
            row.update(topic_id=topic_id, phase='roundtrip')
            if emit:
                emit(result)
            payloads = records()
            offsets, received = client.exchange(topic, payloads, remaining)
            if sorted(offsets) != list(range(COUNT)) or received != list(enumerate(payloads)):
                row['phase'] = 'integrity'
                continue
            row.update(status='passed', phase='complete', count=COUNT)
        except MissingIdentity:
            row.update(status='unverified', phase='identity')
        except Exception:
            # No client exception strings: they may contain secrets.
            pass
        finally:
            if matched and 'topic_id' in row:
                try:
                    remove(client, target['cluster_id'], topic, row['topic_id'], deadline(20))
                    row['cleanup'] = 'clean'
                except Exception:
                    pass
            if emit:
                emit(result)
    return result


def main(arg):
    request = json.loads(base64.b64decode(arg, validate=True))
    if set(request) != {'target', 'cleanup'}:
        raise ValueError('request')

    def output(rows, done=False):
        print(json.dumps(dict(run_id=request['target']['run_id'], done=done, listeners=rows)), flush=True)

    output(verify(**request, emit=output), True)


if __name__ == '__main__':
    try:
        main(sys.argv[1])
    except Exception:
        sys.exit(1)
