"""Tests for the simplified src/api/router.py facade."""
from types import SimpleNamespace

from src.api.models import Base, get_engine
from src.api.router import (
    CapabilityRouter,
    ClassifyResult,
    _CONTEXT_OUTPUT_RESERVE,
    _DEFAULT_CONTEXT_WINDOW,
    benchmark_model_name,
    detect_quantization,
    logical_model_name,
    normalize_model_id,
    routing_status,
)


def test_normalize_and_quantization():
    assert normalize_model_id("/models/Qwen3.6-27B-Q4_K_M.gguf") == "qwen3.6-27b-q4_k_m"
    assert normalize_model_id("deepseek/deepseek-v4-pro") == "deepseek-v4-pro"
    assert detect_quantization("/models/qwen3.6-27b-q4_k_m.gguf") == "Q4_K_M"
    assert detect_quantization("claude-sonnet-5") is None
    assert logical_model_name("openai/gpt-5") == "gpt-5"
    assert benchmark_model_name("openai/gpt-5") == "gpt-5"


def test_context_window_checks():
    router = CapabilityRouter(enabled=False)
    cfg = SimpleNamespace(model_limits={
        "small-model": {"context_window": 16384},
        "big-model": {"context_window": 200000},
    })
    assert router._fits_context("small-model", 4000, cfg) is True
    assert router._fits_context("small-model", 12000, cfg) is False
    assert router._fits_context("big-model", 100000, cfg) is True
    assert router._fits_context("unknown-model", 1000, cfg) is True
    assert router._context_window_for("unknown-model", cfg) == _DEFAULT_CONTEXT_WINDOW

    chain = [
        {"provider": "p1", "model": "small-model"},
        {"provider": "p2", "model": "big-model"},
    ]
    assert router._max_routable_context(chain, cfg) == 200000
    assert _CONTEXT_OUTPUT_RESERVE == 8192


def test_is_enabled_and_select_step_static_vs_smart(tmp_path):
    db_path = str(tmp_path / "router.db")
    engine = get_engine(db_path)
    Base.metadata.create_all(engine)

    cfg = SimpleNamespace(
        providers={
            "p1": {"api_base": "https://p1.example/v1", "models": ["m1"]},
            "p2": {"api_base": "https://p2.example/v1", "models": ["m1"]},
        },
        profiles={
            "static_prof": {"chain": [{"provider": "p1", "model": "m1"}]},
            "smart_prof": {
                "chain": [
                    {"provider": "p1", "model": "m1"},
                    {"provider": "p2", "model": "m1"},
                ]
            },
        },
        raw={
            "dynamic_routing": {
                "smart_profiles": {
                    "smart_prof": {"mode": "auto_tier"},
                }
            }
        },
        pricing={},
    )

    router = CapabilityRouter(enabled=True, db_path=db_path)
    assert router.is_enabled(cfg, "static_prof") is False
    assert router.is_enabled(cfg, "smart_prof") is True

    # Simulate p1 unhealthy -> auto_tier (single distinct model) promotes p2
    router._provider_available = lambda step, profile=None, config=None: step["provider"] == "p2"
    chain = list(cfg.profiles["smart_prof"]["chain"])
    reordered = router.select_step(
        messages=[{"role": "user", "content": "hello"}],
        chain=chain,
        profile="smart_prof",
        config=cfg,
    )
    assert reordered is not None
    assert reordered[0]["provider"] == "p2"
    recent = router.recent_decisions(limit=5)
    assert len(recent) >= 1
    assert recent[0]["profile"] == "smart_prof"

    status = routing_status(cfg)
    assert status["enabled"] is True
    assert status["per_profile"]["smart_prof"]["mode"] == "auto_tier"
    assert status["per_profile"]["static_prof"]["mode"] == "static"
