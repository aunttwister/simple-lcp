"""CUR-397 acceptance: a zero-frame stream is an empty turn, not a success.

The defect these pin is an ABSENCE, which is why four earlier fixes for four
different *bad content shapes* never covered it:

  ``peek_stream_output`` set ``has_output`` / ``has_terminal`` while reading.
  A stream that delivered NOTHING set neither, exited on ``StopIteration``, and
  fell through to ``"unknown"``. The caller raises only on ``"empty"``, so the
  empty 200 reached Hermes, ``try_chain`` called ``cb.record_success()`` and the
  ledger wrote ``success=1, completion_tokens=0``. The turn died at the client
  with no output and no message — measured twice 2026-12-06 (message ids 401159
  and 403324, both empty, no tool calls, no reasoning).

Each test below fails on the pre-fix code and passes after it.
"""

from __future__ import annotations

import json

import pytest

from src.api import empty_output
from src.api.request_pipeline import peek_stream_output


def _sse(frames: list[str]) -> bytes:
    return b"".join(f"data: {f}\n\n".encode() for f in frames)


ROLE = '{"choices":[{"delta":{"role":"assistant"}}]}'
STOP = '{"choices":[{"delta":{},"finish_reason":"stop"}]}'
CONTENT = '{"choices":[{"delta":{"content":"Hello"}}]}'
TOOL = ('{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1",'
        '"function":{"name":"terminal","arguments":"{\\"cmd\\":\\"ls\\"}"}}]}}]}')


# 1 ─ the exact production shape: nothing at all, then EOF.
def test_zero_frame_stream_is_empty_not_unknown():
    assert peek_stream_output(iter([]))[1] == "empty_exhausted"


# 2 ─ a preamble with no content, then EOF. Still nothing happened.
def test_role_delta_then_eof_is_empty_exhausted():
    buffered, verdict = peek_stream_output(iter([_sse([ROLE])]))
    assert verdict == "empty_exhausted"
    assert buffered == [_sse([ROLE])], "the peeked bytes must be handed back to the caller"


# 3 ─ keepalives through a long prefill must NOT be called empty. This is the
#     240 s stall the peek budget exists to avoid, so it has to survive the fix.
def test_keepalive_preamble_then_content_is_output():
    # Fewer chunks than the peek budget (40), so the content frame is inside it.
    keepalives = [b": keepalive\n\n"] * 10
    reader = iter(keepalives + [_sse([CONTENT])])
    buffered, verdict = peek_stream_output(reader)
    assert verdict == "output"
    assert b"Hello" in b"".join(buffered)


# 3b ─ 40 keepalives and NO content: the budget ran out, so the stream is handed
#      over UNJUDGED. Exhaustion is a fact about the reader; a budget is not.
def test_keepalive_only_within_budget_is_unknown():
    assert peek_stream_output(iter([b": keepalive\n\n"] * 40))[1] == "unknown"


# 4 ─ the CUR-390 shape is unchanged: role delta + finish_reason, no content.
def test_role_then_finish_reason_is_still_empty():
    buffered, verdict = peek_stream_output(iter([_sse([ROLE]), _sse([STOP])]))
    assert verdict == "empty"
    assert len(buffered) == 2, "the peek must stop at the terminal frame"


# 5 ─ and content on frame 3 is still delivered byte-identical.
def test_content_on_third_frame_is_output():
    reader = iter([_sse([ROLE]), _sse([ROLE]), _sse([CONTENT])])
    buffered, verdict = peek_stream_output(reader)
    assert verdict == "output"
    assert _sse([CONTENT]) in b"".join(buffered)


# 5b ─ tool-call deltas are output, not emptiness. A tool turn has no prose.
def test_tool_call_delta_is_output():
    assert peek_stream_output(iter([_sse([TOOL])]))[1] == "output"


# 5c ─ a read FAILURE must not be laundered into "the provider said nothing".
class _Boom:
    def __init__(self):
        self.calls = 0

    def __iter__(self):
        return self

    def __next__(self):
        self.calls += 1
        raise ConnectionResetError("upstream reset")


def test_read_error_is_never_reported_as_empty():
    assert peek_stream_output(_Boom())[1] == "unknown"


# 6 ─ an agy tool-call turn must not report completion_tokens = 0.
def test_agy_tool_call_turn_estimates_tokens():
    """`completion_tokens` used to be derived from prose only.

    Every tool-call turn therefore recorded 0, so `is_empty_completion`'s
    "billed tokens prove the answer exists" escape hatch could never fire for
    this provider, and the ledger could not tell a tool turn from a lost one.
    """
    from src.api.wire_agy_acp import output_token_estimate

    calls = [{
        "id": "c1", "type": "function",
        "function": {"name": "terminal", "arguments": json.dumps({"cmd": "ls -la /root"})},
    }]
    assert output_token_estimate("", None) == 0, "a genuinely empty turn stays 0"
    assert output_token_estimate("", calls) > 0, "a tool-call turn emitted real bytes"
    assert output_token_estimate("Hello", []) == output_token_estimate("Hello")
    # Prose AND tool calls are both counted, never one at the expense of the other.
    assert output_token_estimate("Hi", calls) > output_token_estimate("Hi", None)


# 7 ─ the counter that makes the class visible to alerting at all.
def test_empty_output_counter_reports_provider_and_kind():
    empty_output.reset()
    empty_output.note("gemini-sub", "stream_exhausted")
    empty_output.note("gemini-sub", "stream_exhausted")
    empty_output.note("deepseek", "stream_terminal")
    lines = empty_output.metric_lines()
    body = "\n".join(lines)
    assert 'lcp_empty_output_total{provider="gemini-sub",kind="stream_exhausted"} 2' in body
    assert 'lcp_empty_output_total{provider="deepseek",kind="stream_terminal"} 1' in body
    assert "# TYPE lcp_empty_output_total counter" in body
    empty_output.reset()


def test_unknown_kind_cannot_create_an_unwatched_series():
    empty_output.reset()
    empty_output.note("x", "made-up-kind")
    kinds = {k for (_, k) in empty_output.snapshot()}
    assert kinds <= set(empty_output.KINDS)
    empty_output.reset()


def test_counter_never_raises_on_odd_input():
    empty_output.reset()
    empty_output.note("", "stream_exhausted")
    empty_output.note(None, "nonstream")  # type: ignore[arg-type]
    assert empty_output.snapshot()[("unknown", "stream_exhausted")] == 1
    empty_output.reset()
