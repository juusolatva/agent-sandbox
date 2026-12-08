import json
import os
import socket
import socketserver
import threading
import time
import unittest
from unittest.mock import patch

import controller
import inference
import server_context


class BudgetTests(unittest.TestCase):
    def test_clamp_shortens_socket_waits_to_the_time_left(self):
        with inference.bounded(10) as budget:
            self.assertLessEqual(budget.clamp(60, TimeoutError), 10)
            self.assertEqual(budget.clamp(1, TimeoutError), 1)
            self.assertLessEqual(budget.clamp(None, TimeoutError), 10)

    def test_clamp_raises_once_the_deadline_passes(self):
        with inference.bounded(10) as budget:
            budget.deadline = time.monotonic() - 1
            with self.assertRaisesRegex(TimeoutError, 'deadline exceeded'):
                budget.clamp(5, TimeoutError)

    def test_count_rejects_bytes_beyond_the_limit(self):
        with inference.bounded(10, limit=4) as budget:
            self.assertEqual(budget.count(b'abcd'), b'abcd')
            with self.assertRaisesRegex(inference.ResponseTooLarge, 'exceeded 4 bytes'):
                budget.count(b'e')

    def test_requests_outside_a_budget_fail_closed(self):
        with self.assertRaises(inference.NoBudget):
            inference.active()
        with inference.bounded(1) as outer:
            with inference.bounded(2) as inner:
                self.assertIs(inference.active(), inner)
            self.assertIs(inference.active(), outer)
        with self.assertRaises(inference.NoBudget):
            inference.active()

    def test_default_limit_comes_from_the_environment_setting(self):
        with inference.bounded(1) as budget:
            self.assertEqual(budget.limit, inference.MAX_RESPONSE_BYTES)

    def test_describe_stops_at_a_cause_cycle(self):
        first, second = ValueError('first'), OSError('second')
        first.__cause__, second.__cause__ = second, first
        self.assertEqual(inference.describe(first), 'ValueError: first (OSError: second)')
        self.assertEqual(inference.describe(second), 'OSError: second (ValueError: first)')

    def test_describe_keeps_the_wrapped_root_cause(self):
        try:
            try:
                try:
                    raise inference.ResponseTooLarge('Inference response exceeded 9 bytes')
                except inference.ResponseTooLarge as exc:
                    raise OSError('read failed') from exc
            except OSError as exc:
                raise ConnectionError('Connection error.') from exc
        except ConnectionError as exc:
            text = inference.describe(exc)
        self.assertEqual(text, 'ConnectionError: Connection error. '
                               '(ResponseTooLarge: Inference response exceeded 9 bytes)')
        self.assertEqual(inference.describe(ValueError('x')), 'ValueError: x')


COMPLETION = json.dumps({
    'id': 'c', 'object': 'chat.completion', 'created': 0, 'model': 'm',
    'choices': [{'index': 0, 'finish_reason': 'stop',
                 'message': {'role': 'assistant', 'content': '<done>ok</done>'}}]}).encode()
MODELS = json.dumps({'object': 'list', 'data': [{'id': 'm', 'object': 'model', 'created': 0,
                                                  'owned_by': 'x'}]}).encode()
LM_STUDIO_MODELS = json.dumps({'object': 'list', 'data': [{'id': 'm', 'object': 'model', 'state': 'loaded',
                                                            'loaded_context_length': 4096}]}).encode()


TRICKLE_SECONDS = 10
OVERSIZED = 20 * 1024 * 1024


class FakeInferenceServer(socketserver.ThreadingTCPServer):
    """Loopback HTTP server whose replies misbehave in the way `mode` names."""
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, mode, discovery=False):
        super().__init__(('127.0.0.1', 0), FakeInferenceHandler)
        self.mode, self.stopping, self.requests, self.sent = mode, threading.Event(), [], 0
        self.discovery = discovery  # misbehave on model discovery too, not just completions
        threading.Thread(target=self.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True).start()

    @property
    def url(self):
        return f'http://127.0.0.1:{self.server_address[1]}/v1'

    def stop(self):
        self.stopping.set()
        self.shutdown()
        self.server_close()


class FakeInferenceHandler(socketserver.StreamRequestHandler):
    """Serves one request per connection and says so, so the client never reuses a closed socket."""

    def handle(self):
        head = b''
        while b'\r\n\r\n' not in head:
            chunk = self.request.recv(65536)
            if not chunk:
                return
            head += chunk
        header_text, _, body = head.partition(b'\r\n\r\n')
        lines = header_text.decode('latin-1').split('\r\n')
        headers = {k.strip().lower(): v.strip() for k, _, v in (line.partition(':') for line in lines[1:])}
        length = int(headers.get('content-length', 0))
        while len(body) < length:
            body += self.request.recv(65536)
        self.server.requests.append((lines[0], headers))
        try:
            misbehave = self.server.discovery or '/chat/completions' in lines[0]
            getattr(self, self.server.mode if misbehave else 'ok')(lines[0])
        except OSError:
            pass  # the client gave up, which is what most modes test for

    def send(self, data):
        self.request.sendall(data)
        self.server.sent += len(data)

    def reply(self, body, extra=b''):
        self.send(b'HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: application/json\r\n' + extra +
                  b'Content-Length: %d\r\n\r\n' % len(body) + body)

    def ok(self, request_line):
        if ' /api/v0/models' in request_line:
            self.reply(LM_STUDIO_MODELS)
        else:
            self.reply(MODELS if ' /v1/models' in request_line else COMPLETION)

    def trickle_body(self, _request_line):
        # Each byte arrives well inside the SDK's per-read timeout; after TRICKLE_SECONDS the
        # server hangs up, so an unbounded client fails the elapsed-time check instead of hanging.
        self.send(b'HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: application/json\r\nContent-Length: 1000000\r\n\r\n')
        for _ in range(TRICKLE_SECONDS * 10):
            if self.server.stopping.wait(0.1):
                return
            self.send(b' ')

    def trickle_headers(self, _request_line):
        for byte in (b'HTTP/1.1 200 OK\r\nConnection: close\r\nX-Slow: ' + b'a' * 1000)[:TRICKLE_SECONDS * 10]:
            if self.server.stopping.wait(0.1):
                return
            self.send(bytes([byte]))

    def oversized(self, _request_line):
        self.send(b'HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n'
                  % OVERSIZED)
        chunk = b' ' * 65536
        while self.server.sent < OVERSIZED and not self.server.stopping.is_set():
            self.send(chunk)

    def redirect(self, _request_line):
        self.send(b'HTTP/1.1 307 Temporary Redirect\r\nConnection: close\r\nLocation: http://127.0.0.1:9/v1/models\r\n'
                  b'Content-Length: 0\r\n\r\n')

    def gzip(self, _request_line):
        self.reply(b'\x1f\x8b' + b'\0' * 30, b'Content-Encoding: gzip\r\n')


UNSUPPORTED = inference.unsupported()
REQUIRED = os.environ.get('SANDBOX_REQUIRE_CONTROLLER_DEPS') == '1'


@unittest.skipUnless(UNSUPPORTED is None or REQUIRED, UNSUPPORTED or '')
class SupportedSdkTestCase(unittest.TestCase):
    def setUp(self):
        # CI installs the controller lock and sets this, so these tests cannot skip silently.
        if UNSUPPORTED:
            self.fail(f'SANDBOX_REQUIRE_CONTROLLER_DEPS=1: {UNSUPPORTED}')


class FakeBackend:
    """SyncBackend stand-in: every address blackholes until its timeout, except `reachable`."""

    def __init__(self, reachable=None):
        self.attempts, self.reachable = [], reachable

    def connect_tcp(self, host, port, timeout=None, **_options):
        self.attempts.append((host, timeout))
        if host == self.reachable:
            return 'stream'
        time.sleep(timeout)
        raise inference.httpcore.ConnectTimeout('timed out')


class ConnectTests(SupportedSdkTestCase):
    ADDRESSES = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (f'192.0.2.{n}', 80)) for n in (1, 1, 2, 3, 4, 5)]

    def connect(self, backend, seconds):
        bounded = inference.BoundedBackend()
        bounded.backend = backend
        with patch.object(inference.socket, 'getaddrinfo', return_value=self.ADDRESSES), \
             inference.bounded(seconds):
            return bounded.connect_tcp('inference.example', 80, timeout=30)

    def test_all_resolved_addresses_share_one_deadline(self):
        backend, started = FakeBackend(), time.monotonic()
        with self.assertRaises(inference.httpcore.ConnectTimeout):
            self.connect(backend, 0.3)
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(backend.attempts[0][0], '192.0.2.1')
        self.assertLessEqual(backend.attempts[0][1], 0.3)
        self.assertEqual(len({host for host, _ in backend.attempts}), len(backend.attempts))

    def test_a_later_address_is_used_when_an_earlier_one_fails(self):
        backend = FakeBackend(reachable='192.0.2.2')
        with patch.object(FakeBackend, 'connect_tcp', autospec=True, side_effect=[
                inference.httpcore.ConnectError('refused'), 'stream']) as connect:
            stream = self.connect(backend, 5)
        self.assertEqual(stream.stream, 'stream')
        self.assertEqual([call.args[1] for call in connect.call_args_list], ['192.0.2.1', '192.0.2.2'])

    def test_resolution_failure_is_a_connect_error(self):
        bounded = inference.BoundedBackend()
        with patch.object(inference.socket, 'getaddrinfo', side_effect=socket.gaierror('no such host')), \
             inference.bounded(5), self.assertRaisesRegex(inference.httpcore.ConnectError, 'no such host'):
            bounded.connect_tcp('missing.example', 80)


class VersionTests(unittest.TestCase):
    def test_an_unsupported_sdk_is_refused_with_its_version(self):
        if inference.DefaultHttpxClient is None:
            self.assertEqual(inference.unsupported(), inference.INSTALL)
            return
        with patch.object(inference.openai, '__version__', '3.46.0'):
            reason = inference.unsupported()
            with self.assertRaisesRegex(ValueError, 'Unsupported openai 3.46.0'):
                inference.http_client()
        self.assertIn('requirements-controller.txt', reason)


class BoundedTransportTests(SupportedSdkTestCase):
    """The pinned SDK against loopback servers that are slow, oversized or compressed."""

    def serve(self, mode, discovery=False):
        server = FakeInferenceServer(mode, discovery)
        self.addCleanup(server.stop)
        return server

    def connected(self, server, timeout=30):
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'local'}):
            client, _, _ = controller.connect(server.url, 'm', timeout)
        self.addCleanup(client.close)
        return client

    def complete(self, client, seconds):
        deadline = controller.DeadlineClient(client, time.monotonic() + seconds)
        started = time.monotonic()
        try:
            deadline.create(model='m', messages=[{'role': 'user', 'content': 'hi'}])
        except Exception as exc:
            return exc, deadline.last_error, time.monotonic() - started
        self.fail('the request should have failed')

    def test_a_well_behaved_server_still_works_uncompressed(self):
        server = self.serve('ok')
        client = self.connected(server)
        response = controller.DeadlineClient(client, time.monotonic() + 30).create(model='m', messages=[])
        self.assertEqual(response.choices[0].message.content, '<done>ok</done>')
        self.assertTrue(all(headers['accept-encoding'] == 'identity' for _, headers in server.requests))

    def test_a_trickled_body_stops_at_the_request_deadline(self):
        client = self.connected(self.serve('trickle_body'))
        with patch.object(controller.agent, 'LLM_TIMEOUT', 30):
            exc, error, elapsed = self.complete(client, 1.0)
        self.assertEqual(type(exc).__name__, 'APITimeoutError')
        self.assertIn('ReadTimeout', error)
        self.assertLess(elapsed, 3)

    def test_trickled_headers_stop_at_the_request_deadline(self):
        server = self.serve('trickle_headers')
        client = self.connected(server)
        with patch.object(controller.agent, 'LLM_TIMEOUT', 30):
            exc, error, elapsed = self.complete(client, 1.0)
        self.assertEqual(type(exc).__name__, 'APITimeoutError')
        self.assertLess(elapsed, 3)

    def test_model_discovery_is_bounded_by_its_own_deadline(self):
        server = self.serve('trickle_body', discovery=True)
        started = time.monotonic()
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'local'}), \
             self.assertRaisesRegex(ValueError, 'APITimeoutError'):
            controller.connect(server.url, 'm', 1)
        self.assertLess(time.monotonic() - started, 3)

    def test_an_oversized_body_is_cut_off_at_the_byte_limit(self):
        server = self.serve('oversized')
        client = self.connected(server)
        with patch.object(inference, 'MAX_RESPONSE_BYTES', 200000):
            exc, error, _ = self.complete(client, 30)
        self.assertEqual(type(exc).__name__, 'APIConnectionError')
        self.assertIn('ResponseTooLarge: Inference response exceeded 200000 bytes', error)
        self.assertLess(server.sent, OVERSIZED)

    def test_a_compressed_body_is_refused_before_decoding(self):
        client = self.connected(self.serve('gzip'))
        exc, error, _ = self.complete(client, 30)
        self.assertEqual(type(exc).__name__, 'APIConnectionError')
        self.assertIn("ResponseRejected: Inference response uses Content-Encoding 'gzip'", error)

    def test_requests_outside_a_budget_fail_closed(self):
        client = self.connected(self.serve('ok'))
        with self.assertRaises(Exception) as caught:
            client.models.list()
        self.assertIn('NoBudget', inference.describe(caught.exception))

    def test_context_probe_goes_through_the_bounded_transport(self):
        server = self.serve('ok')
        client = self.connected(server)
        probe = server_context.ContextProbe(client, 'm', time.monotonic() + 30)
        self.assertEqual(probe.context(), 4096)
        self.assertEqual(server.requests[-1][0], 'GET /api/v0/models HTTP/1.1')
        small = server_context.ContextProbe(client, 'm', time.monotonic() + 30)
        with patch.object(server_context, 'PROBE_BYTES', 100):
            self.assertIsNone(small.context())  # cut off at the probe's byte cap, not decoded

    def test_redirects_are_not_followed(self):
        client = self.connected(self.serve('ok'))
        redirect = self.serve('redirect', discovery=True)
        redirected = client.with_options(base_url=redirect.url)
        with inference.bounded(5), self.assertRaises(Exception) as caught:
            redirected.models.list()
        self.assertEqual(type(caught.exception).__name__, 'APIStatusError')
        self.assertEqual(len(redirect.requests), 1)


if __name__ == '__main__':
    unittest.main()
