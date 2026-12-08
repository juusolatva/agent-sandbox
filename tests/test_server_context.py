"""Loaded context length discovery (server_context.py) against recorded server replies."""
import time
import types
import unittest
from unittest.mock import patch

import server_context

# Shapes as LM Studio 0.4 and Ollama 0.40 return them (trimmed).
LM_STUDIO = {'object': 'list', 'data': [
    {'id': 'qwen/qwen3.5-9b', 'object': 'model', 'state': 'not-loaded', 'max_context_length': 262144},
    {'id': 'flint@iq3_xxs', 'object': 'model', 'state': 'loaded', 'max_context_length': 262144,
     'loaded_context_length': 32768}]}
OLLAMA = {'models': [{'name': 'qwen3:4b', 'model': 'qwen3:4b', 'size': 1, 'context_length': 8192}]}
LM_STUDIO_UNKNOWN = {'error': 'Unexpected endpoint or method. (GET /api/ps)'}  # with HTTP 200


class FakeClient:
    """The SDK client surface the probe uses: base_url and get(); replies keyed by path."""

    def __init__(self, replies, base_url='http://inference.example:1234/v1/'):
        self.base_url, self.replies, self.requests = base_url, replies, []

    def get(self, url, cast_to, options):
        self.requests.append((url, options['timeout']))
        reply = self.replies.get(url.split(':1234', 1)[1])
        if isinstance(reply, Exception) or reply is None:
            raise reply or LookupError('404 page not found')
        return reply


def probe(replies, model, deadline=None, **kwargs):
    client = FakeClient(replies, **kwargs)
    return server_context.ContextProbe(client, model, deadline or time.monotonic() + 60), client


class ParsingTests(unittest.TestCase):
    def test_lm_studio_reports_the_loaded_context_only(self):
        self.assertEqual(server_context.lm_studio_context(LM_STUDIO, 'flint@iq3_xxs'), 32768)
        self.assertIsNone(server_context.lm_studio_context(LM_STUDIO, 'qwen/qwen3.5-9b'))  # not loaded yet
        self.assertIsNone(server_context.lm_studio_context(LM_STUDIO, 'missing'))

    def test_ollama_matches_the_model_name_with_or_without_its_tag(self):
        self.assertEqual(server_context.ollama_context(OLLAMA, 'qwen3:4b'), 8192)
        tagged = {'models': [dict(OLLAMA['models'][0], name='qwen3:latest', model='qwen3:latest')]}
        self.assertEqual(server_context.ollama_context(tagged, 'qwen3'), 8192)
        self.assertIsNone(server_context.ollama_context({'models': []}, 'qwen3:4b'))

    def test_untrusted_replies_yield_nothing(self):
        for value in (True, 0, -5, 2 ** 31, '32768', 3.5, None):
            data = {'models': [{'name': 'm', 'context_length': value}]}
            self.assertIsNone(server_context.ollama_context(data, 'm'), value)
        unhashable = {'models': [{'name': ['m'], 'model': {'m': 1}, 'context_length': 8192}],
                      'data': [{'id': ['m'], 'state': 'loaded', 'loaded_context_length': 8192}]}
        for data in (LM_STUDIO_UNKNOWN, [], 'text', None, {'data': 'x'}, {'data': [1, 'x', None]}, unhashable):
            self.assertIsNone(server_context.lm_studio_context(data, 'm'), data)
            self.assertIsNone(server_context.ollama_context(data, 'm'), data)

    def test_server_root_drops_the_openai_path(self):
        for base, root in (('http://h:1234/v1', 'http://h:1234'), ('http://h:1234/v1/', 'http://h:1234'),
                           ('http://h/proxy/v1', 'http://h/proxy'), ('http://h:8080', 'http://h:8080')):
            self.assertEqual(server_context.server_root(base), root)


class ProbeTests(unittest.TestCase):
    def test_lm_studio_context_is_found_on_the_first_probe(self):
        context, client = probe({'/api/v0/models': LM_STUDIO, '/api/ps': LM_STUDIO_UNKNOWN}, 'flint@iq3_xxs')
        self.assertEqual(context.context(), 32768)
        self.assertEqual((context.server, context.context()), ('lmstudio', 32768))
        self.assertEqual([url for url, _ in client.requests], ['http://inference.example:1234/api/v0/models'])

    def test_ollama_is_probed_again_until_the_model_is_loaded(self):
        replies = {'/api/ps': {'models': []}}
        context, client = probe(replies, 'qwen3:4b')
        self.assertIsNone(context.context())  # the first chat request has not loaded it yet
        replies['/api/ps'] = OLLAMA
        self.assertEqual(context.context(), 8192)
        self.assertEqual(context.server, 'ollama')
        self.assertEqual(len(client.requests), 4)  # LM Studio's path 404s each time

    def test_probes_are_bounded_for_servers_that_reveal_nothing(self):
        context, client = probe({}, 'm')  # a router or another server: every path 404s
        for _ in range(10):
            self.assertIsNone(context.context())
        self.assertEqual(len(client.requests), server_context.MAX_PROBES * len(server_context.PROBES))
        self.assertTrue(all(timeout <= server_context.PROBE_SECONDS for _, timeout in client.requests))

    def test_no_probe_after_the_run_deadline(self):
        context, client = probe({'/api/ps': OLLAMA}, 'qwen3:4b', deadline=time.monotonic() - 1)
        self.assertIsNone(context.context())
        self.assertEqual(client.requests, [])

    def test_errors_are_not_fatal(self):
        context, _ = probe({'/api/v0/models': TimeoutError('slow'), '/api/ps': ValueError('bad json')}, 'm')
        self.assertIsNone(context.context())

    def test_a_client_without_generic_requests_is_not_fatal(self):
        bare = types.SimpleNamespace(chat=None)  # e.g. a test double that only does chat completions
        self.assertIsNone(server_context.ContextProbe(bare, 'm', time.monotonic() + 60).context())

    def test_a_parser_failure_is_not_fatal(self):
        def broken(reply, model):
            raise TypeError('unhashable')
        context, _ = probe({'/api/v0/models': LM_STUDIO, '/api/ps': OLLAMA}, 'qwen3:4b')
        with patch.object(server_context, 'PROBES', (('lmstudio', '/api/v0/models', broken),
                                                     ('ollama', '/api/ps', server_context.ollama_context))):
            self.assertEqual(context.context(), 8192)


if __name__ == '__main__':
    unittest.main()
