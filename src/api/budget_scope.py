"""Budget scoping — what a budget is measured against, in what unit, over what window.

Why this module exists
----------------------
A budget used to be a counter: ``budgets.current_spend`` was incremented by each
request's cost and never reset. Two consequences, both measured on the live box
2026-12-05:

* ``period`` was decorative. ``'monthly'`` was stored and echoed by the API, but
  nothing anywhere reset the counter, so a monthly budget behaved as a lifetime
  budget.
* once the counter crossed the cap the row flipped to ``status='exceeded'`` and
  ``_check_budget_block`` (which matches ``active`` *or* ``exceeded``) kept
  blocking that profile for ever. An unattended agent would stop dead on the day
  its cap was reached and never come back.

So spend is now a QUESTION asked of a source of truth instead of a number carried
alongside it:

* a **USD** budget asks the request ledger: ``SUM(requests.cost)`` over the window,
  filtered by whatever the budget is scoped to;
* a **PCT** budget asks the vendor: how much of its own allowance window the
  account has used, as the cost plugin last reported it.

Both are read at decision time, so neither can drift from what it describes, and
``period='monthly'`` resets by the calendar instead of by a job that nobody wrote.
"Exceeded" is derived, never sticky.

Units
-----
The two kinds of provider need two kinds of cap, and confusing them is how an
operator ends up capping the wrong thing:

* ``usd`` — the vendor bills per token (deepseek, gemini-api). The cap is money and
  the ledger is the evidence.
* ``pct`` — the vendor sells an allowance window (opencode, commandcode,
  gemini-sub). The cap is a share of that window — "stop when the 5-hour window is
  85% gone" — and the vendor's own reported percentage is the evidence, not a
  dollars figure LCP would have to invent. A subscription's tokens have no
  per-token price, so a USD cap on it would be fiction.

Scope
-----
A budget may be scoped by any combination of ``profile``, ``key_id`` and
``provider``; a NULL column means "no constraint on that axis". Provider scope is
enforced per CHAIN STEP (skip that step, fall through to the next provider), not
per request, because a chain spans providers and capping one vendor must not
silence the others.

An unavailable reading is never a cap
------------------------------------
A ``pct`` budget reads from the cost-plugin cache, which is filled by a background
refresher. If there is no reading, or it is older than :data:`MAX_READING_AGE`, or
the vendor's own ``reset`` countdown says that window has already rolled over, the
budget is treated as NOT exceeded and the reason is reported. Refusing traffic
because a scraper was down would convert a monitoring gap into an outage, and a
stale "95%" from a window that has since reset would do the same.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from sqlalchemy import func

from .models import Budget, Request

UNITS = ("usd", "pct")

# Allowance windows a PCT budget may be measured on. These are the same keys the cost
# plugins emit as ``<window>_pct`` and the same vocabulary alert_thresholds.WINDOWS
# uses, so one provider needs no new plumbing to become cappable.
PCT_WINDOWS = ("five_hour", "daily", "weekly", "monthly")

# How old a vendor reading may be and still be allowed to STOP traffic. The cache TTL
# defaults to 30 min; an hour is two refresher cycles, so one failed scrape cannot gate
# a provider while a genuinely dead scraper cannot gate it for ever.
MAX_READING_AGE = timedelta(hours=1)


def _utcnow() -> datetime:
    """Current UTC time. Patched in tests to pin a window boundary."""
    return datetime.now(timezone.utc)


def unit_of(budget) -> str:
    """``'usd'`` or ``'pct'``; anything unrecognised is treated as usd."""
    return str(getattr(budget, "unit", None) or "usd").strip().lower()


def month_start(now: Optional[datetime] = None) -> datetime:
    """First instant of the UTC month containing *now*."""
    now = now or _utcnow()
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def next_month_start(now: Optional[datetime] = None) -> datetime:
    """First instant of the month after *now*'s, i.e. when a monthly window closes."""
    start = month_start(now)
    # +32 days lands in the next month whatever the month length, then the day-1
    # replacement pins it. For January this yields Feb 1, for December next year's
    # Jan 1 — the year rollover falls out of date arithmetic, not a special case.
    return (start + timedelta(days=32)).replace(day=1)


def window_bounds(period: Optional[str], now: Optional[datetime] = None) -> tuple[str, Optional[str]]:
    """``(start_iso, end_iso)`` for *period*, as the strings ``requests.timestamp`` holds.

    ``end_iso`` is exclusive and is ``None`` for ``total`` — an open-ended window
    has no far edge, and inventing one (``9999-12-31``) would make a comparison
    against it look meaningful when it is not.

    An unknown/absent period falls back to ``monthly``: the column's own default,
    and the smaller of the two answers, so a typo cannot silently turn a monthly
    cap into an unbounded lifetime one.
    """
    now = now or _utcnow()
    if str(period or "").strip().lower() == "total":
        return ("1970-01-01T00:00:00+00:00", None)
    return (month_start(now).isoformat(), next_month_start(now).isoformat())


def spend_for(session, *, profile: Optional[str] = None, key_id: Optional[int] = None,
              provider: Optional[str] = None, period: Optional[str] = None,
              now: Optional[datetime] = None) -> float:
    """Total cost recorded in the window, under the given scope.

    Null axes are not filtered, so calling this with nothing set answers "what did
    the whole gateway spend this month".

    ``key_id`` filters ``requests.api_key_id`` (alembic 044). Rows written before
    that migration, and unauthenticated calls, have NULL there, so a key budget's
    ``total`` lifetime figure starts at the migration rather than being
    back-invented — a monthly figure is unaffected, since it only looks at the
    current window.
    """
    start, end = window_bounds(period, now)
    query = session.query(func.coalesce(func.sum(Request.cost), 0.0)).filter(
        Request.timestamp >= start
    )
    if end is not None:
        query = query.filter(Request.timestamp < end)
    if profile:
        query = query.filter(Request.profile == profile)
    if provider:
        query = query.filter(Request.provider == provider)
    if key_id is not None:
        query = query.filter(Request.api_key_id == key_id)
    total = query.scalar()
    return float(total or 0.0)


def pct_reading(reader: Callable[[str, str], Optional[dict]], provider: str,
                window: str, now: Optional[datetime] = None) -> tuple[Optional[float], str]:
    """The vendor's reported ``%`` of *window* used, plus why if it is unavailable.

    ``reader`` returns the vendor reading as ``{'pct': float|None, 'age_s': float,
    'reset_s': int|None}`` or None when the provider has no such reading. Keeping it a
    callable is what lets this module stay a pure function of its inputs: the handler
    passes the cost-plugin cache, the tests pass a dict.
    """
    if not reader or not provider or not window:
        return None, "no reader"
    try:
        reading = reader(provider, window)
    except Exception as e:  # noqa: BLE001 — a scraper reading must not raise into the gate
        return None, f"reader error: {e}"
    if not reading:
        return None, "no reading"
    reset_s = reading.get("reset_s")
    pct_raw = reading.get("pct")
    # A window whose own reset countdown has elapsed has rolled over: whatever
    # percentage the cache holds describes a window that no longer exists. The one
    # exception is a reading of exactly 0 — commandcode publishes ``reset_sec: 0`` with
    # ``pct: 0.0`` when no window is currently open, and that is a true statement about
    # a fresh window, not a stale one. Treating it as unavailable would hide a real 0%
    # from the page and from the budget history.
    if isinstance(reset_s, (int, float)) and reset_s <= 0:
        try:
            if pct_raw is not None and float(pct_raw) == 0.0:
                return 0.0, "vendor"
        except (TypeError, ValueError):
            pass
        return None, "window rolled over"
    age_s = reading.get("age_s")
    if age_s is not None:
        try:
            if float(age_s) > MAX_READING_AGE.total_seconds():
                return None, f"reading is {int(float(age_s))}s old"
        except (TypeError, ValueError):
            pass
    pct = reading.get("pct")
    if pct is None:
        return None, "vendor reports no percentage for this window"
    try:
        value = float(pct)
    except (TypeError, ValueError):
        return None, "vendor percentage is not a number"
    if value < 0:
        return None, "vendor percentage is negative"
    return value, "vendor"


def cache_pct_reader(engine) -> Callable[[str, str], Optional[dict]]:
    """A ``pct_reader`` backed by the DB cost-plugin cache.

    The cache is filled by a background refresher thread, so reading it costs one
    SQLite row and never a vendor round trip — which is what makes it safe to call on
    the chat path, once per chain step. ``<window>_pct`` is preferred; a plugin that
    only publishes ``<window>_used``/``<window>_cap`` is converted, so a new provider
    becomes cappable by shipping a plugin rather than by editing this module.

    Two cache KINDS exist and the split is not by provider type: subscription plans
    (commandcode, gemini-sub) write ``kind='subscription'`` while balance vendors
    (deepseek) write ``kind='balance'`` — although deepseek's balance is also copied
    across, which is how a reader that only looked at ``balance`` appeared to work while
    returning nothing for every subscription on the box. Both kinds are consulted, and
    the payload that actually carries the requested window wins.
    """
    KINDS = ("subscription", "balance")

    def _read(provider: str, window: str) -> Optional[dict]:
        from .cost_cache import CostPluginCache  # local: avoids an import cycle

        cache = CostPluginCache(engine)
        chosen = None
        fallback = None
        for kind in KINDS:
            row = cache.get(provider, kind)
            if not row:
                continue
            payload = row.get("payload") or {}
            if not isinstance(payload, dict):
                continue
            if fallback is None:
                fallback = row
            if any(k.startswith(f"{window}_") for k in payload):
                chosen = row
                break
        row = chosen or fallback
        if not row:
            return None
        payload = row.get("payload") or {}
        if not isinstance(payload, dict):
            return None
        pct = payload.get(f"{window}_pct")
        if pct is None:
            used = payload.get(f"{window}_used")
            cap = payload.get(f"{window}_cap")
            if isinstance(used, (int, float)) and isinstance(cap, (int, float)) and cap:
                pct = (float(used) / float(cap)) * 100.0
        age_s = None
        fetched = row.get("fetched_at")
        if fetched:
            try:
                age_s = (_utcnow()
                         - datetime.fromisoformat(str(fetched).replace("Z", "+00:00"))
                         ).total_seconds()
            except (TypeError, ValueError):
                age_s = None
        # Plugins report the countdown two ways: a number of seconds (commandcode,
        # opencode) or an absolute timestamp (gemini-sub's ``weekly_reset_at``). Reading
        # only the seconds form silently disables the rollover check for half the fleet,
        # so a window that has already reset keeps gating on yesterday's percentage.
        reset_s = payload.get(f"{window}_reset_sec")
        if not isinstance(reset_s, (int, float)):
            reset_at = payload.get(f"{window}_reset_at")
            if reset_at:
                try:
                    when = datetime.fromisoformat(str(reset_at).replace("Z", "+00:00"))
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=timezone.utc)
                    reset_s = (when - _utcnow()).total_seconds()
                except (TypeError, ValueError):
                    reset_s = None
        return {
            "pct": pct,
            "age_s": age_s,
            "reset_s": reset_s if isinstance(reset_s, (int, float)) else None,
        }

    return _read


def measured_value(session, budget, now: Optional[datetime] = None,
                   pct_reader: Optional[Callable[[str, str], Optional[dict]]] = None
                   ) -> tuple[Optional[float], str]:
    """What this budget measures right now, and where the number came from.

    ``usd``  -> (dollars from the ledger, 'ledger')
    ``pct``  -> (vendor percentage, 'vendor') or (None, reason) when unavailable
    """
    if unit_of(budget) == "pct":
        return pct_reading(pct_reader, getattr(budget, "provider", None),
                           getattr(budget, "window", None), now=now)
    return spend_for(
        session,
        profile=getattr(budget, "profile", None),
        key_id=getattr(budget, "key_id", None),
        provider=getattr(budget, "provider", None),
        period=getattr(budget, "period", None),
        now=now,
    ), "ledger"


def scope_label(budget) -> str:
    """Human label for what a budget measures — used in logs, alerts and the UI."""
    parts = []
    if getattr(budget, "provider", None):
        parts.append(f"provider {budget.provider}")
    if getattr(budget, "profile", None):
        parts.append(f"profile {budget.profile}")
    if getattr(budget, "key_id", None):
        parts.append(f"key {budget.key_id}")
    return " · ".join(parts) if parts else "everything"


def is_exceeded(budget, measured: Optional[float]) -> bool:
    """Whether *measured* has reached the cap.

    Two cases that must never read as "over budget":

    * an unresolvable measurement (``None``) — see the module docstring: a scraper
      outage is not a spending event;
    * a non-positive amount, which is the column's own default and the shape a form
      leaves behind when the field is cleared.
    """
    if measured is None:
        return False
    amount = float(getattr(budget, "amount", 0) or 0)
    return amount > 0 and float(measured) >= amount


def window_label(budget) -> str:
    """What the budget's window is called in the UI and in alerts."""
    if unit_of(budget) == "pct":
        return str(getattr(budget, "window", None) or "—")
    return str(getattr(budget, "period", None) or "monthly")


def snapshot(budget, session, now: Optional[datetime] = None,
             pct_reader: Optional[Callable[[str, str], Optional[dict]]] = None) -> dict[str, Any]:
    """The derived view of one budget: measured value, percentage, window, exceeded.

    Every payload that shows a budget goes through here, so the API, the page and
    the alert message can never disagree about a number.
    """
    now = now or _utcnow()
    measured, source = measured_value(session, budget, now=now, pct_reader=pct_reader)
    amount = float(budget.amount or 0)
    unit = unit_of(budget)
    if unit == "pct":
        start, end = (now.isoformat(), None)
    else:
        start, end = window_bounds(budget.period, now)
    return {
        "current_spend": round(measured, 6) if measured is not None else None,
        "amount": amount,
        "unit": unit,
        "measured_source": source,
        "spend_pct": round((measured / amount * 100), 1) if (measured is not None and amount > 0) else 0.0,
        "remaining": round(max(0.0, amount - measured), 6) if (measured is not None and amount > 0) else None,
        "window": window_label(budget),
        "window_start": start,
        "window_end": end,
        "exceeded": is_exceeded(budget, measured),
        "period": budget.period or "monthly",
    }


def provider_blocked(session, provider: str, now: Optional[datetime] = None,
                     pct_reader: Optional[Callable[[str, str], Optional[dict]]] = None
                     ) -> Optional[str]:
    """Name of the block-action budget that has run out for *provider*, or None.

    Only ``action='block'`` budgets stop traffic; ``log`` budgets exist to be
    watched and must never silently drop requests. A paused budget is inert.
    """
    if not provider:
        return None
    now = now or _utcnow()
    rows = session.query(Budget).filter(
        Budget.provider == provider,
        Budget.action == "block",
        Budget.status != "paused",
    ).all()
    for budget in rows:
        measured, _source = measured_value(session, budget, now=now, pct_reader=pct_reader)
        if is_exceeded(budget, measured):
            return budget.name
    return None
