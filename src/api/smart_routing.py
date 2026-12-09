"""Smart Routing — 2-mode Deterministic Smart Chains + Turn-1 Effort Classifier.

Two clean, mutually exclusive routing modes per profile:
  * ``static``    — walk the profile's ordered pool strictly top-to-bottom.
  * ``auto_tier`` — on Turn 1 of a conversation, send one tiny non-streaming
                    chat.completions call to a configured fast/cheap provider
                    already registered in LCP to classify effort into
                    ``trivial | standard | complex``, cache that tier for the
                    conversation (protecting prompt-cache hits), map it to
                    the profile's chosen model for that tier, and pick the
                    cheapest healthy provider serving it.

Configuration lives in ``config.raw["dynamic_routing"]`` (already persisted by
``config.save()`` in the DB-backed ``settings`` table), so no new migration is
needed:

    dynamic_routing:
      smart_classifier:
        provider: "deepseek"
        model: "deepseek-v4-flash"
        timeout_ms: 1500
      smart_profiles:
        l2:
          mode: "auto_tier"
          tiers:
            trivial: "deepseek-v4-flash"
            standard: "deepseek-v4-pro"
            complex: "claude-sonnet-5"
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Optional

from .logging_config import get_logger
from .message_norm import _content_text, _extract_intent_text

logger = get_logger("lcp.smart_routing")

MODES = ("static", "auto_tier")
TIERS = ("trivial", "standard", "complex")
DEFAULT_TIMEOUT_MS = 1500
MIN_TIMEOUT_MS = 200
MAX_TIMEOUT_MS = 15000
MAX_PROMPT_CHARS = 500
MAX_CACHE_ENTRIES = 4096

_TOKEN_RE = re.compile(r"[a-zA-Z0-9_\-]+")

# Thread-safe bounded LRU cache for Turn-1 conversation tier stickiness:
# (profile, conversation_id) -> tier ("trivial" | "standard" | "complex")
_tier_cache_lock = threading.Lock()
_tier_cache: OrderedDict[tuple[str, str], str] = OrderedDict()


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


# ── Turn-1 Conversation Tier Cache ───────────────────────────────────────────

def get_cached_tier(profile: str, conversation_id: Optional[str]) -> Optional[str]:
    if not profile or not conversation_id:
        return None
    key = (str(profile), str(conversation_id))
    with _tier_cache_lock:
        val = _tier_cache.get(key)
        if val is not None:
            _tier_cache.move_to_end(key)
        return val


def set_cached_tier(profile: str, conversation_id: Optional[str], tier: str) -> None:
    if not profile or not conversation_id or tier not in TIERS:
        return
    key = (str(profile), str(conversation_id))
    with _tier_cache_lock:
        _tier_cache[key] = tier
        _tier_cache.move_to_end(key)
        while len(_tier_cache) > MAX_CACHE_ENTRIES:
            _tier_cache.popitem(last=False)


def clear_tier_cache() -> None:
    with _tier_cache_lock:
        _tier_cache.clear()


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
    """Return ``{provider, model, timeout_ms, configured}``."""
    dr = _dr_dict(config)
    raw = dr.get("smart_classifier") if isinstance(dr.get("smart_classifier"), dict) else {}
    provider = str(raw.get("provider") or "").strip()
    model = str(raw.get("model") or "").strip()
    timeout_ms = clamp_timeout_ms(raw.get("timeout_ms", DEFAULT_TIMEOUT_MS))
    return {
        "provider": provider,
        "model": model,
        "timeout_ms": timeout_ms,
        "configured": bool(provider and model),
    }


def set_classifier_config(config: Any, provider: str, model: str,
                          timeout_ms: int = DEFAULT_TIMEOUT_MS) -> dict:
    """Persist the global Smart Routing classifier into ``config.raw``."""
    prov = str(provider or "").strip()
    mod = str(model or "").strip()
    t_ms = clamp_timeout_ms(timeout_ms)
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
        "provider": prov,
        "model": mod,
        "timeout_ms": t_ms,
    }
    config.save()
    return get_classifier_config(config)


def get_profile_smart_config(config: Any, profile: str) -> dict:
    """Return ``{mode, tiers: {trivial, standard, complex}, explicit}`` for *profile*."""
    dr = _dr_dict(config)
    profiles_map = dr.get("smart_profiles") if isinstance(dr.get("smart_profiles"), dict) else {}
    entry = profiles_map.get(profile) if isinstance(profiles_map.get(profile), dict) else None

    if entry is not None:
        raw_mode = str(entry.get("mode") or "static").strip().lower()
        mode = raw_mode if raw_mode in MODES else "static"
        raw_tiers = entry.get("tiers") if isinstance(entry.get("tiers"), dict) else {}
        tiers = {t: str(raw_tiers.get(t) or "").strip() for t in TIERS}
        return {"mode": mode, "tiers": tiers, "explicit": True}

    # No explicit smart config yet: stay honest and default to static.
    return {
        "mode": "static",
        "tiers": {t: "" for t in TIERS},
        "explicit": False,
    }


def set_profile_smart_config(config: Any, profile: str, mode: str,
                             tiers: Optional[dict] = None) -> dict:
    """Persist per-profile Smart Routing mode and tier-to-model mapping."""
    norm_mode = str(mode or "static").strip().lower()
    if norm_mode not in MODES:
        raise ValueError(f"Invalid routing mode {mode!r}; expected one of {', '.join(MODES)}")

    clean_tiers = {t: "" for t in TIERS}
    if isinstance(tiers, dict):
        for t in TIERS:
            clean_tiers[t] = str(tiers.get(t) or "").strip()

    dr = config.raw.setdefault("dynamic_routing", {})
    if not isinstance(dr, dict):
        dr = {}
        config.raw["dynamic_routing"] = dr
    sp = dr.setdefault("smart_profiles", {})
    if not isinstance(sp, dict):
        sp = {}
        dr["smart_profiles"] = sp
    sp[profile] = {"mode": norm_mode, "tiers": clean_tiers}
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

    # Clear cached conversation tiers for this profile so new mappings apply immediately.
    with _tier_cache_lock:
        for k in [k for k in _tier_cache if k[0] == profile]:
            _tier_cache.pop(k, None)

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


# ── Effort / Closed-Set Classifier HTTP Call ────────────────────────────────

_TIER_DESCRIPTIONS: dict[str, str] = {
    "trivial": "greetings, short factual lookups, quick rewrites, simple formatting",
    "standard": "normal coding, single-file edits, debugging, explanations",
    "complex": "multi-file architecture, subtle bugs, deep reasoning, system design",
}
_STRUCTURAL_TASKS = frozenset({"*", "vision", "has_tools", "short_turn"})
_LABEL_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_-]*", re.IGNORECASE)


def _normalise_allowed_labels(allowed_labels: Optional[list[str] | tuple[str, ...]]) -> list[str]:
    if not allowed_labels:
        return list(TIERS)
    out: list[str] = []
    seen: set[str] = set()
    for raw in allowed_labels:
        lbl = str(raw or "").strip().lower()
        if lbl and lbl not in seen:
            seen.add(lbl)
            out.append(lbl)
    return out or list(TIERS)


def _build_effort_prompt(text: str, allowed_labels: Optional[list[str] | tuple[str, ...]] = None) -> str:
    clipped = (text or "").strip()[:MAX_PROMPT_CHARS]
    labels = _normalise_allowed_labels(allowed_labels)
    choices_str = ", ".join(labels)
    bullet_lines = []
    for lbl in labels:
        if lbl in _TIER_DESCRIPTIONS:
            bullet_lines.append(f"- {lbl}: {_TIER_DESCRIPTIONS[lbl]}")
        else:
            bullet_lines.append(f"- {lbl}: requests specifically about or requiring {lbl.replace('_', ' ')}")
    bullets = "\n".join(bullet_lines)
    return (
        f"Classify this user request into ONE label from this exact list: {choices_str}.\n"
        f"{bullets}\n"
        f"Reply with ONLY one label from [{choices_str}] and nothing else.\n\n"
        f"Request: {clipped}"
    )


def _parse_tier_from_content(content: str,
                             allowed_labels: Optional[list[str] | tuple[str, ...]] = None) -> Optional[str]:
    if not isinstance(content, str) or not content.strip():
        return None
    labels = _normalise_allowed_labels(allowed_labels)
    allowed_set = set(labels)
    tokens = [t.lower() for t in _LABEL_TOKEN_RE.findall(content)]
    hits = [lbl for lbl in labels if lbl in tokens]
    if len(hits) == 1:
        return hits[0]
    # Also accept first token if the model added brief punctuation/explanation
    if tokens and tokens[0] in allowed_set:
        return tokens[0]
    return None


def _resolve_provider_api_key(provider_name: str, pdata: dict, engine: Any = None) -> Optional[str]:
    try:
        from .credential_store import get_credential_store
        store = get_credential_store(engine)
        if store is not None:
            stored = store.get(provider_name)
            if stored:
                return stored
    except Exception:  # noqa: BLE001
        pass
    env_name = pdata.get("api_key_env") or ""
    if env_name:
        return os.environ.get(env_name) or None
    return None


def _post_chat_completions(url: str, payload: dict, api_key: Optional[str],
                           timeout_s: float) -> tuple[int, str]:
    data = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return resp.status, resp.read().decode("utf-8", errors="replace")


def classify_effort(
    text: str,
    config: Any,
    engine: Any = None,
    provider_override: Optional[str] = None,
    model_override: Optional[str] = None,
    timeout_ms_override: Optional[int] = None,
    allowed_labels: Optional[list[str] | tuple[str, ...]] = None,
) -> EffortResult:
    """Call the configured fast/cheap provider to classify *text* into *allowed_labels*.

    Defaults to ``("trivial", "standard", "complex")``. Never raises.
    Respects the gateway's SSRF guard on ``api_base``.
    """
    t0 = time.monotonic()
    labels = _normalise_allowed_labels(allowed_labels)
    cfg = get_classifier_config(config)
    prov = (provider_override if provider_override is not None else cfg["provider"]).strip()
    mod = (model_override if model_override is not None else cfg["model"]).strip()
    t_ms = clamp_timeout_ms(timeout_ms_override if timeout_ms_override is not None else cfg["timeout_ms"])

    if not prov or not mod:
        return EffortResult(tier=None, error="No classifier model configured in Settings.")
    if not (text or "").strip():
        return EffortResult(tier=None, provider=prov, model=mod, error="Empty message.")

    providers = getattr(config, "providers", None) or {}
    pdata = providers.get(prov)
    if not isinstance(pdata, dict):
        return EffortResult(tier=None, provider=prov, model=mod,
                            error=f"Provider {prov!r} is not registered.")

    api_base = str(pdata.get("api_base") or "").strip().rstrip("/")
    if not api_base:
        return EffortResult(tier=None, provider=prov, model=mod,
                            error=f"Provider {prov!r} has no api_base URL.")

    # SSRF guard: every outbound operator-configured fetch goes through the same check.
    try:
        from ..server.endpoints import _validate_api_base_destination
        ssrf_err = _validate_api_base_destination(api_base)
        if ssrf_err:
            return EffortResult(tier=None, provider=prov, model=mod,
                                error=f"api_base blocked by SSRF guard: {ssrf_err}")
    except Exception:  # noqa: BLE001
        pass

    api_key = _resolve_provider_api_key(prov, pdata, engine=engine)
    url = api_base if api_base.endswith("/chat/completions") else (api_base + "/chat/completions")
    payload = {
        "model": mod,
        "messages": [{"role": "user", "content": _build_effort_prompt(text, labels)}],
        "temperature": 0,
        "max_tokens": 10,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": False},
    }

    try:
        status, body = _post_chat_completions(url, payload, api_key, t_ms / 1000.0)
    except Exception as exc:  # noqa: BLE001 — fail open on any network/timeout error
        lat = int((time.monotonic() - t0) * 1000)
        logger.warning("smart_classifier_failed", provider=prov, model=mod,
                       latency_ms=lat, error=str(exc)[:200])
        return EffortResult(tier=None, latency_ms=lat, provider=prov, model=mod,
                            error=str(exc)[:240])

    lat = int((time.monotonic() - t0) * 1000)
    if status != 200:
        return EffortResult(tier=None, latency_ms=lat, provider=prov, model=mod,
                            error=f"HTTP {status} from {prov}")

    try:
        doc = json.loads(body)
        content = doc["choices"][0]["message"]["content"]
    except Exception:
        return EffortResult(tier=None, latency_ms=lat, provider=prov, model=mod,
                            raw=body[:240], error="Unexpected response shape (missing choices[0].message.content)")

    tier = _parse_tier_from_content(content or "", labels)
    if tier is None:
        return EffortResult(tier=None, latency_ms=lat, provider=prov, model=mod,
                            raw=str(content)[:240],
                            error=f"Classifier returned unrecognized label (allowed={labels}): {str(content)[:80]!r}")

    logger.info("smart_classifier_ok", provider=prov, model=mod, tier=tier, latency_ms=lat)
    return EffortResult(tier=tier, latency_ms=lat, provider=prov, model=mod,
                        raw=str(content)[:240])


# ── Structural Signals (<1 ms, zero ML) ──────────────────────────────────────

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

def resolve_smart_chain(
    router: Any,
    chain: list[dict],
    messages: list[dict],
    tools: Optional[list[dict]],
    profile: str,
    config: Any,
    conversation_id: Optional[str] = None,
    engine: Any = None,
) -> tuple[bool, Optional[list[dict]]]:
    """Handle ``static`` / ``auto_tier`` when explicitly configured.

    Returns ``(handled, reordered_chain)``. When ``handled`` is False, the profile
    has no explicit Smart Routing config yet and the caller may fall through to
    its existing router path for full backward compatibility.
    """
    scfg = get_profile_smart_config(config, profile)
    if not scfg["explicit"]:
        return False, None

    mode = scfg["mode"]
    if mode == "static" or not chain:
        return True, None

    # 1. Circuit breaker gate — drop dead/tripped providers first.
    avail = [s for s in chain if router._provider_available(s, profile, config)]
    if not avail:
        return True, None

    sig = extract_structural_signals(messages, tools)
    signal_tag = (
        "vision" if sig["has_vision"]
        else ("has_tools" if sig["has_tools"] else ("short_turn" if sig["short_turn"] else "*"))
    )

    # 2. Deterministic block rules.
    avail, fired_blocks, _, _ = router._apply_blocks(avail, signal_tag, profile, config)
    if not avail:
        return True, None

    # 3. Deterministic prefer rules (explicit operator rules always win).
    target_model, preferred_provider, fired_prefer = router._resolve_prefer(
        avail, signal_tag, profile, config
    )
    fired_desc = [f["action"] for f in fired_blocks] + [f["action"] for f in fired_prefer]

    chosen_path = mode
    chosen_task = signal_tag
    note = ""

    # 4. Target model selection.
    if target_model is None:
        if mode == "auto_tier":
            mapped_tiers, custom_rule_tasks, distinct_models = _profile_classifier_space(
                router, config, profile, scfg, avail
            )
            pool_models = {s.get("model") for s in avail}

            # Skip the classifier completely when <=1 distinct model is mapped and
            # there are no custom rule labels to distinguish (0 ms, 0 tokens).
            if not custom_rule_tasks and len(distinct_models) <= 1:
                sole_tier = mapped_tiers[0] if mapped_tiers else "standard"
                sole_model = (scfg["tiers"].get(sole_tier) or "").strip()
                target_model = sole_model if (sole_model and sole_model in pool_models) else avail[0]["model"]
                chosen_task = sole_tier
                chosen_path = "auto_tier_skipped"
                note = f"Skipped classifier (<=1 distinct tier model) -> {target_model}"
            else:
                # Build the strict closed label set: only mapped tiers + active custom rule labels.
                tier_choices = mapped_tiers if len(distinct_models) > 1 else (mapped_tiers[:1] or ["standard"])
                allowed_labels = list(custom_rule_tasks) + [t for t in tier_choices if t not in custom_rule_tasks]

                cached = get_cached_tier(profile, conversation_id)
                if cached and cached in allowed_labels:
                    label = cached
                    chosen_path = "auto_tier_cached"
                    note = f"Turn-1 cached label={label}"
                else:
                    res = classify_effort(
                        sig["intent_text"], config, engine=engine, allowed_labels=allowed_labels
                    )
                    if res.tier and res.tier in allowed_labels:
                        label = res.tier
                        set_cached_tier(profile, conversation_id, label)
                        chosen_path = "auto_tier"
                        note = f"Classified label={label} via {res.provider}/{res.model} ({res.latency_ms}ms)"
                    else:
                        label = "standard" if "standard" in mapped_tiers else (mapped_tiers[0] if mapped_tiers else "standard")
                        chosen_path = "auto_tier_fallback"
                        note = f"Classifier fallback -> {label} ({res.error})"

                chosen_task = label
                if label in custom_rule_tasks:
                    # Evaluate block/prefer rules for the matched custom intent label.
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
                        note += f"; matched rule ({label}) -> {target_model}"

                if target_model is None:
                    fallback_tier = label if label in TIERS else ("standard" if "standard" in mapped_tiers else (mapped_tiers[0] if mapped_tiers else "standard"))
                    mapped = (scfg["tiers"].get(fallback_tier) or scfg["tiers"].get("standard") or "").strip()
                    pool_models = {s.get("model") for s in avail}
                    if mapped and mapped in pool_models:
                        target_model = mapped
                    else:
                        target_model = avail[0]["model"]
                        if mapped:
                            note += f"; mapped model {mapped!r} not in active pool, using {target_model}"
    else:
        note = f"Matched deterministic rule ({signal_tag}) -> {target_model}"

    # 5. Build provider-optimized chain for target_model + remaining pool fallback.
    result = router._build_chain_for_model(
        avail, target_model, preferred_provider, profile, config, task=chosen_task
    )
    if not result:
        return True, None

    head = result[0]
    head_unchanged = (head["provider"] == chain[0]["provider"]
                      and head["model"] == chain[0]["model"])
    try:
        from .router import ClassifyResult
        detail = ClassifyResult(
            task=chosen_task,
            path=chosen_path,
            intent_text=sig["intent_text"][:200],
            tool_count=sig["tool_count"],
        )
        router._record_decision({
            **router._decision_base(detail, messages, profile, mode, note, fired_desc),
            "action": "prefer" if fired_prefer else ("keep_default" if head_unchanged else "reorder"),
            "model": head["model"],
            "provider": head["provider"],
            "score": 1.0,
            "from_model": chain[0]["model"],
            "from_provider": chain[0]["provider"],
        })
    except Exception:  # noqa: BLE001 — telemetry must never block a request
        pass

    return True, result
