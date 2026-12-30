#!/usr/bin/env python3
"""Recover full ordered conversation occurrences from a pre-compaction DB.

Both inputs are opened read-only.  The output is a private copy of --current
whose conv_messages are rebuilt as:

    restored conv_messages (all rows, original order, duplicates preserved)
    + current conv_messages with id > --boundary-id (original order)

The concatenation is renumbered densely per conversation.  All other tables are
copied untouched from --current; conversation rollups are recomputed from the
recovered messages.  No transcript text is ever written to the report.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from collections import Counter

# columns copied for every occurrence (id/seq are regenerated)
MATCH_COLS = (
    "conversation_id", "role", "content", "content_len", "truncated",
    "tool_name", "tool_call_id", "tool_calls", "reasoning", "ts",
    "active", "compacted", "msg_hash", "origin",
)


def _connect_ro(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _table_cols(con: sqlite3.Connection, schema: str, table: str) -> list[str]:
    return [r[1] for r in con.execute(f"PRAGMA {schema}.table_info({table})")]


def _hash_key(conversation_id: str, msg_hash: str) -> str:
    return f"{conversation_id}\x00{msg_hash}"


def _counts_by_key(con: sqlite3.Connection, *, where: str = "",
                   params: tuple = ()) -> Counter:
    sql = ("SELECT conversation_id, msg_hash, COUNT(*) FROM conv_messages "
           + ("WHERE " + where + " " if where else "")
           + "GROUP BY conversation_id, msg_hash")
    out: Counter = Counter()
    for cid, mh, n in con.execute(sql, params):
        out[_hash_key(cid or "", mh or "")] = n
    return out


def _backup_private(src_path: str, dst_path: str) -> None:
    src = _connect_ro(src_path)
    try:
        dst = sqlite3.connect(dst_path)
        try:
            src.backup(dst, pages=4096)
        finally:
            dst.close()
    finally:
        src.close()


def _row_mapping(cols_out: list[str], src_cols: list[str]) -> list[str]:
    return [c if c in src_cols else "" for c in cols_out]


def _copy_messages(out: sqlite3.Connection, restored_path: str,
                   current_path: str, boundary_id: int) -> dict:
    out_cols = _table_cols(out, "main", "conv_messages")
    if "id" not in out_cols or "seq" not in out_cols:
        raise RuntimeError("conv_messages is missing id/seq")
    copy_cols = [c for c in out_cols if c not in ("id", "seq")]
    restored = _connect_ro(restored_path)
    current = _connect_ro(current_path)
    try:
        restored_cols = _table_cols(restored, "main", "conv_messages")
        current_cols = _table_cols(current, "main", "conv_messages")
        if any(c not in restored_cols for c in MATCH_COLS):
            raise RuntimeError("restored DB is missing expected conv_messages columns")
        if any(c not in current_cols for c in MATCH_COLS):
            raise RuntimeError("current DB is missing expected conv_messages columns")

        # Fatal gate: every compact baseline row (id <= boundary) must exist in
        # restored history, using conversation_id + msg_hash counts as the
        # omission detector.  The hash is written by the stored-message layer;
        # candidate restoration itself copies full rows verbatim.
        restored_counts = _counts_by_key(restored)
        baseline_counts = _counts_by_key(current, where="id <= ?",
                                         params=(boundary_id,))
        missing = []
        for key, need in baseline_counts.items():
            if restored_counts.get(key, 0) < need:
                missing.append({"key_hash": hashlib.sha256(
                    key.encode("utf-8")).hexdigest()[:16],
                    "baseline": need,
                    "restored": restored_counts.get(key, 0)})
        if missing:
            raise RuntimeError(
                f"{len(missing)} baseline key(s) missing from restored history")

        restored_ids = [r[0] for r in restored.execute(
            "SELECT conversation_id FROM conv_messages GROUP BY conversation_id")]
        post_ids = [r[0] for r in current.execute(
            "SELECT conversation_id FROM conv_messages WHERE id > ? "
            "GROUP BY conversation_id", (boundary_id,))]
        conv_ids = sorted(set(restored_ids) | set(post_ids),
                          key=lambda x: (x is None, x or ""))
        out.execute("DELETE FROM conv_messages")
        insert_sql = ("INSERT INTO conv_messages (id, seq, "
                      + ", ".join(copy_cols) + ") VALUES ("
                      + ", ".join(["?"] * (len(copy_cols) + 2)) + ")")
        # Map source row names to output column order (both use full schema).
        sel_restored = "SELECT seq, " + ", ".join(copy_cols) + \
            " FROM conv_messages WHERE conversation_id IS ? ORDER BY seq"
        sel_post = ("SELECT seq, " + ", ".join(copy_cols) +
                    " FROM conv_messages WHERE conversation_id IS ? AND id > ? "
                    "ORDER BY seq")
        next_id = 0
        copied_restored = 0
        copied_post = 0
        batch = []
        for cid in conv_ids:
            seq = 0
            for src, sql, args, counter in (
                (restored, sel_restored, (cid,), "restored"),
                (current, sel_post, (cid, boundary_id), "post"),
            ):
                cur = src.execute(sql, args)
                while True:
                    rows = cur.fetchmany(1000)
                    if not rows:
                        break
                    for r in rows:
                        vals = [next_id, seq] + [r[c] for c in copy_cols]
                        batch.append(vals)
                        next_id += 1
                        seq += 1
                        if counter == "restored":
                            copied_restored += 1
                        else:
                            copied_post += 1
                        if len(batch) >= 1000:
                            out.executemany(insert_sql, batch)
                            batch = []
        if batch:
            out.executemany(insert_sql, batch)
        out.commit()
        return {
            "restored_rows": copied_restored,
            "post_rows": copied_post,
            "candidate_rows": copied_restored + copied_post,
            "restored_conversations": len(restored_ids),
            "post_conversations": len(post_ids),
            "baseline_rows": sum(baseline_counts.values()),
            "baseline_keys": len(baseline_counts),
            "restored_keys": len(restored_counts),
            "duplicate_restored_groups": sum(
                1 for n in restored_counts.values() if n > 1),
        }
    finally:
        restored.close()
        current.close()


def _recount(out: sqlite3.Connection) -> int:
    rows = out.execute(
        "SELECT conversation_id, COUNT(*), "
        "SUM(CASE WHEN active=1 THEN 1 ELSE 0 END), "
        "SUM(CASE WHEN role='tool' THEN 1 ELSE 0 END), "
        "MIN(ts), MAX(ts) "
        "FROM conv_messages GROUP BY conversation_id").fetchall()
    updated = 0
    for cid, total, active, tools, first_ts, last_ts in rows:
        sets = ["message_count=?", "active_message_count=?", "tool_call_count=?"]
        args: list = [total, active or 0, tools or 0]
        if first_ts is not None:
            sets.append("first_seen=CASE WHEN first_seen IS NULL OR ? < first_seen "
                        "THEN ? ELSE first_seen END")
            args += [first_ts, first_ts]
        if last_ts is not None:
            sets.append("last_seen=CASE WHEN last_seen IS NULL OR ? > last_seen "
                        "THEN ? ELSE last_seen END")
            args += [last_ts, last_ts]
        args.append(cid)
        out.execute("UPDATE conversations SET " + ", ".join(sets) +
                    " WHERE conversation_id=?", args)
        updated += 1
    out.commit()
    return updated


def _sync_sequence(out: sqlite3.Connection) -> None:
    exists = out.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
    ).fetchone()
    if not exists:
        return
    has_auto = out.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conv_messages'"
    ).fetchone()
    if not has_auto:
        return
    # sqlite_sequence has no unique constraint on name; replace explicitly.
    out.execute("DELETE FROM sqlite_sequence WHERE name='conv_messages'")
    row = out.execute("SELECT COALESCE(MAX(id),0) FROM conv_messages").fetchone()
    out.execute("INSERT INTO sqlite_sequence(name, seq) VALUES('conv_messages', ?)",
                (row[0],))
    out.commit()


def _verify(out: sqlite3.Connection, restored_path: str,
            current_path: str, boundary_id: int) -> dict:
    quick = out.execute("PRAGMA quick_check(1)").fetchone()
    fk = out.execute("PRAGMA foreign_key_check").fetchall()
    restored = _connect_ro(restored_path)
    current = _connect_ro(current_path)
    try:
        restored_n = restored.execute("SELECT COUNT(*) FROM conv_messages").fetchone()[0]
        post_n = current.execute(
            "SELECT COUNT(*) FROM conv_messages WHERE id > ?",
            (boundary_id,)).fetchone()[0]
        cand_n = out.execute("SELECT COUNT(*) FROM conv_messages").fetchone()[0]
        # Per-conversation exact counts must match concatenation sizes.
        restored_by_cid = dict(restored.execute(
            "SELECT conversation_id, COUNT(*) FROM conv_messages "
            "GROUP BY conversation_id").fetchall())
        post_by_cid = dict(current.execute(
            "SELECT conversation_id, COUNT(*) FROM conv_messages WHERE id > ? "
            "GROUP BY conversation_id", (boundary_id,)).fetchall())
        cand_by_cid = dict(out.execute(
            "SELECT conversation_id, COUNT(*) FROM conv_messages "
            "GROUP BY conversation_id").fetchall())
        mismatches = []
        for cid in set(restored_by_cid) | set(post_by_cid) | set(cand_by_cid):
            want = restored_by_cid.get(cid, 0) + post_by_cid.get(cid, 0)
            if cand_by_cid.get(cid, 0) != want:
                mismatches.append({"conversation_hash": hashlib.sha256(
                    (cid or "").encode()).hexdigest()[:16],
                    "want": want, "got": cand_by_cid.get(cid, 0)})
        if mismatches:
            raise RuntimeError(f"count mismatch in {len(mismatches)} conversations")
        # Every conversation id must have metadata copied from current.
        missing_conv = out.execute(
            "SELECT COUNT(*) FROM (SELECT DISTINCT conversation_id FROM conv_messages) m "
            "LEFT JOIN conversations c ON c.conversation_id=m.conversation_id "
            "WHERE c.conversation_id IS NULL").fetchone()[0]
        if missing_conv:
            raise RuntimeError(f"{missing_conv} conversation(s) lack metadata rows")
        return {
            "quick_check": "ok" if quick and quick[0] == "ok" else str(quick),
            "foreign_key_violations": len(fk),
            "restored_rows": restored_n,
            "post_rows": post_n,
            "candidate_rows": cand_n,
            "expected_candidate_rows": restored_n + post_n,
            "conversation_count_mismatches": len(mismatches),
            "missing_conversation_metadata": missing_conv,
        }
    finally:
        restored.close()
        current.close()


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--restored", required=True)
    p.add_argument("--current", required=True)
    p.add_argument("--output", required=True)
    p.add_argument("--boundary-id", required=True, type=int)
    p.add_argument("--report")
    p.add_argument("--overwrite", action="store_true")
    args = p.parse_args(argv)

    t0 = time.time()
    if args.output and os.path.exists(args.output) and not args.overwrite:
        print(json.dumps({"status": "error", "error": "output exists; use --overwrite"}))
        return 1
    tmp = args.output + f".tmp.{os.getpid()}"
    try:
        if os.path.exists(tmp):
            os.unlink(tmp)
        _backup_private(args.current, tmp)
        out = sqlite3.connect(tmp)
        try:
            stats = _copy_messages(out, args.restored, args.current,
                                   args.boundary_id)
            stats["conversations_recounted"] = _recount(out)
            _sync_sequence(out)
            stats.update(_verify(out, args.restored, args.current,
                                 args.boundary_id))
            stats["boundary_id"] = args.boundary_id
            stats["output_sha256_preupload"] = None
            stats["status"] = "ok"
            stats["elapsed_s"] = round(time.time() - t0, 1)
            report = {
                "status": "ok",
                "elapsed_s": stats["elapsed_s"],
                "boundary_id": args.boundary_id,
                **{k: v for k, v in stats.items() if k not in ("status",)},
            }
            out.close()
        finally:
            try:
                out.close()
            except Exception:
                pass
        os.replace(tmp, args.output)
        if args.report:
            with open(args.report, "w", encoding="utf-8") as fh:
                json.dump(report, fh, indent=2, sort_keys=True)
        print(json.dumps(report, sort_keys=True))
        return 0
    except Exception as exc:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except Exception:
            pass
        report = {"status": "error", "boundary_id": args.boundary_id,
                  "error": str(exc), "elapsed_s": round(time.time() - t0, 1)}
        if args.report:
            try:
                with open(args.report, "w", encoding="utf-8") as fh:
                    json.dump(report, fh, indent=2, sort_keys=True)
            except Exception:
                pass
        print(json.dumps(report, sort_keys=True))
        return 2 if "missing from restored" in str(exc) or "count mismatch" in str(exc) else 1


if __name__ == "__main__":
    raise SystemExit(main())
