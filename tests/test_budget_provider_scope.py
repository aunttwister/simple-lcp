"""Provider-scoped budgets (alembic 044) — window math, ledger spend, chain gate.

The three things this file exists to prove, none of which the old counter could do:

1. a budget can be scoped to ONE provider, and hitting that cap skips only that
   provider's chain step (the profile keeps serving on a fallback);
2. ``period='monthly'`` really resets, because spend is a window sum rather than a
   counter nobody clears;
3. an exceeded budget stops blocking when its window rolls over — the latch bug.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from src.api import budget_scope
from src.api.exceptions import ProviderBudgetExceededError
from src.api.models import ApiKey, Budget, Request, get_session
from src.server.handler import LCPHandler


# ── window math ───────────────────────────────────────────────────────────

class TestWindows:
    def test_monthly_starts_at_month_begin(self):
        now = datetime(2026, 12, 5, 17, 42, 3, tzinfo=timezone.utc)
        start, end = budget_scope.window_bounds("monthly", now)
        assert start == "2026-12-01T00:00:00+00:00"
        assert end == "2027-01-01T00:00:00+00:00"

    def test_month_wrap_across_year(self):
        now = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)
        _, end = budget_scope.window_bounds("monthly", now)
        assert end == "2027-01-01T00:00:00+00:00"

    def test_february_short_month(self):
        now = datetime(2027, 2, 28, 12, 0, tzinfo=timezone.utc)
        start, end = budget_scope.window_bounds("monthly", now)
        assert start == "2027-02-01T00:00:00+00:00"
        assert end == "2027-03-01T00:00:00+00:00"

    def test_december_to_january(self):
        now = datetime(2026, 12, 15, tzinfo=timezone.utc)
        start, end = budget_scope.window_bounds("monthly", now)
        assert start.startswith("2026-12-01")
        assert end.startswith("2027-01-01")

    def test_total_has_no_far_edge(self):
        start, end = budget_scope.window_bounds("total", datetime(2026, 12, 5, tzinfo=timezone.utc))
        assert start == "1970-01-01T00:00:00+00:00"
        assert end is None

    def test_unknown_period_falls_back_to_monthly(self):
        """A typo must not silently turn a monthly cap into a lifetime one."""
        now = datetime(2026, 12, 5, tzinfo=timezone.utc)
        assert budget_scope.window_bounds("weekly", now) == budget_scope.window_bounds("monthly", now)
        assert budget_scope.window_bounds(None, now) == budget_scope.window_bounds("monthly", now)


# ── ledger spend ──────────────────────────────────────────────────────────

def _req(session, *, cost, provider="commandcode", profile="l2", key_id=None, when=None):
    session.add(Request(
        timestamp=(when or datetime.now(timezone.utc)).isoformat(),
        profile=profile, model="m", provider=provider, cost=cost, api_key_id=key_id,
    ))
    session.commit()


class TestLedgerSpend:
    def test_sums_only_the_named_provider(self, temp_db):
        _, engine = temp_db
        with get_session(engine) as s:
            _req(s, cost=2.0, provider="gemini-api")
            _req(s, cost=99.0, provider="commandcode")
            assert budget_scope.spend_for(s, provider="gemini-api") == 2.0

    def test_sums_only_the_named_profile(self, temp_db):
        _, engine = temp_db
        with get_session(engine) as s:
            _req(s, cost=3.0, profile="l2")
            _req(s, cost=7.0, profile="career")
            assert budget_scope.spend_for(s, profile="l2") == 3.0

    def test_sums_only_the_named_key(self, temp_db):
        _, engine = temp_db
        with get_session(engine) as s:
            _req(s, cost=4.0, key_id=11)
            _req(s, cost=6.0, key_id=12)
            assert budget_scope.spend_for(s, key_id=11) == 4.0

    def test_excludes_previous_month(self, temp_db):
        _, engine = temp_db
        now = datetime.now(timezone.utc)
        last_month = now.replace(day=1) - timedelta(days=1)
        with get_session(engine) as s:
            _req(s, cost=50.0, when=last_month)
            _req(s, cost=5.0)
            assert budget_scope.spend_for(s, profile="l2", period="monthly") == 5.0

    def test_total_keeps_history(self, temp_db):
        _, engine = temp_db
        now = datetime.now(timezone.utc)
        last_month = now.replace(day=1) - timedelta(days=1)
        with get_session(engine) as s:
            _req(s, cost=50.0, when=last_month)
            _req(s, cost=5.0)
            assert budget_scope.spend_for(s, profile="l2", period="total") == 55.0

    def test_empty_ledger_is_zero_not_none(self, temp_db):
        _, engine = temp_db
        with get_session(engine) as s:
            assert budget_scope.spend_for(s, provider="gemini-api") == 0.0

    def test_scopes_combine(self, temp_db):
        _, engine = temp_db
        with get_session(engine) as s:
            _req(s, cost=1.0, provider="gemini-api", profile="l2")
            _req(s, cost=2.0, provider="gemini-api", profile="career")
            _req(s, cost=4.0, provider="deepseek", profile="l2")
            assert budget_scope.spend_for(
                s, provider="gemini-api", profile="l2") == 1.0


# ── exceeded / snapshot ───────────────────────────────────────────────────

class TestExceeded:
    def test_zero_amount_is_not_a_cap(self):
        b = Budget(name="x", amount=0.0)
        assert budget_scope.is_exceeded(b, 500.0) is False

    def test_reaching_the_cap_is_exceeded(self):
        b = Budget(name="x", amount=10.0)
        assert budget_scope.is_exceeded(b, 10.0) is True
        assert budget_scope.is_exceeded(b, 9.99) is False

    def test_snapshot_reports_window_and_pct(self, temp_db):
        _, engine = temp_db
        with get_session(engine) as s:
            _req(s, cost=2.5, provider="gemini-api")
            b = Budget(name="gem", provider="gemini-api", amount=10.0, period="monthly")
            s.add(b)
            s.commit()
            snap = budget_scope.snapshot(b, s)
            assert snap["current_spend"] == 2.5
            assert snap["spend_pct"] == 25.0
            assert snap["remaining"] == 7.5
            assert snap["exceeded"] is False
            assert snap["window_end"] is not None

    def test_snapshot_ignores_the_stored_counter(self, temp_db):
        """current_spend is a cache: a stale value must not become the answer."""
        _, engine = temp_db
        with get_session(engine) as s:
            b = Budget(name="gem", provider="gemini-api", amount=10.0,
                       current_spend=999.0, period="monthly")
            s.add(b)
            s.commit()
            assert budget_scope.snapshot(b, s)["current_spend"] == 0.0


# ── the handler gate ──────────────────────────────────────────────────────

def _handler(engine):
    h = LCPHandler.__new__(LCPHandler)
    h.engine = engine
    return h


class TestProviderGate:
    def _budget(self, engine, **kw):
        kw.setdefault("name", "Gem cap")
        kw.setdefault("provider", "gemini-api")
        kw.setdefault("amount", 10.0)
        kw.setdefault("action", "block")
        kw.setdefault("period", "monthly")
        with get_session(engine) as s:
            b = Budget(**kw)
            s.add(b)
            s.commit()
            return b.id

    def test_under_cap_passes(self, temp_db):
        _, engine = temp_db
        self._budget(engine)
        with get_session(engine) as s:
            _req(s, cost=1.0, provider="gemini-api")
        assert _handler(engine).provider_budget_gate("gemini-api") is None

    def test_at_cap_returns_name(self, temp_db):
        _, engine = temp_db
        self._budget(engine)
        with get_session(engine) as s:
            _req(s, cost=10.0, provider="gemini-api")
        assert _handler(engine).provider_budget_gate("gemini-api") == "Gem cap"

    def test_another_providers_spend_does_not_count(self, temp_db):
        _, engine = temp_db
        self._budget(engine)
        with get_session(engine) as s:
            _req(s, cost=500.0, provider="commandcode")
        assert _handler(engine).provider_budget_gate("gemini-api") is None

    def test_log_action_never_gates(self, temp_db):
        _, engine = temp_db
        self._budget(engine, action="log")
        with get_session(engine) as s:
            _req(s, cost=99.0, provider="gemini-api")
        assert _handler(engine).provider_budget_gate("gemini-api") is None

    def test_profile_scoped_budget_does_not_gate_a_provider(self, temp_db):
        """Only a provider-scoped budget gates a step; a profile cap is a request block."""
        _, engine = temp_db
        self._budget(engine, provider=None, profile="l2")
        with get_session(engine) as s:
            _req(s, cost=99.0, provider="gemini-api", profile="l2")
        assert _handler(engine).provider_budget_gate("gemini-api") is None

    def test_fails_open_when_the_lookup_breaks(self, temp_db):
        _, engine = temp_db
        h = LCPHandler.__new__(LCPHandler)
        h.engine = None  # get_session(None) raises
        assert h.provider_budget_gate("gemini-api") is None


# ── request block vs step skip ────────────────────────────────────────────

class TestBlockScopes:
    def test_provider_budget_is_excluded_from_the_request_block(self, temp_db):
        _, engine = temp_db
        with get_session(engine) as s:
            s.add(Budget(name="Gem cap", provider="gemini-api", amount=1.0,
                         period="monthly", action="block", threshold_pct="80",
                         status="active", current_spend=0.0))
            s.commit()
            _req(s, cost=5.0, provider="gemini-api")
        h = _handler(engine)
        assert h._check_budget_block("l2") is None          # the request is not refused
        assert h.provider_budget_gate("gemini-api") == "Gem cap"  # the step is skipped

    def test_profile_budget_still_blocks_the_request(self, temp_db):
        _, engine = temp_db
        with get_session(engine) as s:
            s.add(Budget(name="L2 cap", profile="l2", amount=1.0, period="monthly",
                         action="block", threshold_pct="80", status="active",
                         current_spend=0.0))
            s.commit()
            _req(s, cost=5.0, profile="l2")
        assert _handler(engine)._check_budget_block("l2") == "L2 cap"


# ── chain gate wiring in try_chain ────────────────────────────────────────

class TestTryChainGate:
    """``budget_gate`` is threaded into try_chain and skips exactly that step."""

    def _profile_cfg(self):
        return {
            "chain": [
                {"provider": "gemini-api", "model": "gemini-4-neon"},
                {"provider": "deepseek", "model": "deepseek-chat"},
            ]
        }

    def _config(self):
        cfg = MagicMock()
        cfg.providers = {
            "gemini-api": {"api_base": "https://g.example/v1", "type": "gemini_api"},
            "deepseek": {"api_base": "https://d.example/v1", "type": "openai"},
        }
        cfg.model_limits = {}
        cfg.profiles = {"l2": self._profile_cfg()}
        cfg.settings = {}
        cfg.raw = {}
        return cfg

    def test_blocked_provider_falls_over_to_the_next(self):
        from src.api.request_pipeline import try_chain

        calls = []

        def gate(provider):
            calls.append(provider)
            return "Gem cap" if provider == "gemini-api" else None

        with patch("src.api.request_pipeline.forward_request",
                   return_value=({"ok": True}, 200)) as fwd:
            body = {"messages": [{"role": "user", "content": "hi"}], "model": "x"}
            resp, status, provider, model = try_chain(
                "l2", self._profile_cfg(), body, self._config(), budget_gate=gate)
        assert provider == "deepseek"
        assert status == 200
        # The gate was consulted for the first step and the chain moved on.
        assert calls[0] == "gemini-api"

    def test_all_blocked_raises_402(self):
        from src.api.request_pipeline import try_chain

        with patch("src.api.request_pipeline.forward_request") as fwd:
            body = {"messages": [{"role": "user", "content": "hi"}], "model": "x"}
            with pytest.raises(ProviderBudgetExceededError) as exc:
                try_chain("l2", self._profile_cfg(), body, self._config(),
                          budget_gate=lambda p: "Gem cap")
        assert exc.value.status_code == 402
        fwd.assert_not_called()

    def test_no_gate_means_no_gating(self):
        """Every existing caller passes no gate: behaviour must be unchanged."""
        from src.api.request_pipeline import try_chain

        with patch("src.api.request_pipeline.forward_request",
                   return_value=({"ok": True}, 200)):
            body = {"messages": [{"role": "user", "content": "hi"}], "model": "x"}
            _, _, provider, _ = try_chain("l2", self._profile_cfg(), body, self._config())
        assert provider == "gemini-api"

    def test_raising_gate_is_ignored(self):
        """A budget lookup that throws must not take the chain down."""
        from src.api.request_pipeline import try_chain

        def gate(provider):
            raise RuntimeError("db gone")

        with patch("src.api.request_pipeline.forward_request",
                   return_value=({"ok": True}, 200)):
            body = {"messages": [{"role": "user", "content": "hi"}], "model": "x"}
            _, _, provider, _ = try_chain("l2", self._profile_cfg(), body, self._config(),
                                          budget_gate=gate)
        assert provider == "gemini-api"


# ── record_cost stamps the key ────────────────────────────────────────────

class TestRecordCostKeyStamp:
    def test_api_key_id_is_persisted(self, temp_db):
        from src.api.request_pipeline import record_cost

        _, engine = temp_db
        with get_session(engine) as s:
            k = ApiKey(key_hash="h", key_prefix="sk", name="K",
                       allowed_profiles="l2", spend_limit=0, total_spend=0,
                       status="active")
            s.add(k)
            s.commit()
            kid = k.id
        record_cost(engine, "l2", "m", "gemini-api",
                    {"cost": 0.5, "prompt_tokens": 10, "completion_tokens": 5,
                     "cache_hit_tokens": 0, "cache_miss_tokens": 0, "latency_ms": 12},
                    True, None, [], api_key_id=kid)
        with get_session(engine) as s:
            row = s.query(Request).first()
            assert row.api_key_id == kid
            assert row.cost == 0.5

    def test_unauthenticated_call_leaves_null(self, temp_db):
        from src.api.request_pipeline import record_cost

        _, engine = temp_db
        record_cost(engine, "l2", "m", "gemini-api",
                    {"cost": 0.1, "prompt_tokens": 1, "completion_tokens": 1,
                     "cache_hit_tokens": 0, "cache_miss_tokens": 0, "latency_ms": 1},
                    True, None, [])
        with get_session(engine) as s:
            assert s.query(Request).first().api_key_id is None


# ── percentage budgets: measured by the vendor, not in dollars ─────────────

def _reader(mapping):
    """pct_reader stub: {"provider:window": {...}} -> what the cache would say."""
    def _read(provider, window):
        return mapping.get(f"{provider}:{window}")
    return _read


class TestPctBudgets:
    """A subscription's allowance is capped as a %, because its tokens have no price."""

    def _budget(self, engine, **kw):
        kw.setdefault("name", "5h cap")
        kw.setdefault("provider", "opencode")
        kw.setdefault("unit", "pct")
        kw.setdefault("window", "five_hour")
        kw.setdefault("amount", 85.0)
        kw.setdefault("action", "block")
        kw.setdefault("status", "active")
        with get_session(engine) as s:
            b = Budget(**kw)
            s.add(b)
            s.commit()
            return b.id

    def test_under_the_cap_passes(self, temp_db):
        _, engine = temp_db
        self._budget(engine)
        r = _reader({"opencode:five_hour": {"pct": 60.0, "age_s": 30, "reset_s": 9000}})
        with get_session(engine) as s:
            assert budget_scope.provider_blocked(s, "opencode", pct_reader=r) is None

    def test_at_the_cap_blocks(self, temp_db):
        _, engine = temp_db
        self._budget(engine)
        r = _reader({"opencode:five_hour": {"pct": 85.0, "age_s": 30, "reset_s": 9000}})
        with get_session(engine) as s:
            assert budget_scope.provider_blocked(s, "opencode", pct_reader=r) == "5h cap"

    def test_over_the_cap_blocks(self, temp_db):
        _, engine = temp_db
        self._budget(engine)
        r = _reader({"opencode:five_hour": {"pct": 97.5, "age_s": 30, "reset_s": 60}})
        with get_session(engine) as s:
            assert budget_scope.provider_blocked(s, "opencode", pct_reader=r) == "5h cap"

    def test_no_reading_fails_open(self, temp_db):
        """A dead scraper is not a spending event: do not refuse traffic for it."""
        _, engine = temp_db
        self._budget(engine)
        with get_session(engine) as s:
            assert budget_scope.provider_blocked(s, "opencode", pct_reader=_reader({})) is None

    def test_no_reader_at_all_fails_open(self, temp_db):
        _, engine = temp_db
        self._budget(engine)
        with get_session(engine) as s:
            assert budget_scope.provider_blocked(s, "opencode") is None

    def test_stale_reading_fails_open(self, temp_db):
        _, engine = temp_db
        self._budget(engine)
        r = _reader({"opencode:five_hour": {"pct": 99.0, "age_s": 7200, "reset_s": 9000}})
        with get_session(engine) as s:
            assert budget_scope.provider_blocked(s, "opencode", pct_reader=r) is None

    def test_reading_just_inside_the_age_limit_blocks(self, temp_db):
        _, engine = temp_db
        self._budget(engine)
        r = _reader({"opencode:five_hour": {"pct": 99.0, "age_s": 3500, "reset_s": 9000}})
        with get_session(engine) as s:
            assert budget_scope.provider_blocked(s, "opencode", pct_reader=r) == "5h cap"

    def test_zero_pct_with_no_open_window_is_a_real_zero(self, temp_db):
        """commandcode publishes reset_sec 0 + pct 0.0 when no window is open."""
        _, engine = temp_db
        self._budget(engine)
        r = _reader({"opencode:five_hour": {"pct": 0.0, "age_s": 10, "reset_s": 0}})
        with get_session(engine) as s:
            assert budget_scope.provider_blocked(s, "opencode", pct_reader=r) is None
        assert budget_scope.pct_reading(r, "opencode", "five_hour") == (0.0, "vendor")

    def test_rolled_over_window_fails_open(self, temp_db):
        """A 99% from a window whose own countdown expired describes nothing."""
        _, engine = temp_db
        self._budget(engine)
        r = _reader({"opencode:five_hour": {"pct": 99.0, "age_s": 10, "reset_s": 0}})
        with get_session(engine) as s:
            assert budget_scope.provider_blocked(s, "opencode", pct_reader=r) is None

    def test_reader_that_raises_fails_open(self, temp_db):
        _, engine = temp_db
        self._budget(engine)

        def boom(provider, window):
            raise RuntimeError("scraper exploded")

        with get_session(engine) as s:
            assert budget_scope.provider_blocked(s, "opencode", pct_reader=boom) is None

    def test_other_window_does_not_gate(self, temp_db):
        _, engine = temp_db
        self._budget(engine, window="weekly")
        r = _reader({"opencode:five_hour": {"pct": 99.0, "age_s": 10, "reset_s": 100},
                     "opencode:weekly": {"pct": 20.0, "age_s": 10, "reset_s": 100}})
        with get_session(engine) as s:
            assert budget_scope.provider_blocked(s, "opencode", pct_reader=r) is None

    def test_log_action_never_blocks(self, temp_db):
        _, engine = temp_db
        self._budget(engine, action="log")
        r = _reader({"opencode:five_hour": {"pct": 99.0, "age_s": 10, "reset_s": 100}})
        with get_session(engine) as s:
            assert budget_scope.provider_blocked(s, "opencode", pct_reader=r) is None

    def test_snapshot_reports_vendor_source(self, temp_db):
        _, engine = temp_db
        bid = self._budget(engine)
        r = _reader({"opencode:five_hour": {"pct": 68.0, "age_s": 10, "reset_s": 100}})
        with get_session(engine) as s:
            b = s.get(Budget, bid)
            snap = budget_scope.snapshot(b, s, pct_reader=r)
            assert snap["unit"] == "pct"
            assert snap["window"] == "five_hour"
            assert snap["measured_source"] == "vendor"
            assert snap["current_spend"] == 68.0
            assert snap["spend_pct"] == 80.0          # 68 of an 85 cap
            assert snap["exceeded"] is False

    def test_snapshot_without_a_reading_is_null_not_zero(self, temp_db):
        _, engine = temp_db
        bid = self._budget(engine)
        with get_session(engine) as s:
            b = s.get(Budget, bid)
            snap = budget_scope.snapshot(b, s, pct_reader=_reader({}))
            assert snap["current_spend"] is None
            assert snap["exceeded"] is False
            assert "no reading" in snap["measured_source"]

    def test_unmeasurable_row_is_not_reset_to_zero(self, temp_db):
        """A scraper gap must not rewrite the row to 0% and re-arm every threshold."""
        _, engine = temp_db
        bid = self._budget(engine)
        with get_session(engine) as s:
            b = s.get(Budget, bid)
            b.current_spend = 40.0
            b.last_spend_pct = 47.0
            s.commit()
        h = _handler(engine)
        with patch.object(h, "provider_pct_reader", return_value=None):
            h._increment_budget_spend("l2", 0.0)
        with get_session(engine) as s:
            b = s.get(Budget, bid)
            assert b.current_spend == 40.0
            assert b.last_spend_pct == 47.0

    def test_pct_breach_alert_names_the_window(self, temp_db):
        _, engine = temp_db
        bid = self._budget(engine, threshold_pct="80", amount=100.0)
        h = _handler(engine)
        with patch.object(h, "provider_pct_reader",
                          return_value={"pct": 88.0, "age_s": 5, "reset_s": 900}):
            with patch("src.server.handler.get_alert_manager") as m:
                am = MagicMock()
                m.return_value = am
                h._track_budget_spend("l2", 0.0)
        assert am.fire.called
        kwargs = am.fire.call_args[1]
        assert "88" in kwargs["message"] or "five_hour" in kwargs["message"]
        assert "%" in kwargs["message"]
        assert "$" not in kwargs["message"]


class TestHandlerWiring:
    """The gate the handler hands the pipeline must read the SAME cache the page does.

    This is here because the first version of this feature passed every unit test and
    still gated nothing on the live box: the handler carried its own copy of the reader
    that only looked at ``kind='balance'``, while commandcode and gemini-sub write
    ``kind='subscription'``. Unit tests injected a reader; production did not.
    """

    def _seed(self, engine, provider, kind, payload):
        from src.api.cost_cache import CostPluginCache
        CostPluginCache(engine).set(provider, kind, payload)

    def test_gate_blocks_from_a_subscription_kind_reading(self, temp_db):
        _, engine = temp_db
        self._seed(engine, "commandcode2", "subscription",
                   {"weekly_pct": 100.0, "weekly_reset_sec": 200000})
        with get_session(engine) as s:
            s.add(Budget(name="CC2 weekly", provider="commandcode2", unit="pct",
                         window="weekly", amount=90.0, action="block", status="active",
                         period="monthly", threshold_pct="80"))
            s.commit()
        h = _handler(engine)
        assert h.provider_budget_gate("commandcode2") == "CC2 weekly"

    def test_gate_serves_when_under_the_cap(self, temp_db):
        _, engine = temp_db
        self._seed(engine, "commandcode2", "subscription",
                   {"weekly_pct": 10.0, "weekly_reset_sec": 200000})
        with get_session(engine) as s:
            s.add(Budget(name="CC2 weekly", provider="commandcode2", unit="pct",
                         window="weekly", amount=90.0, action="block", status="active",
                         period="monthly", threshold_pct="80"))
            s.commit()
        assert _handler(engine).provider_budget_gate("commandcode2") is None

    def test_gate_serves_a_provider_with_no_budget(self, temp_db):
        _, engine = temp_db
        assert _handler(engine).provider_budget_gate("deepseek") is None

    def test_gate_uses_the_ledger_for_a_usd_budget(self, temp_db):
        _, engine = temp_db
        with get_session(engine) as s:
            s.add(Request(timestamp=datetime.now(timezone.utc).isoformat(), profile="l2",
                          model="m", provider="deepseek", cost=6.0))
            s.add(Budget(name="ds cap", provider="deepseek", unit="usd", amount=5.0,
                         period="monthly", action="block", status="active",
                         threshold_pct="80"))
            s.commit()
        assert _handler(engine).provider_budget_gate("deepseek") == "ds cap"


class TestPctCacheReader:
    """The reader that ships in production reads the cost-plugin cache, not the wire."""

    def _seed_cache(self, engine, payload, fetched_at=None):
        from src.api.cost_cache import CostPluginCache
        from src.api.models import CostPluginCacheEntry
        CostPluginCache(engine).set("opencode", "balance", payload)
        if fetched_at:
            with get_session(engine) as s:
                row = s.query(CostPluginCacheEntry).filter_by(
                    provider="opencode", kind="balance").first()
                row.fetched_at = fetched_at
                s.commit()

    def test_reads_the_pct_field(self, temp_db):
        _, engine = temp_db
        self._seed_cache(engine, {"five_hour_pct": 63.5, "five_hour_reset_sec": 1200})
        reading = budget_scope.cache_pct_reader(engine)("opencode", "five_hour")
        assert reading["pct"] == 63.5
        assert reading["reset_s"] == 1200
        assert reading["age_s"] < 60

    def test_derives_pct_from_used_and_cap(self, temp_db):
        _, engine = temp_db
        self._seed_cache(engine, {"weekly_used": 21.57, "weekly_cap": 35})
        reading = budget_scope.cache_pct_reader(engine)("opencode", "weekly")
        assert abs(reading["pct"] - 61.628571) < 0.001

    def test_derives_reset_from_an_absolute_timestamp(self, temp_db):
        """gemini-sub publishes weekly_reset_at (ISO), not weekly_reset_sec."""
        _, engine = temp_db
        later = (datetime.now(timezone.utc) + timedelta(hours=40)).isoformat().replace("+00:00", "Z")
        self._seed_cache(engine, {"weekly_pct": 100.0, "weekly_reset_at": later})
        reading = budget_scope.cache_pct_reader(engine)("opencode", "weekly")
        assert 39 * 3600 < reading["reset_s"] < 41 * 3600

    def test_past_reset_timestamp_reads_as_rolled_over(self, temp_db):
        _, engine = temp_db
        earlier = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
        self._seed_cache(engine, {"weekly_pct": 100.0, "weekly_reset_at": earlier})
        pct, why = budget_scope.pct_reading(
            budget_scope.cache_pct_reader(engine), "opencode", "weekly")
        assert pct is None and why == "window rolled over"

    def test_missing_provider_returns_none(self, temp_db):
        _, engine = temp_db
        assert budget_scope.cache_pct_reader(engine)("opencode", "five_hour") is None

    def test_missing_window_returns_reading_with_null_pct(self, temp_db):
        _, engine = temp_db
        self._seed_cache(engine, {"weekly_pct": 10.0})
        reading = budget_scope.cache_pct_reader(engine)("opencode", "five_hour")
        assert reading["pct"] is None
        # ... and a null pct is "unavailable", never "0% used".
        assert budget_scope.pct_reading(
            budget_scope.cache_pct_reader(engine), "opencode", "five_hour") == (
            None, "vendor reports no percentage for this window")

    def test_old_fetch_time_is_reported_as_age(self, temp_db):
        _, engine = temp_db
        long_ago = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
        self._seed_cache(engine, {"five_hour_pct": 90.0}, fetched_at=long_ago)
        reading = budget_scope.cache_pct_reader(engine)("opencode", "five_hour")
        assert reading["age_s"] > 4 * 3600
        assert budget_scope.pct_reading(
            budget_scope.cache_pct_reader(engine), "opencode", "five_hour")[0] is None
