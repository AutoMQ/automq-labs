"""Offline verification, including the librdkafka in-process protocol fixture."""
import json
import unittest
from unittest.mock import Mock

import verification_client as client


def spec():
    return dict(run_id='a' * 32, cluster_id='cluster-1',
                endpoints={'SASL_SSL': 'a.invalid:9112', 'SSL': 'a.invalid:9122'})


class Probe:
    def __init__(self):
        self.deleted = []
        self.live = {}
        self.sent = []

    def metadata(self, timeout):
        return 'cluster-1'

    def create(self, topic, timeout):
        self.live[topic] = 'id12345678901234567890'

    def describe(self, topic, timeout):
        return self.live.get(topic)

    def delete(self, topic, timeout):
        self.deleted.append(topic)
        del self.live[topic]

    def exchange(self, topic, payloads, remaining):
        self.sent.append(payloads)
        return list(range(len(payloads))), list(enumerate(payloads))


class VerificationTest(unittest.TestCase):
    def run_check(self, factory, **kw):
        return client.verify(spec(), factory=lambda protocol, *a: factory(protocol), **kw)

    def test_dual_independent_100_and_topic_ownership(self):
        probe = Probe()
        result = self.run_check(lambda p: probe)
        self.assertEqual(len(set(probe.deleted)), 2)
        self.assertFalse(set(probe.sent[0]) & set(probe.sent[1]))
        for key in ('SASL_SSL', 'SSL'):
            self.assertEqual(result[key]['count'], 100)
            self.assertEqual(result[key]['cleanup'], 'clean')
            self.assertEqual(result[key]['status'], 'passed')

    def test_wait_for_topic_identity_without_repeating_create(self):
        from unittest.mock import patch
        probe = Probe()
        probe.create = Mock(wraps=probe.create)
        real = probe.describe
        lag = set()
        def describe(topic, timeout):
            if topic not in lag:
                lag.add(topic)
                return None
            return real(topic, timeout)
        probe.describe = describe
        with patch('verification_client.time.sleep') as wait:
            result = self.run_check(lambda p: probe)
        self.assertEqual([row['status'] for row in result.values()], ['passed', 'passed'])
        self.assertEqual(probe.create.call_count, 2)
        self.assertEqual(wait.call_count, 2)
        self.assertEqual(len(probe.deleted), 2)

    def test_missing_mtls_never_uses_sasl_and_ca_is_not_identity(self):
        with self.assertRaises(client.MissingIdentity):
            client.settings('SSL', 'example.invalid:9122', {'ca': 'public trust'})
        def factory(p):
            if p == 'SSL':
                raise client.MissingIdentity()
            return Probe()
        result = self.run_check(factory)
        self.assertEqual(result['SSL']['status'], 'unverified')
        self.assertEqual(result['SASL_SSL']['status'], 'passed')
        cfg = client.settings('SSL', 'example.invalid:9122', dict(ca='CA', certificate='client', key='private'))
        self.assertEqual(cfg['ssl.endpoint.identification.algorithm'], 'https')
        self.assertTrue(cfg['enable.ssl.certificate.verification'])
        self.assertNotIn('sasl.password', cfg)

    def test_corrupt_duplicate_gap_wrong_offset_and_unacked(self):
        for mode in range(5):
            bad = Probe()
            def exchange(topic, payloads, remaining):
                sent = list(range(100))
                values = list(enumerate(payloads))
                if mode == 0:
                    values[0] = (0, b'wrong')
                if mode == 1:
                    values[3] = values[2]
                if mode == 2:
                    values.pop()
                if mode == 3:
                    sent[-1] += 1
                if mode == 4:
                    sent.pop()
                return sent, values
            bad.exchange = exchange
            result = self.run_check(lambda p: bad if p == 'SSL' else Probe())
            self.assertEqual(result['SSL']['status'], 'failed')
            self.assertEqual(result['SASL_SSL']['status'], 'passed')
            self.assertEqual(len(bad.deleted), 1)

    def test_wrong_cluster_ambiguous_create_replaced_topic_and_interrupt(self):
        for mode in ('wrong', 'create', 'replaced', 'cancel'):
            probe = Probe()
            if mode == 'wrong':
                probe.metadata = lambda timeout: 'other'
            if mode == 'create':
                probe.create = Mock(side_effect=RuntimeError('private-marker'))
            if mode == 'replaced':
                probe.describe = Mock(side_effect=['a' * 22, 'b' * 22] * 2)
            if mode == 'cancel':
                probe.exchange = Mock(side_effect=KeyboardInterrupt)
                with self.assertRaises(KeyboardInterrupt):
                    self.run_check(lambda p: probe)
                self.assertEqual(len(probe.deleted), 1)
                continue
            result = self.run_check(lambda p: probe)
            self.assertFalse(probe.deleted)
            self.assertNotIn('private-marker', json.dumps(result))
            self.assertEqual(result['SSL']['cleanup'], 'not_needed' if mode == 'wrong' else 'incomplete')

    def test_explicit_identity_mechanism_and_no_arbitrary_options(self):
        options = client.settings('SASL_SSL', 'a.invalid:9112', dict(username='a', password='b', mechanism='SCRAM-SHA-512', ca='trust'))
        self.assertEqual(options['security.protocol'], 'SASL_SSL')
        self.assertEqual(options['sasl.mechanism'], 'SCRAM-SHA-512')
        with self.assertRaises(ValueError):
            client.settings('SASL_SSL', 'a.invalid:9112', {'ssl.endpoint.identification.algorithm': 'none'})

    def test_kafka_wire_fixture(self):
        from confluent_kafka import Producer
        # In-process protocol mock only. Its automatic topic creation substitutes
        # for Admin RPCs, which the mock does not implement.
        fixture = Producer({'test.mock.num.brokers': 1, 'log_level': 0})
        metadata = fixture.list_topics(topic='fixture-test', timeout=4)
        self.assertTrue(metadata.topics['fixture-test'].partitions)
        broker = next(iter(metadata.brokers.values()))
        cfg = client.settings('PLAINTEXT', '127.0.0.1:%d' % broker.port, {})
        payloads = client.records()
        offsets, received = client.Kafka(cfg).exchange('fixture-test', payloads, client.deadline(15))
        self.assertEqual(sorted(offsets), list(range(100)))
        self.assertEqual(received, list(enumerate(payloads)))
        fixture.flush(1)
