"""Prompt-token accounting for the model's context window, calibrated by the server.

Neither Ollama nor LM Studio exposes a tokenizer endpoint, and no tokenizer ships offline,
so prompts are measured with a character estimate and scaled by the server's own
usage.prompt_tokens. Overflow reports, explicit or silent, lower the limit.
Standard library only: agent.py imports this module inside the legacy Compose sandbox.
"""
import json
import math
import re

CHARS_PER_TOKEN = 3  # starting estimate; the server's usage counts calibrate it per run


def estimate_tokens(message: dict) -> int:
    """Roughly estimate the prompt tokens of one message, including tool-call arguments."""
    size = len(message.get("content") or "")
    for call in message.get("tool_calls") or []:
        function = call.get("function", {})
        size += len(str(function.get("name", ""))) + len(str(function.get("arguments", "")))
    return size // CHARS_PER_TOKEN + 4


def schema_tokens(tools: list[dict]) -> int:
    """Estimated prompt tokens of the tool schemas a request sends."""
    return len(json.dumps(tools)) // CHARS_PER_TOKEN if tools else 0


# The window is measured in estimate_tokens units, scaled by how many tokens the server reported
# per unit over its recent replies. Ratios outside these bounds are not plausible tokenizations.
SCALE_HISTORY = 4
MIN_SCALE, MAX_SCALE = 0.25, 8.0
# A reported prompt below this share of the least the prompt can hold means the server dropped
# part of it; floors below TRUNCATION_MIN_TOKENS are too small to judge.
TRUNCATION_RATIO = 0.9
TRUNCATION_MIN_TOKENS = 1024
# Room kept for the reply below a reported context size, capped at a quarter of it: the
# controller's max_tokens and llm-gateway's default GATEWAY_MAX_TOKENS.
RESPONSE_RESERVE_TOKENS = 4096


class ContextOverflow(Exception):
    """The server refused, or silently truncated, a prompt larger than its context window."""

    def __init__(self, detail: str, prompt_tokens: int | None = None, context_tokens: int | None = None,
                 truncated: bool = False):
        super().__init__(detail)
        self.prompt_tokens = prompt_tokens
        self.context_tokens = context_tokens
        self.truncated = truncated

    def unresolved(self) -> "ContextOverflow":
        """This overflow, reported once trimming can no longer make the prompt fit."""
        return ContextOverflow(f"The prompt does not fit the server's context window even after trimming "
                               f"({self}). Load the model with a larger context length.",
                               self.prompt_tokens, self.context_tokens, self.truncated)


# Linear patterns (bounded repetition, no nested groups) over at most OVERFLOW_TEXT characters.
OVERFLOW_TEXT = 4000
OVERFLOW_WORDS = ("exceed_context_size", "context length", "context size", "context window", "maximum context")
PROMPT_COUNT = (re.compile(r"n_prompt_tokens\W{1,8}(\d{1,9})"), re.compile(r"request \((\d{1,9}) tokens\)"),
                re.compile(r"(?:requested|has) (\d{1,9}) (?:input )?tokens"))
CONTEXT_COUNT = (re.compile(r"n_ctx\W{1,8}(\d{1,9})"), re.compile(r"context size \((\d{1,9}) tokens\)"),
                 re.compile(r"maximum context length is (\d{1,9})"))


def first_count(patterns, text: str) -> int | None:
    for pattern in patterns:
        match = pattern.search(text)
        if match and int(match.group(1)) > 0:
            return int(match.group(1))
    return None


def context_overflow(detail) -> ContextOverflow | None:
    """A ContextOverflow for a server error that reports an over-long prompt, else None.

    Understands llama.cpp's exceed_context_size_error (also relayed by Ollama and LM Studio)
    and vLLM's maximum-context message; other wordings give an overflow without counts.
    """
    text = str(detail)[:OVERFLOW_TEXT]
    if not any(word in text.lower() for word in OVERFLOW_WORDS):
        return None
    summary = " ".join(text.split())[:300]
    return ContextOverflow(summary, first_count(PROMPT_COUNT, text), first_count(CONTEXT_COUNT, text))


def error_detail(exc: Exception) -> str:
    """The server's error body when the SDK kept one, else the exception text."""
    text = getattr(getattr(exc, "response", None), "text", None)
    return text if isinstance(text, str) and text else str(exc)


def raise_overflow(exc: Exception) -> None:
    """Re-raise an inference error as ContextOverflow when it reports an over-long prompt."""
    overflow = context_overflow(error_detail(exc))
    if overflow is not None:
        raise overflow from exc


MAX_REPORTED_TOKENS = 2 ** 31  # larger counts are not prompt sizes (and overflow float division)


# A command result too large for the prompt keeps its start and end around this marker;
# results that would keep fewer than MIN_RESULT_CHARS are not shortened.
SHORTENED_MARKER = "\n[... {} characters removed to fit the model's context window ...]\n"
MIN_RESULT_CHARS = 400


def shorten(text: str, share: float) -> str | None:
    """text cut to about share of its length, its start and end kept around SHORTENED_MARKER;
    None when fewer than MIN_RESULT_CHARS of it would remain."""
    half = (int(len(text) * share) - len(SHORTENED_MARKER) - 8) // 2
    if half * 2 < MIN_RESULT_CHARS:
        return None
    return f"{text[:half]}{SHORTENED_MARKER.format(len(text) - 2 * half)}{text[-half:]}"


def plausible_tokens(value) -> int | None:
    """value when it is a plausible positive token count; servers are untrusted."""
    valid = isinstance(value, int) and not isinstance(value, bool) and 0 < value < MAX_REPORTED_TOKENS
    return value if valid else None


def prompt_tokens(response) -> int | None:
    """The reply's usage.prompt_tokens when it is a plausible count."""
    return plausible_tokens(getattr(getattr(response, "usage", None), "prompt_tokens", None))


class ContextBudget:
    """Prompt-token accounting for one loop, from the server's own counts.

    Each reply's usage.prompt_tokens is split into per-message counts: messages already
    measured keep theirs, and the remainder belongs to the messages sent for the first time
    (and the head: system prompt, task view, and tool schemas). Only content not yet sent is
    estimated, with estimate_tokens scaled by the largest recent ratio of measured tokens to
    estimate. The server's loaded context length and overflow reports lower the limit; it
    never rises above the configured one (agent.MAX_CONTEXT_TOKENS; 0 means none until the
    server reports its context length or an overflow).
    """

    def __init__(self, limit: int):
        self.limit = limit
        self.scale = 1.0
        self.ratios: list[float] = []
        self.measured: dict[int, tuple[dict, float]] = {}  # id(message) -> (message, tokens)
        self.head: tuple[int, float] | None = None  # (estimate, tokens) when last measured

    def expected(self, estimate: float) -> int:
        return math.ceil(estimate * self.scale)

    def measured_tokens(self, message: dict) -> float | None:
        entry = self.measured.get(id(message))
        return entry[1] if entry is not None and entry[0] is message else None

    def tokens(self, message: dict) -> int:
        """The message's measured tokens, or its scaled estimate before any reply measured it."""
        measured = self.measured_tokens(message)
        return math.ceil(measured) if measured is not None else self.expected(estimate_tokens(message))

    def head_tokens(self, estimate: int) -> int:
        """Tokens of the head (estimated at estimate units), from its last measurement if any."""
        if self.head is None:
            return self.expected(estimate)
        then, tokens = self.head
        return max(0, math.ceil(tokens + (estimate - then) * self.scale))

    def expect(self, prompt: list[dict], schemas: int) -> int:
        """Expected prompt tokens: measured where possible, conservatively estimated elsewhere."""
        return self.head_tokens(head_estimate(prompt, schemas)) + sum(map(self.tokens, prompt[2:]))

    def excess(self, prompt: list[dict], schemas: int) -> int:
        """Expected tokens of prompt over the limit (0 when it fits or there is no limit)."""
        return max(0, self.expect(prompt, schemas) - self.limit) if self.limit > 0 else 0

    def calibrate(self, ratio: float) -> None:
        self.ratios = (self.ratios + [min(MAX_SCALE, max(MIN_SCALE, ratio))])[-SCALE_HISTORY:]
        self.scale = max(self.ratios)

    def observe(self, prompt: list[dict], schemas: int, reported: int | None) -> ContextOverflow | None:
        """Measure a reply's prompt; return an overflow if the server truncated it.

        A count below what the prompt must at least hold means the server dropped part of it
        (Ollama and LM Studio do this instead of failing), so the reply answers an incomplete
        prompt. Every such reply is refused, including after a retry: a server whose counts are
        not prompt sizes (for example, only uncached tokens) stops the run instead.
        """
        if reported is None:
            return None
        floor = self.floor(prompt, schemas)
        if floor >= TRUNCATION_MIN_TOKENS and reported < floor * TRUNCATION_RATIO:
            return ContextOverflow(f"server reported {reported} prompt tokens, the prompt holds at least {floor}; "
                                   f"it truncated the prompt or counts only part of it (such as uncached tokens)",
                                   context_tokens=reported, truncated=True)
        self.attribute(prompt, schemas, reported)
        return None

    def floor(self, prompt: list[dict], schemas: int) -> int:
        """Tokens the prompt holds at least: measured messages exactly (they never change), the
        head and new content at the least plausible ratio. Unlike expect, it never overstates:
        the head's count is derived from shares of earlier reports and may drift."""
        window = prompt[2:]
        measured = sum(self.measured_tokens(m) or 0 for m in window)
        unmeasured = head_estimate(prompt, schemas) + sum(
            estimate_tokens(m) for m in window if self.measured_tokens(m) is None)
        return math.floor(measured + unmeasured * MIN_SCALE)

    def attribute(self, prompt: list[dict], schemas: int, reported: int) -> None:
        """Split a reported prompt size into per-message counts.

        Measured messages keep their counts. The rest of the report is shared at one ratio by
        the new messages and the head's growth since its last measurement (the condensed record
        and notes it gained); the head takes what remains.
        """
        estimate = head_estimate(prompt, schemas)
        window = prompt[2:]
        counts = {id(m): self.measured_tokens(m) for m in window}
        fresh = [m for m in window if counts[id(m)] is None]
        then, head = self.head or (0, 0.0)
        known = sum(count for count in counts.values() if count is not None) + head
        units = sum(map(estimate_tokens, fresh)) + estimate - then
        ratio = self.share_ratio(units, reported - known, bool(fresh))
        for message in fresh:
            counts[id(message)] = estimate_tokens(message) * ratio
        self.head = (estimate, max(0.0, reported - sum(counts.values())))
        self.measured = {id(m): (m, counts[id(m)]) for m in window}

    def share_ratio(self, units: float, residual: float, calibrate: bool) -> float:
        """Tokens per estimate unit for the newly measured part of a report; the current scale
        when the report leaves nothing plausible to share."""
        if residual <= 0 or units <= 0:
            return self.scale
        ratio = min(MAX_SCALE, max(MIN_SCALE, residual / units))  # untrusted counts stay plausible
        if calibrate:  # only message content sets the scale; a lone head is mostly schemas
            self.calibrate(ratio)
        return ratio

    def window(self, messages: list[dict], reserve: int, max_messages: int) -> tuple[list[dict], list[dict]]:
        """(kept, dropped) for agent.split_history: system + task + the newest messages within
        max_messages (0: no cap) and the token limit, with reserve estimate units set aside."""
        head, rest = messages[:2], messages[2:]
        start = max(0, len(rest) - max_messages) if max_messages > 0 else 0
        if self.limit > 0 and rest:
            room = self.limit - self.head_tokens(sum(map(estimate_tokens, head)) + reserve)
            start = token_window_start(rest, start, room, self.tokens)
        start = tool_exchange_start(rest, start)
        return head + rest[start:], rest[:start]

    def shrink(self, overflow: ContextOverflow, prompt: list[dict], schemas: int) -> dict:
        """Lower the limit below an overflowing prompt; return the accounting for it."""
        expected = self.expect(prompt, schemas)
        return {"estimated_prompt_tokens": expected, "reported_prompt_tokens": overflow.prompt_tokens,
                "context_tokens": overflow.context_tokens, "truncated": overflow.truncated,
                "limit": self.overflowed(overflow, prompt, schemas), "detail": str(overflow)[:300]}

    def state(self) -> dict:
        return {"context_limit": self.limit, "token_scale": round(self.scale, 3)}

    def overflowed(self, overflow: ContextOverflow, prompt: list[dict], schemas: int) -> int:
        """Lower the limit below a prompt the server refused or truncated; return the new limit."""
        if overflow.prompt_tokens:
            self.attribute(prompt, schemas, overflow.prompt_tokens)  # an exact count of the refused prompt
        context = overflow.context_tokens
        if overflow.truncated:
            self.lower(context)  # the server demonstrably kept this many tokens and replied
        elif context:
            self.cap(context)
        else:
            self.lower(self.expect(prompt, schemas) * 3 // 4)
        return self.limit

    def cap(self, context: int) -> bool:
        """Fit prompts in a server context of context tokens, with room for the reply; return
        whether that lowered the limit."""
        return self.lower(context - min(RESPONSE_RESERVE_TOKENS, context // 4))

    def lower(self, ceiling: int) -> bool:
        """Lower the limit to ceiling, at least 1 since 0 means no limit (the limit never
        rises); return whether it changed."""
        ceiling = max(1, ceiling)
        if 0 < self.limit <= ceiling:
            return False
        self.limit = ceiling
        return True


def head_estimate(prompt: list[dict], schemas: int) -> int:
    """Estimate units of the head: system prompt, task view, and the tool schemas sent."""
    return sum(map(estimate_tokens, prompt[:2])) + schemas


def token_window_start(rest: list[dict], start: int, budget: int, count=estimate_tokens) -> int:
    """First index at or after start whose newer messages fit budget; the newest is always kept."""
    window_start = len(rest)
    for index in range(len(rest) - 1, start - 1, -1):
        budget -= count(rest[index])
        if budget < 0 and window_start < len(rest):
            break
        window_start = index
    return window_start


def tool_exchange_start(rest: list[dict], start: int) -> int:
    """Move start back so the window includes the assistant call that a leading 'tool' result answers."""
    while 0 < start < len(rest) and rest[start].get("role") == "tool":
        start -= 1
    return start
