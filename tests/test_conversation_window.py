"""The transcript panel loads a window, not the whole conversation.

One conversation on this gateway is 5.7 MB across 2,563 messages (the largest
stored is 433 MB); the endpoint returned the newest 2,000 rows with every tool
output in full, so opening a busy conversation shipped 1.8 MB gzipped and parsed
6.6 MB to render the last screenful.

The panel now asks for CONV_WINDOW messages and pages backwards with
``before=<seq>``. These tests pin the server half of that contract and the
client's use of it — including the control that keeps a window from being
presented as a whole conversation.
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
JS = ROOT / "src/ui/templates/jinja/static/js/traffic-conversations.js"


@pytest.fixture
def store(tmp_path, monkeypatch):
    """A conversation store in a temp DB, seeded through the real capture path."""
    from src.api import conv_store
    monkeypatch.setenv("LCP_COSTS_DB", str(tmp_path / "costs.db"))
    conv_store.ensure_store()
    conv_store.capture_request(
        "c1", {"messages": [{"role": "user", "content": "hello"}]},
        reply="hi", profile="l2", model="m1", ts="2026-12-01T10:00:00+00:00")
    conv_store.append_messages("c1", [
        {"role": "user", "content": f"message {i}", "ts": "2026-12-01T10:00:01+00:00"}
        for i in range(2, 11)
    ], origin="capture")
    conv_store.upsert_conversation("c1", name="window test")
    conv_store.recount_conversation("c1")
    return conv_store


def test_before_returns_the_window_ending_just_before_the_cursor(store):
    total = store.message_count("c1")
    assert total >= 8, total
    page = store.messages_view("c1", limit=4, before=8)
    seqs = [m["seq"] for m in page["messages"]]
    assert seqs == [4, 5, 6, 7], seqs
    assert page["truncated"] is True
    assert page["first_seq"] == 4
    assert page["total"] == total


def test_before_reaches_the_start_and_says_so(store):
    """seq is 0-based; a page that starts at 0 has nothing older behind it."""
    page = store.messages_view("c1", limit=10, before=3)
    assert [m["seq"] for m in page["messages"]] == [0, 1, 2]
    assert page["truncated"] is False, "the store has nothing older than seq 0"


def test_a_window_of_one_page_covers_the_newest_rows(store):
    """The initial load: newest N, oldest-first reading order."""
    page = store.messages_view("c1", limit=3)
    seqs = [m["seq"] for m in page["messages"]]
    # seq is 0-based, so the last row's seq is total-1
    total = store.message_count("c1")
    assert seqs == [total - 3, total - 2, total - 1], (seqs, total)
    assert page["truncated"] is True
def test_the_endpoint_accepts_before():
    src = (ROOT / "src/server/api/pages.py").read_text(encoding="utf-8")
    assert '("before", None)' in src
    assert "messages_view(str(cid), **kwargs)" in src


def test_client_requests_a_window_first():
    src = JS.read_text(encoding="utf-8")
    # the initial load passes a limit
    load = src.split("async function loadConversation", 1)[-1].split("\n}", 1)[0]
    assert "'&limit=' + CONV_WINDOW" in load, "the initial fetch must bound the window"
    assert "CONV_WINDOW = " in src
    # and it is a sane page size, not the whole transcript
    window = int(re.search(r"CONV_WINDOW = (\d+)", src).group(1))
    assert 50 <= window <= 1000, f"CONV_WINDOW={window} is not a window"


def test_client_pages_backwards_on_demand():
    src = JS.read_text(encoding="utf-8")
    assert "function loadOlderWindow" in src
    body = src.split("function loadOlderWindow", 1)[1].split("\n  }", 1)[0]
    assert "'&before='" in body
    assert "data.messages.concat(CONV.msgs)" in body, "older rows must be prepended"
    assert "CONV.firstSeq = data.messages[0].seq" in body


def test_a_window_is_never_presented_as_the_whole_conversation():
    """The control that tells the operator there is more in the store."""
    src = JS.read_text(encoding="utf-8")
    paint = src.split("function paint(opts)", 1)[1].split("\n  function ", 1)[0]
    assert "CONV.hasOlder" in paint
    assert "Load older messages" in paint
    assert "in store" in paint
