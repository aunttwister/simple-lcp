"""IntentClassifier abstraction — one interface, three swappable backends.

Auto Intent v2 treats *classification* as a replaceable capability. Everything the
router needs from a classifier is:

    classify(text, labels, descriptions, timeout_ms) -> ClassifierResult

where ``ClassifierResult`` carries the proposed label, the **full ranking** over the
closed label set, the backend identity, latency and the token usage/cost of the call.
The router never reads a provider decision out of this object: governance constraints
and provider selection are computed by the caller on every request.

Backends
--------
``chat_completion``
    A non-streaming ``/chat/completions`` call to a model already registered in LCP's
    provider inventory, asked for a percentage per label plus a ``proposed:`` line.
    This is the default and is what DeepSeek Flash (``deepseek`` /
    ``deepseek-flash``) is configured as today. Prompt + parser are the ones the
    v1 classifier used, so the label space and the recorded ranking are unchanged.

``embedding``
    An OpenAI-compatible ``/embeddings`` endpoint. Each label is represented by its
    description (or a default phrase), the request text is embedded with the same
    model, and the ranking is a softmax over cosine similarity. No generation, so no
    reasoning-token surprises; costs an embedding call only.

``decision_model``
    A dedicated decision/scoring endpoint (the vendor-evaluation slot: NVIDIA,
    Google, or a semantic-router service). Contract::

        POST {api_base}{endpoint}
        {"text": ..., "labels": [...], "descriptions": {...}, "contract": "lcp-decision-v1"}
        -> 200 {"ranking": [["label", 0.7], ...]}       (or {"scores": {...}})

    Nothing is deployed behind this contract yet; the point of the class is that the
    day one exists it is a config row, not a refactor.

Every backend fails open: it returns a ``ClassifierResult`` with ``error`` set and
``proposed=None`` rather than raising, so a classifier outage degrades to the static
chain (or the profile's default intent) and never fails a request.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Optional

from .logging_config import get_logger

logger = get_logger("lcp.intent_classifier")

BACKENDS = ("chat_completion", "embedding", "decision_model")
DEFAULT_BACKEND = "chat_completion"
DEFAULT_TIMEOUT_MS = 5000  # reasoning classifier p95 ~2s, max 3.2s observed on staging
MIN_TIMEOUT_MS = 200
MAX_TIMEOUT_MS = 15000
MAX_PROMPT_CHARS = 500
MAX_INTENT_DESC_CHARS = 120
_EMBED_TEMPERATURE = 0.05
_DECISION_ENDPOINT = "/intent/decide"


@dataclass
class ClassifierResult:
    """One classifier outcome. ``proposed`` is the argmax; ``ranking`` is the full
    ordered ``[(label, fraction), ...]``. Never raises; failures set ``error``."""

    proposed: Optional[str] = None
    ranking: Optional[list] = None
    label: Optional[str] = None          # single-label callers (effort/tier)
    latency_ms: int = 0
    provider: str = ""
    model: str = ""
    backend: str = ""
    usage: dict = field(default_factory=dict)
    cost_usd: float = 0.0
    raw: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.error == "" and (self.proposed or self.label))

    def confidence(self) -> Optional[float]:
        if self.ranking:
            return float(self.ranking[0][1])
        return None

    def margin(self) -> Optional[float]:
        if self.ranking and len(self.ranking) >= 2:
            return float(self.ranking[0][1]) - float(self.ranking[1][1])
        return None


# ── Shared helpers ───────────────────────────────────────────────────────────

_LABEL_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_-]*", re.IGNORECASE)
_INTENT_LINE_RE = re.compile(
    r"^\s*[-*]?\s*([a-z0-9][a-z0-9_-]*)\s*[:=]?\s*(\d{1,3})\s*%?\s*$",
    re.IGNORECASE,
)
_PROPOSED_RE = re.compile(r"proposed\s*[:=]\s*([a-z0-9][a-z0-9_-]*)", re.IGNORECASE)

_TIER_DESCRIPTIONS: dict[str, str] = {
    "trivial": "greetings, short factual lookups, quick rewrites, simple formatting",
    "standard": "normal coding, single-file edits, debugging, explanations",
    "complex": "multi-file architecture, subtle bugs, deep reasoning, system design",
}
TIER_LABELS = tuple(_TIER_DESCRIPTIONS)


def normalise_labels(allowed_labels: Optional[list[str] | tuple[str, ...]]) -> list[str]:
    """Lower-cased, de-duplicated, order-preserving closed label set."""
    if not allowed_labels:
        return list(TIER_LABELS)
    out: list[str] = []
    seen: set[str] = set()
    for raw in allowed_labels:
        lbl = str(raw or "").strip().lower()
        if lbl and lbl not in seen:
            seen.add(lbl)
            out.append(lbl)
    return out or list(TIER_LABELS)


def build_effort_prompt(text: str,
                        allowed_labels: Optional[list[str] | tuple[str, ...]] = None) -> str:
    clipped = (text or "").strip()[:MAX_PROMPT_CHARS]
    labels = normalise_labels(allowed_labels)
    choices_str = ", ".join(labels)
    bullet_lines = []
    for lbl in labels:
        if lbl in _TIER_DESCRIPTIONS:
            bullet_lines.append(f"- {lbl}: {_TIER_DESCRIPTIONS[lbl]}")
        else:
            bullet_lines.append(
                f"- {lbl}: requests specifically about or requiring {lbl.replace('_', ' ')}")
    bullets = "\n".join(bullet_lines)
    return (
        f"Classify this user request into ONE label from this exact list: {choices_str}.\n"
        f"{bullets}\n"
        f"Reply with ONLY one label from [{choices_str}] and nothing else.\n\n"
        f"Request: {clipped}"
    )


def parse_tier_from_content(content: str,
                            allowed_labels: Optional[list[str] | tuple[str, ...]] = None
                            ) -> Optional[str]:
    if not isinstance(content, str) or not content.strip():
        return None
    labels = normalise_labels(allowed_labels)
    allowed_set = set(labels)
    tokens = [t.lower() for t in _LABEL_TOKEN_RE.findall(content)]
    hits = [lbl for lbl in labels if lbl in tokens]
    if len(hits) == 1:
        return hits[0]
    if tokens and tokens[0] in allowed_set:
        return tokens[0]
    return None


def build_intent_prompt(text: str, labels: Optional[list[str] | tuple[str, ...]] = None,
                        descriptions: Optional[dict[str, str]] = None) -> str:
    """Ask the model to rank *all* labels as percentages plus propose one winner."""
    clipped = (text or "").strip()[:MAX_PROMPT_CHARS]
    labels = normalise_labels(labels)
    descs = descriptions or {}
    choices_str = ", ".join(labels)
    bullet_lines = []
    for lbl in labels:
        if lbl in descs:
            bullet_lines.append(f"- {lbl}: {descs[lbl]}")
        else:
            bullet_lines.append(
                f"- {lbl}: requests specifically about or requiring {lbl.replace('_', ' ')}")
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


def parse_intent_ranks(content: str,
                       allowed_labels: Optional[list[str] | tuple[str, ...]] = None
                       ) -> tuple[Optional[str], list]:
    """Parse a ranked-intent reply into ``(proposed_label, [(label, fraction), ...])``.

    Returns ``(None, [])`` on parse failure so the caller fail-opens. Fractions are
    normalised to sum ~1.0; ``proposed`` is the explicit ``proposed:`` line when it
    names an allowed label, else the argmax of the ranking.
    """
    if not isinstance(content, str) or not content.strip():
        return None, []
    labels = normalise_labels(allowed_labels)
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


def intent_descriptions(intents: Optional[dict], labels: list[str]) -> dict[str, str]:
    """Pull per-intent ``description`` text out of the intents mapping.

    Accepts either ``{label: model}`` (no descriptions) or
    ``{label: {"model": m, "description": d}}`` (rich).
    """
    out: dict[str, str] = {}
    if not isinstance(intents, dict):
        return out
    for lbl in labels:
        v = intents.get(lbl)
        if isinstance(v, dict):
            d = str(v.get("description") or "").strip()
            if d:
                out[lbl] = d[:MAX_INTENT_DESC_CHARS]
    return out


def resolve_provider_api_key(provider_name: str, pdata: dict, engine: Any = None) -> Optional[str]:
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


def post_json(url: str, payload: dict, api_key: Optional[str],
              timeout_s: float) -> tuple[int, str]:
    """POST JSON with a product User-Agent (Cloudflare-fronted providers 403 the
    stdlib default UA before auth)."""
    data = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "simple-lcp/0.8"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return resp.status, resp.read().decode("utf-8", errors="replace")


def _ssrf_error(api_base: str) -> Optional[str]:
    try:
        from ..server.endpoints import _validate_api_base_destination
        return _validate_api_base_destination(api_base)
    except Exception:  # noqa: BLE001 — guard absent in unit contexts
        return None


def provider_target(config: Any, provider: str, model: str) -> tuple[Optional[dict], Optional[str]]:
    """Resolve ``{api_base, api_key_env, pdata}`` for a classifier call, or an error."""
    providers = getattr(config, "providers", None) or {}
    pdata = providers.get(provider)
    if not isinstance(pdata, dict):
        return None, f"Provider {provider!r} is not registered."
    api_base = str(pdata.get("api_base") or "").strip().rstrip("/")
    if not api_base:
        return None, f"Provider {provider!r} has no api_base URL."
    err = _ssrf_error(api_base)
    if err:
        return None, f"api_base blocked by SSRF guard: {err}"
    return {"api_base": api_base, "pdata": pdata, "model": model}, None


def estimate_cost(config: Any, provider: str, model: str, usage: dict) -> float:
    """Classifier call cost from the LCP pricing table (0.0 when unpriced)."""
    if not isinstance(usage, dict) or not usage:
        return 0.0
    try:
        pricing = None
        if callable(getattr(config, "resolve_pricing", None)):
            pricing = config.resolve_pricing(provider, model)
        elif callable(getattr(config, "get_pricing", None)):
            pricing = config.get_pricing(provider, model)
        if not isinstance(pricing, dict):
            return 0.0
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        cached = 0
        details = usage.get("prompt_tokens_details")
        if isinstance(details, dict):
            cached = int(details.get("cached_tokens") or 0)
        cache_hit = min(cached, prompt_tokens)
        cache_miss = max(0, prompt_tokens - cache_hit)
        cost = (
            (cache_hit / 1_000_000) * float(pricing.get("cache_hit", 0.0) or 0.0)
            + (cache_miss / 1_000_000) * float(pricing.get("cache_miss", 0.0) or 0.0)
            + (completion_tokens / 1_000_000) * float(pricing.get("output", 0.0) or 0.0)
        )
        return round(cost, 8)
    except Exception:  # noqa: BLE001 — cost accounting must never break classification
        return 0.0


# ── Backends ─────────────────────────────────────────────────────────────────

class BaseClassifier:
    backend = ""

    def __init__(self, config: Any, provider: str, model: str,
                 timeout_ms: int = DEFAULT_TIMEOUT_MS, engine: Any = None):
        self.config = config
        self.provider = (provider or "").strip()
        self.model = (model or "").strip()
        self.timeout_ms = int(timeout_ms)
        self.engine = engine

    def describe(self) -> dict:
        return {"backend": self.backend, "provider": self.provider,
                "model": self.model, "timeout_ms": self.timeout_ms}

    def classify(self, text: str, labels: list[str],
                 descriptions: Optional[dict[str, str]] = None,
                 single_label: bool = False) -> ClassifierResult:  # pragma: no cover
        raise NotImplementedError

    def _fail(self, error: str, t0: float, raw: str = "") -> ClassifierResult:
        return ClassifierResult(
            proposed=None, latency_ms=int((time.monotonic() - t0) * 1000),
            provider=self.provider, model=self.model, backend=self.backend,
            raw=raw[:240], error=error[:240],
        )


class ChatCompletionClassifier(BaseClassifier):
    """Ranked-intent (or single-label) classification through /chat/completions."""

    backend = "chat_completion"

    def classify(self, text: str, labels: list[str],
                 descriptions: Optional[dict[str, str]] = None,
                 single_label: bool = False) -> ClassifierResult:
        t0 = time.monotonic()
        labels = normalise_labels(labels)
        if not self.provider or not self.model:
            return ClassifierResult(error="No classifier model configured in Settings.",
                                    backend=self.backend)
        if not (text or "").strip():
            return self._fail("Empty message.", t0)

        target, err = provider_target(self.config, self.provider, self.model)
        if err:
            return self._fail(err, t0)
        api_base = target["api_base"]
        pdata = target["pdata"]

        # The HTTP helper stays in smart_routing so the single outbound HTTP seam and
        # all existing patches/tests keep pointing at one function.
        from . import smart_routing as _sr
        api_key = _sr._resolve_provider_api_key(self.provider, pdata, engine=self.engine)
        url = api_base if api_base.endswith("/chat/completions") else api_base + "/chat/completions"

        if single_label:
            payload = {
                "model": self.model,
                "messages": [{"role": "user", "content": build_effort_prompt(text, labels)}],
                "temperature": 0,
                # Reasoning-capable classifiers (deepseek-v4-flash) spend the budget on
                # reasoning_content first; 10 tokens produced an empty content and a
                # guaranteed fail-open on staging. Billed as used, never as capped.
                "max_tokens": 900,
                "stream": False,
                "chat_template_kwargs": {"enable_thinking": False},
            }
        else:
            # Reasoning-capable classifiers can spend several hundred tokens thinking
            # before writing the ranking (measured up to 410 on the 100-call study);
            # 250 + 60n leaves headroom and is billed as used, not as capped.
            # Reasoning-capable classifiers (deepseek-v4-flash) emit reasoning_content
            # before content; a 370-token budget returned empty content on staging.
            max_tokens = max(900, min(2000, 250 + 200 * len(labels)))
            payload = {
                "model": self.model,
                "messages": [{"role": "user",
                              "content": build_intent_prompt(text, labels, descriptions)}],
                "temperature": 0,
                "max_tokens": max_tokens,
                "stream": False,
                "chat_template_kwargs": {"enable_thinking": False},
            }

        try:
            status, body = _sr._post_chat_completions(url, payload, api_key, self.timeout_ms / 1000.0)
        except Exception as exc:  # noqa: BLE001 — fail open on any network/timeout error
            lat = int((time.monotonic() - t0) * 1000)
            logger.warning("intent_classifier_failed", backend=self.backend,
                           provider=self.provider, model=self.model,
                           latency_ms=lat, error=str(exc)[:200])
            return ClassifierResult(latency_ms=lat, provider=self.provider, model=self.model,
                                    backend=self.backend, error=str(exc)[:240])

        lat = int((time.monotonic() - t0) * 1000)
        if status != 200:
            return ClassifierResult(latency_ms=lat, provider=self.provider, model=self.model,
                                    backend=self.backend,
                                    error=f"HTTP {status} from {self.provider}")

        try:
            doc = json.loads(body)
            content = doc["choices"][0]["message"]["content"]
        except Exception:
            return ClassifierResult(latency_ms=lat, provider=self.provider, model=self.model,
                                    backend=self.backend, raw=body[:240],
                                    error="Unexpected response shape "
                                          "(missing choices[0].message.content)")

        usage = doc.get("usage") if isinstance(doc, dict) else {}
        cost = estimate_cost(self.config, self.provider, self.model, usage or {})

        if single_label:
            label = parse_tier_from_content(content or "", labels)
            if label is None:
                return ClassifierResult(latency_ms=lat, provider=self.provider,
                                        model=self.model, backend=self.backend,
                                        usage=usage or {}, cost_usd=cost,
                                        raw=str(content)[:240],
                                        error=f"Classifier returned unrecognized label "
                                              f"(allowed={labels}): {str(content)[:80]!r}")
            return ClassifierResult(label=label, proposed=label, latency_ms=lat,
                                    provider=self.provider, model=self.model,
                                    backend=self.backend, usage=usage or {}, cost_usd=cost,
                                    raw=str(content)[:240])

        proposed, ranking = parse_intent_ranks(content or "", labels)
        if proposed is None:
            return ClassifierResult(latency_ms=lat, provider=self.provider, model=self.model,
                                    backend=self.backend, usage=usage or {}, cost_usd=cost,
                                    raw=str(content)[:240],
                                    error=f"Intent classifier returned no usable ranking "
                                          f"(labels={labels}): {str(content)[:80]!r}")
        logger.info("intent_classifier_ok", backend=self.backend, provider=self.provider,
                    model=self.model, proposed=proposed, labels=len(ranking), latency_ms=lat)
        return ClassifierResult(proposed=proposed, ranking=ranking, latency_ms=lat,
                                provider=self.provider, model=self.model,
                                backend=self.backend, usage=usage or {}, cost_usd=cost,
                                raw=str(content)[:240])


class EmbeddingClassifier(BaseClassifier):
    """Prototype-similarity classifier over an OpenAI-compatible /embeddings route.

    Label prototypes are embedded once per process (the text is part of the cache
    key) and the request text is compared by cosine similarity; a softmax with a
    low temperature turns the similarities into the same fraction ranking the chat
    backend returns. Deterministic, one embedding call per uncached request.
    """

    backend = "embedding"
    _proto_lock = threading.Lock()
    _proto_cache: dict = {}

    def _embed(self, inputs: list[str]) -> tuple[Optional[list[list[float]]], Optional[str]]:
        target, err = provider_target(self.config, self.provider, self.model)
        if err:
            return None, err
        api_base = target["api_base"]
        from . import smart_routing as _sr
        api_key = _sr._resolve_provider_api_key(self.provider, target["pdata"], engine=self.engine)
        url = api_base if api_base.endswith("/embeddings") else api_base + "/embeddings"
        try:
            status, body = post_json(url, {"model": self.model, "input": inputs},
                                     api_key, self.timeout_ms / 1000.0)
        except Exception as exc:  # noqa: BLE001
            return None, str(exc)[:240]
        if status != 200:
            return None, f"HTTP {status} from {self.provider}"
        try:
            doc = json.loads(body)
            data = sorted(doc["data"], key=lambda d: d.get("index", 0))
            vectors = [list(d["embedding"]) for d in data]
        except Exception:
            return None, "Unexpected embedding response shape"
        if len(vectors) != len(inputs):
            return None, f"Embedding count mismatch: {len(vectors)} != {len(inputs)}"
        return vectors, None

    def classify(self, text: str, labels: list[str],
                 descriptions: Optional[dict[str, str]] = None,
                 single_label: bool = False) -> ClassifierResult:
        t0 = time.monotonic()
        labels = normalise_labels(labels)
        if not (text or "").strip():
            return self._fail("Empty message.", t0)
        descs = descriptions or {}
        protos = []
        for lbl in labels:
            proto = descs.get(lbl) or f"requests specifically about or requiring {lbl.replace('_', ' ')}"
            protos.append({"label": lbl, "text": proto})

        if self.timeout_ms < MIN_TIMEOUT_MS:
            self.timeout_ms = MIN_TIMEOUT_MS

        from .classification_cache import get_default_cache
        cache = get_default_cache()

        def _protos() -> list[list[float]]:
            key = cache.build_key({
                "kind": "embedding_prototypes", "provider": self.provider,
                "model": self.model, "labels": labels,
                "texts": [p["text"] for p in protos],
            })
            with self._proto_lock:
                hit = self._proto_cache.get(key)
            if hit is not None:
                return hit
            vecs, perr = self._embed([p["text"] for p in protos])
            if perr or not vecs:
                raise RuntimeError(perr or "embedding failed")
            with self._proto_lock:
                self._proto_cache[key] = vecs
            return vecs

        try:
            proto_vecs = _protos()
            text_vecs, terr = self._embed([(text or "").strip()[:MAX_PROMPT_CHARS]])
            if terr or not text_vecs:
                return self._fail(terr or "embedding failed", t0)
        except Exception as exc:  # noqa: BLE001
            return self._fail(str(exc)[:240], t0)

        tvec = text_vecs[0]

        def _cos(a: list[float], b: list[float]) -> float:
            dot = sum(x * y for x, y in zip(a, b))
            na = math.sqrt(sum(x * x for x in a))
            nb = math.sqrt(sum(y * y for y in b))
            return dot / (na * nb) if na and nb else 0.0

        sims = [(lbl, _cos(tvec, vec)) for lbl, vec in zip(labels, proto_vecs)]
        peak = max(s for _, s in sims)
        exps = [(lbl, math.exp((s - peak) / _EMBED_TEMPERATURE)) for lbl, s in sims]
        total = sum(e for _, e in exps) or 1.0
        ranking = sorted([(lbl, round(e / total, 4)) for lbl, e in exps],
                         key=lambda t: t[1], reverse=True)
        lat = int((time.monotonic() - t0) * 1000)
        proposed = ranking[0][0] if ranking else None
        return ClassifierResult(proposed=proposed, label=proposed, ranking=ranking,
                                latency_ms=lat, provider=self.provider, model=self.model,
                                backend=self.backend)


class DecisionModelClassifier(BaseClassifier):
    """Dedicated decision endpoint (contract ``lcp-decision-v1``).

    Unconfigured in the estate today; implemented so a vendor (NVIDIA / Google / a
    semantic-router service) can be dropped in as one settings row in Phase 3.
    """

    backend = "decision_model"

    def classify(self, text: str, labels: list[str],
                 descriptions: Optional[dict[str, str]] = None,
                 single_label: bool = False) -> ClassifierResult:
        t0 = time.monotonic()
        labels = normalise_labels(labels)
        if not (text or "").strip():
            return self._fail("Empty message.", t0)
        target, err = provider_target(self.config, self.provider, self.model)
        if err:
            return self._fail(err, t0)
        api_base = target["api_base"]
        endpoint = str(target["pdata"].get("decision_endpoint") or _DECISION_ENDPOINT)
        url = api_base + (endpoint if endpoint.startswith("/") else "/" + endpoint)
        from . import smart_routing as _sr
        api_key = _sr._resolve_provider_api_key(self.provider, target["pdata"], engine=self.engine)
        payload = {
            "text": (text or "").strip()[:MAX_PROMPT_CHARS],
            "labels": labels,
            "descriptions": descriptions or {},
            "contract": "lcp-decision-v1",
        }
        try:
            status, body = post_json(url, payload, api_key, self.timeout_ms / 1000.0)
        except Exception as exc:  # noqa: BLE001
            return self._fail(str(exc)[:240], t0)
        if status != 200:
            return self._fail(f"HTTP {status} from {self.provider}", t0)
        try:
            doc = json.loads(body)
        except Exception:
            return self._fail("Decision endpoint returned non-JSON", t0, raw=body)

        raw_pairs: list = []
        if isinstance(doc.get("ranking"), list):
            raw_pairs = [(str(p[0]).lower(), float(p[1])) for p in doc["ranking"]
                         if isinstance(p, (list, tuple)) and len(p) >= 2]
        elif isinstance(doc.get("scores"), dict):
            raw_pairs = [(str(k).lower(), float(v)) for k, v in doc["scores"].items()]
        allowed = set(labels)
        scores = {lbl: max(0.0, val) for lbl, val in raw_pairs if lbl in allowed}
        total = sum(scores.values())
        if not scores or total <= 0:
            return self._fail("Decision endpoint returned no usable scores", t0, raw=body)
        ranking = sorted([(lbl, round(v / total, 4)) for lbl, v in scores.items()],
                         key=lambda t: t[1], reverse=True)
        lat = int((time.monotonic() - t0) * 1000)
        usage = doc.get("usage") if isinstance(doc.get("usage"), dict) else {}
        return ClassifierResult(proposed=ranking[0][0], label=ranking[0][0], ranking=ranking,
                                latency_ms=lat, provider=self.provider, model=self.model,
                                backend=self.backend, usage=usage,
                                cost_usd=estimate_cost(self.config, self.provider, self.model, usage))


_BACKEND_CLASSES = {
    "chat_completion": ChatCompletionClassifier,
    "embedding": EmbeddingClassifier,
    "decision_model": DecisionModelClassifier,
}


def build_classifier(config: Any, engine: Any = None) -> Optional[BaseClassifier]:
    """Instantiate the configured backend, or None when the classifier is unconfigured.

    Reads ``dynamic_routing.smart_classifier = {backend, provider, model, timeout_ms}``.
    An unknown backend name degrades to the default chat_completion rather than
    disabling classification silently — but the decision record carries the backend
    that actually ran, so the substitution is visible in the log.
    """
    from .smart_routing import get_classifier_config
    cfg = get_classifier_config(config)
    if not cfg.get("configured"):
        return None
    cls = _BACKEND_CLASSES.get(cfg.get("backend") or DEFAULT_BACKEND)
    if cls is None:
        logger.warning("intent_classifier_unknown_backend", backend=cfg.get("backend"))
        cls = ChatCompletionClassifier
    return cls(config, cfg["provider"], cfg["model"],
               timeout_ms=cfg.get("timeout_ms", DEFAULT_TIMEOUT_MS), engine=engine)
