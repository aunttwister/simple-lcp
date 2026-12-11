"""Per-subject (profile) overrides for budget alerts and enforcement.

R10 (simplify-lcp §7): alerts and budgets are defined **per subject**. The
request-path budget check and the breach alerter were global — one 80/100
severity ladder, one block-at-100% rule, one rule config — so a single noisy
lane could neither be tightened nor quieted without moving the knob for every
other lane. This module adds a per-subject layer OVER the global defaults.

One vocabulary is shared by the handler, the alert manager and /metrics:

    enabled        — fire budget-breach alerts for this subject at all
    min_severity   — lowest severity the breach alert may carry
    warn_pct       — spend pct at/above which a breach is "warning"
    critical_pct   — spend pct at/above which a breach is "critical"
    block_pct      — spend pct of the budget amount at which action=block fires

Layering is three deep and every layer is optional::

    built-in defaults  <  "global" pseudo-subject  <  per-profile override

so a profile added later inherits the estate policy, a `global` entry moves
every lane at once, and a per-profile entry tightens only that lane. Removing
an override restores the layer beneath it.

Stored shape (under the ``subject_alerts`` settings key — a settings row, NOT
a schema change; no migration is required)::

    {"global": {"warn_pct": 70.0},
     "l2": {"block_pct": 90.0, "min_severity": "warning"}}

Only overrides are stored; :func:`breach_policy` merges the layers, so the
resolved policy is what the budget check, the alerter and /metrics all apply.
"""

from __future__ import annotations

import json
from typing import Any

# ── the knob vocabulary ──────────────────────────────────────────────────────
# The built-in values are the behaviour the handler hardcoded before this
# module existed: warn at 80 %, critical at 100 %, block at 100 %, rule
# enabled, no severity floor. An empty store therefore changes nothing.
DEFAULTS: dict[str, Any] = {
    "enabled": True,
    # None = defer to the alert rule's own ``min_severity`` (the estate
    # default). A subject layer may only raise it by naming a severity.
    "min_severity": None,
    "warn_pct": 80.0,
    "critical_pct": 100.0,
    "block_pct": 100.0,
}

KNOBS = tuple(DEFAULTS)
SEVERITIES = ("info", "warning", "critical")

# The pseudo-subject whose values apply to every profile beneath their own
# overrides. Named in the payload, not a constant column, for the same reason
# alert_thresholds names its windows inline.
GLOBAL_SUBJECT = "global"

SETTINGS_KEY = "subject_alerts"


class SubjectPolicyError(ValueError):
    """Raised with a message meant for the operator, naming the offending knob."""


def _decode(raw: Any) -> dict:
    """The stored value as a dict.

    ``SettingsStore.set`` writes ``str(value)``, so a dict round-trips as its
    repr and a JSON string round-trips as JSON — accept either (and a dict, for
    a store that keeps objects), because guessing wrong silently means "no
    subject policy" and every lane falls back to the global defaults.
    """
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def load(settings: Any) -> dict:
    """Stored overrides only (empty when nothing has been customised)."""
    if settings is None:
        return {}
    try:
        stored = _decode(settings.get(SETTINGS_KEY, None))
    except Exception:  # noqa: BLE001 — a broken store must not break the request path
        return {}
    return {str(s): dict(k) for s, k in stored.items() if isinstance(k, dict)}


def _layered(subject: str, stored: dict) -> dict:
    """Defaults < global < subject, one merged policy dict."""
    policy = dict(DEFAULTS)
    for layer in (stored.get(GLOBAL_SUBJECT) or {}, stored.get(subject) or {}):
        if not isinstance(layer, dict):
            continue
        policy.update({k: v for k, v in layer.items() if v is not None})
    return policy


def policy_for(profile: str, stored: dict) -> dict:
    """The resolved policy for one subject, every layer applied."""
    return _layered(str(profile or ""), stored or {})


def breach_policy(profile: str, settings: Any = None) -> dict:
    """Resolve the subject policy from the live settings store.

    The store is resolved lazily (the ``plugin_toggles`` pattern) so the
    request path pays nothing when no store is published yet, and a missing
    store is "global defaults", never an error — a budget check that raised
    would block every request in the estate.
    """
    if settings is None:
        try:
            from .cost_cache import get_settings  # local import: avoids a cycle

            settings = get_settings()
        except Exception:  # noqa: BLE001 — no store published yet
            settings = None
    try:
        stored = load(settings)
    except Exception:  # noqa: BLE001 — defaults, not a broken request
        return dict(DEFAULTS)
    return policy_for(profile, stored)


def severity_for(pct: float, policy: dict) -> str:
    """The breach severity under this subject's ladder.

    The ladder is the subject's, not the estate's: ``warn_pct`` /
    ``critical_pct`` come from the merged policy, so a lane can be told apart
    from the default 80/100 without touching any other lane.
    """
    try:
        warn = float(policy.get("warn_pct", DEFAULTS["warn_pct"]))
        critical = float(policy.get("critical_pct", DEFAULTS["critical_pct"]))
    except (TypeError, ValueError):
        warn, critical = DEFAULTS["warn_pct"], DEFAULTS["critical_pct"]
    if pct >= critical:
        return "critical"
    if pct >= warn:
        return "warning"
    return "info"


def block_limit(amount: float, policy: dict) -> float:
    """The spend level at which ``action=block`` fires for this subject."""
    try:
        block_pct = float(policy.get("block_pct", DEFAULTS["block_pct"]))
    except (TypeError, ValueError):
        block_pct = DEFAULTS["block_pct"]
    return amount * block_pct / 100.0


def validate(payload: Any) -> dict:
    """Normalise and check an incoming subject-policy payload.

    Accepts ``{"<subject>": {"<knob>": value}}`` where ``<subject>`` is
    ``global`` or a profile name. Raises :class:`SubjectPolicyError` with an
    operator-readable reason for an unknown knob, a non-numeric pct, a
    severity outside the vocabulary, or a ladder whose critical sits below its
    warn — a ladder that can never fire in the order implied.
    """
    if not isinstance(payload, dict):
        raise SubjectPolicyError("body must be an object keyed by subject")
    out: dict[str, dict[str, Any]] = {}
    for subject, knobs in payload.items():
        name = str(subject).strip()
        if not name:
            raise SubjectPolicyError("a subject key is empty")
        if not isinstance(knobs, dict):
            raise SubjectPolicyError(f"{name}: expected an object of knobs")
        row: dict[str, Any] = {}
        for knob, value in knobs.items():
            key = str(knob).strip()
            if key not in KNOBS:
                raise SubjectPolicyError(
                    f"{name}: unknown knob {key!r} (known: {', '.join(KNOBS)})")
            if key == "enabled":
                row[key] = bool(value)
                continue
            if key == "min_severity":
                text = str(value).strip().lower()
                if text not in SEVERITIES:
                    raise SubjectPolicyError(
                        f"{name}: min_severity must be one of "
                        f"{', '.join(SEVERITIES)}, got {value!r}")
                row[key] = text
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                try:
                    value = float(value)
                except (TypeError, ValueError):
                    raise SubjectPolicyError(
                        f"{name}: {key} must be a number, got {value!r}") from None
                value = float(value)
            value = float(value)
            if value < 0 or value > 1000:
                raise SubjectPolicyError(f"{name}: {key} must be between 0 and 1000")
            row[key] = value
        if "warn_pct" in row and "critical_pct" in row \
                and row["critical_pct"] < row["warn_pct"]:
            raise SubjectPolicyError(
                f"{name}: critical_pct ({row['critical_pct']:g}) must be at or "
                f"above warn_pct ({row['warn_pct']:g}) — a breach crosses warn "
                f"before critical")
        if row:
            out[name] = row
    return out


def persist(settings: Any, normalised: dict) -> dict:
    """Write already-validated policies, JSON-encoded (see :func:`_decode`)."""
    if settings is None:
        raise SubjectPolicyError("no settings store is available to persist into")
    settings.set(SETTINGS_KEY, json.dumps(normalised))
    return normalised


def save(settings: Any, payload: Any) -> dict:
    """Validate then persist; returns the normalised policies written."""
    return persist(settings, validate(payload))


def clear(settings: Any) -> None:
    """Drop every override, restoring the built-in defaults everywhere."""
    if settings is not None:
        settings.set(SETTINGS_KEY, json.dumps({}))
