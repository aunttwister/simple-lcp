"""Cancel-on-disconnect + admission control — the 2026-11-26 retry-storm fixes.

The storm: an l2 conversation at ~249k tokens sat in a saturated engine queue;
the client gave up at 900 s and reconnected; LCP's relay generator was left
suspended at its yield (its ``finally: resp.close()`` never ran), so the engine
kept decoding into a dead socket and every reconnect queued behind the corpses.
Peak 10 waiting for 116 minutes; fallback landed on a drained account.

Three properties pinned here:

* A vanished client must CLOSE the upstream relay — both the wrapper and the raw
  generator that owns the socket — no matter how the write loop exits.
* ``forward_request`` must hand the handler a direct handle to the raw upstream
  generator (``_lcp_upstream_reader``), because closing an Anthropic-translated
  wrapper alone never reaches the socket owner's finally block.
* A profile already running its concurrent-stream cap must get a FAST 503 with
  ``Retry-After`` instead of another entry in a queue it cannot win.
"""
import json
from unittest.mock import MagicMock, patch

import pytest

from src.api import inflight as in_flight
from src.api.request_pipeline import close_upstream_stream, forward_request


# ── helpers ──────────────────────────────────────────────────────────────────

class _FakeResp:
    """Minimal urllib response: N SSE chunks then EOF; records close()."""

    def __init__(self, chunks=(b'data: {"x": 1}\n\n', b'data: {"x": 2}\n\n')):
        self._chunks = list(chunks)
        self.status = 200
        self.closed = False

    def read(self, n=-1):
        if self._chunks:
            return self._chunks.pop(0)
        return b""

    def close(self):
        self.closed = True


class _TrackedGen:
    """Generator wrapper whose close() is observable."""

    def __init__(self, inner):
        self._inner = iter(inner)
        self.close_calls = 0
        self.upstream_reader: object | None = None  # optional close-handle

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._inner)

    def close(self):
        self.close_calls += 1


# ── close_upstream_stream ────────────────────────────────────────────────────

class TestCloseUpstreamStream:
    def test_closes_wrapper_and_raw_reader(self):
        raw = _TrackedGen([b"a", b"b"])
        wrapper = _TrackedGen(raw)
        wrapper.upstream_reader = raw
        close_upstream_stream(wrapper)
        assert wrapper.close_calls == 1
        assert raw.close_calls == 1

    def test_tolerates_an_object_without_close(self):
        close_upstream_stream(object())          # must not raise
        close_upstream_stream(None)              # must not raise

    def test_tolerates_a_raising_close(self):
        bad = MagicMock()
        bad.close.side_effect = RuntimeError("socket already dead")
        close_upstream_stream(bad)               # must not raise

    def test_idempotent(self):
        raw = _TrackedGen([b"a"])
        close_upstream_stream(raw)
        close_upstream_stream(raw)
        assert raw.close_calls == 2  # generators tolerate repeat close()


# ── forward_request wires the raw handle ─────────────────────────────────────

class TestForwardRequestExposesRawReader:
    def test_streaming_reader_carries_the_raw_upstream(self):
        resp = _FakeResp()
        with patch("src.api.request_pipeline.urllib.request.urlopen", return_value=resp):
            reader, status = forward_request(
                {"provider": "local-sparks", "base_url": "http://spark:18300/v1",
                 "model": "glm-5.3-flash"},
                {"messages": [{"role": "user", "content": "hi"}], "stream": True},
                MagicMock())
        assert status == 200
        raw = getattr(reader, "upstream_reader", None)
        assert raw is not None, (
            "forward_request must expose the raw upstream generator so the "
            "handler can close the SOCKET OWNER on client disconnect"
        )
        # Start the relay (the handler's write loop always does before any
        # write) — close() on a never-started generator skips its finally.
        next(reader)
        assert not resp.closed
        close_upstream_stream(reader)
        assert resp.closed

    def test_closing_the_raw_reader_closes_the_socket_even_when_never_exhausted(self):
        """The exact storm shape: reader suspended at a yield, never exhausted."""
        resp = _FakeResp(chunks=[b"data: a\n\n", b"data: b\n\n", b"data: c\n\n"])
        with patch("src.api.request_pipeline.urllib.request.urlopen", return_value=resp):
            reader, _ = forward_request(
                {"provider": "local-sparks", "base_url": "http://spark:18300/v1",
                 "model": "glm-5.3-flash"},
                {"messages": [{"role": "user", "content": "hi"}], "stream": True},
                MagicMock())
        next(reader)              # consume ONE chunk, then the client vanishes
        assert not resp.closed    # pre-fix state reproduced
        close_upstream_stream(reader)
        assert resp.closed        # the fix: socket released mid-stream


# ── admission control ────────────────────────────────────────────────────────

class TestStreamsActive:
    def setup_method(self):
        in_flight.clear()

    def teardown_method(self):
        in_flight.clear()

    def test_streams_active_counts_only_streams_of_that_profile(self):
        in_flight.begin("l2", "m", "p", stream=True)
        in_flight.begin("l2", "m", "p", stream=False)   # non-streaming: not counted
        in_flight.begin("cron", "m", "p", stream=True)  # other profile: not counted
        assert in_flight.streams_active("l2") == 1
        assert in_flight.streams_active("cron") == 1

    def test_end_frees_the_slot(self):
        t = in_flight.begin("l2", "m", "p", stream=True)
        assert in_flight.streams_active("l2") == 1
        in_flight.end(t)
        assert in_flight.streams_active("l2") == 0


# ── handler level: disconnect + admission ────────────────────────────────────

import sys
import os.path as _osp

sys.path.insert(0, _osp.dirname(_osp.dirname(_osp.abspath(__file__))))

from src.server import LCPHandler  # noqa: E402
from src.server.handler import LCPHandler as _LCPHandler  # noqa: E402,F401


class _TestHandler(LCPHandler):
    """Same handle-safe subclass as test_handler_inprocess: no auto-handle."""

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


def _wire_handler(h, body):
    body_bytes = json.dumps(body).encode()
    h.rfile.read = MagicMock(return_value=body_bytes)
    h.headers = {"Content-Length": str(len(body_bytes))}
    _LCPHandler.config = MagicMock()
    _LCPHandler.config.profiles = {"l2": {"chain": [], "forbidden_tools": []}}
    _LCPHandler.config.get_profile = MagicMock(return_value={
        "chain": [{"provider": "test", "model": "test-model", "base_url": "http://t"}],
        "forbidden_tools": [],
        "auth_required": False,
    })
    _LCPHandler.config.providers = {"test": {"base_url": "http://t"}}
    _LCPHandler.config.get_pricing = MagicMock(return_value=None)
    return h


class TestHandlerDisconnectClosesUpstream:
    def setup_method(self):
        in_flight.clear()

    def teardown_method(self):
        in_flight.clear()

    def test_client_disconnect_closes_the_relay(self, temp_db):
        """BrokenPipe on write must close BOTH relay layers (the storm bug)."""
        raw = _TrackedGen([b'data: {"a":1}\n\n', b'data: {"a":2}\n\n'])
        relay = _TrackedGen(raw)
        relay.upstream_reader = raw

        h = _wire_handler(
            _TestHandler(engine=temp_db),
            {"messages": [{"role": "user", "content": "hi"}], "stream": True})
        h.wfile.write.side_effect = [None, BrokenPipeError("peer closed")]

        with patch("src.server.handler.try_chain",
                   return_value=(relay, 200, "test", "test-model")), \
             patch("src.server.handler.get_prompt_cache") as mock_cache, \
             patch("src.server.handler.record_cost"):
            mock_cache.return_value.get.return_value = None
            h.do_POST()

        assert relay.close_calls >= 1, (
            "the client vanished mid-stream and the relay generator was never "
            "closed — this is the 2026-11-26 storm: the upstream socket stays "
            "open and the engine keeps decoding into a dead connection"
        )
        assert raw.close_calls >= 1, (
            "the RAW upstream reader (the socket owner) must be closed too; "
            "closing only the wrapper leaves the generation running"
        )

    def test_normal_completion_still_closes_cleanly(self, temp_db):
        raw = _TrackedGen([b'data: {"a":1}\n\n'])
        relay = _TrackedGen(raw)
        relay.upstream_reader = raw

        h = _wire_handler(
            _TestHandler(engine=temp_db),
            {"messages": [{"role": "user", "content": "hi"}], "stream": True})

        with patch("src.server.handler.try_chain",
                   return_value=(relay, 200, "test", "test-model")), \
             patch("src.server.handler.get_prompt_cache") as mock_cache, \
             patch("src.server.handler.record_cost"):
            mock_cache.return_value.get.return_value = None
            h.do_POST()

        assert h.send_response.call_args[0][0] == 200
        assert raw.close_calls >= 1


class TestHandlerAdmissionControl:
    """The profile-wide admission gate is gone: the handler never 503s a request on
    profile stream count. It forwards every request to the chain, which owns the
    capacity decision per provider. See TestHandlerAtCapacityContract in
    test_provider_capacity.py for the all-steps-at-capacity 503 — that is the only
    legitimate capacity rejection, and it comes from ProviderAtCapacityError, not
    from a handler-side count.
    """

    def setup_method(self):
        in_flight.clear()
        self._old = None

    def teardown_method(self):
        in_flight.clear()

    def test_profile_at_high_stream_count_still_forwards_to_chain(self, temp_db):
        # A profile with many concurrent streams must NOT be refused at the handler —
        # the chain may have a free step even when one provider is saturated. This is
        # the regression the old profile-wide count caused: it 503'd a request that
        # a cloud step could have served while the local box was busy.
        for _ in range(8):
            in_flight.begin("l2", "m", "p", stream=True)

        h = _wire_handler(
            _TestHandler(engine=temp_db),
            {"messages": [{"role": "user", "content": "hi"}], "stream": True})
        relay = _TrackedGen([b'data: [DONE]\n\n'])

        with patch("src.server.handler.try_chain",
                   return_value=(relay, 200, "test", "test-model")), \
             patch("src.server.handler.get_prompt_cache") as mock_cache, \
             patch("src.server.handler.record_cost"):
            mock_cache.return_value.get.return_value = None
            h.do_POST()

        assert h.send_response.call_args[0][0] == 200, (
            "8 in-flight streams on the profile must not 503 at the handler — "
            "capacity is a per-provider decision the chain makes, not a per-profile one"
        )

    def test_passes_through_when_chain_succeeds(self, temp_db):
        h = _wire_handler(
            _TestHandler(engine=temp_db),
            {"messages": [{"role": "user", "content": "hi"}], "stream": True})
        relay = _TrackedGen([b'data: [DONE]\n\n'])

        with patch("src.server.handler.try_chain",
                   return_value=(relay, 200, "test", "test-model")), \
             patch("src.server.handler.get_prompt_cache") as mock_cache, \
             patch("src.server.handler.record_cost"):
            mock_cache.return_value.get.return_value = None
            h.do_POST()

        assert h.send_response.call_args[0][0] == 200
