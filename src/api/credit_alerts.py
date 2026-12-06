"""Credit and balance alerts, for every provider (CUR-282).

The gap this closes: LCP could *display* credits but never *alert* on them. The
Hermes watcher that used to do it was deleted on 2026-11-27, and commandcode sat
at 0.067 credits / 99.9% monthly in silence. Alerts are now raised by LCP itself,
from the vendor's own numbers, with no external watcher.

Where it is evaluated
---------------------
``CacheRefresher._scrape`` on the **success** path only. That is deliberate: a
stale payload, a failed scrape or a provider that exposes no allowance must not
produce a credit alert, because none of them is evidence about the account. The
numbers alerted on are the numbers just received.

Payload shapes (real, read from ``cost_plugin_cache`` on prod 2026-12-06)
-----------------------------------------------------------------------
``kind == "balance"`` — ``fetch_balance`` providers (deepseek)::

    {"balance": 5.11, "currency": "USD", "total_granted": 0.0, "topped_up": 5.11}

``kind == "subscription"`` — plan-window providers (commandcode)::

    {"monthly_credits_remaining": 0.0669346186, "weekly_pct": 0.0, ...}

Providers with no allowance must stay silent, and they do so naturally — they
carry no numeric credit field at all. ``opencode`` returns
``limit_available: false`` on a prepaid org; ``gemini``/``gemini-sub`` return
``billing: "flat", metered: false``. Neither produces an alert, by construction
rather than by a provider allowlist that would rot.

Recovery
--------
A payload that is healthy again **resolves** the alert for its provider and kind.
Resolving is what makes this usable: without it, "credit low" would stay firing
forever after a top-up and become noise nobody reads.
"""

from __future__ import annotations

import json
from typing import Any, Optional

RULE = "credit_low"

#: Below this, a provider's balance is worth telling someone about.
DEFAULT_BALANCE_FLOOR_USD = 2.0
#: Below this, the remaining monthly credits are worth a warning.
DEFAULT_CREDITS_FLOOR = 1.0
#: At or below this, the account is effectively out and the chain will fail.
DEFAULT_CREDITS_CRITICAL = 0.1


def _num(value: Any) -> Optional[float]:
    """A real number, or None. bool is not a number here — True must not read as 1."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def thresholds(settings: Any = None) -> dict:
    """Thresholds, overridable from the ``settings`` table.

    Stored as JSON under ``credit_alert_thresholds`` so a provider's floor can be
    tuned without a redeploy, e.g.::

        {"balance_floor_usd": 5.0, "credits_floor": 2.0, "credits_critical": 0.25}
    """
    out = {
        "balance_floor_usd": DEFAULT_BALANCE_FLOOR_USD,
        "credits_floor": DEFAULT_CREDITS_FLOOR,
        "credits_critical": DEFAULT_CREDITS_CRITICAL,
    }
    raw = None
    if settings is not None:
        try:
            raw = settings.get("credit_alert_thresholds")
        except Exception:  # noqa: BLE001 — a broken settings read must not mute alerts
            raw = None
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            for key in out:
                val = _num(parsed.get(key))
                if val is not None and val >= 0:
                    out[key] = val
    return out


def dedup_key(provider: str, kind: str) -> str:
    return f"credit:{provider}:{kind}"


def evaluate(provider: str, kind: str, payload: Any, *,
             balance_floor_usd: float = DEFAULT_BALANCE_FLOOR_USD,
             credits_floor: float = DEFAULT_CREDITS_FLOOR,
             credits_critical: float = DEFAULT_CREDITS_CRITICAL) -> list[dict]:
    """Decide what, if anything, this payload warrants.

    Returns zero or more decisions, each ready to hand to ``AlertManager.fire``.
    Pure: no I/O, no clock, never raises on a malformed payload.
    """
    if not isinstance(payload, dict):
        return []

    decisions: list[dict] = []
    key = dedup_key(provider, kind)

    if kind == "balance":
        balance = _num(payload.get("balance"))
        if balance is None:
            return []  # no balance endpoint, or an empty read — say nothing
        currency = payload.get("currency") or "USD"
        if balance <= 0:
            decisions.append({
                "severity": "critical",
                "title": f"{provider}: balance exhausted",
                "message": (f"{provider} reports a balance of {balance:g} {currency}. "
                            f"Requests on this provider will fail until it is topped up."),
                "metadata": {"provider": provider, "kind": kind,
                             "balance": balance, "currency": currency},
            })
        elif balance < balance_floor_usd:
            decisions.append({
                "severity": "warning",
                "title": f"{provider}: low balance",
                "message": (f"{provider} has {balance:g} {currency} left, below the "
                            f"{balance_floor_usd:g} {currency} floor."),
                "metadata": {"provider": provider, "kind": kind,
                             "balance": balance, "currency": currency,
                             "floor": balance_floor_usd},
            })

    elif kind == "subscription":
        remaining = _num(payload.get("monthly_credits_remaining"))
        if remaining is None:
            return []  # flat-rate / no-allowance plan — nothing to alert on
        if remaining <= credits_critical:
            decisions.append({
                "severity": "critical",
                "title": f"{provider}: credits exhausted",
                "message": (f"{provider} has {remaining:.4g} monthly credits left "
                            f"(at or below {credits_critical:g}). The plan window is spent."),
                "metadata": {"provider": provider, "kind": kind,
                             "monthly_credits_remaining": remaining,
                             "critical_at": credits_critical},
            })
        elif remaining < credits_floor:
            decisions.append({
                "severity": "warning",
                "title": f"{provider}: low credits",
                "message": (f"{provider} has {remaining:.4g} monthly credits left, "
                            f"below the {credits_floor:g} floor."),
                "metadata": {"provider": provider, "kind": kind,
                             "monthly_credits_remaining": remaining,
                             "floor": credits_floor},
            })

    for d in decisions:
        d["dedup_key"] = key
    return decisions
