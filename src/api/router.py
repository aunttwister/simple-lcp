"""Model routing runtime — 2-mode Smart Routing + health/context checks + decision log.

Routing modes (configured per profile in ``src/api/smart_routing.py``):
  1. ``static``    — follow the profile's fallback chain in exact order
  2. ``auto_tier`` — classify effort once per conversation (low/medium/high) and pick the tier's model

This module exposes the ``CapabilityRouter`` facade, runtime ``RouterComponent``,
model-id normalization helpers, context-window pre-flight checks, and persisted
decision recording used by ``request_pipeline`` and the web UI.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional

from .logging_config import get_logger
from .message_norm import (  # noqa: F401  (re-exported for callers & tests)
    TASK_SIGNALS,
    _ATTACHMENT_REF_RE,
    _CHAT_MENTION_RE,
    _CLIENT_CONTEXT_PHRASES,
    _CONTINUATIONS,
    _INNER_TAG_PAIR_RE,
    _MENTION_PREFIX_RE,
    _OPENING_TAG_RE,
    _PREAMBLE_MIN_LEN,
    _SELF_CLOSING_TAG_RE,
    _SHORT_INSTRUCTION_STARTERS,
    _SPECIFIC_TASKS,
    _TOOL_RESULT_PATTERNS,
    _TOOL_RESULT_PREFIXES,
    _USER_REQUEST_RE,
    _content_text,
    _context_tail,
    _extract_intent_text,
    _has_tool_result_blocks,
    _is_client_context,
    _is_continuation,
    _is_preamble_like,
    _is_tool_result,
    _matches_tool_result_patterns,
    _message_has_tool_calls,
    _preamble_head,
    _preamble_tail,
    _strip_bracket_segments,
    _strip_chat_mentions,
    _strip_client_context_from_messages,
    _strip_complete_pairs,
    _strip_mention,
)

if TYPE_CHECKING:  # pragma: no cover
    from .component import Component
    from .runtime import Runtime
else:
    from .component import Component
    from .runtime import Runtime

logger = get_logger("lcp.router")

DEFAULT_COST_BIAS = 0.15
_DEFAULT_CONTEXT_WINDOW = 128000
_CONTEXT_OUTPUT_RESERVE = 8192  # headroom for the response (tokens)

_QUANT_RE = re.compile(
    r"(q\d+[a-z]*(?:_[a-z0-9]+)*|f16|f32|bf16|fp16|fp32|i?q\d+_\d+|[a-z]+\d+(?:\.\d+)?b)"
)


# ── Model-ID normalization ───────────────────────────────────────────────────


def normalize_model_id(model: str) -> str:
    """Normalize a raw provider-side model ID into a clean lowercase stem.

    Strips ``/models/`` paths, vendor prefixes (``provider/model``), and
    ``.gguf`` extensions.
    """
    if not model:
        return model
    name = str(model).strip()
    if name.startswith("/models/"):
        name = name[len("/models/"):]
    elif name.startswith("/"):
        name = name.lstrip("/")
    if "/" in name:
        name = name.rsplit("/", 1)[-1]
    if name.lower().endswith(".gguf"):
        name = name[:-5]
    return name.strip().lower()


def detect_quantization(model: str) -> Optional[str]:
    """Return an uppercase GGUF quantization tag (e.g. ``Q4_K_M``), or None."""
    if not model:
        return None
    name = str(model).strip().lower()
    if name.endswith(".gguf"):
        name = name[:-5]
    if "/" in name:
        name = name.rsplit("/", 1)[-1]
    m = _QUANT_RE.search(name)
    return m.group(1).upper() if m else None


def logical_model_name(model: str, db_path: str = "data/costs.db") -> str:  # noqa: ARG001
    """Return the clean logical model name for grouping, pricing, and limits."""
    return normalize_model_id(model) if model else (model or "")


def benchmark_model_name(logical: str, db_path: str = "data/costs.db") -> str:  # noqa: ARG001
    """Backward-compatible alias for :func:`logical_model_name`."""
    return logical_model_name(logical)


def provider_model_name(logical: str, provider: str, db_path: str = "data/costs.db") -> str:  # noqa: ARG001
    """Return the model identifier as configured."""
    return logical


def invalidate_registry_cache() -> None:
    """No-op hook retained for callers after removing the MDM registry cache."""


def invalidate_router_matrix() -> None:
    """No-op hook retained for callers after removing the capability matrix."""


# ── Classification rationale dataclass ───────────────────────────────────────


@dataclass
class ClassifyResult:
    """Rationale for a routing classification decision."""
    task: str
    path: str
    keyword: Optional[str] = None
    intent_text: str = ""
    intent_meta: Optional[dict] = None
    semantic: Optional[list] = None
    min_score: Optional[float] = None
    sem_available: bool = False
    tool_count: int = 0
    token_count: int = 0
    taxonomy_id: str = "smart-effort-v1"
    taxonomy_version: Optional[int] = None
    base_intent: Optional[str] = None
    arena_board: Optional[str] = None


# ── Router facade ────────────────────────────────────────────────────────────


class CapabilityRouter:
    """Gateway router facade backed by 3-mode Smart Routing."""

    def __init__(
        self,
        enabled: bool = False,
        db_path: str = "data/costs.db",
        cost_bias: float = DEFAULT_COST_BIAS,
    ):
        self.enabled = enabled
        self.db_path = db_path
        self.cost_bias = cost_bias
        self._decisions: list[dict] = []

    def load_matrix(self) -> dict[str, dict[str, float]]:
        return {}

    def invalidate_matrix(self) -> None:
        pass

    def _has_profile_override(self, profile: str) -> bool:
        try:
            from .smart_routing import get_profile_smart_config
            from .config import get_config
            cfg = get_profile_smart_config(get_config(), profile)
            return cfg.get("mode") != "static"
        except Exception:  # noqa: BLE001
            return False

    def _effective_policy(self, config: Optional[object] = None,
                          profile: Optional[str] = None) -> tuple[str, float]:
        if config is not None and profile:
            try:
                from .smart_routing import get_profile_smart_config
                sc = get_profile_smart_config(config, profile)
                return sc.get("mode", "static"), 0.0
            except Exception:  # noqa: BLE001
                pass
        return "static", 0.0

    def is_enabled(self, config: Optional[object] = None,
                   profile: Optional[str] = None) -> bool:
        """True when Smart Routing is active (``auto_tier``) for *profile*."""
        if config is not None and profile:
            try:
                from .smart_routing import get_profile_smart_config
                sc = get_profile_smart_config(config, profile)
                if sc.get("mode") in ("auto_tier", "auto_intent"):
                    return True
            except Exception:  # noqa: BLE001
                pass
        return False

    # ── Decision persistence ─────────────────────────────────────────────────

    def _record_decision(self, decision: dict) -> Optional[int]:
        self._decisions.append(decision)
        if len(self._decisions) > 50:
            self._decisions = self._decisions[-50:]
        try:
            from .models import RoutingDecision, get_engine as _get_engine, get_session
            with get_session(_get_engine(self.db_path)) as session:
                row = RoutingDecision(
                    ts=decision.get("ts") or datetime.now(timezone.utc).isoformat(),
                    profile=decision.get("profile") or "",
                    task=decision.get("task") or "",
                    policy=decision.get("policy") or "",
                    action=decision.get("action") or "",
                    provider=decision.get("provider"),
                    model=decision.get("model"),
                    score=decision.get("score"),
                    rules_json=json.dumps(decision.get("rules") or []),
                    from_provider=decision.get("from_provider"),
                    from_model=decision.get("from_model"),
                    note=decision.get("note"),
                    path=decision.get("path"),
                    keyword=decision.get("keyword"),
                    intent_text=decision.get("intent_text"),
                    semantic_json=decision.get("semantic_json"),
                    min_score=decision.get("min_score"),
                    sem_available=decision.get("sem_available"),
                    l4_json=(json.dumps(decision["l4"]) if decision.get("l4") else None),
                    taxonomy_id=decision.get("taxonomy_id"),
                    taxonomy_version=decision.get("taxonomy_version"),
                    base_intent=decision.get("base_intent"),
                    arena_board=decision.get("arena_board"),
                    # Auto Intent v2 (alembic 046)
                    classification_source=decision.get("classification_source"),
                    confidence=decision.get("confidence"),
                    margin=decision.get("margin"),
                    classification_latency_ms=decision.get("classification_latency_ms"),
                    classifier_backend=decision.get("classifier_backend"),
                    classifier_provider=decision.get("classifier_provider"),
                    classifier_model=decision.get("classifier_model"),
                    classifier_cost_usd=decision.get("classifier_cost_usd"),
                    selection_reason=decision.get("selection_reason"),
                    excluded_json=decision.get("excluded_json"),
                    agent_role=decision.get("agent_role"),
                )
                session.add(row)
                session.commit()
                return int(row.id)
        except Exception:  # noqa: BLE001 — persistence must never break routing
            return None

    def recent_decisions(self, limit: int = 25) -> list[dict]:
        """Return the most recent routing decisions, newest first."""
        try:
            from .models import RoutingDecision, get_engine as _get_engine, get_session
            with get_session(_get_engine(self.db_path)) as session:
                rows = (
                    session.query(RoutingDecision)
                    .order_by(RoutingDecision.id.desc())
                    .limit(limit)
                    .all()
                )
                if rows:
                    return [{
                        "ts": r.ts,
                        "profile": r.profile,
                        "task": r.task,
                        "policy": r.policy,
                        "action": r.action,
                        "provider": r.provider,
                        "model": r.model,
                        "score": r.score,
                        "rules": json.loads(r.rules_json) if r.rules_json else [],
                        "from_provider": r.from_provider,
                        "from_model": r.from_model,
                        "note": r.note,
                        "path": r.path,
                        "keyword": r.keyword,
                        "intent_text": r.intent_text,
                        "semantic_json": r.semantic_json,
                        "min_score": r.min_score,
                        "sem_available": r.sem_available,
                        "l4": json.loads(r.l4_json) if r.l4_json else None,
                        "base_intent": r.base_intent,
                        "arena_board": r.arena_board,
                        "taxonomy_id": r.taxonomy_id,
                        "taxonomy_version": r.taxonomy_version,
                        # Auto Intent v2 observability (alembic 046)
                        "classification_source": r.classification_source,
                        "confidence": r.confidence,
                        "margin": r.margin,
                        "classification_latency_ms": r.classification_latency_ms,
                        "classifier_backend": r.classifier_backend,
                        "classifier_provider": r.classifier_provider,
                        "classifier_model": r.classifier_model,
                        "classifier_cost_usd": r.classifier_cost_usd,
                        "selection_reason": r.selection_reason,
                        "excluded": (json.loads(r.excluded_json) if r.excluded_json else None),
                        "agent_role": r.agent_role,
                        "served_provider": r.served_provider,
                        "served_model": r.served_model,
                        "served_after_fallback": r.served_after_fallback,
                    } for r in rows]
        except Exception:  # noqa: BLE001 — fall back to in-memory buffer
            pass
        return list(reversed(self._decisions[-limit:]))

    def intent_proposals(self, profile: str, limit: int = 10) -> list[dict]:
        """Aggregate proposed intents for *profile*, most→least proposed.

        Reads ``RoutingDecision`` rows written by ``auto_intent`` and counts
        ``base_intent`` occurrences, also reporting the model the profile's
        intent map currently assigns to each (for the one-click rule prefill).
        Counts rows where the classifier produced a ranked proposal: ``auto_intent``
        (fresh classification), ``auto_intent_cached`` (request-scoped content cache
        hit — same request content, one real decision) and ``auto_intent_margin_gate``.
        The v1 Turn-1 conversation cache path is gone, so nothing here can inflate a
        single classification into a conversation's worth of counts.
        Never raises — a broken read returns ``[]``.
        """
        from collections import Counter
        out: list[dict] = []
        try:
            from .models import RoutingDecision, get_engine as _get_engine, get_session
            with get_session(_get_engine(self.db_path)) as session:
                rows = (
                    session.query(RoutingDecision)
                    .filter(RoutingDecision.profile == profile)
                    .filter(RoutingDecision.policy == "auto_intent")
                    .filter(RoutingDecision.base_intent.isnot(None))
                    .filter(RoutingDecision.path.in_(
                        ("auto_intent", "auto_intent_cached", "auto_intent_margin_gate")))
                    .all()
                )
            counts = Counter()
            models: dict[str, Counter] = {}
            for r in rows:
                bi = (r.base_intent or "").strip().lower()
                if not bi:
                    continue
                counts[bi] += 1
                if r.model:
                    models.setdefault(bi, Counter())[r.model] += 1
            for intent, cnt in counts.most_common(limit):
                mc = models.get(intent)
                top_model = mc.most_common(1)[0][0] if mc else ""
                out.append({"intent": intent, "count": cnt, "model": top_model})
        except Exception:  # noqa: BLE001 — recommendation surface must never break
            return []
        return out

    # ── Provider availability & context window guards ────────────────────────

    @staticmethod
    def _step_base_url(step: dict, config: Optional[object] = None) -> str:
        """The base URL a chain step will be called at (breaker identity).

        Same resolution as request_pipeline's wire path: an explicit step
        ``base_url`` wins, else the provider's configured ``api_base``.
        """
        base = str((step or {}).get("base_url") or "").strip()
        if base:
            return base
        providers = getattr(config, "providers", None) or {}
        pdata = providers.get((step or {}).get("provider")) if isinstance(providers, dict) else None
        if isinstance(pdata, dict):
            return str(pdata.get("api_base") or "").strip()
        return ""

    def _provider_available(self, step: dict, profile: Optional[str] = None,
                            config: Optional[object] = None) -> bool:
        """Is this step's provider available per the circuit breaker?

        The breaker is keyed per (provider, base_url, profile) — the same tuple the
        wire path records successes/failures against. Passing the MODEL id here
        (what this method did before Auto Intent v2) produced a key that had never
        been tracked, and CircuitBreaker.is_available() reports untracked keys as
        available, so the routing-time gate never excluded a tripped provider.
        """
        try:
            from .circuit_breaker import get_circuit_breaker
            cb = get_circuit_breaker(config)
            if cb is None:
                return True
            base_url = self._step_base_url(step, config)
            if not base_url:
                return True
            return bool(cb.is_available(step["provider"], base_url, profile or ""))
        except Exception:  # noqa: BLE001
            return True

    @staticmethod
    def _coerce_context(ctx: Any) -> Optional[int]:
        if isinstance(ctx, bool):
            return None
        if isinstance(ctx, (int, float)):
            try:
                return int(ctx)
            except (TypeError, ValueError):
                return None
        if isinstance(ctx, str) and ctx.strip().lstrip("-").isdigit():
            try:
                return int(ctx)
            except (TypeError, ValueError):
                return None
        return None

    def _context_window_for(self, logical_model: str,
                            config: Optional[object] = None) -> int:
        for source in ("get_model_limits", "model_limits"):
            try:
                if config is None:
                    break
                if source == "get_model_limits":
                    getter = getattr(config, "get_model_limits", None)
                    if not callable(getter):
                        continue
                    limits = getter(logical_model)
                else:
                    limits = (config.model_limits or {}).get(logical_model)
                if not isinstance(limits, dict):
                    continue
                ctx = self._coerce_context(limits.get("context_window"))
                if ctx:
                    return ctx
            except Exception:  # noqa: BLE001
                continue
        return _DEFAULT_CONTEXT_WINDOW

    def _fits_context(self, logical_model: str, request_tokens: int,
                      config: Optional[object] = None) -> bool:
        if request_tokens <= 0:
            return True
        return (request_tokens + _CONTEXT_OUTPUT_RESERVE
                <= self._context_window_for(logical_model, config))

    def _max_routable_context(self, chain: list,
                              config: Optional[object] = None) -> int:
        ctxs = [
            self._context_window_for(logical_model_name(step["model"], self.db_path), config)
            for step in chain
        ]
        return max(ctxs) if ctxs else _DEFAULT_CONTEXT_WINDOW

    # ── Deterministic rules & provider-optimized chain assembly ──────────────

    def _rules(self, config: Optional[object] = None,
               profile: Optional[str] = None) -> list[dict]:
        try:
            from .cost_cache import get_settings
            s = get_settings()
            if s is not None:
                raw = s.get_routing_rules(profile=profile)
                if raw:
                    return list(raw)
        except Exception:  # noqa: BLE001
            pass
        try:
            dr = getattr(config, "dynamic_routing", None) or {}
            if isinstance(dr, dict):
                return list(dr.get("rules") or [])
        except Exception:  # noqa: BLE001
            pass
        return []

    @staticmethod
    def _rule_matches(rule: dict, task: str, profile: str) -> bool:
        if rule.get("enabled") is False:
            return False
        rtask = (rule.get("task") or "*").strip().lower()
        rprof = (rule.get("profile") or "*").strip()
        if rtask not in ("*", task.lower()):
            return False
        if rprof not in ("*", profile):
            return False
        return True

    @staticmethod
    def _rule_target(rule: dict, step: dict) -> bool:
        rprov = (rule.get("provider") or "").strip()
        rmod = (rule.get("model") or "").strip()
        if rprov and rprov != "*" and step.get("provider") != rprov:
            return False
        if rmod and rmod != "*" and step.get("model") != rmod:
            return False
        return bool(rprov or rmod)

    def _apply_blocks(self, chain: list[dict], task: str, profile: str,
                      config: Optional[object] = None) -> tuple[list[dict], list[dict], set[str], set[str]]:
        rules = self._rules(config, profile)
        block_rules = [r for r in rules if r.get("action") == "block" and self._rule_matches(r, task, profile)]
        if not block_rules:
            return chain, [], set(), set()
        kept: list[dict] = []
        fired: list[dict] = []
        blocked_models: set[str] = set()
        blocked_providers: set[str] = set()
        for step in chain:
            hit = next((r for r in block_rules if self._rule_target(r, step)), None)
            if hit:
                if hit not in fired:
                    fired.append(hit)
                if hit.get("model") and hit.get("model") != "*":
                    blocked_models.add(step["model"])
                if hit.get("provider") and hit.get("provider") != "*":
                    blocked_providers.add(step["provider"])
            else:
                kept.append(step)
        return kept, fired, blocked_models, blocked_providers

    def _resolve_prefer(self, chain: list[dict], task: str, profile: str,
                        config: Optional[object] = None) -> tuple[Optional[str], Optional[str], list[dict]]:
        rules = self._rules(config, profile)
        for r in rules:
            if r.get("action") != "prefer" or not self._rule_matches(r, task, profile):
                continue
            for step in chain:
                if self._rule_target(r, step):
                    return step["model"], step["provider"], [r]
        return None, None, []

    def _provider_health_rank(self, step: dict, profile: Optional[str] = None,
                              config: Optional[object] = None) -> int:
        try:
            from .circuit_breaker import get_circuit_breaker
            cb = get_circuit_breaker(config)
            if cb is None:
                return 0
            st = cb.get_status(step["provider"], step.get("base_url") or "", profile or "")
            return {"healthy": 0, "degraded": 1, "dead": 2}.get(st, 0)
        except Exception:  # noqa: BLE001
            return 0

    def _provider_health_status(self, step: dict, profile: Optional[str] = None,
                                config: Optional[object] = None) -> str:
        """Breaker status as the L0-L4 comparator's ``health`` string."""
        try:
            from .circuit_breaker import get_circuit_breaker
            cb = get_circuit_breaker(config)
            if cb is None:
                return "healthy"
            st = cb.status_of(step["provider"], step.get("base_url") or "", profile or "")
            return st if st in ("healthy", "degraded", "dead") else "healthy"
        except Exception:  # noqa: BLE001
            return "healthy"

    def _l0l4_arbiter_enabled(self, config: Optional[object] = None) -> bool:
        """Phase-2 gate flag: OFF by default. Only when the operator flips
        ``dynamic_routing.l0l4_arbiter`` does the L0-L4 comparator rank the
        provider chain; OFF keeps the pre-existing deterministic sort."""
        try:
            dr = getattr(config, "dynamic_routing", None) if config is not None else None
            return bool((dr or {}).get("l0l4_arbiter", False))
        except Exception:  # noqa: BLE001
            return False

    def _step_unit_cost(self, step: dict, config: Optional[object] = None) -> float:
        try:
            if config is not None and callable(getattr(config, "get_pricing", None)):
                p = config.get_pricing(step["provider"], step["model"])
                if isinstance(p, dict):
                    return float(p.get("cache_miss", 0.0) or 0.0) + float(p.get("output", 0.0) or 0.0)
        except Exception:  # noqa: BLE001
            pass
        return 1e9

    def _build_chain_for_model(
        self,
        chain: list[dict],
        target_model: str,
        preferred_provider: Optional[str],
        profile: Optional[str] = None,
        config: Optional[object] = None,
        task: str = "",  # noqa: ARG002
    ) -> list[dict]:
        """Put steps serving *target_model* first (healthiest & cheapest), keeping fallbacks after."""
        target_norm = logical_model_name(target_model, self.db_path)
        matching: list[tuple[int, dict]] = []
        others: list[dict] = []
        for idx, step in enumerate(chain):
            if step.get("model") == target_model or logical_model_name(step.get("model", ""), self.db_path) == target_norm:
                matching.append((idx, step))
            else:
                others.append(step)

        if self._l0l4_arbiter_enabled(config):
            from . import l0l4
            cands = [
                {
                    "provider": step.get("provider"),
                    "model": step.get("model"),
                    "role": step.get("role"),
                    "health": self._provider_health_status(step, profile, config),
                    "balance_headroom": 1,
                    "cost_factor": self._step_unit_cost(step, config),
                    "chain_index": idx,
                }
                for idx, step in matching
            ]
            ranked = l0l4.rank_candidates(cands, preferred_provider, self.cost_bias)
            order = [c["chain_index"] for c in ranked]
            matching.sort(key=lambda pair: order.index(pair[0]))
        else:
            matching.sort(
                key=lambda pair: (
                    0 if (preferred_provider and pair[1].get("provider") == preferred_provider) else 1,
                    self._provider_health_rank(pair[1], profile, config),
                    self._step_unit_cost(pair[1], config),
                    pair[0],
                )
            )
        return [s for _, s in matching] + others

    @staticmethod
    def _decision_base(detail: ClassifyResult, messages: list[dict], profile: str,  # noqa: ARG004
                       policy: str, note: str, fired_desc: list[str]) -> dict:
        return {
            "ts": datetime.now(timezone.utc).isoformat(),
            "profile": profile or "",
            "task": detail.task,
            "policy": policy,
            "note": note,
            "rules": list(fired_desc or []),
            "path": detail.path,
            "keyword": detail.keyword,
            "intent_text": detail.intent_text,
            "taxonomy_id": detail.taxonomy_id,
        }

    # ── Request step selection ───────────────────────────────────────────────

    def select_step(
        self,
        messages: list[dict],
        tools: Optional[list[dict]] = None,
        max_tokens: int = 1024,  # noqa: ARG002
        chain: Optional[list[dict]] = None,
        profile: Optional[str] = None,
        config: Optional[object] = None,
        conversation_id: Optional[str] = None,
        budget_gate: Optional[Any] = None,
        in_flight_provider: Optional[Any] = None,
        hints: Optional[dict] = None,
        trace: Optional[dict] = None,
    ) -> Optional[list[dict]]:
        """Reorder *chain* using the profile's 3-mode Smart Routing configuration.

        ``conversation_id`` is accepted for call compatibility and is NOT a routing
        or cache input (Auto Intent v2 caches by request content). ``budget_gate`` /
        ``in_flight_provider`` feed the per-request governance constraints and
        ``hints`` carries trusted worker-role headers (non-authoritative).
        """
        chain = list(chain or [])
        if not chain or not profile or config is None:
            return None

        try:
            from .smart_routing import resolve_smart_chain
            handled, reordered = resolve_smart_chain(
                router=self,
                chain=chain,
                messages=messages,
                tools=tools,
                profile=profile,
                config=config,
                conversation_id=conversation_id,
                budget_gate=budget_gate,
                in_flight_provider=in_flight_provider,
                hints=hints,
                trace=trace,
            )
            if handled:
                return reordered
        except Exception as exc:  # noqa: BLE001 — fail open to static chain
            logger.warning("smart_routing_fallback", profile=profile, error=str(exc))
        return None

    def record_served(self, decision_id: int, provider: str, model: str) -> bool:
        """Record which provider/model actually served the request of *decision_id*.

        Called by the pipeline after a step succeeds. ``served_after_fallback`` is
        True when the serving provider differs from the one the decision selected —
        that is the failover the metrics read as ``served_mismatch``.
        """
        try:
            from .models import RoutingDecision, get_engine as _get_engine, get_session
            with get_session(_get_engine(self.db_path)) as session:
                row = session.query(RoutingDecision).filter(
                    RoutingDecision.id == int(decision_id)).first()
                if row is None:
                    return False
                row.served_provider = str(provider or "") or None
                row.served_model = str(model or "") or None
                row.served_after_fallback = bool(
                    row.provider and row.served_provider and row.provider != row.served_provider)
                session.commit()
                return True
        except Exception:  # noqa: BLE001 — observability must never break a request
            return False


# ── Singleton & Runtime component ────────────────────────────────────────────

_dynamic_router: Optional[CapabilityRouter] = None


def bind_runtime(rt: "Runtime") -> None:
    from . import runtime as _rt_mod
    _rt_mod.bind_active_runtime(rt)


def get_dynamic_router() -> CapabilityRouter:
    global _dynamic_router
    try:
        from . import runtime as _rt_mod
        rt = _rt_mod.get_runtime()
        if rt is not None:
            comp = rt.resolve("dynamic_router")
            if comp is not None and comp.router is not None:
                return comp.router
    except Exception:  # noqa: BLE001
        pass
    if _dynamic_router is None:
        _dynamic_router = CapabilityRouter(enabled=False)
    return _dynamic_router


def init_router(db_path: str = "data/costs.db", enabled: bool = False,
                cost_bias: float = DEFAULT_COST_BIAS) -> CapabilityRouter:
    global _dynamic_router
    _dynamic_router = CapabilityRouter(enabled=enabled, db_path=db_path, cost_bias=cost_bias)
    return _dynamic_router


def sync_router_enabled_from_settings() -> bool:
    """Backward-compatible helper; Smart Routing reads per-profile mode from config."""
    return False


class RouterComponent(Component):
    """The router as a runtime component."""

    name = "dynamic_router"
    requires = ["engine", "settings"]
    provides = ["dynamic_router"]

    def __init__(self, db_path: str = "data/costs.db", enabled: bool = False,
                 cost_bias: float = DEFAULT_COST_BIAS):
        super().__init__()
        self._db_path = db_path
        self._enabled = enabled
        self._cost_bias = cost_bias
        self.router: Optional[CapabilityRouter] = None

    @property
    def service(self) -> Optional[CapabilityRouter]:
        return self.router

    def setup(self, rt: "Runtime") -> Optional[Any]:  # noqa: ARG002
        self.router = CapabilityRouter(
            enabled=self._enabled,
            db_path=self._db_path,
            cost_bias=self._cost_bias,
        )
        return None


def _status_for_profile(router: CapabilityRouter, config: Optional[object],
                        profile: Optional[str]) -> dict:
    """Build one profile-scoped routing-status block."""
    mode = "static"
    smart_cfg: dict[str, Any] = {}
    if config is not None and profile:
        try:
            from .smart_routing import get_profile_smart_config
            smart_cfg = get_profile_smart_config(config, profile)
            mode = smart_cfg.get("mode", "static")
        except Exception:  # noqa: BLE001
            pass
    return {
        "enabled": mode in ("auto_tier", "auto_intent"),
        "mode": mode,
        "policy": mode,
        "min_score": 0.0,
        "route_by": mode,
        "route_by_effective": mode,
        "route_by_note": "",
        "tiers": smart_cfg.get("tiers") or {},
        "intents": smart_cfg.get("intents") or {},
        "default": smart_cfg.get("default") or "",
        "margin_gate": smart_cfg.get("margin_gate") or 0.0,
        "shadow": bool(smart_cfg.get("shadow")),
        "rules": [],
        "has_override": mode != "static",
    }


def routing_status(config: Optional[object] = None) -> dict:
    """Return a routing snapshot for the UI and ``GET /api/routing``."""
    router = get_dynamic_router()
    profile_names: list[str] = []
    providers: list[str] = []
    classifier: dict[str, Any] = {}
    try:
        if config is not None:
            profile_names = sorted((config.profiles or {}).keys())
            providers = sorted((config.providers or {}).keys())
            from .smart_routing import get_classifier_config
            classifier = get_classifier_config(config)
    except Exception:  # noqa: BLE001
        pass

    per_profile = {p: _status_for_profile(router, config, p) for p in profile_names}
    any_enabled = any(v.get("enabled") for v in per_profile.values())
    return {
        "enabled": any_enabled,
        "classifier": classifier,
        "per_profile": per_profile,
        "profiles": profile_names,
        "providers": providers,
        "recent_decisions": router.recent_decisions(limit=25),
    }


def intent_proposals(config: Optional[object] = None, profile: Optional[str] = None,
                     limit: int = 10) -> list[dict]:
    """Most→least proposed intents for *profile* (auto_intent), for rule recommendations."""
    if not profile:
        return []
    try:
        router = get_dynamic_router()
        return router.intent_proposals(profile, limit=limit)
    except Exception:  # noqa: BLE001
        return []
