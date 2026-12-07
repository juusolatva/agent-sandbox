"""Allowlisting HTTP gateway between the legacy Compose sandbox and the inference server.

Runs as `python3 -I /opt/gateway.py` with only the standard library. Model-chosen
code in the sandbox can reach nothing but this gateway, so every request is treated as
hostile. The gateway serves only GET /v1/models and POST /v1/chat/completions. It accepts
only allowlisted models, standard request fields, and non-streaming completions with a
capped max_tokens. It
re-encodes the request JSON and forwards no client headers. Client reads, the upstream
exchange and response writes each get a wall-clock deadline. Request and response bodies
have byte caps, compressed upstream bodies are refused, and concurrent requests and
connections are capped. Errors go to stderr as one JSON line per request, never bodies.
"""
import http.client
import http.server
import json
import os
import socket
import ssl
import sys
import threading
import time
import urllib.parse

ROUTES = {('GET', '/v1/models'), ('POST', '/v1/chat/completions')}
JSON = 'application/json'
IDENTITY = {'', 'identity'}
CHUNK = 65536


def log(record):
    print(json.dumps(record), file=sys.stderr, flush=True)


class Refused(Exception):
    """A request the gateway answers itself, with an HTTP status, instead of forwarding."""

    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status


def positive(environ, name, default, cast=int):
    raw = environ.get(name, '').strip()
    try:
        value = cast(raw) if raw else default
    except ValueError:
        raise ValueError(f'{name} must be a number, got {raw!r}') from None
    if not 0 < value < float('inf'):
        raise ValueError(f'{name} must be a positive number, got {raw!r}')
    return value


def upstream_origin(raw):
    """(scheme, host, port) of an http(s) origin without credentials, path, query or fragment."""
    url = urllib.parse.urlsplit(raw.strip())
    if url.scheme not in {'http', 'https'} or not url.hostname:
        raise ValueError('GATEWAY_UPSTREAM must be an http:// or https:// origin')
    extras = (url.username, url.password, url.path.strip('/'), url.query, url.fragment)
    if any(extras):
        raise ValueError('GATEWAY_UPSTREAM must be a bare origin such as http://host:1234')
    return url.scheme, url.hostname, url.port or (443 if url.scheme == 'https' else 80)


class Config:
    """Gateway settings, read once from the environment and validated at startup."""

    def __init__(self, environ):
        self.scheme, self.host, self.port = upstream_origin(environ.get('GATEWAY_UPSTREAM', ''))
        self.models = frozenset(filter(None, (m.strip() for m in environ.get('GATEWAY_MODELS', '').split(','))))
        if not self.models:
            raise ValueError('GATEWAY_MODELS must list at least one model')
        self.listen_port = positive(environ, 'GATEWAY_PORT', 1234)
        self.timeout = positive(environ, 'GATEWAY_TIMEOUT', 120.0, float)
        self.client_timeout = positive(environ, 'GATEWAY_CLIENT_TIMEOUT', 30.0, float)
        self.max_request_bytes = positive(environ, 'GATEWAY_MAX_REQUEST_BYTES', 1024 * 1024)
        self.max_response_bytes = positive(environ, 'GATEWAY_MAX_RESPONSE_BYTES', 8 * 1024 * 1024)
        self.max_tokens = positive(environ, 'GATEWAY_MAX_TOKENS', 4096)
        self.max_concurrent = positive(environ, 'GATEWAY_MAX_CONCURRENT', 2)
        self.max_connections = positive(environ, 'GATEWAY_MAX_CONNECTIONS', 16)


def shut_down(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass  # already closed


class Watchdog:
    """Shuts registered sockets down once a deadline passes, waking any blocked call on them."""

    def __init__(self, seconds):
        self.deadline = time.monotonic() + seconds
        self.sockets = []
        self.fired = False
        self.lock = threading.Lock()  # the timer thread fires while the request thread watches
        self.timer = threading.Timer(seconds, self.fire)
        self.timer.daemon = True
        self.timer.start()

    def remaining(self):
        left = self.deadline - time.monotonic()
        if left <= 0 or self.fired:
            raise TimeoutError('deadline exceeded')
        return left

    def watch(self, sock):
        with self.lock:
            self.sockets.append(sock)
            fired = self.fired
        if fired:  # a socket registered after the deadline is shut down at once
            shut_down(sock)
        return sock

    def fire(self):
        with self.lock:
            self.fired = True
            sockets = list(self.sockets)
        for sock in sockets:
            shut_down(sock)

    def cancel(self):
        self.timer.cancel()


def request_json(raw):
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        raise Refused(400, 'request body is not JSON') from None
    if not isinstance(body, dict):
        raise Refused(400, 'request body must be a JSON object')
    return body


# (field, values allowed when present, status, reason) for the non-model request checks.
# Standard OpenAI chat-completion fields. Anything else (llama.cpp n_predict, Ollama options,
# vLLM extras) could override the token cap or other limits upstream, so it is refused.
FIELDS = frozenset({'model', 'messages', 'tools', 'tool_choice', 'parallel_tool_calls', 'max_tokens',
                    'max_completion_tokens', 'temperature', 'top_p', 'stop', 'seed', 'n', 'stream',
                    'presence_penalty', 'frequency_penalty', 'response_format', 'user'})
ALLOWED_VALUES = (('stream', (None, False), 400, 'streaming is not supported'),
                  ('n', (None, 1), 400, 'only one choice per request is supported'))
TOKEN_FIELDS = ('max_tokens', 'max_completion_tokens')


def is_positive_int(value):
    return type(value) is int and value > 0  # bool is a subclass of int; `type` excludes it


def capped_tokens(body, key, cap):
    """The token limit to forward for key: the request's own, lowered to cap."""
    requested = body.get(key)
    if requested is None:
        return cap
    if not is_positive_int(requested):
        raise Refused(400, f'{key} must be a positive integer')
    return min(requested, cap)


def check_fields_and_model(body, models):
    unknown = sorted(set(body) - FIELDS)
    if unknown:
        raise Refused(400, f'unsupported request fields: {", ".join(unknown)[:200]}')
    model = body.get('model')
    if not isinstance(model, str) or model not in models:  # lists and dicts are unhashable
        raise Refused(403, 'model is not allowed')


def completion_body(body, config):
    """The request re-encoded after the field, model, streaming and token checks."""
    check_fields_and_model(body, config.models)
    for field, allowed, status, reason in ALLOWED_VALUES:
        if body.get(field) not in allowed:
            raise Refused(status, reason)
    limits = {key: capped_tokens(body, key, config.max_tokens) for key in TOKEN_FIELDS}
    body['max_tokens'] = limits['max_tokens']
    if 'max_completion_tokens' in body:
        body['max_completion_tokens'] = limits['max_completion_tokens']
    return json.dumps(body).encode()


class Upstream:
    """One bounded request/response exchange with the configured inference server."""

    def __init__(self, config):
        self.config = config
        self.tls = ssl.create_default_context() if config.scheme == 'https' else None

    def connect(self, watchdog):
        """Try each resolved address with the time left, so every attempt shares one deadline."""
        error = None
        for family, kind, proto, _, address in socket.getaddrinfo(self.config.host, self.config.port,
                                                                  type=socket.SOCK_STREAM):
            sock = watchdog.watch(socket.socket(family, kind, proto))
            try:
                sock.settimeout(watchdog.remaining())
                sock.connect(address)
                if self.tls is None:
                    return sock
                # A failed handshake (ssl.SSLError is an OSError) closes this socket and tries the next address.
                return watchdog.watch(self.tls.wrap_socket(sock, server_hostname=self.config.host))
            except OSError as exc:
                sock.close()
                error = exc
        raise error or OSError('upstream has no addresses')

    def connection(self, watchdog):
        connection = http.client.HTTPConnection(self.config.host, self.config.port)
        connection.sock = self.connect(watchdog)
        return connection

    def exchange(self, method, path, body):
        """(status, content type, body) from upstream, bounded by time and size."""
        watchdog = Watchdog(self.config.timeout)
        connection = None
        try:
            connection = self.connection(watchdog)
            headers = {'Accept': JSON, 'Accept-Encoding': 'identity',
                       'Connection': 'close', 'User-Agent': 'agent-sandbox-gateway'}
            if body is not None:
                headers['Content-Type'] = JSON
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, content_type(response), self.read(response, watchdog)
        except (OSError, http.client.HTTPException) as exc:
            # A fired watchdog surfaces as whatever the shut-down socket caused: EOF, a bad
            # status line, a reset. The deadline is the reason, so report that first.
            if watchdog.fired or isinstance(exc, TimeoutError):
                raise Refused(504, 'upstream deadline exceeded') from None
            raise Refused(502, f'upstream error: {type(exc).__name__}') from None
        finally:
            watchdog.cancel()
            if connection is not None:
                connection.close()

    def read(self, response, watchdog):
        encoding = (response.getheader('Content-Encoding') or '').strip().lower()
        if encoding not in IDENTITY:
            raise Refused(502, 'upstream response is compressed')
        limit, chunks, size = self.config.max_response_bytes, [], 0
        while True:
            watchdog.remaining()
            chunk = response.read1(CHUNK)
            if not chunk:
                return self.complete(response, watchdog, chunks)
            size += len(chunk)
            if size > limit:
                raise Refused(502, f'upstream response exceeded {limit} bytes')
            chunks.append(chunk)


    @staticmethod
    def complete(response, watchdog, chunks):
        """The body, once EOF is known to be the real end rather than a deadline or a cut."""
        if watchdog.fired:
            raise TimeoutError('deadline exceeded')
        if response.length:  # bytes the Content-Length promised that never arrived
            raise http.client.IncompleteRead(b'', response.length)
        return b''.join(chunks)


def content_type(response):
    value = (response.getheader('Content-Type') or '').split(';')[0].strip().lower()
    return value if value in {JSON, 'text/plain'} else 'application/octet-stream'


class Handler(http.server.BaseHTTPRequestHandler):
    """One request per connection; anything outside ROUTES is answered by the gateway itself."""

    server: 'Gateway'
    protocol_version = 'HTTP/1.1'
    server_version = 'agent-sandbox-gateway'
    sys_version = ''

    def setup(self):
        super().setup()
        self.watchdog = Watchdog(self.server.config.client_timeout)
        self.watchdog.watch(self.connection)
        self.started, self.model, self.sent = time.monotonic(), None, 0

    def finish(self):
        self.watchdog.cancel()
        super().finish()

    def handle_one_request(self):
        # The request line and headers must also arrive before the client deadline.
        self.connection.settimeout(self.server.config.client_timeout)
        self.close_connection = True
        super().handle_one_request()

    def do_GET(self):
        self.serve(None)

    def do_POST(self):
        self.serve(self.read_body)

    def serve(self, reader):
        try:
            if (self.command, self.path) not in ROUTES:
                raise Refused(404 if self.path.startswith('/') else 400, 'route is not allowed')
            body = self.completion(reader()) if reader else None
            self.watchdog.cancel()  # the client delivered its request; the upstream deadline applies now
            self.forward(body)
        except Refused as refused:
            self.reply(refused.status, JSON,
                       json.dumps({'error': {'message': str(refused), 'type': 'gateway'}}).encode())

    def read_body(self):
        length = content_length(self.headers, self.server.config.max_request_bytes)
        body = self.rfile.read(length)
        if len(body) != length:
            raise Refused(400, 'request body ended early')
        return body

    def completion(self, raw):
        body = request_json(raw)
        model = body.get('model')
        self.model = model[:200] if isinstance(model, str) else None
        return completion_body(body, self.server.config)

    def forward(self, body):
        if not self.server.slots.acquire(blocking=False):
            raise Refused(429, 'too many concurrent inference requests')
        try:
            status, kind, payload = self.server.upstream.exchange(self.command, self.path, body)
        finally:
            self.server.slots.release()
        self.reply(status, kind, payload)

    def reply(self, status, kind, payload):
        self.watchdog.cancel()
        self.watchdog = Watchdog(self.server.config.client_timeout)
        self.watchdog.watch(self.connection)
        self.sent = len(payload)  # send_response logs the request, so record the size first
        self.send_response(status)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(payload)

    def send_error(self, code, message=None, explain=None):
        # Malformed requests (bad request line, unsupported method) get the same JSON shape.
        self.close_connection = True
        self.reply(code, JSON,
                   json.dumps({'error': {'message': message or 'request refused', 'type': 'gateway'}}).encode())

    def log_request(self, code='-', size='-'):
        record = {'method': getattr(self, 'command', None), 'path': getattr(self, 'path', '')[:200],
                  'model': self.model,
                  'status': code, 'bytes': self.sent,
                  'seconds': round(time.monotonic() - self.started, 3)}
        log(record)

    def log_message(self, format, *args):
        pass  # log_request writes the one structured line per request


def content_length(headers, limit):
    """The declared body size: required, unchunked, and at most limit."""
    if headers.get('Transfer-Encoding') is not None:
        raise Refused(411, 'chunked request bodies are not supported')
    length = headers.get('Content-Length', '')
    if not (length.isascii() and length.isdigit()):  # isdigit alone accepts '²', which int() rejects
        raise Refused(411, 'Content-Length is required')
    if int(length) > limit:
        raise Refused(413, 'request body is too large')
    return int(length)


class Gateway(http.server.ThreadingHTTPServer):
    """Threaded server that drops connections beyond the configured cap instead of queueing them."""

    daemon_threads = True
    request_queue_size = 16

    def __init__(self, config, host='0.0.0.0', port=None):
        self.config, self.upstream = config, Upstream(config)
        self.slots = threading.BoundedSemaphore(config.max_concurrent)
        self.connections = threading.BoundedSemaphore(config.max_connections)
        super().__init__((host, config.listen_port if port is None else port), Handler)

    def process_request(self, request, client_address):
        if not self.connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            # No handler thread started (e.g. the PID limit), so its finally will not release
            # the slot. socketserver then logs the error and closes the request.
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()

    def handle_error(self, request, client_address):
        # A client that hangs up mid-reply is routine; never print tracebacks with request data.
        log({'error': type(sys.exc_info()[1]).__name__})


def main(environ=os.environ):
    try:
        config = Config(environ)
    except ValueError as exc:
        print(f'gateway: {exc}', file=sys.stderr)
        return 2
    with Gateway(config) as server:
        log({'listening': config.listen_port, 'upstream': f'{config.scheme}://{config.host}:{config.port}',
             'models': sorted(config.models)})
        server.serve_forever()
    return 0


if __name__ == '__main__':
    sys.exit(main())
