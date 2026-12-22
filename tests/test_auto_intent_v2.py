"""Auto Intent v2 — acceptance tests for the spec §17 matrix + supporting units.

One test per matrix row (``test_matrix_NN_*``), then the supporting units (cache
bounds, key exclusions, classifier backends, governance parsing, breaker identity,
metrics exposition, migration 046).

Behaviour under test (spec "LCP — Auto Intent v2"):
  * request-scoped classification cache (TTL, LRU, single-flight), keyed on the
    classifier INPUT only — never on conversation_id, balances, provider health;
  * intent/ranking (cacheable) kept separate from governance (never cached);
  * hard constraints + confidence margin gate applied on every request, including
    cache hits;
  * classifier backend abstraction (chat_completion / embedding / decision_model).
"""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.api import classification_cache as cc
from src.api import intent_classifier as ic
from src.api import intent_metrics as im
from src.api import routing_governance as gov
from src.api import smart_routing as sr
from src.api.config import Config
from src.api.cost_cache import init_settings
from src.api.models import Base, get_engine

ROOT = Path(__file__).resolve().parents[1]
MODEL_CLOUD = "deepseek-v4-pro"
MODEL_CHEAP = "deepseek-v4-flash"
MODEL_LOCAL = "qwen3.8-flash-next"
LOCAL_BASE = "http://192.0.2.10:18301/v1"


@pytest.fixture(autouse=True)
def _isolate_caches():
    cc.reset_default_cache()
    im.reset()
    yield
    cc.reset_default_cache()
    im.reset()


def _cfg(tmp_path, name="t.db"):
    engine = get_engine(str(tmp_path / name))
    Base.metadata.create_all(engine)
    store = init_settings(engine)
    cfg = Config(store=store)
    cfg.save()
    for prof in ("coder", "l2"):
        p = cfg.raw.setdefault("profiles", {}).setdefault(prof, {})
        p["chain"] = [
            {"provider": "opencode", "model": MODEL_CLOUD},
            {"provider": "deepseek", "model": MODEL_CHEAP},
        ]
    cfg.save()
    return cfg, engine


def _set_pool(cfg, profile, models):
    """Declare the profile's routing pool (chain) so intent validation accepts these models."""
    prof = cfg.raw.setdefault("profiles", {}).setdefault(profile, {})
    prof["chain"] = [
        {"provider": "local-sparks" if m == MODEL_LOCAL else
                     ("deepseek" if m == MODEL_CHEAP else "opencode"), "model": m}
        for m in models
    ]
    cfg.save()


def _add_local_provider(cfg, *, max_streams=1, wait_s=0.0):
    providers = cfg.raw.setdefault("providers", {})
    providers["local-sparks"] = {
        "type": "openai",
        "api_base": LOCAL_BASE,
        "models": [MODEL_LOCAL, MODEL_CHEAP, MODEL_CLOUD],
        "max_streams": max_streams,
        "capacity_wait_s": wait_s,
    }
    cfg.save()


def _router(*, available=True, prefer=(None, None, []), rules=None):
    r = MagicMock()
    r._provider_available.side_effect = (
        available if callable(available) else (lambda *a, **k: available)
    )
    r._apply_blocks.side_effect = lambda c, *a, **k: (c, [], set(), set())
    r._resolve_prefer.return_value = prefer
    r._decision_base.side_effect = lambda detail, messages, profile, policy, note, rules: {
        "profile": profile, "path": detail.path, "note": note, "policy": policy}
    r._build_chain_for_model.side_effect = lambda avail, target, pref, prof, c, task="": (
        [dict(s) for s in avail if s["model"] == target]
        + [dict(s) for s in avail if s["model"] != target]
    )
    r._record_decision.return_value = 1
    r._rules.return_value = rules or []
    return r


def _intent(proposed, ranking=None, *, error="", latency_ms=40, cost=0.0001,
            provider="deepseek", model=MODEL_CHEAP, backend="chat_completion"):
    return sr.IntentResult(
        proposed=proposed,
        ranking=ranking if ranking is not None else ([(proposed, 0.9)] if proposed else []),
        latency_ms=latency_ms, provider=provider, model=model, backend=backend,
        cost_usd=cost, error=error,
    )


def _user(text):
    return [{"role": "user", "content": text}]


def _decision(router):
    return router._record_decision.call_args[0][0]


# ── The 19-row matrix (spec §17) ─────────────────────────────────────────────


def test_matrix_01_same_conversation_different_instructions_reclassifies(tmp_path):
    cfg, _ = _cfg(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200)
    sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
        "code": MODEL_CLOUD, "qa": MODEL_CHEAP}, default="qa")
    chain = [{"provider": "opencode", "model": MODEL_CLOUD},
             {"provider": "deepseek", "model": MODEL_CHEAP}]
    router = _router()
    seen = []

    def fake(text, config, **kw):
        seen.append(text)
        return _intent("code" if "fix" in text else "qa",
                       [("code" if "fix" in text else "qa", 0.9)])

    with patch("src.api.smart_routing.classify_intent", side_effect=fake):
        _, r1 = sr.resolve_smart_chain(router, chain, _user("fix the parser bug"),
                                       None, "coder", cfg, conversation_id="conv-1")
        _, r2 = sr.resolve_smart_chain(router, chain, _user("what does this mean"),
                                       None, "coder", cfg, conversation_id="conv-1")
    assert len(seen) == 2 and seen[0] != seen[1]
    assert r1[0]["model"] == MODEL_CLOUD and r2[0]["model"] == MODEL_CHEAP
    assert _decision(router)["classification_source"] == "classifier"


def test_matrix_02_repeated_tool_calls_reuse_classification(tmp_path):
    cfg, _ = _cfg(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200)
    sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
        "code": MODEL_CLOUD, "qa": MODEL_CHEAP}, default="qa")
    chain = [{"provider": "opencode", "model": MODEL_CLOUD},
             {"provider": "deepseek", "model": MODEL_CHEAP}]
    router = _router()
    first = _user("fix the parser bug")
    # 50-tool-call turn: the same instruction plus assistant/tool traffic.
    later = first + [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "read_file", "arguments": "{\"path\":\"x.py\"}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "def parse(): ... " * 200},
        {"role": "assistant", "content": "continuing"},
    ]
    with patch("src.api.smart_routing.classify_intent",
               return_value=_intent("code")) as mock_clf:
        sr.resolve_smart_chain(router, chain, first, None, "coder", cfg,
                               conversation_id="conv-2")
        _, res = sr.resolve_smart_chain(router, chain, later, None, "coder", cfg,
                                        conversation_id="conv-2")
    assert mock_clf.call_count == 1
    assert res[0]["model"] == MODEL_CLOUD
    assert _decision(router)["classification_source"] == "cache"


def test_matrix_03_same_instruction_other_conversation_reuses_within_profile(tmp_path):
    cfg, _ = _cfg(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200)
    sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
        "code": MODEL_CLOUD, "qa": MODEL_CHEAP}, default="qa")
    chain = [{"provider": "opencode", "model": MODEL_CLOUD},
             {"provider": "deepseek", "model": MODEL_CHEAP}]
    router = _router()
    with patch("src.api.smart_routing.classify_intent",
               return_value=_intent("code")) as mock_clf:
        sr.resolve_smart_chain(router, chain, _user("fix the parser bug"), None,
                               "coder", cfg, conversation_id="conv-a")
        _, res = sr.resolve_smart_chain(router, chain, _user("fix the parser bug"),
                                        None, "coder", cfg,
                                        conversation_id="conv-b-other-session")
    assert mock_clf.call_count == 1
    assert res[0]["model"] == MODEL_CLOUD
    assert _decision(router)["classification_source"] == "cache"


def test_matrix_04_different_profile_never_shares_cache_entry(tmp_path):
    cfg, _ = _cfg(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200)
    sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
        "code": MODEL_CLOUD, "qa": MODEL_CHEAP}, default="qa")
    sr.set_profile_smart_config(cfg, "l2", "auto_intent", intents={
        "code": MODEL_CHEAP, "qa": MODEL_CHEAP}, default="qa")
    chain = [{"provider": "opencode", "model": MODEL_CLOUD},
             {"provider": "deepseek", "model": MODEL_CHEAP}]
    router = _router()
    with patch("src.api.smart_routing.classify_intent",
               return_value=_intent("code")) as mock_clf:
        sr.resolve_smart_chain(router, chain, _user("fix the parser bug"), None,
                               "coder", cfg)
        sr.resolve_smart_chain(router, chain, _user("fix the parser bug"), None,
                               "l2", cfg)
    assert mock_clf.call_count == 2
    assert _decision(router)["classification_source"] == "classifier"


def test_matrix_05_changed_intent_descriptions_invalidates_cache(tmp_path):
    cfg, _ = _cfg(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200)
    chain = [{"provider": "opencode", "model": MODEL_CLOUD},
             {"provider": "deepseek", "model": MODEL_CHEAP}]
    router = _router()
    sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
        "code": {"model": MODEL_CLOUD, "description": "writing or fixing code"},
        "qa": {"model": MODEL_CHEAP, "description": "answering questions"},
    }, default="qa")
    with patch("src.api.smart_routing.classify_intent",
               return_value=_intent("code")) as mock_clf:
        sr.resolve_smart_chain(router, chain, _user("fix the parser bug"), None,
                               "coder", cfg)
        sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
            "code": {"model": MODEL_CLOUD, "description": "refactoring legacy C++"},
            "qa": {"model": MODEL_CHEAP, "description": "answering questions"},
        }, default="qa")
        sr.resolve_smart_chain(router, chain, _user("fix the parser bug"), None,
                               "coder", cfg)
    assert mock_clf.call_count == 2
    assert _decision(router)["classification_source"] == "classifier"


def test_matrix_06_changed_classifier_model_invalidates_cache(tmp_path):
    cfg, _ = _cfg(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200)
    sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
        "code": MODEL_CLOUD, "qa": MODEL_CHEAP}, default="qa")
    chain = [{"provider": "opencode", "model": MODEL_CLOUD},
             {"provider": "deepseek", "model": MODEL_CHEAP}]
    router = _router()
    with patch("src.api.smart_routing.classify_intent",
               return_value=_intent("code")) as mock_clf:
        sr.resolve_smart_chain(router, chain, _user("fix the parser bug"), None,
                               "coder", cfg)
        sr.set_classifier_config(cfg, "deepseek", MODEL_CLOUD, timeout_ms=1200)
        sr.resolve_smart_chain(router, chain, _user("fix the parser bug"), None,
                               "coder", cfg)
    assert mock_clf.call_count == 2


def test_matrix_07_expired_entry_is_reclassified(tmp_path):
    cfg, _ = _cfg(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200)
    sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
        "code": MODEL_CLOUD, "qa": MODEL_CHEAP}, default="qa")
    chain = [{"provider": "opencode", "model": MODEL_CLOUD},
             {"provider": "deepseek", "model": MODEL_CHEAP}]
    router = _router()
    clock = {"t": 1000.0}
    tiny = cc.ClassificationCache(max_entries=64, ttl_s=5.0, clock=lambda: clock["t"])
    with patch("src.api.smart_routing.get_default_cache", return_value=tiny), \
         patch("src.api.smart_routing.classify_intent",
               return_value=_intent("code")) as mock_clf:
        sr.resolve_smart_chain(router, chain, _user("fix the parser bug"), None,
                               "coder", cfg)
        clock["t"] += 1.0
        sr.resolve_smart_chain(router, chain, _user("fix the parser bug"), None,
                               "coder", cfg)
        assert mock_clf.call_count == 1
        assert _decision(router)["classification_source"] == "cache"
        clock["t"] += 10.0  # past the 5 s TTL
        sr.resolve_smart_chain(router, chain, _user("fix the parser bug"), None,
                               "coder", cfg)
    assert mock_clf.call_count == 2
    assert _decision(router)["classification_source"] == "classifier"
    assert tiny.stats["expirations"] >= 1


def test_matrix_08_concurrent_identical_requests_single_classifier_call(tmp_path):
    cfg, _ = _cfg(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200)
    sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
        "code": MODEL_CLOUD, "qa": MODEL_CHEAP}, default="qa")
    chain = [{"provider": "opencode", "model": MODEL_CLOUD},
             {"provider": "deepseek", "model": MODEL_CHEAP}]
    calls = []

    def slow(text, config, **kw):
        calls.append(text)
        time.sleep(0.15)
        return _intent("code")

    routers = [_router() for _ in range(6)]
    barrier = threading.Barrier(6)
    errors = []

    def worker(r):
        try:
            barrier.wait()
            sr.resolve_smart_chain(r, chain, _user("fix the parser bug"), None,
                                   "coder", cfg)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    with patch("src.api.smart_routing.classify_intent", side_effect=slow):
        threads = [threading.Thread(target=worker, args=(r,)) for r in routers]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=10)
    assert not errors
    assert len(calls) == 1, f"single-flight failed: {len(calls)} classifier calls"
    sources = sorted(_decision(r)["classification_source"] for r in routers)
    assert sources.count("classifier") == 1
    assert sources.count("coalesced") + sources.count("cache") == 5
    cache = cc.get_default_cache()
    assert cache.stats["misses"] == 1
    assert cache.stats["coalesced"] + cache.stats["hits"] == 5


def test_matrix_09_margin_gate_applies_to_cached_result(tmp_path):
    cfg, _ = _cfg(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200)
    sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
        "code": MODEL_CLOUD, "qa": MODEL_CHEAP}, default="qa", margin_gate=0.0)
    chain = [{"provider": "deepseek", "model": MODEL_CHEAP},
             {"provider": "opencode", "model": MODEL_CLOUD}]
    router = _router()
    close = _intent("code", [("code", 0.45), ("qa", 0.40)])  # margin 0.05
    with patch("src.api.smart_routing.classify_intent", return_value=close) as mock_clf:
        _, res1 = sr.resolve_smart_chain(router, chain, _user("fix the parser bug"),
                                         None, "coder", cfg)
        assert res1[0]["model"] == MODEL_CLOUD
        assert _decision(router)["selection_reason"] == "intent_map"
        # Operator raises the gate later; the SAME (now cached) classification must
        # be re-judged against the new gate on the next request.
        sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
            "code": MODEL_CLOUD, "qa": MODEL_CHEAP}, default="qa", margin_gate=0.15)
        _, res2 = sr.resolve_smart_chain(router, chain, _user("fix the parser bug"),
                                         None, "coder", cfg)
    assert mock_clf.call_count == 1  # cache hit — no second classifier call
    d2 = _decision(router)
    assert d2["classification_source"] == "cache"
    assert d2["selection_reason"] == "margin_gate"
    assert res2[0]["model"] == MODEL_CHEAP  # static head stands


def test_matrix_10_provider_outage_after_cache_hit_gets_fresh_selection(tmp_path):
    cfg, _ = _cfg(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200)
    sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
        "code": MODEL_CLOUD, "qa": MODEL_CHEAP}, default="qa")
    chain = [{"provider": "opencode", "model": MODEL_CLOUD},
             {"provider": "deepseek", "model": MODEL_CHEAP}]
    state = {"opencode_ok": True}
    router = _router(available=lambda step, prof, c: (
        step["provider"] != "opencode" or state["opencode_ok"]))
    with patch("src.api.smart_routing.classify_intent",
               return_value=_intent("code")) as mock_clf:
        _, res1 = sr.resolve_smart_chain(router, chain, _user("fix the parser bug"),
                                         None, "coder", cfg)
        assert res1[0]["provider"] == "opencode"
        state["opencode_ok"] = False
        _, res2 = sr.resolve_smart_chain(router, chain, _user("fix the parser bug"),
                                         None, "coder", cfg)
    assert mock_clf.call_count == 1  # classification reused
    assert res2[0]["provider"] == "deepseek" and res2[0]["model"] == MODEL_CHEAP
    d2 = _decision(router)
    assert d2["classification_source"] == "cache"
    assert d2["base_intent"] == "code"  # semantic label unchanged by the outage
    assert d2["selection_reason"] == "intent_map_unavailable_default"
    excluded = json.loads(d2["excluded_json"])
    assert any(e["provider"] == "opencode" and e["reason"] == "breaker_open" for e in excluded)


def test_matrix_11_budget_exhausted_after_cache_hit_excludes_provider(tmp_path):
    cfg, _ = _cfg(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200)
    sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
        "code": MODEL_CLOUD, "qa": MODEL_CHEAP}, default="qa")
    chain = [{"provider": "opencode", "model": MODEL_CLOUD},
             {"provider": "deepseek", "model": MODEL_CHEAP}]
    router = _router()
    spent = {"blocked": None}

    def gate(provider):
        return f"key cap reached: {provider}" if spent["blocked"] == provider else None

    with patch("src.api.smart_routing.classify_intent",
               return_value=_intent("code")) as mock_clf:
        sr.resolve_smart_chain(router, chain, _user("fix the parser bug"), None,
                               "coder", cfg, budget_gate=gate)
        spent["blocked"] = "opencode"
        _, res2 = sr.resolve_smart_chain(router, chain, _user("fix the parser bug"),
                                         None, "coder", cfg, budget_gate=gate)
    assert mock_clf.call_count == 1
    assert res2[0]["provider"] == "deepseek"
    d2 = _decision(router)
    assert d2["classification_source"] == "cache"
    excluded = json.loads(d2["excluded_json"])
    assert any(e["provider"] == "opencode" and e["reason"] == "budget_exhausted"
               for e in excluded)


def test_matrix_12_saturated_local_provider_is_deprioritised_not_dropped(tmp_path):
    cfg, _ = _cfg(tmp_path)
    _add_local_provider(cfg, max_streams=1, wait_s=0.0)
    _set_pool(cfg, "coder", [MODEL_LOCAL, MODEL_CHEAP, MODEL_CLOUD])
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200)
    sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
        "code": MODEL_LOCAL, "qa": MODEL_CHEAP}, default="qa")
    chain = [{"provider": "local-sparks", "model": MODEL_LOCAL},
             {"provider": "deepseek", "model": MODEL_CHEAP}]
    router = _router()
    with patch("src.api.smart_routing.classify_intent",
               return_value=_intent("code")) as mock_clf:
        _, res = sr.resolve_smart_chain(
            router, chain, _user("fix the parser bug"), None, "coder", cfg,
            in_flight_provider=lambda prov: 1 if prov == "local-sparks" else 0)
    assert mock_clf.call_count == 1
    assert res[0]["provider"] == "deepseek"  # busy local box does not get queued
    assert res[-1]["provider"] == "local-sparks"  # ... but stays as tail fallback
    d = _decision(router)
    assert d["base_intent"] == "code"
    excluded = json.loads(d["excluded_json"])
    assert any(e["provider"] == "local-sparks" and e["reason"] == "at_capacity"
               and e["detail"] == "deprioritised" for e in excluded)


def test_matrix_13_local_only_chain_never_falls_back_to_external(tmp_path):
    cfg, _ = _cfg(tmp_path)
    _add_local_provider(cfg, max_streams=1, wait_s=0.0)
    _set_pool(cfg, "coder", [MODEL_LOCAL, MODEL_CHEAP, MODEL_CLOUD])
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200)
    sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
        "code": MODEL_LOCAL, "qa": MODEL_CHEAP}, default="qa")
    chain = [{"provider": "local-sparks", "model": MODEL_LOCAL}]
    router = _router()
    with patch("src.api.smart_routing.classify_intent",
               return_value=_intent("code")):
        handled, res = sr.resolve_smart_chain(
            router, chain, _user("fix the parser bug"), None, "coder", cfg,
            in_flight_provider=lambda prov: 1)
    assert handled is True
    assert res is not None and all(s["provider"] == "local-sparks" for s in res)
    # And the decision row never names a cloud provider as a candidate.
    d = _decision(router)
    assert all(e["provider"] == "local-sparks" for e in json.loads(d["excluded_json"]))


def test_matrix_14_classifier_timeout_keeps_governance_and_is_not_cached(tmp_path):
    cfg, _ = _cfg(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200)
    sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
        "code": MODEL_CLOUD, "qa": MODEL_CHEAP}, default="qa")
    chain = [{"provider": "opencode", "model": MODEL_CLOUD},
             {"provider": "deepseek", "model": MODEL_CHEAP}]
    router = _router(available=lambda step, prof, c: step["provider"] != "opencode")
    failed = _intent(None, [], error="timed out after 1.2s")
    with patch("src.api.smart_routing.classify_intent", return_value=failed) as mock_clf:
        _, res1 = sr.resolve_smart_chain(router, chain, _user("fix the parser bug"),
                                         None, "coder", cfg)
        _, res2 = sr.resolve_smart_chain(router, chain, _user("fix the parser bug"),
                                         None, "coder", cfg)
    assert mock_clf.call_count == 2  # a failure is never frozen in the cache
    assert res1[0]["provider"] == "deepseek" and res1[0]["model"] == MODEL_CHEAP
    assert res2[0]["provider"] == "deepseek"
    d = _decision(router)
    assert d["classification_source"] == "error"
    assert d["base_intent"] == "qa"  # default intent used
    excluded = json.loads(d["excluded_json"])
    assert any(e["provider"] == "opencode" and e["reason"] == "breaker_open"
               for e in excluded)


def test_matrix_15_untrusted_role_headers_are_ignored(tmp_path):
    headers = {
        "X-LCP-Agent-Role": "admin",
        "X-LCP-Worker-Class": "interactive",
        "X-LCP-Agent-Id": "evil\ninjected",
        "X-LCP-Allow-Providers": "commandcode",
        "X-LCP-Budget-Override": "999",
    }
    assert gov.parse_agent_headers(headers, trusted=False) == {}
    trusted = gov.parse_agent_headers(headers, trusted=True)
    assert trusted == {"role": "admin", "worker_class": "interactive"}
    # Permission-looking headers are not even read.
    assert "allow_providers" not in trusted and "budget_override" not in trusted

    # A role hint enters ONLY the classification input; with an untrusted caller the
    # request behaves exactly like the same request without any headers.
    cfg, _ = _cfg(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200)
    sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
        "code": MODEL_CLOUD, "qa": MODEL_CHEAP}, default="qa")
    chain = [{"provider": "opencode", "model": MODEL_CLOUD},
             {"provider": "deepseek", "model": MODEL_CHEAP}]
    router = _router()
    with patch("src.api.smart_routing.classify_intent",
               return_value=_intent("qa")) as mock_clf:
        sr.resolve_smart_chain(router, chain, _user("fix the parser bug"), None,
                               "coder", cfg, hints=gov.parse_agent_headers(headers, trusted=False))
        assert _decision(router)["agent_role"] is None
        _, res = sr.resolve_smart_chain(
            router, chain, _user("fix the parser bug"), None, "coder", cfg,
            hints=gov.parse_agent_headers(headers, trusted=True))
    assert mock_clf.call_count == 2  # different classification input => different key
    assert res[0]["model"] == MODEL_CHEAP  # a hint can never force a provider
    assert _decision(router)["agent_role"] == "admin"


def test_matrix_16_tripped_breaker_excluded_by_resolved_base_url(tmp_path):
    from src.api.circuit_breaker import CircuitBreaker
    from src.api.router import CapabilityRouter

    cfg, _ = _cfg(tmp_path)
    cfg.raw["providers"]["opencode"]["api_base"] = "https://opencode.example/v1"
    cfg.save()
    cb = CircuitBreaker(cfg)
    base_url = "https://opencode.example/v1"
    trips = int(cb._config.circuit_breaker["failures_dead"])
    for _ in range(trips):
        cb.record_failure("opencode", base_url, "coder", error_type="ProviderTimeoutError")
    assert cb.is_available("opencode", base_url, "coder") is False

    step = {"provider": "opencode", "model": MODEL_CLOUD}
    router = CapabilityRouter(db_path=str(tmp_path / "t.db"))
    with patch("src.api.circuit_breaker.get_circuit_breaker", return_value=cb):
        assert router._provider_available(step, "coder", cfg) is False
        # The pre-v2 defect, reproduced: keying on the MODEL id never saw the trip.
        assert cb.is_available("opencode", MODEL_CLOUD, "coder") is True
        # An inline step base_url wins over the provider api_base.
        inline = {"provider": "opencode", "model": MODEL_CLOUD, "base_url": base_url}
        assert router._provider_available(inline, "coder", cfg) is False


def test_matrix_17_client_disconnect_while_queued_releases_immediately(tmp_path):
    import socket
    from src.api import capacity as cap
    from src.api import request_pipeline as rp

    # Provider at its ceiling (1/1 in flight) for the whole test.
    busy = {"n": 1}

    # A live client (open pair) → short budget expires and the step is denied.
    a, b = socket.socketpair()
    try:
        with patch.object(rp.in_flight, "streams_active_for_provider",
                          side_effect=lambda prov, exclude=None: busy["n"]):
            admitted, waited, _on_wire = rp._wait_for_capacity_slot(
                "local-sparks", "coder", {"capacity_wait_s": 0.05}, LOCAL_BASE,
                1, "tok-x", a, tick_s=0.01)
        assert admitted is False and 0.04 <= waited < 1.0
    finally:
        a.close(); b.close()

    # A client that left mid-queue → raises ClientDisconnectedError immediately.
    a, b = socket.socketpair()
    b.close()  # the peer is gone
    started = time.monotonic()
    try:
        with patch.object(rp.in_flight, "streams_active_for_provider",
                          side_effect=lambda prov, exclude=None: busy["n"]):
            with pytest.raises(rp.ClientDisconnectedError):
                rp._wait_for_capacity_slot(
                    "local-sparks", "coder", {"capacity_wait_s": 30.0}, LOCAL_BASE,
                    1, "tok-y", a, tick_s=0.01)
    finally:
        a.close()
    elapsed = time.monotonic() - started
    assert elapsed < 2.0, f"queue wait did not honour cancellation ({elapsed:.1f}s)"
    with cap._LOCK:
        assert cap._COUNTS.get(("local-sparks", "cancelled"), 0) >= 1
    # A slot freed immediately is admitted without sleeping.
    with patch.object(rp.in_flight, "streams_active_for_provider",
                      side_effect=lambda prov, exclude=None: 0):
        admitted, waited, _on_wire = rp._wait_for_capacity_slot(
            "local-sparks", "coder", {"capacity_wait_s": 5.0}, LOCAL_BASE,
            1, "tok-z", None, tick_s=0.01)
        assert admitted is True and waited == 0.0


def test_matrix_18_vision_request_only_vision_capable_candidates(tmp_path):
    cfg, _ = _cfg(tmp_path)
    cfg.raw["model_limits"] = {
        MODEL_CLOUD: {"supports_vision": True, "context_window": 200000},
        MODEL_CHEAP: {"supports_vision": False, "context_window": 200000},
    }
    cfg.save()
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200)
    sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
        "code": MODEL_CLOUD, "qa": MODEL_CHEAP}, default="qa")
    chain = [{"provider": "deepseek", "model": MODEL_CHEAP},
             {"provider": "opencode", "model": MODEL_CLOUD}]
    router = _router()
    vision_msg = [{"role": "user", "content": [
        {"type": "text", "text": "what is in this image"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ]}]
    with patch("src.api.smart_routing.classify_intent",
               return_value=_intent("qa")) as mock_clf:
        _, res = sr.resolve_smart_chain(router, chain, vision_msg, None, "coder", cfg)
    assert mock_clf.call_count == 1
    # The classifier proposed 'qa' -> non-vision model, which governance excludes.
    assert res[0]["model"] == MODEL_CLOUD
    assert all(s["model"] == MODEL_CLOUD for s in res)
    excluded = json.loads(_decision(router)["excluded_json"])
    assert any(e["model"] == MODEL_CHEAP and e["reason"] == "no_vision" for e in excluded)


def test_matrix_19_oversized_context_excludes_ineligible_models(tmp_path):
    cfg, _ = _cfg(tmp_path)
    cfg.raw["model_limits"] = {
        MODEL_CLOUD: {"context_window": 1000},
        MODEL_CHEAP: {"context_window": 200000},
    }
    cfg.save()
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200)
    sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
        "code": MODEL_CLOUD, "qa": MODEL_CHEAP}, default="qa")
    chain = [{"provider": "opencode", "model": MODEL_CLOUD},
             {"provider": "deepseek", "model": MODEL_CHEAP}]
    router = _router()
    big = _user("fix the parser bug " + ("detail " * 4000))  # ≈ 4400+ tokens
    with patch("src.api.smart_routing.classify_intent",
               return_value=_intent("code")):
        _, res = sr.resolve_smart_chain(router, chain, big, None, "coder", cfg)
    assert res[0]["model"] == MODEL_CHEAP
    assert all(s["model"] == MODEL_CHEAP for s in res)
    excluded = json.loads(_decision(router)["excluded_json"])
    assert any(e["model"] == MODEL_CLOUD and e["reason"] == "context_too_small"
               for e in excluded)


def test_shadow_mode_classifies_and_records_without_reordering(tmp_path):
    """Phase 2: shadow evaluation records what WOULD have been picked; the chain
    returned to the pipeline is unchanged."""
    cfg, _ = _cfg(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200)
    sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
        "code": MODEL_CLOUD, "qa": MODEL_CHEAP}, default="qa", shadow=True)
    chain = [{"provider": "deepseek", "model": MODEL_CHEAP},
             {"provider": "opencode", "model": MODEL_CLOUD}]
    router = _router()
    with patch("src.api.smart_routing.classify_intent",
               return_value=_intent("code")) as mock_clf:
        handled, res = sr.resolve_smart_chain(router, chain, _user("fix the parser bug"),
                                              None, "coder", cfg)
    assert mock_clf.call_count == 1
    assert handled is True and res is None  # None = keep the caller's static chain
    d = _decision(router)
    assert d["path"] == "auto_intent_shadow"
    assert d["action"] == "shadow"
    assert "would pick opencode/deepseek-v4-pro" in d["note"]
    assert im.live_snapshot()["shadow_decisions"] == 1


# ── Supporting units: cache, classifier backends, governance, metrics ────────


def test_cache_key_ignores_operational_inputs():
    base = {"profile": "coder", "mode": "auto_intent", "text": "fix it",
            "labels": ["code", "qa"], "backend": "chat_completion",
            "provider": "deepseek", "model": MODEL_CHEAP}
    k = cc.ClassificationCache.build_key(base)
    # conversation_id / timestamps / balances / capacity are NOT part of the key:
    # extra payload fields would change the hash, so the call site simply never
    # puts them in — assert the builder is a pure function of what it is given.
    assert cc.ClassificationCache.build_key(dict(base)) == k
    assert cc.ClassificationCache.build_key({**base, "text": "fix it "}) != k
    assert cc.ClassificationCache.build_key({**base, "labels": ["qa", "code"]}) != k
    # And the real call site: same content, different conversation → same decision
    # cache key (verified behaviourally in matrix rows 2/3); here assert the key
    # payload in smart_routing contains no operational field names.
    src = (ROOT / "src/api/smart_routing.py").read_text()
    payload = src[src.index('ckey = cache.build_key({\n                    "kind": "intent"'):
                    src.index('res, source = cache.get_or_compute(')]
    for forbidden in ("conversation", "time", "balance", "capacity", "credit"):
        assert forbidden not in payload


def test_cache_lru_bound_and_ttl():
    clock = {"t": 0.0}
    c = cc.ClassificationCache(max_entries=2, ttl_s=10.0, clock=lambda: clock["t"])
    c.set("a", _intent("code"))
    c.set("b", _intent("qa"))
    c.get("a")  # touch 'a' so 'b' is the LRU entry
    c.set("c", _intent("code"))
    assert c.get("b") is None and c.stats["evictions"] == 1
    assert c.get("a") is not None and c.get("c") is not None
    clock["t"] = 11.0
    assert c.get("a") is None and c.stats["expirations"] >= 1


def test_cache_defaults_match_spec():
    assert cc.DEFAULT_TTL_S == 300.0
    assert cc.DEFAULT_MAX_ENTRIES == 8192
    snap = cc.get_default_cache().snapshot()
    assert snap["max_entries"] == 8192 and snap["ttl_s"] == 300.0


def test_failed_classifier_result_is_not_cached():
    c = cc.ClassificationCache(max_entries=4, ttl_s=60.0)
    calls = []

    def compute():
        calls.append(1)
        return _intent(None, [], error="boom")

    c.get_or_compute("k", compute)
    c.get_or_compute("k", compute)
    assert len(calls) == 2


def test_chat_completion_backend_parses_ranking(tmp_path):
    cfg, _ = _cfg(tmp_path)
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200)
    body = json.dumps({"choices": [{"message": {"content": "proposed: code\ncode: 70\nqa: 30"}}],
                       "usage": {"prompt_tokens": 100, "completion_tokens": 20}})
    with patch("src.api.smart_routing._post_chat_completions", return_value=(200, body)) as mock_post, \
         patch("src.server.endpoints._validate_api_base_destination", return_value=None):
        res = sr.classify_intent("fix it", cfg, allowed_labels=["code", "qa"])
    blob = json.dumps([list(mock_post.call_args.args), mock_post.call_args.kwargs],
                      default=str)
    assert '"max_tokens": 900' in blob  # reasoning headroom (deepseek-v4-flash)
    assert res.proposed == "code"
    assert res.ranking == [("code", 0.7), ("qa", 0.3)]
    assert res.backend == "chat_completion" and res.error == ""


def test_backend_abstraction_embedding_and_decision_model(tmp_path):
    cfg, _ = _cfg(tmp_path)
    assert set(ic._BACKEND_CLASSES) == {"chat_completion", "embedding", "decision_model"}

    # embedding backend: rank labels by cosine similarity of mocked embeddings.
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200,
                             backend="embedding")
    ic.EmbeddingClassifier._proto_cache.clear()
    embeds = []

    def fake_embed(self, inputs):
        embeds.append(list(inputs))
        if len(inputs) > 1:  # prototypes, in label order ["code", "qa"]
            return [[0.98, 0.2], [0.1, 0.99]], None
        return [[1.0, 0.0]], None  # the request text

    with patch.object(ic.EmbeddingClassifier, "_embed", fake_embed):
        res = sr.classify_intent("fix the parser", cfg, allowed_labels=["code", "qa"],
                                 descriptions={"code": "code", "qa": "qa"})
    assert res.backend == "embedding" and res.error == ""
    assert res.proposed == "code"
    assert len(embeds) == 2

    # decision_model backend: dedicated decision endpoint contract.
    sr.set_classifier_config(cfg, "deepseek", MODEL_CHEAP, timeout_ms=1200,
                             backend="decision_model")
    body = json.dumps({"ranking": [["qa", 0.8], ["code", 0.2]]})
    with patch("src.api.intent_classifier.post_json", return_value=(200, body)) as mock_post:
        res = sr.classify_intent("what does this mean", cfg,
                                 allowed_labels=["code", "qa"])
    assert res.backend == "decision_model" and res.error == ""
    assert res.proposed == "qa"
    url = mock_post.call_args[0][0]
    assert url.endswith("/intent/decide") 


def test_governance_disabled_provider_is_excluded_not_unknown(tmp_path):
    cfg, _ = _cfg(tmp_path)
    cfg.raw["providers"]["opencode"]["enabled"] = False
    cfg.save()
    chain = [{"provider": "opencode", "model": MODEL_CLOUD},
             {"provider": "deepseek", "model": MODEL_CHEAP}]
    gv = gov.apply_hard_constraints(chain, cfg, gov.make_context(
        cfg, profile="coder", has_vision=False, request_tokens=10))
    assert [s["provider"] for s in gv.eligible] == ["deepseek"]
    assert gv.reason_counts().get("provider_disabled") == 1


def test_metrics_snapshot_and_prometheus_lines(tmp_path):
    cfg, engine = _cfg(tmp_path)
    im.reset()
    im.note_classification("classifier", latency_ms=120, cost_usd=0.0002)
    im.note_classification("cache")
    im.note_selection("coder", "intent_map")
    im.note_exclusions({"breaker": 2})
    im.note_fallback("coder", "margin_gate")
    snap = im.live_snapshot()
    assert snap["classifications"]["classifier"] == 1
    assert snap["classifications"]["cache"] == 1
    assert snap["selections"]["coder|intent_map"] == 1
    assert snap["exclusions"]["breaker"] == 2
    assert snap["fallbacks"]["coder|margin_gate"] == 1
    lines = im.metric_lines(cache=cc.ClassificationCache(), engine=engine)
    joined = "\n".join(lines)
    assert "lcp_intent_classifications_total" in joined
    assert "lcp_intent_classifier_latency_ms_sum" in joined
    assert "lcp_intent_classifier_cost_usd_total" in joined
    assert "lcp_intent_cache_entries" in joined
    assert "lcp_routing_selections_total" in joined
    full = im.snapshot(engine, hours=24)
    assert full["live"]["classifications"]["classifier"] == 1
    assert full["window"]["decisions"] == 0
    assert "error" not in full["window"]


def test_migration_046_upgrades_and_downgrades():
    """Migration 046 executed for real against sqlite (upgrade + downgrade).

    The alpine ``alembic`` library is only present in the LCP image; the migration
    module imports ``alembic.op`` at import time, so on a host without it a stub
    module is injected (``upgrade(conn)``/``downgrade(conn)`` take the connection
    directly and never call into alembic).
    """
    import importlib.util
    import sys
    import types
    from src.api.models import RoutingDecision

    if "alembic" not in sys.modules or not hasattr(sys.modules["alembic"], "op"):
        stub = types.ModuleType("alembic")
        stub.op = types.SimpleNamespace(get_bind=lambda: None)
        sys.modules["alembic"] = stub

    path = str(ROOT / "alembic/versions/046_routing_decision_auto_intent_v2.py")
    spec = importlib.util.spec_from_file_location("mig046", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "046" and mod.down_revision == "045"
    added_expected = {
        "classification_source", "confidence", "margin", "classification_latency_ms",
        "classifier_backend", "classifier_provider", "classifier_model",
        "classifier_cost_usd", "selection_reason", "excluded_json", "served_provider",
        "served_model", "served_after_fallback", "agent_role",
    }
    model_cols = {c.name for c in RoutingDecision.__table__.columns}
    declared = {c[0] for c in mod._COLUMNS}
    assert added_expected <= model_cols
    assert added_expected == declared

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE routing_decisions (id INTEGER PRIMARY KEY, profile VARCHAR(64), "
        "base_intent VARCHAR(64), model VARCHAR(128), provider VARCHAR(64), path VARCHAR(64), "
        "note TEXT, semantic_json TEXT, action VARCHAR(32), score FLOAT, fired_rules TEXT, "
        "from_model VARCHAR(128), from_provider VARCHAR(64), session_id VARCHAR(128), "
        "created_at DATETIME, tool_count INTEGER, intent_text TEXT)"
    )
    mod.upgrade(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(routing_decisions)")}
    for added in added_expected:
        assert added in cols, f"{added} missing after upgrade()"
    mod.upgrade(conn)  # idempotent retry
    assert len({r[1] for r in conn.execute("PRAGMA table_info(routing_decisions)")}
               ) == len(cols)
    mod.downgrade(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(routing_decisions)")}
    for added in ("classification_source", "selection_reason", "served_provider"):
        assert added not in cols
