"""The failure counter that makes attribution regression visible.

The ledger names the provider now. A ledger is queried by hand; an alert needs a
series. Without `lcp_failures_total{provider}`, a NEW failure path that forgets
to attribute is silent — the fix rots exactly the way the original defect did.
"""

from __future__ import annotations

from src.api import failure_stats


def test_counts_by_attributed_provider():
    failure_stats.reset()
    failure_stats.note("gemini-sub")
    failure_stats.note("gemini-sub")
    failure_stats.note("deepseek")
    snap = failure_stats.snapshot()
    assert snap["gemini-sub"] == 2
    assert snap["deepseek"] == 1
    failure_stats.reset()


def test_missing_attribution_is_its_own_visible_label():
    # "unknown" is deliberately a real label, not a hole: it is the value that
    # says "could not attribute", and a steady rate of it is the alarm.
    failure_stats.reset()
    failure_stats.note(None)
    failure_stats.note("")
    failure_stats.note("   ")
    assert failure_stats.snapshot() == {"unknown": 3}
    failure_stats.reset()


def test_metric_lines_render_valid_prometheus_text():
    failure_stats.reset()
    failure_stats.note("local-sparks")
    failure_stats.note(None)
    body = "\n".join(failure_stats.metric_lines())
    assert "# TYPE lcp_failures_total counter" in body
    assert 'lcp_failures_total{provider="local-sparks"} 1' in body
    assert 'lcp_failures_total{provider="unknown"} 1' in body
    failure_stats.reset()


def test_attribution_counts_as_a_side_effect():
    """The counter is incremented where the name is RESOLVED.

    That placement is the point: every terminal failure passes through
    `_attributed_provider`, so no failure path can be added later without being
    counted, even if whoever adds it forgets this module exists.
    """
    from src.api.exceptions import AllProvidersFailedError
    from src.server.handler import _attributed_provider

    failure_stats.reset()
    _attributed_provider(AllProvidersFailedError("x", provider="gemini-sub"))
    _attributed_provider(AllProvidersFailedError("y"))  # no attribution
    assert failure_stats.snapshot() == {"gemini-sub": 1, "unknown": 1}
    failure_stats.reset()
