#!/usr/bin/env python3
"""Remove replayed historical duplicate occurrences without dropping genuine repeats.

Inputs are opened read-only.  The output is a private SQLite backup of the
current database with ``conv_messages`` / ``conv_payload_refs`` rewritten for
replay-clean conversations.  Rows captured at or after ``--preserve-since`` are
copied untouched.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from collections import Counter, defaultdict

try:
    import zstandard
except ImportError:  # pragma: no cover - container supplies zstandard
    zstandard = None

FIELDS = ("content", "tool_calls", "reasoning")
ROW_COLS = ("id", "seq", "role", "content", "content_len", "truncated",
            "tool_name", "tool_call_id", "tool_calls", "reasoning", "ts",
            "active", "compacted", "msg_hash", "origin")


def _connect_ro(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _decode(con: sqlite3.Connection, codec: str, raw_bytes: int,
            stored_bytes: int, blob: bytes, digest: str, cache: dict) -> str:
    if digest in cache:
        return cache[digest]
    if codec == "zstd":
        if zstandard is None:
            raise RuntimeError("zstandard is required for compressed payloads")
        raw = zstandard.decompress(bytes(blob), max_output_size=raw_bytes)
    else:
        raw = bytes(blob)
    if len(raw) != raw_bytes or hashlib.sha256(raw).hexdigest() != digest:
        raise RuntimeError(f"payload verification failed for {digest}")
    value = raw.decode("utf-8")
    cache[digest] = value
    return value


def _payload(con: sqlite3.Connection, digest: str | None, cache: dict):
    if digest is None:
        return None
    row = con.execute(
        "SELECT codec, raw_bytes, stored_bytes, payload FROM conv_payloads "
        "WHERE digest=?", (digest,)).fetchone()
    if row is None:
        raise RuntimeError(f"missing payload {digest}")
    return _decode(con, row[0], row[1], row[2], row[3], digest, cache)


def _canonical_tool_calls(value):
    if value is None:
        return None, []
    parsed = json.loads(value)
    if not isinstance(parsed, list):
        raise RuntimeError("tool_calls is not a list")
    ids = []
    normalized = []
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
        normalized.append({
            "id": item.get("id"),
            "type": item.get("type") or "function",
            "function": {"name": fn.get("name") or item.get("name"),
                         "arguments": args},
        })
        if item.get("id"):
            ids.append(str(item["id"]))
    return json.dumps(normalized, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")), ids


def _row_identity(con: sqlite3.Connection, cid: str, row: sqlite3.Row,
                  refs: dict[int, dict], cache: dict):
    seq = row["seq"]
    r = refs.get(seq)
    if r is not None:
        content_d = r.get("content")
        calls_d = r.get("tool_calls")
        reason_d = r.get("reasoning")
        calls = _payload(con, calls_d, cache)
    else:
        content = row["content"]
        calls = row["tool_calls"]
        reasoning = row["reasoning"]
        content_d = hashlib.sha256(content.encode()).hexdigest() if content is not None else None
        reason_d = hashlib.sha256(reasoning.encode()).hexdigest() if reasoning is not None else None
        calls_d = None
    canonical_calls, call_ids = _canonical_tool_calls(calls)
    if canonical_calls is not None and calls_d is not None:
        calls_d = hashlib.sha256(canonical_calls.encode()).hexdigest()
    elif r is None:
        calls_d = (hashlib.sha256(canonical_calls.encode()).hexdigest()
                   if canonical_calls is not None else None)
    key = (
        row["role"] or "",
        row["tool_name"] or "",
        row["tool_call_id"] or "",
        content_d or "",
        calls_d or "",
        reason_d or "",
    )
    return key, call_ids


def _sync_sequence(con: sqlite3.Connection) -> None:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
    ).fetchone()
    if not row:
        return
    con.execute("DELETE FROM sqlite_sequence WHERE name='conv_messages'")
    mx = con.execute("SELECT COALESCE(MAX(id),0) FROM conv_messages").fetchone()[0]
    if mx:
        con.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('conv_messages',?)", (mx,))
    con.commit()


def _copy_backup(src_path: str, dst_path: str) -> None:
    src = _connect_ro(src_path)
    try:
        dst = sqlite3.connect(dst_path)
        try:
            src.backup(dst, pages=4096)
        finally:
            dst.close()
    finally:
        src.close()


def cleanup(con: sqlite3.Connection, *, preserve_since: str | None = None) -> dict:
    cache: dict[str, str] = {}
    conv_ids = [r[0] for r in con.execute(
        "SELECT conversation_id FROM conv_messages GROUP BY conversation_id ORDER BY conversation_id")]
    stats = Counter()
    reason_counts = Counter()
    replay_convs = Counter()
    for cid in conv_ids:
        rows = con.execute(
            "SELECT " + ", ".join(ROW_COLS) +
            " FROM conv_messages WHERE conversation_id=? ORDER BY seq", (cid,)).fetchall()
        refs_rows = con.execute(
            "SELECT seq, field, digest FROM conv_payload_refs WHERE conversation_id=?",
            (cid,)).fetchall()
        refs: dict[int, dict] = defaultdict(dict)
        for seq, field, digest in refs_rows:
            refs[seq][field] = digest

        identities = {}
        batches = []
        cur = []
        cur_ts = object()
        for row in rows:
            ts = row["ts"]
            if not cur or ts == cur_ts:
                cur.append(row)
            else:
                batches.append(cur)
                cur = [row]
            cur_ts = ts
        if cur:
            batches.append(cur)

        for row in rows:
            key, ids = _row_identity(con, cid, row, refs, cache)
            identities[row["seq"]] = (key, ids)

        seen_keys: set = set()
        seen_assistant_ids: set[str] = set()
        seen_tool_ids: set[str] = set()
        kept = []
        replay_batch_count = 0

        for batch in batches:
            batch_meta = []
            dup_keys = 0
            dup_tool = False
            for row in batch:
                key, call_ids = identities[row["seq"]]
                if key in seen_keys:
                    dup_keys += 1
                if row["role"] == "assistant":
                    if call_ids and all(cid_ in seen_assistant_ids for cid_ in call_ids):
                        dup_tool = True
                elif row["role"] == "tool" and row["tool_call_id"]:
                    if row["tool_call_id"] in seen_tool_ids:
                        dup_tool = True
                batch_meta.append((row, key, call_ids))

            is_replay = bool(
                dup_tool
                or (len(batch) >= 8 and dup_keys / max(1, len(batch)) >= 0.30)
            )
            if is_replay:
                replay_batch_count += 1
                stats["replay_batches"] += 1

            for row, key, call_ids in batch_meta:
                post_cutoff = bool(preserve_since and row["ts"] and row["ts"] >= preserve_since)
                reason = None
                if not post_cutoff:
                    if row["role"] == "assistant" and call_ids and all(
                            c in seen_assistant_ids for c in call_ids):
                        reason = "duplicate_tool_call"
                    elif row["role"] == "tool" and row["tool_call_id"] and \
                            row["tool_call_id"] in seen_tool_ids:
                        reason = "duplicate_tool_result"
                    elif is_replay and key in seen_keys:
                        reason = "replay_duplicate"
                if reason is not None:
                    stats["dropped"] += 1
                    reason_counts[reason] += 1
                    continue
                kept.append((row, key, call_ids))
                seen_keys.add(key)
                if row["role"] == "assistant":
                    seen_assistant_ids.update(call_ids)
                elif row["role"] == "tool" and row["tool_call_id"]:
                    seen_tool_ids.add(row["tool_call_id"])

            if is_replay and len(kept) < len(rows):
                replay_convs[cid] += 1

        if len(kept) == len(rows):
            stats["unchanged_conversations"] += 1
            continue
        stats["changed_conversations"] += 1
        stats["rows_before"] += len(rows)
        stats["rows_after"] += len(kept)

        # Rewrite rows with dense sequence numbers; preserve every kept row's
        # original id and payload references.
        con.execute("DELETE FROM conv_messages WHERE conversation_id=?", (cid,))
        con.execute("DELETE FROM conv_payload_refs WHERE conversation_id=?", (cid,))
        cols_sql = "conversation_id, " + ", ".join(ROW_COLS)
        placeholders = ", ".join("?" for _ in range(len(ROW_COLS) + 1))
        for new_seq, (row, key, call_ids) in enumerate(kept):
            vals = [cid] + [row[c] for c in ROW_COLS]
            vals[2] = new_seq  # seq
            con.execute(
                "INSERT INTO conv_messages (" + cols_sql + ") VALUES (" +
                placeholders + ")", vals)
            if row["seq"] in refs:
                rmap = refs[row["seq"]]
                for field in FIELDS:
                    con.execute(
                        "INSERT INTO conv_payload_refs "
                        "(conversation_id, seq, field, digest) VALUES (?,?,?,?)",
                        (cid, new_seq, field, rmap.get(field)))

        # Recompute rollups from the cleaned messages.
        total = len(kept)
        active = sum(1 for r, _, _ in kept if r["active"] == 1)
        tools = sum(1 for r, _, _ in kept if r["role"] == "tool")
        first_ts = min((r["ts"] for r, _, _ in kept if r["ts"]), default=None)
        last_ts = max((r["ts"] for r, _, _ in kept if r["ts"]), default=None)
        con.execute(
            "UPDATE conversations SET message_count=?, active_message_count=?, "
            "tool_call_count=?, first_seen=COALESCE(?,first_seen), "
            "last_seen=COALESCE(?,last_seen) WHERE conversation_id=?",
            (total, active, tools, first_ts, last_ts, cid))
        con.commit()

    _sync_sequence(con)
    return {
        "changed_conversations": stats["changed_conversations"],
        "unchanged_conversations": stats["unchanged_conversations"],
        "rows_before": stats["rows_before"],
        "rows_after": stats["rows_after"],
        "dropped": stats["dropped"],
        "replay_batches": stats["replay_batches"],
        "drop_reasons": dict(reason_counts),
        "replay_conversations": len(replay_convs),
    }


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", required=True)
    p.add_argument("--output", required=True)
    p.add_argument("--preserve-since", default=None)
    p.add_argument("--overwrite", action="store_true")
    args = p.parse_args(argv)
    if os.path.exists(args.output) and not args.overwrite:
        print("output exists; use --overwrite", file=sys.stderr)
        return 2
    tmp = args.output + f".tmp.{os.getpid()}"
    t0 = time.time()
    try:
        if os.path.exists(tmp):
            os.unlink(tmp)
        _copy_backup(args.db, tmp)
        con = sqlite3.connect(tmp)
        con.row_factory = sqlite3.Row
        try:
            stats = cleanup(con, preserve_since=args.preserve_since)
            check = con.execute("PRAGMA quick_check(1)").fetchone()[0]
            fk = con.execute("PRAGMA foreign_key_check").fetchall()
            stats["quick_check"] = check
            stats["foreign_key_violations"] = len(fk)
            stats["elapsed_s"] = round(time.time() - t0, 1)
            con.commit()
            con.close()
        finally:
            try:
                con.close()
            except Exception:
                pass
        os.replace(tmp, args.output)
        print(json.dumps(stats, sort_keys=True))
        return 0
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}), file=sys.stderr)
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
