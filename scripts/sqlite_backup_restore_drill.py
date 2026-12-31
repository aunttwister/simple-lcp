#!/usr/bin/env python3
"""Offline isolated compressed SQLite backup/restore drill.

Usage:
    python3 scripts/sqlite_backup_restore_drill.py --db PATH \\
        [--work-dir DIR] [--keep-workdir] [--level 3] [--batch-size 500]

Takes a consistent online copy of ``--db`` (source opened read-only),
normalizes it to one self-contained SQLite file, compresses it with zstd into
an isolated workspace, restores the archive into a second isolated directory,
and verifies that the restored database matches the backup point on every
gate:

  * SQLite ``integrity_check`` and ``foreign_key_check``
  * conversation payload integrity plus payload/reference digests
  * the request ledger (``requests``): every column, id order, totals
  * the ordered decoded transcript (``conv_messages`` per conversation by seq,
    including row ids)
  * the schema plus every other user table (all columns and rows)

The source database file is not modified and no network is used.  Opening a
WAL-mode source read-only can create or leave ``-wal``/``-shm`` sidecars beside
it when they were absent; a source directory that cannot create them needs a
standalone snapshot first.  Reports carry counts and SHA-256 digests only --
never transcript content, credentials or reasoning text.  ``--keep-workdir``
leaves plaintext database copies in a private (0700/0600) workspace; remove it
when finished.

This command is a drill, not an in-place restore.  Restoring over an existing
path is refused, as is a destination with stale ``-wal``/``-shm``/``-journal``
sidecars.  For a real restore, restore the archive to a fresh path, stop the
service, move the old database together with its sidecars aside, install the
restored file, and restart.

Exit 0 when every gate passes, 2 when verification fails, 1 for usage or I/O
errors.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.parse

import zstandard

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from src.api import conv_payloads as cp

_CHUNK = 1024 * 1024
_DEFAULT_LEVEL = 3
_DEFAULT_BATCH = 500
_FORMAT = "lcp-sqlite-backup-v1"
_TRANSCRIPT_FIELDS = (
    "seq", "role", "content", "content_len", "truncated", "tool_name",
    "tool_call_id", "tool_calls", "reasoning", "ts", "active", "compacted",
    "msg_hash", "origin", "id",
)
_SPECIALIZED_TABLES = frozenset((
    "requests", "conv_messages", "conversations", "conv_payloads",
    "conv_payload_refs",
))
_GATES = ("integrity", "foreign_keys", "payloads", "ledger", "transcript",
          "database")
_UNSET = object()


class DrillError(RuntimeError):
    """Invalid input or infrastructure failure."""


class DrillMismatch(RuntimeError):
    """A backup/restore verification gate failed."""


def _uri_ro(path: str) -> str:
    return "file:%s?mode=ro" % urllib.parse.quote(os.path.abspath(path), safe="/")


def _connect_ro(path: str) -> sqlite3.Connection:
    return sqlite3.connect(_uri_ro(path), uri=True)


def _feed_value(h, value) -> None:
    """Length-prefixed, type-distinguishing canonical feed (NULL != '')."""
    if value is None:
        h.update(b"n;")
    elif isinstance(value, bool):
        h.update(b"b1;" if value else b"b0;")
    elif isinstance(value, int):
        h.update(b"i%d;" % value)
    elif isinstance(value, float):
        h.update(b"f" + repr(value).encode("utf-8") + b";")
    elif isinstance(value, str):
        data = value.encode("utf-8")
        h.update(b"s%d:" % len(data))
        h.update(data)
    elif isinstance(value, (bytes, bytearray, memoryview)):
        data = bytes(value)
        h.update(b"y%d:" % len(data))
        h.update(data)
    else:
        raise DrillError("unsupported SQLite value type: %s" % type(value).__name__)


class _HashReader:
    __slots__ = ("_fh", "_sha", "count")

    def __init__(self, fh):
        self._fh = fh
        self._sha = hashlib.sha256()
        self.count = 0

    def read(self, size: int = -1) -> bytes:
        data = self._fh.read(size)
        if data:
            self._sha.update(data)
            self.count += len(data)
        return data

    @property
    def hexdigest(self) -> str:
        return self._sha.hexdigest()


class _HashWriter:
    __slots__ = ("_fh", "_sha", "count")

    def __init__(self, fh):
        self._fh = fh
        self._sha = hashlib.sha256()
        self.count = 0

    def write(self, data) -> int:
        self._sha.update(data)
        self.count += len(data)
        return self._fh.write(data)

    def flush(self) -> None:
        self._fh.flush()

    @property
    def hexdigest(self) -> str:
        return self._sha.hexdigest()


_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


def _unlink_quiet(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _unlink_db_files(path: str) -> None:
    _unlink_quiet(path)
    for suffix in _SIDECAR_SUFFIXES:
        _unlink_quiet(path + suffix)


def _create_private(path: str, label: str) -> int:
    try:
        return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise DrillError("%s already exists" % label) from exc


def _open_exclusive(path: str, label: str):
    return os.fdopen(_create_private(path, label), "wb")


def _reject_existing_db_path(path: str, label: str) -> None:
    if os.path.lexists(path):
        raise DrillError("%s already exists" % label)
    for suffix in _SIDECAR_SUFFIXES:
        if os.path.lexists(path + suffix):
            raise DrillError("%s sidecar already exists: %s" % (label, suffix))


def take_snapshot(source_path: str, snapshot_path: str) -> None:
    """Copy *source_path* online (source read-only) to a standalone file."""
    if not os.path.isfile(source_path):
        raise DrillError("source database does not exist: %s" % source_path)
    _reject_existing_db_path(snapshot_path, "snapshot path")
    src = _connect_ro(source_path)
    created = False
    try:
        fd = _create_private(snapshot_path, "snapshot path")
        created = True
        os.close(fd)
        dst = sqlite3.connect(snapshot_path, isolation_level=None)
        try:
            try:
                src.backup(dst, pages=-1, sleep=0.01)
            except sqlite3.Error as exc:
                raise DrillError("online backup failed: %s" % exc) from exc
            try:
                row = dst.execute("PRAGMA journal_mode=DELETE").fetchone()
            except sqlite3.Error as exc:
                raise DrillError("normalizing snapshot failed: %s" % exc) from exc
            if not row or str(row[0]).lower() != "delete":
                raise DrillError("snapshot is not a single rollback-journal file")
        finally:
            dst.close()
        for suffix in _SIDECAR_SUFFIXES:
            if os.path.lexists(snapshot_path + suffix):
                raise DrillError("snapshot left a sidecar file: %s" % suffix)
        os.chmod(snapshot_path, 0o600)
    except BaseException:
        if created:
            _unlink_db_files(snapshot_path)
        raise
    finally:
        src.close()


def _write_manifest(path: str, meta: dict) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    prefix = os.path.basename(path) + "."
    fd, tmp = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(meta, fh, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        _unlink_quiet(tmp)
        raise


def _read_manifest(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            meta = json.load(fh)
    except OSError as exc:
        raise DrillError("manifest unreadable: %s" % type(exc).__name__) from exc
    except ValueError as exc:
        raise DrillMismatch("manifest unreadable: %s" % type(exc).__name__) from exc
    if not isinstance(meta, dict):
        raise DrillMismatch("manifest is not an object")
    required = {
        "format": str, "codec": str, "archive": str, "raw_bytes": int,
        "stored_bytes": int, "raw_sha256": str, "archive_sha256": str,
    }
    for key, typ in required.items():
        value = meta.get(key)
        if not isinstance(value, typ) or isinstance(value, bool):
            raise DrillMismatch("manifest field invalid: %s" % key)
    if meta["format"] != _FORMAT or meta["codec"] != "zstd":
        raise DrillMismatch("unsupported manifest format or codec")
    for key in ("raw_sha256", "archive_sha256"):
        value = meta[key]
        if len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
            raise DrillMismatch("manifest digest malformed")
    if meta["raw_bytes"] < 0 or meta["stored_bytes"] < 0:
        raise DrillMismatch("manifest size invalid")
    return meta


def compress_snapshot(snapshot_path: str, archive_path: str,
                      manifest_path: str, *, level: int = _DEFAULT_LEVEL) -> dict:
    try:
        level = int(level)
    except (TypeError, ValueError) as exc:
        raise DrillError("zstd level must be an integer") from exc
    if not 1 <= level <= 22:
        raise DrillError("zstd level must be between 1 and 22")
    if not os.path.isfile(snapshot_path):
        raise DrillError("snapshot database does not exist: %s" % snapshot_path)
    for suffix in _SIDECAR_SUFFIXES:
        if os.path.lexists(snapshot_path + suffix):
            raise DrillError("snapshot has a sidecar file: %s" % suffix)
    with open(snapshot_path, "rb") as fh:
        header = fh.read(100)
    if (len(header) >= 20 and header[:16] == b"SQLite format 3\x00"
            and (header[18] == 2 or header[19] == 2)):
        raise DrillError("snapshot is not a rollback-journal database")
    if os.path.lexists(archive_path):
        raise DrillError("archive path already exists")
    if os.path.lexists(manifest_path):
        raise DrillError("manifest path already exists")
    resolved = (os.path.realpath(snapshot_path), os.path.realpath(archive_path),
                os.path.realpath(manifest_path))
    if len(set(resolved)) != 3:
        raise DrillError("snapshot, archive and manifest paths must be distinct")
    cctx = zstandard.ZstdCompressor(level=level, write_checksum=True,
                                    write_content_size=True)
    archive_created = False
    try:
        with open(snapshot_path, "rb") as src:
            archive_fh = _open_exclusive(archive_path, "archive path")
            archive_created = True
            with archive_fh as dst:
                reader = _HashReader(src)
                writer = _HashWriter(dst)
                cctx.copy_stream(reader, writer)
    except zstandard.ZstdError as exc:
        if archive_created:
            _unlink_quiet(archive_path)
        raise DrillError("archive compression failed: %s"
                         % type(exc).__name__) from exc
    except BaseException:
        if archive_created:
            _unlink_quiet(archive_path)
        raise
    meta = {
        "format": _FORMAT,
        "codec": "zstd",
        "archive": os.path.basename(archive_path),
        "raw_bytes": reader.count,
        "stored_bytes": writer.count,
        "raw_sha256": reader.hexdigest,
        "archive_sha256": writer.hexdigest,
        "compression_ratio": (round(writer.count / reader.count, 6)
                              if reader.count else 0.0),
    }
    try:
        os.chmod(archive_path, 0o600)
        _write_manifest(manifest_path, meta)
    except BaseException:
        _unlink_quiet(archive_path)
        raise
    return meta


def restore_archive(archive_path: str, manifest_path: str,
                    dest_path: str) -> dict:
    meta = _read_manifest(manifest_path)
    if os.path.basename(archive_path) != meta["archive"]:
        raise DrillMismatch("archive name does not match manifest")
    _reject_existing_db_path(dest_path, "restore path")
    expected_raw = meta["raw_bytes"]
    total = 0
    hasher = hashlib.sha256()
    dest_created = False
    archive_size = 0
    try:
        with open(archive_path, "rb") as src:
            dst = _open_exclusive(dest_path, "restore path")
            dest_created = True
            with dst:
                archive_size = os.fstat(src.fileno()).st_size
                reader = _HashReader(src)
                dctx = zstandard.ZstdDecompressor()
                with dctx.stream_reader(reader, read_across_frames=False) as stream:
                    while True:
                        chunk = stream.read(_CHUNK)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > expected_raw:
                            raise DrillMismatch("restored size exceeds manifest")
                        hasher.update(chunk)
                        dst.write(chunk)
                archive_digest = reader.hexdigest
                consumed = reader.count
    except (DrillMismatch, DrillError):
        if dest_created:
            _unlink_quiet(dest_path)
        raise
    except OSError as exc:
        if dest_created:
            _unlink_quiet(dest_path)
        raise DrillError("archive restore I/O failed: %s"
                         % type(exc).__name__) from exc
    except zstandard.ZstdError as exc:
        if dest_created:
            _unlink_quiet(dest_path)
        raise DrillMismatch("archive restore failed: %s"
                            % type(exc).__name__) from exc
    except BaseException:
        if dest_created:
            _unlink_quiet(dest_path)
        raise
    checks = (
        (archive_digest == meta["archive_sha256"], "archive checksum mismatch"),
        (total == expected_raw, "restored size mismatch"),
        (hasher.hexdigest() == meta["raw_sha256"], "restored checksum mismatch"),
        (consumed == archive_size, "archive has unread trailing bytes"),
        (archive_size == meta["stored_bytes"],
         "archive size does not match manifest"),
    )
    for ok, message in checks:
        if not ok:
            _unlink_quiet(dest_path)
            raise DrillMismatch(message)
    os.chmod(dest_path, 0o600)
    return {"raw_bytes": total, "raw_sha256": hasher.hexdigest(),
            "archive_sha256": archive_digest, "stored_bytes": archive_size}


def _table_names(con: sqlite3.Connection) -> set:
    return {row[0] for row in
            con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _table_columns(con: sqlite3.Connection, table: str) -> list:
    quoted = table.replace('"', '""')
    return [row[1] for row in con.execute('PRAGMA table_info("%s")' % quoted)]


def _quote_columns(cols) -> str:
    return ", ".join('"%s"' % c.replace('"', '""') for c in cols)


def _order_sql(order_col: str) -> str:
    if order_col == "rowid":
        return "rowid"
    return '"%s"' % order_col.replace('"', '""')


def _ordered_table_digest(con: sqlite3.Connection, table: str,
                          preferred_order: str) -> dict:
    cols = _table_columns(con, table)
    if not cols:
        return None
    order_col = preferred_order if preferred_order in cols else "rowid"
    h = hashlib.sha256()
    h.update(("table-v1:" + table + "\0").encode("utf-8"))
    for col in cols:
        _feed_value(h, col)
    h.update(b"|")
    count = 0
    sql = "SELECT %s FROM \"%s\" ORDER BY %s" % (
        _quote_columns(cols), table, _order_sql(order_col))
    for row in con.execute(sql):
        for value in row:
            _feed_value(h, value)
        count += 1
    return {"rows": count, "digest": h.hexdigest()}


def _payload_fingerprint(con: sqlite3.Connection, batch_size: int,
                         names: set) -> tuple:
    has_payloads = "conv_payloads" in names
    has_refs = "conv_payload_refs" in names
    if not has_payloads and not has_refs:
        return False, {
            "schema": "absent", "ok": True, "payloads": 0, "refs": 0,
            "migrated_rows": 0, "unmigrated_rows": 0,
            "compressed_only_rows": 0, "orphan_payloads": 0, "digest": None,
        }
    if has_payloads != has_refs:
        raise DrillMismatch("payload schema incomplete")
    try:
        result = cp.verify_payloads(con, batch_size=batch_size)
    except cp.PayloadError as exc:
        raise DrillMismatch("payload integrity failed: %s"
                            % type(exc).__name__) from exc
    h = hashlib.sha256(b"payloads-v1\0")
    for row in con.execute(
            "SELECT digest, codec, raw_bytes, stored_bytes, payload "
            "FROM conv_payloads ORDER BY digest"):
        for value in row:
            _feed_value(h, value)
    h.update(b"|refs|")
    for row in con.execute(
            "SELECT conversation_id, seq, field, digest "
            "FROM conv_payload_refs "
            "ORDER BY conversation_id, seq, field"):
        for value in row:
            _feed_value(h, value)
    return True, {
        "schema": "present", "ok": True,
        "payloads": result["payloads"], "refs": result["refs"],
        "migrated_rows": result["migrated_rows"],
        "unmigrated_rows": result["unmigrated_rows"],
        "compressed_only_rows": result["compressed_only_rows"],
        "orphan_payloads": result["orphan_payloads"],
        "digest": h.hexdigest(),
    }


def _database_fingerprint(con: sqlite3.Connection, names: set) -> dict:
    schema = hashlib.sha256(b"schema-v1\0")
    schema_rows = con.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name").fetchall()
    for row in schema_rows:
        for value in row:
            _feed_value(schema, value)
        schema.update(b"|")
    tables = hashlib.sha256(b"tables-v1\0")
    table_count = 0
    rows_total = 0
    for table in sorted(names):
        if table in _SPECIALIZED_TABLES or table.startswith("sqlite_"):
            continue
        quoted = table.replace('"', '""')
        info = con.execute('PRAGMA table_info("%s")' % quoted).fetchall()
        cols = [row[1] for row in info]
        if not cols:
            continue
        pk = [row[1] for row in sorted(
            (row for row in info if row[5]), key=lambda row: row[5])]
        order = _quote_columns(pk) if pk else "rowid"
        tables.update(("table-v1:" + table + "\0").encode("utf-8"))
        for col in cols:
            _feed_value(tables, col)
        tables.update(b"|")
        sql = "SELECT %s FROM \"%s\" ORDER BY %s" % (
            _quote_columns(cols), quoted, order)
        try:
            cursor = con.execute(sql)
        except sqlite3.OperationalError:
            sql = "SELECT %s FROM \"%s\" ORDER BY %s" % (
                _quote_columns(cols), quoted, _quote_columns(cols))
            cursor = con.execute(sql)
        count = 0
        for row in cursor:
            for value in row:
                _feed_value(tables, value)
            count += 1
        rows_total += count
        table_count += 1
    return {
        "schema_digest": schema.hexdigest(),
        "digest": tables.hexdigest(),
        "tables": table_count,
        "rows": rows_total,
    }


def _ledger_fingerprint(con: sqlite3.Connection) -> dict:
    cols = _table_columns(con, "requests")
    if not cols:
        raise DrillError("required table missing: requests")
    idx = {name: i for i, name in enumerate(cols)}
    order_col = "id" if "id" in idx else "rowid"
    h = hashlib.sha256(b"ledger-v1\0")
    for col in cols:
        _feed_value(h, col)
    rows = 0
    total_cost = 0.0 if "cost" in idx else None
    prompt = 0 if "prompt_tokens" in idx else None
    completion = 0 if "completion_tokens" in idx else None
    successful = 0 if "success" in idx else None
    failed = 0 if "success" in idx else None
    sql = "SELECT %s FROM \"requests\" ORDER BY %s" % (
        _quote_columns(cols), _order_sql(order_col))
    for row in con.execute(sql):
        for value in row:
            _feed_value(h, value)
        rows += 1
        if total_cost is not None:
            value = row[idx["cost"]]
            total_cost += float(value) if value is not None else 0.0
        if prompt is not None:
            value = row[idx["prompt_tokens"]]
            prompt += int(value) if value is not None else 0
        if completion is not None:
            value = row[idx["completion_tokens"]]
            completion += int(value) if value is not None else 0
        if successful is not None:
            value = row[idx["success"]]
            if value == 1:
                successful += 1
            elif value == 0:
                failed += 1
    return {
        "rows": rows, "digest": h.hexdigest(), "total_cost": total_cost,
        "prompt_tokens": prompt, "completion_tokens": completion,
        "successful": successful, "failed": failed,
    }


def _transcript_fingerprint(con: sqlite3.Connection, batch_size: int,
                            payload_present: bool, names: set) -> dict:
    cols = _table_columns(con, "conv_messages")
    if not cols:
        raise DrillError("required table missing: conv_messages")
    required = ("conversation_id", "seq", "content", "tool_calls", "reasoning")
    missing = [c for c in required if c not in cols]
    if missing:
        raise DrillError("conv_messages missing columns: %s"
                         % ", ".join(missing))
    selected = [c for c in _TRANSCRIPT_FIELDS if c in cols]
    h = hashlib.sha256(b"transcript-v1\0")
    for col in selected:
        _feed_value(h, col)
    h.update(b"|")
    conversations = 0
    rows_total = 0

    def emit(cid, chunk) -> int:
        if not chunk:
            return 0
        if payload_present:
            try:
                decoded = cp.decode_message_rows(con, cid, chunk)
            except cp.PayloadError as exc:
                raise DrillMismatch("payload integrity failed: %s"
                                    % type(exc).__name__) from exc
        else:
            decoded = chunk
        for row in decoded:
            for col in selected:
                _feed_value(h, row.get(col))
        return len(decoded)

    sql = ("SELECT conversation_id, %s FROM conv_messages "
           "ORDER BY conversation_id, seq" % _quote_columns(selected))
    previous = _UNSET
    opened = False
    chunk = []
    for row in con.execute(sql):
        cid = row[0]
        if opened and cid != previous:
            rows_total += emit(previous, chunk)
            chunk = []
            h.update(b"E")
            opened = False
        if not opened:
            h.update(b"C")
            _feed_value(h, cid)
            opened = True
            previous = cid
            conversations += 1
        item = {"conversation_id": cid}
        for i, col in enumerate(selected, start=1):
            item[col] = row[i]
        chunk.append(item)
        if len(chunk) >= batch_size:
            rows_total += emit(cid, chunk)
            chunk = []
    if opened:
        rows_total += emit(previous, chunk)
        h.update(b"E")
    rollups = None
    if "conversations" in names:
        rollups = _ordered_table_digest(con, "conversations", "conversation_id")
    return {"conversations": conversations, "rows": rows_total,
            "digest": h.hexdigest(), "rollups": rollups}


def fingerprint_db(path: str, *, batch_size: int = _DEFAULT_BATCH) -> dict:
    try:
        batch_size = int(batch_size)
    except (TypeError, ValueError) as exc:
        raise DrillError("batch_size must be an integer") from exc
    if batch_size < 1:
        raise DrillError("batch_size must be >= 1")
    con = _connect_ro(path)
    try:
        names = _table_names(con)
        if "requests" not in names:
            raise DrillError("required table missing: requests")
        if "conv_messages" not in names:
            raise DrillError("required table missing: conv_messages")
        integrity_rows = con.execute("PRAGMA integrity_check").fetchall()
        integrity_ok = (len(integrity_rows) == 1
                        and integrity_rows[0][0] == "ok")
        integrity = {"ok": integrity_ok,
                     "errors": 0 if integrity_ok else len(integrity_rows)}
        fk_rows = con.execute("PRAGMA foreign_key_check").fetchall()
        foreign_keys = {"ok": not fk_rows, "violations": len(fk_rows)}
        payload_present, payloads = _payload_fingerprint(
            con, batch_size, names)
        ledger = _ledger_fingerprint(con)
        transcript = _transcript_fingerprint(
            con, batch_size, payload_present, names)
        database = _database_fingerprint(con, names)
        return {
            "integrity": integrity, "foreign_keys": foreign_keys,
            "payloads": payloads, "ledger": ledger, "transcript": transcript,
            "database": database,
        }
    finally:
        con.close()


def verify_pair(snapshot_path: str, restored_path: str, *,
                batch_size: int = _DEFAULT_BATCH) -> dict:
    try:
        expected = fingerprint_db(snapshot_path, batch_size=batch_size)
    except sqlite3.DatabaseError as exc:
        raise DrillMismatch("sqlite verification failed: %s"
                            % type(exc).__name__) from exc
    try:
        actual = fingerprint_db(restored_path, batch_size=batch_size)
    except DrillError as exc:
        raise DrillMismatch("restored database invalid: %s" % exc) from exc
    except sqlite3.DatabaseError as exc:
        raise DrillMismatch("sqlite verification failed: %s"
                            % type(exc).__name__) from exc
    for label, fp in (("snapshot", expected), ("restored", actual)):
        if not fp["integrity"]["ok"]:
            raise DrillMismatch("%s integrity_check failed" % label)
        if not fp["foreign_keys"]["ok"]:
            raise DrillMismatch("%s foreign_key_check failed" % label)
    mismatched = [gate for gate in _GATES if expected[gate] != actual[gate]]
    if mismatched:
        raise DrillMismatch("restore verification failed: %s"
                            % ", ".join(mismatched))
    return {
        "integrity": actual["integrity"],
        "foreign_keys": actual["foreign_keys"],
        "payloads": actual["payloads"],
        "ledger": {"ok": True, **actual["ledger"]},
        "transcript": {"ok": True, **actual["transcript"]},
        "database": {"ok": True, **actual["database"]},
    }


def run_drill(db_path: str, *, work_dir: str = None, keep: bool = False,
              level: int = _DEFAULT_LEVEL,
              batch_size: int = _DEFAULT_BATCH) -> dict:
    t0 = time.time()
    try:
        batch_size = int(batch_size)
    except (TypeError, ValueError) as exc:
        raise DrillError("batch_size must be an integer") from exc
    if batch_size < 1:
        raise DrillError("batch_size must be >= 1")
    source = os.path.abspath(db_path)
    if not os.path.isfile(source):
        raise DrillError("source database does not exist: %s" % source)
    parent = os.path.abspath(work_dir) if work_dir else None
    if parent:
        if os.path.exists(parent) and not os.path.isdir(parent):
            raise DrillError("work-dir is not a directory")
        os.makedirs(parent, mode=0o700, exist_ok=True)
    root = tempfile.mkdtemp(prefix="lcp-sqlite-drill-", dir=parent)
    os.chmod(root, 0o700)
    try:
        source_dir = os.path.join(root, "snapshot")
        archive_dir = os.path.join(root, "archive")
        restore_dir = os.path.join(root, "restore")
        for directory in (source_dir, archive_dir, restore_dir):
            os.makedirs(directory, mode=0o700)
        snapshot_path = os.path.join(source_dir, "snapshot.db")
        archive_path = os.path.join(archive_dir, "backup.db.zst")
        manifest_path = os.path.join(archive_dir, "backup.manifest.json")
        restored_path = os.path.join(restore_dir, "restored.db")
        take_snapshot(source, snapshot_path)
        backup = compress_snapshot(
            snapshot_path, archive_path, manifest_path, level=level)
        restore_archive(archive_path, manifest_path, restored_path)
        checks = verify_pair(snapshot_path, restored_path,
                             batch_size=batch_size)
        report = {
            "status": "ok",
            "checks": checks,
            "backup": {
                "raw_bytes": backup["raw_bytes"],
                "stored_bytes": backup["stored_bytes"],
                "compression_ratio": backup["compression_ratio"],
                "raw_sha256": backup["raw_sha256"],
                "archive_sha256": backup["archive_sha256"],
            },
            "elapsed_s": round(time.time() - t0, 3),
        }
        if keep:
            report["work_dir"] = root
        return report
    finally:
        if not keep:
            active_error = sys.exc_info()[0]
            try:
                shutil.rmtree(root)
            except OSError as exc:
                if active_error is None:
                    raise DrillError(
                        "could not remove drill workspace: %s"
                        % type(exc).__name__) from exc


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(1, "%s: error: %s\n" % (self.prog, message))


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(
        description="Offline isolated compressed SQLite backup/restore drill")
    parser.add_argument("--db", required=True,
                        help="source SQLite database (opened read-only)")
    parser.add_argument("--work-dir", default=None,
                        help="parent directory for the isolated workspace")
    parser.add_argument("--keep-workdir", action="store_true",
                        help="keep the isolated workspace after the run")
    parser.add_argument("--level", type=int, default=_DEFAULT_LEVEL,
                        help="zstd compression level (1-22)")
    parser.add_argument("--batch-size", type=int, default=_DEFAULT_BATCH,
                        help="batch size for payload/transcript scans")
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        report = run_drill(
            args.db, work_dir=args.work_dir, keep=args.keep_workdir,
            level=args.level, batch_size=args.batch_size)
        code = 0
    except DrillMismatch as exc:
        report = {"status": "error", "error": str(exc)}
        code = 2
    except (DrillError, OSError, sqlite3.Error,
            zstandard.ZstdError) as exc:
        report = {"status": "error",
                  "error": "%s: %s" % (type(exc).__name__, exc)}
        code = 1
    print(json.dumps(report, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
