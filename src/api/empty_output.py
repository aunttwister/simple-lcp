"""Counters for turns that ended with no assistant output at all.

CUR-397. The class now fails over correctly (`ProviderEmptyResponseError`), but a
failover is only visible as a *consequence*: the ledger records the provider that
served the retry, not the one that returned nothing. So the defect that caused
the failover leaves no trace anywhere a rule can read.

Three verdicts, deliberately separate, because they have different owners:

* ``stream_exhausted`` — the reader ENDED with no content and no tool call. A
  zero-frame response. The CUR-397 shape.
* ``stream_terminal``  — a terminal frame (`finish_reason`) arrived with nothing
  before it. The CUR-390 shape: `role: assistant` + `stop`, nothing else.
* ``nonstream``        — a 2xx body with no content, no tool calls, no reasoning
  and no billed tokens.

Why one counter and not three metrics: the interesting question in an alert is
"is a provider returning nothing right now", and the answer is the sum. The
``kind`` label answers the follow-up — *how* — without a second scrape.

Nothing here is on the request path's hot loop: it is a dict lookup and an
integer add, and only on the failure path.
"""

from __future__ import annotations

import threading

_LOCK = threading.Lock()

#: (provider, kind) -> count
_COUNTS: dict[tuple[str, str], int] = {}

#: The kinds above, exported as a set so a caller cannot invent a label value
#: that silently becomes a new time series nobody alerts on.
KINDS = ("stream_exhausted", "stream_terminal", "nonstream")


def note(provider: str, kind: str) -> None:
    """Count one empty turn. Never raises — this is diagnostic, not control."""
    if kind not in KINDS:
        # An unknown kind would create a series the rules do not cover, which is
        # worse than a wrong label: alerting would look complete while missing
        # the case. Fold it into the closest one and keep the count honest.
        kind = "nonstream"
    key = ((provider or "unknown").strip() or "unknown", kind)
    with _LOCK:
        _COUNTS[key] = _COUNTS.get(key, 0) + 1


def reset() -> None:
    with _LOCK:
        _COUNTS.clear()


def snapshot() -> dict[tuple[str, str], int]:
    with _LOCK:
        return dict(_COUNTS)


def metric_lines() -> list[str]:
    """Prometheus text for everything counted since start."""
    snap = snapshot()
    out = [
        "# HELP lcp_empty_output_total 2xx turns that carried no assistant output, "
        "by provider and how the emptiness was detected.",
        "# TYPE lcp_empty_output_total counter",
    ]
    for (provider, kind), n in sorted(snap.items()):
        out.append(
            f'lcp_empty_output_total{{provider="{provider}",kind="{kind}"}} {n}'
        )
    return out
