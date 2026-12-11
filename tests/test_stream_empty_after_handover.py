"""Post-handover empty stream: a 200 that delivers nothing is a failure.

2026-12-11 production shape (measured): the TP=2 Spark engine deadlocked and
answered every request with HTTP 200, then silence, then EOF at 601 s. The
first-chunk peek had already handed the stream over — it emitted a role delta
and keepalives, so its verdict was ``unknown`` (budget exhausted, which is the
correct verdict for a legitimate long prefill). Nothing downstream judged the
stream, ``try_chain`` called ``cb.record_success()``, and the ledger wrote
``success=1, completion_tokens=0``.

Consequence, all measured: 79 zero-token rows, 686 minutes of client wall clock
burned at 601 s per l2 attempt, the circuit breaker never tripped (it saw
successes), the lane stayed FIRST in the chain, and the 20-minute watchdog —
which keyed off ``/v1/models`` — stayed silent for 9.5 hours.

Two things are pinned here:
  * ``delivered_turn_is_empty`` — the one predicate the pipeline audit and the
    ledger row both use.
  * ``_monitored_stream``'s end-of-stream audit — it must trip the breaker and
    count the empty turn, WITHOUT touching the bytes the client receives.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from src.api import empty_output
from src.api.request_pipeline import delivered_turn_is_empty, _monitored_stream


def _sse(frames: list[str]) -> bytes:
    return b"".join(f"data: {f}\n\n".encode() for f in frames)


ROLE = '{"choices":[{"delta":{"role":"assistant"}}]}'
STOP = '{"choices":[{"delta":{},"finish_reason":"stop"}]}'
CONTENT = '{"choices":[{"delta":{"content":"Hello there"}}]}'
TOOL = ('{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1",'
        '"function":{"name":"terminal","arguments":"{}"}}]}}]}')
USAGE_ONLY = ('{"choices":[{"delta":{},"finish_reason":"length"}],'
              '"usage":{"prompt_tokens":10,"completion_tokens":7}}')


def _audit(chunks: list[bytes]):
    """Run _monitored_stream over *chunks*; return (delivered, cb)."""
    cb = MagicMock()
    stream = _monitored_stream(iter(chunks), None, None,
                               "local-sparks", "http://box/v1", "l2", cb)
    delivered = b"".join(stream)
    return delivered, cb


# ── the shared predicate ─────────────────────────────────────────────────────

def test_nothing_delivered_is_empty():
    assert delivered_turn_is_empty("", [], 0) is True
    assert delivered_turn_is_empty(None, None, None) is True
    assert delivered_turn_is_empty("   \n ", [], 0) is True


def test_text_or_tool_or_billed_tokens_is_never_empty():
    assert delivered_turn_is_empty("hi", [], 0) is False
    assert delivered_turn_is_empty("", [{"id": "c1"}], 0) is False
    assert delivered_turn_is_empty("", [], 7) is False


def test_unparseable_token_count_is_not_evidence():
    assert delivered_turn_is_empty("", [], "n/a") is False


# ── the end-of-stream audit ──────────────────────────────────────────────────

def test_role_delta_then_eof_trips_the_breaker():
    empty_output.reset()
    delivered, cb = _audit([_sse([ROLE])])
    # The client still receives exactly what the provider sent.
    assert delivered == _sse([ROLE])
    cb.record_failure.assert_called_once()
    kwargs = cb.record_failure.call_args.kwargs
    assert kwargs["error_type"] == "ProviderEmptyResponseError"
    assert "after handover" in kwargs["error_reason"]
    assert empty_output.snapshot().get(("local-sparks", "stream_exhausted")) == 1


def test_zero_byte_stream_trips_the_breaker():
    empty_output.reset()
    delivered, cb = _audit([])
    assert delivered == b""
    cb.record_failure.assert_called_once()
    assert empty_output.snapshot().get(("local-sparks", "stream_exhausted")) == 1


def test_content_stream_is_not_a_failure():
    empty_output.reset()
    delivered, cb = _audit([_sse([ROLE]), _sse([CONTENT]), _sse([STOP]), b"data: [DONE]\n\n"])
    assert b"Hello there" in delivered
    cb.record_failure.assert_not_called()
    assert empty_output.snapshot() == {}


def test_tool_call_only_stream_is_not_a_failure():
    empty_output.reset()
    _, cb = _audit([_sse([ROLE]), _sse([TOOL]), b"data: [DONE]\n\n"])
    cb.record_failure.assert_not_called()
    assert empty_output.snapshot() == {}


def test_billed_tokens_without_content_is_not_a_failure():
    """A reasoning model that spent its whole budget thinking is not dead."""
    empty_output.reset()
    _, cb = _audit([_sse([ROLE]), _sse([USAGE_ONLY]), b"data: [DONE]\n\n"])
    cb.record_failure.assert_not_called()
    assert empty_output.snapshot() == {}


def test_quota_banner_wins_and_is_not_double_counted():
    """Existing behaviour must survive: a banner is a credits failure."""
    class _BannerPlugin:
        def embedded_quota_markers(self):
            # markers are matched against a lowercased body (see base.py)
            return ("quota exceeded",)

    empty_output.reset()
    cb = MagicMock()
    banner = _sse(['{"choices":[{"delta":{"content":"Quota exceeded for this cycle"}}]}'])
    stream = _monitored_stream(iter([_sse([ROLE]), banner]), None, _BannerPlugin(),
                               "gemini-sub", "http://x/v1", "l2", cb)
    b"".join(stream)
    cb.record_failure.assert_called_once()
    assert cb.record_failure.call_args.kwargs["error_type"] == "ProviderCreditsError"
    assert empty_output.snapshot() == {}


def test_audit_never_breaks_the_stream_on_a_broken_breaker():
    """The audit runs after the response is gone: it must swallow everything."""
    empty_output.reset()
    cb = MagicMock()
    cb.record_failure.side_effect = RuntimeError("breaker exploded")
    stream = _monitored_stream(iter([_sse([ROLE])]), None, None,
                               "local-sparks", "http://box/v1", "l2", cb)
    assert b"".join(stream) == _sse([ROLE])


def test_peek_reports_exhausted_when_the_stream_ends_silently():
    """EOF inside the peek budget is its own verdict, not "unknown".

    ``unknown`` hands the stream over, which is correct when the budget simply
    ran out on a long prefill — and wrong when the reader is already exhausted,
    because then there is no turn coming. Distinguishing the two is what lets
    the counter say "the provider answered nothing at all" (wire/session) instead
    of "the provider answered and stopped" (content).
    """
    from src.api.request_pipeline import peek_stream_output

    buf, verdict = peek_stream_output(iter([_sse([ROLE])]))
    assert verdict == "empty_exhausted"
    assert b"role" in b"".join(buf)
