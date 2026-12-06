"""Credit and allowance alerts, for every provider (CUR-282).

LCP could *display* credits but never *alert* on them. The external watcher that
used to cover this was deleted on 2026-11-27, so commandcode sat at 0.067 credits
/ 99.9% monthly in silence.

This module is deliberately THIN. The floors, the window vocabulary, the
direction of each comparison and the staleness rule all already live in
:mod:`src.api.alert_thresholds`, which also backs the Alerts page's Thresholds
panel. Re-implementing any of that here would give the operator two places to set
a floor and two ways for them to disagree — so the panel stays the only place a
floor is set, and this module is only the thing that acts on it:

    alert_thresholds.effective()      -> what the operator configured (one store)
    alert_thresholds.reported_value() -> the vendor's own figure
    alert_thresholds.staleness()      -> is that figure current
    credit_alerts.evaluate_pass()     -> raise / clear

That is what makes ``spend.py``'s own promise true: *"what the panel shows is
what the watch applies."*

Directions matter as much as numbers
------------------------------------
``balance``/``available_credits`` are ``direction: below`` — money runs out
downwards. ``daily``/``five_hour``/``weekly``/``monthly`` are ``direction:
above`` — share of the allowance USED. Handling only the first kind would have
missed commandcode's actual condition, which was 99.9% of its monthly window
consumed, not a near-zero balance.
"""

from __future__ import annotations

from typing import Any, Optional

RULE = "credit_low"


def dedup_key(provider: str, window: str) -> str:
    """One live alert per provider per window, so a top-up clears just that one."""
    return f"credit:{provider}:{window}"


def _num(value: Any) -> Optional[float]:
    """A real number, or None. ``bool`` is not a number here — True must not read as 1."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _relevant_payload(window: str, balances: dict, subs: dict, provider: str) -> dict:
    """The payload a window's figure comes from — which decides its staleness."""
    source = balances if window in ("balance", "available_credits") else subs
    payload = (source or {}).get(provider)
    return payload if isinstance(payload, dict) else {}


def _safe_map(payloads: Any) -> dict:
    """Coerce a payload map to ``{provider: dict}``.

    A plugin that returns a non-dict for one provider must not abort the pass for
    every other provider — ``alert_thresholds.windows_for`` iterates the payload
    and raises on a scalar. One bad reading is dropped, the rest are judged.
    """
    if not isinstance(payloads, dict):
        return {}
    return {k: v for k, v in payloads.items() if isinstance(v, dict)}


def evaluate_provider(provider: str, merged: dict, balances: dict, subs: dict,
                      *, at=None) -> tuple[list[dict], list[str]]:
    """Decide one provider's windows.

    Returns ``(decisions, healthy_windows)``. A healthy window is one that was
    readable and inside its floor — those get their alert resolved. A window that
    is unavailable or stale is in NEITHER list, because neither is evidence about
    the account, and resolving on one would hide a real problem.
    """
    if at is None:
        from . import alert_thresholds as at

    balances, subs = _safe_map(balances), _safe_map(subs)

    decisions: list[dict] = []
    healthy: list[str] = []
    floors_for = (merged or {}).get(provider) or {}

    for window in at.windows_for(provider, balances, subs):
        floors = floors_for.get(window)
        if floors is None:
            # No floor configured for this window, so there is no opinion to hold.
            # Reporting it "healthy" would let an unconfigured window resolve an
            # alert nobody asked about, so it is skipped entirely.
            continue
        if not floors.get("enabled", True):
            continue

        value, unit = at.reported_value(provider, window, balances, subs)
        value = _num(value)
        if value is None:
            continue  # the vendor publishes no figure for this window

        payload = _relevant_payload(window, balances, subs, provider)
        age_min, is_stale = at.staleness(payload)
        if is_stale:
            # A reading from six days ago cannot tell a topped-up account from an
            # empty one. Say nothing rather than alert on — or clear — a guess.
            continue

        spec = at.WINDOWS.get(window, {})
        direction = floors.get("direction") or spec.get("direction", "above")
        warn = _num(floors.get("warn"))
        critical = _num(floors.get("critical"))
        label = spec.get("label", window)

        severity = None
        if direction == "below":
            if critical is not None and value <= critical:
                severity = "critical"
            elif warn is not None and value < warn:
                severity = "warning"
        else:
            if critical is not None and value >= critical:
                severity = "critical"
            elif warn is not None and value >= warn:
                severity = "warning"

        if severity is None:
            healthy.append(window)
            continue

        limit = critical if severity == "critical" else warn
        verb = "at or below" if direction == "below" else "at or above"
        decisions.append({
            "provider": provider,
            "window": window,
            "severity": severity,
            "title": f"{provider}: {label} {severity}",
            "message": (
                f"{provider} reports {label} {value:g} {unit}, {verb} the "
                f"{limit:g} {unit} {severity} floor."
            ),
            "dedup_key": dedup_key(provider, window),
            "metadata": {
                "provider": provider, "window": window, "label": label,
                "value": value, "unit": unit, "direction": direction,
                "floor": limit, "warn": warn, "critical": critical,
                "age_minutes": round(age_min, 1) if age_min is not None else None,
            },
        })

    return decisions, healthy


def evaluate_pass(settings: Any, balances: dict, subs: dict, *, at=None
                  ) -> tuple[list[dict], list[str]]:
    """Every configured provider, from one snapshot of the cache.

    ``(decisions, healthy_keys)`` where a healthy key is ``credit:<provider>:<window>``.
    Called once per refresher pass so every provider is judged against the same
    cache state and the same clock.
    """
    if at is None:
        from . import alert_thresholds as at

    merged = at.effective(settings)
    decisions: list[dict] = []
    healthy: list[str] = []
    for provider in sorted(set(merged) | set(balances or {}) | set(subs or {})):
        d, h = evaluate_provider(provider, merged, balances, subs, at=at)
        decisions.extend(d)
        healthy.extend(dedup_key(provider, w) for w in h)
    return decisions, healthy
