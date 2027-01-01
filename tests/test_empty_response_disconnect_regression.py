"""Empty-provider vs client-disconnect regressions (2026-12-31 incident).

The five ``ProviderEmptyResponseError`` ledger rows in the 12:10–13:00 window
were all streams whose client went away while a saturated local provider was
still silent/prefilling. Four had delivered reasoning/tool-fragment bytes (so
the stream was NOT empty), and one had delivered zero bytes because
``peek_stream_output`` swallowed ``ClientDisconnectedError`` and reported
"unknown" — which let ``try_chain`` record a provider success and handed an
already-dead stream to the handler as an empty turn.

These tests use deterministic in-process readers and fake providers: no HTTP,
no credentials, no real DB mutations.
"""

from __future__ import annotations

import json
import os
import tempfile
from unittest.mock import MagicMock, patch

import pytest

from src.api import empty_output
from src.api import inflight as in_flight
from src.api.exceptions import AllProvidersFailedError
from src.api.models import Base, get_engine
from src.api.request_pipeline import (
    ClientDisconnectedError,
    _monitored_stream,
    delivered_turn_is_empty,
    peek_stream_output,
    stream_delivered_output,
    try_chain,
)
from src.server import LCPHandler

ROLE = '{"choices":[{"delta":{"role":"assistant"}}]}'
STOP = '{"choices":[{"delta":{},"finish_reason":"stop"}]}'
CONTENT = '{"choices":[{"delta":{"content":"Hello"}}]}'
REASONING = '{"choices":[{"delta":{"reasoning_content":"thinking..."}}]}'
KEEPALIVE = b": keepalive\n\n"


def _sse(frames: list[str]) -> bytes:
    return b"".join(f"data: {f}\n\n".encode() for f in frames)


class _DisconnectBeforeFirst:
    """A silent stream whose client disappears before the first byte."""

    def __init__(self):
        self.closed = False

    def __iter__(self):
        return self

    def __next__(self):
        raise ClientDisconnectedError("client disconnected while sparks was still silent")

    def close(self):
        self.closed = True


class _ReasoningThenDisconnect:
    """A stream that delivered reasoning content, then the client left."""

    def __init__(self):
        self._chunks = iter([_sse([ROLE]), _sse([REASONING])])
        self.closed = False

    def __iter__(self):
        return self

    def __next__(self):
        try:
            return next(self._chunks)
        except StopIteration:
            raise ClientDisconnectedError("client disconnected after reasoning") from None

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def _isolated_state():
    from src.api import circuit_breaker as cb_module
    cb_module._circuit_breaker = None
    in_flight.clear()
    empty_output.reset()
    yield
    cb_module._circuit_breaker = None
    in_flight.clear()
    empty_output.reset()


@pytest.fixture
def cfg():
    from src.api.circuit_breaker import get_circuit_breaker

    c = MagicMock()
    c.plugins = {}
    c.circuit_breaker = {"failures_dead": 5, "dead_cooldown_seconds": 300,
                         "failures_degraded": 3, "degraded_cooldown_seconds": 60}
    c.profiles = {"l2": {"chain": [
        {"provider": "sparks", "base_url": "http://sparks:18300/v1", "model": "m1"},
        {"provider": "cloud", "base_url": "https://cloud/v1", "model": "m2"},
    ], "forbidden_tools": []}}
    c.providers = {
        "sparks": {"api_key_env": "K", "base_url": "http://sparks:18300/v1",
                   "max_streams": 1},
        "cloud": {"api_key_env": "K", "base_url": "https://cloud/v1"},
    }
    c.model_limits = {}
    c.get_provider_key.return_value = None
    get_circuit_breaker(c)
    return c


def _body(stream=True):
    return {"messages": [{"role": "user", "content": "hi"}], "stream": stream}


# ── empty before first token still advances the chain exactly once ──────────

def test_empty_stream_fails_over_once_without_duplicate_delivery(cfg):
    from src.api.circuit_breaker import get_circuit_breaker

    cb = get_circuit_breaker(cfg)
    cb.record_failure = MagicMock()
    cb.record_failover = MagicMock()
    cb.record_success = MagicMock()

    valid = _sse([ROLE]) + _sse([CONTENT]) + _sse([STOP]) + b"data: [DONE]\n\n"

    calls = []

    def fwd(*_args, **_kwargs):
        calls.append(1)
        if len(calls) == 1:
            return iter([]), 200          # sparks: zero-frame stream
        return iter([valid]), 200         # cloud: real answer

    with patch("src.api.request_pipeline.forward_request", side_effect=fwd) as m:
        resp, status, provider, _ = try_chain("l2", cfg.profiles["l2"], _body(), cfg)
        delivered = b"".join(resp)

    assert provider == "cloud"
    assert status == 200
    assert m.call_count == 2, "one attempt per step, no retry loop"
    assert delivered == valid, "the caller receives the fallback stream once"
    cb.record_failure.assert_called_once()
    assert cb.record_failure.call_args.kwargs["error_type"] == "ProviderEmptyResponseError"
    cb.record_failover.assert_called_once()
    assert cb.record_failover.call_args.kwargs["reason"] == "ProviderEmptyResponseError"
    cb.record_success.assert_called_once()
    assert empty_output.snapshot() == {("sparks", "stream_exhausted"): 1}


# ── client disconnect before first byte is not an empty provider verdict ────

def test_client_disconnect_before_first_byte_propagates_without_success_or_empty(cfg):
    from src.api.circuit_breaker import get_circuit_breaker

    cb = get_circuit_breaker(cfg)
    cb.record_failure = MagicMock()
    cb.record_success = MagicMock()
    reader = _DisconnectBeforeFirst()

    with patch("src.api.request_pipeline.forward_request",
               return_value=(reader, 200)):
        with pytest.raises(ClientDisconnectedError):
            try_chain("l2", cfg.profiles["l2"], _body(), cfg)

    assert reader.closed is True, "the upstream reader must be closed on abort"
    cb.record_success.assert_not_called()
    cb.record_failure.assert_not_called()
    assert empty_output.snapshot() == {}


def test_peek_stream_output_propagates_client_disconnect():
    with pytest.raises(ClientDisconnectedError):
        peek_stream_output(_DisconnectBeforeFirst())


def test_stream_delivered_output_agrees_with_empty_predicate_on_reasoning():
    assert stream_delivered_output(b"") is False
    assert stream_delivered_output(_sse([ROLE])) is False
    assert stream_delivered_output(_sse([REASONING])) is True
    assert stream_delivered_output(_sse([CONTENT])) is True


# ── reasoning-only partial stream is output, not an empty provider turn ─────

def test_reasoning_then_disconnect_is_not_classified_empty(cfg):
    from src.api.circuit_breaker import get_circuit_breaker

    cb = get_circuit_breaker(cfg)
    cb.record_failure = MagicMock()
    cb.record_success = MagicMock()
    reader = _ReasoningThenDisconnect()

    with patch("src.api.request_pipeline.forward_request",
               return_value=(reader, 200)):
        resp, status, provider, _ = try_chain("l2", cfg.profiles["l2"], _body(), cfg)

    got = []
    with pytest.raises(ClientDisconnectedError):
        for chunk in resp:
            got.append(chunk)

    delivered = b"".join(got)
    assert provider == "sparks" and status == 200
    assert delivered == _sse([ROLE]) + _sse([REASONING])
    assert stream_delivered_output(delivered) is True
    assert not (not stream_delivered_output(delivered)
                and delivered_turn_is_empty("", [], 0))
    # The abort is a client cancellation, not an empty-provider failure.
    cb.record_failure.assert_not_called()
    assert empty_output.snapshot() == {}


# ── a completed empty stream is still audited and counted once ──────────────

def test_keepalive_only_stream_over_peek_budget_audits_empty_once(cfg):
    """The peek's 40-chunk budget runs out; the stream then ends empty.

    The handler has received the bytes, so no failover is possible, but the
    end-of-stream audit must still count one empty turn and one breaker failure.
    """
    from src.api.circuit_breaker import get_circuit_breaker

    cb = get_circuit_breaker(cfg)
    cb.record_failure = MagicMock()
    cb.record_success = MagicMock()

    with patch("src.api.request_pipeline.forward_request",
               return_value=(iter([KEEPALIVE] * 40), 200)):
        resp, _status, provider, _ = try_chain("l2", cfg.profiles["l2"], _body(), cfg)
        delivered = b"".join(resp)

    assert provider == "sparks"
    assert delivered == KEEPALIVE * 40
    assert empty_output.snapshot() == {("sparks", "stream_exhausted"): 1}
    cb.record_failure.assert_called_once()
    assert cb.record_failure.call_args.kwargs["error_type"] == "ProviderEmptyResponseError"
    cb.record_success.assert_called_once()


# ── every step empty: one terminal 502, attribution of every failure ────────

def test_all_providers_empty_is_one_terminal_502_with_attribution(cfg):
    from src.api.circuit_breaker import get_circuit_breaker

    cb = get_circuit_breaker(cfg)
    cb.record_failure = MagicMock()
    cb.record_failover = MagicMock()
    cb.record_success = MagicMock()
    fwd = MagicMock(return_value=(iter([]), 200))

    with patch("src.api.request_pipeline.forward_request", fwd):
        with pytest.raises(AllProvidersFailedError) as ei:
            try_chain("l2", cfg.profiles["l2"], _body(), cfg)

    assert ei.value.status_code == 502
    assert ei.value.code == "LCP-3001"
    assert ei.value.provider == "sparks,cloud"
    assert fwd.call_count == 2, "no provider is contacted twice"
    cb.record_success.assert_not_called()
    assert cb.record_failure.call_count == 2
    assert cb.record_failover.call_count == 1
    assert empty_output.snapshot() == {
        ("sparks", "stream_exhausted"): 1,
        ("cloud", "stream_exhausted"): 1,
    }


# ── saturation: full head is skipped, empty fallback terminal 502 ──────────

def test_saturated_head_skipped_and_empty_fallback_is_one_terminal_failure(cfg):
    from src.api.circuit_breaker import get_circuit_breaker

    cb = get_circuit_breaker(cfg)
    cb.record_failure = MagicMock()
    cb.record_success = MagicMock()
    in_flight.begin("other", "m", "sparks", stream=True)  # sparks at cap 1

    fwd = MagicMock(return_value=(iter([]), 200))
    with patch("src.api.request_pipeline.forward_request", fwd):
        with pytest.raises(AllProvidersFailedError) as ei:
            try_chain("l2", cfg.profiles["l2"], _body(), cfg)

    assert fwd.call_count == 1, "saturated head is skipped, not attempted"
    assert fwd.call_args[0][0]["provider"] == "cloud"
    assert "sparks" in (ei.value.provider or "")
    assert "cloud" in (ei.value.provider or "")
    cb.record_success.assert_not_called()
    cb.record_failure.assert_called_once()
    assert cb.record_failure.call_args.kwargs["error_type"] == "ProviderEmptyResponseError"
    assert empty_output.snapshot() == {("cloud", "stream_exhausted"): 1}


# ── handler accounting: one row, not ProviderEmptyResponseError on cancel ──

class _TestHandler(LCPHandler):
    def __init__(self, path="/l2/chat/completions", method="POST", engine=None):
        self.path = path
        self.command = method
        self.headers = {}
        self.request_version = "HTTP/1.1"
        self.requestline = f"{method} {path} HTTP/1.1"
        self.raw_requestline = f"{method} {path} HTTP/1.1".encode()
        self.client_address = ("127.0.0.1", 0)
        self.send_response = MagicMock()
        self.send_header = MagicMock()
        self.end_headers = MagicMock()
        self.wfile = MagicMock()
        self.rfile = MagicMock()
        self.engine = engine
        self.log_error = MagicMock()


@pytest.fixture
def temp_engine():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    engine = get_engine(path)
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()
    for ext in ("", "-wal", "-shm"):
        try:
            os.unlink(path + ext)
        except FileNotFoundError:
            pass


def _streaming_handler(engine):
    body = {"messages": [{"role": "user", "content": "hi"}], "stream": True}
    raw = json.dumps(body).encode()
    h = _TestHandler(engine=engine)
    h.rfile.read = MagicMock(return_value=raw)
    h.headers = {"Content-Length": str(len(raw))}

    cfg = MagicMock()
    cfg.profiles = {"l2": {"chain": [], "forbidden_tools": []}}
    cfg.get_profile = MagicMock(return_value={
        "chain": [{"provider": "sparks", "model": "m1", "base_url": "http://t"}],
        "forbidden_tools": [],
        "auth_required": False,
    })
    cfg.get_pricing = MagicMock(return_value={
        "cache_hit": 0.01, "cache_miss": 0.5, "output": 1.0,
    })
    cfg.providers = {"sparks": {"base_url": "http://t"}}
    return h, cfg


def _reasoning_then_disconnect():
    yield _sse([ROLE])
    yield _sse([REASONING])
    raise ClientDisconnectedError("client disconnected while reasoning was streaming")


def test_handler_records_one_success_row_for_reasoning_then_client_disconnect(temp_engine):
    h, cfg = _streaming_handler(temp_engine)
    with patch.object(LCPHandler, "config", cfg), \
         patch.object(LCPHandler, "engine", temp_engine), \
         patch("src.server.handler.try_chain",
               return_value=(_reasoning_then_disconnect(), 200, "sparks", "m1")), \
         patch("src.server.handler.get_prompt_cache") as cache, \
         patch("src.server.handler.record_cost") as record, \
         patch("src.server.handler.get_alert_manager"):
        cache.return_value.get.return_value = None
        h.do_POST()

    assert h.send_response.call_args[0][0] == 200
    record.assert_called_once()
    # record_cost(engine, profile, model, provider, cost_info, success, error_type, ...)
    assert record.call_args[0][5] is True
    assert record.call_args[0][6] == "ClientDisconnectedError"
    assert "client disconnected" in (record.call_args.kwargs.get("error_detail") or "")


def _content_then_disconnect():
    yield _sse([ROLE])
    yield _sse([CONTENT])
    raise ClientDisconnectedError("client disconnected after partial content")


def test_handler_marks_partial_text_disconnect_as_cancelled_not_failed(temp_engine):
    h, cfg = _streaming_handler(temp_engine)
    with patch.object(LCPHandler, "config", cfg), \
         patch.object(LCPHandler, "engine", temp_engine), \
         patch("src.server.handler.try_chain",
               return_value=(_content_then_disconnect(), 200, "sparks", "m1")), \
         patch("src.server.handler.get_prompt_cache") as cache, \
         patch("src.server.handler.record_cost") as record, \
         patch("src.server.handler.get_alert_manager"):
        cache.return_value.get.return_value = None
        h.do_POST()

    assert h.send_response.call_args[0][0] == 200
    record.assert_called_once()
    assert record.call_args[0][5] is True
    assert record.call_args[0][6] == "ClientDisconnectedError"
    assert "client disconnected" in (record.call_args.kwargs.get("error_detail") or "")


def test_handler_completed_empty_stream_records_one_empty_failure(temp_engine):
    h, cfg = _streaming_handler(temp_engine)
    with patch.object(LCPHandler, "config", cfg), \
         patch.object(LCPHandler, "engine", temp_engine), \
         patch("src.server.handler.try_chain",
               return_value=(iter([_sse([ROLE])]), 200, "sparks", "m1")), \
         patch("src.server.handler.get_prompt_cache") as cache, \
         patch("src.server.handler.record_cost") as record, \
         patch("src.server.handler.get_alert_manager"):
        cache.return_value.get.return_value = None
        h.do_POST()

    assert h.send_response.call_args[0][0] == 200
    record.assert_called_once()
    assert record.call_args[0][5] is False
    assert record.call_args[0][6] == "ProviderEmptyResponseError"


def test_handler_client_disconnect_before_response_records_no_empty_row(temp_engine):
    h, cfg = _streaming_handler(temp_engine)
    with patch.object(LCPHandler, "config", cfg), \
         patch.object(LCPHandler, "engine", temp_engine), \
         patch("src.server.handler.try_chain",
               side_effect=ClientDisconnectedError("client gone")), \
         patch("src.server.handler.get_prompt_cache") as cache, \
         patch("src.server.handler.record_cost") as record, \
         patch("src.server.handler.get_alert_manager"):
        cache.return_value.get.return_value = None
        h.do_POST()

    record.assert_not_called()
    h.send_response.assert_not_called()
