"""The Providers page — its own page since 2026-11-25 (CUR-358).

Operator, 2026-11-25:

  "in LCP we can remove the leaderboard from models .. actually the entire page, as we
   have that in routing definition, we should however leave providers and modernize it a
   bit with UI to fit the other pages we have"

Three claims are pinned here against the REAL renderer, because each one can rot
silently while /providers still answers 200:

1. **Models is gone and the board did not move.** The leaderboard was already one
   partial (`sec_leaderboard.html`) rendered by Routing definitions → Arena boards, so
   deleting the page must not delete a table — and `/models` must land on that table.
2. **Each tab ships ONE panel and ONE script.** Before this, all four panels sat in the
   DOM behind CSS and every tab began every poll: the Health tab paid for the registry
   table, the routing editor and the capability probe.
3. **The UI is the house UI.** Server-side `.page-tabs` links (a tab is a URL), `.card`
   surfaces, breadcrumbs — not the ad-hoc inline-styled boxes the merged page carried.
"""
from __future__ import annotations

import os
import re

import pytest
from unittest.mock import MagicMock

from page_js import page_js

TEMPLATES = os.path.join(os.path.dirname(__file__), "..", "src", "ui", "templates", "jinja")
SECTIONS = os.path.join(TEMPLATES, "sections")


@pytest.fixture
def engine(temp_db):
    return temp_db[1]


@pytest.fixture
def cfg():
    c = MagicMock()
    c.providers = {
        "opencode": {"api_key_env": "OC", "api_base": "https://opencode.ai/inference/go/v1",
                     "models": ["glm-5.3-flash"], "type": "opencode"},
        "local-sparks": {"api_base": "http://192.168.1.107:18300/v1",
                         "models": ["GLM-5.3-Flash-EXL3"], "type": "local"},
    }
    c.profiles = {"l2": {"chain": [{"provider": "opencode", "model": "glm-5.3-flash"}]}}
    c.server = {"port": 8734}
    return c


def page(cfg, engine, params=None):
    """The page plus every script it references.

    Since CUR-381 the per-pane scripts are static assets, so "is this symbol on
    this tab?" has to look at the assets the page links, not just its inline
    markup. ``page_js`` concatenates them in document order; the HTML is
    included too, so markup assertions keep working.
    """
    from src.ui.pages import render_providers_page
    return page_js(render_providers_page(cfg, engine, params or {}))


def _sec(name):
    return open(os.path.join(SECTIONS, name)).read()


# ── 1. one page, four real URLs ─────────────────────────────────────────────

def test_the_tab_strip_is_server_rendered_links(cfg, engine):
    """A tab is a URL: bookmarkable, shareable, reloadable without a `#hash` shim."""
    html = page(cfg, engine)
    strip = html.split('<div class="page-tabs">')[1].split("</div>")[0]
    assert re.findall(r'href="([^"]+)"', strip) == [
        "/providers", "/providers?tab=health", "/providers?tab=capabilities"]
    assert [m for m in re.findall(r'>([^<]+)</a>', strip)] == [
        "Registry", "Health &amp; Failovers", "Model Capabilities"]


def test_the_client_side_tab_switcher_is_gone(cfg, engine):
    """`switchProvTab` + the `#hash` deep link existed to fake a URL client-side."""
    for pane in ("config", "health", "capabilities"):
        html = page(cfg, engine, {"tab": pane})
        for dead in ("switchProvTab", "applyHashTab", "window.location.hash"):
            assert dead not in html, (pane, dead)


def test_each_tab_marks_itself_active_and_the_request_decides_which(cfg, engine):
    for params, href in (({}, "/providers"),
                         ({"tab": "config"}, "/providers"),
                         ({"tab": "health"}, "/providers?tab=health"),
                         ({"tab": "capabilities"}, "/providers?tab=capabilities")):
        html = page(cfg, engine, params)
        active = re.findall(r'class="tab-btn active" href="([^"]+)"', html)
        assert active == [href], params


def test_an_unknown_tab_falls_back_to_config(cfg, engine):
    """"?tab=licenses" has never existed; it lands on the default, never a blank page."""
    html = page(cfg, engine, {"tab": "licenses"})
    assert 'id="providersBody"' in html


def test_the_page_carries_a_breadcrumb(cfg, engine):
    html = page(cfg, engine, {"tab": "config"})
    assert '<nav class="breadcrumbs"' in html
    assert ">Registry<" in html


# ── 2. one panel, one script per tab ────────────────────────────────────────

PANES = {
    "config": ("providersBody", "provForm", "provPreset"),
    "health": ("providerHealthBody", "phProbeNow", "failoverBody"),
    "capabilities": ("capsRows", "capsError"),
}


@pytest.mark.parametrize("pane", sorted(PANES))
def test_a_tab_renders_only_its_own_panel(cfg, engine, pane):
    html = page(cfg, engine, {"tab": pane})
    for other, markers in PANES.items():
        for marker in markers:
            if other == pane:
                assert 'id="%s"' % marker in html, (pane, marker)
            else:
                assert 'id="%s"' % marker not in html, (pane, "leaked", marker)


@pytest.mark.parametrize("pane", sorted(PANES))
def test_a_tab_ships_only_its_own_script(cfg, engine, pane):
    """A symbol is the honest test: it is the code that runs, not the markup."""
    html = page(cfg, engine, {"tab": pane})
    own = {"health": "function phRender(",
           "config": "function saveProvider(",
           "capabilities": "function loadCaps("}[pane]
    assert own in html, (pane, own)
    for other, symbol in (("health", "function phRender("),
                          ("config", "function saveProvider("),
                          ("capabilities", "function loadCaps(")):
        if other != pane:
            assert symbol not in html, (pane, "ships", symbol)


def test_the_health_poll_only_starts_where_the_matrix_is(cfg, engine):
    """`loadProviderHealth()` at parse time on another tab polls a missing element."""
    html = page(cfg, engine, {"tab": "config"})
    assert "loadProviderHealth();" not in html


# ── 3. the house UI, not the merged page's inline styling ───────────────────

def test_the_panels_are_cards_and_the_styles_came_out_of_the_markup(cfg, engine):
    """Page-local CSS belongs in a head partial, like every other page here."""
    markup = _sec("sec_providers.html")
    assert "<style>" not in markup, "the section markup carries CSS again"
    head = _sec("sec_providers_head.html")
    assert "<style>" in head
    for rule in (".ph-matrix", ".ph-sum-row", ".ph-tag-warn", ".ph-cellpanel"):
        assert rule in head, rule


def test_the_summary_is_one_card_not_five_boxes(cfg, engine):
    """Five same-weight metric boxes for five integers made nothing important."""
    html = page(cfg, engine, {"tab": "health"})
    assert 'class="card ph-sum"' in html
    assert html.count('class="metric-card') == 0


def test_the_topbar_status_pill_renders_on_providers(cfg, engine):
    """The live gateway status pill lives in the sticky topbar on every page."""
    html = page(cfg, engine)
    assert 'id="gwStatusPill"' in html


# ── 4. the nav and the removed page ────────────────────────────────────────

def test_providers_replaced_models_in_the_nav(cfg, engine):
    """The nav entry is Providers, and it is the active one on its own page."""
    nav = page(cfg, engine).split('class="sidebar-nav"')[1].split("</nav>")[0]
    assert 'href="/providers"' in nav
    assert 'href="/models"' not in nav
    assert 'href="/providers" class="active" aria-current="page"' in nav
    assert "<span>Providers</span>" in nav


def test_endpoints_table_has_filter_and_auth_column_not_key(cfg, engine):
    """The Key column lied about subscription wires; Auth says sign-in/key/missing."""
    from src.api.credential_store import get_credential_store
    store = get_credential_store(engine)
    if store is not None:
        store.set("opencode", "sk-test")
    cfg.providers["gemini"] = {"api_base": "", "models": ["m"], "wire": "agy_acp"}
    cfg.profiles["l2"]["chain"].append({"provider": "gemini", "model": "m"})
    cfg.providers["deepseek"] = {"api_base": "https://api.deepseek.com/v1",
                                 "models": ["deepseek-chat"], "type": "deepseek"}
    html = page(cfg, engine)
    assert 'id="provFilterText"' in html
    assert 'id="provFilterStatus"' in html
    assert "Filter by name, type, or URL" in html
    assert '<th scope="col">Auth</th>' in html
    assert '<th scope="col">Key</th>' not in html
    assert "sign-in" in html
    assert "key stored" in html
    assert "missing" in html
    # A local endpoint runs keyless — it must not read as a red "missing" key.
    assert "none needed" in html
    # local-sparks is in no chain -> marked unused; opencode is used by l2.
    assert 'class="badge prov-unused"' in html
    assert 'data-unused="1"' in html
    assert 'data-unused="0"' in html


def test_provider_key_supplied_by_env_is_not_marked_missing(cfg, engine, monkeypatch):
    """Env credentials resolve first at request time, so the Auth column must count them."""
    monkeypatch.setenv("OC", "sk-env")
    html = page(cfg, engine)
    row = html.split('data-name="opencode"', 1)[1].split("</tr>", 1)[0]
    assert "key stored" in row
    assert "missing" not in row


def test_health_tab_has_stale_toggle_and_clean_button(cfg, engine):
    html = page(cfg, engine, {"tab": "health"})
    assert 'id="phShowStale"' in html
    assert "Show stale rows" in html
    assert 'id="phCleanStale"' in html
    assert "Clean stale rows" in html
    assert "/api/providers/health/prune" in html
    assert "include_orphans=1" in html


def test_the_models_page_template_is_gone(cfg, engine):
    assert not os.path.exists(os.path.join(TEMPLATES, "pages", "models.html"))
    assert not os.path.exists(os.path.join(SECTIONS, "sec_models.html"))
    assert not os.path.exists(os.path.join(SECTIONS, "sec_models_script.html"))
    assert not os.path.exists(os.path.join(TEMPLATES, "pages", "routingdefs.html"))
