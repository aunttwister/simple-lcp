"""Smart Routing — 3-mode Deterministic Smart Chains + Turn-1 Classifiers.

Three clean, mutually exclusive routing modes per profile:
  * ``static``      — walk the profile's ordered pool strictly top-to-bottom.
  * ``auto_tier``   — on Turn 1 of a conversation, send one tiny non-streaming
                      chat.completions call to a configured fast/cheap provider
                      already registered in LCP to classify effort into
                      ``trivial | standard | complex``, cache that tier for the
                      conversation (protecting prompt-cache hits), map it to
                      the profile's chosen model for that tier, and pick the
                      cheapest healthy provider serving it.
  * ``auto_intent`` — same Turn-1 call, but the closed label set is the
                      profile's user-defined intents with per-intent model
                      mappings. The classifier returns a full percentage
                      ranking plus a proposed (argmax) intent; the proposed
                      intent is persisted to ``RoutingDecision.base_intent`` and
                      the ranking to ``semantic_json`` so the UI can recommend
                      a deterministic rule for the most-frequently proposed
                      intents (sorted most → least proposed).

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
from dataclasses import dataclass, field
from typing import Any, Optional

from .logging_config import get_logger
from .message_norm import _content_text, _extract_intent_text

logger = get_logger("lcp.smart_routing")

MODES = ("static", "auto_tier", "auto_intent")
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

# Same cache shape, separate namespace, for auto_intent: the proposed intent
# label chosen on Turn 1 sticks for the rest of the conversation, exactly like
# the tier does for auto_tier (protects prompt-cache hits on later turns).
_intent_cache: OrderedDict[tuple[str, str], str] = OrderedDict()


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


def get_cached_intent(profile: str, conversation_id: Optional[str]) -> Optional[str]:
    if not profile or not conversation_id:
        return None
    key = (str(profile), str(conversation_id))
    with _tier_cache_lock:
        val = _intent_cache.get(key)
        if val is not None:
            _intent_cache.move_to_end(key)
        return val


def set_cached_intent(profile: str, conversation_id: Optional[str], label: str) -> None:
    if not profile or not conversation_id or not label:
        return
    key = (str(profile), str(conversation_id))
    with _tier_cache_lock:
        _intent_cache[key] = str(label)
        _intent_cache.move_to_end(key)
        while len(_intent_cache) > MAX_CACHE_ENTRIES:
            _intent_cache.popitem(last=False)


def clear_intent_cache() -> None:
    with _tier_cache_lock:
        _intent_cache.clear()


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
        if isinstance(raw_intents, dict):
            for lbl, mdl in raw_intents.items():
                l = str(lbl or "").strip().lower()
                m = str(mdl or "").strip()
                if l and m:
                    intents[l] = m
        elif isinstance(raw_intents, list):
            # Tolerate the legacy label-list shape: labels with no model mapping.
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
            "default": default,
            "margin_gate": margin_gate,
            "explicit": True,
        }

    # No explicit smart config yet: stay honest and default to static.
    return {
        "mode": "static",
        "tiers": {t: "" for t in TIERS},
        "intents": {},
        "default": "",
        "margin_gate": 0.0,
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
                             margin_gate: Optional[float] = None) -> dict:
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
    clean_intents: dict[str, str] = {}
    if isinstance(intents, dict):
        if len(intents) > INTENTS_MAX:
            raise ValueError(f"Too many intents: {len(intents)} > {INTENTS_MAX}")
        for raw_lbl, raw_mdl in intents.items():
            lbl = str(raw_lbl or "").strip().lower()
            mdl = str(raw_mdl or "").strip()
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
            if lbl in clean_intents:
                raise ValueError(f"Duplicate intent label: {lbl}")
            clean_intents[lbl] = mdl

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
    sp[profile] = {
        "mode": norm_mode,
        "tiers": clean_tiers,
        "intents": clean_intents,
        "default": clean_default,
        "margin_gate": clean_gate,
    }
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

    # Clear cached conversation labels for this profile so new mappings apply immediately.
    with _tier_cache_lock:
        for k in [k for k in _tier_cache if k[0] == profile]:
            _tier_cache.pop(k, None)
        for k in [k for k in _intent_cache if k[0] == profile]:
            _intent_cache.pop(k, None)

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
    # Cloudflare-fronted providers (commandcode*) block the default
    # "Python-urllib/x.y" User-Agent with 403 / error 1010 before auth is even
    # evaluated — always send a product UA instead.
    headers = {"Content-Type": "application/json", "User-Agent": "simple-lcp/0.7"}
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


# ── Ranked-Intent Classifier (auto_intent) ──────────────────────────────────

_MAX_INTENT_DESC_CHARS = 120


def _intent_descriptions(intents: Optional[dict], labels: list[str]) -> dict[str, str]:
    """Pull any per-intent ``description`` text out of the intents mapping.

    Accepts either ``{label: model}`` (no descriptions) or
    ``{label: {"model": m, "description": d}}`` (rich). Returns label→description
    for labels that have one.
    """
    out: dict[str, str] = {}
    if not isinstance(intents, dict):
        return out
    for lbl in labels:
        v = intents.get(lbl)
        if isinstance(v, dict):
            d = str(v.get("description") or "").strip()
            if d:
                out[lbl] = d[:_MAX_INTENT_DESC_CHARS]
    return out


def _build_intent_prompt(text: str, labels: Optional[list[str] | tuple[str, ...]] = None,
                         descriptions: Optional[dict[str, str]] = None) -> str:
    """Ask the model to rank *all* labels as percentages plus propose one winner."""
    clipped = (text or "").strip()[:MAX_PROMPT_CHARS]
    labels = _normalise_allowed_labels(labels)
    descs = descriptions or {}
    choices_str = ", ".join(labels)
    bullet_lines = []
    for lbl in labels:
        if lbl in descs:
            bullet_lines.append(f"- {lbl}: {descs[lbl]}")
        else:
            bullet_lines.append(f"- {lbl}: requests specifically about or requiring {lbl.replace('_', ' ')}")
    bullets = "\n".join(bullet_lines)
    return (
        f"Score how well this user request matches EACH intent from this exact list: {choices_str}.\n"
        f"{bullets}\n"
        f"Give a whole-number percentage for every intent (they should add up to about 100), "
        f"one per line as `label: NN%`. Then give one final line `proposed: <label>` naming the "
        f"single best-matching intent.\n"
        f"Use ONLY labels from [{choices_str}]. Do not explain.\n\n"
        f"Request: {clipped}"
    )


_INTENT_LINE_RE = re.compile(
    r"^\s*[-*]?\s*([a-z0-9][a-z0-9_-]*)\s*[:=]?\s*(\d{1,3})\s*%?\s*$",
    re.IGNORECASE,
)
_PROPOSED_RE = re.compile(r"proposed\s*[:=]\s*([a-z0-9][a-z0-9_-]*)", re.IGNORECASE)


def _parse_intent_ranks(content: str,
                        allowed_labels: Optional[list[str] | tuple[str, ...]] = None,
                        ) -> tuple[Optional[str], list]:
    """Parse a ranked-intent reply into ``(proposed_label, [(label, fraction), ...])``.

    Returns ``(None, [])`` on any parse failure so the caller fail-opens. Fractions
    are normalized to sum ~1.0. ``proposed`` is the explicit ``proposed:`` line when
    it names an allowed label, else the argmax of the ranking.
    """
    if not isinstance(content, str) or not content.strip():
        return None, []
    labels = _normalise_allowed_labels(allowed_labels)
    allowed = set(labels)

    scores: dict[str, float] = {}
    for raw in content.splitlines():
        line = raw.strip()
        if not line or line.lower().startswith("proposed"):
            continue
        m = _INTENT_LINE_RE.match(line)
        if not m:
            continue
        lbl = m.group(1).lower()
        pct = float(m.group(2))
        if lbl in allowed and pct <= 100.0:
            # Keep the highest reading if the model repeats a label.
            scores[lbl] = max(scores.get(lbl, 0.0), pct)

    if not scores:
        return None, []

    total = sum(scores.values())
    if total <= 0:
        return None, []
    ranking = sorted(
        [(lbl, round(pct / total, 4)) for lbl, pct in scores.items()],
        key=lambda t: t[1],
        reverse=True,
    )

    m = _PROPOSED_RE.search(content)
    proposed = m.group(1).lower() if m else None
    if proposed not in allowed:
        proposed = ranking[0][0] if ranking else None
    return proposed, ranking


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
    """Call the configured fast/cheap provider to RANK *text* over *allowed_labels*.

    Returns the proposed (argmax) intent plus the full normalized ranking. Never
    raises; respects the gateway's SSRF guard on ``api_base``. Unlike
    ``classify_effort`` this asks for a distribution, so ``max_tokens`` scales with
    the label count.
    """
    t0 = time.monotonic()
    labels = _normalise_allowed_labels(allowed_labels)
    cfg = get_classifier_config(config)
    prov = (provider_override if provider_override is not None else cfg["provider"]).strip()
    mod = (model_override if model_override is not None else cfg["model"]).strip()
    t_ms = clamp_timeout_ms(timeout_ms_override if timeout_ms_override is not None else cfg["timeout_ms"])

    if not prov or not mod:
        return IntentResult(proposed=None, error="No classifier model configured in Settings.")
    if not (text or "").strip():
        return IntentResult(proposed=None, provider=prov, model=mod, error="Empty message.")

    providers = getattr(config, "providers", None) or {}
    pdata = providers.get(prov)
    if not isinstance(pdata, dict):
        return IntentResult(proposed=None, provider=prov, model=mod,
                            error=f"Provider {prov!r} is not registered.")

    api_base = str(pdata.get("api_base") or "").strip().rstrip("/")
    if not api_base:
        return IntentResult(proposed=None, provider=prov, model=mod,
                            error=f"Provider {prov!r} has no api_base URL.")

    try:
        from ..server.endpoints import _validate_api_base_destination
        ssrf_err = _validate_api_base_destination(api_base)
        if ssrf_err:
            return IntentResult(proposed=None, provider=prov, model=mod,
                                error=f"api_base blocked by SSRF guard: {ssrf_err}")
    except Exception:  # noqa: BLE001
        pass

    api_key = _resolve_provider_api_key(prov, pdata, engine=engine)
    url = api_base if api_base.endswith("/chat/completions") else (api_base + "/chat/completions")
    # Reasoning-capable classifiers can spend several hundred tokens thinking
    # before writing the ranking (commandcode2 deepseek-v4-flash burned ~300 on
    # the 100-call live study, up to 410; the old 40+18n floor starved them
    # into empty content). 250 + 60n leaves reasoning headroom; a larger cap
    # costs nothing — completion tokens are billed as used, not as capped.
    max_tokens = min(1000, 250 + 60 * len(labels))
    payload = {
        "model": mod,
        "messages": [{"role": "user", "content": _build_intent_prompt(text, labels, descriptions)}],
        "temperature": 0,
        "max_tokens": max_tokens,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": False},
    }

    try:
        status, body = _post_chat_completions(url, payload, api_key, t_ms / 1000.0)
    except Exception as exc:  # noqa: BLE001 — fail open on any network/timeout error
        lat = int((time.monotonic() - t0) * 1000)
        logger.warning("smart_intent_classifier_failed", provider=prov, model=mod,
                       latency_ms=lat, error=str(exc)[:200])
        return IntentResult(proposed=None, latency_ms=lat, provider=prov, model=mod,
                            error=str(exc)[:240])

    lat = int((time.monotonic() - t0) * 1000)
    if status != 200:
        return IntentResult(proposed=None, latency_ms=lat, provider=prov, model=mod,
                            error=f"HTTP {status} from {prov}")

    try:
        doc = json.loads(body)
        content = doc["choices"][0]["message"]["content"]
    except Exception:
        return IntentResult(proposed=None, latency_ms=lat, provider=prov, model=mod,
                            raw=body[:240],
                            error="Unexpected response shape (missing choices[0].message.content)")

    proposed, ranking = _parse_intent_ranks(content or "", labels)
    if proposed is None:
        return IntentResult(proposed=None, latency_ms=lat, provider=prov, model=mod,
                            usage=doc.get("usage") if isinstance(doc, dict) else {},
                            raw=str(content)[:240],
                            error=f"Intent classifier returned no usable ranking (labels={labels}): {str(content)[:80]!r}")

    logger.info("smart_intent_classifier_ok", provider=prov, model=mod,
                proposed=proposed, labels=len(ranking), latency_ms=lat)
    return IntentResult(proposed=proposed, ranking=ranking, latency_ms=lat,
                        provider=prov, model=mod,
                        usage=doc.get("usage") if isinstance(doc, dict) else {},
                        raw=str(content)[:240])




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
    """Handle ``static`` / ``auto_tier`` / ``auto_intent`` when explicitly configured.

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
    base_intent_label: Optional[str] = None
    intent_ranking: list = []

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
        elif mode == "auto_intent":
            intents_map = dict(scfg.get("intents") or {})  # {label: model}
            pool_models = {s.get("model") for s in avail if s.get("model")}
            # Only intents whose model is actually in the active pool are candidates.
            usable = {lbl: mdl for lbl, mdl in intents_map.items()
                      if (mdl or "").strip() in pool_models}
            default_lbl = (scfg.get("default") or "").strip()
            gate = float(scfg.get("margin_gate") or 0.0)

            if not usable:
                # Nothing mapped to the live pool — behave exactly like static.
                target_model = avail[0]["model"]
                chosen_path = "auto_intent_skipped"
                note = "No usable intents mapped to the active pool -> static head"
            else:
                cached = get_cached_intent(profile, conversation_id)
                ranking: list = []
                int_label: Optional[str] = None
                if cached and cached in usable:
                    int_label = cached
                    chosen_path = "auto_intent_cached"
                    note = f"Turn-1 cached intent={int_label}"
                else:
                    descs = _intent_descriptions(intents_map, list(usable.keys()))
                    res = classify_intent(
                        sig["intent_text"], config, engine=engine,
                        allowed_labels=list(usable.keys()), descriptions=descs,
                    )
                    ranking = list(res.ranking or [])
                    if res.proposed and res.proposed in usable:
                        int_label = res.proposed
                        set_cached_intent(profile, conversation_id, int_label)
                        chosen_path = "auto_intent"
                        note = (f"Proposed intent={int_label} via {res.provider}/{res.model} "
                                f"({res.latency_ms}ms)")
                    else:
                        int_label = default_lbl if default_lbl in usable else None
                        chosen_path = "auto_intent_fallback"
                        note = f"Intent classifier fallback ({res.error})"

                # Margin gate: if the top two sit closer than the gate, this is a
                # coin flip — do not reorder, the static chain head stands.
                suppress = False
                if gate > 0.0 and len(ranking) >= 2:
                    if (ranking[0][1] - ranking[1][1]) < gate:
                        suppress = True

                if suppress:
                    target_model = avail[0]["model"]
                    chosen_path = "auto_intent_margin_gate"
                    note = (f"Margin gate: top two within {gate} "
                            f"({ranking[0][0]} {ranking[0][1]:.2f} vs "
                            f"{ranking[1][0]} {ranking[1][1]:.2f}) -> static head")
                    chosen_task = ranking[0][0]
                    base_intent_label = ranking[0][0]
                    intent_ranking = ranking
                elif int_label is not None:
                    chosen_task = int_label
                    base_intent_label = int_label
                    intent_ranking = ranking
                    mapped = (usable.get(int_label) or "").strip()
                    # Deterministic rules on the intent label win over the mapping.
                    avail_after, rule_blocks, _, _ = router._apply_blocks(
                        avail, int_label, profile, config)
                    if avail_after:
                        avail = avail_after
                    fired_desc.extend(f["action"] for f in rule_blocks)
                    r_model, r_prov, r_prefer = router._resolve_prefer(
                        avail, int_label, profile, config)
                    if r_prefer:
                        fired_prefer = list(fired_prefer) + list(r_prefer)
                        fired_desc.extend(f["action"] for f in r_prefer)
                    if r_model:
                        target_model = r_model
                        preferred_provider = r_prov
                        note += f"; matched rule ({int_label}) -> {target_model}"
                    else:
                        pool_after = {s.get("model") for s in avail}
                        if mapped and mapped in pool_after:
                            target_model = mapped
                        else:
                            target_model = avail[0]["model"]
                            if mapped:
                                note += (f"; mapped model {mapped!r} not in active "
                                         f"pool, using {target_model}")
                else:
                    # Fail-open with no default: static head.
                    target_model = avail[0]["model"]
                    chosen_path = "auto_intent_fallback"
                    note += "; no default intent -> static head"
                    base_intent_label = None
                    intent_ranking = ranking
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
            # auto_intent telemetry: the proposed intent + the full ranking feed
            # the rule-recommendation loop (aggregated most→least proposed).
            "base_intent": base_intent_label,
            "semantic_json": (json.dumps(intent_ranking) if intent_ranking else None),
        })
    except Exception:  # noqa: BLE001 — telemetry must never block a request
        pass

    return True, result
