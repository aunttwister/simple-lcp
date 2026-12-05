"""The Settings page must carry the vendor-plugin switches (CUR-368).

Operator, 2026-12-01: "in which settings are these plugin toggles?" — and the honest
answer on this line was "nowhere in the UI". The toggle existed as
``GET/POST /api/settings/plugins`` and had already provisioned ``agy`` in 14.6 s, but
the 6-page UI rewrite never grew a card for it, so the only way to flip a vendor was
curl. That is the exact way this feature can rot again: every backend test passes
while the operator cannot reach the control.

Pinned here against the REAL renderer, not the template source:

1. the card exists on the SERVED page, with the container the JS fills;
2. it reads and writes the SAME endpoint the backend serves, both verbs;
3. a failed toggle puts the checkbox back — the server rolls the toggle back, and a
   control that disagrees with the gateway is worse than no control.

The script block itself is parse-checked by ``test_rendered_scripts_parse.py``.
"""
from __future__ import annotations

import pytest
from unittest.mock import MagicMock

from page_js import page_js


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
    c.server = {"port": 8734}
    return c


def page(cfg, engine):
    """The page plus every script it links.

    CUR-381 moved the settings behaviour into /static/js/settings.js so it can be
    cached and revalidated; a source assertion has to read that file too.
    """
    from src.ui.pages import render_settings_page
    return page_js(render_settings_page(cfg, engine))


def test_the_settings_page_renders_the_vendor_plugin_card(cfg, engine):
    html = page(cfg, engine)
    assert "<h2>Vendor plugins</h2>" in html


def test_the_card_has_the_container_the_script_fills(cfg, engine):
    """Without #pluginRows the script returns early and the card stays empty forever."""
    html = page(cfg, engine)
    assert 'id="pluginRows"' in html
    assert 'id="agyStatus"' in html


def test_it_talks_to_the_endpoint_the_backend_actually_serves(cfg, engine):
    """A card pointed at a route that does not exist answers nothing at all."""
    html = page(cfg, engine)
    assert html.count("/api/settings/plugins") >= 2, "the card must both read and write"
    assert "method: 'POST'" in html


def test_a_rejected_toggle_puts_the_checkbox_back(cfg, engine):
    """The server rolls a failed toggle back; the checkbox has to follow it."""
    html = page(cfg, engine)
    assert "input.checked = !wanted" in html


def test_it_says_when_it_is_downloading_the_binary(cfg, engine):
    """280 MB with no message is indistinguishable from a hang."""
    html = page(cfg, engine)
    assert "280 MB" in html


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
