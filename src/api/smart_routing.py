"""Smart Routing — request-scoped classification + governance-aware chains.

Three mutually exclusive routing modes per profile:

  * ``static``      — walk the profile's ordered pool top-to-bottom (unchanged).
  * ``auto_tier``   — classify the newest genuine user instruction into
                      ``trivial | standard | complex`` and map the tier to a
                      model.
  * ``auto_intent`` — classify the instruction over the profile's closed intent
                      label set; the classifier returns a full percentage
                      ranking plus a proposed (argmax) intent, which is recorded
                      on ``RoutingDecision.base_intent`` / ``semantic_json``.

Auto Intent v2 (this module) changes three things about the v1 classifier path:

1. **Request-scoped classification cache** (``classification_cache.py``).
   v1 cached the Turn-1 label per ``(profile, conversation_id)`` and replayed it
   for the rest of the conversation, including across 50 tool calls and in
   unrelated new topics. v2 keys the cache on the classification INPUT (profile,
   mode, intent text, labels, descriptions, classifier backend/provider/model,
   prompt version) — never on ``conversation_id``, timestamps, balances or
   capacity. TTL 300 s, max 8192 entries, LRU, single-flight.

2. **Classification is not a decision.** The cached value is the classifier
   output (proposed label + full ranking + latency + usage). Hard governance
   constraints (breaker keyed on the RESOLVED base_url, vision support, context
   window, provider budget, capacity pooling) run on EVERY request — a cache hit
   cannot skip them because they are evaluated in ``routing_governance`` before
   and independently of classification. The confidence-margin gate is likewise
   re-applied per request from the current ranking.

3. **Swappable classifier.** ``classify_intent`` / ``classify_effort`` delegate
   to an ``IntentClassifier`` backend (``chat_completion`` | ``embedding`` |
   ``decision_model``) defined in ``intent_classifier.py``. The configured model
   (DeepSeek Flash today) is inventory, not code.

Configuration lives in ``config.raw["dynamic_routing"]``:

    dynamic_routing:
      smart_classifier:
        backend: "chat_completion"      # chat_completion | embedding | decision_model
        provider: "deepseek"
        model: "deepseek-flash"
        timeout_ms: 5000  # deepseek-v4-flash reasoning tail observed to 3.2s (staging)
      smart_profiles:
        coder:
          mode: "auto_intent"
          shadow: false                 # true = classify + record, do not reorder
          margin_gate: 0.15
          intents:
            implementation: "DeepSeek-V4.1-Flash-1214-DERISKED"
            qa:
              model: "deepseek-flash"
              description: "review, audit, tests, verification of existing work"
          default: "implementation"
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Optional

from . import intent_classifier as _ic
from . import intent_metrics as _metrics
from . import routing_governance as _gov
from .classification_cache import PROMPT_VERSION, get_default_cache
# The prompt builders / parsers / HTTP helper live in intent_classifier.py; they are
# re-exported here under their v1 names because callers and tests patch them on this
# module.
from .intent_classifier import (
    _TIER_DESCRIPTIONS,
    build_classifier as _build_classifier,
    build_effort_prompt as _build_effort_prompt,
    build_intent_prompt as _build_intent_prompt,
    intent_descriptions as _intent_descriptions,
    normalise_labels as _normalise_allowed_labels,
    parse_intent_ranks as _parse_intent_ranks,
    parse_tier_from_content as _parse_tier_from_content,
)
from .logging_config import get_logger
from .message_norm import _content_text, _extract_intent_text

logger = get_logger("lcp.smart_routing")

MODES = ("static", "auto_tier", "auto_intent")
TIERS = ("trivial", "standard", "complex")
DEFAULT_TIMEOUT_MS = 5000  # reasoning classifier p95 ~2s, max 3.2s observed on staging
MIN_TIMEOUT_MS = 200
MAX_TIMEOUT_MS = 15000
MAX_PROMPT_CHARS = 500
MAX_CACHE_ENTRIES = 4096

_TOKEN_RE = re.compile(r"[a-zA-Z0-9_\-]+")

# ── Request-scoped classification cache (Auto Intent v2) ─────────────────────
#
# v1 kept two conversation-sticky caches here ((profile, conversation_id) -> label).
# They are gone: see classification_cache.py for the content-addressed replacement.
# The wrappers below survive only so old callers/tests keep importing cleanly.

def get_cached_tier(profile: str, conversation_id: Optional[str]) -> Optional[str]:  # noqa: ARG001
    """Deprecated no-op: labels are cached by request content, never by conversation."""
    return None


def set_cached_tier(profile: str, conversation_id: Optional[str], tier: str) -> None:  # noqa: ARG001
    """Deprecated no-op."""
    return None


def get_cached_intent(profile: str, conversation_id: Optional[str]) -> Optional[str]:  # noqa: ARG001
    """Deprecated no-op."""
    return None


def set_cached_intent(profile: str, conversation_id: Optional[str], label: str) -> None:  # noqa: ARG001
    """Deprecated no-op."""
    return None


def clear_tier_cache() -> None:
    """Drop every cached classification (tier + intent share one content cache)."""
    get_default_cache().clear()


def clear_intent_cache() -> None:
    """Drop every cached classification (alias of clear_tier_cache)."""
    get_default_cache().clear()


def clear_classification_cache() -> None:
    get_default_cache().clear()


def classification_cache_snapshot() -> dict:
    return get_default_cache().snapshot()


@dataclass
class EffortResult:
    """Result of a single effort classification attempt (never raises)."""

    tier: Optional[str]
    latency_ms: int = 0
    provider: str = ""
    model: str = ""
    raw: str = ""
    error: str = ""
    cached: bool = False
    backend: str = ""
    usage: dict = field(default_factory=dict)
    cost_usd: float = 0.0


@dataclass
class IntentResult:
    """Result of a single ranked-intent classification attempt (never raises).

    ``proposed`` is the argmax intent (the one the router acts on). ``ranking``
    is the full ordered ``[(label, fraction), ...]`` the classifier returned,
    highest first, persisted to ``RoutingDecision.semantic_json`` for the
    recommendation loop. Fractions are 0.0–1.0 and sum to ~1.0.
    """

    proposed: Optional[str]
    ranking: Optional[list] = None  # list[tuple[str, float]]
    latency_ms: int = 0
    provider: str = ""
    model: str = ""
    usage: dict = field(default_factory=dict)  # provider token usage for the classification call (cost attribution)
    raw: str = ""
    error: str = ""
    cached: bool = False
    backend: str = ""
    cost_usd: float = 0.0


# ── Config Accessors (DB-backed via config.raw["dynamic_routing"]) ───────────

def _dr_dict(config: Any) -> dict:
    if config is None:
        return {}
    raw = getattr(config, "raw", None)
    if isinstance(raw, dict):
        dr = raw.get("dynamic_routing")
        if isinstance(dr, dict):
            return dr
    dr = getattr(config, "dynamic_routing", None)
    return dr if isinstance(dr, dict) else {}


def clamp_timeout_ms(value: Any) -> int:
    try:
        ms = int(value)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_MS
    return max(MIN_TIMEOUT_MS, min(MAX_TIMEOUT_MS, ms))


def get_classifier_config(config: Any) -> dict:
    """Return ``{backend, provider, model, timeout_ms, configured}``.

    ``backend`` is the IntentClassifier implementation (``chat_completion`` default,
    or ``embedding`` / ``decision_model``). An unknown value is returned verbatim so
    the decision record can show what was configured; ``intent_classifier`` degrades
    it to chat_completion at build time.
    """
    dr = _dr_dict(config)
    raw = dr.get("smart_classifier") if isinstance(dr.get("smart_classifier"), dict) else {}
    provider = str(raw.get("provider") or "").strip()
    model = str(raw.get("model") or "").strip()
    backend = str(raw.get("backend") or _ic.DEFAULT_BACKEND).strip().lower() or _ic.DEFAULT_BACKEND
    timeout_ms = clamp_timeout_ms(raw.get("timeout_ms", DEFAULT_TIMEOUT_MS))
    return {
        "backend": backend,
        "provider": provider,
        "model": model,
        "timeout_ms": timeout_ms,
        "configured": bool(provider and model),
    }


def set_classifier_config(config: Any, provider: str, model: str,
                          timeout_ms: int = DEFAULT_TIMEOUT_MS,
                          backend: str = _ic.DEFAULT_BACKEND) -> dict:
    """Persist the global Smart Routing classifier into ``config.raw``."""
    prov = str(provider or "").strip()
    mod = str(model or "").strip()
    t_ms = clamp_timeout_ms(timeout_ms)
    be = str(backend or _ic.DEFAULT_BACKEND).strip().lower()
    if be not in _ic.BACKENDS:
        raise ValueError(f"Unknown classifier backend {be!r}; expected one of {', '.join(_ic.BACKENDS)}")
    if prov and mod:
        providers = getattr(config, "providers", None) or {}
        if prov not in providers:
            raise ValueError(f"Unknown provider: {prov}")
    else:
        prov, mod = "", ""

    dr = config.raw.setdefault("dynamic_routing", {})
    if not isinstance(dr, dict):
        dr = {}
        config.raw["dynamic_routing"] = dr
    dr["smart_classifier"] = {
        "backend": be,
        "provider": prov,
        "model": mod,
        "timeout_ms": t_ms,
    }
    config.save()
    # The classifier identity is part of the cache key, so old entries are already
    # unreachable; clear anyway so a swap does not leave dead entries in the LRU.
    clear_classification_cache()
    return get_classifier_config(config)


def get_profile_smart_config(config: Any, profile: str) -> dict:
    """Return ``{mode, tiers, intents, default, margin_gate, explicit}`` for *profile*.

    ``intents`` is the auto_intent ``{label: model}`` map (empty for other modes);
    ``default`` is the fallback intent label used when classification fails or the
    margin gate suppresses a reorder; ``margin_gate`` is the per-profile
    confidence floor (0.0 = off).
    """
    dr = _dr_dict(config)
    profiles_map = dr.get("smart_profiles") if isinstance(dr.get("smart_profiles"), dict) else {}
    entry = profiles_map.get(profile) if isinstance(profiles_map.get(profile), dict) else None

    if entry is not None:
        raw_mode = str(entry.get("mode") or "static").strip().lower()
        mode = raw_mode if raw_mode in MODES else "static"
        raw_tiers = entry.get("tiers") if isinstance(entry.get("tiers"), dict) else {}
        tiers = {t: str(raw_tiers.get(t) or "").strip() for t in TIERS}
        # The intents map is {label: model}; keep only non-empty string entries and
        # preserve insertion order (the operator's most-important-first ordering).
        raw_intents = entry.get("intents")
        intents: dict[str, str] = {}
        intent_descriptions: dict[str, str] = {}
        if isinstance(raw_intents, dict):
            for lbl, val in raw_intents.items():
                l = str(lbl or "").strip().lower()
                # Two accepted shapes: {label: "model"} and
                # {label: {"model": m, "description": d}}.
                if isinstance(val, dict):
                    m = str(val.get("model") or "").strip()
                    d = str(val.get("description") or "").strip()
                else:
                    m = str(val or "").strip()
                    d = ""
                if l and m:
                    intents[l] = m
                    if d:
                        intent_descriptions[l] = d[:120]
                elif l and isinstance(val, dict):
                    # label with no model is unusable for routing; keep the label out.
                    continue
                elif l:
                    # Tolerate the legacy label-list shape: labels with no model mapping.
                    intents.setdefault(l, "")
        elif isinstance(raw_intents, list):
            for lbl in raw_intents:
                l = str(lbl or "").strip().lower()
                if l:
                    intents.setdefault(l, "")
        default = str(entry.get("default") or "").strip().lower()
        try:
            margin_gate = float(entry.get("margin_gate", 0.0) or 0.0)
        except (TypeError, ValueError):
            margin_gate = 0.0
        if not (0.0 <= margin_gate <= 1.0):
            margin_gate = 0.0
        return {
            "mode": mode,
            "tiers": tiers,
            "intents": intents,
            "intent_descriptions": intent_descriptions,
            "default": default,
            "margin_gate": margin_gate,
            "shadow": bool(entry.get("shadow", False)),
            "explicit": True,
        }

    # No explicit smart config yet: stay honest and default to static.
    return {
        "mode": "static",
        "tiers": {t: "" for t in TIERS},
        "intents": {},
        "intent_descriptions": {},
        "default": "",
        "margin_gate": 0.0,
        "shadow": False,
        "explicit": False,
    }


def _pool_models_for_profile(config: Any, profile: str) -> set[str]:
    """Distinct model names declared in *profile*'s chain (the routing pool)."""
    out: set[str] = set()
    try:
        profiles = getattr(config, "profiles", None) or {}
        pcfg = profiles.get(profile) if isinstance(profiles, dict) else None
        if not isinstance(pcfg, dict):
            return out
        for st in (pcfg.get("chain") or []):
            if isinstance(st, dict):
                m = str(st.get("model") or "").strip()
                if m:
                    out.add(m)
    except Exception:  # noqa: BLE001 — validation must never crash a save
        return set()
    return out


def set_profile_smart_config(config: Any, profile: str, mode: str,
                             tiers: Optional[dict] = None,
                             intents: Optional[dict] = None,
                             default: Optional[str] = None,
                             margin_gate: Optional[float] = None,
                             shadow: Optional[bool] = None) -> dict:
    """Persist per-profile Smart Routing mode, tier→model map, and (auto_intent) intent→model map.

    ``intents`` is a ``{label: model}`` mapping for ``auto_intent``; labels are
    lowercased and bounded (INTENTS_MAX × INTENT_MAX_LEN), and every mapped model
    must exist in the profile's routing pool. ``default`` is the fallback intent
    label. ``margin_gate`` (0–1) suppresses a reorder when the top two intents sit
    closer than the gate.
    """
    norm_mode = str(mode or "static").strip().lower()
    if norm_mode not in MODES:
        raise ValueError(f"Invalid routing mode {mode!r}; expected one of {', '.join(MODES)}")

    clean_tiers = {t: "" for t in TIERS}
    if isinstance(tiers, dict):
        for t in TIERS:
            clean_tiers[t] = str(tiers.get(t) or "").strip()

    # ── intent→model map (auto_intent) ──────────────────────────────────────
    from .config import INTENTS_MAX, INTENT_MAX_LEN
    pool = _pool_models_for_profile(config, profile)
    clean_intents: dict[str, Any] = {}
    if isinstance(intents, dict):
        if len(intents) > INTENTS_MAX:
            raise ValueError(f"Too many intents: {len(intents)} > {INTENTS_MAX}")
        for raw_lbl, raw_val in intents.items():
            lbl = str(raw_lbl or "").strip().lower()
            if isinstance(raw_val, dict):
                mdl = str(raw_val.get("model") or "").strip()
                desc = str(raw_val.get("description") or "").strip()
            else:
                mdl = str(raw_val or "").strip()
                desc = ""
            if not lbl:
                raise ValueError("Every intent needs a non-empty label")
            if len(lbl) > INTENT_MAX_LEN:
                raise ValueError(f"Intent '{lbl[:20]}…' exceeds {INTENT_MAX_LEN} chars")
            if not mdl:
                raise ValueError(f"Intent '{lbl}' must map to a model")
            if pool and mdl not in pool:
                raise ValueError(
                    f"Intent '{lbl}' maps to model {mdl!r} which is not in the "
                    f"routing pool for profile '{profile}'"
                )
            if desc and len(desc) > 120:
                raise ValueError(f"Intent '{lbl}' description exceeds 120 chars")
            if lbl in clean_intents:
                raise ValueError(f"Duplicate intent label: {lbl}")
            # Store the rich shape only when a description exists so {label: model}
            # rows stay byte-identical to what v1 wrote.
            clean_intents[lbl] = {"model": mdl, "description": desc} if desc else mdl

    clean_default = str(default or "").strip().lower()
    if clean_default and clean_intents and clean_default not in clean_intents:
        raise ValueError(
            f"default intent {clean_default!r} is not one of the configured intents"
        )
    if clean_default and len(clean_default) > INTENT_MAX_LEN:
        raise ValueError(f"default intent exceeds {INTENT_MAX_LEN} chars")

    clean_gate = 0.0
    if margin_gate is not None:
        if isinstance(margin_gate, bool) or not isinstance(margin_gate, (int, float)):
            raise ValueError("margin_gate must be a number between 0 and 1")
        clean_gate = float(margin_gate)
        if clean_gate != clean_gate or not 0.0 <= clean_gate <= 1.0:  # NaN-safe
            raise ValueError("margin_gate must be between 0 and 1 (0 disables)")

    dr = config.raw.setdefault("dynamic_routing", {})
    if not isinstance(dr, dict):
        dr = {}
        config.raw["dynamic_routing"] = dr
    sp = dr.setdefault("smart_profiles", {})
    if not isinstance(sp, dict):
        sp = {}
        dr["smart_profiles"] = sp
    prev_shadow = False
    prev = sp.get(profile) if isinstance(sp.get(profile), dict) else {}
    prev_shadow = bool(prev.get("shadow", False))
    entry_out: dict[str, Any] = {
        "mode": norm_mode,
        "tiers": clean_tiers,
        "intents": clean_intents,
        "default": clean_default,
        "margin_gate": clean_gate,
    }
    if shadow is not None:
        entry_out["shadow"] = bool(shadow)
    elif prev_shadow:
        # An edit that omits `shadow` must not silently switch shadow mode off.
        entry_out["shadow"] = True
    sp[profile] = entry_out
    config.save()

    # Keep the legacy per-profile router enabled switch in sync so
    # request_pipeline's `router.is_enabled(config, profile)` always agrees.
    try:
        from .cost_cache import get_settings
        st = get_settings()
        if st is not None:
            st.set(f"routing_enabled:{profile}", "true" if norm_mode != "static" else "false")
    except Exception:  # noqa: BLE001
        pass

    # No cache invalidation needed: the request-scoped cache is keyed on the label
    # space, so a changed intent map produces different keys while unchanged
    # classifications stay valid. Expired entries are pruned opportunistically.
    try:
        get_default_cache().purge_expired()
    except Exception:  # noqa: BLE001 — housekeeping must never fail a save
        pass

    return get_profile_smart_config(config, profile)


def available_classifier_models(config: Any) -> list[dict]:
    """All registered ``(provider, model)`` pairs suitable as a classifier choice."""
    out: list[dict] = []
    providers = getattr(config, "providers", None) or {}
    for pname in sorted(providers.keys()):
        pdata = providers[pname] or {}
        for m in (pdata.get("models") or []):
            ms = str(m).strip()
            if ms:
                out.append({
                    "provider": pname,
                    "model": ms,
                    "value": f"{pname}::{ms}",
                    "label": f"{pname} / {ms}",
                })
    return out


# ── Classifier entry points (delegating to IntentClassifier backends) ──────
#
# The prompt builders, parsers and the HTTP helpers live in intent_classifier.py
# (re-exported at the top of this module so existing callers/patches keep
# working). These two functions stay here because they are the seam the router
# calls and the tests patch; they resolve the configured backend and translate
# the backend result into the long-standing EffortResult / IntentResult shapes.

_STRUCTURAL_TASKS = frozenset({"*", "vision", "has_tools", "short_turn"})


def _resolve_provider_api_key(provider_name: str, pdata: dict, engine: Any = None) -> Optional[str]:
    return _ic.resolve_provider_api_key(provider_name, pdata, engine=engine)


def _post_chat_completions(url: str, payload: dict, api_key: Optional[str],
                           timeout_s: float) -> tuple[int, str]:
    """Single outbound HTTP seam for classifier calls (kept here; tests patch it)."""
    data = json.dumps(payload).encode("utf-8")
    # Cloudflare-fronted providers (commandcode*) block the default
    # "Python-urllib/x.y" User-Agent with 403 / error 1010 before auth is even
    # evaluated — always send a product UA instead.
    headers = {"Content-Type": "application/json", "User-Agent": "simple-lcp/0.8"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return resp.status, resp.read().decode("utf-8", errors="replace")


def _backend_for(config: Any, engine: Any = None,
                 provider_override: Optional[str] = None,
                 model_override: Optional[str] = None,
                 timeout_ms_override: Optional[int] = None):
    """The IntentClassifier for this call (configured backend, or an explicit override)."""
    cfg = get_classifier_config(config)
    if provider_override is None and model_override is None and timeout_ms_override is None:
        return _build_classifier(config, engine=engine)
    prov = (provider_override if provider_override is not None else cfg["provider"]).strip()
    mod = (model_override if model_override is not None else cfg["model"]).strip()
    if not prov or not mod:
        return None
    t_ms = clamp_timeout_ms(
        timeout_ms_override if timeout_ms_override is not None else cfg["timeout_ms"])
    cls = _ic._BACKEND_CLASSES.get(cfg["backend"]) or _ic.ChatCompletionClassifier
    return cls(config, prov, mod, timeout_ms=t_ms, engine=engine)


def classify_effort(
    text: str,
    config: Any,
    engine: Any = None,
    provider_override: Optional[str] = None,
    model_override: Optional[str] = None,
    timeout_ms_override: Optional[int] = None,
    allowed_labels: Optional[list[str] | tuple[str, ...]] = None,
) -> EffortResult:
    """Classify *text* into one label of *allowed_labels* through the configured backend.

    Never raises. Respects the gateway's SSRF guard on ``api_base``.
    """
    labels = _normalise_allowed_labels(allowed_labels)
    backend = _backend_for(config, engine, provider_override, model_override, timeout_ms_override)
    if backend is None:
        return EffortResult(tier=None, error="No classifier model configured in Settings.")
    res = backend.classify(text, labels, single_label=True)
    if res.error:
        logger.warning("smart_classifier_failed", provider=res.provider, model=res.model,
                       latency_ms=res.latency_ms, error=res.error[:200])
    else:
        logger.info("smart_classifier_ok", provider=res.provider, model=res.model,
                    tier=res.label, latency_ms=res.latency_ms)
    return EffortResult(tier=res.label, latency_ms=res.latency_ms, provider=res.provider,
                        model=res.model, raw=res.raw, error=res.error,
                        backend=res.backend, usage=res.usage or {}, cost_usd=res.cost_usd)


def classify_intent(
    text: str,
    config: Any,
    engine: Any = None,
    provider_override: Optional[str] = None,
    model_override: Optional[str] = None,
    timeout_ms_override: Optional[int] = None,
    allowed_labels: Optional[list[str] | tuple[str, ...]] = None,
    descriptions: Optional[dict[str, str]] = None,
) -> IntentResult:
    """Rank *text* over *allowed_labels* through the configured backend.

    Returns the proposed (argmax) intent plus the full normalised ranking. Never
    raises; respects the gateway's SSRF guard on ``api_base``.
    """
    labels = _normalise_allowed_labels(allowed_labels)
    backend = _backend_for(config, engine, provider_override, model_override, timeout_ms_override)
    if backend is None:
        return IntentResult(proposed=None, error="No classifier model configured in Settings.")
    res = backend.classify(text, labels, descriptions=descriptions)
    if res.error:
        logger.warning("smart_intent_classifier_failed", provider=res.provider, model=res.model,
                       latency_ms=res.latency_ms, error=res.error[:200])
    else:
        logger.info("smart_intent_classifier_ok", provider=res.provider, model=res.model,
                    proposed=res.proposed, labels=len(res.ranking or []),
                    latency_ms=res.latency_ms)
    return IntentResult(proposed=res.proposed, ranking=list(res.ranking or []) or None,
                        latency_ms=res.latency_ms, provider=res.provider, model=res.model,
                        usage=res.usage or {}, raw=res.raw, error=res.error,
                        backend=res.backend, cost_usd=res.cost_usd)


def extract_structural_signals(messages: list[dict], tools: Optional[list[dict]] = None) -> dict:
    """Fast, 100% deterministic request properties."""
    has_vision = False
    for m in messages or []:
        c = m.get("content")
        if isinstance(c, list):
            for part in c:
                if isinstance(part, dict) and part.get("type") in ("image_url", "image", "input_image"):
                    has_vision = True
                    break
        if has_vision:
            break
    intent_text, _ = _extract_intent_text(messages or [])
    words = len(intent_text.split())
    tool_count = len(tools) if tools else 0
    return {
        "has_vision": has_vision,
        "has_tools": tool_count > 0,
        "tool_count": tool_count,
        "short_turn": (words > 0 and words < 15 and tool_count == 0),
        "intent_text": intent_text,
    }


def _profile_classifier_space(
    router: Any,
    config: Any,
    profile: str,
    scfg: dict[str, Any],
    avail: list[dict],
) -> tuple[list[str], list[str], set[str]]:
    """Compute the closed label set for an ``auto_tier`` profile.

    Returns ``(mapped_tiers, custom_rule_tasks, distinct_tier_models)``:
      * ``mapped_tiers``: subset of ``TIERS`` that actually map to a model in the active pool.
      * ``custom_rule_tasks``: explicit non-structural ``task`` labels from active prefer/block rules.
      * ``distinct_tier_models``: distinct models across ``mapped_tiers``.
    """
    pool_models = {s.get("model") for s in avail if s.get("model")}
    tiers_map = scfg.get("tiers") or {}
    mapped_tiers = [
        t for t in TIERS
        if (tiers_map.get(t) or "").strip() and (tiers_map.get(t) or "").strip() in pool_models
    ]
    distinct_models = {(tiers_map.get(t) or "").strip() for t in mapped_tiers}

    custom_tasks: list[str] = []
    seen: set[str] = set()
    rules_fn = getattr(router, "_rules", None)
    if callable(rules_fn):
        try:
            rules = rules_fn(config, profile) or []
            if isinstance(rules, (list, tuple)):
                for r in rules:
                    if not isinstance(r, dict) or r.get("enabled") is False:
                        continue
                    if r.get("action") not in ("prefer", "block"):
                        continue
                    rprof = (r.get("profile") or "*").strip()
                    if rprof not in ("*", profile):
                        continue
                    rtask = (r.get("task") or "").strip().lower()
                    if (
                        rtask
                        and rtask not in _STRUCTURAL_TASKS
                        and rtask not in TIERS
                        and rtask not in seen
                    ):
                        seen.add(rtask)
                        custom_tasks.append(rtask)
        except Exception:  # noqa: BLE001 — mocked routers degrade cleanly
            pass
    return mapped_tiers, custom_tasks, distinct_models


# ── Unified Smart Chain Resolver ─────────────────────────────────────────────

def _request_tokens(messages: list[dict], tools: Optional[list[dict]]) -> int:
    """Token estimate for the context-window constraint (0 when unavailable)."""
    try:
        from .cost_estimator import count_tokens
        from .router import _strip_client_context_from_messages
        return int(count_tokens(_strip_client_context_from_messages(messages or []), tools))
    except Exception:  # noqa: BLE001 — a missing estimator just skips the constraint
        return 0


def _append_tail(result: list[dict], tail: list[dict]) -> list[dict]:
    """Re-append soft-deprioritised steps (capacity) not already in *result*."""
    if not tail:
        return result
    present = {(s.get("provider"), s.get("model")) for s in result}
    out = list(result)
    for step in tail:
        k = (step.get("provider"), step.get("model"))
        if k not in present:
            out.append(step)
            present.add(k)
    return out


def resolve_smart_chain(
    router: Any,
    chain: list[dict],
    messages: list[dict],
    tools: Optional[list[dict]],
    profile: str,
    config: Any,
    conversation_id: Optional[str] = None,  # noqa: ARG001 — kept for call compatibility; NOT a cache key
    engine: Any = None,
    budget_gate: Optional[Any] = None,
    in_flight_provider: Optional[Any] = None,
    hints: Optional[dict] = None,
    trace: Optional[dict] = None,
) -> tuple[bool, Optional[list[dict]]]:
    """Handle ``static`` / ``auto_tier`` / ``auto_intent`` when explicitly configured.

    Returns ``(handled, reordered_chain)``. When ``handled`` is False the profile has
    no explicit Smart Routing config yet and the caller may fall through to its
    existing router path.

    Order of operations (v2): governance constraints → deterministic rules →
    classification (request-scoped cache) → margin gate → selection. Governance
    and the gate run on every request, including cache hits.

    ``trace`` (when a dict) is filled with ``decision_id``/``selected_provider``/
    ``selected_model`` so the pipeline can record which provider actually served.
    """
    scfg = get_profile_smart_config(config, profile)
    if not scfg["explicit"]:
        return False, None

    mode = scfg["mode"]
    if mode == "static" or not chain:
        return True, None

    # ── 1. Governance: hard constraints, evaluated per request, never cached ──
    sig = extract_structural_signals(messages, tools)
    request_tokens = _request_tokens(messages, tools)
    hints = hints if isinstance(hints, dict) else {}
    gv = _gov.apply_hard_constraints(chain, config, _gov.make_context(
        config, profile=profile, has_vision=sig["has_vision"],
        request_tokens=request_tokens, tool_count=sig["tool_count"],
        budget_gate=budget_gate,
        provider_available=lambda step: router._provider_available(step, profile, config),
        in_flight_provider=in_flight_provider,
        agent_role=hints.get("role"),
    ))
    _metrics.note_exclusions(gv.reason_counts())
    avail = list(gv.eligible)
    soft_tail = list(gv.deprioritised)
    if not avail:
        if soft_tail:
            # Everything eligible is only capacity-busy: keep them as fallbacks.
            avail, soft_tail = list(soft_tail), []
        else:
            _metrics.note_fallback(profile, "no_eligible_candidates")
            return True, None

    signal_tag = (
        "vision" if sig["has_vision"]
        else ("has_tools" if sig["has_tools"] else ("short_turn" if sig["short_turn"] else "*"))
    )

    # ── 2. Deterministic block rules. ────────────────────────────────────────
    avail, fired_blocks, _, _ = router._apply_blocks(avail, signal_tag, profile, config)
    if not avail:
        _metrics.note_fallback(profile, "all_blocked")
        return True, None

    # ── 3. Deterministic prefer rules (operator intent outranks the classifier). ──
    target_model, preferred_provider, fired_prefer = router._resolve_prefer(
        avail, signal_tag, profile, config
    )
    fired_desc = [f["action"] for f in fired_blocks] + [f["action"] for f in fired_prefer]

    chosen_path = mode
    chosen_task = signal_tag
    note = ""
    base_intent_label: Optional[str] = None
    intent_ranking: list = []
    selection_reason = "rule_prefer" if fired_prefer else "static_head"
    csrc: Optional[str] = "skipped"
    clat: Optional[int] = None
    cconf: Optional[float] = None
    cmargin: Optional[float] = None
    cbackend: Optional[str] = None
    cprov: Optional[str] = None
    cmodel: Optional[str] = None
    ccost: Optional[float] = None

    def _note_classification(res: Any, source: str, error: bool) -> None:
        nonlocal csrc, clat, cconf, cmargin, cbackend, cprov, cmodel, ccost
        csrc = "error" if error else source
        cbackend = getattr(res, "backend", None) or None
        cprov = getattr(res, "provider", None) or None
        cmodel = getattr(res, "model", None) or None
        if source == "classifier":
            clat = getattr(res, "latency_ms", None)
            ccost = getattr(res, "cost_usd", 0.0) or 0.0
        _metrics.note_classification(
            csrc, latency_ms=(getattr(res, "latency_ms", 0) or 0) if source == "classifier" else 0,
            cost_usd=(getattr(res, "cost_usd", 0.0) or 0.0) if source == "classifier" else 0.0,
            error=error,
        )

    # A trusted role hint is part of the classification INPUT (and therefore of the
    # cache key); untrusted callers pass hints={} so nothing changes.
    hint_text = _gov.role_hint_text(hints)
    cls_text = (hint_text + sig["intent_text"]) if hint_text else sig["intent_text"]
    cache = get_default_cache()
    ccfg = get_classifier_config(config)

    # ── 4. Target model selection. ───────────────────────────────────────────
    if target_model is None:
        if mode == "auto_tier":
            mapped_tiers, custom_rule_tasks, distinct_models = _profile_classifier_space(
                router, config, profile, scfg, avail
            )
            pool_models = {s.get("model") for s in avail}

            # Skip the classifier when <=1 distinct model is mapped and there are no
            # custom rule labels to distinguish (0 ms, 0 tokens).
            if not custom_rule_tasks and len(distinct_models) <= 1:
                sole_tier = mapped_tiers[0] if mapped_tiers else "standard"
                sole_model = (scfg["tiers"].get(sole_tier) or "").strip()
                target_model = sole_model if (sole_model and sole_model in pool_models) else avail[0]["model"]
                chosen_task = sole_tier
                chosen_path = "auto_tier_skipped"
                selection_reason = "tier_skip_sole"
                note = f"Skipped classifier (<=1 distinct tier model) -> {target_model}"
            else:
                tier_choices = mapped_tiers if len(distinct_models) > 1 else (mapped_tiers[:1] or ["standard"])
                allowed_labels = list(custom_rule_tasks) + [t for t in tier_choices if t not in custom_rule_tasks]

                ckey = cache.build_key({
                    "kind": "tier", "version": PROMPT_VERSION, "profile": profile, "mode": mode,
                    "text": cls_text, "labels": allowed_labels,
                    "backend": ccfg["backend"], "provider": ccfg["provider"],
                    "model": ccfg["model"],
                })
                res, source = cache.get_or_compute(
                    ckey, lambda: classify_effort(sig["intent_text"] if not hint_text else cls_text,
                                                  config, engine=engine, allowed_labels=allowed_labels),
                )
                _note_classification(res, source, bool(res.error))
                if res.tier and res.tier in allowed_labels:
                    label = res.tier
                    chosen_path = "auto_tier_cached" if source in ("cache", "coalesced") else "auto_tier"
                    selection_reason = "tier_map"
                    note = (f"Classified label={label} via {res.provider}/{res.model} "
                            f"({res.latency_ms}ms, {csrc})")
                else:
                    label = "standard" if "standard" in mapped_tiers else (mapped_tiers[0] if mapped_tiers else "standard")
                    chosen_path = "auto_tier_fallback"
                    selection_reason = "tier_fallback"
                    _metrics.note_fallback(profile, "classifier_error")
                    note = f"Classifier fallback -> {label} ({res.error})"

                chosen_task = label
                if label in custom_rule_tasks:
                    avail_after, rule_blocks, _, _ = router._apply_blocks(avail, label, profile, config)
                    if avail_after:
                        avail = avail_after
                    fired_desc.extend(f["action"] for f in rule_blocks)
                    r_model, r_prov, r_prefer = router._resolve_prefer(avail, label, profile, config)
                    if r_prefer:
                        fired_prefer = list(fired_prefer) + list(r_prefer)
                        fired_desc.extend(f["action"] for f in r_prefer)
                    if r_model:
                        target_model = r_model
                        preferred_provider = r_prov
                        selection_reason = "tier_rule"
                        note += f"; matched rule ({label}) -> {target_model}"

                if target_model is None:
                    fallback_tier = label if label in TIERS else (
                        "standard" if "standard" in mapped_tiers
                        else (mapped_tiers[0] if mapped_tiers else "standard"))
                    mapped = (scfg["tiers"].get(fallback_tier) or scfg["tiers"].get("standard") or "").strip()
                    pool_models = {s.get("model") for s in avail}
                    if mapped and mapped in pool_models:
                        target_model = mapped
                    else:
                        target_model = avail[0]["model"]
                        if mapped:
                            note += f"; mapped model {mapped!r} not in active pool, using {target_model}"

        elif mode == "auto_intent":
            intents_map = dict(scfg.get("intents") or {})  # {label: model}
            # Spec §8: classify against the profile's CONFIGURED taxonomy, never against
            # whichever models happen to be eligible right now. If the model mapped to
            # the winning intent is unavailable the task is still that intent; the
            # SELECTION step picks an alternative eligible model (below). That also
            # keeps the request-scoped cache key stable across provider outages.
            taxonomy = {lbl: mdl for lbl, mdl in intents_map.items() if (mdl or "").strip()}
            default_lbl = (scfg.get("default") or "").strip()
            gate = float(scfg.get("margin_gate") or 0.0)

            if not taxonomy:
                target_model = avail[0]["model"]
                chosen_path = "auto_intent_skipped"
                selection_reason = "no_intents_configured"
                note = "No intents configured -> static head"
            else:
                labels = list(taxonomy.keys())
                descs = dict(scfg.get("intent_descriptions") or {})
                ckey = cache.build_key({
                    "kind": "intent", "version": PROMPT_VERSION, "profile": profile, "mode": mode,
                    "text": cls_text, "labels": labels,
                    "descriptions": [descs.get(l, "") for l in labels],
                    "backend": ccfg["backend"], "provider": ccfg["provider"],
                    "model": ccfg["model"],
                })
                res, source = cache.get_or_compute(
                    ckey, lambda: classify_intent(
                        sig["intent_text"] if not hint_text else cls_text, config, engine=engine,
                        allowed_labels=labels, descriptions=descs,
                    ),
                )
                _note_classification(res, source, bool(res.error))
                ranking = list(res.ranking or [])
                intent_ranking = ranking
                cconf = ranking[0][1] if ranking else None
                cmargin = (ranking[0][1] - ranking[1][1]) if len(ranking) >= 2 else None
                int_label: Optional[str] = None
                if res.proposed and res.proposed in taxonomy:
                    int_label = res.proposed
                    chosen_path = "auto_intent_cached" if source in ("cache", "coalesced") else "auto_intent"
                    note = (f"Proposed intent={int_label} via {res.provider}/{res.model} "
                            f"({res.latency_ms}ms, {csrc})")
                else:
                    int_label = default_lbl if default_lbl in taxonomy else None
                    chosen_path = "auto_intent_fallback"
                    selection_reason = "intent_fallback"
                    _metrics.note_fallback(profile, "classifier_error")
                    note = f"Intent classifier fallback ({res.error})"

                # Margin gate: applied from the CURRENT ranking on every request, so a
                # cache hit cannot walk past it either. Top two sitting closer than the
                # gate is a coin flip -> do not reorder, the static head stands.
                suppress = False
                if gate > 0.0 and len(ranking) >= 2:
                    if (ranking[0][1] - ranking[1][1]) < gate:
                        suppress = True
                if suppress:
                    target_model = avail[0]["model"]
                    chosen_path = "auto_intent_margin_gate"
                    selection_reason = "margin_gate"
                    _metrics.note_fallback(profile, "margin_gate")
                    note = (f"Margin gate: top two within {gate} "
                            f"({ranking[0][0]} {ranking[0][1]:.2f} vs "
                            f"{ranking[1][0]} {ranking[1][1]:.2f}) -> static head")
                    chosen_task = ranking[0][0]
                    base_intent_label = ranking[0][0]
                elif int_label is not None:
                    chosen_task = int_label
                    base_intent_label = int_label
                    mapped = (taxonomy.get(int_label) or "").strip()
                    # Deterministic rules on the intent label win over the mapping.
                    avail_after, rule_blocks, _, _ = router._apply_blocks(avail, int_label, profile, config)
                    if avail_after:
                        avail = avail_after
                    fired_desc.extend(f["action"] for f in rule_blocks)
                    r_model, r_prov, r_prefer = router._resolve_prefer(avail, int_label, profile, config)
                    if r_prefer:
                        fired_prefer = list(fired_prefer) + list(r_prefer)
                        fired_desc.extend(f["action"] for f in r_prefer)
                    if r_model:
                        target_model = r_model
                        preferred_provider = r_prov
                        selection_reason = "intent_rule"
                        note += f"; matched rule ({int_label}) -> {target_model}"
                    else:
                        pool_after = {s.get("model") for s in avail}
                        if mapped and mapped in pool_after:
                            target_model = mapped
                            selection_reason = "intent_map"
                        else:
                            # Alternative eligible model (§8): the default intent's
                            # model when it can serve, else the static head. Recorded
                            # as intent_map_unavailable, never as a re-classification.
                            alt = (taxonomy.get(default_lbl) or "").strip() if default_lbl else ""
                            if alt and alt in pool_after:
                                target_model = alt
                                selection_reason = "intent_map_unavailable_default"
                            else:
                                target_model = avail[0]["model"]
                                selection_reason = "intent_map_unavailable"
                            if mapped:
                                note += (f"; mapped model {mapped!r} not in active "
                                         f"pool, using {target_model}")
                else:
                    target_model = avail[0]["model"]
                    chosen_path = "auto_intent_fallback"
                    selection_reason = "no_default_intent"
                    note += "; no default intent -> static head"
                    base_intent_label = None
    else:
        selection_reason = "rule_prefer"
        note = f"Matched deterministic rule ({signal_tag}) -> {target_model}"

    # ── 5. Build chain for target_model, keeping capacity-limited steps as tail. ──
    result = router._build_chain_for_model(
        avail, target_model, preferred_provider, profile, config, task=chosen_task
    )
    if not result:
        _metrics.note_fallback(profile, "chain_build_empty")
        return True, None
    result = _append_tail(result, soft_tail)

    head = result[0]
    head_unchanged = (head["provider"] == chain[0]["provider"]
                      and head["model"] == chain[0]["model"])
    shadow = bool(scfg.get("shadow"))
    if shadow:
        # Shadow mode: classification, governance and selection all ran and were
        # measured, but the upstream chain is NOT reordered.
        shadow_path = f"{mode}_shadow"
        shadow_note = f"shadow: would pick {head['provider']}/{head['model']} ({selection_reason}); {note}"
    else:
        shadow_path = chosen_path
        shadow_note = note

    try:
        from .router import ClassifyResult
        detail = ClassifyResult(
            task=chosen_task,
            path=shadow_path,
            intent_text=sig["intent_text"][:200],
            tool_count=sig["tool_count"],
        )
        decision = {
            **router._decision_base(detail, messages, profile, mode, shadow_note, fired_desc),
            "action": "shadow" if shadow else ("prefer" if fired_prefer else "keep_default" if head_unchanged else "reorder"),
            "model": head["model"],
            "provider": head["provider"],
            "score": 1.0,
            "from_model": chain[0]["model"],
            "from_provider": chain[0]["provider"],
            "base_intent": base_intent_label,
            "semantic_json": (json.dumps(intent_ranking) if intent_ranking else None),
            "classification_source": csrc,
            "confidence": cconf,
            "margin": cmargin,
            "classification_latency_ms": clat,
            "classifier_backend": cbackend,
            "classifier_provider": cprov,
            "classifier_model": cmodel,
            "classifier_cost_usd": ccost,
            "selection_reason": "shadow" if shadow else selection_reason,
            "excluded_json": (json.dumps(gv.exclusions) if gv.exclusions else None),
            "agent_role": hints.get("role") or None,
        }
        decided = router._record_decision(decision)
        if isinstance(trace, dict):
            trace["selected_provider"] = head["provider"]
            trace["selected_model"] = head["model"]
            if isinstance(decided, int):
                trace["decision_id"] = decided
        if shadow:
            _metrics.note_classification("shadow")
    except Exception:  # noqa: BLE001 — telemetry must never block a request
        pass
    _metrics.note_selection(profile, "shadow" if shadow else selection_reason)

    if shadow:
        return True, None
    return True, result
