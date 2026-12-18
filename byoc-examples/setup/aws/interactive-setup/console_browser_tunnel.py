"""Serve Console at one local address while its upstream connections change."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Queue
import re
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from urllib.parse import urlsplit

from deployment_preparation import PreparationError, verify_eks_api


ASSET_PATH = re.compile(r'/static/(?:[\w-]+/)*[\w.-]+-[\w-]{6,}\.(?:js|css)')
ASSET_TUNNELS = 6
RANGE_SIZE = 192 * 1024
MAX_ASSET = 16 * 1024 * 1024
MAX_CACHE = 32 * 1024 * 1024
IO_TIMEOUT = 25
HOP_HEADERS = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
               'proxy-connection', 'te', 'trailer', 'transfer-encoding', 'upgrade'}
TRANSPORT_ERRORS = (OSError, HTTPException, PreparationError)
CLIENT_DISCONNECTS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)
RETRY_DELAY = 0.35
PERMANENT_START_ERRORS = {'aws_credentials', 'kube_login', 'kube_access', 'kube_tls', 'missing_kubectl', 'wrong_target'}


def end_to_end_headers(headers):
    hop = HOP_HEADERS | {token.strip().lower() for name, value in headers
                         if name.lower() == 'connection' for token in value.split(',')}
    return [(name, value) for name, value in headers if name.lower() not in hop]


class GuardedConnection(HTTPConnection):
    # Check after connecting, before any signed bytes leave the gateway.
    # A replacement listener cannot inherit an established TCP connection.
    def connect(self):
        super().connect()
        if self.child.poll() is not None:
            self.close()
            raise ConnectionError('Console port forwarding ended')


class Forward:
    def __init__(self, start, closed):
        self.start = start
        self.closed = closed
        self.lock = Lock()
        self.process = None
        self.target = None

    def connect(self):
        with self.lock:
            if self.closed.is_set():
                raise OSError('Console session ended')
            if self.process is None:
                for attempt in range(2):
                    process = self.start()
                    try:
                        address = process.__enter__()
                    except PreparationError as error:
                        if (attempt or error.timed_out or error.category in PERMANENT_START_ERRORS
                                or self.closed.wait(RETRY_DELAY)):
                            raise
                    else:
                        self.child = None
                        if isinstance(address, tuple):
                            address, self.child = address
                        self.process, self.target = process, urlsplit(address)
                        break
            cls = GuardedConnection if self.child is not None else HTTPConnection
            connection = cls(self.target.hostname, self.target.port, timeout=IO_TIMEOUT)
            if self.child is not None:
                connection.child = self.child
            return self.target, connection

    def reset(self, target=None):
        with self.lock:
            if self.process and (target is None or target is self.target):
                try:
                    self.process.__exit__(None, None, None)
                finally:
                    self.process, self.target = None, None

    @contextmanager
    def request(self, method, path, headers, body=None):
        # Retry reads that fail before headers. A login or other write may already have reached Console.
        for attempt in range(2 if method in ('GET', 'HEAD') else 1):
            target, connection = self.connect()
            try:
                connection.request(method, path, body=body, headers=headers)
                response = connection.getresponse()
            except BrowserDisconnected:
                connection.close()
                raise
            except TRANSPORT_ERRORS:
                connection.close()
                self.reset(target)
                if method not in ('GET', 'HEAD') or attempt:
                    raise
            else:
                break
        try:
            yield response
        except TRANSPORT_ERRORS:
            self.reset(target)
            raise
        finally:
            connection.close()


class ConsoleGateway(ThreadingHTTPServer):
    def __init__(self, start, *, range_size=RANGE_SIZE, management_port=None):
        self.closed = Event()
        self.range_size = range_size
        self.browser = Forward(start, self.closed)
        self.forwards = [Forward(start, self.closed) for _ in range(ASSET_TUNNELS)]
        self.available = Queue()
        for forward in self.forwards:
            self.available.put(forward)
        self.pool = ThreadPoolExecutor(max_workers=ASSET_TUNNELS)
        self.cache = {}
        self.cache_bytes = 0
        self.cache_lock = Lock()
        self.management = management_port is not None
        super().__init__(('127.0.0.1', management_port or 0), ConsoleRequest)

    @property
    def origin(self):
        return f'http://127.0.0.1:{self.server_port}'

    def finish(self):
        self.closed.set()
        self.shutdown()
        self.server_close()
        # Stop the children to wake blocked reads before joining the asset workers.
        for forward in [self.browser, *self.forwards]:
            forward.reset()
        self.pool.shutdown(cancel_futures=True)

    def asset_request(self, method, path, extra=None):
        forward = self.available.get()
        try:
            headers = {'Accept-Encoding': 'identity', **(extra or {})}
            with forward.request(method, path, headers) as response:
                # read(amt) can return a partial body for a response with Content-Length.
                data = response.read(MAX_ASSET + 1)
                length = response.getheader('Content-Length')
                if len(data) > MAX_ASSET or (method != 'HEAD' and length and len(data) != int(length)):
                    raise HTTPException('Incomplete or oversized Console asset')
                return response.status, end_to_end_headers(response.getheaders()), data
        finally:
            self.available.put(forward)

    def asset(self, path):
        with self.cache_lock:
            if path in self.cache:
                return self.cache[path]
        status, headers, _ = self.asset_request('HEAD', path)
        metadata = {key.lower(): value for key, value in headers}
        size = int(metadata.get('content-length') or 0)
        if status == 200 and self.range_size < size <= MAX_ASSET and metadata.get('accept-ranges') == 'bytes':
            try:
                parts = list(self.pool.map(lambda start: self.asset_range(path, start, size, metadata),
                                           range(0, size, self.range_size)))
                data = b''.join(parts)
            except (RangeUnavailable, *TRANSPORT_ERRORS):
                # Some versions ignore byte ranges. A full read still works on a healthy route.
                status, headers, data = self.asset_request('GET', path)
        else:
            status, headers, data = self.asset_request('GET', path)
        result = (status, headers, data)
        headers_lower = {key.lower(): value for key, value in headers}
        if (status == 200 and data and 'set-cookie' not in headers_lower
                and 'no-store' not in headers_lower.get('cache-control', '').lower()):
            with self.cache_lock:
                if path not in self.cache and self.cache_bytes + len(data) <= MAX_CACHE:
                    self.cache[path] = result
                    self.cache_bytes += len(data)
        return result

    def asset_range(self, path, first, size, metadata):
        last = min(first + self.range_size, size) - 1
        headers = {'Range': f'bytes={first}-{last}'}
        etag = metadata.get('etag', '')
        validator = etag if etag and not etag.startswith('W/') else metadata.get('last-modified')
        if validator:
            headers['If-Range'] = validator
        for attempt in range(2):
            try:
                status, pairs, data = self.asset_request('GET', path, headers)
                break
            except TRANSPORT_ERRORS:
                if attempt:
                    raise
        fields = {key.lower(): value for key, value in pairs}
        if (status != 206 or fields.get('content-range') != f'bytes {first}-{last}/{size}'
                or len(data) != last - first + 1
                or fields.get('content-encoding', 'identity').lower() != 'identity'
                or any(metadata.get(key) != fields.get(key)
                       for key in ('etag', 'last-modified') if metadata.get(key))):
            raise RangeUnavailable('Console did not return the requested asset version and range')
        return data


class RangeUnavailable(Exception):
    """The Console service could not serve validated byte ranges."""


class BrowserDisconnected(Exception):
    """The browser ended its local request."""


class ConsoleRequest(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'

    def setup(self):
        self.request.settimeout(IO_TIMEOUT)
        super().setup()

    def log_message(self, *_args):
        pass

    def handle(self):
        try:
            super().handle()
        except CLIENT_DISCONNECTS:
            pass

    def respond(self, status, headers, length=None):
        self.send_response_only(status)
        for key, value in headers:
            if length is None or key.lower() != 'content-length':
                self.send_header(key, value)
        if length is not None:
            self.send_header('Content-Length', str(length))
        self.response_started = True
        self.end_headers()

    def request_body(self, remaining):
        while remaining:
            try:
                chunk = self.rfile.read(min(remaining, 64 * 1024))
                if not chunk:
                    raise BrowserDisconnected
            except CLIENT_DISCONNECTS:
                raise BrowserDisconnected from None
            remaining -= len(chunk)
            yield chunk

    def relay(self):
        self.response_started = False
        expected_host = f'127.0.0.1:{self.server.server_port}'
        origin = self.headers.get('Origin')
        if self.server.management and (origin or not self.headers.get('Authorization')):
            self.send_error(403)
            return
        external_login_link = (self.command == 'GET' and self.path in ('/', '/auth/login')
                               and self.headers.get('Sec-Fetch-Mode') == 'navigate')
        if (self.headers.get('Host') != expected_host or (origin and origin != self.server.origin)
                or (self.headers.get('Sec-Fetch-Site') == 'cross-site' and not external_login_link)
                or not self.path.startswith('/') or self.path.startswith('//')):
            self.send_error(403)
            return
        lengths = self.headers.get_all('Content-Length', [])
        length = lengths[0] if lengths else '0'
        if self.headers.get('Transfer-Encoding') or len(lengths) > 1 or not re.fullmatch(r'[0-9]{1,19}', length.strip()):
            self.send_error(400)
            return
        try:
            if (not self.server.management and self.command == 'GET' and ASSET_PATH.fullmatch(self.path)
                    and not self.headers.get('Range')):
                status, headers, data = self.server.asset(self.path)
                self.respond(status, headers, len(data))
                self.wfile.write(data)
                return
            headers = {key: value for key, value in end_to_end_headers(list(self.headers.items()))
                       if key.lower() != 'content-length'}
            length = int(length)
            if lengths:
                headers['Content-Length'] = str(length)
            # The browser keeps its socket open while waiting for the login response.
            # Read only the advertised body, never to EOF on that socket.
            body = self.request_body(length) if length else None
            with self.server.browser.request(self.command, self.path, headers, body) as response:
                if self.server.management and 300 <= response.status < 400:
                    self.send_error(502)
                    return
                try:
                    self.respond(response.status, end_to_end_headers(response.getheaders()))
                except CLIENT_DISCONNECTS:
                    return
                if self.command != 'HEAD':
                    self.copy_response(response)
        except BrowserDisconnected:
            return
        except (ValueError, *TRANSPORT_ERRORS):
            if not self.response_started:
                self.send_error(502, 'Console connection interrupted')
            # A partially delivered response is closed. The next browser read can reconnect.

    def copy_response(self, response):
        # A browser leaving the page should not reset other requests on the same upstream.
        while chunk := response.read1(64 * 1024):
            try:
                self.wfile.write(chunk)
            except CLIENT_DISCONNECTS:
                return

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = relay


@contextmanager
def browser_gateway(start, *, range_size=RANGE_SIZE, management_port=None):
    gateway = ConsoleGateway(start, range_size=range_size, management_port=management_port)
    server = Thread(target=gateway.serve_forever, daemon=True)
    server.start()
    try:
        _, connection = gateway.browser.connect()
        connection.close()
        yield gateway.origin
    finally:
        gateway.finish()
        server.join()


@contextmanager
def browser_connection(directory, review):
    from final_deployment import forward_console_process

    arn = review['consoleEksArn']
    cluster = {'name': arn.rsplit('/', 1)[-1], 'arn': arn}
    namespace = review.get('consoleNamespace', 'automq-console')
    with TemporaryDirectory() as temporary:
        config = str(Path(temporary) / 'kubeconfig')
        env = verify_eks_api(review['region'], cluster, kubeconfig_path=config)
        command = ['kubectl', '--kubeconfig', config, '--context', arn, '-n', namespace, 'port-forward',
                   'service/automq-console-web-loadbalancer', '0:80', '--address', '127.0.0.1']
        with browser_gateway(lambda: forward_console_process(directory, command, env)) as origin:
            yield origin
