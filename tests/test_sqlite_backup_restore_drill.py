"""Edge tests for the offline isolated SQLite backup/restore drill."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from src.api import conv_payloads as cp

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "sqlite_backup_restore_drill.py"
_SPEC = importlib.util.spec_from_file_location(
    "sqlite_backup_restore_drill", SCRIPT)
DRILL = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(DRILL)

_CONV_DDL = """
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

_CONVERSATIONS_DDL = """
CREATE TABLE conversations (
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
)
"""

_REQUESTS_DDL = """
CREATE TABLE requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    profile TEXT NOT NULL,
    model TEXT NOT NULL,
    provider TEXT NOT NULL,
    prompt_tokens INTEGER DEFAULT 0,
    completion_tokens INTEGER DEFAULT 0,
    cache_hit_tokens INTEGER DEFAULT 0,
    cache_miss_tokens INTEGER DEFAULT 0,
    cost REAL DEFAULT 0.0,
    latency_ms INTEGER DEFAULT 0,
    success INTEGER DEFAULT 1,
    error_type TEXT,
    error_detail TEXT,
    tools_blocked TEXT
)
"""

TOOL_CALLS = json.dumps([{
    "id": "call_a", "type": "function",
    "function": {"name": "read_file",
                 "arguments": json.dumps({"path": "SECRET-args"})},
}], separators=(",", ":"))

SENTINELS = (
    "SECRET-u1", "SECRET-result", "SECRET-error-detail", "SECRET-reasoning",
    "SECRET-name", "SECRET-summary", "SECRET-args", "SECRET-legacy",
    "héllo\x00世界",
)


def _run(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        text=True, capture_output=True,
    )


def _schema(con):
    con.executescript(_CONV_DDL)
    con.executescript(_CONVERSATIONS_DDL)
    con.executescript(_REQUESTS_DDL)


def _add_message(con, cid, seq, role, content, *, tool_calls=None,
                 reasoning=None, tool_name=None, tool_call_id=None,
                 legacy=False, payloads=True):
    fields = {"content": content, "tool_calls": tool_calls,
              "reasoning": reasoning}
    if payloads and not legacy:
        inline = cp.fields_for_storage("compressed", fields)
    else:
        inline = fields
    con.execute(
        "INSERT INTO conv_messages (conversation_id, seq, role, content, "
        "content_len, truncated, tool_name, tool_call_id, tool_calls, "
        "reasoning, ts, active, compacted, msg_hash, origin) "
        "VALUES (?,?,?,?,?,0,?,?,?,?,?,1,0,?, 'capture')",
        (cid, seq, role, inline["content"],
         len(content) if content is not None else None,
         tool_name, tool_call_id, inline["tool_calls"],
         inline["reasoning"], "2026-12-31T00:00:00+00:00",
         "h-%s-%s" % (cid, seq)))
    if payloads and not legacy:
        cp.write_message_refs(con, cid, seq, fields, mode="compressed")


def _add_ledger_row(con, cost, success, error_detail=None):
    con.execute(
        "INSERT INTO requests (timestamp, profile, model, provider, "
        "prompt_tokens, completion_tokens, cost, latency_ms, success, "
        "error_detail) VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("2026-12-31T00:00:00+00:00", "l2", "m1", "prov",
         100, 20, cost, 12, success, error_detail))


def _seed_db(tmp_path, *, payloads=True):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    path = src_dir / "costs.db"
    con = sqlite3.connect(str(path))
    _schema(con)
    if payloads:
        cp.ensure_payload_schema(con)
    con.execute(
        "INSERT INTO conversations (conversation_id, name, summary, profile, "
        "source, message_count, active_message_count, tool_call_count) "
        "VALUES ('c1','SECRET-name c1','SECRET-summary c1','l2','capture',4,4,1)")
    con.execute(
        "INSERT INTO conversations (conversation_id, name, summary, profile, "
        "source, message_count, active_message_count, tool_call_count) "
        "VALUES ('c2','SECRET-name c2','SECRET-summary c2','l2','capture',2,2,0)")
    _add_message(con, "c1", 0, "user", "SECRET-u1 ask",
                 reasoning="SECRET-reasoning", payloads=payloads)
    _add_message(con, "c1", 1, "assistant", "", tool_calls=TOOL_CALLS,
                 reasoning="", payloads=payloads)
    _add_message(con, "c1", 2, "tool", "SECRET-result body",
                 tool_name="read_file", tool_call_id="call_a",
                 payloads=payloads)
    _add_message(con, "c1", 3, "user", "SECRET-u1 ask", payloads=payloads)
    _add_message(con, "c2", 0, "user", "héllo\x00世界", payloads=payloads)
    _add_message(con, "c2", 1, "assistant", "SECRET-legacy inline",
                 legacy=True, payloads=payloads)
    _add_ledger_row(con, 0.25, 1)
    _add_ledger_row(con, 1.5, 0, error_detail="SECRET-error-detail boom")
    _add_ledger_row(con, 0.0, 1)
    con.commit()
    con.close()
    return path


def _build_legacy(tmp_path, messages):
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    path = src_dir / "costs.db"
    con = sqlite3.connect(str(path))
    _schema(con)
    con.execute(
        "INSERT INTO conversations (conversation_id, name, profile, source) "
        "VALUES ('c1','name','l2','capture')")
    for seq, content in enumerate(messages):
        _add_message(con, "c1", seq, "user", content, payloads=False)
    _add_ledger_row(con, 0.5, 1)
    con.commit()
    con.close()
    return path


def _snapshot_pair(tmp_path, db):
    snap = tmp_path / "snap.db"
    DRILL.take_snapshot(str(db), str(snap))
    restored = tmp_path / "restored.db"
    shutil.copyfile(snap, restored)
    return snap, restored


def _tamper(path, sql, params=()):
    con = sqlite3.connect(str(path))
    con.execute(sql, params)
    con.commit()
    con.close()


def test_cli_roundtrip_is_repeatable_and_leaves_source_untouched(tmp_path):
    db = _seed_db(tmp_path)
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    entries_before = sorted(p.name for p in db.parent.iterdir())
    work = tmp_path / "work"

    first = _run("--db", str(db), "--work-dir", str(work))
    assert first.returncode == 0, first.stdout + first.stderr
    report = json.loads(first.stdout)
    assert report["status"] == "ok"
    checks = report["checks"]
    assert checks["integrity"] == {"ok": True, "errors": 0}
    assert checks["foreign_keys"] == {"ok": True, "violations": 0}
    assert checks["payloads"]["ok"] is True
    assert checks["payloads"]["schema"] == "present"
    assert checks["payloads"]["payloads"] > 0
    assert checks["payloads"]["refs"] > 0
    assert checks["payloads"]["unmigrated_rows"] == 1
    assert checks["ledger"]["ok"] is True
    assert checks["ledger"]["rows"] == 3
    assert checks["ledger"]["total_cost"] == pytest.approx(1.75)
    assert checks["transcript"]["ok"] is True
    assert checks["transcript"]["conversations"] == 2
    assert checks["transcript"]["rows"] == 6
    assert len(checks["transcript"]["digest"]) == 64
    assert report["backup"]["raw_bytes"] > 0
    assert report["backup"]["stored_bytes"] > 0
    assert len(report["backup"]["raw_sha256"]) == 64
    assert len(report["backup"]["archive_sha256"]) == 64

    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    assert sorted(p.name for p in db.parent.iterdir()) == entries_before
    assert list(work.iterdir()) == []

    second = _run("--db", str(db), "--work-dir", str(work))
    assert second.returncode == 0, second.stdout + second.stderr
    assert json.loads(second.stdout)["checks"] == checks
    assert list(work.iterdir()) == []


def test_report_never_contains_transcript_content(tmp_path):
    db = _seed_db(tmp_path)
    result = _run("--db", str(db), "--work-dir", str(tmp_path / "work"))
    assert result.returncode == 0, result.stdout + result.stderr
    output = result.stdout + result.stderr
    for sentinel in SENTINELS:
        assert sentinel not in output
    report = json.loads(result.stdout)
    assert set(report) == {"status", "checks", "backup", "elapsed_s"}


def test_keep_workdir_preserves_artifacts(tmp_path):
    db = _seed_db(tmp_path)
    result = _run("--db", str(db), "--work-dir", str(tmp_path / "work"),
                  "--keep-workdir")
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    workdir = Path(report["work_dir"])
    try:
        assert (workdir / "archive" / "backup.db.zst").is_file()
        assert (workdir / "archive" / "backup.manifest.json").is_file()
        assert (workdir / "restore" / "restored.db").is_file()
    finally:
        shutil.rmtree(workdir)


def test_archive_tampering_truncation_and_manifest_mismatch(tmp_path):
    db = _seed_db(tmp_path)
    snap = tmp_path / "snap.db"
    DRILL.take_snapshot(str(db), str(snap))
    archive = tmp_path / "backup.db.zst"
    manifest = tmp_path / "backup.manifest.json"
    meta = DRILL.compress_snapshot(str(snap), str(archive), str(manifest))
    original_archive = archive.read_bytes()
    original_manifest = manifest.read_text()

    restored = tmp_path / "restored.db"
    result = DRILL.restore_archive(str(archive), str(manifest), str(restored))
    assert result["raw_bytes"] == meta["raw_bytes"]
    assert result["raw_sha256"] == meta["raw_sha256"]
    restored.unlink()

    # Bit-flipped archive.
    bad = bytearray(original_archive)
    bad[len(bad) // 2] ^= 0xFF
    archive.write_bytes(bytes(bad))
    dest = tmp_path / "bad.db"
    with pytest.raises(DRILL.DrillMismatch):
        DRILL.restore_archive(str(archive), str(manifest), str(dest))
    assert not dest.exists()

    # Truncated archive.
    archive.write_bytes(original_archive[: len(original_archive) // 2])
    dest = tmp_path / "truncated.db"
    with pytest.raises(DRILL.DrillMismatch):
        DRILL.restore_archive(str(archive), str(manifest), str(dest))
    assert not dest.exists()
    archive.write_bytes(original_archive)

    # Manifest raw checksum mismatch.
    tampered = json.loads(original_manifest)
    tampered["raw_sha256"] = "0" * 64
    manifest.write_text(json.dumps(tampered))
    dest = tmp_path / "checksum.db"
    with pytest.raises(DRILL.DrillMismatch):
        DRILL.restore_archive(str(archive), str(manifest), str(dest))
    assert not dest.exists()

    # Manifest archive checksum mismatch.
    tampered = json.loads(original_manifest)
    tampered["archive_sha256"] = "f" * 64
    manifest.write_text(json.dumps(tampered))
    dest = tmp_path / "archive_checksum.db"
    with pytest.raises(DRILL.DrillMismatch):
        DRILL.restore_archive(str(archive), str(manifest), str(dest))
    assert not dest.exists()

    # Malformed manifest.
    manifest.write_text("{not json")
    dest = tmp_path / "malformed.db"
    with pytest.raises(DRILL.DrillMismatch):
        DRILL.restore_archive(str(archive), str(manifest), str(dest))
    assert not dest.exists()


def test_corrupt_payload_in_restored_copy_is_detected(tmp_path):
    db = _seed_db(tmp_path)
    snap, restored = _snapshot_pair(tmp_path, db)
    con = sqlite3.connect(str(restored))
    digest, blob = con.execute(
        "SELECT digest, payload FROM conv_payloads LIMIT 1").fetchone()
    corrupt = bytes([bytes(blob)[0] ^ 0xFF]) + bytes(blob)[1:]
    con.execute("UPDATE conv_payloads SET payload=? WHERE digest=?",
                (corrupt, digest))
    con.commit()
    con.close()
    with pytest.raises(DRILL.DrillMismatch) as exc:
        DRILL.verify_pair(str(snap), str(restored))
    assert "payload integrity failed" in str(exc.value)
    assert all(s not in str(exc.value) for s in SENTINELS)


def test_missing_payload_dependency_and_orphan_refs_are_detected(tmp_path):
    db = _seed_db(tmp_path)
    snap, restored = _snapshot_pair(tmp_path, db)
    con = sqlite3.connect(str(restored))
    digest = con.execute(
        "SELECT digest FROM conv_payload_refs WHERE field='content' "
        "AND digest IS NOT NULL LIMIT 1").fetchone()[0]
    con.execute("DELETE FROM conv_payloads WHERE digest=?", (digest,))
    con.commit()
    con.close()
    with pytest.raises(DRILL.DrillMismatch) as exc:
        DRILL.verify_pair(str(snap), str(restored))
    assert "payload integrity failed" in str(exc.value)

    # Orphaned refs (message row removed, refs left behind).
    restored2 = tmp_path / "restored-orphan.db"
    shutil.copyfile(snap, restored2)
    con = sqlite3.connect(str(restored2))
    con.execute(
        "DELETE FROM conv_messages WHERE conversation_id='c1' AND seq=0")
    con.commit()
    con.close()
    with pytest.raises(DRILL.DrillMismatch) as exc:
        DRILL.verify_pair(str(snap), str(restored2))
    assert "payload" in str(exc.value)


def test_restored_missing_required_table_is_a_verification_failure(tmp_path):
    db = _seed_db(tmp_path)
    snap, restored = _snapshot_pair(tmp_path, db)
    _tamper(restored, "DROP TABLE requests")
    with pytest.raises(DRILL.DrillMismatch) as exc:
        DRILL.verify_pair(str(snap), str(restored))
    assert "required table missing" in str(exc.value)


def test_ledger_tamper_is_detected(tmp_path):
    db = _seed_db(tmp_path)
    snap, restored = _snapshot_pair(tmp_path, db)
    _tamper(restored, "UPDATE requests SET cost = cost + 0.01 WHERE id=1")
    with pytest.raises(DRILL.DrillMismatch) as exc:
        DRILL.verify_pair(str(snap), str(restored))
    assert str(exc.value) == "restore verification failed: ledger"

    restored2 = tmp_path / "restored2.db"
    shutil.copyfile(snap, restored2)
    _tamper(restored2, "DELETE FROM requests WHERE id=3")
    with pytest.raises(DRILL.DrillMismatch) as exc:
        DRILL.verify_pair(str(snap), str(restored2))
    assert "ledger" in str(exc.value)


def test_ordered_transcript_tamper_is_detected_without_payload_refs(tmp_path):
    db = _build_legacy(tmp_path, ["first", "second", "first"])
    snap, restored = _snapshot_pair(tmp_path, db)
    # Reordering rows keeps the multiset identical; only order changes.
    _tamper(restored,
            "UPDATE conv_messages SET seq = -1 "
            "WHERE conversation_id='c1' AND seq=0")
    _tamper(restored,
            "UPDATE conv_messages SET seq = 0 "
            "WHERE conversation_id='c1' AND seq=1")
    _tamper(restored,
            "UPDATE conv_messages SET seq = 1 "
            "WHERE conversation_id='c1' AND seq=-1")
    with pytest.raises(DRILL.DrillMismatch) as exc:
        DRILL.verify_pair(str(snap), str(restored))
    assert str(exc.value) == "restore verification failed: transcript"

    # Deleting an occurrence changes multiplicity.
    restored2 = tmp_path / "restored2.db"
    shutil.copyfile(snap, restored2)
    _tamper(restored2, "DELETE FROM conv_messages "
                       "WHERE conversation_id='c1' AND seq=2")
    with pytest.raises(DRILL.DrillMismatch) as exc:
        DRILL.verify_pair(str(snap), str(restored2))
    assert str(exc.value) == "restore verification failed: transcript"

    # Duplicating a row changes multiplicity.
    restored3 = tmp_path / "restored3.db"
    shutil.copyfile(snap, restored3)
    _tamper(restored3,
            "INSERT INTO conv_messages (conversation_id, seq, role, content, "
            "content_len, truncated, ts, active, compacted, msg_hash, origin) "
            "SELECT 'c1', 3, role, content, content_len, 0, ts, 1, 0, "
            "'h-dup', 'capture' FROM conv_messages "
            "WHERE conversation_id='c1' AND seq=0")
    with pytest.raises(DRILL.DrillMismatch) as exc:
        DRILL.verify_pair(str(snap), str(restored3))
    assert str(exc.value) == "restore verification failed: transcript"

    # Editing a field changes the transcript digest.
    restored4 = tmp_path / "restored4.db"
    shutil.copyfile(snap, restored4)
    _tamper(restored4,
            "UPDATE conv_messages SET content='changed' "
            "WHERE conversation_id='c1' AND seq=1")
    with pytest.raises(DRILL.DrillMismatch) as exc:
        DRILL.verify_pair(str(snap), str(restored4))
    assert str(exc.value) == "restore verification failed: transcript"


def test_null_and_empty_content_have_distinct_transcript_digests(tmp_path):
    empty_db = _build_legacy(tmp_path / "empty", [""])
    null_db = _build_legacy(tmp_path / "null", [None])
    empty_fp = DRILL.fingerprint_db(str(empty_db))
    null_fp = DRILL.fingerprint_db(str(null_db))
    assert empty_fp["transcript"]["rows"] == null_fp["transcript"]["rows"] == 1
    assert (empty_fp["transcript"]["digest"]
            != null_fp["transcript"]["digest"])


def test_wal_source_snapshot_includes_uncheckpointed_rows(tmp_path):
    db = _seed_db(tmp_path)
    con = sqlite3.connect(str(db))
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA wal_autocheckpoint=0")
        _add_ledger_row(con, 0.75, 1)
        _add_message(con, "c1", 4, "user", "WAL-only row", payloads=False)
        con.commit()
        wal = Path(str(db) + "-wal")
        assert wal.exists() and wal.stat().st_size > 0
        result = _run("--db", str(db), "--work-dir", str(tmp_path / "work"))
        assert result.returncode == 0, result.stdout + result.stderr
        assert wal.exists()  # the drill read the WAL, it did not checkpoint it
    finally:
        con.close()
    report = json.loads(result.stdout)
    assert report["checks"]["ledger"]["rows"] == 4
    assert report["checks"]["transcript"]["rows"] == 7
    assert report["checks"]["payloads"]["unmigrated_rows"] == 2


def test_legacy_database_without_payload_schema_roundtrips(tmp_path):
    db = _build_legacy(tmp_path, ["one", "two"])
    result = _run("--db", str(db), "--work-dir", str(tmp_path / "work"))
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["status"] == "ok"
    assert report["checks"]["payloads"]["schema"] == "absent"
    assert report["checks"]["payloads"]["digest"] is None
    assert report["checks"]["transcript"]["rows"] == 2
    assert report["checks"]["transcript"]["ok"] is True


def test_partial_payload_schema_is_rejected(tmp_path):
    db = _seed_db(tmp_path)
    con = sqlite3.connect(str(db))
    con.execute("DROP TABLE conv_payload_refs")
    con.commit()
    con.close()
    with pytest.raises(DRILL.DrillMismatch) as exc:
        DRILL.fingerprint_db(str(db))
    assert "payload schema incomplete" in str(exc.value)


def test_missing_source_and_missing_tables_fail_cleanly(tmp_path):
    work = tmp_path / "work"
    missing = _run("--db", str(tmp_path / "nope.db"), "--work-dir", str(work))
    assert missing.returncode == 1
    assert json.loads(missing.stdout)["status"] == "error"
    assert "does not exist" in json.loads(missing.stdout)["error"]

    empty = tmp_path / "empty.db"
    sqlite3.connect(str(empty)).close()
    result = _run("--db", str(empty), "--work-dir", str(work))
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert report["status"] == "error"
    assert "required table missing" in report["error"]
    assert list(work.iterdir()) == []


def test_compress_refuses_to_overwrite_or_alias_existing_paths(tmp_path):
    db = _seed_db(tmp_path)
    snap = tmp_path / "snap.db"
    DRILL.take_snapshot(str(db), str(snap))
    snap_bytes = snap.read_bytes()
    archive = tmp_path / "backup.db.zst"
    manifest = tmp_path / "backup.manifest.json"
    DRILL.compress_snapshot(str(snap), str(archive), str(manifest))
    archive_bytes = archive.read_bytes()
    manifest_bytes = manifest.read_bytes()

    with pytest.raises(DRILL.DrillError, match="already exists"):
        DRILL.compress_snapshot(str(snap), str(archive), str(manifest))
    assert archive.read_bytes() == archive_bytes
    assert manifest.read_bytes() == manifest_bytes

    with pytest.raises(DRILL.DrillError, match="already exists"):
        DRILL.compress_snapshot(str(snap), str(snap),
                                str(tmp_path / "unused.json"))
    assert snap.read_bytes() == snap_bytes

    with pytest.raises(DRILL.DrillError, match="already exists"):
        DRILL.compress_snapshot(str(snap), str(tmp_path / "unused.zst"),
                                str(snap))
    assert snap.read_bytes() == snap_bytes

    clashing = tmp_path / "same"
    with pytest.raises(DRILL.DrillError, match="distinct"):
        DRILL.compress_snapshot(str(snap), str(clashing), str(clashing))
    assert not clashing.exists()

    with pytest.raises(DRILL.DrillError, match="already exists"):
        DRILL.take_snapshot(str(db), str(snap))


def test_compress_rejects_wal_header_and_snapshot_sidecars(tmp_path):
    wal_db = tmp_path / "wal.db"
    con = sqlite3.connect(str(wal_db))
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE requests (id INTEGER PRIMARY KEY, cost REAL)")
    con.commit()
    con.close()
    assert not (tmp_path / "wal.db-wal").exists()
    with pytest.raises(DRILL.DrillError, match="rollback-journal"):
        DRILL.compress_snapshot(str(wal_db), str(tmp_path / "wal.zst"),
                                str(tmp_path / "wal.json"))
    assert not (tmp_path / "wal.zst").exists()

    db = _seed_db(tmp_path)
    snap = tmp_path / "snap.db"
    DRILL.take_snapshot(str(db), str(snap))
    (tmp_path / "snap.db-wal").write_bytes(b"")
    with pytest.raises(DRILL.DrillError, match="sidecar"):
        DRILL.compress_snapshot(str(snap), str(tmp_path / "side.zst"),
                                str(tmp_path / "side.json"))
    assert not (tmp_path / "side.zst").exists()


def test_restore_rejects_stale_destination_sidecars_and_manifest_size(tmp_path):
    db = _seed_db(tmp_path)
    snap = tmp_path / "snap.db"
    DRILL.take_snapshot(str(db), str(snap))
    archive = tmp_path / "backup.db.zst"
    manifest = tmp_path / "backup.manifest.json"
    DRILL.compress_snapshot(str(snap), str(archive), str(manifest))

    dest = tmp_path / "restored.db"
    journal = Path(str(dest) + "-journal")
    journal.write_bytes(b"stale journal")
    with pytest.raises(DRILL.DrillError, match="sidecar"):
        DRILL.restore_archive(str(archive), str(manifest), str(dest))
    assert not dest.exists()
    assert journal.read_bytes() == b"stale journal"

    dest2 = tmp_path / "restored2.db"
    meta = json.loads(manifest.read_text())
    meta["stored_bytes"] += 1
    bad_manifest = tmp_path / "bad-size.json"
    bad_manifest.write_text(json.dumps(meta))
    with pytest.raises(DRILL.DrillMismatch, match="size does not match"):
        DRILL.restore_archive(str(archive), str(bad_manifest), str(dest2))
    assert not dest2.exists()

    missing = tmp_path / "missing" / archive.name
    missing.parent.mkdir()
    with pytest.raises(DRILL.DrillError):
        DRILL.restore_archive(str(missing), str(manifest),
                              str(tmp_path / "restored3.db"))
    assert not (tmp_path / "restored3.db").exists()

    missing_manifest = tmp_path / "missing.manifest.json"
    with pytest.raises(DRILL.DrillError):
        DRILL.restore_archive(str(archive), str(missing_manifest),
                              str(tmp_path / "restored4.db"))
    assert not (tmp_path / "restored4.db").exists()

    existing = tmp_path / "existing.db"
    existing.write_bytes(b"keep me")
    with pytest.raises(DRILL.DrillError, match="already exists"):
        DRILL.restore_archive(str(archive), str(manifest), str(existing))
    assert existing.read_bytes() == b"keep me"

    outside = tmp_path / "outside.db"
    link = tmp_path / "link-restore.db"
    link.symlink_to(outside)
    with pytest.raises(DRILL.DrillError, match="already exists"):
        DRILL.restore_archive(str(archive), str(manifest), str(link))
    assert not outside.exists()
    assert link.is_symlink()


def test_take_snapshot_refuses_dangling_symlink_destination(tmp_path):
    db = _seed_db(tmp_path)
    target = tmp_path / "outside.db"
    link = tmp_path / "link.db"
    link.symlink_to(target)
    with pytest.raises(DRILL.DrillError, match="already exists"):
        DRILL.take_snapshot(str(db), str(link))
    assert not target.exists()
    assert link.is_symlink()

    snap = tmp_path / "snap.db"
    sidecar = Path(str(snap) + "-wal")
    sidecar.write_bytes(b"stale")
    with pytest.raises(DRILL.DrillError, match="sidecar"):
        DRILL.take_snapshot(str(db), str(snap))
    assert not snap.exists()
    assert sidecar.read_bytes() == b"stale"


def test_fingerprint_rejects_invalid_batch_size(tmp_path):
    db = _seed_db(tmp_path)
    with pytest.raises(DRILL.DrillError, match="batch_size"):
        DRILL.fingerprint_db(str(db), batch_size=0)


def test_cli_usage_errors_exit_one():
    missing = _run()
    assert missing.returncode == 1
    assert "usage" in missing.stderr.lower()
    bad_level = _run("--db", "x.db", "--level", "loud")
    assert bad_level.returncode == 1
    assert "usage" in bad_level.stderr.lower()


def test_untracked_tables_schema_and_row_ids_are_verified(tmp_path):
    db = _seed_db(tmp_path)
    con = sqlite3.connect(str(db))
    con.execute(
        "CREATE TABLE api_keys (id INTEGER PRIMARY KEY, name TEXT, secret TEXT)")
    con.execute("INSERT INTO api_keys (name, secret) VALUES ('k', 'v')")
    con.commit()
    con.close()
    snap = tmp_path / "snap.db"
    DRILL.take_snapshot(str(db), str(snap))

    restored = tmp_path / "restored.db"
    shutil.copyfile(snap, restored)
    _tamper(restored, "UPDATE api_keys SET secret='tampered' WHERE id=1")
    with pytest.raises(DRILL.DrillMismatch) as exc:
        DRILL.verify_pair(str(snap), str(restored))
    assert str(exc.value) == "restore verification failed: database"

    restored2 = tmp_path / "restored2.db"
    shutil.copyfile(snap, restored2)
    _tamper(restored2, "UPDATE conv_messages SET id = id + 1000")
    with pytest.raises(DRILL.DrillMismatch) as exc:
        DRILL.verify_pair(str(snap), str(restored2))
    assert str(exc.value) == "restore verification failed: transcript"

    restored3 = tmp_path / "restored3.db"
    shutil.copyfile(snap, restored3)
    _tamper(restored3, "DROP TABLE api_keys")
    with pytest.raises(DRILL.DrillMismatch) as exc:
        DRILL.verify_pair(str(snap), str(restored3))
    assert str(exc.value) == "restore verification failed: database"


def test_corrupt_source_payload_fails_cli_without_leaking_content(tmp_path):
    db = _seed_db(tmp_path)
    con = sqlite3.connect(str(db))
    digest, blob = con.execute(
        "SELECT digest, payload FROM conv_payloads LIMIT 1").fetchone()
    corrupt = bytes([bytes(blob)[0] ^ 0xFF]) + bytes(blob)[1:]
    con.execute("UPDATE conv_payloads SET payload=? WHERE digest=?",
                (corrupt, digest))
    con.commit()
    con.close()
    work = tmp_path / "work"
    result = _run("--db", str(db), "--work-dir", str(work))
    assert result.returncode == 2
    report = json.loads(result.stdout)
    assert report["status"] == "error"
    assert "payload integrity failed" in report["error"]
    assert list(work.iterdir()) == []
    output = result.stdout + result.stderr
    for sentinel in SENTINELS:
        assert sentinel not in output
