"""Regression tests for reply/client tool-call matching and side-channel turns.

Production evidence: streamed reply tool_calls kept pretty arguments while the
client echoed compact arguments on its next request, so every assistant tool
call looked new; OMP ephemeral composer-prediction requests reused the session
and appended synthetic context. Both produced repeated history on every turn.
"""
import json

import pytest

from src.api import conv_store


@pytest.fixture()
def store(tmp_path, monkeypatch):
    db = tmp_path / "costs.db"
    monkeypatch.setattr(conv_store, "db_path", lambda: str(db))
    monkeypatch.setenv("LCP_CONVERSATION_STORAGE", "legacy")
    conv_store.ensure_store()
    return str(db)


def _tc(arguments: str) -> list[dict]:
    return [{"id": "call_1", "type": "function",
             "function": {"name": "bash", "arguments": arguments}}]


def _args_spaced() -> str:
    return json.dumps({"command": "echo hi", "i": "test"}, ensure_ascii=False)


def _args_compact() -> str:
    return json.dumps({"command": "echo hi", "i": "test"},
                      ensure_ascii=False, separators=(",", ":"))


def test_reply_and_client_compact_tool_call_match(store):
    streamed = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "tool_calls": _tc(_args_spaced())},
    ]
    echoed = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "tool_calls": _tc(_args_compact())},
        {"role": "tool", "content": "result", "tool_call_id": "call_1"},
    ]
    assert conv_store.append_messages("c1", streamed, origin="capture") == 2
    assert conv_store.append_messages("c1", echoed, origin="capture") == 1
    rows = conv_store.read_messages("c1")
    assert [r["role"] for r in rows] == ["user", "assistant", "tool"]


def test_reply_and_client_compact_tool_call_in_compressed_mode(tmp_path,
                                                               monkeypatch):
    db = tmp_path / "costs.db"
    monkeypatch.setattr(conv_store, "db_path", lambda: str(db))
    monkeypatch.setenv("LCP_CONVERSATION_STORAGE", "compressed")
    conv_store.ensure_store()
    streamed = [
        {"role": "assistant", "content": "", "tool_calls": _tc(_args_spaced())},
    ]
    echoed = [
        {"role": "assistant", "content": "", "tool_calls": _tc(_args_compact())},
        {"role": "tool", "content": "result", "tool_call_id": "call_1"},
    ]
    assert conv_store.append_messages("c1", streamed, origin="capture") == 1
    assert conv_store.append_messages("c1", echoed, origin="capture") == 1
    rows = conv_store.read_messages("c1")
    assert [r["role"] for r in rows] == ["assistant", "tool"]


def test_mixed_reply_and_compact_history_does_not_cascade(store):
    """Once reply/client variants diverge, later requests must not re-append old rows."""
    a = _tc(_args_spaced())
    a_compact = _tc(_args_compact())
    b = [{"id": "call_2", "type": "function",
          "function": {"name": "bash",
                       "arguments": json.dumps({"command": "echo b"},
                                               separators=(",", ":"))}}]
    history = [
        {"role": "user", "content": "start"},
        {"role": "assistant", "content": "", "tool_calls": a},
        {"role": "tool", "content": "r1", "tool_call_id": "call_1"},
    ]
    assert conv_store.append_messages("c1", history, origin="capture") == 3
    # Client echoes streamed assistant in compact form plus a new tool result
    # and the next assistant tool call.
    second = [
        {"role": "user", "content": "start"},
        {"role": "assistant", "content": "", "tool_calls": a_compact},
        {"role": "tool", "content": "r1", "tool_call_id": "call_1"},
        {"role": "assistant", "content": "", "tool_calls": b},
        {"role": "tool", "content": "r2", "tool_call_id": "call_2"},
    ]
    assert conv_store.append_messages("c1", second, origin="capture") == 2
    third = second + [{"role": "assistant", "content": "done"}]
    assert conv_store.append_messages("c1", third, origin="capture") == 1
    rows = conv_store.read_messages("c1")
    assert [r["role"] for r in rows] == [
        "user", "assistant", "tool", "assistant", "tool", "assistant"]


def test_ephemeral_side_channel_is_not_captured(store):
    body = {"messages": [
        {"role": "user", "content": "hello"},
        {"role": "user", "content": (
            "<system-reminder>\nEphemeral side-channel turn; reuses current "
            "conversation context.\nTool catalog attached only to keep prompt "
            "cache warm; tools NOT available this turn.\n</system-reminder>\n")},
        {"role": "user", "content": (
            "<composer-prediction>\nPredict the user's next message in this "
            "conversation. Reply with that message only.\n</composer-prediction>\n")},
    ]}
    assert conv_store.capture_request("side", body, reply="prediction",
                                      profile="omp-main") == 0
    assert conv_store.read_messages("side") == []


def test_ephemeral_side_channel_leaves_normal_capture_untouched(store):
    assert conv_store.append_messages(
        "c1", [{"role": "user", "content": "hello"}], origin="capture") == 1
    body = {"messages": [
        {"role": "user", "content": "hello"},
        {"role": "user", "content": "<composer-prediction>\nPredict the user's next message in this conversation.\n</composer-prediction>"},
    ]}
    assert conv_store.capture_request("c1", body, reply="prediction") == 0
    assert conv_store.append_messages(
        "c1", [{"role": "user", "content": "hello"},
               {"role": "user", "content": "next"}], origin="capture") == 1
    assert [r["content"] for r in conv_store.read_messages("c1")] == ["hello", "next"]


def test_marker_in_older_history_does_not_skip_capture(store):
    """Quoting the side-channel text in a tool result must not disable capture."""
    history = [
        {"role": "user", "content": "hello"},
        {"role": "tool", "content": "<system-reminder>\\nEphemeral side-channel turn; reuses current conversation context.\\n</system-reminder>",
         "tool_call_id": "x"},
    ]
    assert conv_store.append_messages("c1", history, origin="capture") == 2
    body = {"messages": history + [
        {"role": "user", "content": "normal follow-up"}]}
    assert conv_store.capture_request("c1", body, reply="answer") > 0
    assert conv_store.read_messages("c1")[-1]["content"] == "answer"


def test_polluted_stored_order_does_not_reappend_history(store):
    """Stored rows left out of order by earlier capture distortion must still match."""
    stored = [
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
    ]
    assert conv_store.append_messages("c1", stored, origin="capture") == 6
    incoming = [
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "u3"},
    ]
    assert conv_store.append_messages("c1", incoming, origin="capture") == 1
    assert conv_store.read_messages("c1")[-1]["content"] == "u3"


def test_compacted_history_replay_with_same_tool_ids_is_skipped(store):
    """Compaction replaces old content but keeps tool ids: append only new turns."""
    original = [
        {"role": "user", "content": "start"},
        {"role": "assistant", "content": "", "tool_calls": _tc('{"command":"old"}')},
        {"role": "tool", "content": "old result", "tool_call_id": "call_1"},
    ]
    assert conv_store.append_messages("c1", original, origin="capture") == 3
    replay = [
        {"role": "user", "content": "start"},
        {"role": "assistant", "content": "Waiting for tool results.",
         "tool_calls": _tc('{"command":"old"}')},
        {"role": "tool", "content": "[collapsed 1 tool call (bash)]",
         "tool_call_id": "call_1"},
        {"role": "user", "content": "next"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "call_2", "type": "function",
                         "function": {"name": "bash",
                                      "arguments": '{"command":"new"}'}}]},
        {"role": "tool", "content": "new result", "tool_call_id": "call_2"},
    ]
    assert conv_store.append_messages("c1", replay, origin="capture") == 3
    rows = conv_store.read_messages("c1")
    assert [r["content"] for r in rows if r["role"] == "tool"] == [
        "old result", "new result"]
    assert [r["content"] for r in rows if r["role"] == "user"] == [
        "start", "next"]


def _call(call_id: str, arguments: str, name: str = "bash") -> list[dict]:
    return [{"id": call_id, "type": "function",
             "function": {"name": name, "arguments": arguments}}]


def _history_with_tool() -> list[dict]:
    return [
        {"role": "user", "content": "run"},
        {"role": "assistant", "content": "",
         "tool_calls": _call("call_1", '{"command":"old"}')},
        {"role": "tool", "content": "old result", "tool_call_id": "call_1"},
    ]


def test_changed_tool_result_with_same_call_id_is_appended(store):
    """Same tool_call_id but changed result content is a distinct row."""
    base = _history_with_tool()
    assert conv_store.append_messages("c1", base, origin="capture") == 3
    updated = [
        base[0],
        base[1],
        {"role": "tool", "content": "changed result", "tool_call_id": "call_1"},
    ]
    assert conv_store.append_messages("c1", updated, origin="capture") == 1
    rows = conv_store.read_messages("c1")
    assert [r["content"] for r in rows if r["role"] == "tool"] == [
        "old result", "changed result"]


def test_same_tool_call_id_different_arguments_is_appended(store):
    """Reused id with different arguments is a new call and result."""
    base = _history_with_tool()
    assert conv_store.append_messages("c1", base, origin="capture") == 3
    second = base + [
        {"role": "assistant", "content": "",
         "tool_calls": _call("call_1", '{"command":"new"}')},
        {"role": "tool", "content": "new result", "tool_call_id": "call_1"},
    ]
    assert conv_store.append_messages("c1", second, origin="capture") == 2
    rows = conv_store.read_messages("c1")
    assert [r["content"] for r in rows if r["role"] == "tool"] == [
        "old result", "new result"]
    assert [json.loads(r["tool_calls"])[0]["function"]["arguments"]
            for r in rows if r["role"] == "assistant"] == [
        '{"command":"old"}', '{"command":"new"}']


def test_repeated_identical_tool_turn_is_preserved(store):
    """A legitimate repeated call/result pair keeps its multiplicity."""
    base = _history_with_tool()
    assert conv_store.append_messages("c1", base, origin="capture") == 3
    repeated = base + base[1:]
    assert conv_store.append_messages("c1", repeated, origin="capture") == 2
    rows = conv_store.read_messages("c1")
    assert [r["role"] for r in rows] == [
        "user", "assistant", "tool", "assistant", "tool"]
    assert [r["content"] for r in rows if r["role"] == "tool"] == [
        "old result", "old result"]


def test_second_distinct_tool_result_with_reused_id_is_appended(store):
    """OMP may reuse a tool_call_id for a later, distinct result."""
    base = _history_with_tool() + [{"role": "assistant", "content": "done"}]
    assert conv_store.append_messages("c1", base, origin="capture") == 4
    later = base + [
        {"role": "tool", "content": "second result", "tool_call_id": "call_1"},
    ]
    assert conv_store.append_messages("c1", later, origin="capture") == 1
    rows = conv_store.read_messages("c1")
    assert [r["content"] for r in rows if r["role"] == "tool"] == [
        "old result", "second result"]


def test_mixed_reused_and_new_calls_append_every_new_turn(store):
    base = _history_with_tool()
    assert conv_store.append_messages("c1", base, origin="capture") == 3
    mixed = base + [
        {"role": "assistant", "content": "",
         "tool_calls": _call("call_1", '{"command":"again"}')},
        {"role": "tool", "content": "again result", "tool_call_id": "call_1"},
        {"role": "assistant", "content": "",
         "tool_calls": _call("call_2", '{"command":"next"}')},
        {"role": "tool", "content": "next result", "tool_call_id": "call_2"},
    ]
    assert conv_store.append_messages("c1", mixed, origin="capture") == 4
    rows = conv_store.read_messages("c1")
    assert [r["content"] for r in rows if r["role"] == "tool"] == [
        "old result", "again result", "next result"]


def test_sliding_window_with_reused_id_appends_only_new_turns(store):
    history = _history_with_tool() + [
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "u3"},
        {"role": "assistant", "content": "a3"},
    ]
    assert conv_store.append_messages("c1", history, origin="capture") == 7
    window = history[-2:] + [
        {"role": "assistant", "content": "",
         "tool_calls": _call("call_1", '{"command":"window"}')},
        {"role": "tool", "content": "window result", "tool_call_id": "call_1"},
    ]
    assert conv_store.append_messages("c1", window, origin="capture") == 2
    rows = conv_store.read_messages("c1")
    assert len(rows) == 9
    assert [r["content"] for r in rows[-2:]] == [
        "", "window result"]
    assert rows[-1]["tool_call_id"] == "call_1"


def test_changed_tool_result_in_compressed_mode_is_stored_losslessly(
        tmp_path, monkeypatch):
    import sqlite3

    db = tmp_path / "costs.db"
    monkeypatch.setattr(conv_store, "db_path", lambda: str(db))
    monkeypatch.setenv("LCP_CONVERSATION_STORAGE", "compressed")
    conv_store.ensure_store()
    base = _history_with_tool()
    assert conv_store.append_messages("c1", base, origin="capture") == 3
    updated = [
        base[0],
        base[1],
        {"role": "tool", "content": "changed result", "tool_call_id": "call_1"},
    ]
    assert conv_store.append_messages("c1", updated, origin="capture") == 1
    rows = conv_store.read_messages("c1")
    assert [r["content"] for r in rows if r["role"] == "tool"] == [
        "old result", "changed result"]
    con = sqlite3.connect(str(db))
    inline = con.execute(
        "SELECT content FROM conv_messages WHERE conversation_id=? ORDER BY seq",
        ("c1",)).fetchall()
    refs = con.execute(
        "SELECT COUNT(*) FROM conv_payload_refs WHERE conversation_id=?",
        ("c1",)).fetchone()[0]
    con.close()
    assert all(r[0] is None for r in inline)
    assert refs >= 4


def test_changed_assistant_and_tool_result_with_same_call_is_appended(store):
    """A changed assistant text plus changed result is a real new turn, not compaction."""
    base = _history_with_tool()
    assert conv_store.append_messages("c1", base, origin="capture") == 3
    updated = [
        base[0],
        {"role": "assistant", "content": "revised explanation",
         "tool_calls": _call("call_1", '{"command":"old"}')},
        {"role": "tool", "content": "changed result", "tool_call_id": "call_1"},
    ]
    assert conv_store.append_messages("c1", updated, origin="capture") == 2
    rows = conv_store.read_messages("c1")
    assert [r["content"] for r in rows if r["role"] == "assistant"] == [
        "", "revised explanation"]
    assert [r["content"] for r in rows if r["role"] == "tool"] == [
        "old result", "changed result"]


def test_changed_assistant_text_with_unchanged_result_is_appended(store):
    """Rewritten assistant text alone must survive when the result is not a placeholder."""
    base = _history_with_tool()
    assert conv_store.append_messages("c1", base, origin="capture") == 3
    updated = [
        base[0],
        {"role": "assistant", "content": "revised explanation",
         "tool_calls": _call("call_1", '{"command":"old"}')},
        base[2],
    ]
    assert conv_store.append_messages("c1", updated, origin="capture") == 1
    rows = conv_store.read_messages("c1")
    assert [r["content"] for r in rows if r["role"] == "assistant"] == [
        "", "revised explanation"]
    assert [r["content"] for r in rows if r["role"] == "tool"] == ["old result"]


def test_compaction_placeholder_result_with_unchanged_assistant_is_skipped(store):
    """A replayed placeholder result with the same tool id must not duplicate."""
    base = _history_with_tool()
    assert conv_store.append_messages("c1", base, origin="capture") == 3
    replay = [
        base[0],
        base[1],
        {"role": "tool", "content": "[collapsed 1 tool call (bash)]",
         "tool_call_id": "call_1"},
    ]
    assert conv_store.append_messages("c1", replay, origin="capture") == 0
    rows = conv_store.read_messages("c1")
    assert [r["content"] for r in rows if r["role"] == "tool"] == ["old result"]


def test_bracketed_non_placeholder_result_is_appended(store):
    """Ordinary bracketed output is not mistaken for a compaction placeholder."""
    base = _history_with_tool()
    assert conv_store.append_messages("c1", base, origin="capture") == 3
    updated = [
        base[0],
        base[1],
        {"role": "tool", "content": "[build] ok", "tool_call_id": "call_1"},
    ]
    assert conv_store.append_messages("c1", updated, origin="capture") == 1
    rows = conv_store.read_messages("c1")
    assert [r["content"] for r in rows if r["role"] == "tool"] == [
        "old result", "[build] ok"]
