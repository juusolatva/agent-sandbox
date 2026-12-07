import http.client
import importlib.util
import json
from pathlib import Path
import socket
import socketserver
import threading
import time
import unittest
import unittest.mock

spec = importlib.util.spec_from_file_location('gateway', Path(__file__).parents[1] / 'docker' / 'gateway.py')
gateway = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gateway)

MODEL = 'allowed/model'
COMPLETION = {'model': MODEL, 'messages': [{'role': 'user', 'content': 'hi'}]}


class Upstream(socketserver.ThreadingTCPServer):
    """Fake inference server; `mode` names the FakeUpstream method that answers."""
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, mode):
        super().__init__(('127.0.0.1', 0), FakeUpstream)
        self.mode, self.stopping, self.received = mode, threading.Event(), []
        threading.Thread(target=self.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True).start()

    @property
    def origin(self):
        return f'http://127.0.0.1:{self.server_address[1]}'

    def stop(self):
        self.stopping.set()
        self.shutdown()
        self.server_close()


class FakeUpstream(socketserver.StreamRequestHandler):
    def handle(self):
        request_line = self.rfile.readline().decode('latin-1').strip()
        headers = {}
        while (line := self.rfile.readline().decode('latin-1').strip()):
            name, _, value = line.partition(':')
            headers[name.strip().lower()] = value.strip()
        body = self.rfile.read(int(headers.get('content-length', 0)))
        self.server.received.append({'line': request_line, 'headers': headers, 'body': body})
        try:
            getattr(self, self.server.mode)(request_line, headers, body)
        except OSError:
            pass  # the gateway hung up, which is what several modes test for

    def respond(self, status, body, extra=b'', kind=b'application/json'):
        self.wfile.write(b'HTTP/1.1 %d X\r\nContent-Type: %s\r\nConnection: close\r\n' % (status, kind) +
                         extra + b'Content-Length: %d\r\n\r\n' % len(body) + body)

    def echo(self, request_line, headers, body):
        self.respond(200, json.dumps({'line': request_line, 'headers': headers,
                                      'body': json.loads(body) if body else None}).encode())

    def peg_error(self, *_):
        self.respond(400, b'{"error": "peg-native parser failed"}')

    def html(self, *_):
        self.respond(200, b'<html></html>', kind=b'text/html')

    def gzip(self, *_):
        self.respond(200, b'\x1f\x8b' + b'\0' * 20, b'Content-Encoding: gzip\r\n')

    def oversized(self, *_):
        self.wfile.write(b'HTTP/1.1 200 X\r\nContent-Type: application/json\r\nContent-Length: 50000000\r\n\r\n')
        for _ in range(50000000 // 65536):
            if self.server.stopping.is_set():
                return
            self.wfile.write(b' ' * 65536)

    def trickle_body(self, *_):
        self.wfile.write(b'HTTP/1.1 200 X\r\nContent-Type: application/json\r\nContent-Length: 100000\r\n\r\n')
        self.trickle(b' ' * 100)

    def trickle_headers(self, *_):
        self.trickle(b'HTTP/1.1 200 X\r\nX-Slow: ' + b'a' * 100)

    def trickle(self, data):
        # One byte every 0.1 s, each well inside any per-read timeout, for at most 10 s.
        for byte in data:
            if self.server.stopping.wait(0.1):
                return
            self.wfile.write(bytes([byte]))
            self.wfile.flush()

    def slow(self, *_):
        self.server.stopping.wait(1.0)
        self.respond(200, b'{}')


class GatewayCase(unittest.TestCase):
    quiet = True  # the gateway's request log is tested in LogTests only

    def start(self, mode='echo', **settings):
        if self.quiet:
            quiet = unittest.mock.patch.object(gateway, 'log')
            quiet.start()
            self.addCleanup(quiet.stop)
        upstream = Upstream(mode)
        self.addCleanup(upstream.stop)
        environ = {'GATEWAY_UPSTREAM': upstream.origin, 'GATEWAY_MODELS': f'{MODEL}, other/model',
                   'GATEWAY_TIMEOUT': '1', 'GATEWAY_CLIENT_TIMEOUT': '1', **settings}
        server = gateway.Gateway(gateway.Config(environ), '127.0.0.1', 0)
        threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.server, self.port = server, server.server_address[1]
        return upstream

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            payload = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
            connection.request(method, path, body=payload, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.getheader('Content-Type'), response.read()
        finally:
            connection.close()

    def raw(self, data, wait=5):
        """Send raw bytes, end the request side, and return all the gateway answers."""
        with socket.create_connection(('127.0.0.1', self.port), timeout=wait) as sock:
            sock.sendall(data)
            sock.shutdown(socket.SHUT_WR)
            chunks = []
            while (chunk := sock.recv(65536)):
                chunks.append(chunk)
            return b''.join(chunks)

    def complete(self, body=COMPLETION, **kwargs):
        return self.request('POST', '/v1/chat/completions', body,
                            {'Content-Type': 'application/json', **kwargs.pop('headers', {})})


class ConfigTests(unittest.TestCase):
    def config(self, **environ):
        return gateway.Config({'GATEWAY_UPSTREAM': 'http://host.docker.internal:1234',
                               'GATEWAY_MODELS': MODEL, **environ})

    def test_defaults(self):
        config = self.config()
        self.assertEqual((config.scheme, config.host, config.port), ('http', 'host.docker.internal', 1234))
        self.assertEqual(config.models, {MODEL})
        self.assertEqual((config.max_tokens, config.max_concurrent, config.timeout), (4096, 2, 120.0))

    def test_upstream_must_be_a_bare_http_origin(self):
        # Built at runtime: a fake credential, but literal userinfo URLs trip secret scanners.
        userinfo = 'http://' + 'user' + ':' + 'pw' + '@host:1'
        for url in ('', 'ftp://host', 'http://', userinfo, 'http://host/v1',
                    'http://host?x=1', 'http://host#f', 'host:1234'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.config(GATEWAY_UPSTREAM=url)
        self.assertEqual(self.config(GATEWAY_UPSTREAM='https://h/').port, 443)

    def test_models_and_limits_are_required_and_positive(self):
        for environ in ({'GATEWAY_MODELS': ''}, {'GATEWAY_MODELS': ' , '}, {'GATEWAY_TIMEOUT': '0'},
                        {'GATEWAY_MAX_TOKENS': '-1'}, {'GATEWAY_TIMEOUT': 'inf'}, {'GATEWAY_PORT': 'x'}):
            with self.subTest(environ=environ), self.assertRaises(ValueError):
                self.config(**environ)

    def test_main_reports_bad_configuration_without_a_traceback(self):
        with unittest.mock.patch('sys.stderr') as stderr:
            self.assertEqual(gateway.main({'GATEWAY_UPSTREAM': 'http://h:1'}), 2)
        self.assertIn('GATEWAY_MODELS', ''.join(call.args[0] for call in stderr.write.call_args_list))


class PolicyTests(GatewayCase):
    def test_allowed_completion_is_reencoded_with_clamped_tokens_and_no_client_headers(self):
        upstream = self.start()
        body = dict(COMPLETION, max_tokens=99999, response_format={'type': 'text'})
        status, _, payload = self.complete(body, headers={'Authorization': 'Bearer secret',
                                                          'X-Forwarded-For': '1.2.3.4', 'Cookie': 'c=1'})
        self.assertEqual(status, 200)
        seen = upstream.received[0]
        self.assertEqual(seen['line'], 'POST /v1/chat/completions HTTP/1.1')
        self.assertEqual(json.loads(seen['body']), dict(body, max_tokens=4096))
        self.assertEqual(set(seen['headers']), {'host', 'accept', 'accept-encoding', 'connection',
                                                'user-agent', 'content-type', 'content-length'})
        self.assertEqual(seen['headers']['accept-encoding'], 'identity')
        self.assertEqual(json.loads(payload)['body']['response_format'], {'type': 'text'})

    def test_missing_or_small_token_limits_are_set_or_kept(self):
        upstream = self.start()
        self.complete()
        self.complete(dict(COMPLETION, max_tokens=10, max_completion_tokens=99999))
        bodies = [json.loads(seen['body']) for seen in upstream.received]
        self.assertEqual(bodies[0]['max_tokens'], 4096)
        self.assertEqual((bodies[1]['max_tokens'], bodies[1]['max_completion_tokens']), (10, 4096))

    def test_model_listing_passes_through(self):
        upstream = self.start()
        status, kind, payload = self.request('GET', '/v1/models')
        self.assertEqual((status, kind), (200, 'application/json'))
        self.assertEqual(json.loads(payload)['line'], 'GET /v1/models HTTP/1.1')
        self.assertIsNone(upstream.received[0]['headers'].get('content-type'))

    def test_disallowed_requests_never_reach_upstream(self):
        upstream = self.start()
        cases = [
            (dict(COMPLETION, model='forbidden/model'), 403), (dict(COMPLETION, model=None), 403),
            (dict(COMPLETION, stream=True), 400), (dict(COMPLETION, n=2), 400),
            (dict(COMPLETION, max_tokens='5'), 400), (dict(COMPLETION, max_tokens=True), 400),
            (dict(COMPLETION, max_tokens=0), 400), (dict(COMPLETION, max_completion_tokens=-1), 400),
            (b'not json', 400), ([COMPLETION], 400), (b'[' * 100000 + b']' * 100000, 400),
            (dict(COMPLETION, model=['x']), 403), (dict(COMPLETION, model={}), 403),
            (dict(COMPLETION, n_predict=100000), 400), (dict(COMPLETION, options={'num_predict': -1}), 400),
        ]
        for body, expected in cases:
            with self.subTest(body=str(body)[:60]):
                status, kind, payload = self.complete(body)
                self.assertEqual(status, expected)
                self.assertEqual(kind, 'application/json')
                self.assertEqual(json.loads(payload)['error']['type'], 'gateway')
        self.assertEqual(upstream.received, [])

    def test_only_two_routes_are_served(self):
        upstream = self.start()
        for method, path, expected in [('GET', '/v1/chat/completions', 404), ('POST', '/v1/models', 404),
                                       ('GET', '/v1/models?x=1', 404), ('GET', '/', 404),
                                       ('GET', '/v1/../v1/models', 404), ('PUT', '/v1/models', 501),
                                       ('DELETE', '/v1/models', 501), ('OPTIONS', '*', 501)]:
            with self.subTest(method=method, path=path):
                self.assertEqual(self.request(method, path)[0], expected)
        self.assertEqual(upstream.received, [])

    def test_proxy_style_requests_are_refused(self):
        upstream = self.start()
        absolute = self.raw(b'GET http://example.com/v1/models HTTP/1.1\r\nHost: example.com\r\n\r\n')
        self.assertTrue(absolute.startswith(b'HTTP/1.1 400 '), absolute[:80])
        connect = self.raw(b'CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n')
        self.assertTrue(connect.startswith(b'HTTP/1.1 501 '), connect[:80])
        garbage = self.raw(b'\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03\r\n\r\n')
        self.assertTrue(garbage.startswith(b'HTTP/1.1 400 ') or garbage == b'', garbage[:80])
        self.assertEqual(upstream.received, [])

    def test_request_bodies_need_a_bounded_content_length(self):
        upstream = self.start(GATEWAY_MAX_REQUEST_BYTES='1000')
        chunked = self.raw(b'POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n'
                           b'2\r\n{}\r\n0\r\n\r\n')
        self.assertTrue(chunked.startswith(b'HTTP/1.1 411 '), chunked[:80])
        missing = self.raw(b'POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\n\r\n')
        self.assertTrue(missing.startswith(b'HTTP/1.1 411 '), missing[:80])
        # Refused from the header alone: the gateway never waits for the oversized body.
        large = self.raw(b'POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: 1001\r\n\r\n')
        self.assertTrue(large.startswith(b'HTTP/1.1 413 '), large[:80])
        superscript = self.raw('POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: ²\r\n\r\n'
                               .encode())
        self.assertTrue(superscript.startswith(b'HTTP/1.1 411 '), superscript[:80])
        short = self.raw(b'POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: 50\r\n\r\n{}')
        self.assertTrue(short.startswith(b'HTTP/1.1 400 '), short[:80])
        self.assertEqual(upstream.received, [])


class UpstreamBoundTests(GatewayCase):
    def test_upstream_errors_keep_their_status_and_body(self):
        self.start('peg_error')
        status, kind, payload = self.complete()
        self.assertEqual((status, kind), (400, 'application/json'))
        self.assertIn(b'peg-native', payload)

    def test_unexpected_content_types_are_neutralized(self):
        self.start('html')
        self.assertEqual(self.request('GET', '/v1/models')[1], 'application/octet-stream')

    def test_trickled_body_and_headers_end_at_the_upstream_deadline(self):
        for mode in ('trickle_body', 'trickle_headers'):
            with self.subTest(mode=mode):
                self.start(mode)
                started = time.monotonic()
                status, _, payload = self.complete()
                self.assertEqual(status, 504, payload)
                self.assertLess(time.monotonic() - started, 3)

    def test_oversized_and_compressed_responses_are_refused(self):
        for mode, message in (('oversized', b'exceeded 100000 bytes'), ('gzip', b'compressed')):
            with self.subTest(mode=mode):
                self.start(mode, GATEWAY_MAX_RESPONSE_BYTES='100000', GATEWAY_TIMEOUT='10')
                status, _, payload = self.complete()
                self.assertEqual(status, 502)
                self.assertIn(message, payload)

    def test_unreachable_upstream_is_a_bad_gateway(self):
        with socket.socket() as unused:
            unused.bind(('127.0.0.1', 0))
            port = unused.getsockname()[1]
        self.start(GATEWAY_UPSTREAM=f'http://127.0.0.1:{port}')
        status, _, payload = self.complete()
        self.assertEqual(status, 502)
        self.assertIn(b'ConnectionRefusedError', payload)


class FailureRecoveryTests(GatewayCase):
    def test_a_failed_tls_handshake_tries_every_address_and_is_a_bad_gateway(self):
        self.start()
        accepted = []
        listener = socket.create_server(('127.0.0.1', 0))
        self.addCleanup(listener.close)
        port = listener.getsockname()[1]

        def hang_up():  # accept, then close at once: the TLS handshake fails with a reset/EOF
            while len(accepted) < 2:
                connection, _ = listener.accept()
                accepted.append(connection)
                connection.close()
        threading.Thread(target=hang_up, daemon=True).start()
        address = (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', port))
        self.server.upstream = gateway.Upstream(gateway.Config({
            'GATEWAY_UPSTREAM': f'https://127.0.0.1:{port}', 'GATEWAY_MODELS': MODEL, 'GATEWAY_TIMEOUT': '5'}))
        resolve = socket.getaddrinfo

        def twice(host, port_, *args, **kwargs):  # the test client's own lookup stays real
            return [address, address] if port_ == port else resolve(host, port_, *args, **kwargs)
        with unittest.mock.patch.object(gateway.socket, 'getaddrinfo', twice):
            status, _, payload = self.request('GET', '/v1/models')
        self.assertEqual(status, 502, payload)
        self.assertEqual(len(accepted), 2)  # the failed handshake moved on to the second address

    def test_a_handler_thread_that_cannot_start_releases_its_connection_slot(self):
        self.start(GATEWAY_MAX_CONNECTIONS='1')
        start = threading.Thread.start
        failures = iter([RuntimeError("can't start new thread")])

        def failing_start(thread):
            if thread.name.startswith('Thread') and (error := next(failures, None)):
                raise error
            return start(thread)
        with unittest.mock.patch.object(threading.Thread, 'start', failing_start):
            with self.assertRaises((ConnectionError, http.client.HTTPException)):
                self.request('GET', '/v1/models')
        self.assertEqual(self.request('GET', '/v1/models')[0], 200)


class ClientBoundTests(GatewayCase):
    def test_slow_clients_are_disconnected_at_the_client_deadline(self):
        self.start(GATEWAY_CLIENT_TIMEOUT='0.5')
        with socket.create_connection(('127.0.0.1', self.port), timeout=5) as sock:
            started = time.monotonic()
            for byte in b'POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\n':
                try:
                    sock.sendall(bytes([byte]))
                except OSError:
                    break
                time.sleep(0.05)
            self.assertEqual(sock.recv(100), b'')
        self.assertLess(time.monotonic() - started, 4)

    def test_concurrent_requests_beyond_the_cap_get_429(self):
        self.start('slow', GATEWAY_MAX_CONCURRENT='1', GATEWAY_TIMEOUT='5')
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.complete()[0])) for _ in range(3)]
        for thread in threads:
            thread.start()
            time.sleep(0.1)
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(results), [200, 429, 429])

    def test_connections_beyond_the_cap_are_closed(self):
        self.start(GATEWAY_MAX_CONNECTIONS='2', GATEWAY_CLIENT_TIMEOUT='5')
        idle = [socket.create_connection(('127.0.0.1', self.port)) for _ in range(2)]
        try:
            time.sleep(0.2)
            with socket.create_connection(('127.0.0.1', self.port), timeout=2) as extra:
                self.assertEqual(extra.recv(100), b'')
        finally:
            for sock in idle:
                sock.close()
        time.sleep(0.2)
        self.assertEqual(self.request('GET', '/v1/models')[0], 200)


class LogTests(GatewayCase):
    quiet = False

    def test_one_json_line_per_request_without_bodies(self):
        self.start()
        with unittest.mock.patch('sys.stderr') as stderr:
            self.complete(dict(COMPLETION, messages=[{'role': 'user', 'content': 'SECRET-PROMPT'}]))
            time.sleep(0.1)
        lines = ''.join(call.args[0] for call in stderr.write.call_args_list).splitlines()
        records = [json.loads(line) for line in lines if line.strip()]
        self.assertEqual([(r['method'], r['path'], r['model'], r['status']) for r in records],
                         [('POST', '/v1/chat/completions', MODEL, 200)])
        self.assertGreater(records[0]['bytes'], 0)
        self.assertNotIn('SECRET-PROMPT', ''.join(lines))



if __name__ == '__main__':
    unittest.main()
