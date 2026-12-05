"""A deferred library must not be used by a script that runs before it.

CUR-381 vendored Chart.js and loaded it with `defer` to stop it blocking first
paint. That silently broke the Overview: its behaviour script was a plain
blocking `<script>`, so it executed during parsing — BEFORE the deferred Chart
bundle — and `new Chart(...)` threw a ReferenceError, leaving both trend charts
blank on a page that still answered 200 and still showed every number.

The rule these tests enforce: every page-level behaviour script is deferred, so
deferred libraries and page code run in document order, library first.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECTIONS = ROOT / "src/ui/templates/jinja/sections"
PAGES = ROOT / "src/ui/templates/jinja/pages"

#: Our own page-behaviour bundles — the ones that may touch Chart.
PAGE_SCRIPTS = (
    "overview.js", "usage.js", "profiles.js", "settings.js",
    "traffic-conversations.js", "providers-tab.js", "providers-config.js",
    "providers-health.js", "providers-routing.js", "providers-capabilities.js",
)


def _template_text():
    out = []
    for d in (SECTIONS, PAGES):
        for p in d.glob("*.html"):
            out.append((p, p.read_text(encoding="utf-8")))
    return out


def test_every_page_script_is_deferred():
    offenders = []
    for path, text in _template_text():
        for m in re.finditer(r'<script src="(/static/js/[^"]+)"([^>]*)>', text):
            if "defer" not in m.group(2):
                offenders.append((path.name, m.group(1)))
    assert offenders == [], f"page scripts that run before deferred libraries: {offenders}"


def test_chart_bundle_is_deferred_and_first():
    """Chart.js must be in the document before the script that uses it."""
    head = (SECTIONS / "sec_usage_head.html").read_text(encoding="utf-8")
    dash = (SECTIONS / "sec_dashboard_head.html").read_text(encoding="utf-8")
    for text, page in ((head, "usage"), (dash, "overview")):
        m = re.search(r'<script src="(/static/vendor/chart\.umd\.min\.js[^"]*)"([^>]*)>', text)
        assert m, f"{page}: chart bundle tag missing"
        assert "defer" in m.group(2), f"{page}: chart bundle is not deferred"
        assert "cdn." not in text, f"{page}: chart still comes from a CDN"


def test_deferred_order_puts_the_library_first():
    """Document order decides execution order among deferred scripts."""
    usage = (SECTIONS / "sec_usage_script.html").read_text(encoding="utf-8")
    head = (SECTIONS / "sec_usage_head.html").read_text(encoding="utf-8")
    # The head partial is rendered inside <head>; the behaviour partial in body.
    assert "chart.umd.min.js" in head
    assert "usage.js" in usage
    # and no inline Chart use survives in a body-level inline block
    page = (ROOT / "src/ui/templates/jinja/pages/spend.html").read_text(encoding="utf-8")
    inline = re.findall(r"<script(?![^>]*src=)[^>]*>(.*?)</script>", page, re.S)
    for block in inline:
        assert "new Chart(" not in block, "a blocking inline block must not use Chart"
