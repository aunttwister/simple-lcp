"""Terminal failures, counted by the provider they are attributed to.

CUR-397 follow-on. The ledger now names the provider on a terminal failure, but a
ledger is queried by hand; an ALERT needs a series. Without this, a regression in
attribution (a new failure path that forgets to name its provider) is silent —
the fix would rot exactly the way the original defect did.

``provider="unknown"`` is a real, useful label here rather than a hole: it is the
one value that says "the gateway could not attribute this", and a steady rate of
it means a failure path exists that does not know what it is about. A handful is
normal — a client error that never reached the wire genuinely has no provider.

Bounded by construction: the label set is the providers in the config, plus
``unknown``. It cannot grow with traffic.
"""

from __future__ import annotations

import threading

_LOCK = threading.Lock()

#: provider -> count
_COUNTS: dict[str, int] = {}


def note(provider: str | None) -> None:
    """Count one terminal failure. Never raises — diagnostics, not control."""
    key = (provider or "").strip() or "unknown"
    with _LOCK:
        _COUNTS[key] = _COUNTS.get(key, 0) + 1


def reset() -> None:
    with _LOCK:
        _COUNTS.clear()


def snapshot() -> dict[str, int]:
    with _LOCK:
        return dict(_COUNTS)


def metric_lines() -> list[str]:
    out = [
        "# HELP lcp_failures_total Terminal request failures, by the provider they "
        "are attributed to. provider=\"unknown\" means the gateway could not name one.",
        "# TYPE lcp_failures_total counter",
    ]
    for provider, n in sorted(snapshot().items()):
        out.append(f'lcp_failures_total{{provider="{provider}"}} {n}')
    return out
