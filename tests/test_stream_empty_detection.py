"""CUR-390 streaming half: a stream that ENDS without output is a failure.

Hermes streams almost every turn. The old first-chunk peek only caught a banner
that LEAD the stream; a wire that emits ``role: assistant`` and then
``finish_reason: stop`` was delivered as a normal 200 and recorded
``success=1, completion_tokens=0`` (152 such rows in one day). ``peek_stream_output``
looks past the preamble and reports "empty" only when the turn actually ended.
"""

from __future__ import annotations

from src.api.request_pipeline import peek_stream_output, _stream_chunk_signals


def _sse(frames: list[str]) -> bytes:
    return b"".join(f"data: {f}\n\n".encode() for f in frames)


def test_role_delta_then_finish_is_empty():
    reader = iter([
        _sse(['{"choices":[{"delta":{"role":"assistant"}}]}']),
        _sse(['{"choices":[{"delta":{},"finish_reason":"stop"}]}']),
        b"data: [DONE]\n\n",
    ])
    buffered, verdict = peek_stream_output(reader)
    assert verdict == "empty"
    assert len(buffered) == 2, "peek must stop at the terminal frame"


def test_empty_then_done_is_empty():
    reader = iter([b"data: [DONE]\n\n"])
    assert peek_stream_output(reader)[1] == "empty"


def test_eof_without_any_frame_is_empty_exhausted():
    """A silent EOF IS an empty turn (CUR-397 — this assertion used to say

    "unknown", and that was the defect: nothing set `has_output` or
    `has_terminal`, so a zero-frame response was delivered as a 200 and recorded
    `success=1, completion_tokens=0` while the turn died at the client. The
    reader has ENDED, so no more frames are coming — the peek has proven as much
    as one that saw `finish_reason`. `"unknown"` is now reserved for the peek
    budget running out, which is a legitimate long prefill.
    """
    assert peek_stream_output(iter([]))[1] == "empty_exhausted"


def test_content_delta_is_output():
    reader = iter([
        _sse(['{"choices":[{"delta":{"role":"assistant"}}]}']),
        _sse(['{"choices":[{"delta":{"content":"Hel"}}]}']),
    ])
    buffered, verdict = peek_stream_output(reader)
    assert verdict == "output"
    assert b"Hel" in b"".join(buffered), "buffered head must be delivered verbatim"


def test_tool_call_delta_is_output():
    frame = ('{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1",'
             '"function":{"name":"terminal","arguments":"{}"}}]}}]}')
    assert peek_stream_output(iter([_sse([frame])]))[1] == "output"


def test_reasoning_only_delta_is_not_output():
    """A thinking turn is NOT an empty turn: the provider is generating.

    (Empty ``content`` from a reasoning model that ran out of budget is a caller
    problem; failing over would spend quota on the same outcome.)
    """
    frame = '{"choices":[{"delta":{"reasoning_content":"thinking..."}}]}'
    assert peek_stream_output(iter([_sse([frame])]))[1] == "output"


def test_usage_only_frame_with_billed_tokens_is_output():
    frame = '{"choices":[],"usage":{"completion_tokens":9}}'
    assert peek_stream_output(iter([_sse([frame])]))[1] == "output"


def test_keepalive_comment_is_no_signal():
    assert _stream_chunk_signals(b": ping\n\n") == (False, False)


def test_malformed_frame_does_not_crash():
    assert _stream_chunk_signals(b"data: {not json\n\n") == (False, False)


def test_peek_is_bounded():
    """A long silent prefill must not be blocked on by the peek."""
    class Endless:
        def __init__(self):
            self.n = 0

        def __iter__(self):
            return self

        def __next__(self):
            self.n += 1
            if self.n > 500:
                raise StopIteration
            return b": keepalive\n\n"

    reader = Endless()
    buffered, verdict = peek_stream_output(reader)
    assert verdict == "unknown"
    assert reader.n <= 40, f"peek consumed {reader.n} chunks"
