"""Consume sparkRelay's published refusal vocabulary.

Before this module the gateway decided *why* a provider refused by matching
English prose in the error body (``"max_inflight_exceeded"``, ``"too many model
requests in progress"``, ...). That is a guess about a string owned by somebody
else: the engine can reword one sentence and the gateway silently starts
classing a full box as a broken one, latching a healthy provider dead.

``sparkRelay`` publishes the answer instead. Every refusal it emits carries:

    X-SparkRelay-Refusal: <one of eleven classes>
    X-SparkRelay-Refusal-Dynamic: true|false
    X-SparkRelay-Origin: engine|relay
    X-SparkRelay-Version: <relay version>

This module turns that header into the typed exception the chain already knows
how to act on, and counts it.

## The safety argument, and it is a one-liner

:func:`class_of` returns ``None`` when the header is **absent**. Nothing below
the insertion point in ``forward_request`` changes, so every provider that is
not the relay — DeepSeek, OpenRouter, commandcode, the local llamacpp — behaves
byte-identically to before this file existed. The new branch can only fire for a
response that actually carried the header.

## Absent is not the same as unrecognised

An absent header means "not a relay"; an *unrecognised* class means the relay's
vocabulary grew and this gateway is stale. Those need to behave differently: the
first is old behaviour, the second is a defect that must be loud, never demoted
to prose matching and never retried against the same provider. So
:func:`class_of` returns the sentinel :data:`UNKNOWN` for the second case and
the caller raises ``ProviderUnknownRefusalError`` for it.

## What this module does NOT do

It does not decide whether a provider is busy. Dynamic/static is derived locally
from the class (``DYNAMIC_CLASSES``) *and* checked against the header's own
``X-SparkRelay-Refusal-Dynamic``; the relay is the sole authority on engine
pressure and the gateway must not synthesise it.
"""

from __future__ import annotations

import threading
from typing import Iterable, Mapping

# ── The published contract ───────────────────────────────────────────────────
HEADER_CLASS = "x-sparkrelay-refusal"
HEADER_DYNAMIC = "x-sparkrelay-refusal-dynamic"
HEADER_ORIGIN = "x-sparkrelay-origin"
HEADER_VERSION = "x-sparkrelay-version"

#: A refusal that improves if you wait. The engine is full, not broken.
DYNAMIC_CLASSES = frozenset({
    "max_inflight",       # the engine's own admission cap
    "admission_capacity",  # the relay's admission budget
    "rate_limited",       # a vendor quota between caller and engine
    "engine_draining",    # shutdown in progress; comes back
    # NOTE: memory_pressure is deliberately NOT here. Waiting does not relieve
    # memory pressure — the queue IS the pressure. It is listed separately
    # below so nothing queueing-aware can pick it up by accident.
})

#: Memory pressure is dynamic in the sense that it clears on its own, but it is
#: NOT queueable: a caller that waits adds to the very pressure that refused it.
MEMORY_CLASS = "memory_pressure"

STATIC_CLASSES = frozenset({
    "prompt_too_large",   # the body will never fit that model
    "model_absent",       # that model does not exist there
    "invalid_request",    # the body is malformed
    "unauthorized",       # the credential is wrong; retrying cannot fix it
    "engine_unavailable",  # the engine is not there
    "upstream_error",     # engine-internal failure
})

KNOWN_CLASSES = DYNAMIC_CLASSES | STATIC_CLASSES | {MEMORY_CLASS}

#: Returned when the header is present but names a class this build does not
#: know. Never a valid class value; used only to make the defect loud.
UNKNOWN = "__unknown_refusal_class__"


def _get(headers, name: str) -> str:
    """Case-insensitive header read that tolerates ``None`` and non-dicts.

    ``email.message.Message`` (what ``HTTPError.headers`` really is) already
    ignores case; a plain dict does not, and the tests use plain dicts. Scan as a
    last resort so neither shape can silently read as "header absent".
    """
    if headers is None:
        return ""
    value = None
    try:
        value = headers.get(name)
        if value is None:
            value = headers.get(name.title())
        if value is None and hasattr(headers, "items"):
            for key, candidate in headers.items():
                if str(key).lower() == name:
                    value = candidate
                    break
    except AttributeError:
        return ""
    return (value or "").strip()


def class_of(headers) -> str | None:
    """The refusal class this response carries, or ``None`` when it is not a relay.

    ``UNKNOWN`` (the sentinel) means the relay published a class this build does
    not recognise — see the module docstring.
    """
    raw = _get(headers, HEADER_CLASS).lower()
    if not raw:
        return None
    if raw in KNOWN_CLASSES:
        return raw
    return UNKNOWN


def is_dynamic(cls: str) -> bool:
    """Whether the class is congestion that improves with waiting."""
    return cls in DYNAMIC_CLASSES


def is_queueable(cls: str) -> bool:
    """Whether waiting on this class can help.

    Capacity can be waited out. Memory pressure cannot: the queue is the
    pressure. ``False`` here is the rule CUR-392 must honour.

    The carve-out is spelled out in the body on purpose (CUR-411). It used to be
    implied by ``MEMORY_CLASS`` simply not being a member of ``DYNAMIC_CLASSES``
    — which made the rule invisible and one edit away from breaking: the moment
    anyone adds ``memory_pressure`` to ``DYNAMIC_CLASSES`` (it *is* dynamic: the
    pressure clears on its own) every caller of ``is_queueable`` starts queueing
    on it, which is exactly what the design forbids.
    """
    return cls in DYNAMIC_CLASSES and cls != MEMORY_CLASS


def declared_dynamic(headers) -> bool | None:
    """The relay's own dynamic/static claim, or ``None`` if it did not say."""
    raw = _get(headers, HEADER_DYNAMIC).lower()
    if raw in ("true", "1"):
        return True
    if raw in ("false", "0"):
        return False
    return None


def origin_of(headers) -> str:
    """Who decided the refusal: ``engine``, ``relay``, or ``""`` when unsaid.

    The distinction is operational: a relay refusal has the relay's owner and
    the relay's logs; an engine refusal has the engine's.
    """
    return _get(headers, HEADER_ORIGIN).lower()


def version_of(headers) -> str:
    return _get(headers, HEADER_VERSION)


def retry_after_of(headers) -> int | None:
    """The relay's measured wait, if it sent one.

    This is the value the gateway used to throw away: ``ProviderOverCapacityError``
    hardcodes ``retry_after = 15`` as a *class* attribute, and the handler emits
    the instance attribute when set. One line at the raise site is the difference
    between "come back in 15s" and the number the relay actually measured.
    """
    raw = _get(headers, "retry-after")
    if not raw:
        return None
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def exception_for(cls: str, provider: str, message: str, headers=None):
    """Build the typed exception for a published class.

    The mapping is deliberately to exception types the chain ALREADY acts on,
    so no new behaviour is invented here:

    | class | exception | chain action |
    |---|---|---|
    | max_inflight, admission_capacity, engine_draining | ProviderOverCapacityError | fail over, no breaker |
    | memory_pressure | ProviderMemoryPressureError | fail over, no breaker, NOT queueable |
    | rate_limited | ProviderRateLimitError | existing (breaker) |
    | unauthorized | ProviderAuthError | breaker: our credential is wrong |
    | engine_unavailable, upstream_error | ProviderInternalError | breaker |
    | prompt_too_large, model_absent, invalid_request | ProviderBadRequestError | fail over, remember refusal |
    | UNKNOWN | ProviderUnknownRefusalError | fail over, no breaker, alert |
    """
    from .exceptions import (
        ProviderAuthError,
        ProviderBadRequestError,
        ProviderInternalError,
        ProviderMemoryPressureError,
        ProviderOverCapacityError,
        ProviderRateLimitError,
        ProviderUnknownRefusalError,
    )

    retry_after = retry_after_of(headers)
    origin = origin_of(headers) or "relay"
    where = f"Provider {provider} refused ({cls}, decided by the {origin})"

    if cls == UNKNOWN:
        exc = ProviderUnknownRefusalError(
            f"{where}: this gateway does not know that refusal class. "
            f"Relay version {version_of(headers) or 'unknown'}: "
            f"{message[:200]}"
        )
    elif cls == MEMORY_CLASS:
        exc = ProviderMemoryPressureError(f"{where}: {message[:200]}")
    elif cls in ("max_inflight", "admission_capacity", "engine_draining"):
        exc = ProviderOverCapacityError(f"{where}: {message[:200]}")
    elif cls == "rate_limited":
        exc = ProviderRateLimitError(f"{where}: {message[:200]}")
    elif cls == "unauthorized":
        exc = ProviderAuthError(f"{where}: {message[:200]}")
    elif cls in ("engine_unavailable", "upstream_error"):
        exc = ProviderInternalError(f"{where}: {message[:200]}")
    else:  # prompt_too_large, model_absent, invalid_request
        exc = ProviderBadRequestError(f"{where}: {message[:200]}")

    # The relay measured this; a class attribute cannot.
    if retry_after is not None:
        exc.retry_after = retry_after
    exc.details = {
        "refusal_class": cls,
        "refusal_origin": origin,
        "refusal_version": version_of(headers),
    }
    return exc


# ── Counter ──────────────────────────────────────────────────────────────────
# The pair of counters is the point. This one says what the gateway CONSUMED;
# the relay's own sparkrelay_refusals_total says what it PUBLISHED. Only the two
# together distinguish "the engine refused us" from "the engine refused us and
# we mishandled it" — a single counter cannot, and that ambiguity is what hid
# this whole class of bug until a review.
_LOCK = threading.Lock()
_COUNTS: dict[tuple[str, str, str], int] = {}


def note(cls: str | None, profile: str | None, provider: str | None) -> None:
    """Record one consumed refusal. Never raises into a request path."""
    try:
        key = (cls or UNKNOWN, profile or "unknown", provider or "unknown")
        with _LOCK:
            _COUNTS[key] = _COUNTS.get(key, 0) + 1
    except Exception:  # pragma: no cover - an observation aid must not fail a request
        pass


def counts() -> dict[tuple[str, str, str], int]:
    with _LOCK:
        return dict(_COUNTS)


def reset() -> None:
    with _LOCK:
        _COUNTS.clear()


def _escape(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def metric_lines() -> list[str]:
    """Prometheus families for consumed refusals.

    Emitted even when empty: a family that only appears after the first refusal
    makes every rule built on it read "absent", not "zero", and this estate has
    already been bitten by that (see the ``or vector(0)`` rule in the alerting
    rules). A HELP/TYPE header with no samples is honest — the series is simply
    not yet labelled.
    """
    lines = [
        "# HELP lcp_refusals_total Provider refusals consumed from the published "
        "X-SparkRelay-Refusal vocabulary, by class.",
        "# TYPE lcp_refusals_total counter",
    ]
    with _LOCK:
        items: Iterable[tuple[tuple[str, str, str], int]] = sorted(_COUNTS.items())
    for (cls, profile, provider), n in items:
        lines.append(
            'lcp_refusals_total{class="%s",profile="%s",provider="%s"} %d'
            % (_escape(cls), _escape(profile), _escape(provider), n)
        )
    lines += [
        "# HELP lcp_refusals_by_dynamic_total Refusals split by whether waiting "
        "could help. memory_pressure is counted as NOT queueable.",
        "# TYPE lcp_refusals_by_dynamic_total counter",
    ]
    agg: dict[str, int] = {}
    for (cls, _profile, _provider), n in items:
        kind = "queueable" if is_queueable(cls) else "terminal"
        agg[kind] = agg.get(kind, 0) + n
    for kind in sorted(agg):
        lines.append('lcp_refusals_by_dynamic_total{kind="%s"} %d' % (kind, agg[kind]))
    return lines


def header_table() -> Mapping[str, str]:
    """The mapping, for the docs page and for one obvious place to change it."""
    out = {}
    for cls in sorted(KNOWN_CLASSES):
        if cls == MEMORY_CLASS:
            out[cls] = "ProviderMemoryPressureError"
        elif cls in ("max_inflight", "admission_capacity", "engine_draining"):
            out[cls] = "ProviderOverCapacityError"
        elif cls == "rate_limited":
            out[cls] = "ProviderRateLimitError"
        elif cls == "unauthorized":
            out[cls] = "ProviderAuthError"
        elif cls in ("engine_unavailable", "upstream_error"):
            out[cls] = "ProviderInternalError"
        else:
            out[cls] = "ProviderBadRequestError"
    return out
