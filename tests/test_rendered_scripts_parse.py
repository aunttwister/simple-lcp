"""Every page's script blocks must PARSE.

Why this exists: on 2026-11-19 a merge (`0c8735a`) resolved a conflict hunk by keeping
BOTH sides of a chart config — a per-chart IIFE copy of `darkOpts` and prod's `costOpts`.
Two `options:` keys with no comma between them is a SyntaxError, and because a browser
parses a script block as a unit, the error killed the ENTIRE block: the Overview home page
had been inert for a day and nothing noticed.

Nothing caught it. Every existing test reads one partial at a time and asserts that
particular strings are present — all of which were present. `node --check` on the SERVED
page is what found it, so that check now runs here. `node` parses the block as the browser
would, which is the only way to test "does this script run" without a browser.

Skipped when `node` is unavailable, and it says so rather than passing silently.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess

import pytest
from unittest.mock import MagicMock

from page_js import page_js, static_js

REPO = os.path.join(os.path.dirname(__file__), "..")

node = shutil.which("node")
pytestmark = pytest.mark.skipif(node is None, reason="node is not installed")


@pytest.fixture
def engine(temp_db):
    return temp_db[1]


@pytest.fixture
def cfg():
    c = MagicMock()
    c.providers = {"deepseek": {"api_key_env": "DEEPSEEK_API_KEY",
                                "api_base": "https://api.deepseek.com/v1",
                                "models": ["deepseek-chat"]}}
    c.profiles = {"l2": {"forbidden_tools": [], "chain": []}}
    c.server = {"port": 8734}
    return c


def _pages():
    from src.ui import pages
    return pages


#: (label, renderer) — the same surfaces test_m2_page_merge renders, plus every
#: routing-definitions tab.
PAGES = [
    ("/", lambda c, e: _pages().render_home_page(c, e, {"Host": "test:8734"})),
    ("/models", lambda c, e: _pages().render_models_page(c, e, {})),
    # /providers became its own page on 2026-11-25 (CUR-358) and was NOT added
    # here, so it was the one page whose scripts nothing checked. A broken
    # `editProvider` (missing `;` before an appended call) shipped through a
    # green suite on 2026-12-01 and made the whole page inert — every button in
    # the block dead while /health answered 200. Any new page belongs here.
    ("/providers", lambda c, e: _pages().render_providers_page(c, e, {})),
    ("/profiles", lambda c, e: _pages().render_profiles_page(c, e, {})),
    ("/activity", lambda c, e: _pages().render_activity_page(c, e, {}, {"Host": "test:8734"})),
    ("/traffic?tab=requests",
     lambda c, e: _pages().render_traffic_page(c, e, {"tab": "requests"}, {"Host": "test:8734"})),
    ("/traffic?tab=decisions",
     lambda c, e: _pages().render_traffic_page(c, e, {"tab": "decisions"}, {"Host": "test:8734"})),
    ("/usage", lambda c, e: _pages().render_usage_page(c, e, {})),
    ("/settings", lambda c, e: _pages().render_settings_page(c, e, {})),
    ("/routing-definitions?tab=matrix",
     lambda c, e: _pages().render_routing_definitions_page(c, e, {"tab": "matrix"})),
    ("/routing-definitions?tab=boards",
     lambda c, e: _pages().render_routing_definitions_page(c, e, {"tab": "boards"})),
    ("/routing-definitions?tab=unmapped",
     lambda c, e: _pages().render_routing_definitions_page(c, e, {"tab": "unmapped"})),
    ("/routing-definitions?tab=log",
     lambda c, e: _pages().render_routing_definitions_page(c, e, {"tab": "log"})),
]


def _script_blocks(html):
    """Every unit of JavaScript the page executes.

    Inline blocks plus the contents of each same-origin ``/static/js`` asset the
    page links (CUR-381 moved the big per-page scripts into those files — 82 KB
    of inline ``<script>`` could be neither cached nor revalidated). The
    vendored third-party bundles are skipped: they are minified upstream
    releases, not code we can fix here, and node-checking a 200 KB minified file
    on every run buys nothing.
    """
    blocks = re.findall(r"<script(?:[^>]*)>(.*?)</script>", html, re.S)
    for src in re.findall(r'<script[^>]*\bsrc="(/static/js/[^"?]+)', html):
        try:
            blocks.append(static_js(src))
        except FileNotFoundError:
            pytest.fail("page references a missing script: %s" % src)
    return blocks


@pytest.mark.parametrize("label,render", PAGES, ids=[p[0] for p in PAGES])
def test_every_script_block_on_every_page_parses(cfg, engine, label, render, tmp_path):
    html = render(cfg, engine)
    blocks = _script_blocks(html)
    assert blocks, "%s rendered no script at all" % label
    broken = []
    for i, b in enumerate(blocks):
        if not b.strip():
            continue
        f = tmp_path / ("block%d.js" % i)
        f.write_text(b)
        r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
        if r.returncode:
            first = (r.stderr.strip().split("\n") or [""])[0]
            broken.append("block %d: %s" % (i, first))
    assert not broken, (
        "%s serves %d script block(s) a browser cannot parse — the whole block is dead, "
        "not just the broken line: %s" % (label, len(broken), "; ".join(broken))
    )


def test_discover_is_not_blocked_by_a_blank_api_base_for_a_subscription():
    """The client guard must not pre-empt the server's plugin path.

    "Discover models" refused to send anything without an api_base, so the
    server-side subscription branch (which needs no URL at all) was unreachable
    from the UI — the operator's own words: "nothing in provider config can be
    done without api base".
    """
    c = MagicMock()
    c.providers = {"gemini-sub": {"type": "gemini", "api_base": "",
                                  "models": ["gemini-4-neon"]}}
    c.profiles = {}
    c.server = {"port": 8734}
    html = page_js(_pages().render_providers_page(c, None, {}))
    assert "if(!base&&!_provIsSubscription())" in html, (
        "the api_base guard is unconditional again — a gemini subscription "
        "cannot discover its models from the form"
    )
    # and the escape hatch has to exist for it to be reachable
    assert "function _provIsSubscription()" in html
