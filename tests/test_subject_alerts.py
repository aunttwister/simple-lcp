"""Tests for subject-scoped budget policy (CUR-104 / R10).

The layering contract the whole feature rests on:

    built-in defaults  <  "global" pseudo-subject  <  per-profile override

plus the four places the resolved policy must agree: the block check, the
breach alerter, the /metrics families and the admin endpoint.
"""

import json
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from src.api import subject_alerts as sa
from src.api.models import Budget, Request, get_session
from src.server.handler import LCPHandler
from src.server.api.health import HealthEndpoints
from src.server.api.spend import AlertEndpoints


# ── helpers ──────────────────────────────────────────────────────────────────

def _store(engine):
    """A settings store over the temp DB, published the documented way."""
    from src.api.cost_cache import init_settings
    return init_settings(engine)


def _seed(session, name="L2 Cap", profile="l2", amount=100.0, spend=0.0,
          action="block", status="active"):
    session.add(Budget(name=name, key_id=None, profile=profile,
                       amount=amount, current_spend=spend, period="monthly",
                       threshold_pct="50,80", action=action, status=status))
    # Spend is measured from the ledger (budget_scope), not the budget's own
    # counter column: seed a finished request so measured_value() resolves.
    if spend:
        session.add(Request(timestamp=datetime.now(timezone.utc).isoformat(),
                            profile=profile or "unknown",
                            model="m", provider="deepseek",
                            cost=float(spend)))
    session.commit()


def _handler(engine):
    h = LCPHandler.__new__(LCPHandler)
    h.engine = engine
    return h


# ── layering: precedence and fallback ────────────────────────────────────────

class TestLayering:
    def test_profile_override_beats_global(self):
        stored = {"global": {"warn_pct": 70.0}, "l2": {"warn_pct": 60.0}}
        policy = sa.policy_for("l2", stored)
        assert policy["warn_pct"] == 60.0
        # a subject the profile layer never touched keeps the global layer
        assert policy["critical_pct"] == 100.0

    def test_global_layer_applies_to_unnamed_profile(self):
        stored = {"global": {"warn_pct": 70.0, "block_pct": 90.0}}
        policy = sa.policy_for("career", stored)
        assert policy["warn_pct"] == 70.0
        assert policy["block_pct"] == 90.0

    def test_no_store_falls_back_to_builtin_defaults(self):
        policy = sa.breach_policy("l2", None)
        assert policy == dict(sa.DEFAULTS)
        assert policy["warn_pct"] == 80.0
        assert policy["critical_pct"] == 100.0
        assert policy["block_pct"] == 100.0

    def test_empty_store_falls_back_to_builtin_defaults(self):
        policy = sa.breach_policy("l2", MagicMock(get=lambda k, d=None: None))
        assert policy["warn_pct"] == 80.0

    def test_broken_store_falls_back_to_defaults(self):
        bad = MagicMock()
        bad.get.side_effect = RuntimeError("boom")
        policy = sa.breach_policy("l2", bad)
        assert policy["critical_pct"] == 100.0

    def test_none_knob_value_is_skipped_not_stored(self):
        # a None layer value must not shadow the layer beneath it
        stored = {"global": {"warn_pct": None}, "l2": {}}
        assert sa.policy_for("l2", stored)["warn_pct"] == 80.0


# ── validation ───────────────────────────────────────────────────────────────

class TestValidate:
    def test_round_trips_a_valid_policy(self):
        out = sa.validate({"l2": {"warn_pct": 70, "min_severity": "warning"}})
        assert out == {"l2": {"warn_pct": 70.0, "min_severity": "warning"}}

    def test_unknown_knob_rejected(self, ):
        with pytest.raises(sa.SubjectPolicyError, match="unknown knob"):
            sa.validate({"l2": {"nope": 1}})

    def test_bad_severity_rejected(self):
        with pytest.raises(sa.SubjectPolicyError, match="min_severity"):
            sa.validate({"l2": {"min_severity": "loud"}})

    def test_inverted_ladder_rejected(self):
        with pytest.raises(sa.SubjectPolicyError, match="critical_pct"):
            sa.validate({"l2": {"warn_pct": 90, "critical_pct": 50}})

    def test_negative_pct_rejected(self):
        with pytest.raises(sa.SubjectPolicyError, match="between 0 and 1000"):
            sa.validate({"l2": {"warn_pct": -1}})

    def test_empty_subject_rejected(self):
        with pytest.raises(sa.SubjectPolicyError, match="empty"):
            sa.validate({"  ": {"warn_pct": 5}})


# ── the ladder and the block ceiling ─────────────────────────────────────────

class TestLadder:
    def test_boundaries_are_inclusive(self):
        policy = dict(sa.DEFAULTS)
        assert sa.severity_for(79.9, policy) == "info"
        assert sa.severity_for(80.0, policy) == "warning"
        assert sa.severity_for(99.9, policy) == "warning"
        assert sa.severity_for(100.0, policy) == "critical"
        assert sa.severity_for(120.0, policy) == "critical"

    def test_subject_ladder_differs_from_estate(self):
        policy = sa.policy_for("l2", {"l2": {"warn_pct": 50.0,
                                             "critical_pct": 90.0}})
        assert sa.severity_for(55.0, policy) == "warning"
        assert sa.severity_for(55.0, dict(sa.DEFAULTS)) == "info"

    def test_block_limit_scales_the_amount(self):
        assert sa.block_limit(100.0, {"block_pct": 90}) == 90.0
        assert sa.block_limit(100.0, dict(sa.DEFAULTS)) == 100.0


# ── the block check honours the subject ceiling ──────────────────────────────

class TestBlockBoundary:
    def test_default_blocks_only_at_full_amount(self, temp_db):
        _, engine = temp_db
        h = _handler(engine)
        with get_session(engine) as s:
            _seed(s, spend=80.0)
        assert h._check_budget_block("l2") is None
        with get_session(engine) as s:
            _seed(s, spend=100.0)
        assert h._check_budget_block("l2") == "L2 Cap"

    def test_subject_block_pct_lowens_the_ceiling(self, temp_db):
        _, engine = temp_db
        store = _store(engine)
        store.set(sa.SETTINGS_KEY, json.dumps(
            {"l2": {"block_pct": 80}}))
        h = _handler(engine)
        with get_session(engine) as s:
            _seed(s, spend=80.0)
        # 80 % of 100 == 80 → at the boundary, blocked
        assert h._check_budget_block("l2") == "L2 Cap"

    def test_subject_block_pct_leaves_headroom(self, temp_db):
        _, engine = temp_db
        _store(engine).set(sa.SETTINGS_KEY, json.dumps(
            {"l2": {"block_pct": 80}}))
        h = _handler(engine)
        with get_session(engine) as s:
            _seed(s, spend=79.0)
        assert h._check_budget_block("l2") is None

    def test_other_profile_keeps_the_default_ceiling(self, temp_db):
        _, engine = temp_db
        _store(engine).set(sa.SETTINGS_KEY, json.dumps(
            {"l2": {"block_pct": 50}}))
        h = _handler(engine)
        with get_session(engine) as s:
            _seed(s, name="Career Cap", profile="career", spend=80.0)
        # career has no override: 80 < 100 → not blocked
        assert h._check_budget_block("career") is None
        # ...and the same spend on the overridden lane blocks at 50
        with get_session(engine) as s:
            _seed(s, name="L2 Cap", profile="l2", spend=50.0)
        assert h._check_budget_block("l2") == "L2 Cap"


# ── the breach alerter honours the subject policy ────────────────────────────

class TestBreachAlert:
    def _track(self, monkeypatch, engine, spend=85.0, stored=None):
        h = _handler(engine)
        with get_session(engine) as s:
            _seed(s, spend=spend)
        am = MagicMock()
        monkeypatch.setattr("src.server.handler.resolve_service",
                            lambda key, fallback=None: am)
        # Always publish a store bound to THIS test's engine: get_settings() is a
        # module global, so a previous test's store would leak into this one.
        store = _store(engine)
        if stored is not None:
            store.set(sa.SETTINGS_KEY, json.dumps(stored))
        # The `cost` arg is unused for arithmetic — the ledger (seeded above) is
        # authoritative — so the value passed here does not move the number.
        h._track_budget_spend("l2", 0.0)
        return am

    def test_subject_ladder_upgrades_the_severity(self, temp_db, monkeypatch):
        _, engine = temp_db
        am = self._track(monkeypatch, engine, spend=85.0,
                         stored={"l2": {"critical_pct": 85}})
        kwargs = am.fire.call_args.kwargs
        assert kwargs["severity"] == "critical"  # estate default would say warning

    def test_subject_floor_is_passed_to_fire(self, temp_db, monkeypatch):
        _, engine = temp_db
        am = self._track(monkeypatch, engine, spend=85.0,
                         stored={"l2": {"min_severity": "critical"}})
        assert am.fire.call_args.kwargs["min_severity"] == "critical"

    def test_no_stored_policy_passes_no_floor(self, temp_db, monkeypatch):
        _, engine = temp_db
        am = self._track(monkeypatch, engine, spend=85.0)
        assert am.fire.call_args.kwargs["min_severity"] is None

    def test_disabled_subject_fires_nothing(self, temp_db, monkeypatch):
        _, engine = temp_db
        am = self._track(monkeypatch, engine, spend=100.0,
                         stored={"l2": {"enabled": False}})
        am.fire.assert_not_called()

    def test_subject_floor_suppresses_in_fire(self):
        am = sa  # noqa: F841 — the fire-level contract, unit shape
        from src.api.alert_manager import AlertManager
        mgr = AlertManager()
        fired = mgr.fire(rule="budget_breach", severity="warning",
                         title="t", message="m", dedup_key="d",
                         min_severity="critical")
        assert fired is None  # warning < the subject's critical floor
        ok = mgr.fire(rule="budget_breach", severity="critical",
                      title="t", message="m", dedup_key="d2",
                      min_severity="critical")
        assert ok is not None


# ── /metrics: the resolved policy is observable, labels included ─────────────

class TestMetricLines:
    def _lines(self, engine):
        return HealthEndpoints._budget_metric_lines(
            MagicMock(spec=["engine"], engine=engine), engine)

    def test_labels_and_layering(self, temp_db):
        _, engine = temp_db
        store = _store(engine)
        store.set(sa.SETTINGS_KEY, json.dumps(
            {"global": {"warn_pct": 70}, "l2": {"warn_pct": 60,
                                                "block_pct": 90}}))
        with get_session(engine) as s:
            _seed(s, name='Weird "Name"', profile="l2", amount=200.0, spend=50.0)
        lines = self._lines(engine)
        text = "\n".join(line for line in lines if not line.startswith("#"))
        # per-budget state, quotes stripped from the label value
        assert 'lcp_budget_spend_pct{profile="l2",name="Weird Name"} 25.0000' in text
        assert 'lcp_budget_exceeded{profile="l2",name="Weird Name"} 0' in text
        # the SUBJECT's resolved ladder, not the estate's
        assert 'lcp_budget_policy_pct{profile="l2",side="warning"} 60.0000' in text
        assert 'lcp_budget_policy_pct{profile="l2",side="block"} 90.0000' in text
        # the estate layer carries the global override, not l2's
        assert 'lcp_budget_policy_pct{profile="all",side="warning"} 70.0000' in text
        assert 'lcp_budget_policy_pct{profile="all",side="block"} 100.0000' in text
        # HELP/TYPE survive, in the house shape
        joined = "\n".join(lines)
        assert "# TYPE lcp_budget_spend_pct gauge" in joined
        assert "# TYPE lcp_budget_policy_pct gauge" in joined

    def test_policy_emitted_without_budget_rows(self, temp_db):
        _, engine = temp_db
        _store(engine).set(sa.SETTINGS_KEY, json.dumps(
            {"l2": {"warn_pct": 55}}))
        text = "\n".join(self._lines(engine))
        # a configured subject with zero budget rows is state, not silence
        assert 'lcp_budget_policy_pct{profile="l2",side="warning"} 55.0000' in text

    def test_defaults_when_nothing_stored(self, temp_db):
        _, engine = temp_db
        with get_session(engine) as s:
            _seed(s, profile=None)
        text = "\n".join(self._lines(engine))
        # a global budget row reports under profile="all"
        assert 'lcp_budget_spend_pct{profile="all",name="L2 Cap"} 0.0000' in text
        assert 'lcp_budget_policy_pct{profile="all",side="warning"} 80.0000' in text


# ── the admin endpoint round-trips the same resolver ─────────────────────────

class TestEndpoint:
    def _get(self, engine):
        # _send_json takes the dict directly (it serialises itself) — no json.loads
        h = MagicMock()
        h.engine = engine
        AlertEndpoints._serve_alert_subject_thresholds(h)
        return h._send_json.call_args.args[0]

    def _put(self, engine, body):
        h = MagicMock()
        h.engine = engine
        h._read_body.return_value = body
        call = None
        AlertEndpoints._serve_alert_subject_thresholds_update(h)
        call = h._send_json.call_args
        return call.args[0], (call.kwargs or {}).get("status")

    def test_get_shape_and_put_round_trip(self, temp_db):
        _, engine = temp_db
        _store(engine)
        payload = self._get(engine)
        assert payload["settings_key"] == sa.SETTINGS_KEY
        assert payload["subjects"] == {}
        assert payload["defaults"]["warn_pct"] == 80.0

        out, _status = self._put(engine, {"thresholds": {
            "l2": {"warn_pct": 60}, "global": {"block_pct": 95}}})
        assert out["ok"] is True
        assert out["subjects"]["l2"]["warn_pct"] == 60.0
        # the GET now resolves the layered policy, proving one resolver end to end
        again = self._get(engine)
        assert again["subjects"]["l2"]["warn_pct"] == 60.0
        assert again["global"]["block_pct"] == 95.0

    def test_put_rejects_an_inverted_ladder(self, temp_db):
        _, engine = temp_db
        _store(engine)
        out, _ = self._put(engine, {"thresholds": {
            "l2": {"warn_pct": 90, "critical_pct": 50}}})
        assert "critical_pct" in out["error"]

    def test_put_validates_before_touching_the_store(self, temp_db):
        _, engine = temp_db
        store = _store(engine)
        store.set(sa.SETTINGS_KEY, json.dumps({"l2": {"warn_pct": 10}}))
        self._put(engine, {"thresholds": {"l2": {"warn_pct": "NaN!"}}})
        # the stored policy is untouched by a rejected write
        assert sa.policy_for("l2", sa.load(store))["warn_pct"] == 10.0
