"""Profile/key budget enforcement.

CONTRACT CHANGE (alembic 044, 2026-12-05): budget spend is READ from the ``requests``
ledger over the budget's window, not carried in ``budgets.current_spend``. These tests
therefore seed ``requests`` rows instead of setting a spend column.

Two consequences the tests now pin, and which the old ones could not express:

* a stale/forged ``current_spend`` no longer blocks anything — only real spend does;
* a budget whose spend falls outside its window is not exceeded, so ``period``
  behaves as the word says and an exceeded budget clears itself at the boundary.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from src.api.models import ApiKey, Budget, Request, get_session
from src.server.handler import LCPHandler


def _make_handler(temp_db):
    _, engine = temp_db
    h = LCPHandler.__new__(LCPHandler)
    h.engine = engine
    return h, engine


def _seed_spend(session, profile="l2", cost=0.0, provider="commandcode",
                key_id=None, when=None):
    """Insert one finished request, which is what spend now means."""
    session.add(Request(
        timestamp=(when or datetime.now(timezone.utc)).isoformat(),
        profile=profile or "unknown",
        model="m",
        provider=provider,
        cost=cost,
        api_key_id=key_id,
    ))
    session.commit()


def _seed_pb(session, name="P", profile="l2", amount=100.0, spend=0.0,
             action="block", status="active", provider=None, period="monthly"):
    session.add(Budget(name=name, key_id=None, profile=profile, provider=provider,
                amount=amount, current_spend=0.0, period=period,
                threshold_pct="50,80", action=action, status=status))
    session.commit()
    if spend:
        # Spend lives in the ledger, on a profile the budget actually covers.
        _seed_spend(session, profile=profile or "unknown", cost=spend,
                    provider=provider or "commandcode")


def _mk_key(session, hh="h", pf="sk-A", nm="Alice"):
    k = ApiKey(key_hash=hh, key_prefix=pf, name=nm,
               allowed_profiles="l2", spend_limit=0, total_spend=0, status="active")
    session.add(k)
    session.commit()
    return k


class TestProfileBlocking:
    def test_exceeded_blocks(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, name="L2 Cap", profile="l2", spend=100.0)
        assert h._check_budget_block("l2") == "L2 Cap"

    def test_not_exceeded_allows(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, name="L2 Cap", profile="l2", spend=50.0)
        assert h._check_budget_block("l2") is None

    def test_action_log_never_blocks(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, name="L2 Warn", profile="l2", spend=100.0, action="log")
        assert h._check_budget_block("l2") is None

    def test_scoped_to_correct_profile(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, name="L2 Cap", profile="l2", spend=100.0)
        assert h._check_budget_block("career") is None
        assert h._check_budget_block("l1") is None

    def test_matching_profiles_only(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, name="L2 Cap", profile="l2", spend=100.0)
            _seed_pb(s, name="C Cap", profile="career", amount=50.0, spend=50.0)
        assert h._check_budget_block("l2") == "L2 Cap"
        assert h._check_budget_block("career") == "C Cap"
        assert h._check_budget_block("l1") is None

    def test_global_blocks_all(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, name="GB", profile=None, amount=10.0)
            _seed_spend(s, profile="l2", cost=10.0)
            _seed_spend(s, profile="career", cost=1.0)
        assert h._check_budget_block("l2") == "GB"
        assert h._check_budget_block("career") == "GB"

    def test_stale_counter_no_longer_blocks(self, temp_db):
        """The counter is not evidence: a row that says 'exceeded' with no spend is fine."""
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            b = Budget(name="Dead", key_id=None, profile="l2", amount=10.0,
                       current_spend=999.0, period="monthly", threshold_pct="80",
                       action="block", status="exceeded")
            s.add(b)
            s.commit()
        assert h._check_budget_block("l2") is None

    def test_previous_month_spend_does_not_block_this_month(self, temp_db):
        """A monthly cap clears at the boundary with no job, no edit, no operator."""
        h, e = _make_handler(temp_db)
        now = datetime.now(timezone.utc)
        last_month = (now.replace(day=1) - timedelta(days=1))
        with get_session(e) as s:
            _seed_pb(s, name="Monthly", profile="l2", amount=10.0)
            _seed_spend(s, profile="l2", cost=50.0, when=last_month)
        assert h._check_budget_block("l2") is None

    def test_paused_never_blocks(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, name="Paused", profile="l2", amount=10.0, spend=99.0,
                     status="paused")
        assert h._check_budget_block("l2") is None

    def test_provider_budget_never_blocks_the_request(self, temp_db):
        """A provider cap must not silence the profile — it is enforced per chain step."""
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, name="Gem", profile=None, amount=1.0, spend=5.0,
                     provider="gemini-api")
        assert h._check_budget_block("l2") is None
        assert h.provider_budget_gate("gemini-api") == "Gem"
        assert h.provider_budget_gate("deepseek") is None


class TestSpendIsRead:
    def test_current_spend_reflects_ledger(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, profile="l2", spend=0)
            _seed_spend(s, profile="l2", cost=12.5)
        h._increment_budget_spend("l2", 12.5)
        with get_session(e) as s:
            b = s.query(Budget).filter(Budget.profile == "l2").first()
            assert b.current_spend == 12.5

    def test_cost_argument_is_not_added(self, temp_db):
        """The ledger already holds the row; adding `cost` again would double-count."""
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, profile="l2", spend=0)
            _seed_spend(s, profile="l2", cost=10.0)
        h._increment_budget_spend("l2", 10.0)
        h._increment_budget_spend("l2", 10.0)
        with get_session(e) as s:
            b = s.query(Budget).filter(Budget.profile == "l2").first()
            assert b.current_spend == 10.0

    def test_wrong_profile_untouched(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, profile="l2", spend=0)
            _seed_spend(s, profile="career", cost=50.0)
        h._increment_budget_spend("career", 50.0)
        with get_session(e) as s:
            b = s.query(Budget).filter(Budget.profile == "l2").first()
            assert b.current_spend == 0.0

    def test_global_sees_every_profile(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, profile=None, name="GB", spend=0)
            _seed_spend(s, profile="l2", cost=30.0)
        h._increment_budget_spend("l2", 30.0)
        with get_session(e) as s:
            b = s.query(Budget).filter(Budget.profile.is_(None)).first()
            assert b.current_spend == 30.0

    def test_both_derived(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, profile="l2", name="L2", spend=0)
            _seed_pb(s, profile=None, name="GB", amount=500.0, spend=0)
            _seed_spend(s, profile="l2", cost=25.0)
        h._increment_budget_spend("l2", 25.0)
        with get_session(e) as s:
            l2 = s.query(Budget).filter(Budget.profile == "l2").first()
            gl = s.query(Budget).filter(Budget.profile.is_(None)).first()
            assert l2.current_spend == 25.0
            assert gl.current_spend == 25.0

    def test_threshold_breach(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, profile="l2", spend=0)
            _seed_spend(s, profile="l2", cost=55.0)
        breaches = h._increment_budget_spend("l2", 0)
        assert len(breaches) == 1
        assert breaches[0]["threshold"] == 50
        assert breaches[0]["spend_pct"] == 55.0

    def test_marks_exceeded(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, profile="l2", spend=0)
            _seed_spend(s, profile="l2", cost=105.0)
        h._increment_budget_spend("l2", 0)
        with get_session(e) as s:
            b = s.query(Budget).filter(Budget.profile == "l2").first()
            assert b.status == "exceeded"

    def test_status_clears_when_window_rolls(self, temp_db):
        """The old latch: once 'exceeded', nothing ever set it back. Now it is derived."""
        h, e = _make_handler(temp_db)
        now = datetime.now(timezone.utc)
        last_month = (now.replace(day=1) - timedelta(days=1))
        with get_session(e) as s:
            _seed_pb(s, profile="l2", name="Monthly", amount=10.0, status="exceeded")
            _seed_spend(s, profile="l2", cost=99.0, when=last_month)
        h._increment_budget_spend("l2", 0)
        with get_session(e) as s:
            b = s.query(Budget).filter(Budget.profile == "l2").first()
            assert b.status == "active"
            assert b.current_spend == 0.0


class TestProviderGate:
    def _gate(self, temp_db, *, provider, spend, amount=10.0, action="block",
              period="monthly"):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, name=f"cap:{provider}", profile=None, provider=provider,
                     amount=amount, spend=spend, action=action, period=period)
        return h

    def test_under_cap_allows(self, temp_db):
        h = self._gate(temp_db, provider="gemini-api", spend=5.0)
        assert h.provider_budget_gate("gemini-api") is None

    def test_at_cap_blocks_that_provider(self, temp_db):
        h = self._gate(temp_db, provider="gemini-api", spend=10.0)
        assert h.provider_budget_gate("gemini-api") == "cap:gemini-api"

    def test_other_provider_unaffected(self, temp_db):
        h = self._gate(temp_db, provider="gemini-api", spend=99.0)
        assert h.provider_budget_gate("deepseek") is None

    def test_log_action_never_blocks(self, temp_db):
        h = self._gate(temp_db, provider="gemini-api", spend=99.0, action="log")
        assert h.provider_budget_gate("gemini-api") is None

    def test_paused_never_blocks(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, name="p", profile=None, provider="gemini-api", amount=1.0,
                     spend=50.0, status="paused")
        assert h.provider_budget_gate("gemini-api") is None

    def test_gate_fails_open_on_engine_error(self, temp_db):
        """A broken budget lookup must not take the gateway down."""
        h, e = _make_handler(temp_db)
        h.engine = None  # get_session(None) raises
        assert h.provider_budget_gate("gemini-api") is None

    def test_spend_is_per_provider(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, name="gem", profile=None, provider="gemini-api", amount=10.0,
                     spend=0)
            _seed_spend(s, profile="l2", cost=99.0, provider="commandcode")
            _seed_spend(s, profile="l2", cost=2.0, provider="gemini-api")
        assert h.provider_budget_gate("gemini-api") is None


class TestProfilePlusKey:
    def _seed_both(self, s, kid, pa=100.0, ps=0.0, ka=100.0, ks=0.0,
                   paction="block", kaction="block"):
        s.add_all([
            Budget(name="P-L2", key_id=None, profile="l2",
                   amount=pa, current_spend=0.0, period="monthly",
                   threshold_pct="50,80", action=paction, status="active"),
            Budget(name="K-Bob", key_id=kid, profile=None,
                   amount=ka, current_spend=0.0, period="total",
                   threshold_pct="80", action=kaction, status="active"),
        ])
        s.commit()
        # Two rows so the profile and the key can be exceeded independently: a row
        # carries both axes, so one row would move both budgets.
        if ps:
            _seed_spend(s, profile="l2", cost=ps, key_id=None)
        if ks:
            _seed_spend(s, profile="elsewhere", cost=ks, key_id=kid)

    def test_profile_exceeded_blocks_key_fine(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            k = _mk_key(s)
            kid = k.id
            self._seed_both(s, kid, ps=100.0, ks=10.0)
        assert h._check_budget_block("l2", kid) == "P-L2"

    def test_key_exceeded_blocks_profile_fine(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            k = _mk_key(s, hh="h2", pf="sk-B", nm="Bob")
            kid = k.id
            self._seed_both(s, kid, ps=10.0, ks=100.0)
        assert h._check_budget_block("l2", kid) == "K-Bob"

    def test_neither_exceeded_allows(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            k = _mk_key(s, hh="h3", pf="sk-C", nm="Carol")
            kid = k.id
            self._seed_both(s, kid, ps=10.0, ks=10.0)
        assert h._check_budget_block("l2", kid) is None

    def test_key_spend_only_counts_that_key(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            bob = _mk_key(s, hh="h4", pf="sk-D", nm="Dave")
            bob_id = bob.id
            eve = _mk_key(s, hh="h5", pf="sk-E", nm="Eve")
            eve_id = eve.id
            self._seed_both(s, bob_id, ps=0.0, ks=0.0)
            _seed_spend(s, profile="l2", cost=40.0, key_id=bob_id)
            _seed_spend(s, profile="l2", cost=40.0, key_id=eve_id)
        h._increment_budget_spend("l2", 0, key_id=bob_id)
        with get_session(e) as s:
            kb = s.query(Budget).filter(Budget.key_id == bob_id).first()
            assert kb.current_spend == 40.0

    def test_key_total_spend_synced(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            k = _mk_key(s, hh="h6", pf="sk-F", nm="Frank")
            kid = k.id
            self._seed_both(s, kid)
            _seed_spend(s, profile="elsewhere", cost=42.0, key_id=kid)
        h._increment_budget_spend("l2", 0, key_id=kid)
        with get_session(e) as s:
            kr = s.query(ApiKey).filter(ApiKey.id == kid).first()
            assert kr.total_spend == 42.0

    def test_no_profile_only_key_derived(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            k = _mk_key(s, hh="h7", pf="sk-G", nm="Grace")
            kid = k.id
            s.add(Budget(name="K-Only", key_id=kid, profile=None,
                         amount=100.0, current_spend=0, period="total",
                         threshold_pct="80", action="block", status="active"))
            s.commit()
            _seed_spend(s, profile="l2", cost=15.0, key_id=kid)
        h._increment_budget_spend("l2", 0, key_id=kid)
        with get_session(e) as s:
            kb = s.query(Budget).filter(Budget.key_id == kid).first()
            pb = s.query(Budget).filter(Budget.profile == "l2", Budget.key_id.is_(None)).first()
            assert kb.current_spend == 15.0
            assert pb is None

    def test_no_key_only_profile_derived(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            k = _mk_key(s, hh="h8", pf="sk-H", nm="Heidi")
            kid = k.id
            self._seed_both(s, kid)
            _seed_spend(s, profile="l2", cost=10.0, key_id=None)
        h._increment_budget_spend("l2", 0, key_id=None)
        with get_session(e) as s:
            pb = s.query(Budget).filter(Budget.profile == "l2", Budget.key_id.is_(None)).first()
            kb = s.query(Budget).filter(Budget.key_id == kid).first()
            assert pb.current_spend == 10.0
            assert kb.current_spend == 0.0


class TestProfileTrackSpend:
    def test_alert_on_breach(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, profile="l2", spend=55.0)
        with patch("src.server.handler.get_alert_manager") as m:
            m.return_value = MagicMock()
            h._track_budget_spend("l2", 0)
            m.return_value.fire.assert_called_once()
            c = m.return_value.fire.call_args[1]
            assert c["rule"] == "budget_breach"
            assert "55.0%" in c["title"]
            assert c["metadata"]["threshold"] == 50

    def test_critical_at_100(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, profile="l2", spend=0)
            b = s.query(Budget).filter(Budget.profile == "l2").first()
            b.threshold_pct = "50,80,100"
            s.commit()
            _seed_spend(s, profile="l2", cost=105.0)
        with patch("src.server.handler.get_alert_manager") as m:
            m.return_value = MagicMock()
            h._track_budget_spend("l2", 0)
            sevs = [c[1]["severity"] for c in m.return_value.fire.call_args_list]
            assert "critical" in sevs

    def test_no_alert_without_breach(self, temp_db):
        h, e = _make_handler(temp_db)
        with get_session(e) as s:
            _seed_pb(s, profile="l2", spend=0)
            _seed_spend(s, profile="l2", cost=5.0)
        with patch("src.server.handler.get_alert_manager") as m:
            m.return_value = MagicMock()
            h._track_budget_spend("l2", 0)
            m.return_value.fire.assert_not_called()
