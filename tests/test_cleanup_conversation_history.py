"""Synthetic tests for historical replay cleanup."""

import importlib.util
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "cleanup_history", ROOT / "scripts" / "cleanup_conversation_history.py")
CLEANUP = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CLEANUP)


def _db():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("""CREATE TABLE conv_messages (
        id INTEGER PRIMARY KEY, conversation_id TEXT, seq INTEGER,
        role TEXT, content TEXT, content_len INTEGER, truncated INTEGER,
        tool_name TEXT, tool_call_id TEXT, tool_calls TEXT, reasoning TEXT,
        ts TEXT, active INTEGER, compacted INTEGER, msg_hash TEXT, origin TEXT)""")
    con.execute("""CREATE TABLE conv_payload_refs (
        conversation_id TEXT, seq INTEGER, field TEXT, digest TEXT,
        PRIMARY KEY (conversation_id, seq, field))""")
    con.execute("""CREATE TABLE conversations (
        conversation_id TEXT PRIMARY KEY, message_count INTEGER,
        active_message_count INTEGER, tool_call_count INTEGER,
        first_seen TEXT, last_seen TEXT)""")
    con.execute("""CREATE TABLE conv_payloads (
        digest TEXT PRIMARY KEY, codec TEXT, raw_bytes INTEGER,
        stored_bytes INTEGER, payload BLOB, created_at TEXT)""")
    con.execute("INSERT INTO conversations VALUES ('c',0,0,0,NULL,NULL)")
    return con


def _row(con, cid, seq, role, content=None, ts="t1", tool_call_id=None,
         tool_calls=None):
    if tool_calls is not None and not isinstance(tool_calls, str):
        tool_calls = json.dumps(tool_calls, separators=(",", ":"))
    con.execute(
        "INSERT INTO conv_messages (conversation_id,seq,role,content,content_len,"
        "truncated,tool_name,tool_call_id,tool_calls,reasoning,ts,active,"
        "compacted,msg_hash,origin) VALUES (?,?,?,?,?,0,NULL,?,?,NULL,?,1,0,?, 'capture')",
        (cid, seq, role, content, len(content or ""), tool_call_id, tool_calls,
         ts, f"h{seq}"))


def test_replayed_history_is_removed_but_genuine_repeats_survive():
    con = _db()
    call = [{"id": "call_a", "type": "function",
             "function": {"name": "tool", "arguments": "{}"}}]
    # initial normal turn
    _row(con, "c", 0, "user", "hello", "t1")
    _row(con, "c", 1, "assistant", "", "t1", tool_calls=call)
    _row(con, "c", 2, "tool", "result", "t1", tool_call_id="call_a")
    _row(con, "c", 3, "assistant", "done", "t1")
    # replayed full history with duplicate tool id and duplicate content
    _row(con, "c", 4, "user", "hello", "t2")
    _row(con, "c", 5, "assistant", "", "t2", tool_calls=call)
    _row(con, "c", 6, "tool", "result", "t2", tool_call_id="call_a")
    _row(con, "c", 7, "assistant", "done", "t2")
    # two normal turns that legitimately repeat the same words
    _row(con, "c", 8, "user", "ok", "t3")
    _row(con, "c", 9, "assistant", "waiting", "t3")
    _row(con, "c", 10, "user", "ok", "t4")
    _row(con, "c", 11, "assistant", "waiting", "t4")
    stats = CLEANUP.cleanup(con, preserve_since=None)
    assert stats["dropped"] == 4
    rows = con.execute(
        "SELECT seq, role, content, tool_call_id FROM conv_messages "
        "WHERE conversation_id='c' ORDER BY seq").fetchall()
    assert [tuple(r) for r in rows] == [
        (0, "user", "hello", None),
        (1, "assistant", "", None),
        (2, "tool", "result", "call_a"),
        (3, "assistant", "done", None),
        (4, "user", "ok", None),
        (5, "assistant", "waiting", None),
        (6, "user", "ok", None),
        (7, "assistant", "waiting", None),
    ]
    assert con.execute("SELECT message_count FROM conversations").fetchone()[0] == 8


def test_same_tool_call_id_with_different_content_is_preserved():
    con = _db()
    call = [{"id": "call_a", "type": "function",
             "function": {"name": "tool", "arguments": "{}"}}]
    _row(con, "c", 0, "user", "hello", "t1")
    _row(con, "c", 1, "assistant", "", "t1", tool_calls=call)
    _row(con, "c", 2, "tool", "result-a", "t1", tool_call_id="call_a")
    _row(con, "c", 3, "assistant", "done", "t1")
    # replay batch with an extra distinct message reusing the same tool id
    _row(con, "c", 4, "user", "hello", "t2")
    _row(con, "c", 5, "assistant", "", "t2", tool_calls=call)
    _row(con, "c", 6, "tool", "result-a", "t2", tool_call_id="call_a")
    _row(con, "c", 7, "assistant", "done", "t2")
    _row(con, "c", 8, "tool", "result-b", "t2", tool_call_id="call_a")
    stats = CLEANUP.cleanup(con, preserve_since=None)
    assert stats["dropped"] == 4
    contents = [r[0] for r in con.execute(
        "SELECT content FROM conv_messages WHERE role='tool' ORDER BY seq")]
    assert contents == ["result-a", "result-b"]


def test_post_cutoff_rows_are_copied_untouched():
    con = _db()
    call = [{"id": "call_a", "type": "function",
             "function": {"name": "tool", "arguments": "{}"}}]
    _row(con, "c", 0, "assistant", "", "t0", tool_calls=call)
    _row(con, "c", 1, "tool", "result", "t0", tool_call_id="call_a")
    _row(con, "c", 2, "tool", "result", "t2", tool_call_id="call_a")  # duplicate
    stats = CLEANUP.cleanup(con, preserve_since="t2")
    assert stats["dropped"] == 0
    assert con.execute("SELECT COUNT(*) FROM conv_messages").fetchone()[0] == 3
