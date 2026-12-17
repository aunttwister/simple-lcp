"""What a relay puts IN FRONT of a provider knows about its capacity.

The gateway enforces a provider's declared ``max_streams`` locally (see
``request_pipeline.provider_stream_cap``). That answers "is this gateway already
using every slot", which is not the same question as "how long until one frees".
Before this module the answer to the second was a skip: a step at its ceiling was
abandoned and the chain fell over, even when the provider was about to free a
slot a second later and failing over cost a cold prefill somewhere else.

sparkRelay answers it directly. ``GET /v1/capacity`` carries

    estimated_wait_seconds      the engine's own queue depth / lanes x the
                                measured service time, 0 when nothing is ahead
    engine.service_seconds_p90  the tail of the engine's latency histogram —
                                what a WAITING caller must budget for
    engine.avg_request_seconds  the mean, used only when the tail is unavailable
    memory_pressure_observed  the engine's governor refusing work

Every one of those is a measurement from the box that would do the work. This
module reads them, and nothing else here invents a number:

  * unknown  -> ``None``   (a caller must be able to tell "no estimate" from
                            "no wait")
  * zero     -> ``0.0``    (measured: a lane is free right now)

It never raises into a request path. A capacity endpoint that is slow, absent or
answers nonsense is indistinguishable from not having one: the caller then falls
back to today's skip, which is exactly the behaviour every non-relay provider
keeps.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
import urllib.request

#: How long a capacity read may take. Small on purpose: this is consulted while
#: a request is already in flight and waiting, so a slow answer costs the caller
#: the very latency it is trying to avoid.
READ_TIMEOUT_S = 0.6

#: Reuse a reading this long. One scrape interval of the relay's sampler is ~2 s,
#: so a tighter cache would re-read the same snapshot.
CACHE_S = 2.0

#: The longest a single step will wait for a slot. A wait longer than this is a
#: failover decision, not a queueing one — the caller's own step budget is
#: usually shorter anyway, and holding a handler thread for minutes to avoid a
#: fallback is worse than taking the fallback.
MAX_WAIT_S = 30.0

_CACHE: dict[str, tuple[float, dict | None]] = {}
_LOCK = threading.Lock()


def capacity_url(api_base: str) -> str | None:
    """``http://host:18301/v1`` -> ``http://host:18301/v1/capacity``.

    The relay serves the endpoint under the same ``/v1`` prefix its completion
    calls use, so the provider's own ``api_base`` locates it — no second setting
    to keep in step, and no destination that provider was not already trusted
    with.
    """
    if not api_base:
        return None
    parts = urllib.parse.urlsplit(api_base)
    if not parts.scheme or not parts.netloc:
        return None
    path = parts.path.rstrip("/")
    if not path.endswith("/v1"):
        path = path + "/v1" if path else "/v1"
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path + "/capacity", "", ""))


def read(api_base: str, *, timeout: float = READ_TIMEOUT_S, max_age: float = CACHE_S) -> dict | None:
    """The parsed capacity document for a provider's base URL, or ``None``.

    Cached per origin for ``max_age`` so a chain of steps fronted by the same
    relay reads one snapshot rather than one per step.
    """
    url = capacity_url(api_base)
    if not url:
        return None
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(url)
        if hit and now - hit[0] <= max_age:
            return hit[1]
    doc: dict | None = None
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                parsed = json.loads(resp.read().decode("utf-8", "replace"))
                doc = parsed if isinstance(parsed, dict) else None
    except Exception:  # noqa: BLE001 — a capacity read must never fail a request
        doc = None
    with _LOCK:
        _CACHE[url] = (now, doc)
    return doc


def _num(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out >= 0 else None


def configured_wait(provider_cfg) -> float | None:
    """An operator's explicit wait budget for this provider, or ``None`` to derive it.

    ``providers.<name>.capacity_wait_s`` replaces every measurement in
    ``budget_and_reason``: it is the operator's own statement about how long a
    request may park at this provider's ``max_streams`` ceiling before the chain
    falls over to the next step. ``0`` is the meaningful value — spill the
    overflow at once instead of parking the caller — and is deliberately
    distinguishable from ``None`` (absent), which keeps the measured derivation.

    Clamped to ``MAX_WAIT_S`` like every derived budget: a step never holds a
    handler thread longer than that to avoid a fallback.
    """
    if not isinstance(provider_cfg, dict):
        return None
    raw = provider_cfg.get("capacity_wait_s")
    if raw is None or raw == "":
        return None
    value = _num(raw)
    if value is None:
        return None
    return min(value, MAX_WAIT_S)


def wait_budget(api_base: str) -> float:
    """Seconds worth waiting for a slot at this provider, from its own numbers.

    ``0`` means "do not wait" and is the answer in every case where waiting
    cannot help:

      * no capacity endpoint, unreadable, or no measured service time;
      * the engine's governor is refusing work (``memory_pressure_observed``
        above zero) — a queue makes memory pressure worse, never better, so a
        request is failed over instead of parked;
      * the engine says a lane is free (``estimated_wait_seconds == 0``) and yet
        this gateway is at its own ceiling: the limit is LCP's, and a queue here
        would be waiting on LCP's own threads rather than on the box.
    """
    return budget_and_reason(api_base)[0]


def budget_and_reason(api_base: str) -> tuple[float, str]:
    """The budget, plus WHY it is what it is.

    The reason exists for the metric. "We did not wait" has four very different
    causes and an operator reading ``lcp_capacity_waits_total`` has to be able to
    tell a cloud provider with no capacity endpoint from a local engine that is
    under memory pressure — the second is an alert, the first is normal.

    Why one measured service time is the floor even when the provider reports a
    free lane: this gateway only calls this function when it is ALREADY at its
    own declared ceiling for that provider, so by definition work is in flight
    and a slot must free before this caller may start. Measured on the Spark
    2026-12-07, the provider's lane gauge is not the gate that refuses: with
    ``--max-inflight 4`` and 8 lanes, two of six concurrent streams were refused
    while the engine reported 8 of 8 lanes free. Trusting "a lane is free" would
    therefore reproduce exactly the skip-and-fail-over this exists to replace.
    """
    doc = read(api_base)
    if not doc:
        return 0.0, "no_capacity_endpoint"

    observed = _num(doc.get("memory_pressure_observed"))
    if observed:  # any measured pressure at all
        return 0.0, "memory_pressure"

    est = _num(doc.get("estimated_wait_seconds"))
    engine = doc.get("engine") if isinstance(doc.get("engine"), dict) else {}
    avg = _num(engine.get("avg_request_seconds")) if isinstance(engine, dict) else None
    # The tail, when the engine measured one. The mean UNDERSTATES how long a
    # slot is held, and an understated budget shows up as a failover: measured on
    # the Spark 2026-12-07, mean 2.3 s against a p90 near 5 s turned a 4-stream
    # cap into five failovers that one second of patience would have prevented.
    p90 = _num(engine.get("service_seconds_p90")) if isinstance(engine, dict) else None
    slot = p90 if p90 and p90 > 0 else avg

    if est is not None and est > 0:
        budget = est if not slot or slot <= est else slot
        return min(budget, MAX_WAIT_S), "queue"

    if not slot or slot <= 0:
        # Nothing has been measured at this provider, so there is no honest
        # number to wait on. Today's skip stands.
        return 0.0, "no_service_time"

    # Work is in flight (we are at the ceiling) and the provider has measured how
    # long its requests take: one service time is the wait.
    return min(slot, MAX_WAIT_S), "in_flight"


def reset() -> None:
    """Drop cached readings. Tests use this; nothing in the request path does."""
    with _LOCK:
        _CACHE.clear()


# ── what the queue actually cost, per provider and outcome ───────────────────
# Three outcomes, and the split is the point: "waited and got in" is the queue
# working, "waited and gave up" is the queue too short for the provider, and
# "would not wait" means memory pressure was measured and the request was failed
# over instead — the one case where waiting is actively wrong.
_COUNTS: dict[tuple[str, str], float] = {}
_ADMITTED: dict[str, float] = {}


def note(provider: str, outcome: str, waited_s: float = 0.0) -> None:
    """Record one capacity decision. Never raises."""
    try:
        key = (provider or "unknown", outcome)
        with _LOCK:
            _COUNTS[key] = _COUNTS.get(key, 0.0) + 1.0
            if outcome == "admitted":
                _ADMITTED[provider] = _ADMITTED.get(provider, 0.0) + max(0.0, float(waited_s))
    except Exception:  # noqa: BLE001
        pass


def metric_lines() -> list[str]:
    """Prometheus exposition for the decisions above. Empty is a valid answer."""
    with _LOCK:
        counts = dict(_COUNTS)
        admitted = dict(_ADMITTED)
    lines = [
        "# HELP lcp_capacity_waits_total Admission decisions taken at a provider's declared ceiling.",
        "# TYPE lcp_capacity_waits_total counter",
    ]
    for (provider, outcome), value in sorted(counts.items()):
        lines.append(
            f'lcp_capacity_waits_total{{provider="{provider}",outcome="{outcome}"}} {value:g}'
        )
    lines += [
        "# HELP lcp_capacity_waited_seconds_total Time spent waiting for a provider slot.",
        "# TYPE lcp_capacity_waited_seconds_total counter",
    ]
    for provider, value in sorted(admitted.items()):
        lines.append(
            f'lcp_capacity_waited_seconds_total{{provider="{provider}"}} {value:.3f}'
        )
    return lines
