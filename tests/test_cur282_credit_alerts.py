"""CUR-282 — credit/allowance alerts for every provider, raised by LCP itself.

The defect these pin: LCP displayed credits but never alerted on them. The
external watcher that used to cover this was deleted 2026-11-27, so commandcode
sat at 0.067 credits / 99.9% monthly and nothing anywhere made a sound.

The design these pin is bigger than "an alert fires": there must be ONE place a
floor is set. ``alert_thresholds`` already backed the Alerts page's Thresholds
panel, so these tests assert the evaluator reads THAT store — not a second one —
and honours both directions (``balance`` runs out downwards, ``monthly`` fills up
forwards). A parallel threshold store is the regression here, not an acceptable
implementation detail.

Two halves are tested:

* ``credit_alerts.evaluate_provider`` / ``evaluate_pass`` — decision logic over
  the REAL payload shapes read from prod ``cost_plugin_cache`` on 2026-12-06.
* ``CacheRefresher._evaluate_credit_alerts`` — the wiring, once per pass,
  including that scraping survives a broken alert manager.
"""

import pytest

from datetime import datetime, timedelta, timezone

from src.api import alert_thresholds as at
from src.api.credit_alerts import dedup_key, evaluate_pass, evaluate_provider
from src.api.cost_cache import CacheRefresher

# Real prod payloads, trimmed to the fields that matter, with a fresh fetched_at
# so staleness does not mask the logic under test.
#
# FRESH is COMPUTED, never a literal. It was a literal ("2026-12-06T20:38:00+00:00")
# and that made the whole file a bomb: `alert_thresholds.STALE_AFTER_MIN` is 120,
# so from 22:38 on the day it was written every fixture read as stale, the
# evaluator correctly said nothing, and 12 assertions failed. The tests were
# right about the code and wrong about the clock.
FRESH = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()

DEEPSEEK_HEALTHY = {"balance": 5.11, "currency": "USD", "fetched_at": FRESH}
DEEPSEEK_LOW = {"balance": 1.00, "currency": "USD", "fetched_at": FRESH}
DEEPSEEK_EMPTY = {"balance": 0.0, "currency": "USD", "fetched_at": FRESH}

# commandcode's REAL shape: the monthly window is reported as % USED, not credits left.
COMMANDCODE_EXHAUSTED = {"monthly_pct": 99.9, "weekly_pct": 0.0, "five_hour_pct": 0.0,
                         "monthly_credits_remaining": 0.0669, "fetched_at": FRESH}
COMMANDCODE2_HEALTHY = {"monthly_pct": 12.0, "weekly_pct": 100.0,
                        "monthly_credits_remaining": 34.94, "fetched_at": FRESH}
OPENCODE_NO_LIMIT = {"limit_available": False, "total_cost_usd": 0.0, "fetched_at": FRESH}
GEMINI_FLAT = {"billing": "flat", "metered": False, "fetched_at": FRESH}


def _merged(**overrides):
    """``alert_thresholds.effective()`` shape with targeted overrides."""
    base = {"deepseek": {"balance": {"direction": "below", "warn": 2.0,
                                     "critical": 0.5, "enabled": True}},
            "commandcode": {"monthly": {"direction": "above", "warn": 80.0,
                                        "critical": 90.0, "enabled": True}}}
    for prov, windows in overrides.items():
        base.setdefault(prov, {}).update(windows)
    return base


class TestBalanceRunsOutDownwards:
    def test_healthy_is_silent_but_healthy(self):
        d, healthy = evaluate_provider("deepseek", _merged(), {"deepseek": DEEPSEEK_HEALTHY}, {})
        assert d == []
        assert healthy == ["balance"], "a readable in-floor window must be resolvable"

    def test_below_warn_warns(self):
        d, _ = evaluate_provider("deepseek", _merged(), {"deepseek": DEEPSEEK_LOW}, {})
        assert len(d) == 1 and d[0]["severity"] == "warning"

    def test_at_or_below_critical_is_critical(self):
        d, _ = evaluate_provider("deepseek", _merged(), {"deepseek": DEEPSEEK_EMPTY}, {})
        assert len(d) == 1 and d[0]["severity"] == "critical"

    def test_boundary_is_inclusive_on_critical(self):
        d, _ = evaluate_provider("deepseek", _merged(),
                                 {"deepseek": {"balance": 0.5, "fetched_at": FRESH}}, {})
        assert d[0]["severity"] == "critical"

    def test_warn_boundary_is_just_below(self):
        d, _ = evaluate_provider("deepseek", _merged(),
                                 {"deepseek": {"balance": 2.0, "fetched_at": FRESH}}, {})
        assert d == [], "exactly at the warn floor is not yet a warning"


class TestAllowanceFillsUpForwards:
    """The case a below-only implementation would have missed entirely."""

    def test_the_real_exhausted_commandcode_alerts(self):
        d, _ = evaluate_provider("commandcode", _merged(), {},
                                 {"commandcode": COMMANDCODE_EXHAUSTED})
        assert len(d) == 1
        assert d[0]["severity"] == "critical"
        assert d[0]["window"] == "monthly"
        assert d[0]["dedup_key"] == "credit:commandcode:monthly"

    def test_healthy_allowance_is_silent(self):
        merg = _merged(commandcode2={"monthly": {"direction": "above", "warn": 80.0,
                                                "critical": 90.0, "enabled": True}})
        d, healthy = evaluate_provider("commandcode2", merg, {},
                                       {"commandcode2": COMMANDCODE2_HEALTHY})
        assert d == []
        assert "monthly" in healthy

    def test_a_window_with_no_floor_configured_is_not_judged(self):
        """No floor set in the panel means no opinion — not "healthy"."""
        d, healthy = evaluate_provider("commandcode2", _merged(), {},
                                       {"commandcode2": COMMANDCODE2_HEALTHY})
        assert d == [] and healthy == []

    def test_warn_band(self):
        d, _ = evaluate_provider("commandcode", _merged(), {},
                                 {"commandcode": {"monthly_pct": 85.0, "fetched_at": FRESH}})
        assert d[0]["severity"] == "warning"

    def test_above_direction_is_reported_in_the_message(self):
        d, _ = evaluate_provider("commandcode", _merged(), {},
                                 {"commandcode": COMMANDCODE_EXHAUSTED})
        assert "at or above" in d[0]["message"]


class TestNoAllowanceStaysSilent:
    @pytest.mark.parametrize("payload", [OPENCODE_NO_LIMIT, GEMINI_FLAT, {}])
    def test_nothing_to_read_means_no_alert_and_no_resolve(self, payload):
        d, healthy = evaluate_provider("gemini", _merged(), {}, {"gemini": payload})
        assert d == []
        assert healthy == [], "an absent figure is not evidence — do not resolve on it"


class TestStalenessIsNotEvidence:
    def test_stale_payload_neither_alerts_nor_resolves(self):
        stale = {"balance": 0.0, "fetched_at": "2026-11-01T00:00:00+00:00"}
        d, healthy = evaluate_provider("deepseek", _merged(), {"deepseek": stale}, {})
        assert d == [], "a six-day-old zero must not raise a fresh alarm"
        assert healthy == [], "and must not clear a real one either"

    def test_missing_fetched_at_counts_as_stale(self):
        d, healthy = evaluate_provider("deepseek", _merged(),
                                       {"deepseek": {"balance": 0.0}}, {})
        assert d == [] and healthy == []


class TestOneStoreOnly:
    """The regression guard: the panel's store must drive the alert."""

    def test_operator_floor_from_settings_changes_the_verdict(self):
        class S:
            def get(self, key, default=None):
                if key == at.SETTINGS_KEY:
                    return '{"deepseek": {"balance": {"warn": 10.0, "critical": 5.0}}}'
                return default

        merged = at.effective(S())
        d, _ = evaluate_provider("deepseek", merged,
                                 {"deepseek": {"balance": 5.11, "fetched_at": FRESH}}, {})
        assert d and d[0]["severity"] == "warning", (
            "a floor set in the Thresholds panel must be the floor the alert applies"
        )

    def test_no_second_threshold_store_exists(self):
        """If a parallel store creeps back in, this fails."""
        import inspect
        import src.api.credit_alerts as ca

        src = inspect.getsource(ca)
        assert "credit_alert_thresholds" not in src, "second threshold key is back"
        assert "DEFAULT_BALANCE_FLOOR" not in src, "floors belong to alert_thresholds"

    def test_disabled_floor_is_skipped(self):
        merg = _merged(deepseek={"balance": {"direction": "below", "warn": 2.0,
                                             "critical": 0.5, "enabled": False}})
        d, healthy = evaluate_provider("deepseek", merg, {"deepseek": DEEPSEEK_EMPTY}, {})
        assert d == [] and healthy == []


class TestMalformedInputNeverRaises:
    @pytest.mark.parametrize("payload", [None, [], "text", 42])
    def test_non_dict_payloads(self, payload):
        d, _ = evaluate_provider("x", _merged(), {"x": payload}, {"x": payload})
        assert d == []

    @pytest.mark.parametrize("value", ["5.11", None, True, False])
    def test_non_numeric_figures(self, value):
        d, _ = evaluate_provider("deepseek", _merged(),
                                 {"deepseek": {"balance": value, "fetched_at": FRESH}}, {})
        assert d == [], f"{value!r} must not be read as a number"


class TestEvaluatePassCoversEveryProvider:
    def test_multiple_providers_in_one_pass(self):
        class S:
            def get(self, key, default=None):
                return default

        balances = {"deepseek": DEEPSEEK_EMPTY}
        subs = {"commandcode": COMMANDCODE_EXHAUSTED, "gemini": GEMINI_FLAT}
        d, healthy = evaluate_pass(S(), balances, subs)
        fired = {x["dedup_key"] for x in d}
        assert "credit:deepseek:balance" in fired
        assert "credit:commandcode:monthly" in fired
        assert not any(k.startswith("credit:gemini") for k in fired)

    def test_dedup_key_shape(self):
        assert dedup_key("deepseek", "balance") == "credit:deepseek:balance"


# ── wiring: the refresher, not just the pure function ──────────────────────


class _FakeCache:
    def __init__(self):
        self._engine = None
        self.set_calls = []

    def set(self, prov, kind, payload, stale_error=None):
        self.set_calls.append((prov, kind, payload))

    def get(self, prov, kind):
        return None


class _FakeSettings:
    def get_ttl_minutes(self, provider=None):
        return 30

    def get(self, key, default=None):
        return default


class _FakeManager:
    def __init__(self, boom=False):
        self.fired = []
        self.resolved = []
        self.boom = boom

    def fire(self, **kw):
        if self.boom:
            raise RuntimeError("webhook exploded")
        self.fired.append(kw)
        return kw

    def resolve(self, key):
        self.resolved.append(key)
        return True


class _FakeRegistry:
    providers = ["deepseek", "commandcode", "gemini"]

    def for_provider(self, name):
        return object()


class _NoPluginRegistry:
    """A registry whose providers exist but expose no plugin."""
    providers = ["deepseek"]

    def for_provider(self, name):
        return None


@pytest.fixture
def refresher():
    return CacheRefresher(_FakeCache(), _FakeSettings())


class TestRefresherWiring:
    def test_pass_evaluates_and_fires(self, refresher, monkeypatch):
        """The pass hook raises for a provider over its floor."""
        mgr = _FakeManager()
        monkeypatch.setattr("src.api.alert_manager.get_alert_manager",
                            lambda engine=None: mgr)
        monkeypatch.setattr("src.api.cost_cache.cached_plugin_payloads",
                            lambda cache, kind, registry: (
                                {"deepseek": {"balance": 0.0, "fetched_at": FRESH}}
                                if kind == "balance" else {}))
        refresher._evaluate_credit_alerts(_FakeRegistry())
        assert [f["rule"] for f in mgr.fired] == ["credit_low"]
        assert mgr.fired[0]["dedup_key"] == "credit:deepseek:balance"

    def test_healthy_window_resolves(self, refresher, monkeypatch):
        mgr = _FakeManager()
        monkeypatch.setattr("src.api.alert_manager.get_alert_manager",
                            lambda engine=None: mgr)
        monkeypatch.setattr("src.api.cost_cache.cached_plugin_payloads",
                            lambda cache, kind, registry: (
                                {"deepseek": DEEPSEEK_HEALTHY} if kind == "balance" else {}))
        refresher._evaluate_credit_alerts(_FakeRegistry())
        assert mgr.fired == []
        assert mgr.resolved == ["credit:deepseek:balance"]

    def test_a_raising_manager_does_not_break_scraping(self, refresher, monkeypatch):
        mgr = _FakeManager(boom=True)
        monkeypatch.setattr("src.api.alert_manager.get_alert_manager",
                            lambda engine=None: mgr)
        monkeypatch.setattr("src.api.cost_cache.cached_plugin_payloads",
                            lambda cache, kind, registry: (
                                {"deepseek": {"balance": 0.0, "fetched_at": FRESH}}
                                if kind == "balance" else {}))
        refresher._evaluate_credit_alerts(_FakeRegistry())  # must not raise

    def test_a_broken_evaluator_does_not_break_scraping(self, refresher, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("evaluator exploded")
        monkeypatch.setattr("src.api.credit_alerts.evaluate_pass", boom)
        refresher._evaluate_credit_alerts(_FakeRegistry())  # must not raise

    def test_the_pass_actually_calls_the_evaluator(self, refresher, monkeypatch):
        """Pin the CALL SITE, not just the function.

        Without this, deleting the hook from ``_pass`` leaves every other test
        green while the alert stops being raised in production — which is exactly
        the kind of silent unwiring this issue exists to prevent.
        """
        called = []
        monkeypatch.setattr(refresher, "_evaluate_credit_alerts",
                            lambda registry: called.append(registry))
        # No plugins: the scrape loop is effectively a no-op, so this test can only
        # pass if the hook is reached on its own — not as a side effect of scraping.
        monkeypatch.setattr(refresher, "_registry_getter", lambda: _NoPluginRegistry())
        refresher._pass()
        assert called, "the refresher pass must evaluate credit alerts after scraping"
