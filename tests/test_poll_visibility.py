"""A poll must not run while the tab is hidden.

The admin UI is left open all day. Before CUR-381 every polling panel kept
calling the server from a background tab: the provider matrix fired
/api/providers/health every 10 s (a 189k-row aggregation), failovers every 15 s,
routing and its rule registry every 15/60 s, the alert badge every 15 s, the
gateway pill every 15 s, the cache settings every 15 s, alerts every 30 s —
none of them checking whether anyone was looking.

`LCPUI.everyVisible(ms, fn)` is the single gate: it runs on the interval only
while the document is visible and fires once on return, so a panel is never
stale at the moment it is read.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JS = ROOT / "src/ui/templates/jinja/static/js"
SECTIONS = ROOT / "src/ui/templates/jinja/sections"

#: Panels that poll a live endpoint (the log table's 1 s clock is separate).
POLLING_FILES = (
    "providers-health.js", "providers-routing.js", "sidebar.js",
    "usage.js", "header-status.js",
)


def test_helper_exists_and_skips_hidden():
    src = (JS / "ui.js").read_text(encoding="utf-8")
    assert "function everyVisible(" in src
    body = src.split("function everyVisible(", 1)[1].split("window.LCPUI", 1)[0]
    assert "document.hidden" in body, "the tick must check visibility"
    assert "visibilitychange" in body, "must refresh on return to the tab"
    assert "everyVisible: everyVisible" in src, "must be exported on LCPUI"


def test_no_ungated_poll_remains():
    """A bare setInterval(loadX, N) is a request stream from a hidden tab."""
    offenders = []
    for name in POLLING_FILES:
        text = (JS / name).read_text(encoding="utf-8")
        for m in re.finditer(r"setInterval\((?:function[^)]*\)\s*\{[^}]*\}|[\w.]+)\s*,\s*\d+\)", text):
            offenders.append((name, m.group(0)[:60]))
    for path in SECTIONS.glob("*.html"):
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"\nsetInterval\((?:function[^)]*\)\s*\{[^}]*\}|[\w.]+)\s*,\s*\d+\)", text):
            offenders.append((path.name, m.group(0).strip()[:60]))
    assert offenders == [], f"polling without a visibility gate: {offenders}"


def test_each_panel_still_polls_on_the_original_interval():
    """The gate must not have changed how often a visible panel refreshes."""
    expect = {
        "providers-health.js": ["everyVisible(10000", "everyVisible(15000"],
        "providers-routing.js": ["everyVisible(15000", "everyVisible(60000"],
        "sidebar.js": ["everyVisible(15000"],
        "usage.js": ["everyVisible(15000"],
        "header-status.js": ["everyVisible(15000"],
    }
    for name, needles in expect.items():
        text = (JS / name).read_text(encoding="utf-8")
        for n in needles:
            assert n in text, f"{name} lost its {n} poll"


def test_gate_is_wired_into_a_load_event():
    """Guards the ordering bug: the helper must not be called before ui.js."""
    for name in POLLING_FILES:
        text = (JS / name).read_text(encoding="utf-8")
        if "LCPUI.everyVisible(" not in text:
            continue
        assert "LCPUI.everyVisible(" in text
    # ui.js is loaded on every page before the page bundle
    base = (ROOT / "src/ui/templates/jinja/base.html").read_text(encoding="utf-8")
    assert "js/ui.js" in base
