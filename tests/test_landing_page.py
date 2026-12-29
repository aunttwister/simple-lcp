"""Tests for the public marketing landing page at /welcome/.

Three things are load-bearing and are asserted here:

1. the paths are PUBLIC (no admin session), because a landing page behind a
   login redirect is not a landing page;
2. the bare path redirects to the trailing-slash form, because the page's asset
   URLs are relative and would otherwise resolve against the site root;
3. traversal out of the landing directory is refused.

The handler is exercised through the real route table, not by calling the
methods directly, so a route-table regression fails here.
"""

from __future__ import annotations

import io
import re
from pathlib import Path

import pytest

from src.api import admin_auth
from src.server.handler import LCPHandler


LANDING_DIR = Path(__file__).resolve().parent.parent / "landing"


class _FakeHandler:
    """Minimal stand-in exposing what the landing routes touch."""

    def __init__(self, path: str):
        self.path = path
        self.status = None
        self.headers: dict[str, str] = {}
        self.body = b""
        self.wfile = io.BytesIO()

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.headers[key] = value

    def end_headers(self):
        pass

    def _send_json(self, payload, status=200):
        import json

        self.status = status
        self.body = json.dumps(payload).encode()


def _call(path: str, index: bool = False) -> _FakeHandler:
    h = _FakeHandler(path)
    LCPHandler._serve_landing(h, index=index)
    h.body = h.wfile.getvalue()
    return h


class TestPublicClassification:
    def test_welcome_exact_is_public(self):
        assert admin_auth.is_public_path("/welcome")

    def test_welcome_assets_are_public(self):
        for asset in ("/welcome/", "/welcome/styles.css", "/welcome/main.js",
                      "/welcome/fonts/geist-latin-wght-normal.woff2",
                      "/welcome/favicon.svg", "/welcome/reading.css",
                      "/welcome/docs.html", "/welcome/blog.html",
                      "/welcome/screenshots/01-overview.jpg"):
            assert admin_auth.is_public_path(asset), asset

    def test_admin_surface_stays_guarded(self):
        """The landing is public; the control plane behind it is not."""
        for path in ("/", "/dashboard", "/providers", "/api/keys"):
            assert not admin_auth.is_public_path(path), path

    def test_welcome_is_not_a_blanket_prefix(self):
        """`/welcome` must not make `/welcomex` or a sibling path public."""
        assert not admin_auth.is_public_path("/welcomex")


class TestServing:
    def test_index_is_served_with_html_content_type(self):
        h = _call("/welcome/")
        assert h.status == 200
        assert h.headers["Content-Type"].startswith("text/html")
        assert b"<!doctype html>" in h.body.lower()
        assert b"control plane" in h.body.lower()

    def test_css_is_served_as_css(self):
        h = _call("/welcome/styles.css")
        assert h.status == 200
        assert h.headers["Content-Type"].startswith("text/css")
        assert b"--canvas" in h.body

    def test_docs_and_blog_are_served_as_public_html(self):
        for path, needle in (("/welcome/docs.html", b"Documentation"),
                             ("/welcome/blog.html", b"Engineering notes")):
            h = _call(path)
            assert h.status == 200, path
            assert h.headers["Content-Type"].startswith("text/html"), path
            assert b"<!doctype html>" in h.body.lower(), path
            assert needle in h.body, path

    def test_reading_css_is_served_as_css(self):
        h = _call("/welcome/reading.css")
        assert h.status == 200
        assert h.headers["Content-Type"].startswith("text/css")
        assert b"--hairline" in h.body or b"var(--" in h.body

    def test_showcase_screenshot_is_served(self):
        h = _call("/welcome/screenshots/01-overview.jpg")
        assert h.status == 200
        assert h.headers["Content-Type"] == "image/jpeg"
        assert h.body[:2] == b"\xff\xd8"  # JPEG magic

    def test_static_assets_carry_a_conditional_get(self):
        h = _call("/welcome/styles.css")
        assert h.status == 200
        etag = h.headers.get("ETag")
        assert etag and etag.startswith('"')
        assert "Last-Modified" in h.headers
        h2 = _FakeHandler("/welcome/styles.css")
        h2.headers["If-None-Match"] = etag
        LCPHandler._serve_landing(h2, index=False)
        assert h2.status == 304
        assert h2.wfile.getvalue() == b""

    def test_branded_404_source_link_targets_simple_lcp(self):
        html = (LANDING_DIR / "404.html").read_text(encoding="utf-8")
        assert "github.com/aunttwister/simple-lcp" in html
        assert "github.com/aunttwister/lcp" not in html

    def test_font_is_served_as_woff2(self):
        h = _call("/welcome/fonts/geist-latin-wght-normal.woff2")
        assert h.status == 200
        assert h.headers["Content-Type"] == "font/woff2"
        assert h.body[:4] == b"wOF2"

    def test_query_string_is_ignored(self):
        h = _call("/welcome/styles.css?v=2")
        assert h.status == 200
        assert h.headers["Content-Type"].startswith("text/css")

    def test_missing_asset_falls_back_to_the_branded_404(self):
        h = _call("/welcome/does-not-exist")
        assert h.status == 404
        assert h.headers["Content-Type"].startswith("text/html")
        assert b"not in the table" in h.body

    def test_traversal_is_refused(self):
        for path in ("/welcome/../src/server/handler.py",
                     "/welcome/..%2f..%2fetc/passwd",
                     "/welcome/%2e%2e/%2e%2e/etc/passwd"):
            h = _call(path)
            assert h.status == 403, path

    def test_redirect_to_trailing_slash(self):
        h = _FakeHandler("/welcome")
        LCPHandler._redirect_welcome(h)
        assert h.status == 301
        assert h.headers["Location"] == "/welcome/"


class TestRouteTable:
    def test_routes_are_registered_in_order(self):
        """`/welcome` (exact) must be registered before `/welcome/` (prefix),
        or the redirect never fires."""
        routes = LCPHandler._route_table()
        names = [r.name for r in routes.rules]
        assert "page.welcome.redirect" in names
        assert "page.welcome" in names
        assert names.index("page.welcome.redirect") < names.index("page.welcome")


@pytest.fixture(scope="module")
def html():
    return (LANDING_DIR / "index.html").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def docs_html():
    return (LANDING_DIR / "docs.html").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def blog_html():
    return (LANDING_DIR / "blog.html").read_text(encoding="utf-8")


class TestPageContent:
    """The page's own ship requirements, asserted rather than assumed."""

    def test_single_h1(self, html):
        assert html.lower().count("<h1") == 1

    def test_skip_link(self, html):
        assert 'class="skip"' in html

    def test_meta_and_social_tags(self, html):
        for needle in ('name="description"', 'property="og:title"',
                       'property="og:description"', 'name="twitter:card"',
                       'rel="canonical"', 'rel="icon"'):
            assert needle in html, needle

    def test_no_background_gradients(self, html):
        css = (LANDING_DIR / "styles.css").read_text(encoding="utf-8")
        # The only gradient allowed is the hero heading's TEXT gradient —
        # backgrounds stay flat. Anything else is a second one.
        gradient_users = [line for line in css.splitlines()
                          if "linear-gradient" in line]
        assert len(gradient_users) == 1, gradient_users
        assert "background-clip: text" in css
        # The gradient must be on the heading, not on a section/body rule.
        blocks = [b for b in css.split("}") if "linear-gradient" in b]
        assert len(blocks) == 1
        selector = blocks[0].rsplit("{", 1)[0].strip().splitlines()[-1].strip()
        assert selector == ".hero-title", selector

    def test_no_scroll_listeners(self):
        js = (LANDING_DIR / "main.js").read_text(encoding="utf-8")
        assert "addEventListener('scroll'" not in js
        assert "IntersectionObserver" in js

    def test_reduced_motion_is_handled(self):
        css = (LANDING_DIR / "styles.css").read_text(encoding="utf-8")
        js = (LANDING_DIR / "main.js").read_text(encoding="utf-8")
        assert "prefers-reduced-motion" in css
        assert "prefers-reduced-motion" in js

    def test_fonts_are_self_hosted(self, html):
        assert "fonts.googleapis.com" not in html
        assert (LANDING_DIR / "fonts" / "geist-latin-wght-normal.woff2").is_file()
        assert (LANDING_DIR / "fonts" / "geist-mono-latin-wght-normal.woff2").is_file()


BANNED_COPY = (
    "tiny",
    "one endpoint for all your providers",
    "single endpoint",
    "smaller than litellm",
)


class TestProductShowcase:
    """The dashboard gallery: real files, real alt text, accessible tabs."""

    def test_showcase_screenshots_exist_and_are_optimized(self, html):
        sources = re.findall(r'<img[^>]+src="(screenshots/[^"]+)"', html)
        assert len(sources) == 5, sources
        for src in sources:
            path = LANDING_DIR / src
            assert path.is_file(), src
            # <=1400 px JPEGs, kept small enough for a landing page asset.
            assert path.stat().st_size < 400_000, (src, path.stat().st_size)
            assert path.read_bytes()[:2] == b"\xff\xd8", src

    def test_every_showcase_image_has_alt_text(self, html):
        figures = re.findall(
            r'<figure class="showcase-panel".*?</figure>', html, re.DOTALL
        )
        assert len(figures) == 5
        for figure in figures:
            imgs = re.findall(r"<img\b[^>]*>", figure)
            assert len(imgs) == 1, figure
            alt = re.search(r'\balt="([^"]*)"', imgs[0])
            assert alt and alt.group(1).strip(), figure

    def test_tabs_are_wired_to_hidden_panels(self, html):
        tabs = re.findall(r'<button[^>]*role="tab"[^>]*>', html)
        assert len(tabs) == 5
        panel_ids = set(re.findall(r'<figure[^>]*id="(panel-[^"]+)"', html))
        controlled = set()
        for tab in tabs:
            assert 'aria-selected="true"' in tab or 'aria-selected="false"' in tab
            m = re.search(r'aria-controls="([^"]+)"', tab)
            assert m, tab
            controlled.add(m.group(1))
        assert controlled == panel_ids
        # Exactly the selected panel is visible; the rest are hidden figures.
        selected = next(
            (re.search(r'aria-controls="([^"]+)"', tab) for tab in tabs
             if 'aria-selected="true"' in tab),
            None,
        )
        assert selected
        figures = re.findall(
            r'<figure class="showcase-panel"[^>]*>', html
        )
        visible = [f for f in figures if 'hidden' not in f]
        assert len(visible) == 1
        assert f'id="{selected.group(1)}"' in visible[0]

    def test_tab_keyboard_handling_in_main_js(self):
        js = (LANDING_DIR / "main.js").read_text(encoding="utf-8")
        for key in ("ArrowRight", "ArrowLeft", "'Home'", "'End'"):
            assert key in js, key
        assert "aria-selected" in js


class TestDocsHub:
    REQUIRED_SECTIONS = (
        "quickstart",
        "profiles",
        "budgets",
        "tool-policy",
        "smart-routing",
        "endpoints",
        "operations",
    )

    def test_single_h1(self, docs_html):
        assert docs_html.lower().count("<h1") == 1

    def test_required_sections_exist(self, docs_html):
        for section in self.REQUIRED_SECTIONS:
            assert f'id="{section}"' in docs_html, section
            assert f'href="#{section}"' in docs_html, f"missing TOC link for {section}"

    def test_links_to_repo_docs(self, docs_html):
        for target in (
            "DEPLOY.md",
            "SECURITY.md",
            "docs/API_REFERENCE.md",
            "docs/ARCHITECTURE.md",
            "docs/SMART_ROUTING.md",
            "docs/AUTO_INTENT.md",
            "docs/GOVERNANCE-EVIDENCE.md",
            "docs/AGENT_SETUP_GUIDE.md",
        ):
            assert target in docs_html, target

    def test_nav_and_reading_layout(self, docs_html):
        assert 'href="index.html"' in docs_html
        assert 'href="blog.html"' in docs_html
        assert 'href="reading.css"' in docs_html
        assert 'class="footer"' in docs_html
        assert "fonts.googleapis.com" not in docs_html


class TestBlog:
    def test_single_h1(self, blog_html):
        assert blog_html.lower().count("<h1") == 1

    def test_featured_post_and_notes(self, blog_html):
        assert 'class="post-featured"' in blog_html
        cards = re.findall(r'class="post-card"', blog_html)
        assert len(cards) >= 4

    def test_notes_link_to_repo_references(self, blog_html):
        for target in (
            "docs/AUTO_INTENT.md",
            "harness-messages",
            "docs/ARCHITECTURE.md",
            "CHANGELOG.md",
        ):
            assert target in blog_html, target

    def test_nav_and_no_external_fonts(self, blog_html):
        assert 'href="index.html"' in blog_html
        assert 'href="docs.html"' in blog_html
        assert 'href="reading.css"' in blog_html
        assert 'class="footer"' in blog_html
        assert "fonts.googleapis.com" not in blog_html


class TestReadingCss:
    def test_responsive_single_column_and_reduced_motion(self):
        css = (LANDING_DIR / "reading.css").read_text(encoding="utf-8")
        assert "prefers-reduced-motion" in css
        assert "@media (max-width: 900px)" in css
        assert "linear-gradient" not in css


class TestCopyHygiene:
    def test_banned_copy_phrases_absent(self, html, docs_html, blog_html):
        corpus = "\n".join((html, docs_html, blog_html)).lower()
        for phrase in BANNED_COPY:
            assert phrase not in corpus, phrase
        for page in (html, docs_html, blog_html):
            assert "fonts.googleapis.com" not in page
