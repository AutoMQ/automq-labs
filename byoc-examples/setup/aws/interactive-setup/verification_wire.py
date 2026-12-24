"""Bounded Kafka exchanges for the pinned SSH and EKS transports.

The standard image client cannot supply a per-broker SSH socket. This adapter
implements only the Kafka requests used by verification_client.verify, with
fixed versions from the Kafka message schemas. No group or offset commits.
"""
import base64
import hashlib
import hmac
import re
import secrets
import struct
import time

from verification_client import deadline, valid_id


def require(test):
    if not test:
        raise ValueError('Unexpected Kafka response')


def pack(fmt, *values):
    return struct.pack('>' + fmt, *values)


def unsigned(n):
    data = bytearray()
    while n >= 128:
        data.append((n & 127) | 128)
        n >>= 7
    return bytes(data) + bytes([n])


def text(value, compact=False):
    data = value.encode()
    return (unsigned(len(data) + 1) if compact else pack('h', len(data))) + data


class Reader:
    def __init__(self, raw):
        self.raw = memoryview(raw)
        self.pos = 0

    def take(self, size):
        require(0 <= size <= len(self.raw) - self.pos)
        self.pos += size
        return bytes(self.raw[self.pos - size:self.pos])

    def num(self, kind='i'):
        return struct.unpack('>' + kind, self.take(struct.calcsize('>' + kind)))[0]

    def var(self):
        value = 0
        for shift in range(0, 64, 7):
            byte = self.num('B')
            value |= (byte & 127) << shift
            if byte < 128:
                return value
        raise ValueError('Invalid size')

    def signed(self):
        n = self.var()
        return (n >> 1) ^ -(n & 1)

    def string(self, compact=False):
        n = self.var() - 1 if compact else self.num('h')
        return None if n == -1 else self.take(n).decode()

    def tags(self):
        for _ in range(self.var()):
            self.var()
            self.take(self.var())

    def array(self, limit=4096):
        size = self.var() - 1
        require(0 <= size <= limit)
        return range(size)

    def end(self):
        require(self.pos == len(self.raw))


class Channel:
    def __init__(self, sock):
        self.sock = sock
        self.serial = 0

    def call(self, api, version, body, left):
        flexible = api in (3, 19, 20)
        self.serial += 1
        request = pack('hhi', api, version, self.serial) + text('automq-check')
        request += (b'\0' if flexible else b'') + body
        self.sock.settimeout(left())
        self.sock.sendall(pack('i', len(request)) + request)

        def read(size):
            require(0 < size <= 4 * 1024 * 1024)
            buf = bytearray()
            while len(buf) < size:
                self.sock.settimeout(left())
                chunk = self.sock.recv(size - len(buf))
                require(chunk)
                buf.extend(chunk)
            return Reader(buf)

        reply = read(read(4).num())
        require(reply.num() == self.serial)
        if flexible:
            reply.tags()
        return reply

    def authenticate(self, identity, left):
        mechanism = identity['mechanism']
        reply = self.call(17, 1, text(mechanism), left)
        require(reply.num('h') == 0)

        def step(data):
            reply = self.call(36, 1, pack('i', len(data)) + data, left)
            require(reply.num('h') == 0)
            reply.string()
            return reply.take(reply.num())

        user, password = identity['username'], identity['password'].encode()
        require('\0' not in user and b'\0' not in password)
        if mechanism == 'PLAIN':
            step(b'\0' + user.encode() + b'\0' + password)
            return
        algorithm = {'SCRAM-SHA-256': 'sha256', 'SCRAM-SHA-512': 'sha512'}[mechanism]
        nonce = secrets.token_hex(24)
        first = 'n=' + user.replace('=', '=3D').replace(',', '=2C') + ',r=' + nonce
        server = step(('n,,' + first).encode()).decode('ascii')
        match = re.fullmatch(r'r=([^,]+),s=([^,]+),i=([0-9]{1,7})', server)
        require(match and match[1].startswith(nonce) and len(match[1]) > len(nonce))
        iterations = int(match[3])
        require(4096 <= iterations <= 1000000)
        salt = base64.b64decode(match[2], validate=True)
        secret = hashlib.pbkdf2_hmac(algorithm, password, salt, iterations)
        final = 'c=biws,r=' + match[1]
        message = (first + ',' + server + ',' + final).encode()
        key = hmac.digest(secret, b'Client Key', algorithm)
        signature = hmac.digest(hashlib.new(algorithm, key).digest(), message, algorithm)
        proof = bytes(x ^ y for x, y in zip(key, signature))
        expected = hmac.digest(hmac.digest(secret, b'Server Key', algorithm), message, algorithm)
        received = step(final.encode() + b',p=' + base64.b64encode(proof))
        require(hmac.compare_digest(received, b'v=' + base64.b64encode(expected)))


def crc32c(data):
    crc = 0xffffffff
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0x82f63b78 if crc & 1 else 0)
    return crc ^ 0xffffffff


def batch(values):
    records = bytearray()
    for i, payload in enumerate(values):
        record = b'\0\0' + unsigned(i * 2) + b'\1' + unsigned(len(payload) * 2) + payload + b'\0'
        records += unsigned(len(record) * 2) + record
    now = int(time.time() * 1000)
    data = pack('hiqqqhii', 0, len(values) - 1, now, now, -1, -1, -1, len(values)) + records
    return pack('qiibI', 0, len(data) + 9, -1, 2, crc32c(data)) + data


def unpack_batch(raw):
    stream = Reader(raw)
    while stream.pos < len(stream.raw):
        offset = stream.num('q')
        block = Reader(stream.take(stream.num()))
        block.num()
        require(block.num('b') == 2)
        checksum = block.num('I')
        require(checksum == crc32c(block.raw[block.pos:]))
        require(block.num('h') & 0x37 == 0)  # no compression, transaction or control batch
        last = block.num()
        block.take(30)
        count = block.num()
        require(0 < count <= 100 and last == count - 1)
        for i in range(count):
            row = Reader(block.take(block.signed()))
            require(row.num('b') == 0)
            row.signed()
            require(row.signed() == i and row.signed() == -1)
            payload = row.take(row.signed())
            require(row.signed() == 0)
            row.end()
            yield offset + i, payload
        block.end()


def encoded_id(raw):
    value = base64.urlsafe_b64encode(raw).decode().rstrip('=')
    require(valid_id(value))
    return value


class BrokerCheck:
    def __init__(self, servers, expected, dial, on_create, owned=None):
        self.servers = servers.split(',')
        self.expected, self.dial, self.on_create = expected, dial, on_create
        self.brokers = {}
        self.denied = False
        self.created = None
        self.owned = owned
        self.controller = self.leader = None

    def metadata(self, timeout):
        if self.brokers:
            self._metadata(None, deadline(timeout))
            return self.expected
        # The shared 65 s listener budget includes all SSH and TLS handshakes.
        # Bound each individual metadata request and the whole connection pass.
        budget = deadline(35)

        def left():
            return budget(timeout)

        self.bootstrap = self.dial(self.servers[0], left)
        self._metadata(None, left)
        # Resolve through the selected route. Authenticate and check every
        # advertised broker, including those absent from the bootstrap list.
        for endpoint in self.brokers.values():
            channel = self.dial(endpoint, left)
            self._metadata(None, left, channel)
        return self.expected

    def _metadata(self, topic, left, channel=None):
        requested = b'\1' if topic is None else b'\2' + bytes(16) + text(topic, True) + b'\0'
        reply = (channel or self.bootstrap).call(3, 10, requested + bytes(4), left)
        reply.num()
        brokers = {}
        for _ in reply.array(128):
            node = reply.num()
            host, port = reply.string(True), reply.num()
            require(node not in brokers and host)
            brokers[node] = f'{host}:{port}'
            reply.string(True)
            reply.tags()
        require(brokers and len(set(brokers.values())) == len(brokers) and reply.string(True) == self.expected)
        controller = reply.num()
        require(controller in brokers)
        if self.brokers:
            require(brokers == self.brokers)
        self.brokers, self.controller = brokers, brokers[controller]
        require(len(reply.array()) == int(topic is not None))
        if topic is None:
            return None
        error, name, topic_id = reply.num('h'), reply.string(True), reply.take(16)
        require(name == topic)
        if error == 3:  # UNKNOWN_TOPIC_OR_PARTITION
            return None
        require(error == 0 and reply.num('b') == 0 and len(reply.array()) == 1)
        error, partition, leader = reply.num('h'), reply.num(), reply.num()
        require(partition == 0)
        if self.created and self.leader is None and (error == 5 or (error == 0 and leader == -1)):
            return None
        require(error == 0 and leader in brokers)
        self.leader = brokers[leader]
        return encoded_id(topic_id)

    def create(self, topic, timeout):
        left = deadline(timeout)
        item = text(topic, True) + pack('ih', 1, -1) + b'\1\3'
        for name, value in [('retention.ms', '600000'), ('cleanup.policy', 'delete')]:
            item += text(name, True) + text(value, True) + b'\0'
        channel = self.dial(self.controller, left)
        # Persist intent before sending. On an ambiguous response there is
        # no ownership proof and cleanup must never guess by name.
        self.on_create(None)
        reply = channel.call(19, 7, b'\2' + item + b'\0' + pack('i', int(left() * 900)) + bytes(2), left)
        reply.num()
        require(len(reply.array()) == 1 and reply.string(True) == topic)
        topic_id = reply.take(16)
        code = reply.num('h')
        self.denied = code in (29, 31)  # explicit topic/cluster authorization failure
        require(code == 0)
        self.created = encoded_id(topic_id)
        self.owned = self.created
        self.on_create(self.created)

    def describe(self, topic, timeout):
        result = self._metadata(topic, deadline(timeout))
        if result is not None and self.created:
            require(result == self.created)
        return result

    def delete(self, topic, timeout):
        left = deadline(timeout)
        topic_id = self.describe(topic, left())
        require(topic_id and topic_id == self.owned)
        raw = base64.urlsafe_b64decode(topic_id + '==')
        reply = self.dial(self.controller, left).call(
            20, 6, b'\2\0' + raw + b'\0' + pack('i', int(left() * 900)) + b'\0', left)
        reply.num()
        require(len(reply.array()) == 1 and reply.string(True) in (None, topic))
        require(reply.take(16) == raw and reply.num('h') == 0)

    def exchange(self, topic, payloads, remaining):
        require(self.leader and self.created)
        channel = self.dial(self.leader, remaining)
        data = batch(payloads)
        body = pack('hhii', -1, -1, 15000, 1) + text(topic) + pack('iii', 1, 0, len(data)) + data
        ack = deadline(remaining(20))
        reply = channel.call(0, 7, body, lambda: ack(20))
        require(reply.num() == 1 and reply.string() == topic and reply.num() == 1)
        require(reply.num() == 0 and reply.num('h') == 0 and reply.num('q') == 0)
        records = []
        while len(records) < len(payloads):
            body = pack('iiiibiii', -1, 1000, 1, 1048576, 0, 0, -1, 1) + text(topic)
            body += pack('iiiqqiih', 1, 0, -1, len(records), -1, 1048576, 0, 0)
            reply = channel.call(1, 11, body, remaining)
            reply.num()
            require(reply.num('h') == 0 and reply.num() == 0 and reply.num() == 1)
            require(reply.string() == topic and reply.num() == 1 and reply.num() == 0 and reply.num('h') == 0)
            high = reply.num('q')
            reply.num('q')
            require(0 <= high <= len(payloads) and reply.num('q') == 0)
            require(reply.num() in (-1, 0))
            reply.num()
            rows = list(unpack_batch(reply.take(reply.num())))
            require(not rows or rows[0][0] == len(records))
            records.extend(rows)
        require(high == len(payloads) and self.describe(topic, remaining()) == self.created)
        return list(range(len(payloads))), records
