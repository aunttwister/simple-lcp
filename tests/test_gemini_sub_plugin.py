"""Tests for the gemini subscription cost plugin + wire selection (CUR-365)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.api.cost_plugins.base import get_registry
from src.api.cost_plugins.gemini_sub import GeminiSubCostPlugin
from src.api.request_pipeline import (
    ANTHROPIC_WIRE,
    OPENAI_WIRE,
    _select_wire_format,
)


# ── Plugin contract ────────────────────────────────────────────────────────


def test_plugin_is_unpriced_by_design():
    plugin = GeminiSubCostPlugin()
    assert plugin.get_pricing("gemini-4-neon") is None
    assert plugin.calculate_cost("gemini-4-neon", {"input_tokens": 1000,
                                                  "output_tokens": 500}) is None


def test_preset_selects_the_acp_wire_and_no_http_endpoint():
    """ACP means no URL at all: agy talks to Google, not LCP."""
    preset = GeminiSubCostPlugin().preset or {}
    assert preset["api_base"] == ""
    assert preset["wire"] == "agy_acp"
    assert preset["interactive_only"] is True
    assert "gemini-4-neon" in preset["models"]


def test_the_banned_http_wire_is_not_even_importable():
    """`gemini_oauth` / `wire_codeassist` are NOT ported onto the prod line.

    Reaching Google's Code Assist endpoint with agy's OAuth client is the
    pattern the 2026-12-01 terms still ban. Keeping the modules absent is a
    stronger guarantee than keeping them unused.
    """
    import importlib
    import pytest

    for module in ("src.api.wire_codeassist",
                   "src.api.cost_plugins.gemini_oauth"):
        with pytest.raises(ImportError):
            importlib.import_module(module)
    preset = GeminiSubCostPlugin().preset or {}
    assert preset["wire"] == "agy_acp"


def test_plugin_registers_itself_on_import():
    """Hermetic: a fresh interpreter, so import order in a full run cannot matter."""
    import subprocess
    import sys
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-c",
         "from src.api.cost_plugins.base import get_registry;"
         "import src.api.cost_plugins.gemini_sub;"
         "p = get_registry().for_provider('gemini');"
         "print(p.provider_name if p else 'MISSING')"],
        capture_output=True, text=True, cwd=str(repo), timeout=120,
    )
    assert result.stdout.strip() == "gemini", result.stderr[-800:]


def test_component_factory_knows_the_gemini_type():
    from src.api.cost_plugins.base import CostPluginsComponent

    component = CostPluginsComponent()
    factories = component._build_factories(engine=object())
    assert "gemini" in factories
    assert factories["gemini"]().provider_name == "gemini"


# ── Wire selection ─────────────────────────────────────────────────────────


def test_agy_aliases_select_the_acp_wire():
    for wire in ("agy_acp", "agy", "agy-acp", "acp", "antigravity"):
        assert _select_wire_format(
            {"provider": "gemini", "wire": wire}, {"model": "gemini-4-neon"},
        ) == "agy_acp", wire


def test_explicit_overrides_win():
    assert _select_wire_format(
        {"provider": "gemini", "wire": "openai", "base_url": "http://127.0.0.1:9999"},
        {"model": "gemini-4-neon"},
    ) == OPENAI_WIRE


def test_openai_and_anthropic_paths_unchanged():
    assert _select_wire_format(
        {"provider": "p", "base_url": "http://127.0.0.1:8735"}, {"model": "gpt-5.6-luna"},
    ) == OPENAI_WIRE
    assert _select_wire_format(
        {"provider": "p"}, {"model": "claude-opus-4-9"},
    ) == ANTHROPIC_WIRE


# ═══════════════════════════════════════════════════════════════════════════
# Ledger-backed usage: fetch_usage / fetch_summary / fetch_subscription
# ═══════════════════════════════════════════════════════════════════════════
# The flat subscription has no vendor usage API, so these read the gateway's
# own ``requests`` table — exactly what the Usage page needs to show a
# subscription's real (estimated) consumption without inventing a price.


def _create_engine_and_table():
    """Create a SQLAlchemy engine + ``requests`` table in a temp in-memory DB."""
    from src.api.models import Base, get_engine
    engine = get_engine(":memory:")
    Base.metadata.create_all(engine, tables=[Base.metadata.tables["requests"]])
    return engine


def _insert_request(engine, **kwargs):
    """Insert a row into the ``requests`` table (provider defaults to gemini-sub).

    The default timestamp is RELATIVE to now, not a pinned calendar date: the
    ``daily``/``weekly``/``monthly`` windows are computed against the current
    clock, so a literal date makes every window assertion pass only during the
    month it was written and fail forever after.
    """
    from src.api.models import Request, get_session
    defaults = {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
        "profile": "l2",
        "model": "gemini-4-neon",
        "provider": "gemini-sub",
        "prompt_tokens": 500,
        "completion_tokens": 200,
        "cache_hit_tokens": 0,
        "cache_miss_tokens": 0,
        "cost": 0.0,
        "latency_ms": 100,
        "success": 1,
        "error_type": None,
        "tools_blocked": None,
    }
    defaults.update(kwargs)
    with get_session(engine) as session:
        session.add(Request(**defaults))
        session.commit()


@pytest.fixture
def g_engine():
    return _create_engine_and_table()


@pytest.fixture
def g_plugin(g_engine):
    """A gemini plugin bound to provider 'gemini-sub' with the test engine."""
    return GeminiSubCostPlugin(engine=g_engine).bind_provider("gemini-sub")


def test_no_engine_returns_empty_or_none():
    p = GeminiSubCostPlugin(engine=None)
    assert p.fetch_usage() == []
    assert p.fetch_summary() is None
    assert p.fetch_subscription() is None
    assert p.supports_balance() is False
    assert p.fetch_balance() is None


class TestGeminiFetchUsage:
    def test_empty_db(self, g_plugin):
        assert g_plugin.fetch_usage() == []

    def test_aggregates_gemini_rows(self, g_plugin):
        _insert_request(engine=g_plugin._engine, prompt_tokens=500, completion_tokens=200,
                        timestamp="2026-12-01T10:00:00")
        _insert_request(engine=g_plugin._engine, prompt_tokens=300, completion_tokens=100,
                        timestamp="2026-12-01T12:00:00")
        rows = g_plugin.fetch_usage()
        assert len(rows) == 1
        r = rows[0]
        assert r["provider"] == "gemini-sub"
        assert r["prompt_tokens"] == 800
        assert r["completion_tokens"] == 300
        assert r["request_count"] == 2
        assert r["cost"] == 0.0

    def test_excludes_other_providers(self, g_plugin):
        _insert_request(engine=g_plugin._engine, provider="deepseek")
        _insert_request(engine=g_plugin._engine, provider="gemini-sub")
        rows = g_plugin.fetch_usage()
        assert len(rows) == 1
        assert rows[0]["provider"] == "gemini-sub"

    def test_excludes_failed_requests(self, g_plugin):
        _insert_request(engine=g_plugin._engine, success=0)
        _insert_request(engine=g_plugin._engine, success=1)
        assert len(g_plugin.fetch_usage()) == 1


class TestGeminiFetchSummary:
    def test_empty_db_shape(self, g_plugin):
        s = g_plugin.fetch_summary()
        assert s["daily"] == {"tokens": 0, "cost": 0.0, "requests": 0}
        assert s["weekly"] == {"tokens": 0, "cost": 0.0, "requests": 0}
        assert s["monthly"] == {"tokens": 0, "cost": 0.0, "requests": 0}

    def test_recent_row_counts_all_windows(self, g_plugin):
        now = datetime.now(timezone.utc)
        _insert_request(engine=g_plugin._engine,
                        timestamp=now.strftime("%Y-%m-%dT%H:%M:%S"),
                        prompt_tokens=1000, completion_tokens=200)
        s = g_plugin.fetch_summary()
        assert s["daily"]["requests"] == 1
        assert s["daily"]["tokens"] == 1200
        assert s["daily"]["cost"] == 0.0


class TestGeminiFetchSubscription:
    def test_flat_snapshot(self, g_plugin):
        _insert_request(engine=g_plugin._engine, prompt_tokens=1000, completion_tokens=200)
        sub = g_plugin.fetch_subscription()
        assert sub["billing"] == "flat"
        assert sub["metered"] is False
        assert "note" in sub
        assert "summary" in sub
        assert sub["summary"]["daily"]["tokens"] == 1200

    def test_no_engine_returns_none(self):
        assert GeminiSubCostPlugin(engine=None).fetch_subscription() is None
