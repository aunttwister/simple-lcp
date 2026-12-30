import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "recover_conversations.py"

_MESSAGE_COLS = """
id INTEGER PRIMARY KEY,
conversation_id TEXT NOT NULL,
seq INTEGER NOT NULL,
role TEXT,
content TEXT,
content_len INTEGER,
truncated INTEGER,
tool_name TEXT,
tool_call_id TEXT,
tool_calls TEXT,
reasoning TEXT,
ts TEXT,
active INTEGER,
compacted INTEGER,
msg_hash TEXT,
origin TEXT,
UNIQUE(conversation_id, seq)
"""

_CONV_COLS = """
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
generated_at TEXT,
source TEXT,
message_count INTEGER,
active_message_count INTEGER,
tool_call_count INTEGER
"""


def _make_db(path: Path, messages, conversations):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE conv_messages (" + _MESSAGE_COLS + ")")
    con.execute("CREATE TABLE conversations (" + _CONV_COLS + ")")
    con.execute("CREATE TABLE requests (id INTEGER PRIMARY KEY, x TEXT)")
    con.executemany(
        "INSERT INTO conv_messages (id, conversation_id, seq, role, content, "
        "content_len, truncated, tool_name, tool_call_id, tool_calls, reasoning, "
        "ts, active, compacted, msg_hash, origin) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        messages,
    )
    con.executemany(
        "INSERT INTO conversations (conversation_id, first_seen, last_seen, "
        "profile, message_count, active_message_count, tool_call_count) "
        "VALUES (?,?,?,?,?,?,?)",
        conversations,
    )
    con.commit()
    con.close()


def _msg(mid, cid, seq, role, content, *, mh=None, ts=None, active=1,
         tool_name=None, tool_call_id=None, tool_calls=None, reasoning=None,
         content_len=None, truncated=0):
    return (mid, cid, seq, role, content,
            len(content or "") if content_len is None else content_len,
            truncated, tool_name, tool_call_id, tool_calls, reasoning,
            ts or f"2026-12-30T00:00:{seq:02d}", active, 0,
            mh or hashlib.sha1((content or "").encode()).hexdigest(), "capture")


def _run(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        text=True, capture_output=True,
    )


def test_recovery_restores_occurrences_and_appends_post_cutover(tmp_path):
    restored = tmp_path / "restored.db"
    current = tmp_path / "current.db"
    out = tmp_path / "candidate.db"
    # Restored history has duplicate occurrences of the same message (legit replay).
    _make_db(restored, [
        _msg(1, "c1", 0, "user", "u1"),
        _msg(2, "c1", 1, "assistant", "a1"),
        _msg(3, "c1", 2, "user", "u1"),
        _msg(4, "c1", 3, "assistant", "a1"),
    ], [("c1", "2026-12-30T00:00:00", "2026-12-30T00:00:03", "l2", 4, 4, 0)])
    # Current compact baseline is deduped; one post-cutover row id > boundary.
    _make_db(current, [
        _msg(1, "c1", 0, "user", "u1"),
        _msg(2, "c1", 1, "assistant", "a1"),
        _msg(5, "c1", 2, "user", "u2"),
    ], [("c1", "2026-12-30T00:00:00", "2026-12-30T00:00:04", "l2", 2, 2, 0)])
    before_hashes = {p: hashlib.sha256(p.read_bytes()).hexdigest()
                     for p in (restored, current)}
    r = _run("--restored", str(restored), "--current", str(current),
             "--output", str(out), "--boundary-id", "2",
             "--report", str(tmp_path / "report.json"))
    assert r.returncode == 0, r.stdout + r.stderr
    report = json.loads(r.stdout)
    assert report["status"] == "ok"
    assert report["restored_rows"] == 4
    assert report["post_rows"] == 1
    assert report["candidate_rows"] == 5
    con = sqlite3.connect(out)
    rows = con.execute(
        "SELECT seq, role, content FROM conv_messages WHERE conversation_id='c1' "
        "ORDER BY seq").fetchall()
    assert rows == [
        (0, "user", "u1"), (1, "assistant", "a1"),
        (2, "user", "u1"), (3, "assistant", "a1"),
        (4, "user", "u2"),
    ]
    assert con.execute(
        "SELECT message_count, active_message_count FROM conversations "
        "WHERE conversation_id='c1'").fetchone() == (5, 5)
    con.close()
    assert {p: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (restored, current)} == before_hashes


def test_missing_baseline_key_withholds_output(tmp_path):
    restored = tmp_path / "restored.db"
    current = tmp_path / "current.db"
    out = tmp_path / "candidate.db"
    _make_db(restored, [_msg(1, "c1", 0, "user", "u1")],
             [("c1", "2026-12-30T00:00:00", "2026-12-30T00:00:00", "l2", 1, 1, 0)])
    _make_db(current, [
        _msg(1, "c1", 0, "user", "u1", mh="missing-hash"),
        _msg(2, "c1", 1, "user", "post"),
    ], [("c1", "2026-12-30T00:00:00", "2026-12-30T00:00:01", "l2", 1, 1, 0)])
    r = _run("--restored", str(restored), "--current", str(current),
             "--output", str(out), "--boundary-id", "1")
    assert r.returncode == 2
    assert not out.exists()
    assert json.loads(r.stdout)["status"] == "error"


def test_existing_output_requires_overwrite(tmp_path):
    restored = tmp_path / "restored.db"
    current = tmp_path / "current.db"
    out = tmp_path / "candidate.db"
    _make_db(restored, [_msg(1, "c1", 0, "user", "u1")],
             [("c1", None, None, "l2", 1, 1, 0)])
    _make_db(current, [_msg(1, "c1", 0, "user", "u1")],
             [("c1", None, None, "l2", 1, 1, 0)])
    out.write_text("old")
    r = _run("--restored", str(restored), "--current", str(current),
             "--output", str(out), "--boundary-id", "1")
    assert r.returncode == 1
    assert out.read_text() == "old"
