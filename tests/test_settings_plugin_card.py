"""The Settings page must keep its vendor-plugin switches (CUR-368).

This is the STAGING variant of the card test. Staging's card is the older,
server-rendered design: Jinja loops ``payload.plugins`` into rows
(``pluginToggle_<name>``) and its toggle JS uses the ``box``/``want`` names —
it does NOT use prod's client-rendered ``pluginRows`` container. Both designs
share the same backend, the same endpoints and — since 2026-12-01 — the same
sign-in flow and the same audit strip.

The reason this file exists is the same on both lines: every backend test can
pass while the page never grew (or lost) the control, and the operator finds
out by going looking for it. Pinned here against the REAL renderer:

1. the card exists on the SERVED page, one toggle per optional vendor;
2. it reads and writes the SAME endpoint the backend serves, both verbs;
3. a failed toggle puts the checkbox back — the server rolls the toggle back,
   and a control that disagrees with the gateway is worse than no control;
4. the sign-in the gemini toggle starts is reachable from the page (URL link,
   code box, submit), and the audit strip that proves install/uninstall is on it.

The script block itself is parse-checked by ``test_rendered_scripts_parse.py``.
"""
from __future__ import annotations

import pytest
from unittest.mock import MagicMock


@pytest.fixture
def engine(temp_db):
    return temp_db[1]


@pytest.fixture
def cfg():
    c = MagicMock()
    c.providers = {
        "local-sparks": {"api_base": "http://192.168.1.107:18300/v1",
                         "models": ["GLM-5.3-Flash-EXL3"], "type": "local"},
        "gemini-sub": {"api_base": "", "models": ["gemini-4-neon"], "type": "gemini",
                       "wire": "agy_acp", "interactive_only": True},
    }
    c.profiles = {"agy-test": {"chain": [{"provider": "gemini-sub",
                                          "model": "gemini-4-neon"}]}}
    c.server = {"port": 8735}
    return c


def page(cfg, engine):
    from src.ui.pages import render_settings_page
    return render_settings_page(cfg, engine)


def test_the_settings_page_renders_the_vendor_plugin_card(cfg, engine):
    html = page(cfg, engine)
    assert "<h2>Vendor plugins</h2>" in html


def test_one_toggle_per_optional_vendor_is_server_rendered(cfg, engine):
    html = page(cfg, engine)
    for vendor in ("commandcode", "opencode", "deepseek", "gemini"):
        assert f'pluginToggle_{vendor}' in html, vendor


def test_it_talks_to_the_endpoint_the_backend_actually_serves(cfg, engine):
    """A card pointed at a route that does not exist answers nothing at all."""
    html = page(cfg, engine)
    assert html.count("/api/settings/plugins") >= 2, "the card must both read and write"
    assert "method: 'POST'" in html


def test_a_rejected_toggle_puts_the_checkbox_back(cfg, engine):
    """The server rolls a failed toggle back; the checkbox has to follow it."""
    html = page(cfg, engine)
    assert "box.checked = !want" in html


def test_it_says_when_it_is_downloading_the_binary(cfg, engine):
    """280 MB with no message is indistinguishable from a hang."""
    html = page(cfg, engine)
    assert "provisions the" in html


def test_the_card_carries_the_sign_in_flow(cfg, engine):
    """Sign-in happens at enable: URL link, code box, submit — not a docker command."""
    html = page(cfg, engine)
    for marker in ('id="agyLogin"', 'id="agyLoginUrl"', 'id="agyLoginCode"',
                   'id="agyLoginSubmit"', 'id="agyLoginCancel"'):
        assert marker in html, marker


def test_the_card_talks_to_the_login_endpoint(cfg, engine):
    html = page(cfg, engine)
    assert "/api/settings/plugins/login" in html


def test_the_card_shows_the_audit_strip(cfg, engine):
    """The operator asked to SEE install/uninstall happen; the strip is where."""
    html = page(cfg, engine)
    assert 'id="pluginEvents"' in html
    assert "Recent changes" in html


def test_the_strip_renders_install_and_toggle_facts(cfg, engine):
    """The formatter must turn audit rows into human lines, not JSON."""
    html = page(cfg, engine)
    assert "agy" in html and "installed or removed" in html
