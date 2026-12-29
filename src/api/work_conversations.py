"""Unified conversation-centered log view.

Three log realms currently sit in separate tables under the same costs.db:

* ``requests``           — every chat-completions call (model, provider, tokens,
                           cost, latency, success/error)
* ``routing_decisions``  — the router's provider decision per request (task
                           label, policy/action, and a summary of the
                           conversation content that drove it)
* (external) the board decisions ledger, joined by profile+time later

Until now nothing tied them together. This module introduces the missing
correlation key — ``conversation_id`` — on both tables:

* NEW calls are stamped at write time with a harness-agnostic per-conversation
  id: an explicit session header (``x-opencode-session``, ``x-session-id``, ...),
  a request-body session key, or a content anchor resolved from the stored
  transcript when the client sends none. Rows written before that identity
  existed get NULL and are covered by a one-time BACKFILL: same (profile, model),
  gaps <= 5 minutes form one conversation.
* The backfill is deterministic and idempotent (fills NULLs only).

The view then renders conversations newest-first: a short summary (first user
message + counts) per conversation, expanding into the chronological sequence
of request + routing events. Determinstic summaries in v1; an LLM summary
pass is a later, optional refinement.
"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

# The shared log-table module — owns ordering (newest first by default) and the
# pagination window for every log view, so no view invents its own ORDER BY.
from ..ui import tables

# conversation_id values are opaque strings: a client session header, an
# ``auto-<hash>`` id assigned when the client sent none, or a deterministic
# backfill id like "c<10 hex>".
_CONV_SQLITE = "data/costs.db"

# ── Sort allow-lists ────────────────────────────────────────────────────────
# (key, label, ORDER BY fragment). The first entry is the default, and it is
# always newest-to-oldest. Fragments are static strings authored here — the
# client only ever sends a key, never SQL.
CONVERSATION_SORTS: Tuple[tables.SortSpec, ...] = (
    ("newest", "Newest activity first", "last_seen DESC, conversation_id DESC"),
    ("oldest", "Oldest activity first", "last_seen ASC, conversation_id DESC"),
)
REQUEST_SORTS: Tuple[tables.SortSpec, ...] = (
    ("newest", "Newest first", "id DESC"),
    ("oldest", "Oldest first", "id ASC"),
    # Column sorts. The three numeric columns are the ones a spend console is
    # read for — "what cost the most", "what burned the most tokens", "what was
    # slowest" — and none of them can be answered by scanning one page of a
    # newest-first window. Each is a static fragment authored here; the client
    # only ever sends the key.
    ("cost", "Costliest first", "cost DESC, id DESC"),
    ("tokens", "Most tokens first", "(prompt_tokens + completion_tokens) DESC, id DESC"),
    ("latency", "Slowest first", "latency_ms DESC, id DESC"),
)
ROUTING_SORTS: Tuple[tables.SortSpec, ...] = (
    ("newest", "Newest first", "id DESC"),
    ("oldest", "Oldest first", "id ASC"),
)


def db_path() -> str:
    return os.environ.get("LCP_COSTS_DB") or os.environ.get("COST_DB") or _CONV_SQLITE


def _connect() -> sqlite3.Connection:
    con = sqlite3.connect(db_path(), timeout=10)
    con.row_factory = sqlite3.Row
    return con


def ensure_schema() -> None:
    """Idempotent ALTER: add conversation_id to both tables + the persisted
    conversations table (name/summary generated once and stored)."""
    con = _connect()
    try:
        for table in ("requests", "routing_decisions"):
            # Guard on existence: ``ALTER TABLE`` raises on a table that is not
            # there, which aborted the rest of this function — including the
            # CREATE below — on any database that had never been served. That made
            # the conversations table impossible to create from a clean DB.
            present = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,)).fetchone()
            if not present:
                continue
            cols = {r[1] for r in con.execute("PRAGMA table_info(%s)" % table)}
            if "conversation_id" not in cols:
                con.execute("ALTER TABLE %s ADD COLUMN conversation_id TEXT" % table)
        con.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                conversation_id TEXT PRIMARY KEY,
                name TEXT,
                summary TEXT,
                profile TEXT,
                model TEXT,
                first_seen TEXT,
                last_seen TEXT,
                calls INTEGER,
                tokens INTEGER,
                cost REAL,
                errors INTEGER,
                generated_at TEXT
            )
        """)
        con.commit()
    finally:
        con.close()


def stamp_new(request_id: int, conversation_id: str, profile: str,
              ts: str) -> None:
    """Stamp a JUST-inserted request + the routing decisions of the same call.

    Called by the proxy at the end of a request when the client sent a real
    per-conversation header. The request row is matched by its primary key;
    the routing rows by the request's timestamp window (±30s), which keeps
    the stamp from touching unrelated traffic.
    """
    ensure_schema()
    con = _connect()
    try:
        con.execute(
            "UPDATE requests SET conversation_id = ? WHERE id = ? "
            "AND conversation_id IS NULL",
            (conversation_id, request_id))
        delta = 30  # seconds of slack for the routing rows of this call
        con.execute(
            """
            UPDATE routing_decisions SET conversation_id = ?
            WHERE conversation_id IS NULL
              AND profile = ?
              AND datetime(ts) BETWEEN datetime(?, '-%d seconds')
                                     AND datetime(?, '+%d seconds')
            """ % (delta, delta),
            (conversation_id, profile, ts, ts))
        con.commit()
    finally:
        con.close()



def _profiles() -> List[str]:
    """Every profile that appears in the request log.

    Deliberately NOT limited to rows with a conversation id: the filter exists
    to narrow the log, and a profile whose calls never joined a conversation
    still has rows worth filtering to.
    """
    con = _connect()
    try:
        return [r[0] for r in con.execute(
            "SELECT DISTINCT profile FROM requests ORDER BY profile")]
    finally:
        con.close()


def requests_view(params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Paginated raw request log (Requests tab). Newest first by default."""
    params = params or {}
    profile_filter = str(params.get("profile") or "").strip()
    where = ""
    args: List[Any] = []
    if profile_filter:
        where = " WHERE profile = ?"
        args = [profile_filter]
    con = _connect()
    try:
        total = con.execute("SELECT COUNT(*) FROM requests" + where, args).fetchone()[0]
        st = tables.state(params, REQUEST_SORTS, total)
        limit_sql, limit_args = tables.limit_clause(st)
        rows = con.execute(
            "SELECT id, timestamp, profile, model, provider, prompt_tokens, "
            "completion_tokens, cost, latency_ms, success, error_type, "
            "conversation_id FROM requests" + where +
            " ORDER BY " + st["order_sql"] + limit_sql,
            args + limit_args).fetchall()
        con.close()
    except sqlite3.Error:
        con.close()
        raise
    return {
        "rows": [dict(r) for r in rows],
        "total": total,
        "filter": tables.filter_payload(st, total, profile=profile_filter,
                                        profiles=_profiles()),
    }


def provider_decisions_view(params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Paginated provider-routing decisions log (Provider decisions tab)."""
    params = params or {}
    con = _connect()
    try:
        total = con.execute(
            "SELECT COUNT(*) FROM routing_decisions").fetchone()[0]
        st = tables.state(params, ROUTING_SORTS, total)
        limit_sql, limit_args = tables.limit_clause(st)
        rows = con.execute(
            "SELECT id, ts, profile, task, policy, action, provider, model, "
            "score, note, conversation_id FROM routing_decisions "
            "ORDER BY " + st["order_sql"] + limit_sql, limit_args).fetchall()
        con.close()
    except sqlite3.Error:
        con.close()
        raise
    return {
        "rows": [dict(r) for r in rows],
        "total": total,
        "filter": tables.filter_payload(st, total),
    }


# ── Per-request decision graph (CUR-105) ────────────────────────────────────
#
# A read-only reconstruction of ONE request's routing chain, drawn from rows the
# server already writes — no new instrumentation:
#
#   * ``requests``           — the terminal attempt (provider/model/success).
#   * ``failover_events``    — the runtime hand-offs (from_provider → to_provider
#                              with the move reason).
#   * ``routing_decisions``  — the router's entry pick (action/note/l4 reason).
#
# The chain is walked backwards from the request's serving provider through the
# failover events (each event's ``to_provider`` lands on the next attempt's
# ``from_provider``), which tolerates concurrent traffic better than a naive
# time-window: an event only joins the chain when it terminates in the provider
# this request actually recorded. Events are matched to the request by
# ``request_id`` when set (currently never — the pipeline persists them NULL),
# else by profile + the window between the previous same-profile request and
# this one.

#: ``failover_events.reason`` → operator-facing edge label. The raw reason is
#: preserved in the payload for the raw-JSON view; unknown reasons render as-is.
REASON_LABELS: Dict[str, str] = {
    "ProviderCreditsError": "budget block",
    "ProviderRateLimitError": "rate limit",
    "ProviderTimeoutError": "timeout",
    "ProviderAuthError": "auth failure",
    "ProviderInternalError": "upstream 5xx",
    "ProviderEmptyResponseError": "empty stream",
    "ProviderBadRequestError": "bad request",
    "OverCapacity": "over capacity",
    "ProviderOverCapacityError": "over capacity",
    "MemoryPressure": "memory pressure",
    "ProviderMemoryPressureError": "memory pressure",
    "FirstByteTimeout": "first-byte timeout",
    "ProviderFirstByteTimeoutError": "first-byte timeout",
    "ProviderUnknownRefusalError": "refused (unknown class)",
    "ConfigError": "config error",
}

#: ``routing_decisions.action`` → operator-facing label for the entry note.
ROUTING_ACTION_LABELS: Dict[str, str] = {
    "prefer": "prefer",
    "reorder": "reorder",
    "keep_default": "keep default",
    "explore": "explore",
    "below_min_score": "margin gate",
}


def _tables(con: sqlite3.Connection) -> set:
    return {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def _parse_json(raw: Optional[str]) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _failover_events(con: sqlite3.Connection, req: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Failover events attributable to this request, oldest first.

    The lower bound is the previous same-profile request's timestamp, so a burst
    of failovers is not borrowed from the request that came before. The upper
    bound is the request's own timestamp (failovers are recorded while the
    request is in flight, before ``record_cost`` stamps the terminal row).
    """
    if "failover_events" not in _tables(con):
        return []
    profile = req.get("profile")
    prev = con.execute(
        "SELECT timestamp FROM requests WHERE profile=? AND id<? "
        "ORDER BY id DESC LIMIT 1",
        (profile, req["id"])).fetchone()
    rows = con.execute(
        "SELECT * FROM failover_events "
        "WHERE profile=? AND timestamp <= ? "
        "AND (request_id = ? OR request_id IS NULL) "
        "ORDER BY timestamp, id",
        (profile, req["timestamp"], req["id"])).fetchall()
    events = [dict(r) for r in rows]
    if prev is not None and prev[0] is not None:
        lo = prev[0]
        events = [e for e in events if (e.get("timestamp") or "") >= lo]
    return events


def _routing_decision(con: sqlite3.Connection, req: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The router's entry decision for this request, when one is recorded."""
    if "routing_decisions" not in _tables(con):
        return None
    profile = req.get("profile")
    rows = con.execute(
        "SELECT * FROM routing_decisions WHERE profile=? AND ts <= ? "
        "AND datetime(ts) >= datetime(?, '-300 seconds') "
        "ORDER BY ts DESC, id DESC",
        (profile, req["timestamp"], req["timestamp"])).fetchall()
    if not rows:
        return None
    rows = [dict(r) for r in rows]
    cid = req.get("conversation_id")
    if cid:
        for r in rows:
            if r.get("conversation_id") == cid:
                return r
    return rows[0]


def _entry_note(rd: Optional[Dict[str, Any]]) -> Optional[str]:
    """Human note for the entry node, from the routing decision's own fields."""
    if not rd:
        return None
    parts: List[str] = []
    action = (rd.get("action") or "").strip()
    if action:
        parts.append(ROUTING_ACTION_LABELS.get(action, action))
    l4 = _parse_json(rd.get("l4_json"))
    if isinstance(l4, dict):
        rule = l4.get("rule_id")
        reason = l4.get("reason")
        margin = l4.get("margin")
        if reason and reason != action:
            parts.append(str(reason))
        if rule:
            parts.append(f"rule={rule}")
        if margin is not None:
            parts.append(f"margin={margin}")
    note = (rd.get("note") or "").strip()
    if note:
        parts.append(note)
    return " · ".join(p for p in parts if p) or None


def decision_graph_view(params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Read-only routing chain for one request (Decision-graph toggle, CUR-105).

    Returns the reconstructed attempt chain as nodes + edges, each derived only
    from rows the server already persists. No conversation bodies, no new
    writes.
    """
    params = params or {}
    raw_id = str(params.get("request_id") or "").strip()
    try:
        request_id = int(raw_id)
    except (TypeError, ValueError):
        return {"available": False, "request_id": raw_id or None,
                "error": "request_id must be an integer"}
    con = _connect()
    try:
        req = con.execute("SELECT * FROM requests WHERE id=?",
                          (request_id,)).fetchone()
        if req is None:
            return {"available": False, "request_id": request_id,
                    "error": "no such request"}
        req = dict(req)

        events = _failover_events(con, req)
        # Walk backwards from the terminal provider: each hop takes the LATEST
        # event whose ``to_provider`` is the provider we are landing on.
        cur_to = req.get("provider")
        hops: List[Dict[str, Any]] = []
        for e in reversed(events):
            if e["to_provider"] == cur_to:
                hops.append(e)
                cur_to = e["from_provider"]
        hops.reverse()  # oldest → newest

        rd = _routing_decision(con, req)
        entry_note = _entry_note(rd)
        # The routing decision records the entry provider + model; failover
        # events do not. Recover the entry model when the decision chose the
        # provider this chain actually started on.
        entry_provider = hops[0]["from_provider"] if hops else req.get("provider")
        entry_model = None
        if rd and rd.get("provider") == entry_provider:
            entry_model = rd.get("model")

        nodes: List[Dict[str, Any]] = []
        for k, e in enumerate(hops):
            nodes.append({
                "attempt": k,
                "provider": e["from_provider"],
                "model": entry_model if k == 0 else None,
                "status": "failed",
                "ts": e["timestamp"],
                "note": entry_note if k == 0 else None,
            })
        served = bool(req.get("success"))
        nodes.append({
            "attempt": len(hops),
            "provider": req.get("provider"),
            "model": req.get("model"),
            "status": ("served" if not hops else "fallback") if served else "failed",
            "ts": req.get("timestamp"),
            "note": entry_note if not hops else None,
        })

        edges = [
            {"from": i, "to": i + 1,
             "reason": e["reason"],
             "label": REASON_LABELS.get(e["reason"], e["reason"])}
            for i, e in enumerate(hops)
        ]

        return {
            "available": True,
            "request_id": request_id,
            "request": {
                "id": req.get("id"),
                "timestamp": req.get("timestamp"),
                "profile": req.get("profile"),
                "provider": req.get("provider"),
                "model": req.get("model"),
                "success": 1 if served else 0,
                "error_type": req.get("error_type"),
                "latency_ms": req.get("latency_ms"),
                "cost": req.get("cost"),
                "conversation_id": req.get("conversation_id"),
            },
            "nodes": nodes,
            "edges": edges,
            "axis": {
                "start": nodes[0]["ts"] if nodes else None,
                "end": nodes[-1]["ts"] if nodes else None,
            },
        }
    except sqlite3.Error:
        con.close()
        raise
    finally:
        con.close()
