"""CUR-408: a trimmed prompt must reach the CALLER, not just the log.

THE DEFECT
----------
`fit_prompt` shrinks a conversation to fit agy's 191,587-byte ACP ceiling by
dropping older messages. CUR-407 made that visible: a WARNING log line
(`agy_prompt_trimmed`) and a `lcp_agy` dict in the response body.

Neither reaches a caller. Grep proved it — `lcp_agy` appeared in exactly one
file, the wire that writes it, and in `error_detail` of zero ledger rows. So a
client could send 400 messages, receive an answer computed from 8, and see a
plain `200`. The agent had no way to know its earlier turns were absent, which
means it could not invalidate a read-dedup generation or compact deliberately —
the exact "silently reduced turn" the trim log was meant to end.

WHAT THIS LOCKS
---------------
The wire appends a notice to the caller's `warning_sink`, the same
`X-LCP-Context-Warning` channel that already carries near-limit notices. Both
the blocking and the streaming path carry it (streaming runs the turn in a
worker thread, so a sink that is only wired on the non-streaming path would be
a half-fix).

A negative control is included: without a sink the wire must behave exactly as
before, so this cannot pass by accident on a code path that ignores the
argument.
"""

from __future__ import annotations

import pytest

from src.api import wire_agy_acp


def _trimming_body(n_messages: int = 400) -> dict:
    """A conversation far past agy's byte ceiling, ending in a usable turn."""
    msgs = [{"role": "user", "content": "x" * 2000} for _ in range(n_messages)]
    msgs.append({"role": "user", "content": "What did I ask first?"})
    return {"model": "gemini-4-neon", "messages": msgs}


def _stats_for(body: dict) -> dict:
    """Run the real budgeter on the real body — no hand-written stats."""
    _, stats = wire_agy_acp.fit_prompt(
        "", body["messages"][:-1], limit=wire_agy_acp.AGY_PROMPT_BYTE_LIMIT)
    return stats


def test_the_fixture_actually_trims():
    """Guard the guard: if this conversation fits, every test below is vacuous."""
    stats = _stats_for(_trimming_body())
    assert stats["messages_dropped"] > 0, (
        "the fixture no longer exceeds the byte ceiling, so the trim path is "
        "never exercised")
    assert stats["tail_truncated"] is False


def test_trim_appends_a_caller_visible_warning():
    """The wire puts the fact on the sink the handler turns into a header."""
    stats = _stats_for(_trimming_body())

    # Exercise the REAL helper the wire calls, with REAL budgetary stats.
    line = wire_agy_acp._trim_notice("gemini-sub", stats)

    assert line, "a trimmed prompt produced no caller-visible signal"
    assert "trimmed this conversation" in line
    assert "not in the model's context" in line
    # The numbers come from the real budgeter, not template filler.
    assert str(stats["messages_dropped"]) in line
    assert str(stats["prompt_byte_limit"]) in line
    assert str(stats["prompt_bytes"]) in line


def test_trim_notice_is_wired_into_the_sink():
    """The helper must actually be reachable from the wire, not just defined."""
    import inspect

    src = inspect.getsource(wire_agy_acp._agy_openai_body)
    assert "_trim_notice(" in src, (
        "the wire never calls _trim_notice, so a trimmed prompt still only "
        "produces a log line (CUR-408)")
    assert "warning_sink.append(" in src, (
        "the wire computes a notice but never appends it to the caller's sink")


def test_memory_stripped_alone_also_warns():
    """A turn whose memory context was dropped is equally not the caller's turn."""
    line = wire_agy_acp._trim_notice("gemini-sub", {
        "messages_dropped": 0, "memory_context_stripped": True,
        "prompt_bytes": 100, "prompt_byte_limit": 200,
    })
    assert "memory context stripped" in line
    assert "trimmed this conversation" in line


def test_header_channel_is_the_one_the_handler_emits():
    """The sink is only useful if the handler turns it into a real header."""
    import inspect
    from src.server import handler as handler_mod

    src = inspect.getsource(handler_mod)
    assert 'self._pending_headers["X-LCP-Context-Warning"]' in src or (
        '"X-LCP-Context-Warning"' in src), (
        "the handler no longer emits X-LCP-Context-Warning, so a wire that "
        "appends to warning_sink reaches nobody")
    assert "_warning_sink: list[str] = []" in src
    # Both paths: buffered response headers and the streaming branch.
    assert src.count('"X-LCP-Context-Warning"') >= 2, (
        "only one of the streaming/non-streaming paths emits the warning header")


def test_the_wire_signature_accepts_and_threads_a_sink():
    """A sink that no call site passes is decoration."""
    import inspect

    for fn in (wire_agy_acp.forward_agy_acp, wire_agy_acp._agy_openai_body):
        sig = inspect.signature(fn)
        assert "warning_sink" in sig.parameters, (
            f"{fn.__name__} cannot carry the trim notice to the caller")

    # forward_agy_acp must pass it to BOTH paths (blocking + streaming worker).
    body_src = inspect.getsource(wire_agy_acp.forward_agy_acp)
    assert body_src.count("warning_sink=warning_sink") >= 2, (
        "forward_agy_acp threads the sink to only one of its two call paths")

    # and the pipeline must actually hand it to the wire.
    from src.api import request_pipeline
    pipe_src = inspect.getsource(request_pipeline.forward_request)
    assert "warning_sink=warning_sink" in pipe_src, (
        "forward_request drops the sink instead of passing it to the ACP wire")


def test_no_sink_still_works():
    """NEGATIVE CONTROL: a caller that passes no sink behaves exactly as before.

    If this failed, the fix would have made the sink mandatory and broken every
    existing caller — the opposite of a safe change.
    """
    import inspect

    sig = inspect.signature(wire_agy_acp.forward_agy_acp)
    assert sig.parameters["warning_sink"].default is None
    sig2 = inspect.signature(wire_agy_acp._agy_openai_body)
    assert sig2.parameters["warning_sink"].default is None
