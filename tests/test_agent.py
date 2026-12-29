import contextlib
import importlib.util
import io
import json
from pathlib import Path
import shlex
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import Mock, patch

# Harness tests do not require the SDK, a model server, or network access.
class FakeAPITimeoutError(Exception):
    """Like openai.APITimeoutError: not a subclass of the built-in TimeoutError."""


with patch.dict(sys.modules, {'openai': types.SimpleNamespace(OpenAI=Mock(), APITimeoutError=FakeAPITimeoutError)}):
    spec = importlib.util.spec_from_file_location('agent', Path(__file__).parents[1] / 'agent.py')
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)


def message(content='', arguments=None, name='run_bash', reasoning=''):
    calls = None if arguments is None else [types.SimpleNamespace(
        id='call-1', function=types.SimpleNamespace(name=name, arguments=arguments))]
    return types.SimpleNamespace(content=content, tool_calls=calls,
                                 model_extra={'reasoning_content': reasoning})


class AgentTests(unittest.TestCase):
    def run_loop(self, responses, gate=(True, '')):
        with patch.object(agent, 'MAX_ITERATIONS', len(responses)), \
             patch.object(agent, 'call_llm_resilient', side_effect=[agent.Reply(m, False) for m in responses]), \
             patch.object(agent, 'execute_bash', return_value=(0, 'ok')) as execute, \
             patch.object(agent, 'check_verification_gate', return_value=gate), \
             contextlib.redirect_stdout(io.StringIO()):
            outcome = agent.run_agent_loop(None, 'fake', 'Investigate')
        return outcome, execute

    def test_prose_fences_and_reasoning_are_not_actions(self):
        outcome, execute = self.run_loop([
            message('I will investigate.'), message('```bash\ntouch bad\n```'),
            message(reasoning='<bash>touch bad</bash>')])
        self.assertEqual(outcome, agent.Outcome.EXHAUSTED)
        execute.assert_not_called()

    def test_invalid_arguments_allow_recovery(self):
        for arguments in ('[]', 'null', '{', '{"command": 3}', '{"command":""}',
                          '{"command":"true","extra":true}'):
            with self.subTest(arguments=arguments):
                outcome, execute = self.run_loop([
                    message(arguments=arguments), message('<done>Reviewed</done>')])
                self.assertEqual(outcome, agent.Outcome.COMPLETED)
                execute.assert_not_called()

    def test_native_command_and_completion(self):
        outcome, execute = self.run_loop([
            message(arguments=json.dumps({'command': 'true'})),
            message(arguments=json.dumps({'summary': 'Reviewed'}), name='finish_task')])
        self.assertEqual(outcome, agent.Outcome.COMPLETED)
        execute.assert_called_once_with('true')

    def test_only_first_tool_call_per_turn_executes(self):
        calls = [types.SimpleNamespace(id=f'call-{i}', function=types.SimpleNamespace(
            name='run_bash', arguments=json.dumps({'command': f'echo {i}'}))) for i in range(50)]
        flood = types.SimpleNamespace(content='', tool_calls=calls, model_extra={})
        outcome, execute = self.run_loop([flood])
        self.assertEqual(outcome, agent.Outcome.EXHAUSTED)
        execute.assert_called_once_with('echo 0')

    def test_oversized_actions_are_bounded_before_entering_history(self):
        messages = []
        huge = json.dumps({'command': 'x' * (agent.MAX_ACTION_CHARS * 4)})
        call = types.SimpleNamespace(id='c', function=types.SimpleNamespace(name='run_bash', arguments=huge))
        with contextlib.redirect_stdout(io.StringIO()):
            options = agent.LoopOptions(execute=Mock(), verify=Mock())
            agent.handle_tool_calls('y' * agent.MAX_ACTION_CHARS * 4, [call], messages, options)
            agent.handle_text_action('z' * agent.MAX_ACTION_CHARS * 4, messages, options)
        self.assertLess(len(json.dumps(messages)), agent.MAX_ACTION_CHARS * 3)
        self.assertIn('Invalid action', messages[1]['content'])

    def test_oversized_unknown_tool_name_is_bounded_in_history(self):
        messages = []
        name = 'n' * (agent.MAX_ACTION_CHARS * 4)
        call = types.SimpleNamespace(id='c', function=types.SimpleNamespace(name=name, arguments='{}'))
        with contextlib.redirect_stdout(io.StringIO()):
            agent.handle_tool_calls('', [call], messages, agent.LoopOptions(execute=Mock(), verify=Mock()))
        self.assertIn('Unknown tool', messages[-1]['content'])
        self.assertLess(len(json.dumps(messages)), 2000)

    def test_reap_strays_spares_self_and_ancestors(self):
        with tempfile.TemporaryDirectory() as proc:
            # PID 1 (init) -> 7 (agent, self) ; 9 and 12 are strays from earlier actions.
            for pid, parent in ((1, 0), (7, 1), (9, 1), (12, 9)):
                Path(proc, str(pid)).mkdir()
                Path(proc, str(pid), 'stat').write_text(f'{pid} (odd name) x) S {parent} 0 0\n')
            Path(proc, 'self').mkdir()
            killed = []

            def kill(pid, signum):
                if pid in killed:
                    raise ProcessLookupError
                killed.append(pid)
            agent.sandbox_shell.reap_strays(proc, kill, self_pid=7)
        self.assertEqual(sorted(killed), [9, 12])

    def test_failed_verification_exhausts(self):
        outcome, _ = self.run_loop([message('<done>Reviewed</done>')], (False, 'Tests failed'))
        self.assertEqual(outcome, agent.Outcome.EXHAUSTED)

    def test_ambiguous_actions_rejected(self):
        _, execute = self.run_loop([message('<bash>true</bash><bash>false</bash>')])
        execute.assert_not_called()

    def test_text_action_whitespace_and_case_are_tolerated(self):
        outcome, execute = self.run_loop([message('<BASH>\n  true \n</BASH>'),
                                          message('<Done> Reviewed </Done>')])
        self.assertEqual(outcome, agent.Outcome.COMPLETED)
        execute.assert_called_once_with('true')

    def test_unterminated_whitespace_action_is_rejected_quickly(self):
        # Degenerate model output must not stall the controller in the parser.
        started = time.monotonic()
        outcome, execute = self.run_loop([message('<bash>' + ' ' * 20000 + 'x'),
                                          message('<done>' + '\n' * 20000 + 'x')])
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(outcome, agent.Outcome.EXHAUSTED)
        execute.assert_not_called()

    def test_api_failure_is_failed_outcome(self):
        outcome, _ = self.run_loop([None])
        self.assertEqual(outcome, agent.Outcome.FAILED)

    def test_single_task_exit_status(self):
        with patch.object(agent, 'OpenAI'), patch.object(agent, 'get_active_model', return_value='fake'), \
             patch.object(agent, 'CONTINUOUS', False), patch.object(sys, 'argv', ['agent.py', 'task']), \
             patch.object(agent, 'IN_SANDBOX', True), \
             patch.object(agent, 'run_agent_loop', return_value=agent.Outcome.EXHAUSTED), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(agent.main(), 2)

    def test_main_refuses_to_run_outside_a_container(self):
        errors = io.StringIO()
        with patch.object(agent, 'IN_SANDBOX', False), patch.object(agent, 'OpenAI') as client, \
             patch.object(agent, 'run_agent_loop') as loop, contextlib.redirect_stderr(errors):
            self.assertEqual(agent.main(), 1)
        client.assert_not_called()
        loop.assert_not_called()
        self.assertIn('SANDBOX_CONTAINER=1', errors.getvalue())

    def test_printable_escapes_terminal_controls_only(self):
        self.assertEqual(agent.printable('a\tb\r\nc é 漢'), 'a\tb\nc é 漢')
        self.assertEqual(agent.printable('\x1b]52;c;eA==\x07\r\x9b\u202e\ud800'),
                         '\\x1b]52;c;eA==\\x07\\x0d\\x9b\\u202e\\ud800')

    def test_command_output_and_summary_print_without_terminal_controls(self):
        printed = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, patch.object(agent.sandbox_shell, 'WORKSPACE', directory), \
             contextlib.redirect_stdout(printed):
            _, output = agent.execute_bash("printf '\\033[2J' # \x1b[8m")
            agent.dispatch('finish_task', {'summary': 'ok\x1b[2J'}, agent.LoopOptions(verify=lambda: (True, '')))
        self.assertIn('\x1b[2J', output)  # the model and the evidence keep the original
        self.assertNotIn('\x1b', printed.getvalue())
        self.assertIn('ok\\x1b[2J', printed.getvalue())

    def test_infrastructure_errors_do_not_trigger_parser_fallback(self):
        client = Mock()
        client.chat.completions.create.side_effect = RuntimeError('connection refused')
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(agent.call_llm_resilient(client, 'fake', []), agent.Reply(None, False))
        self.assertEqual(client.chat.completions.create.call_count, 1)

    def test_parser_failure_uses_text_fallback(self):
        client = Mock()
        reply = message('<done>Reviewed</done>')
        client.chat.completions.create.side_effect = [RuntimeError('peg-native parser'),
            types.SimpleNamespace(choices=[types.SimpleNamespace(message=reply)])]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(agent.call_llm_resilient(client, 'fake', []), agent.Reply(reply, True))
        self.assertNotIn('tools', client.chat.completions.create.call_args.kwargs)

    def test_sdk_timeout_ends_fallback_retries(self):
        client = Mock()
        client.chat.completions.create.side_effect = [RuntimeError('peg-native parser'),
                                                      FakeAPITimeoutError('Request timed out')]
        with patch.object(agent.time, 'sleep') as sleep, \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(agent.call_llm_resilient(client, 'fake', []), agent.Reply(None, True))
        self.assertEqual(client.chat.completions.create.call_count, 2)
        sleep.assert_not_called()

    def test_parser_fallback_stays_in_text_mode_for_later_steps(self):
        client = Mock()
        reply = types.SimpleNamespace(choices=[types.SimpleNamespace(message=message('<bash>true</bash>'))])
        done = types.SimpleNamespace(choices=[types.SimpleNamespace(message=message('<done>Reviewed</done>'))])
        client.chat.completions.create.side_effect = [RuntimeError('peg-native parser'), reply, done]
        with patch.object(agent, 'execute_bash', return_value=(0, 'ok')), \
             patch.object(agent, 'check_verification_gate', return_value=(True, '')), \
             contextlib.redirect_stdout(io.StringIO()):
            outcome = agent.run_agent_loop(client, 'fake', 'Investigate', agent.LoopOptions(steps=3))
        self.assertEqual(outcome, agent.Outcome.COMPLETED)
        calls = client.chat.completions.create.call_args_list
        self.assertEqual(['tools' in call.kwargs for call in calls], [True, False, False])

    def test_output_flood_is_drained_and_bounded(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(agent.sandbox_shell, 'WORKSPACE', directory), \
             contextlib.redirect_stdout(io.StringIO()):
            code, output = agent.execute_bash("python3 -c 'import os; os.write(1, b\"x\" * 2000000)' ")
        self.assertEqual(code, 0)
        self.assertLess(len(output), agent.sandbox_shell.MAX_OUTPUT_CHARS + 100)
        self.assertIn('truncated', output)

    def test_timeout_cleans_up_child(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'survivor'
            child = f'import time; from pathlib import Path; time.sleep(.5); Path({str(marker)!r}).touch()'
            with patch.object(agent.sandbox_shell, 'WORKSPACE', directory), patch.object(agent, 'COMMAND_TIMEOUT', .1), \
                 contextlib.redirect_stdout(io.StringIO()):
                code, _ = agent.execute_bash(f'python3 -c {shlex.quote(child)} & wait')
            time.sleep(.7)
            self.assertEqual(code, 124)
            self.assertFalse(marker.exists())

    def test_model_must_be_configured_explicitly(self):
        with patch.object(agent, 'MODEL_ENV', ''), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                agent.get_active_model()
        self.assertEqual(raised.exception.code, 1)
        with patch.object(agent, 'MODEL_ENV', 'chosen/model'):
            self.assertEqual(agent.get_active_model(), 'chosen/model')

    def test_history_is_trimmed_to_token_budget_keeping_tool_exchanges_whole(self):
        call = {'id': 'c', 'function': {'name': 'run_bash', 'arguments': '{"command":"ls"}'}}
        history = [{'role': 'system', 'content': 's'}, {'role': 'user', 'content': 'task'}]
        for index in range(10):
            history += [{'role': 'assistant', 'content': '', 'tool_calls': [call]},
                        {'role': 'tool', 'tool_call_id': 'c', 'content': f'{index}' + 'x' * 3000}]
        with patch.object(agent, 'MAX_HISTORY_MESSAGES', 100), patch.object(agent, 'MAX_CONTEXT_TOKENS', 3000):
            trimmed = agent.split_history(history)[0]
        self.assertEqual(trimmed[:2], history[:2])
        self.assertLess(len(trimmed), len(history))
        self.assertEqual(trimmed[-1], history[-1])
        self.assertNotEqual(trimmed[2]['role'], 'tool')
        self.assertEqual(trimmed[-2]['role'], 'assistant')
        self.assertLessEqual(sum(map(agent.estimate_tokens, trimmed)), 3000 + agent.estimate_tokens(history[-1]))

    def test_newest_message_survives_even_if_oversized(self):
        history = [{'role': 'system', 'content': 's'}, {'role': 'user', 'content': 't'},
                   {'role': 'user', 'content': 'y' * 100000}]
        with patch.object(agent, 'MAX_CONTEXT_TOKENS', 100):
            self.assertEqual(agent.split_history(history)[0], history)

    def test_oversized_latest_tool_exchange_is_kept_whole(self):
        call = {'id': 'c', 'function': {'name': 'run_bash', 'arguments': '{"command":"cat big"}'}}
        history = [{'role': 'system', 'content': 's'}, {'role': 'user', 'content': 't'},
                   {'role': 'assistant', 'content': '', 'tool_calls': [call]},
                   {'role': 'tool', 'tool_call_id': 'c', 'content': 'z' * 8000}]
        with patch.object(agent, 'MAX_CONTEXT_TOKENS', 2000):
            self.assertEqual(agent.split_history(history)[0], history)

    def test_zero_limits_disable_trimming(self):
        history = [{'role': 'user', 'content': 'x' * 100} for _ in range(50)]
        with patch.object(agent, 'MAX_HISTORY_MESSAGES', 0), patch.object(agent, 'MAX_CONTEXT_TOKENS', 0):
            self.assertEqual(agent.split_history(history)[0], history)

    def exchange(self, index, command, output, call_id=None):
        call_id = call_id or f'c{index}'
        call = {'id': call_id, 'function': {'name': 'run_bash', 'arguments': json.dumps({'command': command})}}
        return [{'role': 'assistant', 'content': 'thinking', 'tool_calls': [call]},
                {'role': 'tool', 'tool_call_id': call_id, 'content': output}]

    def test_digest_records_command_status_and_output_excerpts(self):
        dropped = self.exchange(1, 'make test', 'Exit code: 2\nfoo.c:3: error: boom\nmiddle\nmake: *** [all] Error 2')
        dropped += [{'role': 'assistant', 'content': '<bash>ls</bash>'},
                    {'role': 'user', 'content': 'Exit code: 0\na.txt'}]
        dropped += self.exchange(2, 'x' * 500, 'Exit code: 0\n(no output)')
        lines = agent.digest_messages(dropped)
        self.assertEqual(lines[0], '$ make test => Exit code: 2; foo.c:3: error: boom; ... make: *** [all] Error 2')
        self.assertEqual(lines[1], '$ ls => Exit code: 0; a.txt')
        self.assertLess(len(lines[2]), 300)
        self.assertNotIn('thinking', ''.join(lines))

    def test_digest_ignores_invalid_actions_and_unmatched_results(self):
        bad = {'id': 'b', 'function': {'name': 'rm_rf', 'arguments': '{}'}}
        dropped = [{'role': 'tool', 'tool_call_id': 'orphan', 'content': 'stray'},
                   {'role': 'assistant', 'content': '', 'tool_calls': [bad]},
                   {'role': 'tool', 'tool_call_id': 'other', 'content': 'unmatched'},
                   {'role': 'tool', 'tool_call_id': 'b', 'content': 'Invalid action: Unknown tool: rm_rf'},
                   {'role': 'assistant', 'content': 'just prose'}, {'role': 'user', 'content': 'Use one explicit'}]
        self.assertEqual(agent.digest_messages(dropped), ['invalid rm_rf call => Invalid action: Unknown tool: rm_rf'])

    def test_notes_are_bounded_and_report_omissions(self):
        notes = agent.HistoryNotes()
        with patch.object(agent, 'MAX_SUMMARY_CHARS', 450), patch.object(agent, 'MAX_NOTES', 5):
            notes.add([f'$ cmd{i} => Exit code: 0' for i in range(8)])
            text = notes.render()
        self.assertLessEqual(len(text), 450)  # header and omission note count against the cap
        self.assertIn('[3 older actions omitted]', text)
        self.assertIn('cmd7', text)
        self.assertNotIn('cmd0', text)
        with patch.object(agent, 'MAX_SUMMARY_CHARS', 0):
            self.assertEqual(notes.render(), '')
        with patch.object(agent, 'MAX_SUMMARY_CHARS', 100):  # too small to hold even the header
            self.assertEqual(notes.render(), '')

    def test_text_action_split_across_trims_is_still_recorded(self):
        notes = agent.HistoryNotes()
        notes.add_dropped([{'role': 'assistant', 'content': '<bash>make</bash>'}])
        self.assertEqual(notes.lines, [])
        notes.add_dropped([{'role': 'user', 'content': 'Exit code: 1\nerror: boom'}])
        self.assertEqual(notes.lines, ['$ make => Exit code: 1; error: boom'])

    def test_full_record_fits_reserved_budget(self):
        notes = agent.HistoryNotes()
        notes.add([f'$ {"c" * 150} {i} => Exit code: 0; ' + 'o' * 60 for i in range(100)])
        with patch.object(agent, 'MAX_SUMMARY_CHARS', 1000):
            record = notes.render()
            view = agent.with_notes([{'role': 'system', 'content': ''}, {'role': 'user', 'content': ''}], notes)
        self.assertLessEqual(len(record), 1000)
        self.assertLessEqual(len(view[1]['content']), 1000 + 2)

    def test_prompt_view_keeps_original_task_and_adds_record(self):
        notes = agent.HistoryNotes()
        history = [{'role': 'system', 'content': 's'}, {'role': 'user', 'content': 'task'}]
        self.assertIs(agent.with_notes(history, notes), history)
        notes.add(['$ ls => Exit code: 0'])
        view = agent.with_notes(history, notes)
        self.assertTrue(view[1]['content'].startswith('task\n\n'))
        self.assertIn('$ ls => Exit code: 0', view[1]['content'])
        self.assertEqual(history[1]['content'], 'task')

    def test_loop_condenses_trimmed_steps_into_later_prompts(self):
        seen = []

        def infer(client, model, messages):
            seen.append(messages)
            index = len(seen)
            action = message('', json.dumps({'command': f'cmd{index}'}))
            action.tool_calls[0].id = f'c{index}'
            return agent.Reply(action, False)

        with patch.object(agent, 'MAX_HISTORY_MESSAGES', 4), patch.object(agent, 'MAX_CONTEXT_TOKENS', 0), \
             contextlib.redirect_stdout(io.StringIO()):
            options = agent.LoopOptions(execute=lambda command: (0, f'Exit code: 0\n{command} result'),
                                        verify=lambda: (False, ''), infer=infer, steps=6)
            outcome = agent.run_agent_loop(None, 'fake', 'Investigate', options)
        self.assertEqual(outcome, agent.Outcome.EXHAUSTED)
        self.assertNotIn('Condensed record', seen[1][1]['content'])
        last = seen[-1]
        self.assertIn('$ cmd1 => Exit code: 0; cmd1 result', last[1]['content'])
        self.assertIn('$ cmd2 => ', last[1]['content'])
        self.assertNotIn('cmd5', last[1]['content'])  # still inside the window
        self.assertLessEqual(len(last) - 2, 4)
        # Condensed text never accumulates in the stored transcript or repeats.
        self.assertEqual(last[1]['content'].count('$ cmd1 =>'), 1)

    def test_summary_reserve_shrinks_window_budget(self):
        history = [{'role': 'system', 'content': 's'}, {'role': 'user', 'content': 't'}]
        for index in range(6):
            history += self.exchange(index, 'ls', 'Exit code: 0\n' + 'x' * 600)
        with patch.object(agent, 'MAX_HISTORY_MESSAGES', 100), patch.object(agent, 'MAX_CONTEXT_TOKENS', 1500):
            plain = agent.split_history(history)[0]
            reserved = agent.split_history(history, 600)[0]
        self.assertLess(len(reserved), len(plain))


if __name__ == '__main__':
    unittest.main()
