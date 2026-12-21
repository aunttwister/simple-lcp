"""Routing-classification observability — counters, snapshot and Prometheus lines.

The decision ROW answers "why did this request go there". These series answer the
questions you ask before opening a single row: is the classifier being called at all,
how often is the cache serving, how long does a classification take, what does it
cost, how often does a governance constraint remove the preferred step, and how often
does the selected provider differ from the one that actually served.

Live counters are in-process (reset on restart, like the capacity/refusal counters);
the DB-derived block is a windowed aggregate over ``routing_decisions`` so a restart
does not erase the shape of the last 24 h. Every block is independently guarded: a
metrics endpoint that raises is worse than one missing a family.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

from .logging_config import get_logger

logger = get_logger("lcp.intent_metrics")

_LOCK = threading.Lock()
_CLASSIFICATIONS: dict[str, float] = {}
_LATENCY_SUM = 0.0
_LATENCY_COUNT = 0.0
_COST_SUM = 0.0
_ERRORS = 0.0
_SELECTIONS: dict = {}
_EXCLUSIONS: dict[str, float] = {}
_FALLBACKS: dict = {}
_SHADOW = 0.0

_CLASS_LABELS = {"classifier", "cache", "coalesced", "skipped", "error", "shadow"}


def reset() -> None:
    """Drop every in-process counter (tests)."""
    global _LATENCY_SUM, _LATENCY_COUNT, _COST_SUM, _ERRORS, _SHADOW
    with _LOCK:
        _CLASSIFICATIONS.clear()
        _SELECTIONS.clear()
        _EXCLUSIONS.clear()
        _FALLBACKS.clear()
        _LATENCY_SUM = 0.0
        _LATENCY_COUNT = 0.0
        _COST_SUM = 0.0
        _ERRORS = 0.0
        _SHADOW = 0.0


def note_classification(source: str, latency_ms: int = 0, cost_usd: float = 0.0,
                        error: bool = False) -> None:
    global _LATENCY_SUM, _LATENCY_COUNT, _COST_SUM, _ERRORS, _SHADOW
    src = source if source in _CLASS_LABELS else "classifier"
    with _LOCK:
        _CLASSIFICATIONS[src] = _CLASSIFICATIONS.get(src, 0.0) + 1
        if src in ("classifier", "coalesced") and latency_ms:
            _LATENCY_SUM += float(latency_ms)
            _LATENCY_COUNT += 1
        if cost_usd:
            _COST_SUM += float(cost_usd)
        if error:
            _ERRORS += 1
        if src == "shadow":
            _SHADOW += 1


def note_selection(profile: str, reason: str) -> None:
    key = (str(profile or ""), str(reason or "unspecified"))
    with _LOCK:
        _SELECTIONS[key] = _SELECTIONS.get(key, 0.0) + 1


def note_exclusions(counts: dict[str, int]) -> None:
    if not counts:
        return
    with _LOCK:
        for reason, n in counts.items():
            _EXCLUSIONS[reason] = _EXCLUSIONS.get(reason, 0.0) + float(n)


def note_fallback(profile: str, kind: str) -> None:
    """A decision that could not act on a classification: classifier error, empty
    candidate set, or the margin gate standing the static head up."""
    key = (str(profile or ""), str(kind or "unknown"))
    with _LOCK:
        _FALLBACKS[key] = _FALLBACKS.get(key, 0.0) + 1


def live_snapshot() -> dict:
    with _LOCK:
        return {
            "classifications": dict(_CLASSIFICATIONS),
            "classifier_latency_ms_avg": (
                round(_LATENCY_SUM / _LATENCY_COUNT, 1) if _LATENCY_COUNT else None),
            "classifier_latency_ms_samples": int(_LATENCY_COUNT),
            "classifier_cost_usd": round(_COST_SUM, 8),
            "classifier_errors": int(_ERRORS),
            "selections": {f"{p}|{r}": v for (p, r), v in _SELECTIONS.items()},
            "exclusions": dict(_EXCLUSIONS),
            "fallbacks": {f"{p}|{k}": v for (p, k), v in _FALLBACKS.items()},
            "shadow_decisions": int(_SHADOW),
        }


def metric_lines(cache=None, engine=None, hours: int = 24) -> list[str]:
    """Prometheus exposition: live counters + cache gauge + DB window."""
    snap = live_snapshot()
    lines = [
        "# HELP lcp_intent_classifications_total Classification outcomes by source.",
        "# TYPE lcp_intent_classifications_total counter",
    ]
    for src in sorted(snap["classifications"]):
        lines.append(f'lcp_intent_classifications_total{{source="{src}"}} '
                     f'{snap["classifications"][src]:g}')
    lines += [
        "# HELP lcp_intent_classifier_latency_ms_sum Latency of classifier calls (ms).",
        "# TYPE lcp_intent_classifier_latency_ms_sum counter",
        f"lcp_intent_classifier_latency_ms_sum {snap['classifier_latency_ms_samples'] and (snap['classifier_latency_ms_avg'] or 0) * snap['classifier_latency_ms_samples'] or 0:g}",
        "# HELP lcp_intent_classifier_latency_ms_count Classifier calls timed.",
        "# TYPE lcp_intent_classifier_latency_ms_count counter",
        f"lcp_intent_classifier_latency_ms_count {snap['classifier_latency_ms_samples']}",
        "# HELP lcp_intent_classifier_cost_usd_total Classifier call cost from the pricing table.",
        "# TYPE lcp_intent_classifier_cost_usd_total counter",
        f"lcp_intent_classifier_cost_usd_total {snap['classifier_cost_usd']:.8f}",
        "# HELP lcp_intent_classifier_errors_total Classifier calls that failed and fell back.",
        "# TYPE lcp_intent_classifier_errors_total counter",
        f"lcp_intent_classifier_errors_total {snap['classifier_errors']}",
        "# HELP lcp_routing_selections_total Routing selections by profile and reason.",
        "# TYPE lcp_routing_selections_total counter",
    ]
    for key, n in sorted(snap["selections"].items()):
        prof, _, reason = key.partition("|")
        lines.append(f'lcp_routing_selections_total{{profile="{_esc(prof)}",reason="{_esc(reason)}"}} {n:g}')
    lines += [
        "# HELP lcp_routing_exclusions_total Chain steps removed by a governance constraint.",
        "# TYPE lcp_routing_exclusions_total counter",
    ]
    for reason, n in sorted(snap["exclusions"].items()):
        lines.append(f'lcp_routing_exclusions_total{{reason="{_esc(reason)}"}} {n:g}')
    lines += [
        "# HELP lcp_routing_fallbacks_total Auto Intent decisions that fell back.",
        "# TYPE lcp_routing_fallbacks_total counter",
    ]
    for key, n in sorted(snap["fallbacks"].items()):
        prof, _, kind = key.partition("|")
        lines.append(f'lcp_routing_fallbacks_total{{profile="{_esc(prof)}",kind="{_esc(kind)}"}} {n:g}')
    if cache is not None:
        try:
            lines.extend(cache.metric_lines())
        except Exception:  # noqa: BLE001
            pass
    if engine is not None:
        try:
            lines.extend(window_lines(engine, hours=hours))
        except Exception:  # noqa: BLE001
            pass
    return lines


def _esc(value: str) -> str:
    return str(value or "").replace("\\", "\\\\").replace('"', "'").replace("\n", " ")


def window_lines(engine, hours: int = 24) -> list[str]:
    """DB-derived series over routing_decisions for the last *hours* (restart-proof)."""
    try:
        from .models import RoutingDecision, get_session
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        out: list[str] = []
        with get_session(engine) as session:
            rows = (
                session.query(RoutingDecision.intent_text, RoutingDecision.base_intent,
                              RoutingDecision.classification_source,
                              RoutingDecision.selection_reason,
                              RoutingDecision.confidence, RoutingDecision.margin,
                              RoutingDecision.classification_latency_ms,
                              RoutingDecision.served_provider,
                              RoutingDecision.provider)
                .filter(RoutingDecision.ts >= cutoff)
                .filter(RoutingDecision.policy.in_(("auto_intent", "auto_tier")))
                .all()
            )
        total = len(rows)
        if total == 0:
            out.append(f'# lcp_routing_window_hours{{hours="{hours}"}} 0')
            return out

        by_source: dict[str, int] = {}
        by_intent: dict[str, int] = {}
        by_selection: dict[str, int] = {}
        latencies: list[int] = []
        served_diff = 0
        for (intent_text, base_intent, csrc, sreason, conf, margin, lat,
             served_provider, selected_provider) in rows:
            by_source[csrc or "unknown"] = by_source.get(csrc or "unknown", 0) + 1
            if base_intent:
                by_intent[base_intent] = by_intent.get(base_intent, 0) + 1
            by_selection[sreason or "unknown"] = by_selection.get(sreason or "unknown", 0) + 1
            if lat is not None:
                latencies.append(int(lat))
            if served_provider and selected_provider and served_provider != selected_provider:
                served_diff += 1

        out.append("# HELP lcp_routing_window_decisions Decisions in the window.")
        out.append("# TYPE lcp_routing_window_decisions gauge")
        out.append(f'lcp_routing_window_decisions{{hours="{hours}"}} {total}')
        out.append("# HELP lcp_routing_window_decisions_total Decisions by classification source.")
        out.append("# TYPE lcp_routing_window_decisions_total gauge")
        for src, n in sorted(by_source.items()):
            out.append(f'lcp_routing_window_decisions_total{{hours="{hours}",source="{_esc(src)}"}} {n}')
        out.append("# HELP lcp_routing_window_intent_total Decisions by proposed intent (top 20).")
        out.append("# TYPE lcp_routing_window_intent_total gauge")
        for intent, n in sorted(by_intent.items(), key=lambda kv: -kv[1])[:20]:
            out.append(f'lcp_routing_window_intent_total{{hours="{hours}",intent="{_esc(intent)}"}} {n}')
        out.append("# HELP lcp_routing_window_selection_total Decisions by selection reason.")
        out.append("# TYPE lcp_routing_window_selection_total gauge")
        for reason, n in sorted(by_selection.items()):
            out.append(f'lcp_routing_window_selection_total{{hours="{hours}",reason="{_esc(reason)}"}} {n}')
        out.append("# HELP lcp_routing_window_served_mismatch Decisions where the serving provider differed from the selected one.")
        out.append("# TYPE lcp_routing_window_served_mismatch gauge")
        out.append(f'lcp_routing_window_served_mismatch{{hours="{hours}"}} {served_diff}')
        if latencies:
            latencies.sort()
            p = lambda q: latencies[min(len(latencies) - 1, int(q * len(latencies)))]
            out.append("# HELP lcp_routing_window_classifier_latency_ms Classifier latency quantiles.")
            out.append("# TYPE lcp_routing_window_classifier_latency_ms gauge")
            out.append(f'lcp_routing_window_classifier_latency_ms{{quantile="0.5",hours="{hours}"}} {p(0.5)}')
            out.append(f'lcp_routing_window_classifier_latency_ms{{quantile="0.95",hours="{hours}"}} {p(0.95)}')
        return out
    except Exception as exc:  # noqa: BLE001 — a metrics read must fail silent
        logger.debug("routing_window_metrics_failed", error=str(exc)[:160])
        return []


def snapshot(engine, hours: int = 24) -> dict:
    """JSON view for the admin API / dashboard."""
    live = live_snapshot()
    db: dict = {"hours": hours}
    try:
        from .models import RoutingDecision, get_session
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        by_source: dict[str, int] = {}
        by_intent: dict[str, int] = {}
        by_reason: dict[str, int] = {}
        served_diff = 0
        total = 0
        latencies: list[int] = []
        with get_session(engine) as session:
            for (base_intent, csrc, sreason, lat, served, selected) in (
                session.query(RoutingDecision.base_intent,
                              RoutingDecision.classification_source,
                              RoutingDecision.selection_reason,
                              RoutingDecision.classification_latency_ms,
                              RoutingDecision.served_provider,
                              RoutingDecision.provider)
                .filter(RoutingDecision.ts >= cutoff)
                .filter(RoutingDecision.policy.in_(("auto_intent", "auto_tier")))
                .all()
            ):
                total += 1
                by_source[csrc or "unknown"] = by_source.get(csrc or "unknown", 0) + 1
                if base_intent:
                    by_intent[base_intent] = by_intent.get(base_intent, 0) + 1
                by_reason[sreason or "unknown"] = by_reason.get(sreason or "unknown", 0) + 1
                if lat is not None:
                    latencies.append(int(lat))
                if served and selected and served != selected:
                    served_diff += 1
        latencies.sort()
        db.update({
            "decisions": total,
            "by_source": by_source,
            "intent_distribution": dict(sorted(by_intent.items(), key=lambda kv: -kv[1])[:20]),
            "by_selection_reason": by_reason,
            "served_mismatch": served_diff,
            "served_mismatch_rate": round(served_diff / total, 4) if total else None,
            "classifier_latency_ms_p50": (latencies[int(0.5 * len(latencies))] if latencies else None),
            "classifier_latency_ms_p95": (latencies[min(len(latencies) - 1, int(0.95 * len(latencies)))] if latencies else None),
        })
    except Exception as exc:  # noqa: BLE001
        db["error"] = str(exc)[:160]
    return {"live": live, "window": db}
