"""Unit tests for 2-mode Smart Routing (Static · Auto Tier)."""

from unittest.mock import MagicMock, patch

import pytest

from src.api import smart_routing as sr
from src.api.config import Config
from src.api.models import Base, get_engine
from src.api.cost_cache import init_settings
from src.ui import pages


def _make_config(tmp_path):
    engine = get_engine(str(tmp_path / "test.db"))
    Base.metadata.create_all(engine)
    store = init_settings(engine)
    cfg = Config(store=store)
    cfg.save()
    return cfg, engine


def test_classifier_config_roundtrip_and_validation(tmp_path):
    cfg, _ = _make_config(tmp_path)
    assert sr.get_classifier_config(cfg)["configured"] is False

    saved = sr.set_classifier_config(cfg, "deepseek", "deepseek-v4-flash", timeout_ms=1200)
    assert saved == {
        "backend": "chat_completion",
        "provider": "deepseek",
        "model": "deepseek-v4-flash",
        "timeout_ms": 1200,
        "configured": True,
    }
    # The classifier backend is swappable without touching the call sites.
    swapped = sr.set_classifier_config(cfg, "deepseek", "deepseek-v4-flash",
                                       timeout_ms=1200, backend="embedding")
    assert swapped["backend"] == "embedding"
    with pytest.raises(ValueError, match="Unknown classifier backend"):
        sr.set_classifier_config(cfg, "deepseek", "deepseek-v4-flash", backend="magic")

    # Timeout clamping
    clamped = sr.set_classifier_config(cfg, "deepseek", "deepseek-v4-flash", timeout_ms=50)
    assert clamped["timeout_ms"] == sr.MIN_TIMEOUT_MS

    # Clearing disables cleanly
    cleared = sr.set_classifier_config(cfg, "", "", timeout_ms=1500)
    assert cleared["configured"] is False

    # Unknown provider rejected
    with pytest.raises(ValueError, match="Unknown provider"):
        sr.set_classifier_config(cfg, "no-such-provider", "m")


def test_profile_smart_config_roundtrip_and_validation(tmp_path):
    cfg, _ = _make_config(tmp_path)
    default = sr.get_profile_smart_config(cfg, "l2")
    assert default["mode"] == "static"
    assert default["explicit"] is False

    saved = sr.set_profile_smart_config(
        cfg, "l2", "auto_tier",
        tiers={"trivial": "deepseek-v4-flash", "standard": "deepseek-v4-pro", "complex": "deepseek-v4-pro"},
    )
    assert saved["mode"] == "auto_tier"
    assert saved["explicit"] is True
    assert saved["tiers"]["trivial"] == "deepseek-v4-flash"

    with pytest.raises(ValueError, match="Invalid routing mode"):
        sr.set_profile_smart_config(cfg, "l2", "bogus_mode")


def test_classify_effort_parses_and_fails_open(tmp_path):
    cfg, _ = _make_config(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", "deepseek-v4-flash", timeout_ms=1500)

    ok_body = '{"choices":[{"message":{"content":"complex"}}]}'
    with patch("src.api.smart_routing._post_chat_completions", return_value=(200, ok_body)) as mock_post, \
         patch("src.server.endpoints._validate_api_base_destination", return_value=None):
        res = sr.classify_effort("Design a distributed consensus protocol", cfg)
        assert res.tier == "complex"
        assert res.error == ""
        sent_payload = mock_post.call_args[0][1]
        assert sent_payload["max_tokens"] == 900  # reasoning-capable classifiers need headroom
        assert sent_payload["temperature"] == 0
        assert sent_payload["chat_template_kwargs"] == {"enable_thinking": False}

    # Fails open on network error
    with patch("src.api.smart_routing._post_chat_completions", side_effect=TimeoutError("timed out")), \
         patch("src.server.endpoints._validate_api_base_destination", return_value=None):
        res = sr.classify_effort("Hello", cfg)
        assert res.tier is None
        assert "timed out" in res.error

    # SSRF guard blocks private network destinations
    with patch("src.server.endpoints._validate_api_base_destination", return_value="non-public address"):
        res = sr.classify_effort("Hello", cfg)
        assert res.tier is None
        assert "SSRF" in res.error


def test_resolve_smart_chain_modes_and_request_scoped_cache(tmp_path):
    sr.clear_tier_cache()
    cfg, _ = _make_config(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", "deepseek-v4-flash", timeout_ms=1500)

    chain = [
        {"provider": "opencode", "model": "deepseek-v4-pro"},
        {"provider": "deepseek", "model": "deepseek-v4-flash"},
    ]

    router = MagicMock()
    router._provider_available.return_value = True
    router._apply_blocks.side_effect = lambda c, *a, **k: (c, [], set(), set())
    router._resolve_prefer.return_value = (None, None, [])
    router._decision_base.return_value = {}
    router._build_chain_for_model.side_effect = lambda avail, target, pref, prof, c, task="": (
        [s for s in avail if s["model"] == target] + [s for s in avail if s["model"] != target]
    )

    # 1. Static mode -> handled=True, returns None (strict chain order)
    sr.set_profile_smart_config(cfg, "l2", "static")
    handled, res = sr.resolve_smart_chain(router, chain, [{"role": "user", "content": "hi"}], None, "l2", cfg)
    assert handled is True and res is None

    # 2. The retired `smart_provider` mode must be rejected outright.
    import pytest
    with pytest.raises(ValueError):
        sr.set_profile_smart_config(cfg, "l2", "smart_provider")

    # 3. Auto Tier, request-scoped cache (v2): identical request CONTENT is cached
    #    (zero extra AI calls), different content is classified again even inside
    #    the same conversation — the Turn-1 label no longer sticks to a conversation.
    sr.set_profile_smart_config(
        cfg, "l2", "auto_tier",
        tiers={"trivial": "deepseek-v4-flash", "standard": "deepseek-v4-pro", "complex": "deepseek-v4-pro"},
    )
    fake_res = sr.EffortResult(tier="trivial", latency_ms=95, provider="deepseek", model="deepseek-v4-flash")
    with patch("src.api.smart_routing.classify_effort", return_value=fake_res) as mock_clf:
        # Turn 1
        handled1, res1 = sr.resolve_smart_chain(
            router, chain, [{"role": "user", "content": "say hello"}], None, "l2", cfg,
            conversation_id="conv-sticky-1",
        )
        assert handled1 is True
        assert res1[0]["model"] == "deepseek-v4-flash"
        assert mock_clf.call_count == 1
        assert router._record_decision.call_args[0][0]["classification_source"] == "classifier"

        # Same content again (another conversation id!) -> content cache hit
        handled2, res2 = sr.resolve_smart_chain(
            router, chain, [{"role": "user", "content": "say hello"}], None, "l2", cfg,
            conversation_id="conv-other-9",
        )
        assert handled2 is True
        assert res2[0]["model"] == "deepseek-v4-flash"
        assert mock_clf.call_count == 1
        assert router._record_decision.call_args[0][0]["classification_source"] == "cache"

        # Different content, same conversation -> re-classified (no Turn-1 stickiness)
        fake2 = sr.EffortResult(tier="complex", latency_ms=90, provider="deepseek", model="deepseek-v4-flash")
        with patch("src.api.smart_routing.classify_effort", return_value=fake2) as mock_clf2:
            handled3, res3 = sr.resolve_smart_chain(
                router, chain, [{"role": "user", "content": "prove the CAP theorem"}], None, "l2", cfg,
                conversation_id="conv-sticky-1",
            )
            assert handled3 is True
            assert res3[0]["model"] == "deepseek-v4-pro"
            assert mock_clf2.call_count == 1


def test_ui_renders_settings_classifier_and_profile_3_modes(tmp_path):
    cfg, engine = _make_config(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", "deepseek-v4-flash", timeout_ms=1500)
    sr.set_profile_smart_config(cfg, "l2", "auto_tier", tiers={"trivial": "deepseek-v4-flash"})

    settings_html = pages.render_settings_page(cfg, engine)
    assert "Routing classifier" in settings_html
    assert "scClassifierModel" in settings_html
    assert "scTestPrompt" in settings_html

    profile_html = pages.render_profile_detail_page(cfg, engine, "l2", {"tab": "chain"})
    assert "Static" in profile_html
    assert "Auto Tier" in profile_html
    assert "Auto Intent" in profile_html
    assert "Smart Provider" not in profile_html
    assert "scTierTrivial" in profile_html
    assert "scTierComplex" in profile_html
    # Auto Intent panel + recommendation surface render
    assert "scAutoIntentPanel" in profile_html
    assert "scIntentRows" in profile_html
    assert "Recommended rules" in profile_html


def test_closed_set_prompt_and_parser_reject_undefined_labels(tmp_path):
    cfg, _ = _make_config(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", "deepseek-v4-flash", timeout_ms=1500)

    # Prompt only lists the supplied closed set
    prompt = sr._build_effort_prompt("Write a SQL join", allowed_labels=["sql", "trivial", "complex"])
    assert "sql, trivial, complex" in prompt
    assert "- standard:" not in prompt

    # Parser strictly enforces the closed set
    assert sr._parse_tier_from_content("sql", ["sql", "trivial", "complex"]) == "sql"
    assert sr._parse_tier_from_content("standard", ["sql", "trivial", "complex"]) is None
    assert sr._parse_tier_from_content("poetry", ["sql", "trivial", "complex"]) is None

    # Classifier call passes only allowed_labels and fails open if model hallucinates outside them
    hallucinated = '{"choices":[{"message":{"content":"poetry"}}]}'
    with patch("src.api.smart_routing._post_chat_completions", return_value=(200, hallucinated)) as mock_post, \
         patch("src.server.endpoints._validate_api_base_destination", return_value=None):
        res = sr.classify_effort("Hello", cfg, allowed_labels=["trivial", "complex"])
        assert res.tier is None
        assert "unrecognized label" in res.error
        sent_msg = mock_post.call_args[0][1]["messages"][0]["content"]
        assert "trivial, complex" in sent_msg
        assert "- standard:" not in sent_msg


def test_auto_tier_skips_classifier_when_single_distinct_model_mapped(tmp_path):
    sr.clear_tier_cache()
    cfg, _ = _make_config(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", "deepseek-v4-flash", timeout_ms=1500)
    sr.set_profile_smart_config(
        cfg, "l2", "auto_tier",
        tiers={"trivial": "deepseek-v4-pro", "standard": "deepseek-v4-pro", "complex": "deepseek-v4-pro"},
    )
    chain = [
        {"provider": "opencode", "model": "deepseek-v4-pro"},
        {"provider": "deepseek", "model": "deepseek-v4-flash"},
    ]
    router = MagicMock()
    router._provider_available.return_value = True
    router._rules.return_value = []
    router._apply_blocks.side_effect = lambda c, *a, **k: (c, [], set(), set())
    router._resolve_prefer.return_value = (None, None, [])
    router._decision_base.return_value = {}
    router._build_chain_for_model.side_effect = lambda avail, target, pref, prof, c, task="": (
        [s for s in avail if s["model"] == target] + [s for s in avail if s["model"] != target]
    )

    with patch("src.api.smart_routing.classify_effort") as mock_clf:
        handled, res = sr.resolve_smart_chain(
            router, chain, [{"role": "user", "content": "hi"}], None, "l2", cfg
        )
        assert handled is True
        assert res[0]["model"] == "deepseek-v4-pro"
        mock_clf.assert_not_called()


def test_auto_tier_restricts_to_mapped_tiers_and_custom_rule_labels(tmp_path):
    sr.clear_tier_cache()
    cfg, _ = _make_config(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", "deepseek-v4-flash", timeout_ms=1500)
    # Only trivial & complex mapped (standard left blank)
    sr.set_profile_smart_config(
        cfg, "l2", "auto_tier",
        tiers={"trivial": "deepseek-v4-flash", "standard": "", "complex": "deepseek-v4-pro"},
    )
    chain = [
        {"provider": "opencode", "model": "deepseek-v4-pro"},
        {"provider": "deepseek", "model": "deepseek-v4-flash"},
    ]
    sql_rule = {"task": "sql", "profile": "l2", "action": "prefer",
                "provider": "deepseek", "model": "deepseek-v4-flash"}

    router = MagicMock()
    router._provider_available.return_value = True
    router._rules.return_value = [sql_rule]
    router._apply_blocks.side_effect = lambda c, *a, **k: (c, [], set(), set())
    router._resolve_prefer.side_effect = lambda avail, task, prof, c: (
        ("deepseek-v4-flash", "deepseek", [sql_rule]) if task == "sql" else (None, None, [])
    )
    router._decision_base.return_value = {}
    router._build_chain_for_model.side_effect = lambda avail, target, pref, prof, c, task="": (
        [s for s in avail if s["model"] == target and (not pref or s["provider"] == pref)]
        + [s for s in avail if not (s["model"] == target and (not pref or s["provider"] == pref))]
    )

    captured_allowed = {}

    def _fake_classify(text, config, engine=None, allowed_labels=None, **kw):
        captured_allowed["labels"] = list(allowed_labels or [])
        return sr.EffortResult(tier="sql", latency_ms=42, provider="deepseek", model="deepseek-v4-flash")

    with patch("src.api.smart_routing.classify_effort", side_effect=_fake_classify):
        handled, res = sr.resolve_smart_chain(
            router, chain, [{"role": "user", "content": "optimize this postgres query"}],
            None, "l2", cfg, conversation_id="conv-sql-1",
        )
        assert handled is True
        # Classifier was strictly restricted to ['sql', 'trivial', 'complex'] (no unmapped 'standard'!)
        assert captured_allowed["labels"] == ["sql", "trivial", "complex"]
        assert res[0]["provider"] == "deepseek"
        assert res[0]["model"] == "deepseek-v4-flash"


# ── Auto Intent mode ────────────────────────────────────────────────────────

def _auto_intent_router(chain):
    """Router MagicMock shaped like the auto_tier tests, for auto_intent runs."""
    router = MagicMock()
    router._provider_available.return_value = True
    router._rules.return_value = []
    router._apply_blocks.side_effect = lambda c, *a, **k: (c, [], set(), set())
    router._resolve_prefer.return_value = (None, None, [])
    router._decision_base.return_value = {}
    router._build_chain_for_model.side_effect = lambda avail, target, pref, prof, c, task="": (
        [s for s in avail if s["model"] == target and (not pref or s["provider"] == pref)]
        + [s for s in avail if not (s["model"] == target and (not pref or s["provider"] == pref))]
    )
    return router


def test_auto_intent_profile_config_roundtrip_and_validation(tmp_path):
    cfg, _ = _make_config(tmp_path)

    saved = sr.set_profile_smart_config(
        cfg, "coder", "auto_intent",
        intents={"code": "deepseek-v4-flash", "qa": "deepseek-v4-pro"},
        default="code", margin_gate=0.15,
    )
    assert saved["mode"] == "auto_intent"
    assert saved["intents"] == {"code": "deepseek-v4-flash", "qa": "deepseek-v4-pro"}
    assert saved["default"] == "code"
    assert saved["margin_gate"] == 0.15
    # tiers remain present (empty) so the auto_tier panel keeps working after a switch
    assert set(saved["tiers"]) == {"trivial", "standard", "complex"}

    # default must be one of the configured intents
    with pytest.raises(ValueError, match="not one of the configured intents"):
        sr.set_profile_smart_config(
            cfg, "coder", "auto_intent", intents={"code": "deepseek-v4-flash"}, default="nope")
    # every intent must map to a model
    with pytest.raises(ValueError, match="must map to a model"):
        sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={"code": ""})
    # label length is bounded
    with pytest.raises(ValueError, match="exceeds"):
        sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={"a" * 65: "m"})
    # margin gate must be in [0,1] and numeric (bool rejected)
    with pytest.raises(ValueError, match="between 0 and 1"):
        sr.set_profile_smart_config(
            cfg, "coder", "auto_intent", intents={"code": "deepseek-v4-flash"}, margin_gate=1.5)
    with pytest.raises(ValueError, match="between 0 and 1"):
        sr.set_profile_smart_config(
            cfg, "coder", "auto_intent", intents={"code": "deepseek-v4-flash"}, margin_gate=True)


def test_auto_intent_ranks_persists_and_caches(tmp_path):
    sr.clear_tier_cache()
    sr.clear_intent_cache()
    cfg, _ = _make_config(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", "deepseek-v4-flash", timeout_ms=1500)
    sr.set_profile_smart_config(
        cfg, "coder", "auto_intent",
        intents={"code": "deepseek-v4-flash", "qa": "deepseek-v4-pro"},
        default="code",
    )
    chain = [
        {"provider": "local", "model": "local-engine"},
        {"provider": "deepseek", "model": "deepseek-v4-flash"},
        {"provider": "opencode", "model": "deepseek-v4-pro"},
    ]
    router = _auto_intent_router(chain)
    fake = sr.IntentResult(
        proposed="qa", ranking=[("qa", 0.7), ("code", 0.3)],
        latency_ms=88, provider="deepseek", model="deepseek-v4-flash",
    )
    with patch("src.api.smart_routing.classify_intent", return_value=fake) as mock_clf:
        handled1, res1 = sr.resolve_smart_chain(
            router, chain, [{"role": "user", "content": "fix this unit test"}],
            None, "coder", cfg, conversation_id="conv-intent-1",
        )
        assert handled1 is True
        # proposed 'qa' maps to deepseek-v4-pro, served by opencode
        assert res1[0]["model"] == "deepseek-v4-pro"
        assert res1[0]["provider"] == "opencode"
        assert mock_clf.call_count == 1
        # the proposed intent + full ranking are persisted for the recommendation loop
        decision = router._record_decision.call_args[0][0]
        assert decision["base_intent"] == "qa"
        import json as _json
        assert _json.loads(decision["semantic_json"]) == [["qa", 0.7], ["code", 0.3]]

        # Same request content -> served from the request-scoped cache, with the
        # full ranking replayed from the cached classification (margin gate and
        # governance still re-run per request).
        handled2, res2 = sr.resolve_smart_chain(
            router, chain, [{"role": "user", "content": "fix this unit test"}],
            None, "coder", cfg, conversation_id="conv-intent-1",
        )
        assert handled2 is True
        assert res2[0]["model"] == "deepseek-v4-pro"
        assert mock_clf.call_count == 1
        d2 = router._record_decision.call_args[0][0]
        assert d2["classification_source"] == "cache"
        import json as _json2
        assert _json2.loads(d2["semantic_json"]) == [["qa", 0.7], ["code", 0.3]]

        # Different content in the same conversation -> classified again (no stickiness)
        handled3, res3 = sr.resolve_smart_chain(
            router, chain, [{"role": "user", "content": "thanks"}],
            None, "coder", cfg, conversation_id="conv-intent-1",
        )
        assert handled3 is True
        assert mock_clf.call_count == 2


def test_auto_intent_margin_gate_suppresses_reorder(tmp_path):
    sr.clear_tier_cache()
    sr.clear_intent_cache()
    cfg, _ = _make_config(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", "deepseek-v4-flash", timeout_ms=1500)
    sr.set_profile_smart_config(
        cfg, "coder", "auto_intent",
        intents={"code": "deepseek-v4-flash", "qa": "deepseek-v4-pro"},
        default="code", margin_gate=0.15,
    )
    chain = [
        {"provider": "local", "model": "local-engine"},
        {"provider": "deepseek", "model": "deepseek-v4-flash"},
        {"provider": "opencode", "model": "deepseek-v4-pro"},
    ]
    router = _auto_intent_router(chain)
    # Top two are 0.05 apart -> inside the 0.15 gate -> do NOT reorder.
    fake = sr.IntentResult(
        proposed="qa", ranking=[("qa", 0.52), ("code", 0.47)],
        latency_ms=60, provider="deepseek", model="deepseek-v4-flash",
    )
    with patch("src.api.smart_routing.classify_intent", return_value=fake):
        handled, res = sr.resolve_smart_chain(
            router, chain, [{"role": "user", "content": "something ambiguous"}],
            None, "coder", cfg, conversation_id="conv-gate-1",
        )
        assert handled is True
        # static head stands, despite the classifier proposing qa
        assert res[0]["model"] == "local-engine"
        assert res[0]["provider"] == "local"


def test_auto_intent_failopen_to_default_and_no_usable_intents(tmp_path):
    sr.clear_tier_cache()
    sr.clear_intent_cache()
    cfg, _ = _make_config(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", "deepseek-v4-flash", timeout_ms=1500)
    sr.set_profile_smart_config(
        cfg, "coder", "auto_intent",
        intents={"code": "deepseek-v4-flash", "qa": "deepseek-v4-pro"},
        default="code",
    )
    chain = [
        {"provider": "local", "model": "local-engine"},
        {"provider": "deepseek", "model": "deepseek-v4-flash"},
        {"provider": "opencode", "model": "deepseek-v4-pro"},
    ]

    # 1. Classifier fails -> fall back to the default intent's model (code -> flash).
    router = _auto_intent_router(chain)
    bad = sr.IntentResult(proposed=None, error="HTTP 500 from deepseek")
    with patch("src.api.smart_routing.classify_intent", return_value=bad):
        handled, res = sr.resolve_smart_chain(
            router, chain, [{"role": "user", "content": "hi"}], None, "coder", cfg,
            conversation_id="conv-fo-1",
        )
        assert handled is True
        assert res[0]["model"] == "deepseek-v4-flash"

    # 2. Intent taxonomy is classified even when its mapped model is absent from the
    #    active chain (spec §8: classification is not availability-scoped). The
    #    SELECTION step falls back to an eligible model — the static head — and says
    #    so on the decision row.
    bdir = tmp_path / "b"
    bdir.mkdir()
    cfg2, _ = _make_config(bdir)
    sr.set_classifier_config(cfg2, "deepseek", "deepseek-v4-flash", timeout_ms=1500)
    sr.set_profile_smart_config(
        cfg2, "coder", "auto_intent", intents={"code": "deepseek-v4-pro"}, default="code")
    chain2 = [
        {"provider": "local", "model": "local-engine"},
        {"provider": "other", "model": "other-model"},
    ]
    router2 = _auto_intent_router(chain2)
    fake2 = sr.IntentResult(proposed="code", ranking=[("code", 1.0)],
                            latency_ms=40, provider="deepseek", model="deepseek-v4-flash")
    with patch("src.api.smart_routing.classify_intent", return_value=fake2) as mock_clf:
        handled, res = sr.resolve_smart_chain(
            router2, chain2, [{"role": "user", "content": "hi"}], None, "coder", cfg2,
            conversation_id="conv-skip-1",
        )
        assert handled is True
        assert res[0]["model"] == "local-engine"
        assert mock_clf.call_count == 1
        d = router2._record_decision.call_args[0][0]
        assert d["base_intent"] == "code"
        assert d["selection_reason"].startswith("intent_map_unavailable")


def test_intent_proposals_aggregates_most_to_least(tmp_path):
    from src.api.models import get_session, RoutingDecision
    cfg, engine = _make_config(tmp_path)
    # The batch writer needs the same columns _record_decision supplies.
    base = dict(profile="l2", task="*", policy="auto_intent", action="reorder",
                score=1.0, path="auto_intent")
    with get_session(engine) as s:
        for intent in ["qa", "qa", "qa", "code", "code", "docs"]:
            s.add(RoutingDecision(base_intent=intent, model="deepseek-v4-pro",
                                  provider="opencode", note="", **base))
        # v2: request-scoped cache hits ARE real per-request decisions and count
        # (each is a distinct request whose content hit the cache); fallbacks do not.
        for _ in range(5):
            s.add(RoutingDecision(base_intent="docs", model="x", provider="y", note="",
                                  **{**base, "path": "auto_intent_cached"}))
        s.add(RoutingDecision(base_intent="docs", model="x", provider="y", note="",
                              **{**base, "path": "auto_intent_fallback"}))
        s.commit()
    import src.api.router as rr
    from types import SimpleNamespace
    # Call the real aggregator bound to a minimal object exposing db_path only.
    out = rr.CapabilityRouter.intent_proposals(
        SimpleNamespace(db_path=str(tmp_path / "test.db")), "l2", 10)
    assert [row["intent"] for row in out] == ["docs", "qa", "code"]
    assert out[0]["count"] == 6 and out[0]["model"] == "x"
    assert out[1]["count"] == 3 and out[1]["model"] == "deepseek-v4-pro"

