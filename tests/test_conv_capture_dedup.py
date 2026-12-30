"""Unit tests for multiset dedup in the transcript capture path.

The regression these pin: a client that COMPACTS its history used to have the whole
post-compaction history appended again on every request.
"""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, "/your/data/docker-apps/simple-lcp")

from src.api import conv_store


@pytest.fixture()
def store(tmp_path, monkeypatch):
    db = tmp_path / "costs.db"
    monkeypatch.setattr(conv_store, "db_path", lambda: str(db))
    conv_store.ensure_store()
    return str(db)


def _rows(db, cid):
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(
            "SELECT seq, role, content, tool_call_id, tool_calls, reasoning, msg_hash "
            "FROM conv_messages "
            "WHERE conversation_id=? ORDER BY seq", (cid,))]
    finally:
        con.close()


def _msg(role, content, **kw):
    d = {"role": role, "content": content}
    d.update(kw)
    return d


def test_reimport_of_identical_list_writes_nothing(store):
    cid = "c1"
    history = [_msg("user", "a"), _msg("assistant", "b")]
    assert conv_store.append_messages(cid, history, origin="capture") == 2
    assert conv_store.append_messages(cid, history, origin="capture") == 0
    assert len(_rows(store, cid)) == 2


def test_compacted_history_is_not_reappended(store):
    """The regression: the client drops its middle, then sends the shortened list."""
    cid = "c2"
    full = [_msg("user", "u1"), _msg("assistant", "a1"),
            _msg("user", "u2"), _msg("assistant", "a2"),
            _msg("user", "u3"), _msg("assistant", "a3")]
    assert conv_store.append_messages(cid, full, origin="capture") == 6

    # Compaction removes the first two turns; the remaining four are all stored.
    compacted = full[2:]
    assert conv_store.append_messages(cid, compacted, origin="capture") == 0
    assert len(_rows(store, cid)) == 6


def test_compacted_history_plus_one_new_turn_appends_exactly_one(store):
    cid = "c3"
    full = [_msg("user", "u1"), _msg("assistant", "a1"), _msg("user", "u2")]
    conv_store.append_messages(cid, full, origin="capture")

    # Compaction drops the first turn; one new turn is added at the end.
    compacted_plus = [_msg("assistant", "a1"), _msg("user", "u2"), _msg("user", "u3")]
    assert conv_store.append_messages(cid, compacted_plus, origin="capture") == 1
    rows = _rows(store, cid)
    assert len(rows) == 4
    assert rows[-1]["content"] == "u3"
    assert [r["seq"] for r in rows] == [0, 1, 2, 3]


def test_legitimate_repeat_is_stored_twice(store):
    """Positional dedup and set dedup both got this wrong; counting gets it right."""
    cid = "c4"
    assert conv_store.append_messages(cid, [_msg("user", "ok")], origin="capture") == 1
    assert conv_store.append_messages(cid, [_msg("user", "ok"), _msg("user", "ok")],
                                      origin="capture") == 1
    rows = _rows(store, cid)
    assert [r["content"] for r in rows] == ["ok", "ok"]


def test_three_identical_then_four_identical_appends_one(store):
    cid = "c5"
    conv_store.append_messages(cid, [_msg("assistant", "")] * 3, origin="capture")
    assert conv_store.append_messages(cid, [_msg("assistant", "")] * 4,
                                      origin="capture") == 1
    assert len(_rows(store, cid)) == 4


def test_empty_assistant_rows_keep_their_multiplicity(store):
    """Empty assistant turns share a hash; counting must still keep each one."""
    cid = "c6"
    batch = [_msg("assistant", "", tool_calls="[]")] * 5
    assert conv_store.append_messages(cid, batch, origin="capture") == 5
    assert conv_store.append_messages(cid, batch, origin="capture") == 0
    assert len(_rows(store, cid)) == 5


def test_capture_request_twice_is_idempotent(store):
    """End-to-end: the capture path is what re-appended history in prod."""
    cid = "c7"
    body = {"messages": [
        {"role": "system", "content": "you are a router"},
        {"role": "user", "content": "hello"},
    ]}
    assert conv_store.capture_request(cid, body, reply="hi") == 2
    assert conv_store.capture_request(cid, body, reply="hi") == 0
    rows = _rows(store, cid)
    assert [r["content"] for r in rows] == ["hello", "hi"]


def test_capture_request_after_compaction_adds_only_new(store):
    cid = "c8"
    b1 = {"messages": [{"role": "user", "content": "one"}]}
    conv_store.capture_request(cid, b1, reply="r1")
    # The client now sends only the tail plus one new turn.
    b2 = {"messages": [{"role": "assistant", "content": "r1"},
                       {"role": "user", "content": "two"}]}
    written = conv_store.capture_request(cid, b2, reply="r2")
    assert written == 2  # "two" and "r2"; "r1" was already stored
    assert [r["content"] for r in _rows(store, cid)] == ["one", "r1", "two", "r2"]


# ── Phase 2: ordered replay, identity fields, concurrency, history compat ────


def _insert_row(db, cid, seq, *, role="tool", content="out", tool_name=None,
                tool_call_id="call_x", tool_calls=None, reasoning=None,
                msg_hash="legacy-hash", content_len=None, truncated=0):
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO conv_messages (conversation_id, seq, role, content, "
        "content_len, truncated, tool_name, tool_call_id, tool_calls, reasoning, "
        "msg_hash, origin) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (cid, seq, role, content, content_len if content_len is not None else len(content or ""),
         truncated, tool_name, tool_call_id, tool_calls, reasoning, msg_hash, "capture"))
    con.commit()
    con.close()


def test_client_window_overlap_appends_only_new_suffix(store):
    cid = "w1"
    history = [_msg("user", "m%d" % i) for i in range(10)]
    assert conv_store.append_messages(cid, history, origin="capture") == 10
    window_plus_new = history[-3:] + [_msg("assistant", "new")]
    assert conv_store.append_messages(cid, window_plus_new, origin="capture") == 1
    rows = _rows(store, cid)
    assert len(rows) == 11
    assert rows[-1]["content"] == "new"
    assert [r["seq"] for r in rows] == list(range(11))


def test_middle_compaction_does_not_reappend_stored_turns(store):
    cid = "w2"
    full = [_msg("user", "u1"), _msg("assistant", "a1"),
            _msg("user", "u2"), _msg("assistant", "a2"),
            _msg("user", "u3"), _msg("assistant", "a3")]
    assert conv_store.append_messages(cid, full, origin="capture") == 6
    compacted = [full[0], full[1], full[4], full[5], _msg("user", "u4")]
    assert conv_store.append_messages(cid, compacted, origin="capture") == 1
    rows = _rows(store, cid)
    assert len(rows) == 7
    assert [r["content"] for r in rows[-2:]] == ["a3", "u4"]


def test_changed_tool_calls_are_appended_as_a_new_turn(store):
    cid = "w3"
    call_a = [{"id": "call_a", "type": "function",
               "function": {"name": "terminal", "arguments": "{\"cmd\":\"ls\"}"}}]
    call_b = [{"id": "call_b", "type": "function",
               "function": {"name": "terminal", "arguments": "{\"cmd\":\"pwd\"}"}}]
    base = [{"role": "user", "content": "run"},
            {"role": "assistant", "content": "", "tool_calls": call_a}]
    assert conv_store.append_messages(cid, base, origin="capture") == 2
    changed = [{"role": "user", "content": "run"},
               {"role": "assistant", "content": "", "tool_calls": call_b},
               {"role": "tool", "tool_call_id": "call_b", "content": "out"}]
    assert conv_store.append_messages(cid, changed, origin="capture") == 2
    rows = _rows(store, cid)
    assert len(rows) == 4
    assert "call_b" in (rows[2]["tool_calls"] or "")
    assert len([r for r in rows if r["role"] == "assistant"]) == 2


def test_changed_reasoning_is_a_distinct_turn(store):
    cid = "w4"
    first = [{"role": "assistant", "content": "same", "reasoning": "first thought"}]
    second = [{"role": "assistant", "content": "same", "reasoning": "second thought"}]
    assert conv_store.append_messages(cid, first, origin="capture") == 1
    assert conv_store.append_messages(cid, second, origin="capture") == 1
    assert len(_rows(store, cid)) == 2


def test_historical_tool_name_enrichment_matches_without_rewriting_hash(store):
    cid = "w5"
    legacy_hash = conv_store.content_hash("tool", "out", None, "call_x")
    _insert_row(store, cid, 0, role="tool", content="out", tool_name="terminal",
                tool_call_id="call_x", msg_hash=legacy_hash)
    incoming = [
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "call_x", "type": "function",
                         "function": {"name": "terminal", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_x", "content": "out"},
    ]
    assert conv_store.append_messages(cid, incoming, origin="capture") == 1
    rows = _rows(store, cid)
    tools = [r for r in rows if r["role"] == "tool"]
    assert len(tools) == 1, "enriched historical tool row was duplicated"
    assert tools[0]["msg_hash"] == legacy_hash
    assert [r["role"] for r in rows].count("assistant") == 1


def test_null_fields_match_and_do_not_crash(store):
    cid = "w6"
    batch = [{"role": None, "content": None, "tool_calls": None, "reasoning": None}]
    assert conv_store.append_messages(cid, batch, origin="capture") == 1
    assert conv_store.append_messages(cid, batch, origin="capture") == 0
    rows = _rows(store, cid)
    assert len(rows) == 1
    assert rows[0]["role"] is None
    assert rows[0]["content"] == ""


def test_truncation_hashes_full_body_and_matches_old_prefix_hash(store):
    cid = "w7"
    prefix = "x" * conv_store.MESSAGE_CAP
    m1 = _msg("assistant", prefix + "A")
    m2 = _msg("assistant", prefix + "B")
    assert conv_store.append_messages(cid, [m1], origin="capture") == 1
    assert conv_store.append_messages(cid, [m2], origin="capture") == 1
    rows = _rows(store, cid)
    assert len(rows) == 2
    con = sqlite3.connect(store)
    lens = con.execute("SELECT content_len, truncated, length(content) FROM conv_messages "
                       "WHERE conversation_id=? ORDER BY seq", (cid,)).fetchall()
    con.close()
    assert lens == [(conv_store.MESSAGE_CAP + 1, 1, conv_store.MESSAGE_CAP)] * 2
    # Replaying both must append nothing, even though bodies are stored capped.
    assert conv_store.append_messages(cid, [m1, m2], origin="capture") == 0

    # A legacy row hashed over its capped prefix still matches a replay of the full body.
    legacy_cid = "w7-legacy"
    legacy_hash = conv_store.content_hash("assistant", prefix)
    _insert_row(store, legacy_cid, 0, role="assistant", content=prefix,
                tool_name=None, tool_call_id=None, msg_hash=legacy_hash,
                content_len=conv_store.MESSAGE_CAP + 1, truncated=1)
    assert conv_store.append_messages(legacy_cid, [m1], origin="capture") == 0


def test_concurrent_writers_append_without_duplicates_or_seq_collisions(store):
    from concurrent.futures import ThreadPoolExecutor
    cid = "w8"
    base = [{"role": "user", "content": "base"}]
    conv_store.append_messages(cid, base, origin="capture")

    def writer(i):
        return conv_store.append_messages(
            cid, base + [{"role": "user", "content": "w%d" % i}],
            origin="capture")

    with ThreadPoolExecutor(max_workers=8) as pool:
        counts = list(pool.map(writer, range(8)))
    assert sum(counts) == 8
    rows = _rows(store, cid)
    assert len(rows) == 9
    assert [r["seq"] for r in rows] == list(range(9))
    assert len({r["content"] for r in rows}) == 9
