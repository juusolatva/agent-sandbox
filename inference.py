"""Bounded HTTP transport for the host controller's inference requests.

Every socket connect, TLS handshake, read and write is clamped to the time left in
the active request budget, so a server that trickles bytes cannot stretch a request
past its wall-clock deadline (DNS resolution is the exception: it is not cancellable).
Every byte read counts against the budget's size cap before the SDK deserializes
anything, and compressed responses are rejected so the decoded size equals the
received size. Requests made without an active budget fail closed.
"""
import contextlib
import contextvars
from dataclasses import dataclass
import socket
import time

import agent

try:  # all three come from requirements-controller.txt
    import httpcore
    import httpx
    import openai
    from openai import DefaultHttpxClient
except ModuleNotFoundError as exc:
    if exc.name not in {'httpcore', 'httpx', 'openai'}:
        raise
    httpcore = httpx = openai = DefaultHttpxClient = None

INSTALL = 'Install requirements-controller.txt in a host virtual environment first'
# BoundedTransport depends on these lines' internals (openai 3.x ships its own HTTP client).
SUPPORTED = {'openai': '2.', 'httpx': '0.28.', 'httpcore': '1.'}

# Raw bytes, headers included, that one inference request may receive.
MAX_RESPONSE_BYTES = agent.env_number('LLM_MAX_RESPONSE_BYTES', 8 * 1024 * 1024, minimum=1024)
IDENTITY = {'', 'identity'}


class ResponseTooLarge(Exception):
    """The inference server sent more than the request's byte budget."""


class ResponseRejected(Exception):
    """The inference server sent a response the controller will not decode."""


class NoBudget(RuntimeError):
    """An inference request was made outside a bounded() block."""


@dataclass
class Budget:
    deadline: float
    limit: int
    received: int = 0

    def clamp(self, timeout, error):
        """The socket timeout for the next operation, raising error once the deadline passes."""
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise error('Inference request deadline exceeded')
        return remaining if timeout is None else min(timeout, remaining)

    def count(self, data):
        self.received += len(data)
        if self.received > self.limit:
            raise ResponseTooLarge(f'Inference response exceeded {self.limit} bytes')
        return data


_active: contextvars.ContextVar[Budget | None] = contextvars.ContextVar('inference_budget', default=None)


def active():
    budget = _active.get()
    if budget is None:
        raise NoBudget('Inference request made without a deadline budget')
    return budget


@contextlib.contextmanager
def bounded(seconds, limit=None):
    """Bound every inference request in this block to seconds of wall clock and limit bytes."""
    budget = Budget(time.monotonic() + seconds, MAX_RESPONSE_BYTES if limit is None else limit)
    token = _active.set(budget)
    try:
        yield budget
    finally:
        _active.reset(token)


if httpcore is not None:
    class BoundedStream(httpcore.NetworkStream):
        def __init__(self, stream):
            self.stream = stream

        def read(self, max_bytes, timeout=None):
            budget = active()
            return budget.count(self.stream.read(max_bytes, budget.clamp(timeout, httpcore.ReadTimeout)))

        def write(self, buffer, timeout=None):
            self.stream.write(buffer, active().clamp(timeout, httpcore.WriteTimeout))

        def close(self):
            self.stream.close()

        def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            timeout = active().clamp(timeout, httpcore.ConnectTimeout)
            return BoundedStream(self.stream.start_tls(ssl_context, server_hostname, timeout))

        def get_extra_info(self, info):
            return self.stream.get_extra_info(info)

    class BoundedBackend(httpcore.NetworkBackend):
        def __init__(self):
            self.backend = httpcore.SyncBackend()

        def connect_tcp(self, host, port, timeout=None, **options):
            """Try each resolved address with the time left, so N addresses share one deadline."""
            active().clamp(timeout, httpcore.ConnectTimeout)
            try:
                addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except OSError as exc:
                raise httpcore.ConnectError(str(exc)) from exc
            error = None
            for address in dict.fromkeys(info[4][0] for info in addresses):
                attempt = active().clamp(timeout, httpcore.ConnectTimeout)
                try:
                    stream = self.backend.connect_tcp(address, port, timeout=attempt, **options)
                except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                    error = exc
                    continue
                return BoundedStream(stream)
            raise error or httpcore.ConnectError(f'No addresses for {host}')

        def connect_unix_socket(self, path, timeout=None, **options):
            timeout = active().clamp(timeout, httpcore.ConnectTimeout)
            return BoundedStream(self.backend.connect_unix_socket(path, timeout=timeout, **options))

        def sleep(self, seconds):
            self.backend.sleep(seconds)

    class BoundedTransport(httpx.HTTPTransport):
        """HTTPTransport whose connections use BoundedBackend and that refuses encoded bodies.

        httpx exposes no network_backend option, so the pool is replaced; httpx is pinned
        in requirements-controller.txt and the tests fail if the pool stops being used.
        """

        def __init__(self):
            super().__init__()
            self._pool = httpcore.ConnectionPool(ssl_context=httpx.create_ssl_context(),
                                                 network_backend=BoundedBackend())

        def handle_request(self, request):
            response = super().handle_request(request)
            encoding = response.headers.get('content-encoding', '').strip().lower()
            if encoding not in IDENTITY:
                response.close()
                raise ResponseRejected(f'Inference response uses Content-Encoding {encoding[:40]!r}')
            return response


def unsupported():
    """Why the installed SDK cannot carry the bounded transport, or None when it can."""
    if DefaultHttpxClient is None:
        return INSTALL
    found = {name: str(getattr(module, '__version__', 'unknown'))
             for name, module in (('openai', openai), ('httpx', httpx), ('httpcore', httpcore))}
    wrong = [f'{name} {found[name]}' for name, prefix in SUPPORTED.items() if not found[name].startswith(prefix)]
    if wrong:
        return f"Unsupported {', '.join(wrong)} for the bounded inference transport. {INSTALL}"
    return None


def http_client():
    """An httpx client for the OpenAI SDK: bounded transport, no redirects, no environment proxies."""
    reason = unsupported()
    if reason:
        raise ValueError(reason)
    return DefaultHttpxClient(transport=BoundedTransport(), follow_redirects=False)


def causes(exc):
    """The exceptions exc was raised from, ending before one repeats if the chain loops."""
    seen, cause = {id(exc)}, exc.__cause__
    while cause is not None:
        if id(cause) in seen:
            return
        seen.add(id(cause))
        yield cause
        cause = cause.__cause__


def describe(exc):
    """Exception text that keeps the transport's reason the SDK wraps as a connection error."""
    text = f'{type(exc).__name__}: {exc}'
    root = exc
    for root in causes(exc):
        pass
    if root is not exc:
        text += f' ({type(root).__name__}: {root})'
    return text
