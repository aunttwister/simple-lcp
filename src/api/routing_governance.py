"""Routing governance — hard constraints that no classifier may override.

Auto Intent v1 fused three questions into one reorder: what does the request mean
(classification), what is ALLOWED to serve it (governance), and which allowed step is
preferred (selection). Fusing them meant a cached classification also cached the
provider decision, so a provider that tripped a breaker, hit a budget cap or lost
vision support mid-conversation kept being chosen.

v2 keeps them apart:

    classification  → meaning only (cacheable; see classification_cache.py)
    governance      → eligible candidates + exclusion reasons (this module; NEVER cached)
    selection       → order the eligible candidates (router/smart_routing)

This module answers the governance question for one request. It is a pure function of
(request shape, chain, live provider state), so the same call runs on a classifier
miss and on a cache hit — a hit cannot skip it because it is not on the classifier's
side of the boundary at all.

Constraints, in the order they are applied (an excluded step never reaches selection):

1. ``disabled``      — step has ``enabled: false`` (caller strips these; re-checked).
2. ``breaker``       — the circuit breaker for (provider, resolved base_url, profile)
                       is not available. The base_url is RESOLVED here — v1 passed the
                       model id, so the lookup key never matched a tracked breaker and
                       the constraint was decorative.
3. ``vision``        — request carries an image and the model has no
                       ``model_limits[model].supports_vision`` (absent ⇒ non-vision).
4. ``context``       — request tokens + output reserve exceed the model's context window.
5. ``budget``        — a provider-scoped ``block`` budget is exhausted (caller-supplied
                       ``budget_gate(provider) -> name | None``).
6. ``capacity``      — the provider is at its declared ``max_streams`` ceiling AND its
                       admission queue budget is zero, so queuing would only delay the
                       failover. This is a SOFT constraint: the step is deprioritised to
                       the tail of the eligible list, never deleted, because capacity is
                       transient and the wire-time gate still admits it if it frees up.

Facts the cache key must never contain (balances, capacity, breaker state) live here
and are re-read per request.

Worker-role headers
-------------------
A trusted client may declare the role of the caller with ``X-LCP-Agent-Role`` (plus
``X-LCP-Agent-Id`` / ``X-LCP-Worker-Class``). They are HINTS for the classifier prompt
and are recorded on the decision row. They are never permissions: no constraint reads
them, and an untrusted client's headers are dropped before anything uses them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .logging_config import get_logger

logger = get_logger("lcp.routing_governance")

DEFAULT_CONTEXT_WINDOW = 128000
CONTEXT_OUTPUT_RESERVE = 8192

HEADER_ROLE = "X-LCP-Agent-Role"
HEADER_AGENT_ID = "X-LCP-Agent-Id"
HEADER_WORKER_CLASS = "X-LCP-Worker-Class"

_ROLE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")
_WORKER_CLASSES = ("interactive", "background", "batch", "cron", "subagent")

# Exclusion reasons, in precedence order. Kept as constants because the metrics
# explode on them and a typo would create a second series nobody alerts on.
REASON_DISABLED = "disabled"
REASON_BREAKER = "breaker_open"
REASON_VISION = "no_vision"
REASON_CONTEXT = "context_too_small"
REASON_BUDGET = "budget_exhausted"
REASON_CAPACITY = "at_capacity"
REASON_UNREGISTERED = "provider_disabled"
# The provider's paid plan/subscription is cancelled (provider config
# ``plan_status: "cancelled"``, see PLAN_STATUS_* below). Distinct from
# ``provider_disabled`` on purpose: that is an operator kill switch, this is a
# billing fact about the account, and the decision log has to tell them apart.
REASON_PLAN_CANCELLED = "plan_cancelled"

EXCLUSION_REASONS = (
    REASON_DISABLED, REASON_UNREGISTERED, REASON_PLAN_CANCELLED, REASON_BREAKER,
    REASON_VISION, REASON_CONTEXT, REASON_BUDGET, REASON_CAPACITY,
)

# Provider-level subscription state, stored on the provider's config entry
# (``gateway_config:providers.<name>``) so it needs no schema change and is read
# by every consumer of the config (routing, wire-time gate, health prober, UI).
# Absent / "active" == the normal case; "cancelled" == the plan is cancelled and
# no request may be sent to it. ``cancelled_at`` (ISO date) is set alongside so a
# cancelled plan can be attributed a cut-off in spend records.
PLAN_STATUS_KEY = "plan_status"
PLAN_STATUS_ACTIVE = "active"
PLAN_STATUS_CANCELLED = "cancelled"


def plan_status_of(provider_cfg: Any) -> str:
    """Normalised plan status for one provider config entry: 'cancelled' | 'active'."""
    if not isinstance(provider_cfg, dict):
        return PLAN_STATUS_ACTIVE
    raw = str(provider_cfg.get(PLAN_STATUS_KEY) or "").strip().lower()
    return PLAN_STATUS_CANCELLED if raw == PLAN_STATUS_CANCELLED else PLAN_STATUS_ACTIVE


def provider_plan_cancelled(config: Any, provider: str) -> bool:
    """True when *provider*'s plan is marked cancelled in the live config."""
    providers = getattr(config, "providers", None) or {}
    pcfg = providers.get(provider) if isinstance(providers, dict) else None
    return plan_status_of(pcfg) == PLAN_STATUS_CANCELLED


@dataclass
class GovernanceContext:
    """Everything a hard constraint needs, already resolved for one request."""

    profile: str = ""
    has_vision: bool = False
    request_tokens: int = 0
    tool_count: int = 0
    budget_gate: Optional[Callable[[str], Optional[str]]] = None
    provider_available: Optional[Callable[[dict], bool]] = None
    capacity_busy: Optional[Callable[[str], bool]] = None
    agent_role: Optional[str] = None


@dataclass
class GovernanceResult:
    eligible: list[dict] = field(default_factory=list)
    deprioritised: list[dict] = field(default_factory=list)
    exclusions: list[dict] = field(default_factory=list)

    def as_json(self) -> list[dict]:
        return list(self.exclusions)

    def reason_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for x in self.exclusions:
            counts[x["reason"]] = counts.get(x["reason"], 0) + 1
        return counts


# ── Worker-role hints ────────────────────────────────────────────────────────

def parse_agent_headers(headers: Any, *, trusted: bool = False) -> dict:
    """Extract role hints. Returns ``{}`` when untrusted or absent.

    ``headers`` may be an ``email.message.Message`` (what the HTTP handler carries),
    a dict, or None. Comparison is case-insensitive; a role that does not match the
    bounded slug alphabet is dropped rather than sanitised (a garbage header must not
    reach a prompt or the decision log).
    """
    if not headers or not trusted:
        return {}
    out: dict[str, str] = {}
    for key, field_name in ((HEADER_ROLE, "role"), (HEADER_AGENT_ID, "agent_id"),
                            (HEADER_WORKER_CLASS, "worker_class")):
        try:
            raw = headers.get(key) if hasattr(headers, "get") else None
        except Exception:  # noqa: BLE001
            raw = None
        if not raw:
            continue
        val = str(raw).strip().lower()
        if field_name == "role":
            if _ROLE_RE.match(val):
                out["role"] = val
        elif field_name == "worker_class":
            if val in _WORKER_CLASSES:
                out["worker_class"] = val
        else:
            if val and len(val) <= 64 and "\n" not in val:
                out["agent_id"] = val
    return out


def role_hint_text(hints: Optional[dict]) -> str:
    """One line appended to the classifier prompt when a trusted role was declared."""
    if not hints:
        return ""
    parts = []
    if hints.get("role"):
        parts.append(f"role={hints['role']}")
    if hints.get("worker_class"):
        parts.append(f"worker_class={hints['worker_class']}")
    if not parts:
        return ""
    return "[caller context, hint only: " + " ".join(parts) + "] "


def is_trusted_client(remote_addr: Optional[str], api_key_id: Optional[int],
                      trusted_addrs: Optional[list[str]] = None) -> bool:
    """A role hint is honoured only from loopback, a configured trusted address, or
    an authenticated API key. Everything else — including the public proxy path — is
    untrusted and its headers are ignored."""
    if api_key_id is not None:
        return True
    if not remote_addr:
        return False
    addr = str(remote_addr)
    if addr.startswith("127.") or addr in ("::1", "localhost"):
        return True
    for allowed in (trusted_addrs or []):
        a = str(allowed or "").strip()
        if not a:
            continue
        if a.endswith("*") and addr.startswith(a[:-1]):
            return True
        if addr == a:
            return True
    return False


# ── Constraint helpers ───────────────────────────────────────────────────────

def _limits_for(config: Any, model: str) -> dict:
    """``model_limits`` entry for *model* (exact key, then registry-aware getter).

    No string normalisation here: the identity module owns model-name handling, and
    the pipeline's vision gate uses the same exact lookup, so routing and execution
    agree on which models are vision-capable.
    """
    try:
        limits = (getattr(config, "model_limits", None) or {}).get(model)
        if isinstance(limits, dict):
            return limits
    except Exception:  # noqa: BLE001
        pass
    try:
        getter = getattr(config, "get_model_limits", None)
        if callable(getter):
            got = getter(model)
            if isinstance(got, dict):
                return got
    except Exception:  # noqa: BLE001
        pass
    return {}


def _coerce_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def context_window(config: Any, model: str) -> int:
    ctx = _coerce_int(_limits_for(config, model).get("context_window"))
    return ctx if ctx else DEFAULT_CONTEXT_WINDOW


def supports_vision(config: Any, model: str) -> bool:
    return bool(_limits_for(config, model).get("supports_vision", False))


def _provider_max_streams(config: Any, provider: str) -> Optional[int]:
    pcfg = ((getattr(config, "providers", None) or {}).get(provider) or {})
    raw = pcfg.get("max_streams") if isinstance(pcfg, dict) else None
    if raw is None:
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def _capacity_busy(config: Any, provider: str, in_flight_count: Optional[int]) -> bool:
    """True when the provider is at its declared streaming ceiling AND the operator's
    wait budget is zero (so queueing would only delay the failover)."""
    cap = _provider_max_streams(config, provider)
    if cap is None or in_flight_count is None:
        return False
    if in_flight_count < cap:
        return False
    pcfg = ((getattr(config, "providers", None) or {}).get(provider) or {})
    try:
        from . import capacity as provider_capacity
        override = provider_capacity.configured_wait(pcfg)
        if override is not None:
            return override <= 0
        api_base = str(pcfg.get("api_base") or "")
        if not api_base:
            return True
        budget, _why = provider_capacity.budget_and_reason(api_base)
        return budget <= 0
    except Exception:  # noqa: BLE001 — no measurement ⇒ treat as no wait budget
        return True


def apply_hard_constraints(chain: list[dict], config: Any,
                           ctx: GovernanceContext) -> GovernanceResult:
    """Filter *chain* down to the steps allowed to serve THIS request.

    Returns eligible steps in their incoming order, plus (a) soft-deprioritised steps
    (capacity) that stay as tail fallbacks and (b) exclusions with a machine-readable
    reason for the decision log. Never raises.
    """
    result = GovernanceResult()
    for step in chain or []:
        if not isinstance(step, dict):
            continue
        provider = str(step.get("provider") or "")
        model = str(step.get("model") or "")
        rel = {"provider": provider, "model": model}

        def _exclude(reason: str, detail: str = "") -> None:
            result.exclusions.append({**rel, "reason": reason, "detail": detail[:160]})

        if step.get("enabled", True) is False:
            _exclude(REASON_DISABLED)
            continue

        providers = getattr(config, "providers", None) or {}
        pdata = providers.get(provider) if isinstance(providers, dict) else None
        # A provider the operator switched off in config cannot serve, even if a
        # profile chain still names it. An unknown name is NOT excluded here: chains
        # may carry inline base_url steps and unit fixtures use synthetic providers.
        if isinstance(pdata, dict) and pdata.get("enabled") is False:
            _exclude(REASON_UNREGISTERED)
            continue

        # Cancelled plan: the account cannot serve (the subscription is gone), so
        # the step is not a candidate. Recorded with its own reason so the decision
        # row says "cancelled" instead of inventing a failure (breaker/budget) that
        # never happened. Checked before the breaker so a cancelled vendor's stale
        # dead breaker row cannot mask the real reason.
        if plan_status_of(pdata) == PLAN_STATUS_CANCELLED:
            _exclude(REASON_PLAN_CANCELLED,
                     f"cancelled_at={str((pdata or {}).get('cancelled_at') or 'unknown')}")
            continue

        if ctx.provider_available is not None:
            try:
                ok = bool(ctx.provider_available(step))
            except Exception:  # noqa: BLE001 — a broken gate must not drop traffic
                ok = True
            if not ok:
                _exclude(REASON_BREAKER)
                continue

        if ctx.has_vision and not supports_vision(config, model):
            _exclude(REASON_VISION)
            continue

        if ctx.request_tokens > 0:
            win = context_window(config, model)
            if ctx.request_tokens + CONTEXT_OUTPUT_RESERVE > win:
                _exclude(REASON_CONTEXT, f"{ctx.request_tokens}+{CONTEXT_OUTPUT_RESERVE}>{win}")
                continue

        if ctx.budget_gate is not None:
            name = None
            try:
                name = ctx.budget_gate(provider)
            except Exception:  # noqa: BLE001 — budget lookup must never drop traffic
                name = None
            if name:
                _exclude(REASON_BUDGET, str(name))
                continue

        if ctx.capacity_busy is not None:
            try:
                busy = bool(ctx.capacity_busy(provider))
            except Exception:  # noqa: BLE001
                busy = False
            if busy:
                # Soft: keep as a tail fallback, and record it so the log says WHY the
                # step moved down.
                result.deprioritised.append(step)
                result.exclusions.append({**rel, "reason": REASON_CAPACITY,
                                          "detail": "deprioritised"})
                continue

        result.eligible.append(step)
    return result


def make_context(config: Any, *, profile: str, has_vision: bool, request_tokens: int,
                 tool_count: int = 0,
                 budget_gate: Optional[Callable[[str], Optional[str]]] = None,
                 provider_available: Optional[Callable[[dict], bool]] = None,
                 in_flight_provider: Optional[Callable[[str], Optional[int]]] = None,
                 agent_role: Optional[str] = None) -> GovernanceContext:
    """Assemble a context, wiring the capacity predicate over a live in-flight count."""

    capacity_busy = None
    if in_flight_provider is not None:
        def capacity_busy(provider: str) -> bool:  # type: ignore[misc]
            try:
                return _capacity_busy(config, provider, in_flight_provider(provider))
            except Exception:  # noqa: BLE001
                return False

    return GovernanceContext(
        profile=profile,
        has_vision=bool(has_vision),
        request_tokens=int(request_tokens or 0),
        tool_count=int(tool_count or 0),
        budget_gate=budget_gate,
        provider_available=provider_available,
        capacity_busy=capacity_busy,
        agent_role=agent_role,
    )
