"""CUR-391 Part 1 regression tests: the engine's concurrency refusal is CONGESTION.

Measured 2026-12-06 against glm53-spark with ``--max-inflight 4``:

    4 admitted (200) · 2 refused (429) in 0.0s
    {"error": {"code": "max_inflight_exceeded",
               "message": "too many model requests in progress;
                           retry after a request finishes"}}

The classification matters more than the status: a FULL provider must not be
latched degraded/dead by the circuit breaker (that stops all traffic to a healthy
box — the 2026-10-27 latch finding) and must not be retried with backoff (the
retry is refused identically). It must advance the chain immediately.
"""

from __future__ import annotations

from src.api import request_pipeline
from src.api.exceptions import (
    ProviderOverCapacityError,
    ProviderRateLimitError,
)

_ENGINE_BODY = (
    '{"error": {"message": "too many model requests in progress; retry after a '
    'request finishes", "type": "rate_limit_error", "param": null, '
    '"code": "max_inflight_exceeded"}}'
)


def test_engine_refusal_is_classified_as_over_capacity():
    assert request_pipeline._is_over_capacity_error(_ENGINE_BODY, 429) is True


def test_classifies_on_the_code_string_alone():
    # A proxy may strip the human message but keep the machine code.
    assert request_pipeline._is_over_capacity_error('{"code":"max_inflight_exceeded"}', 429)


def test_vendor_quota_429_is_not_capacity():
    """A drained subscription is a different thing and must stay a credits/rate error."""
    body = ('{"error": {"code": "insufficient_quota", "type": "insufficient_quota", '
            '"message": "You exceeded your current quota"}}')
    assert request_pipeline._is_over_capacity_error(body, 429) is False


def test_bad_request_is_never_capacity():
    body = '{"error": {"code": "invalid_request_error", "message": "unknown field"}}'
    assert request_pipeline._is_over_capacity_error(body, 400) is False


def test_capacity_error_is_not_retried():
    """call_with_retry must not burn attempts on a refusal that repeats exactly."""
    calls = {"n": 0}

    def always_full():
        calls["n"] += 1
        raise ProviderOverCapacityError("at ceiling")

    try:
        request_pipeline.call_with_retry(
            always_full, {"max_attempts": 3, "backoff_base": 0.01}
        )
    except ProviderOverCapacityError:
        pass
    assert calls["n"] == 1, f"capacity refusal was retried {calls['n']} times"


def test_rate_limit_is_still_retried():
    """Sanity: the pre-existing retry path must be untouched."""
    calls = {"n": 0}

    def limited():
        calls["n"] += 1
        raise ProviderRateLimitError("vendor quota")

    try:
        request_pipeline.call_with_retry(
            limited, {"max_attempts": 3, "backoff_base": 0.01}
        )
    except ProviderRateLimitError:
        pass
    assert calls["n"] == 3


def test_code_and_status_are_lcp_4091():
    e = ProviderOverCapacityError("full")
    assert e.code == "LCP-4091"
    assert e.status_code == 429
    assert getattr(e, "retry_after", None) == 15


def test_capacity_terminal_compares_attempted_not_chain_len():
    """A breaker-open head must not turn a capped tail into "all providers failed".

    Live regression (cron lane, 2026-12-06 12:41): chain = [dead commandcode
    (breaker open, skipped), local-sparks (engine at --max-inflight 4)]. The
    only step tried refused for capacity, but ``over_capacity == chain_len``
    (1 == 2) was false, so the lane 502'd ``all_providers_failed`` at ~12/min
    instead of answering 429 + Retry-After.
    """
    import inspect
    src = inspect.getsource(request_pipeline.try_chain)
    assert "if over_capacity and over_capacity == attempted:" in src
    assert "if over_capacity and over_capacity == chain_len:" not in src
