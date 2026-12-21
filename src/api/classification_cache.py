"""Request-scoped classification cache — cache the *meaning* of a request, never a decision.

Auto Intent v1 kept a conversation-sticky label cache: the first turn's label was
replayed for every later turn of the same conversation. That is the wrong unit.
The meaning of a request belongs to the REQUEST CONTENT: an identical instruction
two hundred tool calls later is the same question, and a different instruction in
the same conversation is a different question. Operational state — balances,
provider health, capacity — must never be cached at all, and is therefore not part
of the key and not part of the value.

Properties this module guarantees (spec §5):

* **Content-addressed key.** Derived from the classification *input* (profile, mode,
  intent text, allowed labels, label descriptions, classifier backend/provider/model,
  prompt version). It deliberately excludes ``conversation_id``, timestamps, balances,
  provider health and capacity, so two different conversations asking the same thing
  share one entry and two different questions in one conversation never do.
* **Bounded.** TTL (default 300 s) + max entries (default 8192) with LRU eviction,
  both module-level constants, process-local (no cross-process state, no DB).
* **Single-flight.** Concurrent misses for the same key run the classifier once; the
  other callers wait for that result and are reported as ``coalesced`` so the
  observability record is honest about who paid for the call.
* **A value is only a classification.** The stored object is the classifier output
  (proposed label + full ranking + timings + usage). Governance constraints and
  provider selection are re-evaluated by the caller on every request, so a cache hit
  cannot bypass a breaker, a budget, a vision limit or the margin gate.

The cache never raises and never blocks a request: a failing classifier result is
returned to the caller (which fail-opens) and a ``None`` result is not cached, so a
transient error is not frozen for the TTL.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

DEFAULT_TTL_S = 300.0
DEFAULT_MAX_ENTRIES = 8192
MAX_KEY_PAYLOAD_CHARS = 4096   # intent text is clipped to 500 by the classifier; this is headroom

PROMPT_VERSION = "auto_intent_v2"   # bump ⇒ every old entry becomes unreachable


@dataclass
class ClassificationEntry:
    """One cached classification outcome (never a selection decision)."""

    value: Any
    created_at: float
    expires_at: float
    label: str = ""


@dataclass
class Flight:
    """One in-progress classification, joined by concurrent identical misses."""

    event: threading.Event = field(default_factory=threading.Event)
    value: Any = None
    error: Optional[BaseException] = None
    waiters: int = 0


class ClassificationCache:
    """Bounded, TTL'd, single-flight LRU cache for classification results."""

    def __init__(self, max_entries: int = DEFAULT_MAX_ENTRIES,
                 ttl_s: float = DEFAULT_TTL_S,
                 clock: Callable[[], float] = time.monotonic):
        self.max_entries = int(max_entries)
        self.ttl_s = float(ttl_s)
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: "OrderedDict[str, ClassificationEntry]" = OrderedDict()
        self._flights: dict[str, Flight] = {}
        self.stats: dict[str, int] = {
            "hits": 0,
            "misses": 0,
            "coalesced": 0,
            "evictions": 0,
            "expirations": 0,
            "stores": 0,
        }

    # ── key ──────────────────────────────────────────────────────────────────

    @staticmethod
    def build_key(payload: dict) -> str:
        """SHA-256 over the canonical JSON of *payload*.

        Strings are clipped so a pathological message cannot make the key unbounded;
        the clip length is deliberately larger than the classifier's own prompt clip,
        so two requests that the classifier would see differently never collide.
        """
        norm: dict[str, Any] = {}
        for k in sorted(payload.keys()):
            v = payload[k]
            if isinstance(v, str):
                norm[k] = v[:MAX_KEY_PAYLOAD_CHARS]
            elif isinstance(v, (list, tuple)):
                norm[k] = [str(x)[:MAX_KEY_PAYLOAD_CHARS] for x in v]
            elif isinstance(v, dict):
                norm[k] = {str(kk): str(vv)[:MAX_KEY_PAYLOAD_CHARS]
                           for kk, vv in sorted(v.items())}
            else:
                norm[k] = v
        blob = json.dumps(norm, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    # ── get / set ────────────────────────────────────────────────────────────

    def get(self, key: str) -> Optional[ClassificationEntry]:
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if entry.expires_at <= now:
                self._entries.pop(key, None)
                self.stats["expirations"] += 1
                return None
            self._entries.move_to_end(key)
            return entry

    def set(self, key: str, value: Any, label: str = "") -> None:
        if value is None:
            return
        now = self._clock()
        with self._lock:
            self._entries[key] = ClassificationEntry(
                value=value, created_at=now, expires_at=now + self.ttl_s, label=label,
            )
            self._entries.move_to_end(key)
            self.stats["stores"] += 1
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
                self.stats["evictions"] += 1

    # ── single-flight ────────────────────────────────────────────────────────

    def get_or_compute(self, key: str, compute: Callable[[], Any]) -> tuple[Any, str]:
        """Return ``(value, source)`` where source ∈ cache | coalesced | classifier.

        ``compute`` is called at most once per key across concurrent callers. Its
        exceptions propagate to the caller that ran it and to every waiter (each
        caller fail-opens on its own terms); nothing is cached on failure.
        """
        entry = self.get(key)
        if entry is not None:
            with self._lock:
                self.stats["hits"] += 1
            return entry.value, "cache"

        with self._lock:
            flight = self._flights.get(key)
            if flight is None:
                flight = Flight()
                self._flights[key] = flight
                owner = True
                self.stats["misses"] += 1
            else:
                flight.waiters += 1
                owner = False
                self.stats["coalesced"] += 1

        if not owner:
            flight.event.wait()
            if flight.error is not None:
                raise flight.error
            return flight.value, "coalesced"

        try:
            value = compute()
        except BaseException as exc:  # propagate to waiters, never cache
            flight.error = exc
            with self._lock:
                self._flights.pop(key, None)
            flight.event.set()
            raise
        flight.value = value
        # Cache successful classifications only: a failed result (``error`` set) must
        # not be frozen for the TTL — the next identical request should retry.
        if value is not None and not getattr(value, "error", ""):
            self.set(key, value, label=str(getattr(value, "proposed", "") or ""))
        with self._lock:
            self._flights.pop(key, None)
        flight.event.set()
        return value, "classifier"

    # ── housekeeping ─────────────────────────────────────────────────────────

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def purge_expired(self) -> int:
        now = self._clock()
        with self._lock:
            dead = [k for k, e in self._entries.items() if e.expires_at <= now]
            for k in dead:
                self._entries.pop(k, None)
            self.stats["expirations"] += len(dead)
            return len(dead)

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "entries": len(self._entries),
                "max_entries": self.max_entries,
                "ttl_s": self.ttl_s,
                **dict(self.stats),
            }

    def metric_lines(self) -> list[str]:
        snap = self.snapshot()
        lines = [
            "# HELP lcp_intent_cache_entries Current request-scoped classification cache entries.",
            "# TYPE lcp_intent_cache_entries gauge",
            f"lcp_intent_cache_entries {snap['entries']}",
            "# HELP lcp_intent_cache_events_total Classification cache events by outcome.",
            "# TYPE lcp_intent_cache_events_total counter",
        ]
        for k in ("hits", "misses", "coalesced", "evictions", "expirations", "stores"):
            lines.append(f'lcp_intent_cache_events_total{{event="{k}"}} {snap.get(k, 0)}')
        return lines


# Process-local singleton. The TTL/max are the spec's defaults and are deliberately
# not configurable per profile: a per-profile cache would be a second place to get
# the key wrong, and 8192 × a ranking is a few MB.
_DEFAULT_CACHE: Optional[ClassificationCache] = None
_DEFAULT_LOCK = threading.Lock()


def get_default_cache() -> ClassificationCache:
    global _DEFAULT_CACHE
    if _DEFAULT_CACHE is None:
        with _DEFAULT_LOCK:
            if _DEFAULT_CACHE is None:
                _DEFAULT_CACHE = ClassificationCache()
    return _DEFAULT_CACHE


def reset_default_cache(max_entries: int = DEFAULT_MAX_ENTRIES,
                        ttl_s: float = DEFAULT_TTL_S) -> ClassificationCache:
    """Replace the singleton (tests, and a hard reset from the admin surface)."""
    global _DEFAULT_CACHE
    with _DEFAULT_LOCK:
        _DEFAULT_CACHE = ClassificationCache(max_entries=max_entries, ttl_s=ttl_s)
    return _DEFAULT_CACHE
