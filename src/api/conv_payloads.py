"""Content-addressed payload storage for conversation messages (phase 3).

Legacy ``conv_messages`` rows stay the fallback.  Immutable payloads live in
``conv_payloads`` keyed by the SHA-256 of their raw UTF-8 bytes; each migrated
message occurrence has one reference row per field in ``conv_payload_refs``.
A reference row exists for every migrated field: ``digest IS NULL`` means the
SQL value was NULL, while the digest of ``b""`` is the empty string.  That keeps
NULL and empty distinct through compression and rollback.

Payloads are zstd-compressed.  Reads verify codec, stored size, raw size,
digest and UTF-8, and raise :class:`PayloadCorruption` on any mismatch.  Payloads
are never deleted or replaced; reclaim only clears inline copies after the
referenced payloads have been verified, and hydrate restores those inline
columns before a downgrade.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional

import zstandard

PAYLOAD_FIELDS = ("content", "tool_calls", "reasoning")
_VALID_MODES = ("legacy", "dual", "compressed")
_CODEC = "zstd"
_LEVEL = 3

_PAYLOADS_DDL = """
CREATE TABLE IF NOT EXISTS conv_payloads (
    digest TEXT PRIMARY KEY CHECK (length(digest) = 64),
    codec TEXT NOT NULL,
    raw_bytes INTEGER NOT NULL CHECK (raw_bytes >= 0),
    stored_bytes INTEGER NOT NULL CHECK (stored_bytes >= 0),
    payload BLOB NOT NULL,
    created_at TEXT NOT NULL
)
"""

_REFS_DDL = """
CREATE TABLE IF NOT EXISTS conv_payload_refs (
    conversation_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    field TEXT NOT NULL CHECK (field IN ('content', 'tool_calls', 'reasoning')),
    digest TEXT,
    PRIMARY KEY (conversation_id, seq, field),
    FOREIGN KEY (digest) REFERENCES conv_payloads(digest)
)
"""

_REFS_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_conv_payload_refs_digest "
    "ON conv_payload_refs(digest)"
)


class PayloadError(RuntimeError):
    """Base error for payload storage operations."""


class PayloadCorruption(PayloadError):
    """Stored payload or reference failed verification."""


def _configured_mode() -> str:
    """Conversation storage mode from ``LCP_CONVERSATION_STORAGE``."""
    raw = (os.environ.get("LCP_CONVERSATION_STORAGE") or "legacy").strip().lower()
    if raw not in _VALID_MODES:
        raise PayloadError("invalid LCP_CONVERSATION_STORAGE mode: %r" % raw)
    return raw


def mode() -> str:
    """Public storage-mode accessor."""
    return _configured_mode()


def fields_for_storage(mode_name: str, fields: Mapping[str, Optional[str]]) -> dict:
    """Inline ``conv_messages`` fields for *mode*.

    Compressed rows carry no inline copies of the three payload fields; legacy
    and dual keep them unchanged.  Length/truncated metadata is derived by the
    caller before this.
    """
    if mode_name not in _VALID_MODES:
        raise PayloadError("unknown storage mode: %r" % mode_name)
    if mode_name != "compressed":
        return dict(fields)
    return {field: None for field in PAYLOAD_FIELDS}


def ensure_payload_schema(con: sqlite3.Connection) -> None:
    """Create payload side tables.  Does not commit."""
    con.execute(_PAYLOADS_DDL)
    con.execute(_REFS_DDL)
    con.execute(_REFS_INDEX_DDL)


def _valid_digest(digest: Any) -> bool:
    return (isinstance(digest, str) and len(digest) == 64
            and all(c in "0123456789abcdef" for c in digest))


def _decode_blob(codec: Any, raw_bytes: Any, stored_bytes: Any,
                 blob: Any, digest: Any) -> str:
    if not _valid_digest(digest):
        raise PayloadCorruption("malformed digest: %r" % (digest,))
    if codec != _CODEC:
        raise PayloadCorruption("unsupported payload codec: %r" % (codec,))
    if not isinstance(raw_bytes, int) or raw_bytes < 0:
        raise PayloadCorruption("invalid raw_bytes: %r" % (raw_bytes,))
    if not isinstance(stored_bytes, int) or stored_bytes < 0:
        raise PayloadCorruption("invalid stored_bytes: %r" % (stored_bytes,))
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        raise PayloadCorruption("payload is not bytes")
    blob = bytes(blob)
    if len(blob) != stored_bytes:
        raise PayloadCorruption(
            "stored_bytes mismatch: declared %d, actual %d"
            % (stored_bytes, len(blob)))
    try:
        raw = zstandard.decompress(blob, max_output_size=raw_bytes)
    except zstandard.ZstdError as exc:
        raise PayloadCorruption("zstd decode failed: %s" % exc) from exc
    if len(raw) != raw_bytes:
        raise PayloadCorruption(
            "raw_bytes mismatch: declared %d, actual %d" % (raw_bytes, len(raw)))
    actual = hashlib.sha256(raw).hexdigest()
    if digest != actual:
        raise PayloadCorruption(
            "digest mismatch: declared %r, actual %s" % (digest, actual))
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PayloadCorruption("payload is not valid UTF-8: %s" % exc) from exc


def _encode_value(value: Any) -> Optional[tuple]:
    """Return immutable payload row values for a field, or None for SQL NULL."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise PayloadError("payload field must be str or None, got %s"
                           % type(value).__name__)
    raw = value.encode("utf-8")
    blob = zstandard.compress(raw, level=_LEVEL)
    digest = hashlib.sha256(raw).hexdigest()
    return digest, _CODEC, len(raw), len(blob), blob


def _verify_encoded(encoded: tuple, expected: Optional[str]) -> None:
    digest, codec, raw_bytes, stored_bytes, blob = encoded
    decoded = _decode_blob(codec, raw_bytes, stored_bytes, blob, digest)
    if decoded != expected:
        raise PayloadCorruption("payload roundtrip mismatch for digest %s" % digest)


def _store_payload(con: sqlite3.Connection, encoded: tuple) -> None:
    digest, codec, raw_bytes, stored_bytes, blob = encoded
    cur = con.execute(
        "INSERT OR IGNORE INTO conv_payloads "
        "(digest, codec, raw_bytes, stored_bytes, payload, created_at) "
        "VALUES (?,?,?,?,?,?)",
        (digest, codec, raw_bytes, stored_bytes, blob,
         datetime.now(timezone.utc).isoformat()),
    )
    if cur.rowcount == 0:
        row = con.execute(
            "SELECT codec, raw_bytes, stored_bytes, payload "
            "FROM conv_payloads WHERE digest=?", (digest,)).fetchone()
        if row is None:
            raise PayloadCorruption("payload %s disappeared" % digest)
        _decode_blob(row[0], row[1], row[2], row[3], digest)


def _query_payload(con: sqlite3.Connection, digest: str,
                   cache: Optional[dict] = None) -> str:
    if not _valid_digest(digest):
        raise PayloadCorruption("malformed reference digest: %r" % (digest,))
    if cache is not None and digest in cache:
        return cache[digest]
    row = con.execute(
        "SELECT codec, raw_bytes, stored_bytes, payload "
        "FROM conv_payloads WHERE digest=?", (digest,)).fetchone()
    if row is None:
        raise PayloadCorruption("missing payload for digest %s" % digest)
    value = _decode_blob(row[0], row[1], row[2], row[3], digest)
    if cache is not None:
        cache[digest] = value
    return value


def _decode_refs(con: sqlite3.Connection, conversation_id: str,
                 seq: int) -> Optional[dict]:
    rows = con.execute(
        "SELECT field, digest FROM conv_payload_refs "
        "WHERE conversation_id=? AND seq=?", (conversation_id, seq)).fetchall()
    if not rows:
        return None
    refs: dict[str, Optional[str]] = {}
    for row in rows:
        field = row[0] if not hasattr(row, "keys") else row["field"]
        digest = row[1] if not hasattr(row, "keys") else row["digest"]
        if field not in PAYLOAD_FIELDS or field in refs:
            raise PayloadCorruption("unknown or duplicate ref field: %r" % (field,))
        if digest is not None and not _valid_digest(digest):
            raise PayloadCorruption("malformed ref digest: %r" % (digest,))
        refs[field] = digest
    if set(refs) != set(PAYLOAD_FIELDS):
        raise PayloadCorruption(
            "incomplete payload refs for (%s, %s): %s"
            % (conversation_id, seq, sorted(refs)))
    return _decode_ref_map(con, refs)


def _check_ref_conflict(con: sqlite3.Connection, conversation_id: str,
                        seq: int, field: str, digest: Optional[str]) -> None:
    row = con.execute(
        "SELECT digest FROM conv_payload_refs "
        "WHERE conversation_id=? AND seq=? AND field=?",
        (conversation_id, seq, field)).fetchone()
    if row is not None:
        existing = row[0] if not hasattr(row, "keys") else row["digest"]
        if (existing is None) != (digest is None) or existing != digest:
            raise PayloadCorruption(
                "conflicting ref for (%s, %s, %s): %r != %r"
                % (conversation_id, seq, field, existing, digest))
        return
    con.execute(
        "INSERT INTO conv_payload_refs (conversation_id, seq, field, digest) "
        "VALUES (?,?,?,?)", (conversation_id, seq, field, digest))


def _decode_ref_map(con: sqlite3.Connection, refs: Mapping[str, Optional[str]],
                    cache: Optional[dict] = None) -> dict:
    if set(refs) != set(PAYLOAD_FIELDS):
        raise PayloadCorruption("incomplete payload refs: %s" % sorted(refs))
    decoded: dict[str, Optional[str]] = {}
    for field in PAYLOAD_FIELDS:
        digest = refs[field]
        decoded[field] = (None if digest is None
                          else _query_payload(con, digest, cache))
    return decoded


def _schema_ready(con: sqlite3.Connection) -> bool:
    names = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name IN ('conv_payloads', 'conv_payload_refs')")}
    return names == {"conv_payloads", "conv_payload_refs"}


def _require_schema(con: sqlite3.Connection) -> None:
    if not _schema_ready(con):
        raise PayloadCorruption("payload schema missing")


def _require_no_tx(con: sqlite3.Connection) -> None:
    if con.in_transaction:
        raise PayloadError("batch operation requires no active transaction")


def _refs_by_row(con: sqlite3.Connection, first_id: int,
                 last_id: int) -> dict:
    rows = con.execute(
        "SELECT r.conversation_id, r.seq, r.field, r.digest "
        "FROM conv_payload_refs r JOIN conv_messages m "
        "ON m.conversation_id = r.conversation_id AND m.seq = r.seq "
        "WHERE m.id BETWEEN ? AND ?", (first_id, last_id)).fetchall()
    grouped: dict = {}
    for r in rows:
        grouped.setdefault((r[0], r[1]), {})[r[2]] = r[3]
    return grouped


def _has_more(con: sqlite3.Connection, after_id: int) -> bool:
    return con.execute("SELECT 1 FROM conv_messages WHERE id>? LIMIT 1",
                       (after_id,)).fetchone() is not None


def write_message_refs(con: sqlite3.Connection, conversation_id: str, seq: int,
                       fields: Mapping[str, Optional[str]],
                       *, mode: Optional[str] = None) -> bool:
    """Write payloads and occurrence refs in the caller's transaction.

    No commit is issued: the legacy row and its refs land atomically with the
    caller's transaction.  In dual mode the decoded refs are re-read from the
    database and must equal the row's legacy inline fields exactly (NULL vs '').
    """
    mode_name = _configured_mode() if mode is None else mode
    if mode_name not in _VALID_MODES:
        raise PayloadError("unknown storage mode: %r" % mode_name)
    if set(fields) != set(PAYLOAD_FIELDS):
        raise PayloadError("fields must be exactly %s" % (PAYLOAD_FIELDS,))
    if mode_name == "legacy":
        return False
    row = con.execute(
        "SELECT content, tool_calls, reasoning FROM conv_messages "
        "WHERE conversation_id=? AND seq=?", (conversation_id, seq)).fetchone()
    if row is None:
        raise PayloadError("message row (%s, %s) does not exist"
                           % (conversation_id, seq))
    legacy = {field: (row[PAYLOAD_FIELDS.index(field)]
                      if not hasattr(row, "keys") else row[field])
              for field in PAYLOAD_FIELDS}

    for field in PAYLOAD_FIELDS:
        value = fields[field]
        encoded = _encode_value(value)
        if encoded is not None:
            _verify_encoded(encoded, value)
            _store_payload(con, encoded)
        digest = None if encoded is None else encoded[0]
        _check_ref_conflict(con, conversation_id, seq, field, digest)

    if mode_name == "dual":
        decoded = _decode_refs(con, conversation_id, seq)
        if decoded is None:
            raise PayloadCorruption("refs missing after dual write")
        for field in PAYLOAD_FIELDS:
            if legacy[field] != decoded[field]:
                raise PayloadCorruption(
                    "dual decoded mismatch on (%s, %s, %s): legacy %r != decoded %r"
                    % (conversation_id, seq, field, legacy[field],
                       decoded[field]))
    return True


def decode_message_rows(con: sqlite3.Connection, conversation_id: str,
                        rows: Iterable[Any]) -> list[dict]:
    """Decode payload refs into message row dicts; legacy rows pass through.

    Refs for the whole window are fetched in bounded chunks, and identical
    payloads are verified/decoded once per call.  A row with no refs uses its
    legacy inline values; a row with complete refs uses the verified payloads.
    """
    out = [dict(raw) if hasattr(raw, "keys") else dict(raw) for raw in rows]
    seqs = list(dict.fromkeys(
        row["seq"] for row in out if row.get("seq") is not None))
    refs_by_seq: dict = {}
    for start in range(0, len(seqs), 400):
        chunk = seqs[start:start + 400]
        marks = ",".join("?" * len(chunk))
        found = con.execute(
            "SELECT seq, field, digest FROM conv_payload_refs "
            "WHERE conversation_id=? AND seq IN (%s)" % marks,
            [conversation_id] + chunk).fetchall()
        for row in found:
            refs_by_seq.setdefault(row[0], {})[row[1]] = row[2]
    cache: dict = {}
    for row in out:
        seq = row.get("seq")
        refs = refs_by_seq.get(seq) if seq is not None else None
        if refs is None:
            continue  # unmigrated row: legacy inline fallback
        decoded = _decode_ref_map(con, refs, cache)
        for field in PAYLOAD_FIELDS:
            inline = row.get(field)
            value = decoded[field]
            if inline is not None and inline != value:
                raise PayloadCorruption(
                    "inline/ref mismatch on (%s, %s, %s): %r != %r"
                    % (conversation_id, seq, field, inline, value))
            row[field] = value
    return out


def backfill_payloads(con: sqlite3.Connection, *, batch_size: int = 500,
                      max_batches: int = 1, after_id: int = 0) -> dict:
    """Create refs for legacy rows in bounded, resumable transactions."""
    if batch_size < 1:
        raise PayloadError("batch_size must be >= 1")
    _require_no_tx(con)
    ensure_payload_schema(con)
    cursor = int(after_id)
    scanned = migrated = skipped = batches = 0
    done = False
    while max_batches == 0 or batches < max_batches:
        con.execute("BEGIN IMMEDIATE")
        try:
            rows = con.execute(
                "SELECT id, conversation_id, seq, content, tool_calls, reasoning "
                "FROM conv_messages WHERE id>? ORDER BY id LIMIT ?",
                (cursor, batch_size)).fetchall()
            if not rows:
                done = True
                con.commit()
                break
            refs_by = _refs_by_row(con, rows[0][0], rows[-1][0])
            for row in rows:
                key = (row[1], row[2])
                existing = refs_by.get(key)
                if existing is None:
                    fields = {
                        "content": row[3],
                        "tool_calls": row[4],
                        "reasoning": row[5],
                    }
                    for field in PAYLOAD_FIELDS:
                        encoded = _encode_value(fields[field])
                        if encoded is not None:
                            _verify_encoded(encoded, fields[field])
                            _store_payload(con, encoded)
                        _check_ref_conflict(
                            con, key[0], key[1], field,
                            None if encoded is None else encoded[0])
                    decoded = _decode_refs(con, key[0], key[1])
                    if decoded != fields:
                        raise PayloadCorruption(
                            "backfill decoded mismatch for %s" % (key,))
                    migrated += 1
                else:
                    if set(existing) != set(PAYLOAD_FIELDS):
                        raise PayloadCorruption(
                            "incomplete payload refs for %s: %s"
                            % (key, sorted(existing)))
                    skipped += 1
                scanned += 1
            cursor = rows[-1][0]
            done = not _has_more(con, cursor)
            con.commit()
        except Exception:
            con.rollback()
            raise
        batches += 1
        if done:
            break
    return {"command": "backfill", "scanned": scanned, "migrated": migrated,
            "skipped": skipped, "next_after": cursor, "done": done}


def verify_payloads(con: sqlite3.Connection, *, batch_size: int = 500) -> dict:
    """Verify every payload blob and every reference row; raise on corruption."""
    if batch_size < 1:
        raise PayloadError("batch_size must be >= 1")
    _require_schema(con)
    payloads = 0
    payload_cursor = 0
    while True:
        rows = con.execute(
            "SELECT rowid, digest, codec, raw_bytes, stored_bytes, payload "
            "FROM conv_payloads WHERE rowid>? ORDER BY rowid LIMIT ?",
            (payload_cursor, batch_size)).fetchall()
        if not rows:
            break
        for row in rows:
            _decode_blob(row[2], row[3], row[4], row[5], row[1])
            payloads += 1
        payload_cursor = rows[-1][0]
    orphan_refs = con.execute(
        "SELECT COUNT(*) FROM conv_payload_refs r LEFT JOIN conv_messages m "
        "ON m.conversation_id=r.conversation_id AND m.seq=r.seq "
        "WHERE m.id IS NULL").fetchone()[0]
    if orphan_refs:
        raise PayloadCorruption("orphan payload refs: %d" % orphan_refs)

    migrated = unmigrated = compressed_only = refs_seen = 0
    cursor = 0
    cache: dict = {}
    while True:
        rows = con.execute(
            "SELECT id, conversation_id, seq, content, tool_calls, reasoning "
            "FROM conv_messages WHERE id>? ORDER BY id LIMIT ?",
            (cursor, batch_size)).fetchall()
        if not rows:
            break
        refs_by = _refs_by_row(con, rows[0][0], rows[-1][0])
        for row in rows:
            refs = refs_by.get((row[1], row[2]))
            if refs is None:
                unmigrated += 1
                continue
            if set(refs) != set(PAYLOAD_FIELDS):
                raise PayloadCorruption(
                    "incomplete payload refs for (%s, %s): %s"
                    % (row[1], row[2], sorted(refs)))
            decoded = _decode_ref_map(con, refs, cache)
            refs_seen += len(PAYLOAD_FIELDS)
            migrated += 1
            is_compressed_only = False
            for idx, field in enumerate(PAYLOAD_FIELDS, start=3):
                inline = row[idx]
                value = decoded[field]
                if inline is not None:
                    if inline != value:
                        raise PayloadCorruption(
                            "inline/ref mismatch on (%s, %s, %s): %r != %r"
                            % (row[1], row[2], field, inline, value))
                elif value is not None:
                    is_compressed_only = True
            if is_compressed_only:
                compressed_only += 1
        cursor = rows[-1][0]
    orphan_payloads = con.execute(
        "SELECT COUNT(*) FROM conv_payloads p WHERE NOT EXISTS ("
        "SELECT 1 FROM conv_payload_refs r WHERE r.digest=p.digest)"
    ).fetchone()[0]
    return {"command": "verify", "ok": True, "payloads": payloads,
            "refs": refs_seen, "migrated_rows": migrated,
            "unmigrated_rows": unmigrated,
            "compressed_only_rows": compressed_only,
            "orphan_payloads": orphan_payloads}


def reclaim_inline(con: sqlite3.Connection, *, batch_size: int = 500,
                   max_batches: int = 1, after_id: int = 0) -> dict:
    """Null inline copies only after the complete refs verify."""
    if batch_size < 1:
        raise PayloadError("batch_size must be >= 1")
    _require_no_tx(con)
    _require_schema(con)
    cursor = int(after_id)
    scanned = reclaimed = already = skipped = batches = 0
    done = False
    while max_batches == 0 or batches < max_batches:
        con.execute("BEGIN IMMEDIATE")
        try:
            rows = con.execute(
                "SELECT id, conversation_id, seq, content, tool_calls, reasoning "
                "FROM conv_messages WHERE id>? ORDER BY id LIMIT ?",
                (cursor, batch_size)).fetchall()
            if not rows:
                done = True
                con.commit()
                break
            refs_by = _refs_by_row(con, rows[0][0], rows[-1][0])
            cache: dict = {}
            for row in rows:
                key = (row[1], row[2])
                refs = refs_by.get(key)
                scanned += 1
                if refs is None:
                    skipped += 1
                    continue
                decoded = _decode_ref_map(con, refs, cache)
                has_inline = False
                for idx, field in enumerate(PAYLOAD_FIELDS, start=3):
                    inline = row[idx]
                    value = decoded[field]
                    if inline is not None:
                        if inline != value:
                            raise PayloadCorruption(
                                "inline/ref mismatch on (%s, %s, %s): %r != %r"
                                % (row[1], row[2], field, inline, value))
                        has_inline = True
                if not has_inline:
                    already += 1
                    continue
                cur = con.execute(
                    "UPDATE conv_messages SET content=NULL, tool_calls=NULL, "
                    "reasoning=NULL WHERE id=?", (row[0],))
                if cur.rowcount != 1:
                    raise PayloadCorruption("reclaim update missed row %s" % row[0])
                reclaimed += 1
            cursor = rows[-1][0]
            done = not _has_more(con, cursor)
            con.commit()
        except Exception:
            con.rollback()
            raise
        batches += 1
        if done:
            break
    return {"command": "reclaim", "scanned": scanned, "reclaimed": reclaimed,
            "already_compressed": already, "skipped": skipped,
            "next_after": cursor, "done": done}


def hydrate_inline(con: sqlite3.Connection, *, batch_size: int = 500,
                   max_batches: int = 1, after_id: int = 0) -> dict:
    """Restore legacy inline fields from refs and verify every field."""
    if batch_size < 1:
        raise PayloadError("batch_size must be >= 1")
    _require_no_tx(con)
    _require_schema(con)
    cursor = int(after_id)
    scanned = hydrated = unchanged = skipped = batches = 0
    done = False
    while max_batches == 0 or batches < max_batches:
        con.execute("BEGIN IMMEDIATE")
        try:
            rows = con.execute(
                "SELECT id, conversation_id, seq, content, tool_calls, reasoning "
                "FROM conv_messages WHERE id>? ORDER BY id LIMIT ?",
                (cursor, batch_size)).fetchall()
            if not rows:
                done = True
                con.commit()
                break
            refs_by = _refs_by_row(con, rows[0][0], rows[-1][0])
            cache: dict = {}
            for row in rows:
                key = (row[1], row[2])
                refs = refs_by.get(key)
                scanned += 1
                if refs is None:
                    skipped += 1
                    continue
                decoded = _decode_ref_map(con, refs, cache)
                needs_update = False
                for idx, field in enumerate(PAYLOAD_FIELDS, start=3):
                    inline = row[idx]
                    value = decoded[field]
                    if inline is not None:
                        if inline != value:
                            raise PayloadCorruption(
                                "hydrate conflict on (%s, %s, %s): inline %r != ref %r"
                                % (row[1], row[2], field, inline, value))
                    elif value is not None:
                        needs_update = True
                if not needs_update:
                    unchanged += 1
                    continue
                cur = con.execute(
                    "UPDATE conv_messages SET content=?, tool_calls=?, reasoning=? "
                    "WHERE id=?",
                    (decoded["content"], decoded["tool_calls"],
                     decoded["reasoning"], row[0]))
                if cur.rowcount != 1:
                    raise PayloadCorruption("hydrate update missed row %s" % row[0])
                check = con.execute(
                    "SELECT content, tool_calls, reasoning FROM conv_messages "
                    "WHERE id=?", (row[0],)).fetchone()
                if tuple(check) != (decoded["content"], decoded["tool_calls"],
                                    decoded["reasoning"]):
                    raise PayloadCorruption(
                        "hydrate verification failed for row %s" % row[0])
                hydrated += 1
            cursor = rows[-1][0]
            done = not _has_more(con, cursor)
            con.commit()
        except Exception:
            con.rollback()
            raise
        batches += 1
        if done:
            break
    return {"command": "hydrate", "scanned": scanned, "hydrated": hydrated,
            "unchanged": unchanged, "skipped": skipped,
            "next_after": cursor, "done": done}


def _open_db(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


def _cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Offline conversation payload maintenance (phase 3)")
    parser.add_argument("--db", default=(os.environ.get("LCP_COSTS_DB")
                                         or os.environ.get("COST_DB")
                                         or "data/costs.db"))
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("backfill", "reclaim", "hydrate"):
        child = sub.add_parser(name)
        child.add_argument("--batch-size", type=int, default=500)
        child.add_argument("--max-batches", type=int, default=1)
        child.add_argument("--after-id", type=int, default=0)
    verify = sub.add_parser("verify")
    verify.add_argument("--batch-size", type=int, default=500)
    return parser


def main(argv: Optional[list] = None) -> int:
    args = _cli_parser().parse_args(argv)
    kwargs: dict = {"batch_size": getattr(args, "batch_size", 500)}
    if args.command != "verify":
        kwargs["max_batches"] = args.max_batches
        kwargs["after_id"] = args.after_id
    con = None
    try:
        con = _open_db(args.db)
        if args.command == "backfill":
            ensure_payload_schema(con)
            result = backfill_payloads(con, **kwargs)
        elif args.command == "verify":
            result = verify_payloads(con, **kwargs)
        elif args.command == "reclaim":
            result = reclaim_inline(con, **kwargs)
        else:
            result = hydrate_inline(con, **kwargs)
    except (PayloadError, sqlite3.Error) as exc:
        message = "%s: %s" % (type(exc).__name__, exc)
        if args.json:
            print(json.dumps({"ok": False, "error": message}), file=sys.stderr)
        else:
            print("error: %s" % message, file=sys.stderr)
        return 1
    finally:
        if con is not None:
            con.close()
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        for key, value in result.items():
            print("%s=%s" % (key, value))
    return 0


__all__ = [
    "PAYLOAD_FIELDS", "PayloadError", "PayloadCorruption", "mode",
    "fields_for_storage", "ensure_payload_schema", "write_message_refs",
    "decode_message_rows", "backfill_payloads", "verify_payloads",
    "reclaim_inline", "hydrate_inline", "main",
]
