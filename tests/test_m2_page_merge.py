"""Entity-first 6-page navigation, section isolation, and legacy URL redirects."""
from __future__ import annotations

import os
import re

import pytest
from unittest.mock import MagicMock

from src.ui.pages import (
    render_home_page,
    render_traffic_page,
    render_spend_page,
    render_profiles_page,
    render_providers_page,
    render_settings_page,
)

TEMPLATES = os.path.join(os.path.dirname(__file__), "..", "src", "ui", "templates", "jinja")


@pytest.fixture
def cfg():
    c = MagicMock()
    c.providers = {
        "deepseek": {"api_base": "https://api.deepseek.com/v1", "models": ["deepseek-v4-pro"]},
    }
    c.profiles = {
        "l2": {
            "chain": [{"provider": "deepseek", "model": "deepseek-v4-pro"}],
            "forbidden_tools": [],
        }
    }
    c.raw = {"providers": c.providers, "profiles": c.profiles, "dynamic_routing": {}}
    c.dynamic_routing = {}
    c.conversation_titling = {"enabled": True, "model": None, "interval_hours": 24, "scope": "untitled"}
    c.ui = MagicMock()
    c.ui.plugin_header = MagicMock(enabled=False)
    return c


def test_sidebar_has_entity_first_six_items(cfg):
    html = render_home_page(cfg)
    nav = html.split('class="sidebar-nav"')[1].split("</nav>")[0]
    hrefs = re.findall(r'href="([^"]+)"', nav)
    assert hrefs == ["/", "/traffic", "/spend", "/profiles", "/providers", "/settings"]
    assert "Observe" in nav and "Configure" in nav


def test_traffic_tabs_isolate_sections(cfg):
    conv = render_traffic_page(cfg, None, {"tab": "conversations"})
    req = render_traffic_page(cfg, None, {"tab": "requests"})
    ev = render_traffic_page(cfg, None, {"tab": "evidence"})
    assert "conv-table" in conv or "In flight" in conv
    assert "evidence" in ev.lower()
    assert "<!DOCTYPE html>" in req


def test_traffic_requests_tab_exposes_decision_graph(cfg):
    """CUR-105: the requests table mounts a lazy per-row decision graph.

    The graph is the logtable ``expand`` hook (chevron → decision-graph fetch)
    rendered by the dedicated static module, loaded with ``defer`` beside
    logtable.js so it exists before the DOMContentLoaded mount. No new page,
    no new nav entry.
    """
    html = render_traffic_page(cfg, None, {"tab": "requests"})
    assert "static/js/decision-graph.js" in html
    assert "/api/work/decision-graph" in html
    assert "LCPDecisionGraph.render" in html
    # The requests mount passes the request id through the lazy expand hook.
    assert "param: 'request_id'" in html


def test_spend_tabs_isolate_sections(cfg):
    usage = render_spend_page(cfg, None, {"tab": "usage"})
    budgets = render_spend_page(cfg, None, {"tab": "budgets"})
    alerts = render_spend_page(cfg, None, {"tab": "alerts"})
    assert 'id="cacheRows"' in usage
    assert 'id="budgetsBody"' in budgets or "budget" in budgets.lower()
    assert "alert" in alerts.lower()
    assert 'id="cacheRows"' not in alerts


def test_primary_pages_render_with_env_configured_provider(cfg, monkeypatch):
    """A provider whose key comes from api_key_env must not break page rendering.

    Guards the renderer's module-level Jinja environment against a local variable
    shadowing it while provider credentials are resolved for the Auth column.
    """
    cfg.providers["deepseek"]["api_key_env"] = "DEEPSEEK_API_KEY"
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-smoke")
    for html in (
        render_home_page(cfg),
        render_traffic_page(cfg),
        render_spend_page(cfg),
        render_profiles_page(cfg),
        render_providers_page(cfg),
        render_settings_page(cfg),
    ):
        assert html.lstrip().startswith("<!DOCTYPE html>")
        assert 'id="gwStatusPill"' in html
    assert "key stored" in render_providers_page(cfg)


def test_all_six_primary_pages_render_html(cfg):
    for html in (
        render_home_page(cfg),
        render_traffic_page(cfg),
        render_spend_page(cfg),
        render_profiles_page(cfg),
        render_providers_page(cfg),
        render_settings_page(cfg),
    ):
        assert html.strip().startswith("<!DOCTYPE html>")
        assert 'id="gwStatusPill"' in html
