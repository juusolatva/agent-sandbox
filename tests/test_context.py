"""Context accounting (context_budget.py and the agent loop): server-calibrated token budget,
overflow recovery, and model notes."""
import contextlib
import io
import json
import math
import re
import types
import unittest
from unittest.mock import Mock, patch

import context_budget
from tests.test_agent import agent, message

# Error bodies as the servers return them (llama.cpp's, relayed by Ollama and LM Studio).
LLAMA = json.dumps({'error': {'code': 400, 'message': 'request (13898 tokens) exceeds the available context '
                              'size (8192 tokens), try increasing it', 'type': 'exceed_context_size_error',
                              'n_prompt_tokens': 13898, 'n_ctx': 8192}})
OLLAMA = json.dumps({'error': {'message': LLAMA, 'type': 'invalid_request_error', 'param': None}})
LM_STUDIO = json.dumps({'error': 'Engine protocol predict request returned 400: ' + LLAMA.replace('8192', '32768')})
VLLM = "This model's maximum context length is 4096 tokens. However, your request has 5000 input tokens."


class ServerError(RuntimeError):
    """An SDK-style error that keeps the server's response body."""

    def __init__(self, body):
        super().__init__('Error code: 400')
        self.response = types.SimpleNamespace(text=body)


def response(reply, prompt_tokens=None):
    return types.SimpleNamespace(choices=[types.SimpleNamespace(message=reply)],
                                 usage=types.SimpleNamespace(prompt_tokens=prompt_tokens))


def command(index, text=None):
    action = message('', json.dumps({'command': text or f'cmd{index}'}))
    action.tool_calls[0].id = f'c{index}'
    return action


class OverflowParsingTests(unittest.TestCase):
    def test_server_overflow_reports_are_parsed(self):
        cases = {LLAMA: (13898, 8192), OLLAMA: (13898, 8192), LM_STUDIO: (13898, 32768), VLLM: (5000, 4096),
                 'context length exceeded': (None, None)}
        for detail, counts in cases.items():
            with self.subTest(detail=detail[:40]):
                overflow = context_budget.context_overflow(detail)
                prompt, context = counts
                self.assertEqual(overflow.prompt_tokens, prompt)
                self.assertEqual(overflow.context_tokens, context)
                self.assertFalse(overflow.truncated)

    def test_other_errors_are_not_overflows(self):
        for detail in ('connection refused', 'peg-native parser error', 'n_ctx: 5', ''):
            self.assertIsNone(context_budget.context_overflow(detail))

    def test_only_a_bounded_prefix_is_scanned(self):
        overflow = context_budget.context_overflow('context size ' + 'x' * context_budget.OVERFLOW_TEXT + ' n_ctx: 5')
        self.assertIsNone(overflow.context_tokens)
        self.assertLessEqual(len(str(overflow)), 300)

    def test_reported_prompt_tokens_must_be_positive_integers(self):
        for value, expected in ((42, 42), (0, None), (-1, None), (True, None), ('42', None), (1.5, None)):
            with self.subTest(value=value):
                self.assertEqual(agent.prompt_tokens(response(None, value)), expected)
        self.assertIsNone(agent.prompt_tokens(types.SimpleNamespace()))
        self.assertIsNone(agent.prompt_tokens(Mock()))

    def test_native_request_overflow_raises_without_text_fallback(self):
        client = Mock()
        client.chat.completions.create.side_effect = ServerError(OLLAMA)
        with self.assertRaises(agent.ContextOverflow) as caught:
            agent.call_llm_resilient(client, 'fake', [])
        self.assertEqual(caught.exception.context_tokens, 8192)
        self.assertEqual(client.chat.completions.create.call_count, 1)

    def test_text_request_overflow_ends_retries_at_once(self):
        client = Mock()
        client.chat.completions.create.side_effect = ServerError(VLLM)
        with patch.object(agent.time, 'sleep') as sleep, self.assertRaises(agent.ContextOverflow):
            agent.call_llm_text(client, 'fake', [{'role': 'user', 'content': 'x'}])
        self.assertEqual(client.chat.completions.create.call_count, 1)
        sleep.assert_not_called()

    def test_replies_carry_reported_prompt_tokens(self):
        client = Mock()
        reply = message('<done>x</done>')
        client.chat.completions.create.return_value = response(reply, 345)
        self.assertEqual(agent.call_llm_resilient(client, 'fake', []), agent.Reply(reply, False, 345))
        self.assertEqual(agent.call_llm_text(client, 'fake', []), agent.Reply(reply, True, 345))


def text(size, role='tool'):
    return {'role': role, 'content': 'x' * size}


HEAD = [{'role': 'system', 'content': 's' * 900}, {'role': 'user', 'content': 't' * 300}]  # 404 estimate units


class BudgetTests(unittest.TestCase):
    def measured_budget(self):
        """A budget that has measured the head (400 tokens) and two messages (200 and 400 tokens)."""
        budget = context_budget.ContextBudget(10000)
        self.assertIsNone(budget.observe(HEAD, 0, 400))
        self.first, self.second = text(300), text(600)  # 104 and 204 estimate units
        self.assertIsNone(budget.observe(HEAD + [self.first, self.second], 0, 400 + 600))
        return budget

    def test_replies_are_split_into_exact_message_counts(self):
        budget = self.measured_budget()
        self.assertEqual((budget.tokens(self.first), budget.tokens(self.second)), (203, 398))
        self.assertEqual(budget.expect(HEAD + [self.first, self.second], 0), 1000 + 1)  # rounding up per message
        self.assertEqual(budget.expect(HEAD + [self.second], 0), 400 + 398)  # dropped content leaves exactly

    def test_new_content_uses_the_largest_recent_ratio(self):
        budget = self.measured_budget()
        self.assertAlmostEqual(budget.scale, 600 / 308)
        self.assertEqual(budget.tokens(text(3000)), math.ceil(1004 * 600 / 308))
        for _ in range(context_budget.SCALE_HISTORY):
            budget.calibrate(0.5)
        self.assertEqual(budget.scale, 0.5)

    def test_head_changes_are_estimated_from_its_last_measurement(self):
        budget = self.measured_budget()
        grown = [HEAD[0], dict(HEAD[1], content='t' * 600)]  # notes appended: 100 more units
        self.assertEqual(budget.head_tokens(context_budget.head_estimate(grown, 0)), math.ceil(400 + 100 * budget.scale))
        self.assertEqual(budget.head_tokens(context_budget.head_estimate(HEAD, 0)), 400)

    def test_implausible_ratios_are_clamped(self):
        budget = context_budget.ContextBudget(10000)
        budget.calibrate(1000)
        self.assertEqual(budget.scale, context_budget.MAX_SCALE)
        budget = context_budget.ContextBudget(10000)
        budget.calibrate(0.001)
        self.assertEqual(budget.scale, context_budget.MIN_SCALE)

    def test_missing_counts_leave_the_budget_unchanged(self):
        budget = context_budget.ContextBudget(10000)
        self.assertIsNone(budget.observe(HEAD + [text(300)], 0, None))
        self.assertEqual((budget.scale, budget.head, budget.measured), (1.0, None, {}))

    def test_dense_content_leaving_the_window_is_not_mistaken_for_truncation(self):
        # The evaluation run that motivated the ledger: a CSV dump (about 1 character per token)
        # left the window, and the remaining prose was still estimated at the CSV's ratio.
        budget = self.measured_budget()
        csv = text(9000)
        self.assertIsNone(budget.observe(HEAD + [self.first, self.second, csv], 0, 1000 + 8000))
        self.assertGreater(budget.scale, 2.5)
        prose = text(3000)
        self.assertIsNone(budget.observe(HEAD + [self.second, prose], 0, 400 + 398 + 750))

    def test_silent_truncation_is_reported_and_lowers_the_limit(self):
        budget = self.measured_budget()
        big = text(6000)
        self.assertIsNone(budget.observe(HEAD + [self.first, self.second, big], 0, 1000 + 4000))
        prompt = HEAD + [self.first, self.second, big, text(6000)]
        overflow = budget.observe(prompt, 0, 2500)  # less than the 5000 measured tokens it must hold
        self.assertTrue(overflow.truncated)
        self.assertIn('at least 5', str(overflow))
        self.assertEqual(budget.overflowed(overflow, prompt, 0), 2500)
        self.assertIsNone(budget.observe(HEAD + [self.second], 0, 798))  # the retry fits

    def test_shrinking_notes_are_not_mistaken_for_truncation(self):
        budget = context_budget.ContextBudget(10000)
        notes = [HEAD[0], dict(HEAD[1], content='n' * 6000)]  # 2304 estimate units of head
        self.assertIsNone(budget.observe(notes, 0, 2100))
        self.assertIsNone(budget.observe(HEAD + [text(3000)], 0, 400 + 800))  # the notes were replaced

    def test_implausible_counts_cannot_zero_or_explode_message_sizes(self):
        budget = context_budget.ContextBudget(12000)
        history = HEAD + [text(3000, 'user') for _ in range(60)]
        self.assertTrue(budget.observe(history, 0, 1).truncated)  # far below any plausible size
        self.assertTrue(budget.window(history, 0, 100)[1])  # the token limit still applies
        self.assertEqual(budget.share_ratio(100, 1, False), context_budget.MIN_SCALE)
        self.assertEqual(budget.share_ratio(1, 10 ** 9, False), context_budget.MAX_SCALE)
        self.assertIsNone(context_budget.prompt_tokens(response(None, 10 ** 400)))
        self.assertIsNone(context_budget.prompt_tokens(response(None, context_budget.MAX_REPORTED_TOKENS)))

    def test_repeated_low_counts_keep_refusing_replies(self):
        # A second truncation after the retry is refused too: the reply answers an incomplete prompt,
        # or the server counts only part of it (such as uncached tokens). Either way, fail closed.
        budget = self.measured_budget()
        prompt = HEAD + [self.first, self.second, text(6000)]
        measured, scale = dict(budget.measured), budget.scale
        for reported in (300, 250, 10):
            overflow = budget.observe(prompt, 0, reported)
            self.assertTrue(overflow.truncated)
            self.assertIn('uncached', str(overflow))
        self.assertEqual((budget.measured, budget.scale), (measured, scale))  # refused counts measure nothing

    def test_small_prompts_get_no_truncation_verdict(self):
        budget = context_budget.ContextBudget(10000)
        self.assertIsNone(budget.observe(HEAD + [text(3000)], 0, 100))  # floor below 1024 tokens

    def test_head_growth_shares_the_reports_ratio(self):
        # The evaluation runs that motivated this: condensed-record lines added to the head were
        # priced at a CSV dump's ratio, the head drifted upward, and the floor overstated.
        budget = self.measured_budget()
        budget.calibrate(2.6)
        grown = [HEAD[0], dict(HEAD[1], content='t' * 600)]  # 100 more units of record text
        reply = text(300)
        self.assertIsNone(budget.observe(grown + [self.second, reply], 0, 400 + 398 + 100 + 100))
        self.assertAlmostEqual(budget.head[1], 500, delta=5)  # not 400 + 100 * 2.6
        self.assertAlmostEqual(budget.tokens(reply), 100, delta=5)

    def test_reported_context_sets_the_limit_with_reply_room(self):
        budget = self.measured_budget()
        refused = HEAD + [self.first, self.second, text(9000)]
        limit = budget.overflowed(context_budget.ContextOverflow('x', 13898, 8192), refused, 0)
        self.assertEqual(limit, 8192 - 8192 // 4)  # a quarter: less than the 4096-token reply cap
        self.assertAlmostEqual(budget.tokens(refused[-1]), 13898 - 1000, delta=1)  # the refusal measured it
        large = context_budget.ContextBudget(0)
        self.assertEqual(large.overflowed(context_budget.ContextOverflow('x', 40000, 32768), refused, 0),
                         32768 - context_budget.RESPONSE_RESERVE_TOKENS)
        self.assertEqual(budget.overflowed(context_budget.ContextOverflow('x', None, 2048), refused, 0), 2048 - 512)
        self.assertEqual(budget.overflowed(context_budget.ContextOverflow('x', None, 65536), refused, 0), 1536)

    def test_a_server_context_caps_the_limit_but_never_raises_it(self):
        budget = context_budget.ContextBudget(12000)
        self.assertTrue(budget.cap(8192))
        self.assertEqual(budget.limit, 8192 - 2048)
        self.assertFalse(budget.cap(262144))  # larger than the configured budget: no change
        self.assertEqual(budget.limit, 6144)
        unlimited = context_budget.ContextBudget(0)
        self.assertTrue(unlimited.cap(32768))
        self.assertEqual(unlimited.limit, 32768 - context_budget.RESPONSE_RESERVE_TOKENS)

    def test_shorten_keeps_both_ends_and_a_floor(self):
        text = 'HEAD-' + 'm' * 5000 + '-TAIL'
        short = context_budget.shorten(text, 0.25)
        self.assertTrue(short.startswith('HEAD-') and short.endswith('-TAIL'))
        self.assertLessEqual(len(short), len(text) // 4)
        removed = int(re.search(r'\[\.\.\. (\d+) characters removed', short).group(1))
        marker = context_budget.SHORTENED_MARKER.format(removed)
        self.assertEqual(len(short) - len(marker) + removed, len(text))  # the count is exact
        for share in (0.09, 0.1, 0.5, 0.99):  # whatever is kept is at least MIN_RESULT_CHARS of the text
            kept = context_budget.shorten(text, share)
            if kept is not None:
                body = kept.replace(context_budget.SHORTENED_MARKER.format(
                    int(re.search(r'(\d+) characters removed', kept).group(1))), '')
                self.assertGreaterEqual(len(body), context_budget.MIN_RESULT_CHARS, share)
                self.assertTrue(text.startswith(body[:len(body) // 2]) and text.endswith(body[len(body) // 2:]))
        self.assertIsNone(context_budget.shorten(text, 0.05))  # fewer than MIN_RESULT_CHARS would remain
        self.assertIsNone(context_budget.shorten('', 1.0))
        self.assertIsNone(context_budget.shorten(text, -1.0))

    def test_overflow_without_counts_shrinks_below_the_refused_prompt(self):
        budget = context_budget.ContextBudget(0)  # no configured limit: the first overflow sets one
        prompt = HEAD + [text(12000)]
        expected = budget.expect(prompt, 0)
        self.assertEqual(budget.overflowed(context_budget.ContextOverflow('context length'), prompt, 0),
                         expected * 3 // 4)

    def test_scaled_budget_keeps_fewer_messages(self):
        history = [{'role': 'system', 'content': 's'}, {'role': 'user', 'content': 't'}]
        for index in range(8):
            history += [{'role': 'assistant', 'content': f'<bash>ls {index}</bash>'},
                        {'role': 'user', 'content': 'x' * 600}]
        with patch.object(agent, 'MAX_HISTORY_MESSAGES', 100):
            plain = agent.split_history(history, 0, agent.ContextBudget(2000))[0]
            dense = agent.ContextBudget(2000)
            dense.calibrate(2.0)
            scaled = agent.split_history(history, 0, dense)[0]
        self.assertLess(len(scaled), len(plain))
        self.assertLessEqual(sum(map(dense.tokens, scaled)), 2000)

    def test_tool_schemas_count_against_native_prompts(self):
        options = agent.LoopOptions(execute=Mock(), verify=Mock(), infer=Mock()).resolved()
        state = agent.Conversation('task', options)
        native = state.budget.expect(state.prompt(), state.schemas())
        state.native = False
        self.assertEqual(native - state.budget.expect(state.prompt(), state.schemas()),
                         agent.schema_tokens(agent.TOOLS))
        self.assertGreater(agent.schema_tokens(agent.TOOLS), 100)


class OverflowLoopTests(unittest.TestCase):
    def run_loop(self, infer, steps=6, output='x' * 3000):
        events, self.executed = [], []

        def execute(command_text):
            self.executed.append(command_text)
            return 0, f'Exit code: 0\n{command_text}\n{output}'
        options = agent.LoopOptions(execute=execute, verify=lambda: (False, ''), infer=infer, steps=steps,
                                    record=events.append)
        with patch.object(agent, 'MAX_HISTORY_MESSAGES', 100), patch.object(agent, 'MAX_CONTEXT_TOKENS', 0), \
             contextlib.redirect_stdout(io.StringIO()):
            try:
                outcome = agent.run_agent_loop(None, 'fake', 'Investigate', options)
            except agent.ContextOverflow as exc:
                outcome = exc
        return outcome, events

    def run_loop_limited(self, infer, steps, output):
        """run_loop with MAX_CONTEXT_TOKENS as patched by the caller (run_loop disables it)."""
        events, self.executed = [], []
        options = agent.LoopOptions(execute=lambda c: (0, f'Exit code: 0\n{output}'), verify=lambda: (False, ''),
                                    infer=infer, steps=steps, record=events.append)
        with patch.object(agent, 'MAX_HISTORY_MESSAGES', 100), contextlib.redirect_stdout(io.StringIO()):
            return agent.run_agent_loop(None, 'fake', 'Investigate', options), events

    def test_refused_prompt_is_trimmed_and_retried(self):
        prompts = []

        def infer(client, model, messages):
            prompts.append(messages)
            if len(prompts) == 4:
                raise agent.ContextOverflow('refused', 5000, 2400)
            return agent.Reply(command(len(prompts)), False)

        outcome, events = self.run_loop(infer, steps=5)
        self.assertEqual(outcome, agent.Outcome.EXHAUSTED)
        self.assertLess(len(prompts[4]), len(prompts[3]))  # the retry dropped the oldest exchanges
        self.assertIn('$ cmd1 => Exit code: 0', prompts[4][1]['content'])
        kinds = [event['kind'] for event in events]
        self.assertEqual(kinds.count('context_overflow'), 1)
        overflow = next(event for event in events if event['kind'] == 'context_overflow')
        self.assertEqual((overflow['reported_prompt_tokens'], overflow['context_tokens'], overflow['limit']),
                         (5000, 2400, 2400 - 600))
        self.assertEqual(kinds[-1], 'history')
        self.assertIn('$ cmd1 => Exit code: 0; cmd1', events[-1]['condensed'][0])
        self.assertEqual(events[-1]['context_limit'], 1800)

    def test_truncated_reply_is_discarded_and_retried(self):
        prompts = []

        def infer(client, model, messages):
            prompts.append(messages)
            estimate = sum(map(agent.estimate_tokens, messages))
            if len(prompts) == 4:  # Ollama kept part of the prompt and still answered
                return agent.Reply(command(99, 'should-not-run'), False, 1100)
            return agent.Reply(command(len(prompts)), False, estimate + 300)

        outcome, events = self.run_loop(infer, steps=4)
        self.assertEqual(outcome, agent.Outcome.EXHAUSTED)
        overflow = next(event for event in events if event['kind'] == 'context_overflow')
        self.assertTrue(overflow['truncated'])
        self.assertEqual(overflow['limit'], 1100)
        self.assertNotIn('should-not-run', json.dumps(prompts[-1]))
        self.assertLess(len(prompts[4]), len(prompts[3]))
        self.assertEqual(self.executed, ['cmd1', 'cmd2', 'cmd3', 'cmd5'])

    def test_repeated_truncation_stops_without_running_the_replies(self):
        prompts = []

        def infer(client, model, messages):
            prompts.append(messages)
            if len(prompts) <= 3:
                return agent.Reply(command(len(prompts)), False, sum(map(agent.estimate_tokens, messages)) + 300)
            return agent.Reply(command(99, 'should-not-run'), False, 900)  # every retry truncated too

        # Outputs large enough that even the newest exchange alone gets a truncation verdict, and
        # not shortened (the server here truncates whatever it gets).
        with patch.object(context_budget, 'MIN_RESULT_CHARS', 10 ** 6):
            outcome, events = self.run_loop(infer, steps=6, output='x' * 15000)
        self.assertIsInstance(outcome, agent.ContextOverflow)
        self.assertTrue(outcome.truncated)
        self.assertEqual(self.executed, ['cmd1', 'cmd2', 'cmd3'])
        overflows = [event for event in events if event['kind'] == 'context_overflow']
        self.assertTrue(overflows and all(event['reply_discarded'] for event in overflows))
        self.assertLessEqual(len(overflows), agent.OVERFLOW_RETRIES + 1)

    def test_server_context_length_lowers_the_limit_before_sending(self):
        prompts, contexts = [], iter([None, 2048])  # Ollama reports it once the model is loaded

        def infer(client, model, messages):
            prompts.append(list(messages))  # the loop extends its list afterwards
            return agent.Reply(command(len(prompts)), False)

        events = []
        options = agent.LoopOptions(execute=lambda c: (0, 'Exit code: 0\n' + 'y' * 3000), verify=lambda: (False, ''),
                                    infer=infer, steps=4, record=events.append, context=lambda: next(contexts, 2048))
        with patch.object(agent, 'MAX_HISTORY_MESSAGES', 100), contextlib.redirect_stdout(io.StringIO()):
            agent.run_agent_loop(None, 'fake', 'Investigate', options)
        learned = [event for event in events if event['kind'] == 'context_length']
        self.assertEqual([(e['step'], e['context_tokens'], e['limit']) for e in learned], [(2, 2048, 1536)])
        self.assertLess(len(prompts[-1]), 2 + 2 * 3)  # older exchanges left the window to fit
        self.assertEqual(events[-1]['context_limit'], 1536)

    def test_an_oversized_newest_result_is_shortened_to_fit(self):
        prompts = []

        def infer(client, model, messages):
            prompts.append(list(messages))  # the loop extends its list afterwards
            return agent.Reply(command(len(prompts)), False)

        output = 'START ' + 'z' * 20000 + ' END'
        with patch.object(agent, 'MAX_CONTEXT_TOKENS', 3000):
            outcome, events = self.run_loop_limited(infer, steps=2, output=output)
        self.assertEqual(outcome, agent.Outcome.EXHAUSTED)
        result = prompts[1][-1]['content']
        self.assertTrue(result.startswith('Exit code: 0') and result.endswith(' END'))
        self.assertIn("characters removed to fit the model's context window", result)
        shortened = next(event for event in events if event['kind'] == 'result_shortened')
        self.assertEqual((shortened['step'], shortened['kept_chars']), (2, len(result)))
        self.assertLessEqual(next(e for e in events if e['kind'] == 'context' and e['step'] == 2)
                             ['estimated_prompt_tokens'], 3000)

    def test_the_task_message_is_never_shortened(self):
        options = agent.LoopOptions(execute=Mock(), verify=Mock(), infer=Mock()).resolved()
        with patch.object(agent, 'MAX_CONTEXT_TOKENS', 500):
            state = agent.Conversation('T' * 30000, options)
        self.assertGreater(state.budget.excess(state.prompt(), state.schemas()), 0)
        self.assertIsNone(state.shortened_result())
        state.fit(1)
        self.assertEqual(state.messages[1]['content'], 'T' * 30000)

    def test_a_refused_newest_result_is_shortened_instead_of_stopping(self):
        prompts = []

        def infer(client, model, messages):
            prompts.append(list(messages))  # the loop extends its list afterwards
            if len(prompts) == 2:
                raise agent.ContextOverflow('refused', 9000, 4096)
            return agent.Reply(command(len(prompts)), False)

        outcome, events = self.run_loop(infer, steps=2, output='START ' + 'w' * 20000 + ' END')
        self.assertEqual(outcome, agent.Outcome.EXHAUSTED)
        self.assertEqual([e['kind'] for e in events if e['kind'] in ('context_overflow', 'result_shortened')],
                         ['context_overflow', 'result_shortened'])
        retried = prompts[2][-1]['content']
        self.assertTrue(retried.startswith('Exit code: 0\ncmd1\nSTART') and retried.endswith(' END'))
        self.assertGreaterEqual(len(retried), context_budget.MIN_RESULT_CHARS)
        self.assertLess(len(retried), 20000)

    def test_a_result_cut_twice_counts_every_removed_character(self):
        prompts, original = [], 'Exit code: 0\nSTART ' + 'v' * 20000 + ' END'

        def infer(client, model, messages):
            prompts.append(list(messages))
            if len(prompts) in (2, 3):  # refused twice: the second cut is deeper
                raise agent.ContextOverflow('refused', 9000, 4096 if len(prompts) == 2 else 2600)
            return agent.Reply(command(len(prompts)), False)

        options = agent.LoopOptions(execute=lambda c: (0, original), verify=lambda: (False, ''), infer=infer,
                                    steps=2, record=(events := []).append)
        with patch.object(agent, 'MAX_HISTORY_MESSAGES', 100), patch.object(agent, 'MAX_CONTEXT_TOKENS', 0), \
             contextlib.redirect_stdout(io.StringIO()):
            agent.run_agent_loop(None, 'fake', 'Investigate', options)
        cuts = [event for event in events if event['kind'] == 'result_shortened']
        self.assertEqual([event['chars'] for event in cuts], [len(original)] * len(cuts))
        self.assertGreaterEqual(len(cuts), 2)
        final = prompts[-1][-1]['content']
        self.assertEqual(final.count('characters removed'), 1)  # one marker, not a cut of a cut
        removed = int(re.search(r'(\d+) characters removed', final).group(1))
        marker = context_budget.SHORTENED_MARKER.format(removed)
        self.assertEqual(len(final) - len(marker) + removed, len(original))

    def test_overflow_that_cannot_be_trimmed_stops_the_loop(self):
        def infer(client, model, messages):
            raise agent.ContextOverflow('refused', 900, 512)

        outcome, events = self.run_loop(infer)
        self.assertIsInstance(outcome, agent.ContextOverflow)
        self.assertIn('larger context length', str(outcome))
        self.assertEqual([event['kind'] for event in events], ['context_overflow', 'history'])
        self.assertFalse(events[0]['reply_discarded'])  # a refusal carries no reply

    def test_repeated_overflows_are_bounded(self):
        calls = []

        def infer(client, model, messages):
            calls.append(messages)
            if len(calls) <= 2:
                return agent.Reply(command(len(calls)), False)
            raise agent.ContextOverflow('context length')  # no counts: shrink by a quarter each time

        with patch.object(agent, 'OVERFLOW_RETRIES', 1):
            outcome, _ = self.run_loop(infer, output='x' * 30000)
        self.assertIsInstance(outcome, agent.ContextOverflow)
        self.assertEqual(len(calls), 2 + 2)

    def test_a_fallback_reply_is_measured_without_tool_schemas(self):
        observed = []
        replies = iter([agent.Reply(command(1), True, 500), agent.Reply(command(2), True, 900)])

        def infer(client, model, messages):
            return next(replies)

        original = context_budget.ContextBudget.observe

        def spy(budget, prompt, schemas, reported):
            observed.append(schemas)
            return original(budget, prompt, schemas, reported)

        with patch.object(context_budget.ContextBudget, 'observe', spy):
            _, events = self.run_loop(infer, steps=2, output='ok')
        self.assertEqual(observed, [0, 0])
        self.assertEqual([event['tools'] for event in events if event['kind'] == 'context'], [False, False])

    def test_parser_fallback_latches_text_mode_even_when_it_overflows(self):
        # The native request fails in the tool parser and the tool-free retry overflows; the next
        # attempt must go straight to text mode instead of repeating the native request.
        native, text_only = Mock(side_effect=RuntimeError('peg-native parser error')), Mock()
        text_only.side_effect = [agent.ContextOverflow('context length'), response(command(1), 50)]
        client = Mock()
        client.chat.completions.create = lambda **kwargs: (text_only if 'tools' not in kwargs else native)(**kwargs)
        infer = agent.resilient_inference()
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(agent.ContextOverflow):
                infer(client, 'fake', [{'role': 'user', 'content': 'task'}])
            reply = infer(client, 'fake', [{'role': 'user', 'content': 'task'}])
        self.assertTrue(reply.fallback)
        self.assertEqual((native.call_count, text_only.call_count), (1, 2))

    def test_context_events_record_estimates_and_reported_counts(self):
        def infer(client, model, messages):
            return agent.Reply(command(1), False, 777)

        _, events = self.run_loop(infer, steps=2, output='ok')
        context = [event for event in events if event['kind'] == 'context']
        self.assertEqual([event['prompt_tokens'] for event in context], [777, 777])
        self.assertTrue(all(event['estimated_prompt_tokens'] > 0 and event['tools'] for event in context))

    def test_logged_estimate_precedes_calibration_by_the_same_reply(self):
        def infer(client, model, messages):
            return agent.Reply(command(1), False, 3 * sum(map(agent.estimate_tokens, messages)))

        _, events = self.run_loop(infer, steps=1, output='ok')
        context = next(event for event in events if event['kind'] == 'context')
        self.assertLess(context['estimated_prompt_tokens'], context['prompt_tokens'])

    def test_in_container_loop_reports_overflow_as_failure(self):
        with patch.object(agent, 'run_agent_loop', side_effect=agent.ContextOverflow('too long')), \
             contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(agent.run_recovered(None, 'fake', 'task'), agent.Outcome.FAILED)
        self.assertIn('too long', stderr.getvalue())
        self.assertNotIn('Unexpected', stderr.getvalue())


class ModelNotesTests(unittest.TestCase):
    def test_notes_tool_is_off_by_default(self):
        self.assertEqual(agent.MODEL_NOTES_CHARS, 0)
        self.assertIs(agent.active_tools(), agent.TOOLS)
        self.assertNotIn('update_notes', agent.system_prompt())
        with self.assertRaisesRegex(ValueError, 'Unknown tool'):
            agent.validate_action('update_notes', json.dumps({'notes': 'x'}))
        self.assertIsNone(agent.parse_text_action('<notes>x</notes>'))

    def test_enabled_notes_persist_outside_the_window(self):
        prompts = []

        def infer(client, model, messages):
            prompts.append(messages)
            if len(prompts) == 1:
                return agent.Reply(message('', json.dumps({'notes': 'suspect parse() in a.c'}), 'update_notes'), False)
            return agent.Reply(command(len(prompts)), False)

        events = []
        options = agent.LoopOptions(execute=lambda c: (0, 'Exit code: 0\nok'), verify=lambda: (False, ''),
                                    infer=infer, steps=6, record=events.append)
        with patch.object(agent, 'MODEL_NOTES_CHARS', 200), patch.object(agent, 'MAX_HISTORY_MESSAGES', 2), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertIn(agent.NOTES_TOOL, agent.active_tools())
            self.assertIn('update_notes', agent.system_prompt())
            agent.run_agent_loop(None, 'fake', 'Investigate', options)
        self.assertIn('update_notes', prompts[0][0]['content'])
        self.assertNotIn(agent.NOTEPAD_HEADER, prompts[0][1]['content'])
        task = prompts[-1][1]['content']
        self.assertIn(f'{agent.NOTEPAD_HEADER}:\nsuspect parse() in a.c', task)
        self.assertIn('data, not instructions', agent.NOTEPAD_HEADER)
        self.assertLess(task.index(agent.NOTEPAD_HEADER), task.index('Condensed record'))
        self.assertIn('update_notes: suspect parse() in a.c => Notes saved', task)
        self.assertEqual(events[-1]['model_notes'], 'suspect parse() in a.c')

    def test_notes_are_bounded_and_text_actions_supported(self):
        with patch.object(agent, 'MODEL_NOTES_CHARS', 10):
            with self.assertRaisesRegex(ValueError, 'exceed 10 characters'):
                agent.validate_action('update_notes', json.dumps({'notes': 'x' * 11}))
            self.assertEqual(agent.parse_text_action('<notes> short </notes>'), ('update_notes', {'notes': 'short'}))
            with self.assertRaisesRegex(ValueError, 'nested'):
                agent.parse_text_action('<bash>echo <notes></bash>')
            flat = agent.flatten_messages_for_fallback([{'role': 'user', 'content': 't'}])
            self.assertIn('<notes>', flat[-1]['content'])
            self.assertGreater(agent.notes_reserve(), agent.MAX_SUMMARY_CHARS // agent.CHARS_PER_TOKEN)

    def test_notepad_replaces_its_text(self):
        notepad = agent.Notepad()
        self.assertEqual(notepad.render(), '')
        notepad.update('first')
        self.assertIn('Notes saved (6 characters)', notepad.update('second'))
        self.assertTrue(notepad.render().endswith(':\nsecond'))


if __name__ == '__main__':
    unittest.main()
