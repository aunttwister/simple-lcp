"""Expand a rendered page into every byte of JavaScript it will execute.

Several tests assert on script *source text* — "the builder is called
buildPage", "this handler is debounced", "the form never sends a URL". Since
CUR-381 the big per-page scripts are static assets (`/static/js/usage.js`,
`/static/js/providers-*.js`) referenced from the rendered HTML rather than
inlined into it, so asserting against the HTML alone would now pass vacuously
for anything that moved.

``page_js(html)`` returns the HTML plus the contents of every same-origin
script the page references, in document order: the same text the browser
executes, in the same order. Tests that need to know an asset is *not* inlined
any more should assert on the raw HTML, and use this helper only for behaviour.
"""
import os
import re

_TEMPLATE_DIR = os.path.join(os.path.dirname(__file__), "..", "src", "ui",
                            "templates", "jinja")
_STATIC_DIR = os.path.join(_TEMPLATE_DIR, "static")

_SRC_RE = re.compile(r'<script[^>]*\bsrc="(/static/[^"?]+)[^"]*"[^>]*>')


def static_js(rel_path: str) -> str:
    """Read a ``/static/...`` asset from the template tree."""
    rel = rel_path[len("/static/"):] if rel_path.startswith("/static/") else rel_path
    with open(os.path.join(_STATIC_DIR, rel), encoding="utf-8") as fh:
        return fh.read()


def page_js(html: str) -> str:
    """HTML followed by each referenced local script's source, in order."""
    parts = [html]
    for m in _SRC_RE.finditer(html):
        src = m.group(1)
        try:
            parts.append(static_js(src))
        except FileNotFoundError:
            # Fonts and vendored third-party bundles are not our code; a test
            # looking for our own functions never needs them.
            continue
    return "\n".join(parts)


def section_js(section: str) -> str:
    """A partial's source plus whatever it loads, for tests that grep a partial.

    ``section`` is the bare name, e.g. ``providers_script`` for
    ``sections/sec_providers_script.html``. When the partial has been reduced to
    script tags (as CUR-381 did for the usage and providers sections), the
    referenced assets are expanded in place so a source assertion keeps testing
    the code rather than an empty template.
    """
    src = os.path.join(_TEMPLATE_DIR, "sections", f"sec_{section}.html")
    return page_js(open(src, encoding="utf-8").read())
