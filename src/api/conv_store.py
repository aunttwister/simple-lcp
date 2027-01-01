"""LCP's own conversation message store.

A conversation is identified harness-agnostically: first from any session or
conversation header the client sends (``x-opencode-session`` for Hermes/OpenCode,
``x-session-id`` for OMP, and other common variants), then from request-body
session keys, and finally from the message history itself. The message-history
fallback lets a client that sends no session header still have its transcript
grouped: the first request opens a conversation, and later requests are matched
back to it by the hashes of messages already stored (``conv_anchors``).

This module owns the *messages* of those conversations, so LCP is self-sufficient:
it no longer has to reach into another application's session database to answer
"what was said in this conversation".

Two writers feed one table:

* the one-off migration (``scripts/migrate_conversations.py``) imports the corpus
  that predates this store, with ``origin='migration'``;
* the live capture appends the messages of each request as it is served, with
  ``origin='capture'``.

Both go through :func:`append_messages`, which matches **ordered histories** and
is idempotent: it aligns the incoming sequence with what is stored (including
windows, compaction and repeated turns) and appends only turns not already
represented in order. Re-running the migration therefore adds nothing the second
time, and the next request of a live conversation adds only its new turns — no
duplicated transcripts.

Content is capped at :data:`MESSAGE_CAP` per message. ``content_len`` always
records the true length and ``truncated`` flags the row, so a capped row stays
self-describing and the audit view can report the real size instead of silently
showing a shortened body.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from .work_conversations import db_path

#: Per-message storage cap. A row over this stores a prefix and records the real
#: length in ``content_len``; 578 of the 258 k rows in the current corpus exceed it.
MESSAGE_CAP = 64 * 1024

#: Headers any harness may use to carry a per-conversation id. Ordered: an
#: explicit LCP header wins, then harness-native names. Values are opaque and
#: kept verbatim so existing conversations continue to resolve.
SESSION_HEADERS = (
    "x-lcp-conversation-id",
    "x-lcp-session-id",
    "x-opencode-session",
    "x-session-id",
    "x-conversation-id",
    "x-claude-code-session-id",
    "x-client-session-id",
    "x-codex-session-id",
    "x-pi-session-id",
    "x-chat-session-id",
    "session-id",
    "conversation-id",
)

#: Same idea for clients that put the session in the JSON body instead.
_BODY_SESSION_KEYS = ("conversation_id", "session_id", "thread_id",
                      "conversationId", "sessionId", "threadId")

_ANCHOR_DDL = """
CREATE TABLE IF NOT EXISTS conv_anchors (
    msg_hash TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    profile TEXT,
    PRIMARY KEY (msg_hash, conversation_id)
)
"""

_CONV_MESSAGES_DDL = """
CREATE TABLE IF NOT EXISTS conv_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT,
    content TEXT,
    content_len INTEGER,
    truncated INTEGER DEFAULT 0,
    tool_name TEXT,
    tool_call_id TEXT,
    tool_calls TEXT,
    reasoning TEXT,
    ts TEXT,
    active INTEGER DEFAULT 1,
    compacted INTEGER DEFAULT 0,
    msg_hash TEXT,
    origin TEXT,
    UNIQUE (conversation_id, seq)
)
"""

#: Rollup columns capture writes into ``conversations``. Kept in step with alembic
#: 024 by hand — see the note in :func:`ensure_store` for why it is not imported.
_ROLLUP_COLUMNS = (
    ("source", "TEXT"),
    ("agent_session_id", "TEXT"),
    # alembic 027 — see `models.Request`; duplicated here for the same reason as the rest.
    ("agent_generated", "INTEGER"),
    ("agent_identity", "TEXT"),
    ("started_at", "TEXT"),
    ("ended_at", "TEXT"),
    ("message_count", "INTEGER"),
    ("active_message_count", "INTEGER"),
    ("tool_call_count", "INTEGER"),
    ("input_tokens", "INTEGER"),
    ("output_tokens", "INTEGER"),
    ("imported_at", "TEXT"),
)


def _connect() -> sqlite3.Connection:
    con = sqlite3.connect(db_path(), timeout=30)
    con.row_factory = sqlite3.Row
    return con


def _conversation_columns(con: sqlite3.Connection) -> set:
    """Column names present on ``conversations`` right now.

    Needed because this module's SQL runs before/independently of alembic: a database still
    at revision 026 has no ``agent_generated`` column, and a SELECT naming it would raise
    where the pre-027 behaviour was simply to have no such field.
    """
    try:
        return {r[1] for r in con.execute("PRAGMA table_info(conversations)")}
    except sqlite3.Error:
        return set()


def ensure_store() -> None:
    """Create the message store and the rollup columns capture writes. Idempotent.

    The schema normally arrives with alembic revision 024; this exists so the
    store also works on a database built without the migration line (tests, a
    fresh checkout) and so a running container that predates 024 cannot write
    into a missing table.

    ``conversations`` is created by ``work_conversations.ensure_schema()`` rather
    than by 024, so it is ensured here too — and its rollup columns are added if
    absent. Without that, capture would report messages written while silently
    dropping every rollup. The column list is deliberately duplicated from 024
    rather than imported: a migration is a frozen historical record, and having it
    read app code would let a later edit rewrite what an old revision did.
    """
    con = _connect()
    try:
        con.execute(_CONV_MESSAGES_DDL)
        con.execute(_ANCHOR_DDL)
        _payloads().ensure_payload_schema(con)
        con.commit()
    finally:
        con.close()
    try:
        from . import work_conversations
        work_conversations.ensure_schema()
    except Exception:  # noqa: BLE001 — rollup table is optional at write time
        from .logging_config import get_logger
        get_logger("lcp.conv_store").warning("conv_store_rollup_schema_failed",
                                             exc_info=True)
    _ensure_rollup_columns()


def _ensure_rollup_columns() -> None:
    """Add any rollup column of ``conversations`` that is missing. Idempotent."""
    con = _connect()
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                           "AND name='conversations'").fetchone():
            return
        cols = {r[1] for r in con.execute("PRAGMA table_info(conversations)")}
        for column, ddl in _ROLLUP_COLUMNS:
            if column not in cols:
                con.execute("ALTER TABLE conversations ADD COLUMN %s %s" % (column, ddl))
        con.commit()
    finally:
        con.close()


def _canonical_tool_calls(value: Any) -> Optional[str]:
    """Stable text of a ``tool_calls`` value for hashing/matching.

    Lists and their serialised JSON form have to identify the same turn; a dict
    key order must not manufacture a different message. ``None``, an empty list
    and ``"[]"`` all mean "no calls".
    """
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return value or None
    if value is None or value == [] or value == {} or value == "":
        return None
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
    except (TypeError, ValueError):
        return str(value)


def _canonical_reasoning(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = value if isinstance(value, str) else str(value)
    return text if text != "" else None


def _hash_fields(role: Optional[str], content: Optional[str],
                 tool_name: Optional[str], tool_call_id: Optional[str],
                 tool_calls: Any = None, reasoning: Any = None) -> str:
    h = hashlib.sha1()
    for part in (role or "", content or "", tool_name or "", tool_call_id or ""):
        h.update(part.encode("utf-8", "replace"))
        h.update(b"\x00")
    calls = _canonical_tool_calls(tool_calls)
    if calls is not None:
        h.update(b"\x01tool_calls\x00")
        h.update(calls.encode("utf-8", "replace"))
        h.update(b"\x00")
    reasoning_text = _canonical_reasoning(reasoning)
    if reasoning_text is not None:
        h.update(b"\x01reasoning\x00")
        h.update(reasoning_text.encode("utf-8", "replace"))
        h.update(b"\x00")
    return h.hexdigest()


def content_hash(role: Optional[str], content: Optional[str],
                 tool_name: Optional[str] = None,
                 tool_call_id: Optional[str] = None, *,
                 tool_calls: Any = None,
                 reasoning: Any = None) -> str:
    """Identity of a message within its conversation.

    Role, body, tool linkage, tool calls and reasoning all participate. A
    message with neither calls nor reasoning hashes exactly as it did before
    those fields were included, so existing rows keep matching. The body hashed
    by callers is the full body (``_prepare`` hashes before applying the storage
    cap), so two long bodies sharing a prefix stay distinct.
    """
    return _hash_fields(role, content, tool_name, tool_call_id,
                        tool_calls=tool_calls, reasoning=reasoning)


def _payloads():
    """The payload side-table module (imported lazily to keep legacy light)."""
    from . import conv_payloads
    return conv_payloads


def _decode_stored_rows(con: sqlite3.Connection, conversation_id: str,
                        rows: Iterable[Any], *, matching: bool = False
                        ) -> list[dict[str, Any]]:
    raw = [dict(r) for r in rows]
    if not raw:
        return raw
    payloads = _payloads()
    if matching:
        mode = payloads.mode()
        if mode == "dual":
            # Dual keeps every inline field equal to its ref, so matching can
            # read inline without inflating every row on each capture.
            return raw
        if mode == "legacy":
            if not con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='conv_payload_refs'").fetchone():
                return raw
            if not con.execute(
                "SELECT 1 FROM conv_payload_refs WHERE conversation_id=? LIMIT 1",
                (conversation_id,)).fetchone():
                return raw
    try:
        return payloads.decode_message_rows(con, conversation_id, raw)
    except sqlite3.OperationalError as exc:
        # A pre-payload database (tests / rolled-back schema) still has legacy
        # inline fields; only an absent side table falls back, never corruption.
        if "no such table" in str(exc) and "conv_payload" in str(exc):
            return raw
        raise


def _canonical_tool_calls(value: Any) -> Optional[str]:
    """Semantic identity form for tool_calls, for hash matching only.

    ``function.arguments`` is a JSON string whose whitespace/key order differs
    between a streamed reply and the client's next request (OMP stores compact
    arguments; the stream extractor preserves pretty JSON). Serialising the
    canonical structure lets both forms hash to the same key without rewriting
    the stored, lossless text.
    """
    if value is None:
        return None
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return value if isinstance(value, str) else None
    if not isinstance(parsed, list):
        return None
    out = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else {}
        args = fn.get("arguments")
        if isinstance(args, str):
            try:
                args = json.dumps(json.loads(args), ensure_ascii=False,
                                  sort_keys=True, separators=(",", ":"))
            except (TypeError, ValueError):
                pass
        elif args is not None:
            args = json.dumps(args, ensure_ascii=False, sort_keys=True,
                              separators=(",", ":"))
        out.append({
            "id": item.get("id"),
            "type": item.get("type") or "function",
            "function": {
                "name": fn.get("name") or item.get("name"),
                "arguments": args,
            },
        })
    return json.dumps(out, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _hash_variants(role: Any, content: Any, tool_name: Any,
                   tool_call_id: Any, tool_calls: Any,
                   reasoning: Any) -> set[str]:
    variants = {_hash_fields(role, content, tool_name, tool_call_id,
                             tool_calls, reasoning)}
    canonical = _canonical_tool_calls(tool_calls)
    if canonical is not None and canonical != tool_calls:
        variants.add(_hash_fields(role, content, tool_name, tool_call_id,
                                  canonical, reasoning))
    return variants


def _message_keys(row: dict[str, Any], *, incoming: bool) -> set[str]:
    """Every hash under which a row can match, across hash generations.

    Raw stored hashes are kept alongside hashes recomputed from the row's
    fields: historical rows hashed over a capped prefix or before ``tool_calls``
    and ``reasoning`` participated, and tool-name enrichment changed a stored
    row's name without rewriting its source hash. Tool rows ignore ``tool_name``
    for matching because the name is enriched metadata, not message identity.
    """
    role = row.get("role")
    content = row.get("content")
    if content is None:
        content = ""
    elif not isinstance(content, str):
        content = str(content)
    tool_name = row.get("tool_name")
    tool_call_id = row.get("tool_call_id")
    tool_calls = row.get("tool_calls")
    reasoning = row.get("reasoning")
    keys: set[str] = set()
    raw_hash = row.get("msg_hash")
    if raw_hash:
        keys.add(raw_hash)
    variants = _hash_variants(role, content, tool_name, tool_call_id,
                              tool_calls, reasoning)
    if incoming:
        keys.update(variants)
        if role == "tool":
            keys.update(_hash_variants(role, content, None, tool_call_id,
                                       tool_calls, reasoning))
        return keys

    content_len = row.get("content_len")
    truncated = bool(row.get("truncated")) or (
        isinstance(content_len, int) and content_len > len(content))
    if not truncated:
        keys.update(variants)
        if role == "tool":
            keys.update(_hash_variants(role, content, None, tool_call_id,
                                       tool_calls, reasoning))
        return keys

    # A truncated row stores only the prefix. Historical rows hashed that
    # prefix (with or without tool-name enrichment, with or without calls and
    # reasoning in the hash); current rows hash the full body, so their raw
    # hash already separates bodies that share a prefix. Add prefix variants
    # only when the stored raw hash is one of them (or absent), otherwise two
    # long bodies with the same prefix would collide again.
    prefix_variants = set(variants)
    if role == "tool":
        prefix_variants.update(_hash_variants(role, content, None,
                                              tool_call_id, tool_calls,
                                              reasoning))
    legacy_prefix = _hash_fields(role, content, tool_name, tool_call_id)
    prefix_variants.add(legacy_prefix)
    if role == "tool":
        prefix_variants.add(_hash_fields(role, content, None, tool_call_id))
    if raw_hash is None or raw_hash in prefix_variants:
        keys.update(prefix_variants)
    return keys


def _keys_match(a: set[str], b: set[str]) -> bool:
    return not a.isdisjoint(b)


def _suffix_prefix_overlap(stored_keys: list[set[str]],
                           incoming_keys: list[set[str]]) -> int:
    ns, ni = len(stored_keys), len(incoming_keys)
    if not ns or not ni:
        return 0
    start = max(0, ns - ni)
    first = incoming_keys[0]
    for p in range(start, ns):
        if not _keys_match(stored_keys[p], first):
            continue
        k = ns - p
        if all(_keys_match(stored_keys[p + j], incoming_keys[j])
               for j in range(1, k)):
            return k
    return 0


def _multiset_surplus(stored_keys: list[set[str]],
                      incoming: list[dict[str, Any]],
                      incoming_keys: list[set[str]]
                      ) -> tuple[list[tuple[int, dict[str, Any]]], set[int]]:
    """Incoming rows whose multiplicity exceeds the stored conversation.

    Order-independent on purpose: historical capture distortion left stored
    rows out of canonical order (and with replay duplicates). Each incoming
    row consumes one unused stored row; genuine repeats still append once the
    stored copies are exhausted. Returns the surplus rows with their incoming
    positions and the stored positions consumed by exact matches.
    """
    index: dict[str, list[int]] = {}
    for pos, keys in enumerate(stored_keys):
        for key in keys:
            index.setdefault(key, []).append(pos)
    used: set[int] = set()
    surplus: list[tuple[int, dict[str, Any]]] = []
    for i, (row, keys) in enumerate(zip(incoming, incoming_keys)):
        best = None
        for key in keys:
            for p in index.get(key, ()):
                if p not in used:
                    if best is None or p < best:
                        best = p
                    break
        if best is None:
            surplus.append((i, row))
        else:
            used.add(best)
    return surplus, used


_COMPACTION_PLACEHOLDER_RE = re.compile(
    r"^\s*\[[^\]\n]*\b(?:collapsed|omitted|truncated|placeholder)\b[^\]\n]*\]\s*$",
    re.IGNORECASE,
)


def _is_compaction_placeholder_tool_result(content: Any) -> bool:
    """True only for an explicit bracketed compaction placeholder result."""
    return isinstance(content, str) and bool(
        _COMPACTION_PLACEHOLDER_RE.match(content))


def _paired_tool_rows(incoming: list[dict[str, Any]], assistant_idx: int,
                      call_ids: set[str]) -> list[tuple[int, dict[str, Any]]]:
    """Tool results directly following an assistant turn for its call ids."""
    rows: list[tuple[int, dict[str, Any]]] = []
    for idx in range(assistant_idx + 1, len(incoming)):
        row = incoming[idx]
        role = row.get("role")
        if role != "tool":
            break
        if str(row.get("tool_call_id") or "") in call_ids:
            rows.append((idx, row))
    return rows


def _filter_compaction_rewrites(
        incoming: list[dict[str, Any]],
        surplus: list[tuple[int, dict[str, Any]]],
        stored: list[dict[str, Any]],
        used: set[int]) -> list[dict[str, Any]]:
    """Drop rows that only rewrite an already-stored turn during compaction.

    A compaction replay may rewrite an assistant turn and replace its tool
    result with a recognized bracketed placeholder while reusing the same
    ``tool_call_id``. Exact hashing cannot match those rows, so they look new.
    Suppress them only when they are rewrites of stored rows that no exact
    match consumed:

    * an assistant rewrite has the same canonical ``tool_calls`` (same ids,
      names and arguments) as an unused stored assistant row **and every
      paired tool result is a recognized compaction placeholder**;
    * a placeholder tool result follows a suppressed assistant rewrite, or a
      replayed unchanged assistant, and shares its ``tool_call_id`` with an
      unused stored tool row.

    Changed assistant text plus a changed non-placeholder result is a new
    turn and is preserved. Genuinely distinct turns that reuse a
    ``tool_call_id`` — changed results, different arguments, repeated
    legitimate turns and sliding windows — remain lossless.
    """
    suppressed_assistant: set[int] = set()
    kept: list[dict[str, Any]] = []
    for idx, m in surplus:
        role = m.get("role")
        if role == "assistant":
            call_ids = _tool_call_ids(m.get("tool_calls"))
            canonical = _canonical_tool_calls(m.get("tool_calls"))
            match_pos = None
            if call_ids and canonical is not None:
                for pos, srow in enumerate(stored):
                    if pos in used or srow.get("role") != "assistant":
                        continue
                    if _tool_call_ids(srow.get("tool_calls")) != call_ids:
                        continue
                    if _canonical_tool_calls(srow.get("tool_calls")) != canonical:
                        continue
                    match_pos = pos
                    break
            if match_pos is not None:
                paired = _paired_tool_rows(incoming, idx, call_ids)
                placeholders = [
                    _is_compaction_placeholder_tool_result(r.get("content"))
                    for _, r in paired
                ]
                # Suppress only when every paired result is a recognized
                # compaction placeholder. Changed assistant text plus a real
                # changed result is a new turn, not a rewrite.
                if placeholders and all(placeholders):
                    used.add(match_pos)
                    suppressed_assistant.add(idx)
                    continue
        elif role == "tool":
            tid = m.get("tool_call_id")
            if (tid is not None
                    and _is_compaction_placeholder_tool_result(m.get("content"))):
                tid = str(tid)
                previous = None
                for j in range(idx - 1, -1, -1):
                    if (incoming[j].get("role") == "assistant"
                            and tid in _tool_call_ids(incoming[j].get("tool_calls"))):
                        previous = j
                        break
                can_suppress = previous is not None and previous in suppressed_assistant
                if previous is not None and not can_suppress:
                    prev = incoming[previous]
                    prev_ids = _tool_call_ids(prev.get("tool_calls"))
                    prev_canonical = _canonical_tool_calls(prev.get("tool_calls"))
                    if prev_canonical is not None:
                        for pos, srow in enumerate(stored):
                            if (pos in used and srow.get("role") == "assistant"
                                    and _canonical_tool_calls(srow.get("tool_calls")) == prev_canonical
                                    and _tool_call_ids(srow.get("tool_calls")) == prev_ids):
                                can_suppress = True
                                break
                if can_suppress:
                    match_pos = None
                    for pos, srow in enumerate(stored):
                        if pos in used or srow.get("role") != "tool":
                            continue
                        if str(srow.get("tool_call_id") or "") != tid:
                            continue
                        match_pos = pos
                        break
                    if match_pos is not None:
                        used.add(match_pos)
                        continue
        kept.append(m)
    return kept


def _tool_call_ids(value: Any) -> set[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return set()
    if not isinstance(value, list):
        return set()
    out = set()
    for item in value:
        if isinstance(item, dict) and item.get("id"):
            out.add(str(item["id"]))
    return out


def _tool_name_lookup(messages: Iterable[dict[str, Any]]) -> dict[str, str]:
    """Map a ``tool_call_id`` to its tool's name from a capture batch.

    The assistant turn that calls a tool carries ``tool_calls[]`` with the name
    (under ``function.name``); the follow-up ``tool`` result carries only the
    ``tool_call_id``. Building the map once lets every tool row in the batch be
    named from the call that produced it, instead of storing NULL names.

    ``tool_calls`` is read in BOTH shapes and both must keep working: a raw
    client message carries a list, while a batch assembled for storage may
    already hold the serialised form. Reading lists only made this map silently
    empty on every live request — the unit test passed against raw dicts while
    production stored a NULL name (measured on prod: 21,891 unnamed tool rows,
    still arriving daily).
    """
    lookup: dict[str, str] = {}
    for m in messages:
        if not isinstance(m, dict):
            continue
        tcs = m.get("tool_calls")
        if isinstance(tcs, str):
            try:
                tcs = json.loads(tcs)
            except (ValueError, TypeError):
                continue
        if not isinstance(tcs, list):
            continue
        for tc in tcs:
            if not isinstance(tc, dict):
                continue
            tc_id = tc.get("id")
            if not tc_id or tc_id in lookup:
                continue
            fn = tc.get("function") or {}
            name = (fn.get("name") if isinstance(fn, dict) else None) or tc.get("name")
            if name:
                lookup[tc_id] = name
    return lookup


def _prepare(message: dict[str, Any],
             tool_names: Optional[dict[str, str]] = None) -> dict[str, Any]:
    """Normalise one incoming message into a storable row (content capped)."""
    raw = message.get("content")
    body = raw if isinstance(raw, str) else ("" if raw is None else str(raw))
    true_len = len(body)
    full_body = body
    truncated = true_len > MESSAGE_CAP
    if truncated:
        body = body[:MESSAGE_CAP]
    role = message.get("role")
    tool_name = message.get("tool_name")
    tool_call_id = message.get("tool_call_id")
    # A generic OpenAI-format `tool` result carries only a `tool_call_id` — the
    # tool's NAME lives on the assistant turn that called it (`tool_calls[]`).
    # Resolve it here so a stored tool row is never left with a NULL name when
    # the call that produced it is in the same capture batch. (Anonymous
    # user-tools with no caller still stay unnamed.)
    if not tool_name and tool_call_id and tool_names:
        tool_name = tool_names.get(tool_call_id)
    # ``tool_calls`` is serialised HERE, and only here: it is the one place a row
    # is built, so a caller may hand over the raw list (the reply recovered from
    # the stream) or an already-serialised value, and both reach SQLite as TEXT.
    tool_calls = message.get("tool_calls")
    if not isinstance(tool_calls, str):
        tool_calls = _dump(tool_calls) if tool_calls else None
    reasoning = message.get("reasoning")
    return {
        "role": role,
        "content": body,
        "content_len": true_len,
        "truncated": 1 if truncated else 0,
        "tool_name": tool_name,
        "tool_call_id": tool_call_id,
        "tool_calls": tool_calls or None,
        "reasoning": reasoning,
        "ts": message.get("ts"),
        "active": int(message.get("active", 1) or 0),
        "compacted": int(message.get("compacted", 0) or 0),
        # Hash the FULL body before the storage cap: two bodies that share their
        # first MESSAGE_CAP characters still differ only at the end.
        "msg_hash": content_hash(role, full_body, tool_name, tool_call_id,
                                 tool_calls=tool_calls, reasoning=reasoning),
    }


def append_messages(conversation_id: str, messages: Iterable[dict[str, Any]],
                    *, origin: str,
                    con: Optional[sqlite3.Connection] = None,
                    prepared: Optional[list[dict[str, Any]]] = None) -> int:
    """Append *messages* to a conversation, skipping those already stored.

    Returns the number of rows actually written, so a caller can tell "imported"
    from "already present" without re-reading.

    Dedup matches ORDERED histories, not counts. A stored suffix that equals the
    incoming prefix (a full-history continuation, a compacted tail, or a client
    window) anchors the replay and only the new suffix is appended. If no such
    alignment exists, the incoming sequence is matched greedily in order against
    the stored rows so middle compaction and changed turns append only what is
    new, while repeated identical turns keep their multiplicity.

    The read and write run in one ``BEGIN IMMEDIATE`` transaction so concurrent
    writers serialize and cannot both claim the same ``seq``. In dual/compressed
    modes payload refs are written on the same connection after ``INSERT`` and
    before ``commit`` — any payload failure rolls the whole batch back.
    """
    if prepared is None:
        message_list = list(messages)
        _tool_names = _tool_name_lookup(message_list)
        prepared = [_prepare(m, _tool_names) for m in message_list]
    if not prepared:
        return 0

    own = con is None
    if own:
        con = _connect()
        try:
            con.execute("BEGIN IMMEDIATE")
        except Exception:
            con.close()
            raise
    try:
        stored_raw = [dict(r) for r in con.execute(
            "SELECT seq, role, content, content_len, truncated, tool_name, "
            "       tool_call_id, tool_calls, reasoning, msg_hash "
            "FROM conv_messages WHERE conversation_id=? ORDER BY seq",
            (conversation_id,),
        ).fetchall()]
        stored = _decode_stored_rows(con, conversation_id, stored_raw,
                                     matching=True)
        stored_keys = [_message_keys(row, incoming=False) for row in stored]
        incoming_keys = [_message_keys(m, incoming=True) for m in prepared]

        overlap = _suffix_prefix_overlap(stored_keys, incoming_keys)
        if overlap and overlap == len(incoming_keys):
            surplus = []
        else:
            surplus_rows, used = _multiset_surplus(
                stored_keys, prepared, incoming_keys)
            surplus = _filter_compaction_rewrites(
                prepared, surplus_rows, stored, used)
        if not surplus:
            con.commit()
            return 0

        next_seq = max((r["seq"] for r in stored_raw
                        if r.get("seq") is not None), default=-1) + 1
        payloads = _payloads()
        mode = payloads.mode()
        rows = []
        pending_refs = []
        for i, m in enumerate(surplus):
            seq = next_seq + i
            fields = {"content": m.get("content"),
                      "tool_calls": m.get("tool_calls"),
                      "reasoning": m.get("reasoning")}
            stored_fields = payloads.fields_for_storage(mode, fields)
            rows.append((
                conversation_id, seq, m.get("role"), stored_fields["content"],
                m.get("content_len"), m.get("truncated"), m.get("tool_name"),
                m.get("tool_call_id"), stored_fields["tool_calls"],
                stored_fields["reasoning"], m.get("ts"), m.get("active"),
                m.get("compacted"), m.get("msg_hash"), origin,
            ))
            pending_refs.append((seq, fields))
        con.executemany(
            "INSERT OR REPLACE INTO conv_messages "
            "(conversation_id, seq, role, content, content_len, truncated, tool_name, "
            " tool_call_id, tool_calls, reasoning, ts, active, compacted, msg_hash, origin) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        if mode != "legacy":
            for seq, fields in pending_refs:
                payloads.write_message_refs(con, conversation_id, seq, fields,
                                            mode=mode)
        con.commit()
        return len(rows)
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
        raise
    finally:
        if own:
            con.close()


#: Sorts the Conversations history table offers. ``COALESCE`` because a migrated
#: row may carry only ``started_at``/``ended_at`` (from the imported session) while a
#: live row carries ``first_seen``/``last_seen`` (from the activity window).
HISTORY_SORTS = (
    ("newest", "Newest activity first",
     "COALESCE(last_seen, ended_at, first_seen, started_at, '') DESC, conversation_id DESC"),
    ("oldest", "Oldest activity first",
     "COALESCE(last_seen, ended_at, first_seen, started_at, '') ASC, conversation_id DESC"),
    ("messages", "Most messages first", "message_count DESC, conversation_id DESC"),
    ("calls", "Most tool calls first", "tool_call_count DESC, conversation_id DESC"),
)


def list_conversations(params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """A page of the conversation history, newest activity first.

    Reads only LCP's own tables — this is the query behind the history table, and
    it must not depend on the schema the original corpus was migrated from.

    ``ensure_store()`` runs first on purpose: this is a READ, and the tables used to
    be created only by the first write. On a fresh install with no traffic yet, the
    dashboard's Conversations page therefore raised ``no such table: conversations``
    and rendered that string to the operator. A read path must not depend on a write
    having happened; the call is cheap and idempotent. Measured 2026-11-28.
    """
    from ..ui import tables

    params = params or {}
    ensure_store()
    profile_filter = str(params.get("profile") or "").strip()
    q = str(params.get("q") or "").strip()

    con = _connect()
    try:
        where = "WHERE 1=1"
        args: list[Any] = []
        if profile_filter:
            where += " AND profile = ?"
            args.append(profile_filter)
        if q:
            where += " AND (name LIKE ? OR conversation_id LIKE ? OR summary LIKE ?)"
            args += ["%%%s%%" % q] * 3
        total = con.execute("SELECT COUNT(*) FROM conversations " + where,
                            args).fetchone()[0]
        st = tables.state(params, HISTORY_SORTS, total)
        limit_sql, limit_args = tables.limit_clause(st)
        # Alembic 027's columns are resolved against the live table rather than assumed: a
        # database that has not migrated yet must still serve this page, so the projection
        # substitutes NULLs instead of naming a column that does not exist.
        has_provenance = {"agent_generated", "agent_identity"} <= _conversation_columns(con)
        provenance = (", agent_generated, agent_identity" if has_provenance
                      else ", NULL AS agent_generated, NULL AS agent_identity")
        rows = con.execute(
            "SELECT conversation_id, name, summary, profile, model, source, "
            "message_count, active_message_count, tool_call_count, first_seen, "
            "last_seen, started_at, ended_at, calls, tokens, cost, errors"
            + provenance
            + " FROM conversations " + where + " ORDER BY " + st["order_sql"] + limit_sql,
            args + limit_args).fetchall()
        conversations = [{
            "id": r["conversation_id"],
            "name": r["name"],
            "summary": r["summary"],
            "profile": r["profile"],
            "model": r["model"],
            "source": r["source"],
            # These three are NULL, not zero, on a rollup-only conversation — one
            # imported from the request log with no transcript stored (1,383 of
            # 5,051 here). `or 0` turned "we never counted" into "there were none",
            # so the table said 0 messages beside a summary describing 16 tool
            # calls. Unknown and zero are different facts; only the template may
            # collapse them, and it renders unknown as an em dash.
            "messages": r["message_count"],
            "active_messages": r["active_message_count"],
            "tool_calls": r["tool_call_count"],
            "started_at": r["first_seen"] or r["started_at"],
            "last_at": r["last_seen"] or r["ended_at"],
            "calls": r["calls"] or 0,
            "tokens": r["tokens"] or 0,
            "cost": round(r["cost"] or 0.0, 6),
            "errors": r["errors"] or 0,
            # Alembic 027. None = the caller never declared (unknown), which is NOT the
            # same as 0 = the caller declared itself not an agent. The template renders
            # unknown as "—" for the same reason it does for `measured` below.
            "agent_generated": r["agent_generated"],
            "agent_identity": r["agent_identity"],
            # A conversation whose requests were never stamped has calls/tokens/
            # cost all at 0 — imported rows from the original corpus. Those
            # zeros are "not measured", not "nothing spent": one of them has 5,874
            # messages. `measured` lets the view say "—" instead of "$0.0000".
            "measured": (r["calls"] or 0) > 0,
        } for r in rows]
    finally:
        con.close()

    return {
        "available": True,
        "conversations": conversations,
        "total": total,
        "filter": tables.filter_payload(st, total, profile=profile_filter, q=q,
                                        profiles=_conversation_profiles()),
    }


def _conversation_profiles() -> list[str]:
    con = _connect()
    try:
        return [r[0] for r in con.execute(
            "SELECT DISTINCT profile FROM conversations WHERE profile IS NOT NULL "
            "AND profile != '' ORDER BY profile")]
    finally:
        con.close()


def conversation_audit(conversation_id: str) -> dict[str, Any]:
    """What was actually done in a conversation — the audit view.

    Beyond the counts, this reports the tools that ran (a tool name and how often)
    and the turns that framed the work. Tool *output* is not summarised here: it is
    large, and the point of the audit view is the shape of the work, with the
    bodies available on demand.
    """
    con = _connect()
    try:
        rollup = con.execute(
            "SELECT * FROM conversations WHERE conversation_id=?",
            (conversation_id,)).fetchone()
        if rollup is None:
            return {"available": False, "id": conversation_id}

        tools = [{"tool": r[0] or "(unnamed)", "count": r[1]} for r in con.execute(
            "SELECT tool_name, COUNT(*) FROM conv_messages WHERE conversation_id=? "
            "AND role='tool' GROUP BY tool_name ORDER BY COUNT(*) DESC, tool_name",
            (conversation_id,))]

        users = con.execute(
            "SELECT COUNT(*) FROM conv_messages WHERE conversation_id=? AND role='user'",
            (conversation_id,)).fetchone()[0]
        assistants = con.execute(
            "SELECT COUNT(*) FROM conv_messages WHERE conversation_id=? AND role='assistant'",
            (conversation_id,)).fetchone()[0]
        first_ask = None
        cur = con.execute(
            "SELECT seq, role, content, content_len, truncated, tool_name, "
            "       tool_call_id, tool_calls, reasoning, ts, active, compacted, "
            "       origin, msg_hash "
            "FROM conv_messages WHERE conversation_id=? AND role='user' "
            "ORDER BY seq", (conversation_id,))
        while first_ask is None:
            batch = cur.fetchmany(200)
            if not batch:
                break
            for row in _decode_stored_rows(con, conversation_id, batch):
                if row.get("content") not in (None, ""):
                    first_ask = row
                    break

        keys = rollup.keys()
        result = {
            "available": True,
            "id": conversation_id,
            "name": rollup["name"] if "name" in keys else None,
            "summary": rollup["summary"] if "summary" in keys else None,
            "profile": rollup["profile"] if "profile" in keys else None,
            "model": rollup["model"] if "model" in keys else None,
            "source": rollup["source"] if "source" in keys else None,
            # Alembic 027, keyed the same guarded way as every other optional column: the
            # audit view is served by whatever database is running, which may predate the
            # migration. None means the caller never declared — not "a person".
            "agent_generated": (rollup["agent_generated"]
                                if "agent_generated" in keys else None),
            "agent_identity": (rollup["agent_identity"]
                               if "agent_identity" in keys else None),
            "messages": (rollup["message_count"]
                         if "message_count" in keys else None),
            "active_messages": (rollup["active_message_count"]
                                if "active_message_count" in keys else None),
            "started_at": (rollup["first_seen"] if "first_seen" in keys else None)
                          or (rollup["started_at"] if "started_at" in keys else None),
            "last_at": (rollup["last_seen"] if "last_seen" in keys else None)
                       or (rollup["ended_at"] if "ended_at" in keys else None),
            "tokens": rollup["tokens"] if "tokens" in keys else None,
            "cost": round((rollup["cost"] if "cost" in keys else 0) or 0.0, 6),
            "errors": rollup["errors"] if "errors" in keys else None,
            "user_turns": users,
            "assistant_turns": assistants,
            # The rollup's tool count is NULL when the conversation was never
            # recounted; summing an empty tool list would report 0 instead.
            "tool_calls": (rollup["tool_call_count"]
                           if "tool_call_count" in keys and rollup["tool_call_count"] is not None
                           else (sum(t["count"] for t in tools) if tools else None)),
            "tools": tools,
            "first_ask": (first_ask["content"] if first_ask else None),
        }
        return result
    finally:
        con.close()


def read_messages(conversation_id: str, limit: int = 2000,
                  include_inactive: bool = True, newest: bool = False,
                  after: Optional[int] = None,
                  before: Optional[int] = None) -> list[dict[str, Any]]:
    """The stored transcript of a conversation, oldest first.

    ``include_inactive=False`` hides compacted context — the rows the agent no
    longer sees. Default is to include them, because the audit view has to show
    what was actually done, not what survived compaction.

    ``newest=True`` returns the LAST ``limit`` messages in reading order rather
    than the first. A conversation here runs to 5874 messages and a transcript
    that only ever shows the opening is the least useful part of it: the live
    window — what the agent is doing now — sits at the end. The slice is taken
    from the tail and re-sorted so the reading order is still oldest first.

    ``after=<seq>`` is the live-tail query: only rows NEWER than ``seq``, still in
    reading order. The panel polls it while a conversation is open, so the poll
    cost is the new rows rather than the whole transcript on every tick.
    """
    con = _connect()
    try:
        sql = ("SELECT seq, role, content, content_len, truncated, tool_name, "
               "tool_call_id, tool_calls, reasoning, ts, active, compacted, origin, msg_hash "
               "FROM conv_messages WHERE conversation_id=?")
        params: list[Any] = [conversation_id]
        if not include_inactive:
            sql += " AND active=1"
        if after is not None:
            # Deliberately NOT combined with `newest`: "the N rows after seq" is
            # unambiguous, while "the newest N of the rows after seq" would drop
            # the middle of a burst. Oldest-first over the window is what the
            # panel appends.
            sql += " AND seq > ?"
            params.append(int(after))
            sql += " ORDER BY seq LIMIT ?"
            params.append(limit)
            return _decode_stored_rows(con, conversation_id,
                                       con.execute(sql, tuple(params)))
        if before is not None:
            # The window ENDING at `before` (exclusive), for paging backwards:
            # the panel shows the newest slice first, so "load earlier" asks for
            # the rows just before the oldest one it already has.
            sql += " AND seq < ? ORDER BY seq DESC LIMIT ?"
            rows = list(con.execute(
                sql, tuple(params) + (int(before), limit)))
            return _decode_stored_rows(con, conversation_id, reversed(rows))
        if newest:
            sql += " ORDER BY seq DESC LIMIT ?"
            rows = list(con.execute(
                sql, tuple(params) + (limit,)))
            return _decode_stored_rows(con, conversation_id, reversed(rows))
        sql += " ORDER BY seq LIMIT ?"
        return _decode_stored_rows(con, conversation_id,
                                   con.execute(sql, tuple(params) + (limit,)))
    finally:
        con.close()


def messages_view(conversation_id: str, limit: int = 2000,
                  include_inactive: bool = True, newest: bool = True,
                  after: Optional[int] = None,
                  before: Optional[int] = None) -> dict[str, Any]:
    """A conversation's transcript plus whether the limit cut it short.

    ``read_messages`` applies a hard LIMIT with no way for a caller to tell a
    complete transcript from a clipped one, which would let the page present a
    truncated conversation as the whole thing.

    Defaults to the NEWEST ``limit`` messages: the live window is at the end of
    the transcript, and the opening is the part already summarised by the audit.
    The window is contiguous because the tail of the transcript is ordered, so a
    clipped slice is a real window rather than a sample.

    ``after=<seq>`` switches to tail mode: the rows newer than ``seq``, oldest
    first, plus the highest ``seq`` seen so the caller can poll again. ``total``
    stays the whole conversation's count, because that is what the header shows.
    """
    if before is not None:
        # Page backwards: the window immediately BEFORE the caller's oldest row.
        # A transcript here reaches 5.7 MB, and the panel used to fetch all of it
        # to show the last screenful.
        rows = read_messages(conversation_id, limit=limit + 1,
                             include_inactive=include_inactive, before=before)
        truncated = len(rows) > limit
        kept = rows[1:] if truncated else rows
        return {"id": conversation_id, "messages": kept,
                "truncated": truncated, "total": message_count(conversation_id),
                "newest": False, "before": int(before),
                "first_seq": kept[0]["seq"] if kept else int(before)}
    if after is not None:
        rows = read_messages(conversation_id, limit=limit + 1,
                             include_inactive=include_inactive, after=after)
        truncated = len(rows) > limit
        kept = rows[:limit]
        return {"id": conversation_id, "messages": kept,
                "truncated": truncated, "total": message_count(conversation_id),
                "newest": False, "after": int(after),
                "last_seq": kept[-1]["seq"] if kept else int(after)}
    messages = read_messages(conversation_id, limit=limit + 1,
                             include_inactive=include_inactive, newest=newest)
    truncated = len(messages) > limit
    # newest=True over-fetches the oldest end of the window, so dropping the FIRST
    # row keeps the tail intact; oldest-first drops the last.
    kept = messages[1:] if (truncated and newest) else messages[:limit]
    return {"id": conversation_id, "messages": kept,
            "truncated": truncated, "total": message_count(conversation_id),
            "newest": newest}


def message_count(conversation_id: str) -> int:
    con = _connect()
    try:
        return con.execute(
            "SELECT COUNT(*) FROM conv_messages WHERE conversation_id=?",
            (conversation_id,),
        ).fetchone()[0]
    finally:
        con.close()


def recount_conversation(conversation_id: str,
                         con: Optional[sqlite3.Connection] = None) -> tuple[int, int]:
    """Derive a conversation's rollup from its stored messages. Idempotent.

    The counts are derived rather than incremented: an increment drifts the moment
    anything else writes a row (a re-run of the migration, a repair), whereas a
    COUNT over the indexed ``(conversation_id, seq)`` is exact and cheap.

    ``tool_call_count`` and the activity window are derived here too. They used to
    be written only by the migration, so every conversation recorded live had a
    NULL tool count and NULL ``first_seen``/``last_seen`` — which left the history
    table unsortable by activity and its date column blank for exactly the rows
    that were newest.
    """
    own = con is None
    if own:
        con = _connect()
    try:
        row = con.execute(
            "SELECT COUNT(*), "
            "SUM(CASE WHEN active=1 THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN role='tool' THEN 1 ELSE 0 END), "
            "MIN(ts), MAX(ts) "
            "FROM conv_messages WHERE conversation_id=?",
            (conversation_id,),
        ).fetchone()
        total = row[0] or 0
        active = row[1] or 0
        tools = row[2] or 0
        first_ts, last_ts = row[3], row[4]

        cols = {r[1] for r in con.execute("PRAGMA table_info(conversations)")}
        sets, args = [], []
        for column, value in (("message_count", total),
                              ("active_message_count", active),
                              ("tool_call_count", tools)):
            if column in cols:
                sets.append("%s=?" % column)
                args.append(value)
        # Only widen: an explicit session window from the migration stays in place
        # when it is broader than the messages that survived into the store.
        if first_ts and "first_seen" in cols:
            sets.append("first_seen=CASE WHEN first_seen IS NULL OR ? < first_seen "
                        "THEN ? ELSE first_seen END")
            args += [first_ts, first_ts]
        if last_ts and "last_seen" in cols:
            sets.append("last_seen=CASE WHEN last_seen IS NULL OR ? > last_seen "
                        "THEN ? ELSE last_seen END")
            args += [last_ts, last_ts]
        if sets:
            con.execute("UPDATE conversations SET %s WHERE conversation_id=?"
                        % ", ".join(sets), args + [conversation_id])
            con.commit()
        return total, active
    finally:
        if own:
            con.close()


def _extract_messages(body: dict[str, Any]) -> list[dict[str, Any]]:
    """The messages of a chat-completions request, normalised for storage.

    ``system`` turns are dropped: every request carries the same standing prompt,
    it is not part of the conversation, and keeping it would make each
    conversation's first row a copy of the agent's whole instruction set.
    """
    out: list[dict[str, Any]] = []
    for m in (body.get("messages") or []):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "system":
            continue
        content = m.get("content")
        if isinstance(content, list):
            # Multimodal content parts — keep the text parts, note the rest.
            parts = [p.get("text", "") for p in content
                     if isinstance(p, dict) and p.get("type") == "text"]
            extra = len(content) - len(parts)
            content = "".join(parts) + ("\n[%d non-text part(s)]" % extra if extra else "")
        out.append({
            "role": role,
            "content": content,
            "tool_name": m.get("name") or m.get("tool_name"),
            "tool_call_id": m.get("tool_call_id"),
            # Left RAW (a list) on purpose: ``_prepare`` is the single owner of
            # serialisation, and serialising here as well silently broke the
            # tool-name lookup, which then saw a string where it expected a list.
            "tool_calls": m.get("tool_calls") or None,
        })
    return out


_EPHEMERAL_SIDECHANNEL_MARKERS = (
    "Ephemeral side-channel turn; reuses current conversation context.",
    "<composer-prediction>",
    "Predict the user's next message in this conversation.",
)


def _is_ephemeral_side_channel(messages: Iterable[dict[str, Any]]) -> bool:
    """True for harness prompt-cache / prediction turns on the same session.

    OMP runs ephemeral turns (composer prediction, recap) through the same
    endpoint and session header, appending synthetic user messages as the tail
    of the request. Only inspect the tail: a normal conversation may quote the
    marker in an earlier tool result or assistant message, and that must not
    disable capture for every subsequent request.
    """
    tail = list(messages)[-2:]
    for m in tail:
        if m.get("role") != "user":
            continue
        content = m.get("content")
        if isinstance(content, list):
            text = "".join(
                p.get("text", "") for p in content
                if isinstance(p, dict) and p.get("type") == "text")
        else:
            text = content if isinstance(content, str) else ""
        head = text.lstrip()[:1000]
        if (head.startswith("<composer-prediction>")
                or head.startswith("<composer-recap>")
                or any(marker in head
                       for marker in _EPHEMERAL_SIDECHANNEL_MARKERS)):
            return True
    return False


def _dump(value: Any) -> str:
    import json
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def _prepared_for(messages: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Prepare raw request messages once, with tool names resolved."""
    message_list = list(messages)
    names = _tool_name_lookup(message_list)
    return [_prepare(m, names) for m in message_list]


def _clean_session_value(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    text = str(value).strip().strip('"').strip("'").strip()
    if not text or len(text) > 200 or any(ord(c) < 32 for c in text):
        return None
    return text


def _header_lookup(headers: Any, name: str) -> Optional[str]:
    """Case-insensitive header read for both HTTPMessage and test dicts."""
    if headers is None:
        return None
    try:
        value = headers.get(name)
        if value is not None:
            return value
    except Exception:  # noqa: BLE001
        pass
    try:
        lowered = name.lower()
        for key, value in headers.items():
            if str(key).lower() == lowered:
                return value
    except Exception:  # noqa: BLE001
        return None
    return None


def session_from_headers(headers: Any) -> Optional[str]:
    """Return the first non-empty session id carried by any known header."""
    for name in SESSION_HEADERS:
        value = _clean_session_value(_header_lookup(headers, name))
        if value:
            return value
    return None


def session_from_body(body: Any) -> Optional[str]:
    """Return a session id explicitly present in the JSON request body."""
    if not isinstance(body, dict):
        return None
    for key in _BODY_SESSION_KEYS:
        value = _clean_session_value(body.get(key))
        if value:
            return value
    for container in ("metadata", "extra_body"):
        meta = body.get(container)
        if isinstance(meta, dict):
            for key in _BODY_SESSION_KEYS:
                value = _clean_session_value(meta.get(key))
                if value:
                    return value
    return None


def _find_anchored_conversation(prepared: list[dict[str, Any]],
                                profile: Optional[str]) -> Optional[str]:
    """Find an existing conversation whose stored messages overlap this request.

    Used only when the client sends no session header. A headerless client's
    second request re-sends the earlier messages, so hashing those messages and
    looking them up in ``conv_anchors`` resolves the conversation. The first
    request has no anchor yet and opens a new conversation through
    :func:`identify_conversation`.
    """
    hashes = [m["msg_hash"] for m in prepared if m.get("msg_hash")]
    if not hashes:
        return None
    # Bound the IN list: SQLite's variable limit and long transcripts.
    unique = list(dict.fromkeys(hashes))[:500]
    marks = ",".join("?" * len(unique))
    con = _connect()
    try:
        con.execute(_ANCHOR_DDL)
        rows = con.execute(
            "SELECT a.conversation_id, COUNT(DISTINCT a.msg_hash) AS matches "
            "FROM conv_anchors a "
            "JOIN conversations c ON c.conversation_id = a.conversation_id "
            "WHERE a.msg_hash IN (%s) "
            "  AND a.profile IS ? "
            "GROUP BY a.conversation_id "
            "ORDER BY matches DESC" % marks, unique + [profile]).fetchall()
    except Exception:  # noqa: BLE001 — identity lookup must never fail a request
        return None
    finally:
        con.close()
    if not rows:
        return None
    best = rows[0][1]
    winners = [r[0] for r in rows if r[1] == best]
    # A tie between conversations is not continuation evidence: guessing would
    # merge two histories. The caller opens a fresh auto conversation instead.
    return winners[0] if len(winners) == 1 else None


def identify_conversation(prepared: list[dict[str, Any]],
                          profile: Optional[str] = None) -> Optional[str]:
    """Resolve a conversation id for a request without an explicit session id."""
    found = _find_anchored_conversation(prepared, profile)
    if found:
        return found
    hashes = [m["msg_hash"] for m in prepared if m.get("msg_hash")]
    if not hashes:
        return None
    # A deterministic seed keeps this reproducible for logs; the random suffix
    # keeps two new sessions with the same opening message in separate rows.
    seed = "%s|%s|%s" % (profile or "", hashes[0], uuid.uuid4().hex)
    return "auto-" + hashlib.sha1(seed.encode("utf-8", "replace")).hexdigest()[:16]


def record_anchors(conversation_id: str, prepared: list[dict[str, Any]],
                   profile: Optional[str] = None) -> None:
    """Remember message hashes so a later headerless request can find this thread."""
    if not conversation_id or not prepared:
        return
    rows = [
        (m["msg_hash"], conversation_id, profile)
        for m in prepared if m.get("msg_hash")
    ]
    if not rows:
        return
    # Bound the write: a long transcript is re-sent in full on every request.
    # Keeping the opening and the newest messages is enough to match the next
    # headerless continuation without rewriting thousands of anchors each turn.
    if len(rows) > 300:
        rows = rows[:100] + rows[-200:]
    con = _connect()
    try:
        con.execute(_ANCHOR_DDL)
        con.executemany(
            "INSERT OR IGNORE INTO conv_anchors (msg_hash, conversation_id, profile) "
            "VALUES (?, ?, ?)", rows)
        con.commit()
    except Exception:  # noqa: BLE001
        pass
    finally:
        con.close()


def resolve_conversation_id(headers: Any = None, body: Any = None,
                            profile: Optional[str] = None) -> Optional[str]:
    """Resolve a conversation id from headers, body, or stored message anchors.

    Never raises: this is bookkeeping beside a request that is already being
    served. Returns None only when the request has neither a session identifier
    nor any messages to identify it by.
    """
    try:
        explicit = session_from_headers(headers) or session_from_body(body)
        if explicit:
            return explicit
        messages = _extract_messages(body or {})
        return identify_conversation(_prepared_for(messages), profile)
    except Exception:  # noqa: BLE001
        return None


def capture_request(conversation_id: Optional[str], body: dict[str, Any],
                    reply: Optional[str] = None, *, ts: Optional[str] = None,
                    reply_tool_calls: Optional[list] = None,
                    profile: Optional[str] = None,
                    model: Optional[str] = None,
                    agent_generated: Optional[bool] = None,
                    agent_identity: Optional[str] = None) -> int:
    """Record a served request against its conversation. Fail-open by design.

    Appends the request's own messages (system excluded) and, when the reply is
    known, the assistant turn that answered it — so the live transcript is
    current rather than one request behind.

    ``reply_tool_calls`` is the assistant turn's tool calls recovered from the
    response (the client re-sends them in its NEXT request, but a turn that
    carries prose as well as calls would then be deduplicated against the reply
    row — the stored one wins, the tool_calls are lost, and every result of that
    call is orphaned with no caller to name it). Passing them here stores the
    caller once, on the turn that actually made it.

    Returns rows written; **0** when there is nothing to do, and it never raises:
    an unidentified or unstoreable request is a missing row, not a failed request.
    """
    try:
        # Default the timestamp rather than leaving it None: the handler does not
        # pass one, and a None here left every live conversation with no activity
        # window at all (the rollup window is widened from the message timestamps).
        if ts is None:
            ts = datetime.now(timezone.utc).isoformat()
        ensure_store()
        messages = _extract_messages(body)
        if reply or reply_tool_calls:
            turn: dict[str, Any] = {"role": "assistant", "content": reply or "", "ts": ts}
            if reply_tool_calls:
                turn["tool_calls"] = reply_tool_calls
            messages.append(turn)
        if not messages:
            return 0
        if _is_ephemeral_side_channel(messages):
            return 0
        for m in messages:
            m.setdefault("ts", ts)
        prepared = _prepared_for(messages)
        if not conversation_id:
            conversation_id = identify_conversation(prepared, profile)
        if not conversation_id:
            return 0
        written = append_messages(conversation_id, messages, origin="capture",
                                  prepared=prepared)
        record_anchors(conversation_id, prepared, profile)
        if written:
            upsert_conversation(conversation_id, profile=profile, model=model,
                                source="live", last_message_ts=ts,
                                agent_generated=agent_generated,
                                agent_identity=agent_identity)
            recount_conversation(conversation_id)
        return written
    except Exception:  # noqa: BLE001
        from .logging_config import get_logger
        get_logger("lcp.conv_store").warning(
            "capture_failed", conversation_id=conversation_id, exc_info=True
        )
        return 0


def upsert_conversation(cid: str, *, profile: Optional[str] = None,
                        model: Optional[str] = None, name: Optional[str] = None,
                        summary: Optional[str] = None,
                        source: Optional[str] = None,
                        started_at: Optional[str] = None,
                        ended_at: Optional[str] = None,
                        message_count: Optional[int] = None,
                        active_message_count: Optional[int] = None,
                        tool_call_count: Optional[int] = None,
                        input_tokens: Optional[int] = None,
                        output_tokens: Optional[int] = None,
                        last_message_ts: Optional[str] = None,
                        agent_generated: Optional[bool] = None,
                        agent_identity: Optional[str] = None,
                        con: Optional[sqlite3.Connection] = None) -> None:
    """Insert or update the conversation rollup, never overwriting a set value with NULL.

    ``conversations`` already exists (``work_conversations.ensure_schema``); the
    rollup columns this writes were added by alembic 024. Missing columns are
    tolerated so the store still works on a database that predates 024.
    """
    own = con is None
    if own:
        con = _connect()
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(conversations)")}
        wanted = [("profile", profile), ("model", model), ("name", name),
                  # CUR-329: the background titler is the first live writer of
                  # `summary` (the migration wrote the old corpus's). Same
                  # None-safety as `name`: absent here must not erase one.
                  ("summary", summary),
                  ("source", source), ("started_at", started_at),
                  ("ended_at", ended_at), ("message_count", message_count),
                  ("active_message_count", active_message_count),
                  ("tool_call_count", tool_call_count),
                  ("input_tokens", input_tokens), ("output_tokens", output_tokens),
                  # Alembic 027. `False` is a real value and must be written, so it is
                  # converted to 0 here rather than dropped by the None check below;
                  # `None` keeps its meaning of "the caller did not say", which must not
                  # overwrite a declaration an earlier request already made.
                  ("agent_generated",
                   None if agent_generated is None else (1 if agent_generated else 0)),
                  ("agent_identity", agent_identity or None)]
        present = [(c, v) for c, v in wanted if c in cols and v is not None]

        colnames = [c for c, _ in present]
        values = [v for _, v in present]

        if "conversation_id" not in cols:
            return
        con.execute(
            "INSERT INTO conversations (conversation_id%s) VALUES (?%s) "
            "ON CONFLICT(conversation_id) DO NOTHING"
            % ("".join(", " + c for c in colnames), ", ?" * len(colnames)),
            [cid] + values,
        )
        if colnames:
            # No COALESCE here: ``present`` already dropped every None, so a column
            # that arrived unset is simply absent from this SET list and its stored
            # value is left alone. Wrapping these in COALESCE(?, col) reads as if it
            # were the thing protecting stored values, when the protection is the
            # None filter above — verified by mutating that filter, not this line.
            con.execute(
                "UPDATE conversations SET %s WHERE conversation_id=?"
                % ", ".join("%s=?" % c for c in colnames),
                values + [cid],
            )

        # Widen the activity window from the newest message ts. `first_seen`/`last_seen`
        # are also maintained by sync_conversations() from `requests`; this only ever
        # widens them, so the two writers cannot fight over which is "later".
        if last_message_ts and "first_seen" in cols:
            con.execute(
                "UPDATE conversations SET "
                "first_seen=CASE WHEN first_seen IS NULL OR ? < first_seen THEN ? ELSE first_seen END "
                "WHERE conversation_id=?",
                [last_message_ts, last_message_ts, cid],
            )
        if last_message_ts and "last_seen" in cols:
            con.execute(
                "UPDATE conversations SET "
                "last_seen=CASE WHEN last_seen IS NULL OR ? > last_seen THEN ? ELSE last_seen END "
                "WHERE conversation_id=?",
                [last_message_ts, last_message_ts, cid],
            )
        con.commit()
    finally:
        if own:
            con.close()
