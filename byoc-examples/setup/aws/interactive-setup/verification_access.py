"""Run-scoped Console access for the pinned local Kafka verifier only."""
from contextlib import contextmanager
import ipaddress
import re
import secrets
import time

from cmp_sign import CREATE_PATH
from native_terraform_ec2_bootstrap import LAUNCH, _read_private, _write_private, bootstrap_status
from verification_client import topic_name, valid_id
from verification_runners import POD, MANAGED_ACCESS, require, validate_config


def page(value):
    rows = value['list']
    require(type(rows) is list and type(value['pageNum']) is int and value['pageNum'] == 1
            and type(value['total']) is int and value['total'] == len(rows))
    return rows


def source(root):
    stage = root / 'console'
    require(bootstrap_status(stage) == 'completed')
    address = ipaddress.IPv4Address(_read_private(stage / LAUNCH)['PrivateIp'])
    require(not (address.is_unspecified or address.is_loopback or address.is_multicast))
    return str(address)


def mechanisms(user):
    return sorted(m.replace('_', '-') for m in user['supportedSaslMechanisms'])


class Access:
    def __init__(self, journal, info, client, path, host):
        from verification import fingerprint
        self.log, self.client, self.path = journal, client, path
        self.token = journal.data['run_id']
        self.host = host
        self.user = 'amqtest' + self.token
        self.cn = 'automq-test-' + info['test_mtls']['id'] if info.get('test_mtls') and 'SSL' in info['listeners'] else None
        self.scope = fingerprint([journal.data['binding'], path, host, self.cn])
        if 'access' in journal.data:
            require(journal.data['access']['scope'] == self.scope)

    def call(self, method, suffix, **kwargs):
        return self.client.request(method, self.path + suffix, timeout=15, **kwargs)

    def rows(self, suffix):
        return page(self.call('GET', suffix))

    def principal(self, protocol):
        if protocol == 'SSL':
            require(self.cn)
            return self.cn
        require(protocol in ('SASL_SSL', 'SASL_PLAINTEXT'))
        return self.user if protocol == 'SASL_SSL' else self.user + 'p'

    def users(self, protocol='SASL_SSL'):
        user = self.principal(protocol)
        rows = self.rows('/users?userNames=' + user)
        require(len(rows) <= 1 and all(r['name'] == user for r in rows))
        return rows

    def grants(self, protocol):
        principal = self.principal(protocol)
        return self.rows('/acls?exactUser=' + principal)

    def rules(self, protocol):
        principal = self.principal(protocol)
        return [dict(accessControlParam=dict(user=principal, host=self.host,
                                             operationGroup=group, permissionType='ALLOW'),
                     resourcePatternParam=dict(resourceType='TOPIC', name=topic_name(self.token, protocol),
                                               patternType='LITERAL'))
                for group in ('PRODUCE', 'CONSUME')]

    def exact(self, protocol, rows):
        rules = self.rules(protocol)
        require(len(rows) == len(rules))
        expected = {r['accessControlParam']['operationGroup'] for r in rules}
        for row in rows:
            control = row['accessControl']
            group = control['operationGroup']
            require(not group.get('missOperations') and group['name'] in expected
                    and all(control[k] == rules[0]['accessControlParam'][k]
                            for k in ('user', 'host', 'permissionType'))
                    and all(row['resourcePattern'][k] == v for k, v in rules[0]['resourcePatternParam'].items()))
            expected.remove(group['name'])

    def mark(self, item, status):
        state = self.log.data.get('access', {'scope': self.scope})
        self.log.update(access={**state, item: status})

    def receipt(self, item, value, *, create=False):
        from verification import fingerprint
        path = self.log.path / ('owned-' + item + '.json')
        proof = dict(digest=fingerprint([self.scope, item, value]))
        if create:
            _write_private(path, proof)
        require(_read_private(path) == proof)

    def create(self, item, suffix, payload):
        from cleanup import CMPRequestError
        self.mark(item, 'pending')
        try:
            return self.call('POST', suffix, payload=payload)
        except CMPRequestError as error:
            if error.status in (401, 403):
                # Explicit refusal. No ownership and no compensation by name.
                self.mark(item, 'denied')
            raise

    def prepare(self, protocol, identity):
        # Check all collisions before the first write. A transport error after
        # an intent is ambiguous. Never infer ownership from a matching name.
        name = topic_name(self.token, protocol)
        require(not self.rows('/topics?name=' + name))
        if protocol == 'PLAINTEXT':
            if 'access' not in self.log.data:
                self.log.update(access={'scope': self.scope})
            return {}  # Never grant anonymous access.
        require(not self.grants(protocol))
        if protocol.startswith('SASL'):
            user = self.principal(protocol)
            item = 'user' if protocol == 'SASL_SSL' else 'plain_user'
            require(not self.users(protocol))
            password = 'Vf9a' + secrets.token_hex(16)
            result = self.create(item, '/users', dict(name=user, password=password))
            require(result['name'] == user)
            supported = mechanisms(result)
            self.receipt(item, [user, supported], create=True)
            self.mark(item, 'owned')
            current, = self.users(protocol)
            require(mechanisms(current) == supported)
            mechanism = next(m for m in ('SCRAM-SHA-512', 'SCRAM-SHA-256') if m in supported)
            identity = dict(identity, username=user, password=password, mechanism=mechanism)
        rules = self.rules(protocol)
        self.create(protocol, '/acls', dict(params=rules))
        self.receipt(protocol, rules, create=True)
        self.mark(protocol, 'owned')
        self.exact(protocol, self.grants(protocol))
        return identity

    def owned_topic(self, protocol, row):
        # The local Kafka CreateTopics response supplies the immutable ID.
        # Never discover ownership from the name or delete by name.
        name = topic_name(self.token, protocol)
        tid = row.get('topic_id')
        require(valid_id(tid))
        self.receipt('topic-' + protocol, tid)
        items = self.rows('/topics?name=' + name)
        detail = self.call('GET', '/topics/' + tid, missing_ok='verification-topic')
        if items or detail is not None:
            item, = items
            require(item['name'] == name and item['topicId'] == tid)
            require(detail['name'] == name and detail['topicId'] == tid and detail['system'] is False)
            return True
        return False

    def remove_topic(self, protocol, row):
        if self.owned_topic(protocol, row):
            name, tid = topic_name(self.token, protocol), row['topic_id']
            self.call('DELETE', '/topics/' + tid)
            for pause in (0, 0.5, 1, 2, 3):
                if pause:
                    time.sleep(pause)
                if (not self.rows('/topics?name=' + name) and
                        self.call('GET', '/topics/' + tid, missing_ok='verification-topic') is None):
                    break
            else:
                raise ValueError('topic cleanup pending')
        rows = self.log.data['listeners']
        self.log.update(listeners={**rows, protocol: dict(row, cleanup='clean')})

    def residual_grant(self, protocol, rows):
        # CMP can leave only the common DESCRIBE operation after batch removal.
        consume = next(r for r in self.rules(protocol) if r['accessControlParam']['operationGroup'] == 'CONSUME')
        remainder = dict(name='DESCRIBE', hitOperations=['DESCRIBE'], missOperations=['DESCRIBE_CONFIGS'])
        require(rows == [dict(accessControl=dict(consume['accessControlParam'], operationGroup=remainder),
                              resourcePattern=consume['resourcePatternParam'])])
        return consume

    def cleanup_scope(self):
        """Read-only proof for including one synchronous run in an uninstall."""
        data = self.log.data
        owned = data['access']
        require('pending' not in owned.values() and not data['pending']
                and not data.get('command_pending') and not data.get('job'))
        topics, grants, users = [], [], []
        for protocol, row in data['listeners'].items():
            if row['cleanup'] == 'incomplete':
                if self.owned_topic(protocol, row):
                    topics.append(protocol)
        for protocol in data['target']['endpoints']:
            if owned.get(protocol) == 'owned':
                self.receipt(protocol, self.rules(protocol))
                rows = self.grants(protocol)
                if rows:
                    if len(rows) == 1:
                        self.residual_grant(protocol, rows)
                    else:
                        self.exact(protocol, rows)
                    grants.append((protocol, len(rows)))
        for protocol, item in [('SASL_SSL', 'user'), ('SASL_PLAINTEXT', 'plain_user')]:
            if owned.get(item) == 'owned':
                require(protocol in data['target']['endpoints'])
                current, = self.users(protocol)
                self.receipt(item, [self.principal(protocol), mechanisms(current)])
                if owned.get(protocol) != 'owned':
                    require(not self.grants(protocol))
                users.append(item)
        require(topics or grants or users)
        return topics, grants, users

    def revoke(self, protocol):
        state = self.log.data['access'][protocol]
        rows = self.grants(protocol)
        require(state == 'owned')
        if rows:
            rules = self.rules(protocol)
            self.receipt(protocol, rules)
            if len(rows) == len(rules):
                self.exact(protocol, rows)
                self.call('POST', '/acls/batch:delete', payload=dict(params=rules))
                rows = self.grants(protocol)
            if rows:
                consume = self.residual_grant(protocol, rows)
                # Revoke within the receipted group, not the broader DESCRIBE group.
                self.call('POST', '/acls/batch:delete', payload=dict(params=[consume]))
                require(not self.grants(protocol))
        self.mark(protocol, 'clean')

    def remove_user(self, protocol, item):
        user = self.principal(protocol)
        state = self.log.data['access'][item]
        require(self.log.data['access'].get(protocol) in (None, 'clean', 'denied'))
        users = self.users(protocol)
        require(state == 'owned')
        if users:
            self.receipt(item, [user, mechanisms(users[0])])
            # Console also deletes a user's ACLs. Never ask it to delete a
            # principal with unrelated, partial or newly attached bindings.
            require(not self.grants(protocol))
            self.call('DELETE', '/users/' + user)
            require(not self.users(protocol) and not self.grants(protocol))
        self.mark(item, 'clean')

    def cleanup(self):
        failures = []

        def attempt(fn, *args):
            try:
                fn(*args)
            except Exception:
                failures.append(fn.__name__)

        for protocol, row in self.log.data['listeners'].items():
            if row['cleanup'] == 'incomplete':
                attempt(self.remove_topic, protocol, row)
        for protocol in self.log.data['target']['endpoints']:
            if self.log.data['access'].get(protocol) in ('owned', 'pending'):
                attempt(self.revoke, protocol)
        for protocol, item in [('SASL_SSL', 'user'), ('SASL_PLAINTEXT', 'plain_user')]:
            if self.log.data['access'].get(item) in ('owned', 'pending'):
                attempt(self.remove_user, protocol, item)
        require(not failures)


@contextmanager
def session(root, info, journal):
    from verification_flow import checked_output, console_client
    from verification_local import ssh_route
    from verification import fingerprint
    data = journal.data
    cfg = data['config']
    validate_config(info, cfg)
    target = data['target']
    require(cfg in MANAGED_ACCESS and data['binding'] == fingerprint([cfg, target, fingerprint(info)])
            and data['run_id'] == target['run_id'] == journal.path.name
            and set(target['endpoints']) == set(info['listeners']) and valid_id(target['cluster_id']))
    if cfg != POD:
        ssh_route(root)
    instance = checked_output(root / 'kafka', 'instance_id')
    require(re.fullmatch(r'kf-[a-z0-9]+', instance))
    path = CREATE_PATH + '/' + instance
    with console_client(root, info) as client:
        current = client.request('GET', path, timeout=15)
        require(current['instanceId'] == instance and current['name'] == info['name']
                and current['state'] == 'Running' and current['kafkaClusterId'] == target['cluster_id'])
        rows = client.request('GET', path + '/endpoints', timeout=15)['list']
        require(len(rows) == len(target['endpoints'])
                and {r['protocol']: r['bootstrapServers'] for r in rows} == target['endpoints'])
        yield Access(journal, info, client, path, '127.0.0.1' if cfg == POD else source(root))
