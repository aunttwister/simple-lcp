"""Provider-level concurrency capacity — the resource bound (2026-11-26).

Why the cap lives on the PROVIDER and not on the profile (or on the gateway):

* The provider is what runs out. Measured 2026-11-26: 7 profiles routed to one 8-slot
  engine, so a per-profile cap of 4 admitted up to 28 concurrent streams (12 opened
  across 3 profiles → 0 rejected, engine queue 5). A per-profile limit bounds a CALLER,
  never the resource.
* A single global number cannot be right, because capacity differs by orders of
  magnitude between providers (an 8-slot local box vs a cloud API allowing hundreds):
  set it for the box and it strangles the cloud path; set it for the cloud and the box
  is unprotected.
* Only per-provider expressiveness composes with CHAINS: each attempt spends the
  capacity of the provider it lands on, so "the local box is full" correctly means
  "try the next step", while a global counter would reject a request that had room on
  the cloud path — or bill cloud slots against the local box.

These tests pin the resolution rules, the cross-profile counting, the chain integration
(skip → failover), the all-capped 503, and the fact that congestion is NOT a failure.
"""
import json
from unittest.mock import MagicMock, patch

import pytest

from src.api import inflight as in_flight
from src.api.exceptions import ProviderAtCapacityError
from src.api.request_pipeline import provider_stream_cap, try_chain


@pytest.fixture(autouse=True)
def _clean_registry():
    in_flight.clear()
    yield
    in_flight.clear()


# ── resolution rules ─────────────────────────────────────────────────────────

class TestProviderStreamCap:
    def test_declared_cap_is_read(self):
        assert provider_stream_cap({"max_streams": 8}) == 8
        assert provider_stream_cap({"max_streams": "8"}) == 8   # JSON/DB string is fine

    def test_absent_or_disabled_means_no_ceiling(self):
        """LCP must not invent a capacity — that would bake one deployment in."""
        assert provider_stream_cap({}) is None
        assert provider_stream_cap(None) is None
        assert provider_stream_cap({"max_streams": 0}) is None
        assert provider_stream_cap({"max_streams": None}) is None

    def test_garbage_means_no_ceiling_not_a_crash(self):
        assert provider_stream_cap({"max_streams": "eight"}) is None
        assert provider_stream_cap({"max_streams": -4}) is None


# ── the counter is per provider, across profiles ─────────────────────────────

class TestStreamsActiveForProvider:
    def test_counts_across_profiles(self):
        """Two profiles sharing one upstream both spend its capacity."""
        in_flight.begin("l1", "m", "sparks", stream=True)
        in_flight.begin("l2", "m", "sparks", stream=True)
        in_flight.begin("cron", "m", "cloud", stream=True)
        assert in_flight.streams_active_for_provider("sparks") == 2
        assert in_flight.streams_active_for_provider("cloud") == 1

    def test_non_streaming_is_not_counted(self):
        in_flight.begin("l2", "m", "sparks", stream=False)
        assert in_flight.streams_active_for_provider("sparks") == 0

    def test_entry_follows_the_step_on_the_wire(self):
        """A chain moves its entry as it fails over, so the count matches what the
        provider is actually serving rather than who asked first."""
        t = in_flight.begin("l2", "m", "sparks", stream=True)
        assert in_flight.streams_active_for_provider("sparks") == 1
        in_flight.update(t, provider="cloud", model="m2")
        assert in_flight.streams_active_for_provider("sparks") == 0
        assert in_flight.streams_active_for_provider("cloud") == 1

    def test_profile_cap_and_provider_cap_are_independent(self):
        """Fairness vs capacity: neither count implies the other."""
        in_flight.begin("l1", "m", "sparks", stream=True)
        in_flight.begin("l2", "m", "sparks", stream=True)
        assert in_flight.streams_active("l1") == 1          # one caller
        assert in_flight.streams_active_for_provider("sparks") == 2  # whole resource

    def test_a_request_does_not_count_itself(self):
        """The handler registers a request BEFORE the chain runs, so the request being
        admitted is already in the registry. Counting it against the ceiling makes a
        provider capped at N admit only N-1 — measured live 2026-11-26: cap 2, one stream
        live, the second refused with the gate logging ``on_wire: 2``."""
        mine = in_flight.begin("l2", "m", "sparks", stream=True)
        assert in_flight.streams_active_for_provider("sparks") == 1
        assert in_flight.streams_active_for_provider("sparks", exclude=mine) == 0

    def test_excluding_one_token_still_sees_the_others(self):
        mine = in_flight.begin("l2", "m", "sparks", stream=True)
        in_flight.begin("l1", "m", "sparks", stream=True)
        assert in_flight.streams_active_for_provider("sparks", exclude=mine) == 1


# ── chain integration ────────────────────────────────────────────────────────

@pytest.fixture
def cfg():
    """Two-step chain sharing nothing, built the way the house tests build it."""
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


class TestChainCapacityGate:
    def test_full_provider_falls_over_to_the_next_step(self, cfg):
        """A full LOCAL box must not fail the request when the chain has a cloud step —
        the chain's declared order is the operator's own fallback intent."""
        in_flight.begin("other", "m", "sparks", stream=True)   # sparks is at its cap of 1
        fwd = MagicMock(return_value=({"ok": True}, 200))
        with patch("src.api.request_pipeline.forward_request", fwd):
            body, status, provider, _ = try_chain("l2", cfg.profiles["l2"], _body(), cfg)
        assert status == 200
        assert provider == "cloud", "the capacity-skipped step must not be attempted"
        assert fwd.call_count == 1
        assert fwd.call_args[0][0]["provider"] == "cloud"

    def test_all_steps_at_capacity_raises_503_not_502(self, cfg):
        """Congestion is not a fault. 503 + Retry-After tells the caller to come back;
        a 502 would report the gateway as unhealthy when it is merely full."""
        in_flight.begin("a", "m", "sparks", stream=True)
        in_flight.begin("b", "m", "cloud", stream=True)
        cfg.providers["cloud"]["max_streams"] = 1
        fwd = MagicMock()
        with patch("src.api.request_pipeline.forward_request", fwd):
            with pytest.raises(ProviderAtCapacityError) as ei:
                try_chain("l2", cfg.profiles["l2"], _body(), cfg)
        e = ei.value
        assert e.code == "LCP-5030"
        assert e.status_code == 503
        assert e.retry_after == 5
        assert fwd.call_count == 0, "nothing should reach the wire"

    def test_capacity_skip_is_not_recorded_as_a_provider_failure(self, cfg):
        """A busy provider has not failed: marking it failed would latch a working
        engine degraded/dead for being popular."""
        from src.api.circuit_breaker import get_circuit_breaker
        cb = get_circuit_breaker(cfg)
        cb.record_failure = MagicMock()
        in_flight.begin("other", "m", "sparks", stream=True)
        fwd = MagicMock(return_value=({"ok": True}, 200))
        with patch("src.api.request_pipeline.forward_request", fwd):
            try_chain("l2", cfg.profiles["l2"], _body(), cfg)
        cb.record_failure.assert_not_called()

    def test_non_streaming_is_not_capacity_gated(self, cfg):
        """A non-streaming call does not hold a decode slot, and applying the cap to it
        would turn a first-byte budget into a total-request failure."""
        in_flight.begin("other", "m", "sparks", stream=True)
        fwd = MagicMock(return_value=({"ok": True}, 200))
        with patch("src.api.request_pipeline.forward_request", fwd):
            body, status, provider, _ = try_chain("l2", cfg.profiles["l2"],
                                                  _body(stream=False), cfg)
        assert status == 200
        assert provider == "sparks", "non-streaming keeps using the primary step"

    def test_undeclared_capacity_never_gates(self, cfg):
        """With no max_streams declared the provider is never gated — the guard is opt-in,
        which is what keeps the feature agnostic to the deployment."""
        del cfg.providers["sparks"]["max_streams"]
        for _ in range(5):
            in_flight.begin("other", "m", "sparks", stream=True)
        fwd = MagicMock(return_value=({"ok": True}, 200))
        with patch("src.api.request_pipeline.forward_request", fwd):
            body, status, provider, _ = try_chain("l2", cfg.profiles["l2"], _body(), cfg)
        assert provider == "sparks"

    def test_cap_two_admits_two_not_one(self, cfg):
        """End-to-end of the self-count bug: with cap 2 and one request already registered
        (its own), the chain must still admit. Before the fix the request counted itself
        and only one of two slots was usable."""
        cfg.providers["sparks"]["max_streams"] = 2
        # The caller's own in-flight entry — as the handler creates it before try_chain.
        mine = in_flight.begin("l2", "m1", "sparks", stream=True)
        fwd = MagicMock(return_value=({"ok": True}, 200))
        with patch("src.api.request_pipeline.forward_request", fwd):
            body, status, provider, _ = try_chain("l2", cfg.profiles["l2"], _body(), cfg,
                                                  self_token=mine)
        assert status == 200, "a request must not be refused by counting itself"
        assert provider == "sparks"

    def test_cap_two_refuses_the_third(self, cfg):
        """...and it still refuses once the ceiling is genuinely reached."""
        cfg.providers["sparks"]["max_streams"] = 2
        in_flight.begin("l1", "m1", "sparks", stream=True)
        in_flight.begin("career", "m1", "sparks", stream=True)
        mine = in_flight.begin("l2", "m1", "sparks", stream=True)
        fwd = MagicMock(return_value=({"ok": True}, 200))
        with patch("src.api.request_pipeline.forward_request", fwd), \
             patch("src.api.request_pipeline.resolve_service",
                   return_value=MagicMock(is_enabled=lambda *a: False)):
            # Only the sparks step in this profile, so a full provider must 503.
            cfg.profiles["l2"]["chain"] = cfg.profiles["l2"]["chain"][:1]
            with pytest.raises(ProviderAtCapacityError):
                try_chain("l2", cfg.profiles["l2"], _body(), cfg, self_token=mine)

    def test_router_grown_chain_still_reports_capacity_not_failure(self, cfg):
        """The router can return a DIFFERENT number of steps than the profile declared.
        ``chain_len`` must therefore be re-read after reordering, or a one-step chain that
        the router expanded compares ``capacity_skipped`` against a stale length and falls
        through to a 502. Found by the 2026-11-26 live-fire: cap 2, all steps full, and the
        caller got LCP-3001/502 instead of LCP-5030/503."""
        in_flight.begin("a", "m", "sparks", stream=True)   # sparks at its cap of 1

        grown = [  # one declared step, two walked steps
            {"provider": "sparks", "model": "m1"},
            {"provider": "sparks", "model": "m1"},
        ]
        router = MagicMock()
        router.is_enabled.return_value = True
        router.select_step.return_value = grown
        with patch("src.api.request_pipeline.resolve_service", return_value=router), \
             patch("src.api.request_pipeline.forward_request", MagicMock()) as fwd:
            with pytest.raises(ProviderAtCapacityError) as ei:
                try_chain("l2", cfg.profiles["l2"], _body(), cfg)
        assert ei.value.status_code == 503
        assert ei.value.code == "LCP-5030"
        assert fwd.call_count == 0


# ── handler contract: 503 + Retry-After reaches the client ───────────────────

import os.path as _osp  # noqa: E402
import sys  # noqa: E402

sys.path.insert(0, _osp.dirname(_osp.dirname(_osp.abspath(__file__))))

from src.server import LCPHandler  # noqa: E402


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


def _wire_handler(h, body):
    """Same harness as test_stream_lifecycle: class-level config + a JSON body."""
    body_bytes = json.dumps(body).encode()
    h.rfile.read = MagicMock(return_value=body_bytes)
    h.headers = {"Content-Length": str(len(body_bytes))}
    LCPHandler.config = MagicMock()
    LCPHandler.config.get_profile = MagicMock(return_value={
        "chain": [{"provider": "test", "model": "test-model", "base_url": "http://t"}],
        "forbidden_tools": [],
        "auth_required": False,
    })
    LCPHandler.config.profiles = {"l2": {"chain": [], "forbidden_tools": []}}
    LCPHandler.config.providers = {"test": {"base_url": "http://t"}}
    LCPHandler.config.get_pricing = MagicMock(return_value=None)
    return h


class TestHandlerAtCapacityContract:
    def test_at_capacity_error_carries_retry_after(self, temp_db):
        h = _wire_handler(_TestHandler(engine=temp_db),
                          {"messages": [{"role": "user", "content": "hi"}],
                           "stream": True})
        with patch("src.server.handler.try_chain",
                   side_effect=ProviderAtCapacityError("all at capacity")), \
             patch("src.server.handler.get_prompt_cache") as mock_cache, \
             patch("src.server.handler.record_cost"):
            mock_cache.return_value.get.return_value = None
            h.do_POST()

        statuses = [c.args[0] for c in h.send_response.call_args_list]
        assert 503 in statuses, f"expected a 503, got {statuses}"
        header_pairs = [c.args for c in h.send_header.call_args_list]
        assert ("Retry-After", "5") in header_pairs, (
            f"Retry-After must reach the client; headers were {header_pairs}"
        )


# ── admission waits on the provider's own estimate (CUR-392 step 4) ──────────

class TestCapacityWait:
    """Being at the ceiling is not the same fact as "cannot serve this soon".

    The provider in front of the box measures its own queue; when that
    measurement says a slot frees in a moment, waiting beats failing over —
    failing over pays a cold prefill somewhere else. When the measurement says
    otherwise (a free lane, memory pressure, no measurement at all) the old
    skip stands, because a wait that cannot help is 30 s stolen from a caller.
    """

    def test_a_freed_slot_is_taken_instead_of_failing_over(self, cfg):
        from src.api import capacity
        import threading

        holder = in_flight.begin("other", "m", "sparks", stream=True)
        threading.Timer(0.3, lambda: in_flight.end(holder)).start()
        doc = {"ok": True, "estimated_wait_seconds": 5, "memory_pressure_observed": 0,
               "engine": {"avg_request_seconds": 5}}
        fwd = MagicMock(return_value=({"ok": True}, 200))
        with patch("src.api.capacity.read", return_value=doc), \
             patch("src.api.request_pipeline.forward_request", fwd):
            body, status, provider, _ = try_chain("l2", cfg.profiles["l2"], _body(), cfg)
        assert status == 200
        assert provider == "sparks", "the wait must land on the step it waited for"
        assert fwd.call_args[0][0]["provider"] == "sparks"

    def test_memory_pressure_never_waits(self, cfg):
        """A queue adds memory pressure; it cannot relieve it. Fail over at once."""
        doc = {"ok": True, "estimated_wait_seconds": 60, "memory_pressure_observed": 4,
               "engine": {"avg_request_seconds": 30}}
        in_flight.begin("other", "m", "sparks", stream=True)
        fwd = MagicMock(return_value=({"ok": True}, 200))
        import time as _t
        t0 = _t.time()
        with patch("src.api.capacity.read", return_value=doc), \
             patch("src.api.request_pipeline.forward_request", fwd):
            body, status, provider, _ = try_chain("l2", cfg.profiles["l2"], _body(), cfg)
        assert _t.time() - t0 < 1.0, "no wait is permitted under measured pressure"
        assert provider == "cloud"

    def test_configured_zero_wait_spills_to_the_next_step_at_once(self, cfg):
        """``capacity_wait_s: 0`` — the operator's statement is "never park at
        this ceiling"; the overflow goes to the next chain step immediately,
        whatever the relay measures (here a 29 s mean / 76 s p90 would otherwise
        have parked the caller up to the 30 s cap)."""
        import time as _t
        cfg.providers["sparks"]["capacity_wait_s"] = 0
        in_flight.begin("other", "m", "sparks", stream=True)
        doc = {"ok": True, "estimated_wait_seconds": 25, "memory_pressure_observed": 0,
               "engine": {"avg_request_seconds": 29, "service_seconds_p90": 75.9}}
        fwd = MagicMock(return_value=({"ok": True}, 200))
        t0 = _t.time()
        with patch("src.api.capacity.read", return_value=doc), \
             patch("src.api.request_pipeline.forward_request", fwd):
            body, status, provider, _ = try_chain("l2", cfg.profiles["l2"], _body(), cfg)
        assert _t.time() - t0 < 0.5, "configured 0 s must not wait"
        assert provider == "cloud"

    def test_an_expired_wait_fails_over(self, cfg):
        doc = {"ok": True, "estimated_wait_seconds": 0.5, "memory_pressure_observed": 0,
               "engine": {"avg_request_seconds": 0.5}}
        in_flight.begin("other", "m", "sparks", stream=True)   # never released
        fwd = MagicMock(return_value=({"ok": True}, 200))
        with patch("src.api.capacity.read", return_value=doc), \
             patch("src.api.request_pipeline.forward_request", fwd):
            body, status, provider, _ = try_chain("l2", cfg.profiles["l2"], _body(), cfg)
        assert provider == "cloud"

    def test_waiting_is_counted_by_outcome(self, cfg):
        from src.api import capacity
        capacity._COUNTS.clear()
        capacity._ADMITTED.clear()
        doc = {"ok": True, "estimated_wait_seconds": 0.3, "memory_pressure_observed": 0,
               "engine": {"avg_request_seconds": 0.3}}
        in_flight.begin("other", "m", "sparks", stream=True)
        fwd = MagicMock(return_value=({"ok": True}, 200))
        with patch("src.api.capacity.read", return_value=doc), \
             patch("src.api.request_pipeline.forward_request", fwd):
            try_chain("l2", cfg.profiles["l2"], _body(), cfg)
        out = "\n".join(capacity.metric_lines())
        assert 'provider="sparks",outcome="exhausted"' in out
        assert 'lcp_capacity_waited_seconds_total{provider="sparks"}' not in out
