"""CUR-282 — credit/balance alerts for every provider, raised by LCP itself.

The defect these pin: LCP displayed credits but never alerted on them. The
external watcher that used to cover this was deleted 2026-11-27, so commandcode
sat at 0.067 credits / 99.9% monthly and nothing anywhere made a sound.

Two halves are tested separately:

* ``credit_alerts.evaluate`` — pure decision logic over the REAL payload shapes
  read from prod ``cost_plugin_cache`` on 2026-12-06.
* ``CacheRefresher._scrape`` — the wiring, on the success path only, including
  that a scraping run survives a broken alert manager.
"""

import pytest

from src.api.credit_alerts import dedup_key, evaluate, thresholds
from src.api.cost_cache import CacheRefresher

# Real prod payloads, trimmed to the fields that matter.
DEEPSEEK_HEALTHY = {"balance": 5.11, "currency": "USD", "total_granted": 0.0,
                    "topped_up": 5.11}
COMMANDCODE_EXHAUSTED = {"monthly_credits_remaining": 0.0669346186, "weekly_pct": 0.0,
                         "five_hour_pct": 0.0}
COMMANDCODE2_HEALTHY = {"monthly_credits_remaining": 34.942411526, "weekly_pct": 100.0,
                        "weekly_used": 35.057}
OPENCODE_NO_LIMIT = {"source": "console-usage", "total_cost_usd": 0.0,
                     "limit_available": False,
                     "note": "no plan limit on a prepaid pay-as-you-go org"}
GEMINI_FLAT = {"billing": "flat", "metered": False,
               "summary": {"monthly": {"tokens": 37854912, "cost": 0.0, "requests": 876}}}


class TestBalanceProviders:
    def test_healthy_balance_is_silent(self):
        assert evaluate("deepseek", "balance", DEEPSEEK_HEALTHY) == []

    def test_low_balance_warns(self):
        out = evaluate("deepseek", "balance", {"balance": 0.5, "currency": "USD"})
        assert len(out) == 1
        assert out[0]["severity"] == "warning"
        assert "low balance" in out[0]["title"]

    def test_zero_balance_is_critical(self):
        out = evaluate("deepseek", "balance", {"balance": 0.0, "currency": "USD"})
        assert len(out) == 1
        assert out[0]["severity"] == "critical"
        assert "exhausted" in out[0]["title"]

    def test_negative_balance_is_critical(self):
        out = evaluate("x", "balance", {"balance": -3.2})
        assert out[0]["severity"] == "critical"

    def test_floor_is_respected_at_the_boundary(self):
        assert evaluate("x", "balance", {"balance": 2.0}, balance_floor_usd=2.0) == []
        assert evaluate("x", "balance", {"balance": 1.99}, balance_floor_usd=2.0)

    def test_currency_is_carried_into_the_message(self):
        out = evaluate("x", "balance", {"balance": 0.1, "currency": "EUR"})
        assert "EUR" in out[0]["message"]


class TestCreditProviders:
    def test_the_real_exhausted_commandcode_alert_fires(self):
        """The exact live condition that motivated the issue."""
        out = evaluate("commandcode", "subscription", COMMANDCODE_EXHAUSTED)
        assert len(out) == 1
        assert out[0]["severity"] == "critical"
        assert "credits exhausted" in out[0]["title"]

    def test_healthy_credits_are_silent(self):
        assert evaluate("commandcode2", "subscription", COMMANDCODE2_HEALTHY) == []

    def test_low_credits_warn(self):
        out = evaluate("x", "subscription", {"monthly_credits_remaining": 0.5})
        assert out[0]["severity"] == "warning"
        assert "low credits" in out[0]["title"]

    def test_critical_boundary(self):
        # 0.1 is the documented critical line: at or below it, out.
        assert evaluate("x", "subscription", {"monthly_credits_remaining": 0.1})[0]["severity"] == "critical"
        assert evaluate("x", "subscription", {"monthly_credits_remaining": 0.11})[0]["severity"] == "warning"


class TestProvidersWithoutAnAllowanceStaySilent:
    """Silence must be structural, not a provider allowlist that rots."""

    @pytest.mark.parametrize("provider,payload", [
        ("opencode", OPENCODE_NO_LIMIT),
        ("gemini", GEMINI_FLAT),
        ("gemini-sub", GEMINI_FLAT),
        ("anything", {"some": "other shape"}),
        ("anything", {}),
    ])
    def test_no_alert(self, provider, payload):
        assert evaluate(provider, "subscription", payload) == []
        assert evaluate(provider, "balance", payload) == []


class TestMalformedInputNeverRaises:
    @pytest.mark.parametrize("payload", [None, [], "text", 42, object()])
    def test_non_dict(self, payload):
        assert evaluate("x", "balance", payload) == []

    @pytest.mark.parametrize("payload", [
        {"balance": "5.11"},           # string, not a number
        {"balance": None},
        {"balance": True},             # bool must never read as 1
        {"monthly_credits_remaining": "low"},
        {"monthly_credits_remaining": False},
    ])
    def test_non_numeric_values(self, payload):
        assert evaluate("x", "balance", payload) == []
        assert evaluate("x", "subscription", payload) == []


class TestThresholds:
    def test_defaults(self):
        assert thresholds() == {"balance_floor_usd": 2.0, "credits_floor": 1.0,
                                "credits_critical": 0.1}

    def test_settings_json_overrides(self):
        class S:
            def get(self, key):
                return '{"balance_floor_usd": 10, "credits_floor": 5, "credits_critical": 2}'
        assert thresholds(S())["balance_floor_usd"] == 10.0
        assert thresholds(S())["credits_critical"] == 2.0

    def test_broken_json_falls_back_to_defaults(self):
        class S:
            def get(self, key):
                return "not json"
        assert thresholds(S())["balance_floor_usd"] == 2.0

    def test_raising_settings_reader_falls_back(self):
        class S:
            def get(self, key):
                raise RuntimeError("db gone")
        assert thresholds(S())["credits_floor"] == 1.0

    def test_negative_override_is_rejected(self):
        class S:
            def get(self, key):
                return '{"balance_floor_usd": -5}'
        assert thresholds(S())["balance_floor_usd"] == 2.0

    def test_settings_override_changes_the_verdict(self):
        class S:
            def get(self, key):
                return '{"balance_floor_usd": 10}'
        assert evaluate("x", "balance", {"balance": 5.0}) == []
        assert evaluate("x", "balance", {"balance": 5.0},
                        **thresholds(S()))[0]["severity"] == "warning"


class TestDedupKey:
    def test_stable_and_per_provider(self):
        assert dedup_key("deepseek", "balance") == "credit:deepseek:balance"
        assert dedup_key("deepseek", "balance") != dedup_key("commandcode", "subscription")

    def test_attached_to_every_decision(self):
        out = evaluate("deepseek", "balance", {"balance": 0.0})
        assert out[0]["dedup_key"] == "credit:deepseek:balance"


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


class _FakePlugin:
    def __init__(self, payload):
        self._payload = payload

    def fetch_balance(self):
        return self._payload

    def fetch_subscription(self):
        return self._payload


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


@pytest.fixture
def refresher():
    return CacheRefresher(_FakeCache(), _FakeSettings())


class TestRefresherWiring:
    def test_success_path_fires(self, refresher, monkeypatch):
        mgr = _FakeManager()
        monkeypatch.setattr("src.api.alert_manager.get_alert_manager",
                            lambda engine=None: mgr)
        refresher._scrape(("deepseek", "balance"), "deepseek", "balance",
                          _FakePlugin({"balance": 0.0, "currency": "USD"}))
        assert len(mgr.fired) == 1
        assert mgr.fired[0]["rule"] == "credit_low"
        assert mgr.fired[0]["dedup_key"] == "credit:deepseek:balance"
        assert mgr.fired[0]["severity"] == "critical"

    def test_healthy_payload_resolves_the_open_alert(self, refresher, monkeypatch):
        mgr = _FakeManager()
        monkeypatch.setattr("src.api.alert_manager.get_alert_manager",
                            lambda engine=None: mgr)
        refresher._scrape(("deepseek", "balance"), "deepseek", "balance",
                          _FakePlugin(DEEPSEEK_HEALTHY))
        assert mgr.fired == []
        assert mgr.resolved == ["credit:deepseek:balance"]

    def test_the_payload_is_still_cached_when_alerting_fails(self, refresher, monkeypatch):
        """A webhook bug must not cost us the numbers."""
        mgr = _FakeManager(boom=True)
        monkeypatch.setattr("src.api.alert_manager.get_alert_manager",
                            lambda engine=None: mgr)
        refresher._scrape(("deepseek", "balance"), "deepseek", "balance",
                          _FakePlugin({"balance": 0.0}))
        assert [(p, k) for p, k, _ in refresher._cache.set_calls] == [("deepseek", "balance")]

    def test_a_scrape_error_raises_no_credit_alert(self, refresher, monkeypatch):
        """A failed scrape is not evidence about the account."""
        mgr = _FakeManager()
        monkeypatch.setattr("src.api.alert_manager.get_alert_manager",
                            lambda engine=None: mgr)
        refresher._scrape(("deepseek", "balance"), "deepseek", "balance",
                          _FakePlugin({"_error": "auth_failed", "detail": "401"}))
        assert mgr.fired == []

    def test_none_payload_raises_no_credit_alert(self, refresher, monkeypatch):
        mgr = _FakeManager()
        monkeypatch.setattr("src.api.alert_manager.get_alert_manager",
                            lambda engine=None: mgr)
        refresher._scrape(("opencode", "balance"), "opencode", "balance",
                          _FakePlugin(None))
        assert mgr.fired == []
