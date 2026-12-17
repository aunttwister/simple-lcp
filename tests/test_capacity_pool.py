"""CUR-392 step 4: admission at a provider's ceiling uses the provider's own numbers.

The behaviour that matters is the NEGATIVE one. Before this, a step at its
declared ``max_streams`` was skipped immediately and the chain failed over. Now
it waits — but only when the provider actually measured something that says
waiting helps. Every test below is a reason NOT to wait, because a wrong "yes"
parks a caller for up to 30 s on a box that is out of memory or has no idea how
long its queue is.

Nothing here touches a network: ``capacity.read`` is exercised through a stubbed
opener, so the tests prove the parsing and the decision, and a broken endpoint is
proven to be indistinguishable from an absent one.
"""

from __future__ import annotations

import io
import json

import pytest

from src.api import capacity


@pytest.fixture(autouse=True)
def _clean():
    capacity.reset()
    capacity._COUNTS.clear()
    capacity._ADMITTED.clear()
    yield
    capacity.reset()


def _serve(monkeypatch, doc: dict | None, status: int = 200):
    """Make every capacity read answer `doc` (or fail) without a socket."""

    class _Resp(io.BytesIO):
        def __init__(self, payload: bytes):
            super().__init__(payload)
            self.status = status

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _fake_urlopen(req, timeout=None):
        if doc is None:
            raise OSError("connection refused")
        return _Resp(json.dumps(doc).encode())

    monkeypatch.setattr(capacity.urllib.request, "urlopen", _fake_urlopen)


def test_capacity_url_is_derived_from_the_provider_base_it_already_trusts():
    assert capacity.capacity_url("http://192.168.1.107:18301/v1") == \
        "http://192.168.1.107:18301/v1/capacity"
    assert capacity.capacity_url("http://host:18301/v1/") == \
        "http://host:18301/v1/capacity"
    assert capacity.capacity_url("https://api.example.com") == \
        "https://api.example.com/v1/capacity"
    assert capacity.capacity_url("") is None
    assert capacity.capacity_url("not a url") is None


def test_a_queued_engine_yields_its_estimate(monkeypatch):
    _serve(monkeypatch, {
        "ok": True,
        "estimated_wait_seconds": 25,
        "memory_pressure_observed": 0,
        "engine": {"avg_request_seconds": 12},
    })
    assert capacity.wait_budget("http://relay:18301/v1") == 25
    assert capacity.budget_and_reason("http://relay:18301/v1") == (25, "queue")


def test_a_free_lane_does_not_cancel_the_wait(monkeypatch):
    """A free LANE is not a free ADMISSION.

    Measured on the Spark 2026-12-07: with --max-inflight 4 and 8 lanes, two of
    six concurrent streams were refused 429 while the engine reported 8 of 8
    lanes free. This function is only consulted when the gateway is already at
    its own ceiling, so work IS in flight and one measured service time is the
    honest wait — trusting the lane gauge reproduces the skip this replaces.
    """
    _serve(monkeypatch, {"ok": True, "estimated_wait_seconds": 0,
                         "memory_pressure_observed": 0,
                         "engine": {"avg_request_seconds": 1.9, "lanes": {"free": 8}}})
    budget, why = capacity.budget_and_reason("http://relay:18301/v1")
    assert budget == 1.9
    assert why == "in_flight"


def test_memory_pressure_is_never_queued(monkeypatch):
    """A queue adds memory pressure; it cannot relieve it. Fail over instead."""
    _serve(monkeypatch, {"ok": True, "estimated_wait_seconds": 90,
                         "memory_pressure_observed": 3,
                         "engine": {"avg_request_seconds": 30}})
    budget, why = capacity.budget_and_reason("http://relay:18301/v1")
    assert budget == 0
    assert why == "memory_pressure"


def test_no_capacity_endpoint_is_todays_behaviour(monkeypatch):
    _serve(monkeypatch, None)  # every cloud provider looks like this
    assert capacity.wait_budget("https://api.openai.com/v1") == 0
    assert capacity.budget_and_reason("https://api.openai.com/v1")[1] == "no_capacity_endpoint"


def test_an_unmeasured_engine_is_unknown_not_a_small_wait(monkeypatch):
    _serve(monkeypatch, {"ok": True, "estimated_wait_seconds": None,
                         "memory_pressure_observed": 0, "engine": {}})
    budget, why = capacity.budget_and_reason("http://relay:18301/v1")
    assert budget == 0
    assert why == "no_service_time"


def test_one_measured_service_time_is_a_defensible_wait(monkeypatch):
    _serve(monkeypatch, {"ok": True, "estimated_wait_seconds": None,
                         "memory_pressure_observed": 0,
                         "engine": {"avg_request_seconds": 4}})
    assert capacity.budget_and_reason("http://relay:18301/v1") == (4, "in_flight")


def test_the_wait_is_capped(monkeypatch):
    _serve(monkeypatch, {"ok": True, "estimated_wait_seconds": 900,
                         "memory_pressure_observed": 0,
                         "engine": {"avg_request_seconds": 30}})
    assert capacity.wait_budget("http://relay:18301/v1") == capacity.MAX_WAIT_S


def test_the_budget_never_undercuts_one_service_time(monkeypatch):
    _serve(monkeypatch, {"ok": True, "estimated_wait_seconds": 2,
                         "memory_pressure_observed": 0,
                         "engine": {"avg_request_seconds": 11}})
    assert capacity.wait_budget("http://relay:18301/v1") == 11


def test_readings_are_cached_per_origin(monkeypatch):
    calls = {"n": 0}

    class _Resp(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _counting(req, timeout=None):
        calls["n"] += 1
        return _Resp(json.dumps({"estimated_wait_seconds": 0}).encode())

    monkeypatch.setattr(capacity.urllib.request, "urlopen", _counting)
    for _ in range(4):
        capacity.read("http://relay:18301/v1")
    assert calls["n"] == 1, "a chain of steps behind one relay must share a snapshot"


def test_an_explicit_capacity_wait_overrides_the_measurement(monkeypatch):
    """``providers.<name>.capacity_wait_s`` is the operator's own wait budget.

    The measured derivation stays the default; the override exists so a local box
    can be told to spill its overflow to the next chain step at once instead of
    parking callers for the relay's p90 (still capped at MAX_WAIT_S).
    """
    assert capacity.configured_wait({"capacity_wait_s": 0}) == 0.0
    assert capacity.configured_wait({"capacity_wait_s": "0"}) == 0.0
    assert capacity.configured_wait({"capacity_wait_s": 3}) == 3.0
    assert capacity.configured_wait({"capacity_wait_s": "2.5"}) == 2.5
    assert capacity.configured_wait({"capacity_wait_s": 300}) == capacity.MAX_WAIT_S
    for absent in ({"capacity_wait_s": None}, {"capacity_wait_s": ""}, {},
                   None, {"capacity_wait_s": "soon"}, {"capacity_wait_s": -1}):
        assert capacity.configured_wait(absent) is None, absent


def test_metrics_split_the_outcomes(monkeypatch):
    capacity.note("local-sparks", "admitted", 1.5)
    capacity.note("local-sparks", "exhausted", 30.0)
    capacity.note("local-sparks", "skipped:memory_pressure")
    capacity.note("deepseek", "skipped:no_capacity_endpoint")
    out = "\n".join(capacity.metric_lines())
    assert 'lcp_capacity_waits_total{provider="local-sparks",outcome="admitted"} 1' in out
    assert 'lcp_capacity_waits_total{provider="local-sparks",outcome="exhausted"} 1' in out
    assert 'outcome="skipped:memory_pressure"' in out
    assert 'lcp_capacity_waited_seconds_total{provider="local-sparks"} 1.500' in out


def test_the_tail_beats_the_mean_when_both_are_published(monkeypatch):
    """Measured on the Spark 2026-12-07: mean 2.3 s, p90 near 5 s.

    A budget built on the mean expired while the slots were still held, and the
    caller failed over — five times in one six-request burst. The tail is the
    number a waiting caller needs.
    """
    _serve(monkeypatch, {"ok": True, "estimated_wait_seconds": 2.3,
                         "memory_pressure_observed": 0,
                         "engine": {"avg_request_seconds": 2.3,
                                    "service_seconds_p90": 4.8}})
    assert capacity.budget_and_reason("http://relay:18301/v1") == (4.8, "queue")


def test_the_mean_is_used_only_when_the_tail_is_absent(monkeypatch):
    _serve(monkeypatch, {"ok": True, "estimated_wait_seconds": None,
                         "memory_pressure_observed": 0,
                         "engine": {"avg_request_seconds": 7}})
    assert capacity.budget_and_reason("http://relay:18301/v1") == (7, "in_flight")
