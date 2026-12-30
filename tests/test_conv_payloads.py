"""Phase 3 conversation payload storage: content-addressed refs and rollback."""

from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest

from src.api import conv_payloads as cp

_MESSAGES_DDL = """
CREATE TABLE conv_messages (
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


def _connect(tmp_path):
    con = sqlite3.connect(str(tmp_path / "conv.db"), isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute(_MESSAGES_DDL)
    cp.ensure_payload_schema(con)
    return con


def _insert(con, cid, seq, *, content="body", tool_calls=None, reasoning=None):
    con.execute(
        "INSERT INTO conv_messages (conversation_id, seq, role, content, "
        "content_len, tool_calls, reasoning, msg_hash, origin) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (cid, seq, "user", content, len(content) if content is not None else None,
         tool_calls, reasoning, "h%d" % seq, "capture"),
    )


def _rows(con, cid):
    return [dict(r) for r in con.execute(
        "SELECT seq, role, content, tool_calls, reasoning FROM conv_messages "
        "WHERE conversation_id=? ORDER BY seq", (cid,))]


def test_dual_write_roundtrip_preserves_null_and_empty(tmp_path):
    con = _connect(tmp_path)
    _insert(con, "c1", 0, content="héllo\x00世界",
            tool_calls=None, reasoning="")
    fields = {"content": "héllo\x00世界", "tool_calls": None, "reasoning": ""}
    con.execute("BEGIN IMMEDIATE")
    cp.write_message_refs(con, "c1", 0, fields, mode="dual")
    con.commit()

    decoded = cp.decode_message_rows(con, "c1", _rows(con, "c1"))
    assert decoded[0]["content"] == "héllo\x00世界"
    assert decoded[0]["tool_calls"] is None
    assert decoded[0]["reasoning"] == ""

    refs = {r["field"]: r["digest"] for r in con.execute(
        "SELECT field, digest FROM conv_payload_refs WHERE conversation_id='c1' AND seq=0")}
    assert refs["tool_calls"] is None
    assert refs["reasoning"] == hashlib.sha256(b"").hexdigest()
    assert refs["content"] == hashlib.sha256("héllo\x00世界".encode()).hexdigest()
    payloads = con.execute("SELECT COUNT(*) FROM conv_payloads").fetchone()[0]
    assert payloads == 2  # content + empty string; SQL NULL has no payload
    con.close()


def test_compressed_mode_stores_no_inline_payload_fields(tmp_path):
    con = _connect(tmp_path)
    fields = {"content": "answer" * 100, "tool_calls": "[]", "reasoning": None}
    stored = cp.fields_for_storage("compressed", fields)
    assert stored == {"content": None, "tool_calls": None, "reasoning": None}
    assert cp.fields_for_storage("dual", fields) == fields
    assert cp.fields_for_storage("legacy", fields) == fields

    _insert(con, "c2", 0, content=None, tool_calls=None, reasoning=None)
    con.execute("BEGIN IMMEDIATE")
    cp.write_message_refs(con, "c2", 0, fields, mode="compressed")
    con.commit()

    decoded = cp.decode_message_rows(con, "c2", _rows(con, "c2"))
    assert decoded[0]["content"] == "answer" * 100
    assert decoded[0]["tool_calls"] == "[]"
    assert decoded[0]["reasoning"] is None
    con.close()


def test_legacy_mode_writes_no_payload_rows(tmp_path):
    con = _connect(tmp_path)
    fields = {"content": "legacy", "tool_calls": None, "reasoning": None}
    _insert(con, "c3", 0, content="legacy")
    con.execute("BEGIN IMMEDIATE")
    cp.write_message_refs(con, "c3", 0, fields, mode="legacy")
    con.commit()
    assert con.execute("SELECT COUNT(*) FROM conv_payloads").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM conv_payload_refs").fetchone()[0] == 0
    decoded = cp.decode_message_rows(con, "c3", _rows(con, "c3"))
    assert decoded[0]["content"] == "legacy"
    con.close()


def test_dual_write_rejects_mismatch_with_legacy_and_rolls_back(tmp_path):
    con = _connect(tmp_path)
    _insert(con, "c4", 0, content="legacy")
    con.execute("BEGIN IMMEDIATE")
    with pytest.raises(cp.PayloadCorruption):
        cp.write_message_refs(
            con, "c4", 0,
            {"content": "different", "tool_calls": None, "reasoning": None},
            mode="dual")
    con.rollback()
    assert con.execute("SELECT COUNT(*) FROM conv_payload_refs").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM conv_payloads").fetchone()[0] == 0
    con.close()


def _dual_row(con, cid, seq, content="body", tool_calls=None, reasoning=None):
    _insert(con, cid, seq, content=content, tool_calls=tool_calls,
            reasoning=reasoning)
    con.execute("BEGIN IMMEDIATE")
    cp.write_message_refs(
        con, cid, seq,
        {"content": content, "tool_calls": tool_calls, "reasoning": reasoning},
        mode="dual")
    con.commit()


def _compressed_row(con, cid, seq, content="body", tool_calls=None, reasoning=None):
    _insert(con, cid, seq, content=None, tool_calls=None, reasoning=None)
    con.execute("BEGIN IMMEDIATE")
    cp.write_message_refs(
        con, cid, seq,
        {"content": content, "tool_calls": tool_calls, "reasoning": reasoning},
        mode="compressed")
    con.commit()


@pytest.mark.parametrize("mutation", [
    "UPDATE conv_payloads SET payload = substr(payload, 1, length(payload) - 1)",
    "UPDATE conv_payloads SET payload = X'00', stored_bytes = 1",
    "UPDATE conv_payloads SET codec = 'gzip'",
    "UPDATE conv_payloads SET raw_bytes = raw_bytes + 1",
])
def test_corrupt_payload_fails_strict_on_read_and_verify(tmp_path, mutation):
    con = _connect(tmp_path)
    _dual_row(con, "c", 0, content="payload data")
    con.execute(mutation)
    with pytest.raises(cp.PayloadCorruption):
        cp.decode_message_rows(con, "c", _rows(con, "c"))
    with pytest.raises(cp.PayloadCorruption):
        cp.verify_payloads(con)
    con.close()


def test_missing_payload_fails_strict(tmp_path):
    con = _connect(tmp_path)
    _dual_row(con, "c", 0, content="present")
    con.execute("PRAGMA foreign_keys=OFF")
    con.execute("DELETE FROM conv_payloads")
    with pytest.raises(cp.PayloadCorruption):
        cp.decode_message_rows(con, "c", _rows(con, "c"))
    with pytest.raises(cp.PayloadCorruption):
        cp.verify_payloads(con)
    con.close()


def test_partial_refs_fail_strict(tmp_path):
    con = _connect(tmp_path)
    _dual_row(con, "c", 0, content="body", reasoning="why")
    con.execute("DELETE FROM conv_payload_refs WHERE field='reasoning'")
    with pytest.raises(cp.PayloadCorruption):
        cp.decode_message_rows(con, "c", _rows(con, "c"))
    for func in (cp.verify_payloads, cp.backfill_payloads,
                 cp.reclaim_inline, cp.hydrate_inline):
        with pytest.raises(cp.PayloadCorruption):
            func(con)
    con.close()


def test_backfill_is_bounded_resumable_and_keeps_inline(tmp_path):
    con = _connect(tmp_path)
    originals = [
        ("alpha", None, ""),
        ("", "[]", None),
        ("β" * 1000, None, "reason"),
        (None, "", ""),
        ("same", None, None),
    ]
    for i, (content, tc, reasoning) in enumerate(originals):
        _insert(con, "c", i, content=content, tool_calls=tc, reasoning=reasoning)

    first = cp.backfill_payloads(con, batch_size=2, max_batches=1, after_id=0)
    assert (first["scanned"], first["migrated"], first["done"]) == (2, 2, False)
    assert con.execute("SELECT COUNT(*) FROM conv_payload_refs").fetchone()[0] == 6
    # Rows 3..5 remain unmigrated and still decode from legacy.
    decoded = cp.decode_message_rows(con, "c", _rows(con, "c"))
    assert [(r["content"], r["tool_calls"], r["reasoning"]) for r in decoded] == originals
    assert all(r["content"] == originals[r["seq"]][0]
               for r in _rows(con, "c"))

    cursor = first["next_after"]
    all_migrated = first["migrated"]
    done = first["done"]
    while not done:
        res = cp.backfill_payloads(con, batch_size=2, max_batches=1,
                                   after_id=cursor)
        cursor = res["next_after"]
        all_migrated += res["migrated"]
        done = res["done"]
    assert all_migrated == 5
    assert con.execute("SELECT COUNT(*) FROM conv_payload_refs").fetchone()[0] == 15
    again = cp.backfill_payloads(con, batch_size=10, max_batches=1, after_id=0)
    assert again["migrated"] == 0 and again["done"] is True
    assert con.execute("SELECT COUNT(*) FROM conv_payload_refs").fetchone()[0] == 15

    report = cp.verify_payloads(con)
    assert report["ok"] is True
    assert report["migrated_rows"] == 5 and report["unmigrated_rows"] == 0
    decoded = cp.decode_message_rows(con, "c", _rows(con, "c"))
    assert [(r["content"], r["tool_calls"], r["reasoning"]) for r in decoded] == originals
    con.close()


def test_reclaim_clears_inline_only_after_verification_and_keeps_evidence(tmp_path):
    con = _connect(tmp_path)
    _dual_row(con, "c", 0, content="", tool_calls=None, reasoning="think")
    _insert(con, "c", 1, content="legacy fallback", tool_calls="[]", reasoning=None)
    _compressed_row(con, "c", 2, content="already", tool_calls=None, reasoning="")
    before_payloads = con.execute("SELECT COUNT(*) FROM conv_payloads").fetchone()[0]
    before_refs = con.execute("SELECT COUNT(*) FROM conv_payload_refs").fetchone()[0]

    res = cp.reclaim_inline(con, batch_size=10, max_batches=1, after_id=0)
    assert res["reclaimed"] == 1 and res["done"] is True
    inline = {r["seq"]: (r["content"], r["tool_calls"], r["reasoning"])
              for r in _rows(con, "c")}
    assert inline[0] == (None, None, None)
    assert inline[1] == ("legacy fallback", "[]", None)
    assert inline[2] == (None, None, None)
    assert con.execute("SELECT COUNT(*) FROM conv_payloads").fetchone()[0] == before_payloads
    assert con.execute("SELECT COUNT(*) FROM conv_payload_refs").fetchone()[0] == before_refs

    decoded = cp.decode_message_rows(con, "c", _rows(con, "c"))
    assert [(r["content"], r["tool_calls"], r["reasoning"]) for r in decoded] == [
        ("", None, "think"), ("legacy fallback", "[]", None), ("already", None, "")]
    report = cp.verify_payloads(con)
    assert report["ok"] is True
    assert report["unmigrated_rows"] == 1
    assert report["compressed_only_rows"] >= 1
    again = cp.reclaim_inline(con, batch_size=10, max_batches=1, after_id=0)
    assert again["reclaimed"] == 0
    con.close()


def test_reclaim_corruption_rolls_back_whole_batch(tmp_path):
    con = _connect(tmp_path)
    _dual_row(con, "c", 0, content="first")
    _dual_row(con, "c", 1, content="second")
    digest = con.execute(
        "SELECT digest FROM conv_payload_refs WHERE conversation_id='c' "
        "AND seq=1 AND field='content'").fetchone()[0]
    con.execute("UPDATE conv_payloads SET payload=X'00', stored_bytes=1 "
                "WHERE digest=?", (digest,))
    with pytest.raises(cp.PayloadCorruption):
        cp.reclaim_inline(con, batch_size=10, max_batches=1, after_id=0)
    assert _rows(con, "c")[0]["content"] == "first"
    assert _rows(con, "c")[1]["content"] == "second"
    con.close()


def test_hydrate_restores_inline_exactly_and_is_idempotent(tmp_path):
    con = _connect(tmp_path)
    cases = [("", None, "why"), ("value", "[]", None)]
    for i, (content, tc, reasoning) in enumerate(cases):
        _compressed_row(con, "c", i, content=content, tool_calls=tc, reasoning=reasoning)
    before_payloads = con.execute("SELECT COUNT(*) FROM conv_payloads").fetchone()[0]
    before_refs = con.execute("SELECT COUNT(*) FROM conv_payload_refs").fetchone()[0]

    first = cp.hydrate_inline(con, batch_size=1, max_batches=1, after_id=0)
    assert first["hydrated"] == 1 and first["done"] is False
    assert (_rows(con, "c")[0]["content"], _rows(con, "c")[0]["tool_calls"],
            _rows(con, "c")[0]["reasoning"]) == cases[0]
    second = cp.hydrate_inline(con, batch_size=10, max_batches=1,
                               after_id=first["next_after"])
    assert second["hydrated"] == 1 and second["done"] is True
    inline = {r["seq"]: (r["content"], r["tool_calls"], r["reasoning"])
              for r in _rows(con, "c")}
    assert inline == {0: cases[0], 1: cases[1]}
    assert con.execute("SELECT COUNT(*) FROM conv_payloads").fetchone()[0] == before_payloads
    assert con.execute("SELECT COUNT(*) FROM conv_payload_refs").fetchone()[0] == before_refs
    last = cp.hydrate_inline(con, batch_size=10, max_batches=1, after_id=0)
    assert last["hydrated"] == 0 and last["done"] is True
    assert cp.verify_payloads(con)["ok"] is True
    con.close()


def test_hydrate_conflict_and_corruption_roll_back_batch(tmp_path):
    con = _connect(tmp_path)
    _compressed_row(con, "c", 0, content="ok")
    _compressed_row(con, "c", 1, content="second")
    # Conflict: inline non-null disagrees with the ref.
    con.execute("UPDATE conv_messages SET content='conflict' "
                "WHERE conversation_id='c' AND seq=1")
    with pytest.raises(cp.PayloadCorruption):
        cp.hydrate_inline(con, batch_size=10, max_batches=1, after_id=0)
    assert _rows(con, "c")[0]["content"] is None
    assert _rows(con, "c")[1]["content"] == "conflict"
    con.close()

    other = tmp_path / "other"
    other.mkdir()
    con = _connect(other)
    _compressed_row(con, "c", 0, content="ok")
    _compressed_row(con, "c", 1, content="second")
    digest = con.execute(
        "SELECT digest FROM conv_payload_refs WHERE conversation_id='c' "
        "AND seq=1 AND field='content'").fetchone()[0]
    con.execute("UPDATE conv_payloads SET payload=X'00', stored_bytes=1 "
                "WHERE digest=?", (digest,))
    with pytest.raises(cp.PayloadCorruption):
        cp.hydrate_inline(con, batch_size=10, max_batches=1, after_id=0)
    assert _rows(con, "c")[0]["content"] is None
    assert _rows(con, "c")[1]["content"] is None
    con.close()


def test_mode_env_and_invalid_mode(monkeypatch):
    monkeypatch.delenv("LCP_CONVERSATION_STORAGE", raising=False)
    assert cp.mode() == "legacy"
    for name in ("legacy", "dual", "compressed"):
        monkeypatch.setenv("LCP_CONVERSATION_STORAGE", name)
        assert cp.mode() == name
    monkeypatch.setenv("LCP_CONVERSATION_STORAGE", "bogus")
    with pytest.raises(cp.PayloadError):
        cp.mode()


def test_cli_backfill_verify_reclaim_hydrate(tmp_path, capsys):
    db = tmp_path / "cli.db"
    con = sqlite3.connect(str(db))
    con.execute(_MESSAGES_DDL)
    con.execute(
        "INSERT INTO conv_messages (conversation_id, seq, role, content, "
        "content_len, tool_calls, reasoning, msg_hash, origin) "
        "VALUES ('c', 0, 'user', 'hello', 5, NULL, '', 'h', 'capture')")
    con.commit()
    con.close()

    rc = cp.main(["--db", str(db), "--json", "backfill",
                  "--batch-size", "10", "--max-batches", "0"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["command"] == "backfill" and out["migrated"] == 1

    rc = cp.main(["--db", str(db), "--json", "verify"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    rc = cp.main(["--db", str(db), "--json", "reclaim",
                  "--batch-size", "10", "--max-batches", "0"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["reclaimed"] == 1

    rc = cp.main(["--db", str(db), "--json", "hydrate",
                  "--batch-size", "10", "--max-batches", "0"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["hydrated"] == 1

    con = sqlite3.connect(str(db))
    assert con.execute("SELECT content, reasoning FROM conv_messages WHERE seq=0").fetchone() == ("hello", "")
    digest = con.execute("SELECT digest FROM conv_payload_refs WHERE field='content'").fetchone()[0]
    con.execute("UPDATE conv_payloads SET payload=X'00', stored_bytes=1 WHERE digest=?", (digest,))
    con.commit()
    con.close()

    rc = cp.main(["--db", str(db), "--json", "verify"])
    assert rc == 1
    assert "PayloadCorruption" in capsys.readouterr().err
