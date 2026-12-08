"""CUR-412: one evaluator, and the dedup is a state transition, not a timer.

TWO DEFECTS
-----------
1. **Two evaluators.** `febcdaf` collapsed the alert *store*, but two independent
   consumers still evaluated `alert_thresholds` themselves:

     - in-process: `cost_cache.py::_evaluate_credit_alerts` — the authoritative
       one, running once per scrape pass against one cache snapshot
     - external: `lcp-alert-watch.py` — a cron that re-derived the same
       thresholds from `/api/alerts/thresholds` and re-read the same plugin
       payloads, on a different clock

   One store, two evaluators means they can disagree about the same provider at
   the same moment, and nothing notices. The cron must CONSUME the in-process
   decision (`/api/alerts/active`), never recompute it.

2. **A timer masquerading as dedup.** `alert_manager._cooldown_seconds = 300`
   suppressed any re-fire inside five minutes. But the flag it stood in for is
   "is this alert open?", not "was it announced recently?" — so a provider that
   drained, was topped up, and drained again inside the window produced ONE
   alert: the second, real transition was swallowed.

WHAT IS LOCKED HERE
-------------------
- `fire()` dedups on breach STATE: an open alert absorbs the re-raise, a
  resolved one lets the next breach fire immediately.
- breach → healthy → breach yields exactly two fired alerts, at any speed.
- the same breach reported twice yields one.
- `/api/alerts/active` reads the store, so a consumer cannot mistake "restarted"
  for "recovered".
"""

from __future__ import annotations

import time

import pytest

from src.api.alert_manager import AlertManager, get_session


@pytest.fixture()
def am():
    """A manager with the credit rule enabled — the path under test."""
    mgr = AlertManager()
    mgr.update_config({
        "enabled": True,
        "cooldown_seconds": 300,
        "rules": {"credit_low": {"enabled": True, "min_severity": "info"}},
    })
    return mgr


def _manager(engine):
    mgr = AlertManager(engine=engine)
    mgr.update_config({
        "enabled": True,
        "cooldown_seconds": 300,
        "rules": {"credit_low": {"enabled": True, "min_severity": "info"}},
    })
    return mgr


def _fire(am, key="credit:deepseek:balance"):
    return am.fire(
        rule="credit_low", severity="warning",
        title="deepseek: account balance warning",
        message="deepseek reports account balance 1.50 USD",
        dedup_key=key,
    )


# ── the transition, not the timer ──────────────────────────────────────────
def test_same_breach_twice_fires_once(am):
    """An open alert absorbs its own re-raise — this is what dedup is for."""
    assert _fire(am) is not None
    assert _fire(am) is None, "the same open breach fired twice"


def test_breach_healthy_breach_yields_exactly_two(am):
    """The headline requirement: 2 transitions, so 2 alerts — inside 5 minutes.

    Under the old 300-second timer the second breach was suppressed because the
    clock, not the state, decided. No sleeping here: the whole cycle happens
    instantly, which is exactly the case the timer got wrong.
    """
    first = _fire(am)
    assert first is not None

    # healthy: the provider was topped up, so the alert resolves
    assert am.resolve("credit:deepseek:balance") is True

    # breach again, immediately — 0 seconds later
    second = _fire(am)
    assert second is not None, (
        "a breach after a resolve was suppressed by the cooldown timer; dedup "
        "must key on breach state, not elapsed time (CUR-412)")
    assert second["dedup_key"] == first["dedup_key"]

    # breach -> healthy -> breach is exactly two alerts, and a third re-raise of
    # the still-open second breach adds nothing.
    assert _fire(am) is None


def test_transitions_are_counted_not_wall_clock(am):
    """Three cycles in the same millisecond yield three alerts."""
    fired = 0
    for _ in range(3):
        if _fire(am) is not None:
            fired += 1
        am.resolve("credit:deepseek:balance")
    assert fired == 3


def test_open_alert_does_not_reannounce_within_a_pass(am):
    """A scrape pass that re-raises every few seconds must stay at one row."""
    assert _fire(am) is not None
    for _ in range(10):
        assert _fire(am) is None


# ── /api/alerts/active must read the store ─────────────────────────────────
def test_active_alerts_reads_the_store_not_the_memory_cache():
    """With an engine bound, a restart must not look like a recovery.

    The in-memory map is empty after a restart; if `get_active_alerts()` read
    only that, the provider watch would see "nothing firing" and announce a
    recovery for an alert that is still open in the DB.
    """
    from sqlalchemy import create_engine
    from src.api.models import Base

    engine = create_engine("sqlite://", future=True)
    Base.metadata.create_all(engine)

    am = _manager(engine)
    assert _fire(am) is not None
    assert len(am.get_active_alerts()) == 1

    # Simulate a process restart: a new manager over the same engine, with an
    # empty in-memory map.
    reborn = _manager(engine)
    assert reborn._active_alerts == {}
    active = reborn.get_active_alerts()
    assert len(active) == 1, (
        "get_active_alerts() read only the in-memory map; a restart makes an "
        "open alert invisible to its consumers (CUR-412)")
    assert active[0]["dedup_key"] == "credit:deepseek:balance"


def test_resolve_then_active_is_empty():
    """Resolve is observable through the same read."""
    from sqlalchemy import create_engine
    from src.api.models import Base

    engine = create_engine("sqlite://", future=True)
    Base.metadata.create_all(engine)
    am = _manager(engine)
    _fire(am)
    assert len(am.get_active_alerts()) == 1
    am.resolve("credit:deepseek:balance")
    assert am.get_active_alerts() == []


# ── one evaluator: the cron must not recompute thresholds ──────────────────
def test_watch_script_does_not_reimplement_the_threshold_evaluation():
    """The provider watch must consume LCP's decision, not derive its own.

    Guards the structural half of CUR-412: it is fine for the watch to hold the
    built-in defaults it falls back to when LCP is unreachable, but it must not
    carry a second copy of the window->(direction, warn, critical) policy table
    AND run its own comparison loop over plugin payloads.
    """
    import os
    from pathlib import Path

    candidates = [
        os.environ.get("LCP_ALERT_WATCH"),
        str(Path.home() / ".hermes" / "profiles" / "homelab-expert-l2"
            / "scripts" / "lcp-alert-watch.py"),
    ]
    script = next((Path(c) for c in candidates if c and Path(c).exists()), None)
    if script is None:
        pytest.skip("provider watch not present on this host")
    src = script.read_text(encoding="utf-8")

    # It must read the in-process decisions.
    assert "/api/alerts/active" in src, (
        "the provider watch does not read /api/alerts/active, so it must be "
        "re-deriving the credit decisions itself — two evaluators (CUR-412)")

    # And it must NOT still carry its own floor table + comparison.
    assert "CREDIT_POLICY" not in src, (
        "the provider watch still carries a local window->floor policy table; "
        "the floors belong to LCP's alert_thresholds (CUR-412)")
    assert '"/api/alerts/thresholds"' not in src.replace(
        "`/api/alerts/thresholds`", ""), (
        "the provider watch still fetches /api/alerts/thresholds, which only "
        "makes sense if it is evaluating them itself (CUR-412)")
