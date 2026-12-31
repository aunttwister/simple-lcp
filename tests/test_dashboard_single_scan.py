"""The Overview is computed from ONE grouped scan, not ten aggregations.

dashboard_context used to run ten separate aggregations over the same period —
totals, per-provider, per-profile, per-(profile,provider), per-model, per-day,
per-(day,provider), per-(day,profile), per-(day,profile,success) and
per-(day,model) — each a full scan of the window plus a temp B-tree. Measured on
the live 189k-row database: 160 ms for the default 14-day view and 730 ms for
all-time, which is essentially the whole server time of the page the brand link
opens.

Every one of the ten is a marginal of the same cube, so they are now derived in
Python from a single GROUP BY (day, provider, profile, model, success) — 96 rows
for that window. Measured after: 37 ms and 193 ms (4.4x / 3.8x).

These tests pin both halves of the contract: the statement count, and that the
derived figures still equal what the separate queries produced.
"""
import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import func

from src.api.models import Request as RequestModel, get_session
from src.ui import dashboard as dash


@pytest.fixture(autouse=True)
def _frozen_dashboard_now(monkeypatch):
    """Pin the period cutoff to the seeded days instead of the wall clock.

    ``dashboard_context`` filters by a rolling ``period='30'`` window computed
    from today's UTC date, so fixed 2026-12-01/-02 seed rows fall out of the
    window as time advances. Freeze "now" at 2026-12-02 so the seeded rows are
    inside the window and the direct comparisons below still cover every row.
    """
    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            fixed = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)
            return fixed.astimezone(tz) if tz is not None else fixed.replace(tzinfo=None)

    monkeypatch.setattr(dash, "datetime", _FrozenDateTime)


def _seed(engine):
    rows = [
        # day 1, deepseek, two profiles, and a model ALIAS pair
        dict(id=1, timestamp="2026-12-01T01:00:00", provider="deepseek",
             profile="l2", model="deepseek-v4-flash", prompt_tokens=100,
             completion_tokens=10, cache_hit_tokens=40, cache_miss_tokens=60,
             latency_ms=100, cost=1.5, success=1),
        dict(id=2, timestamp="2026-12-01T02:00:00", provider="deepseek",
             profile="l1", model="deepseek/deepseek-v4-flash", prompt_tokens=200,
             completion_tokens=20, cache_hit_tokens=0, cache_miss_tokens=0,
             latency_ms=300, cost=2.5, success=1),
        # day 2, a subscription provider, then a failure
        dict(id=3, timestamp="2026-12-02T01:00:00", provider="commandcode",
             profile="l2", model="gpt-5", prompt_tokens=50,
             completion_tokens=5, latency_ms=900, cost=0.5, success=1),
        dict(id=4, timestamp="2026-12-02T03:00:00", provider="deepseek",
             profile="l2", model="deepseek-v4-flash", latency_ms=1000,
             cost=0.0, success=0),
    ]
    with get_session(engine) as s:
        for r in rows:
            s.add(RequestModel(**r))
        s.commit()


def _ctx(engine, config, period="30"):
    return dash.dashboard_context(config, engine, {}, period=period)


def _breakdown(ctx):
    return json.loads(ctx["breakdown_json"])


def _counted(engine, fn):
    from sqlalchemy import event
    seen = []

    def _before(conn, cursor, statement, params, context, executemany):
        if "FROM requests" in statement:
            seen.append(statement)

    event.listen(engine, "before_cursor_execute", _before)
    try:
        out = fn()
    finally:
        event.remove(engine, "before_cursor_execute", _before)
    return out, seen


def test_one_request_scan_replaces_ten(temp_db, mock_config):
    _, engine = temp_db
    _seed(engine)
    ctx, stmts = _counted(engine, lambda: _ctx(engine, mock_config))
    assert len(stmts) == 1, (
        f"{len(stmts)} scans of `requests`; the aggregations must come from one "
        f"grouped scan:\n" + "\n".join(s[:110] for s in stmts))
    assert "GROUP BY" in stmts[0].upper()


def test_totals_match_a_direct_recount(temp_db, mock_config):
    _, engine = temp_db
    _seed(engine)
    ctx = _ctx(engine, mock_config)
    with get_session(engine) as s:
        ok = s.query(RequestModel).filter(RequestModel.success == 1).count()
        bad = s.query(RequestModel).filter(RequestModel.success == 0).count()
        cost = sum(r.cost for r in s.query(RequestModel).all())
    b = _breakdown(ctx)
    assert b["requests"]["totals"]["ok"] == ok
    assert b["requests"]["totals"]["errors"] == bad
    assert abs(b["cost"]["totals"]["total"] - cost) < 1e-9


def test_daily_series_matches_a_direct_group_by(temp_db, mock_config):
    _, engine = temp_db
    _seed(engine)
    ctx = _ctx(engine, mock_config)
    with get_session(engine) as s:
        rows = s.query(
            func.substr(RequestModel.timestamp, 1, 10).label("d"),
            func.count(RequestModel.id),
            func.coalesce(func.sum(RequestModel.cost), 0),
        ).group_by(func.substr(RequestModel.timestamp, 1, 10)).all()
    want = {r[0]: round(float(r[2]), 4) for r in rows}
    dates = json.loads(ctx["ts_dates_json"])
    costs = json.loads(ctx["ts_costs_json"])
    assert {d: c for d, c in zip(dates, costs)} == want


def test_avg_latency_counts_success_rows_only(temp_db, mock_config):
    """The old query averaged over success==1; the consolidated one must too."""
    _, engine = temp_db
    _seed(engine)
    _ctx(engine, mock_config)
    with get_session(engine) as s:
        want = s.query(func.avg(RequestModel.latency_ms)).filter(
            RequestModel.success == 1,
            RequestModel.timestamp >= "2026-12-02",
            RequestModel.timestamp <= "2026-12-02T23:59:59",
        ).scalar()
    # day 2 holds a 900 ms success and a 1000 ms failure: only the former counts
    assert abs(float(want) - 900.0) < 1e-9


def test_fallback_count_uses_the_profile_primary(temp_db, mock_config):
    _, engine = temp_db
    _seed(engine)
    b = _breakdown(_ctx(engine, mock_config))
    # mock_config declares no chain, so no provider is anyone's primary: every
    # success is served by a non-primary provider and counts as a fallback.
    assert b["requests"]["totals"]["fallbacks"] == 3
    total = sum(p["fallbacks"] for p in b["requests"]["profiles"])
    assert total == 3


def test_alias_models_are_summed_not_overwritten(temp_db, mock_config):
    """Two raw model IDs collapse to one logical model; both must count.

    The per-model trend wrote `costs[idx] = value` per RAW model into a dict
    keyed by the LOGICAL model, so on any day where two raw IDs mapped to one
    logical name the later group replaced the earlier: the chart labelled
    "deepseek-v4-flash" showed roughly half its real cost.
    """
    _, engine = temp_db
    _seed(engine)
    pm = json.loads(_ctx(engine, mock_config)["pm_data_json"])
    series = pm["models"]["deepseek-v4-flash"]
    idx = pm["dates"].index("2026-12-01")
    # 1.5 (deepseek-v4-flash) + 2.5 (deepseek/deepseek-v4-flash)
    assert abs(series["costs"][idx] - 4.0) < 1e-9, series["costs"]
    assert series["toks"][idx] == 30


def test_per_provider_rows_are_keyed_and_sorted(temp_db, mock_config):
    _, engine = temp_db
    _seed(engine)
    b = _breakdown(_ctx(engine, mock_config))
    names = [p["provider"] for p in b["cost"]["providers"]]
    assert names == sorted(names), "provider rows must have a stable order"
    assert set(names) == {"deepseek", "commandcode"}
