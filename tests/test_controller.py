import base64
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import controller
import execution


def bundle(content=b'hello\n', name='source.txt', executable=False):
    return {name: {'data': base64.b64encode(content).decode(), 'executable': executable}}


class TransferTests(unittest.TestCase):
    def test_invalid_paths_are_rejected(self):
        for name in ('../escape', '/absolute', '.venv/attack', 'a/../escape', '.env', './a'):
            candidate = bundle(name=name)
            with self.subTest(name=name), self.assertRaises(ValueError):
                controller.transfer.validate(candidate)

    def test_export_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'bad').symlink_to('/etc/passwd')
            with self.assertRaises(ValueError):
                controller.transfer.export(root)

    def test_restore_preserves_dependencies_and_handles_deletion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / '.venv').mkdir()
            (root / '.venv' / 'trusted').write_text('dependency')
            (root / 'old.txt').write_text('old')
            controller.transfer.restore(bundle(), root)
            self.assertFalse((root / 'old.txt').exists())
            self.assertEqual((root / '.venv' / 'trusted').read_text(), 'dependency')
            self.assertEqual((root / 'source.txt').read_bytes(), b'hello\n')

    def test_patch_applies_binary_modes_and_missing_newline(self):
        before = bundle(b'old', 'source.txt')
        after = bundle(b'new', 'source.txt', True) | bundle(b'\0binary', 'new.bin')
        diff = controller.patch_bytes(before, after)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'source.txt').write_bytes(b'old')
            subprocess.run(['git', 'apply', '-'], cwd=root, input=diff, check=True)
            self.assertEqual((root / 'source.txt').read_bytes(), b'new')
            self.assertEqual((root / 'new.bin').read_bytes(), b'\0binary')
            self.assertTrue((root / 'source.txt').stat().st_mode & 0o111)

    def test_patch_preserves_non_utf8_text_bytes(self):
        before = bundle(b'caf\xe9 = 1\n', 'latin1.py')
        after = bundle(b'caf\xe9 = 2\n\xff\xfe tail\n', 'latin1.py')
        diff = controller.patch_bytes(before, after)
        self.assertNotIn(b'GIT binary patch', diff)  # Classified as text, so bytes must survive.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'latin1.py').write_bytes(b'caf\xe9 = 1\n')
            subprocess.run(['git', 'apply', '-'], cwd=root, input=diff, check=True)
            self.assertEqual((root / 'latin1.py').read_bytes(), b'caf\xe9 = 2\n\xff\xfe tail\n')

    def test_patch_ignores_host_git_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'gitconfig'
            config.write_text('[color]\n\tui = always\n\tdiff = always\n[core]\n\tautocrlf = true\n')
            with patch.dict(controller.os.environ, {'GIT_CONFIG_GLOBAL': str(config)}):
                diff = controller.patch_bytes(bundle(b'old\n'), bundle(b'new\n'))
        self.assertNotIn(b'\x1b[', diff)
        self.assertIn(b'-old\n+new\n', diff)

    def test_validate_rejects_oversized_field_before_decoding(self):
        oversized = {'big': {'data': 'A' * (controller.transfer.LIMIT // 3 * 4 + 8), 'executable': False}}
        with patch.object(controller.transfer.base64, 'b64decode') as decode, self.assertRaises(ValueError):
            controller.transfer.validate(oversized)
        decode.assert_not_called()
        with self.assertRaises(ValueError):
            controller.transfer.validate({'a': {'data': ['not', 'text'], 'executable': False}})

    def test_load_caps_serialized_input_before_parsing(self):
        import io
        stream = io.BytesIO(b' ' * (controller.transfer.MAX_SERIALIZED + 1))
        with patch.object(controller.transfer.json, 'loads') as loads, self.assertRaises(ValueError):
            controller.transfer.load(stream)
        loads.assert_not_called()
        self.assertEqual(controller.transfer.load(io.BytesIO(json.dumps(bundle()).encode())), bundle())

    def test_export_rejects_linked_root_special_files_and_unreadable_directories(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            real = Path(directory) / 'real'
            real.mkdir()
            (real / 'plain.txt').write_text('ordinary')
            linked = Path(directory) / 'workspace'
            linked.symlink_to(real)
            with self.assertRaises(ValueError):
                controller.transfer.export(linked)
            os.mkfifo(real / 'pipe')
            with self.assertRaises(ValueError):
                controller.transfer.export(real)
            (real / 'pipe').unlink()
            if os.geteuid() != 0:
                hidden = real / 'hidden'
                hidden.mkdir()
                (hidden / 'source.py').write_text('x = 1\n')
                hidden.chmod(0)
                try:
                    with self.assertRaises(ValueError):
                        controller.transfer.export(real)
                finally:
                    hidden.chmod(0o755)

    def test_export_rejects_entry_swapped_to_symlink_after_classification(self):
        import os
        import stat as stat_module
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'swapped').symlink_to('/etc/hostname')
            real_stat = os.stat

            def stale_stat(name, *args, **kwargs):
                result = real_stat(name, *args, **kwargs)
                if name == 'swapped':  # Pretend the entry was a regular file when classified.
                    return os.stat_result((stat_module.S_IFREG | 0o644,) + tuple(result)[1:])
                return result
            with patch.object(controller.transfer.os, 'stat', side_effect=stale_stat), \
                 self.assertRaises(ValueError):
                controller.transfer.export(root)

    def test_stat_failure_during_export_is_a_named_value_error(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'vanishing.py').write_text('x')
            real_stat = os.stat

            def failing_stat(name, *args, **kwargs):
                if name == 'vanishing.py':
                    raise FileNotFoundError(2, 'No such file or directory')
                return real_stat(name, *args, **kwargs)
            with patch.object(controller.transfer.os, 'stat', side_effect=failing_stat), \
                 self.assertRaisesRegex(ValueError, 'Cannot stat vanishing.py'):
                controller.transfer.export(root)

    def test_patch_failure_reports_git_stderr(self):
        failed = subprocess.CompletedProcess([], 128, b'', b'fatal: example failure\n')
        before, after = bundle(), bundle(b'new')
        with patch.object(controller.subprocess, 'run', return_value=failed), \
             self.assertRaisesRegex(RuntimeError, 'fatal: example failure'):
            controller.patch_bytes(before, after)

    def test_export_keeps_stderr_out_of_bundle_and_rejects_truncation(self):
        worker = execution.Worker({'image': 'sha256:fixture', 'config': {}})

        def fake(args, timeout, payload, capture):
            # Docker writes this warning to stderr; merged into stdout it would corrupt the bundle.
            warning = b'WARNING: swap limit not supported\n'
            if not capture.separate_errors:
                return 0, warning.decode() + json.dumps(bundle())
            capture.errors.extend(warning)
            return 0, json.dumps(bundle())
        with patch.object(execution, 'bounded_process', side_effect=fake), \
             patch.object(execution.subprocess, 'run'):
            self.assertEqual(worker.export(), bundle())

        def truncated(args, timeout, payload, capture):
            capture.truncated = True
            return 0, '{"partial'
        with patch.object(execution, 'bounded_process', side_effect=truncated), \
             patch.object(execution.subprocess, 'run'), self.assertRaises(RuntimeError):
            worker.export()

    def test_bounded_process_can_separate_stderr(self):
        capture = execution.Capture(separate_errors=True)
        code, output = execution.bounded_process(
            ['python3', '-c', 'import sys; print("{}"); print("warning", file=sys.stderr)'], 5,
            capture=capture)
        self.assertEqual((code, output), (0, '{}\n'))
        self.assertEqual((capture.error_text(), capture.truncated), ('warning\n', False))

    def test_worker_arguments_are_fixed_and_cleanup_always_runs(self):
        record = {'image': 'sha256:fixture', 'config': {}}
        worker = execution.Worker(record)
        with patch.object(execution, 'bounded_process', return_value=(124, 'timeout')) as run, \
             patch.object(execution.subprocess, 'run') as cleanup:
            code, _ = worker.execute('untrusted command')
        args = run.call_args.args[0]
        self.assertEqual(code, 124)
        self.assertEqual(args[args.index('--network')+1], 'none')
        self.assertIn('--read-only', args)
        self.assertNotIn('/var/run/docker.sock', ' '.join(args))
        self.assertEqual(cleanup.call_args.args[0][:3], ['docker', 'rm', '-f'])

    def test_volume_cleanup_failures_are_reported(self):
        events = []
        worker = execution.Worker({'image': 'x', 'config': {}}, events.append)
        worker.created = True
        failed = subprocess.CompletedProcess([], 1, stderr='volume is in use')
        for outcome in (failed, subprocess.TimeoutExpired('docker', 30), OSError('docker: not found')):
            with self.subTest(outcome=type(outcome).__name__), \
                 patch.object(execution.subprocess, 'run', side_effect=[outcome]), \
                 patch('sys.stderr', new_callable=io.StringIO) as stderr:
                worker.__exit__(None, None, None)
            self.assertIn(worker.volume, stderr.getvalue())
            self.assertEqual(events[-1]['kind'], 'cleanup_error')
        events.clear()
        with patch.object(execution.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, stderr='')):
            worker.__exit__(None, None, None)
        self.assertEqual(events, [])

    def test_runtime_hash_frames_each_file(self):
        self.assertIn('campaign.py', controller.RUNTIME_FILES)
        self.assertIn('sandbox.py', controller.RUNTIME_FILES)
        contents = {name: b'' for name in controller.RUNTIME_FILES}
        def read(path):
            return contents[path.relative_to(Path(controller.__file__).parent).as_posix()]
        layouts = [
            # Same bytes when contents alone are concatenated.
            (b'ab', b''), (b'a', b'b'),
            # Same bytes when names and contents are concatenated without lengths.
            (b'execution.pyY', b''), (b'', b'Yexecution.py')]
        hashes = []
        with patch.object(Path, 'read_bytes', read):
            for first, second in layouts:
                contents['controller.py'], contents['execution.py'] = first, second
                hashes.append(controller.runtime_hash())
        self.assertEqual(len(set(hashes)), len(layouts))

    def test_run_refuses_unprotected_stage2_state(self):
        with self.assertRaises(ValueError):
            controller.run({'image': 'sha256:fixture', 'config': {}}, controller.RunRequest('task'), '/tmp/unused')

    def test_bounded_output_and_timeout(self):
        code, output = execution.bounded_process(
            ['python3', '-c', 'import os; os.write(1, b"x" * 1000000)'], 5, capture=execution.Capture(100))
        self.assertEqual(code, 0)
        self.assertLess(len(output), 200)
        code, _ = execution.bounded_process(['sleep', '2'], .05)
        self.assertEqual(code, 124)

    def test_digest_covers_output_beyond_retention_limit(self):
        # Same retained prefix, different later failure: repetition must not treat them as equal.
        digests = []
        for tail in ('first failure', 'second failure'):
            digest = hashlib.sha256()
            _, output = execution.bounded_process(
                ['python3', '-c', f'print("x" * 20000); print({tail!r})'], 5,
                capture=execution.Capture(100, digest))
            digests.append((output, digest.hexdigest()))
        self.assertEqual(digests[0][0], digests[1][0])
        self.assertNotEqual(digests[0][1], digests[1][1])

    def test_connection_defaults_to_loopback_and_closes_on_failure(self):
        from unittest.mock import Mock
        client_ok, transport = Mock(), Mock()
        http_client = patch.object(controller.inference, 'http_client', return_value=transport)
        http_client.start()
        self.addCleanup(http_client.stop)
        with patch.object(controller.agent, 'OpenAI', return_value=client_ok) as sdk:
            client, model, url = controller.connect(model='example/model')
        self.assertIs(client, client_ok)
        self.assertIs(sdk.call_args.kwargs['http_client'], transport)
        self.assertEqual(sdk.call_args.kwargs['default_headers'], {'Accept-Encoding': 'identity'})
        self.assertEqual(model, 'example/model')
        self.assertEqual(url, 'http://127.0.0.1:1234/v1')
        self.assertEqual(sdk.call_args.kwargs['base_url'], 'http://127.0.0.1:1234/v1')

        with patch.object(controller.agent, 'OpenAI', return_value=client_ok) as sdk:
            _, _, url = controller.connect(base_url='http://127.0.0.1:8080/v1', model='example/model')
        self.assertEqual(url, 'http://127.0.0.1:8080/v1')
        self.assertEqual(sdk.call_args.kwargs['base_url'], 'http://127.0.0.1:8080/v1')

        failing = Mock()
        failing.models.list.side_effect = ConnectionError('unavailable')
        with patch.object(controller.agent, 'OpenAI', return_value=failing), \
             self.assertRaises(ValueError):
            controller.connect(model='example/model')
        failing.close.assert_called_once()


class FakeWorker:
    """Worker stand-in: records commands; export fails once the workspace is 'unexportable'."""
    def __init__(self, record, events=None, deadline=None, broken_after=None):
        self.commands, self.broken_after, self.exports = [], broken_after, 0
        self.launched = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, command, timeout=None, capture=None, **kwargs):
        self.commands.append((command, timeout))
        self.launched = True
        if capture is not None:
            capture.add_output(b'same')
        return 0, 'same'

    def export(self):
        self.exports += 1
        if self.broken_after is not None and self.exports > self.broken_after:
            raise RuntimeError('Source export failed: special file')
        return bundle()


class ControllerRunTests(unittest.TestCase):
    record = {'image': 'sha256:fixture', 'source_hash': 's', 'verification_hash': 'v',
              'config': {'timeout': 450, 'verification': {'source': 'checks', 'command': 'true'}}}

    def run_controller(self, responses, broken_after=None, server_get=None, **kwargs):
        from unittest.mock import Mock
        import types
        workers = []

        def make_worker(*args, **kw):
            workers.append(FakeWorker(*args, broken_after=broken_after, **kw))
            return workers[-1]
        client = self.client = Mock()
        client.with_options.return_value = client
        client.chat.completions.create.side_effect = responses
        client.get.side_effect = server_get or (lambda url, **_: {})  # a server that reveals nothing
        kwargs.setdefault('text_actions', True)
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(controller, 'Worker', side_effect=make_worker), \
             patch.object(controller, 'verify', return_value=(0, 'ok')):
            request = controller.RunRequest('task', model='m', steps=6, timeout=60, **kwargs)
            code = controller.run(self.record, request, directory, client=client)
            run = next(Path(directory).iterdir())
            result = json.loads((run / 'result.json').read_text())
            log = (run / 'controller.log').read_text() if (run / 'controller.log').exists() else ''
            events = run / 'events.jsonl'
            self.events = [json.loads(line) for line in events.read_text().splitlines()] if events.exists() else []
            history = run / 'history.json'
            self.history = json.loads(history.read_text()) if history.exists() else None
        return code, result, workers, log

    @staticmethod
    def reply(content):
        import types
        message = types.SimpleNamespace(content=content, tool_calls=None, model_dump=lambda: {'content': content})
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=message)])

    def test_export_failure_does_not_mask_stall(self):
        code, result, _, _ = self.run_controller([self.reply('<bash>true</bash>')] * 6, broken_after=1)
        self.assertNotEqual(code, 0)
        self.assertEqual(result['stop_reason'], 'repeated_command')
        self.assertIn('special file', result['export_error'])

    def test_export_failure_after_normal_loop_fails_the_run(self):
        code, result, _, _ = self.run_controller([self.reply('plain prose')] * 6, broken_after=1)
        self.assertNotEqual(code, 0)
        self.assertEqual(result['status'], 'failed')
        self.assertIn('special file', result['error'])

    def test_command_timeout_defaults_to_manifest_and_is_validated(self):
        _, result, workers, _ = self.run_controller([self.reply('<bash>ls</bash>'), self.reply('<done>x</done>')])
        self.assertEqual(result['command_timeout'], 450)
        self.assertEqual(workers[0].commands, [('ls', 450)])
        _, result, workers, _ = self.run_controller(
            [self.reply('<bash>ls</bash>'), self.reply('<done>x</done>')], command_timeout=5)
        self.assertEqual(workers[0].commands, [('ls', 5)])
        for value in (0, -1, float('nan'), True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                controller.run(self.record, controller.RunRequest('task', command_timeout=value), '/tmp/unused')

    def test_inference_failures_are_recorded(self):
        import types
        code, result, _, _ = self.run_controller([types.SimpleNamespace(choices=[])])
        self.assertNotEqual(code, 0)
        self.assertIn('no choices', result['error'])
        from unittest.mock import Mock
        client = Mock()
        client.with_options.return_value = client
        client.chat.completions.create.side_effect = ConnectionError('endpoint refused')
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(controller, 'Worker', side_effect=lambda *a, **k: FakeWorker(*a, **k)), \
             patch.object(controller, 'verify', return_value=(0, 'ok')):
            request = controller.RunRequest('task', model='m', steps=2, timeout=60)
            controller.run(self.record, request, directory, client=client)
            run = next(Path(directory).iterdir())
            result = json.loads((run / 'result.json').read_text())
            log = (run / 'controller.log').read_text()
        self.assertIn('endpoint refused', result['error'])
        self.assertIn('Inference API error', log)  # stderr diagnostics reach controller.log

    def test_result_records_context_settings_and_command_count(self):
        _, result, _, _ = self.run_controller(
            [self.reply('<bash>ls</bash>'), self.reply('<bash>pwd</bash>'), self.reply('<done>x</done>')])
        self.assertEqual(result['commands'], 2)
        self.assertEqual(result['max_history_messages'], controller.agent.MAX_HISTORY_MESSAGES)
        self.assertEqual(result['max_context_tokens'], controller.agent.MAX_CONTEXT_TOKENS)
        self.assertEqual(result['max_summary_chars'], controller.agent.MAX_SUMMARY_CHARS)

    def test_history_and_context_accounting_are_saved(self):
        import types
        replies = [self.reply('<bash>ls</bash>'), self.reply('<done>x</done>')]
        for reply, count in zip(replies, (120, 160)):
            reply.usage = types.SimpleNamespace(prompt_tokens=count)
        code, result, _, _ = self.run_controller(replies)
        self.assertEqual(code, 0)
        self.assertEqual(result['model_notes_chars'], controller.agent.MODEL_NOTES_CHARS)
        context = [event for event in self.events if event.get('kind') == 'context']
        self.assertEqual([event['prompt_tokens'] for event in context], [120, 160])
        self.assertFalse(any(event['tools'] for event in context))  # text actions send no schemas
        assistant = [event for event in self.events if event.get('kind') == 'assistant']
        self.assertEqual([event['prompt_tokens'] for event in assistant], [120, 160])
        self.assertEqual(self.history['kind'], 'history')
        self.assertEqual((self.history['condensed'], self.history['model_notes']), ([], ''))

    def test_the_servers_loaded_context_lowers_the_limit(self):
        def server_get(url, **_):
            if url.endswith('/api/v0/models'):
                return {'data': [{'id': 'm', 'state': 'loaded', 'loaded_context_length': 4096}]}
            raise LookupError('404')
        code, result, _, _ = self.run_controller([self.reply('<done>x</done>')], server_get=server_get)
        self.assertEqual(code, 0)
        self.assertEqual((result['server'], result['server_context_tokens']), ('lmstudio', 4096))
        learned = [event for event in self.events if event.get('kind') == 'context_length']
        self.assertEqual([(event['context_tokens'], event['limit']) for event in learned], [(4096, 3072)])
        self.assertEqual(self.history['context_limit'], 3072)

    def test_a_server_without_context_reports_records_none(self):
        code, result, _, _ = self.run_controller([self.reply('<done>x</done>')])
        self.assertEqual(code, 0)
        self.assertEqual((result['server'], result['server_context_tokens']), (None, None))

    def test_context_overflow_stops_the_run_with_its_reason(self):
        overflow = ValueError('request (9000 tokens) exceeds the available context size (4096 tokens)')
        code, result, _, _ = self.run_controller([overflow])
        self.assertNotEqual(code, 0)
        self.assertEqual(result['stop_reason'], 'context_overflow')
        self.assertIn('larger context length', result['error'])
        self.assertEqual(self.history['context_limit'], 4096 - 1024)
        self.assertIn('context_overflow', [event.get('kind') for event in self.events])

    def test_parser_fallback_is_sticky_and_clears_its_error(self):
        responses = [ValueError('peg-native parse failure'), self.reply('<bash>ls</bash>'),
                     self.reply('<done>x</done>')]
        code, result, _, _ = self.run_controller(responses, text_actions=False)
        self.assertEqual(code, 0)
        self.assertTrue(result['text_actions_fallback'])
        calls = self.client.chat.completions.create.call_args_list
        self.assertEqual(['tools' in call.kwargs for call in calls], [True, False, False])

    def test_successful_request_clears_the_previous_error(self):
        from unittest.mock import Mock
        client = Mock()
        client.with_options.return_value = client
        client.chat.completions.create.side_effect = [ValueError('peg-native parse failure'),
                                                      self.reply('<done>x</done>')]
        bounded = controller.DeadlineClient(client, time.monotonic() + 60)
        with self.assertRaises(ValueError):
            bounded.create(model='m', messages=[])
        self.assertIn('peg-native', bounded.last_error)
        bounded.create(model='m', messages=[])
        self.assertIsNone(bounded.last_error)

    def test_commands_refused_at_the_deadline_are_not_counted(self):
        worker = controller.Worker(self.record, deadline=time.monotonic() - 1)
        context = controller.RunContext(self.record, None, worker.deadline, {'commands': 0}, 5)
        session = controller.RunSession(context, worker, True)
        self.assertEqual(session.execute('ls'), (124, 'Exit code: 124\nRun deadline exceeded'))
        self.assertEqual(session.result['commands'], 0)

    def test_fallback_retries_stop_at_the_run_deadline(self):
        from unittest.mock import Mock
        client = Mock()
        client.chat.completions.create.side_effect = [ValueError('peg-native parse failure'),
                                                      TimeoutError('Run deadline exceeded')]
        with patch.object(controller.agent.time, 'sleep') as sleep, \
             patch('sys.stderr'), patch('sys.stdout'):
            message = controller.agent.call_llm_resilient(client, 'm', [{'role': 'user', 'content': 'x'}]).message
        self.assertIsNone(message)
        self.assertEqual(client.chat.completions.create.call_count, 2)
        sleep.assert_not_called()
