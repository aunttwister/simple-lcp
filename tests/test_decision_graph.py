"""decision_graph_view tests (CUR-105) — read-only routing chain reconstruction.

The view must draw every node/edge from rows the server already persists:
``requests`` (terminal attempt), ``failover_events`` (runtime hand-offs) and
``routing_decisions`` (entry pick). No new instrumentation, no conversation
bodies.
"""

import json
import os
import sqlite3

import pytest

from src.api import work_conversations as wc


FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures")


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "costs.db"
    monkeypatch.setenv("LCP_COSTS_DB", str(path))
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    con.executescript("""
        CREATE TABLE requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL,
            profile TEXT NOT NULL DEFAULT 'unknown', model TEXT NOT NULL,
            provider TEXT NOT NULL, prompt_tokens INTEGER DEFAULT 0,
            completion_tokens INTEGER DEFAULT 0, cache_hit_tokens INTEGER DEFAULT 0,
            cache_miss_tokens INTEGER DEFAULT 0, cost REAL DEFAULT 0.0,
            latency_ms INTEGER DEFAULT 0, success INTEGER DEFAULT 1,
            error_type TEXT, tools_blocked TEXT, error_detail TEXT,
            conversation_id TEXT);
        CREATE TABLE routing_decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts VARCHAR NOT NULL,
            profile VARCHAR NOT NULL, task VARCHAR NOT NULL, policy VARCHAR NOT NULL,
            action VARCHAR NOT NULL, provider VARCHAR, model VARCHAR, score FLOAT,
            rules_json TEXT, from_provider VARCHAR, from_model VARCHAR, note TEXT,
            path VARCHAR, keyword VARCHAR, intent_text TEXT, semantic_json TEXT,
            min_score FLOAT, sem_available BOOLEAN, l4_json TEXT,
            conversation_id TEXT);
        CREATE TABLE failover_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL,
            profile TEXT NOT NULL, from_provider TEXT, to_provider TEXT,
            reason TEXT, error_message TEXT, request_id INTEGER);
    """)
    con.commit()
    return con


def _req(con, ts, provider, model, success=1, profile="l2", cid=None, **kw):
    con.execute(
        "INSERT INTO requests (timestamp, profile, model, provider, success, "
        "latency_ms, cost, conversation_id) VALUES (?,?,?,?,?,?,?,?)",
        (ts, profile, model, provider, success,
         kw.get("lat", 100), kw.get("cost", 0.01), cid))
    return con.execute("SELECT last_insert_rowid()").fetchone()[0]


def _route(con, ts, provider, model, action="keep_default", profile="l2",
           note=None, l4=None, cid=None):
    con.execute(
        "INSERT INTO routing_decisions (ts, profile, task, policy, action, "
        "provider, model, score, note, l4_json, conversation_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (ts, profile, "research", "policy", action, provider, model, 0.8,
         note, l4, cid))


def _fail(con, ts, frm, to, reason, profile="l2"):
    con.execute(
        "INSERT INTO failover_events (timestamp, profile, from_provider, "
        "to_provider, reason) VALUES (?,?,?,?,?)",
        (ts, profile, frm, to, reason))


def _seed_golden(con):
    """The multi-fallback chain behind tests/fixtures/decision_graph_golden.json."""
    _req(con, "2026-12-12T09:59:50+00:00", "oldprovider", "old-m")  # prev, id 1
    _route(con, "2026-12-12T09:59:59+00:00", "opencode", "opencode-m",
           action="below_min_score", note="",
           l4='{"reason": "below_min_score", "rule_id": "semantic", "margin": 0.3}',
           cid="sess-1")
    rid = _req(con, "2026-12-12T10:00:03+00:00", "deepseek", "deepseek-flash",
               success=1, cid="sess-1", lat=320, cost=0.0042)
    _fail(con, "2026-12-12T10:00:00+00:00", "opencode", "gemini",
          "ProviderCreditsError")
    _fail(con, "2026-12-12T10:00:01+00:00", "gemini", "anthropic",
          "ProviderEmptyResponseError")
    _fail(con, "2026-12-12T10:00:02+00:00", "anthropic", "deepseek",
          "ProviderTimeoutError")
    con.commit()
    return rid


class TestDecisionGraphView:
    def test_multi_fallback_matches_golden(self, db):
        """Golden fixture: 3 failed attempts then a fallback that served."""
        rid = _seed_golden(db)
        got = wc.decision_graph_view({"request_id": str(rid)})
        with open(os.path.join(FIXTURE_DIR, "decision_graph_golden.json")) as f:
            golden = json.load(f)
        # request_id is dynamic (autoincrement), the rest must match exactly.
        assert got["available"] is True
        assert got["request_id"] == rid
        golden["request"]["id"] = rid
        golden["request_id"] = rid
        assert got == golden
        # Spec floor: >= 3 attempts, at least one failure, one fallback.
        statuses = [n["status"] for n in got["nodes"]]
        assert len(got["nodes"]) == 4
        assert statuses.count("failed") == 3
        assert statuses[-1] == "fallback"

    def test_single_attempt_served_is_green(self, db):
        rid = _req(db, "2026-12-12T10:00:00+00:00", "deepseek", "deepseek-flash")
        _route(db, "2026-12-12T09:59:59+00:00", "deepseek", "deepseek-flash")
        db.commit()
        got = wc.decision_graph_view({"request_id": rid})
        assert got["available"] is True
        assert len(got["nodes"]) == 1
        assert got["nodes"][0]["status"] == "served"
        assert got["edges"] == []

    def test_terminal_failure_is_red(self, db):
        rid = _req(db, "2026-12-12T10:00:03+00:00", "anthropic", "claude",
                   success=0)
        _fail(db, "2026-12-12T10:00:02+00:00", "opencode", "anthropic",
              "ProviderCreditsError")
        db.commit()
        got = wc.decision_graph_view({"request_id": rid})
        statuses = [n["status"] for n in got["nodes"]]
        assert statuses == ["failed", "failed"]

    def test_unknown_reason_kept_raw(self, db):
        rid = _req(db, "2026-12-12T10:00:01+00:00", "deepseek", "deepseek-flash")
        _fail(db, "2026-12-12T10:00:00+00:00", "opencode", "deepseek",
              "ProviderMysteryRefusal")
        db.commit()
        got = wc.decision_graph_view({"request_id": rid})
        assert got["edges"][0]["reason"] == "ProviderMysteryRefusal"
        assert got["edges"][0]["label"] == "ProviderMysteryRefusal"

    def test_missing_request(self, db):
        got = wc.decision_graph_view({"request_id": "999"})
        assert got["available"] is False
        assert got["error"] == "no such request"

    def test_bad_request_id(self, db):
        got = wc.decision_graph_view({"request_id": "not-an-int"})
        assert got["available"] is False
        assert "request_id must be an integer" in got["error"]

    def test_no_failover_table(self, db):
        rid = _req(db, "2026-12-12T10:00:00+00:00", "deepseek", "deepseek-flash")
        db.execute("DROP TABLE failover_events")
        db.commit()
        got = wc.decision_graph_view({"request_id": rid})
        assert got["available"] is True
        assert len(got["nodes"]) == 1
        assert got["nodes"][0]["status"] == "served"
