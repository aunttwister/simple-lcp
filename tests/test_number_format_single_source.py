"""One number formatter for the whole admin UI, and it must have a billions tier.

The Usage page rendered ``2917.9M tokens`` where Overview rendered ``2.9B`` for the same
quantity, because each bundle carried its own copy of the formatter and Usage's copy had no
``>= 1e9`` branch. These tests pin the two halves of the fix:

* structural — ``LCPUI.tokens`` exists in ``ui.js`` (the only place a count may be
  formatted) and no page bundle defines its own million-only formatter;
* behavioural — the real ``ui.js`` is loaded in a node ``vm`` sandbox and the tier
  boundaries are asserted, so a refactor that drops the B tier fails here instead of on
  a screenshot the operator has to send.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
STATIC_JS = ROOT / "src/ui/templates/jinja/static/js"
UI_JS = STATIC_JS / "ui.js"

# A local formatter that scales to millions but not to billions: the exact shape of
# the defect. Matching the literal keeps the rule independent of variable names.
MILLION_ONLY = re.compile(r"toFixed\(\s*\d\s*\)\s*\+\s*['\"]M['\"]")


def _page_bundles():
    return sorted(p for p in STATIC_JS.glob("*.js") if p.name != "ui.js")


def test_ui_js_is_the_only_place_a_count_is_formatted():
    offenders = [p.name for p in _page_bundles()
                 if MILLION_ONLY.search(p.read_text(encoding="utf-8"))]
    assert not offenders, (
        "these bundles format a count themselves instead of using LCPUI.tokens: "
        f"{offenders} — a local copy is how Usage lost its billions tier")


def test_ui_js_exposes_tokens_with_a_billions_tier():
    src = UI_JS.read_text(encoding="utf-8")
    assert "function tokens(" in src
    assert re.search(r"1e9|1_000_000_000|1000000000", src), "no billions tier in ui.js"
    assert re.search(r"tokens:\s*tokens", src), "tokens is not exported on LCPUI"


def test_ui_js_loads_before_every_page_bundle():
    """Delegation only works if the source is already on the page."""
    base = (ROOT / "src/ui/templates/jinja/base.html").read_text(encoding="utf-8")
    assert 'src="/static/js/ui.js' in base
    assert base.index('src="/static/js/ui.js') < base.index('src="/static/js/sidebar.js')


def _run_in_node(script: str):
    node = shutil.which("node") or shutil.which("nodejs")
    if not node:
        return None
    out = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, f"node failed: {out.stderr[:400]}"
    return json.loads(out.stdout)


def test_tokens_formatting_is_correct_at_the_tier_boundaries():
    """Executes the real ui.js — not a copy of its rules."""
    script = """
const fs = require('fs'), vm = require('vm');
const sandbox = {window: {}, document: {addEventListener() {}, getElementById() {return null},
  createElement() {return {setAttribute(){}, appendChild(){}, style:{}}}, body: {appendChild(){},
  contains(){return true}}}, navigator: {}, setTimeout};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(%s, 'utf8'), sandbox);
const t = sandbox.window.LCPUI.tokens;
console.log(JSON.stringify({
  billions: t(2917900000),
  just_under_b: t(999999999),
  exact_b: t(1000000000),
  millions: t(2917900),
  thousands: t(50000),
  small_exact: t(1500),
  zero: t(0),
  nullish: t(null),
  nan: t('abc')
}));
""" % json.dumps(str(UI_JS))
    got = _run_in_node(script)
    if got is None:
        pytest.skip("node is required to execute the UI formatter")
    assert got["billions"] == "2.9B", got
    assert got["exact_b"] == "1.0B", got
    # Just under a billion keeps the M tier and must NOT be rounded up to "1.0B".
    assert got["just_under_b"] == "1000.0M", got
    assert got["millions"] == "2.9M", got
    assert got["thousands"] == "50.0K", got
    assert got["small_exact"] == "1,500", got
    assert got["zero"] == "0", got
    assert got["nullish"] == "\u2014", got
    assert got["nan"] == "\u2014", got


def test_python_and_js_agree_on_the_tiers():
    """The server renders some cards; the client renders others. Same value, same string."""
    py = (ROOT / "src/ui/dashboard.py").read_text(encoding="utf-8")
    assert re.search(r"1_000_000_000", py), "dashboard.py lost its billions tier"
    for value in (2917900000, 50000, 1500):
        got = _run_in_node("""
const fs=require('fs'),vm=require('vm');
const sandbox={window:{},document:{addEventListener(){},getElementById(){return null},
 createElement(){return {setAttribute(){},appendChild(){},style:{}}},body:{appendChild(){},contains(){return true}}},
 navigator:{},setTimeout};
vm.createContext(sandbox); vm.runInContext(fs.readFileSync(%s,'utf8'),sandbox);
console.log(JSON.stringify(sandbox.window.LCPUI.tokens(%d)));
""" % (json.dumps(str(UI_JS)), value))
        if got is None:
            pytest.skip("node is required to execute the UI formatter")
        # mirror of dashboard.py::_fmt_num for the same value
        if value >= 1_000_000_000:
            want = f"{value/1_000_000_000:.1f}B"
        elif value >= 1_000_000:
            want = f"{value/1_000_000:.1f}M"
        elif value >= 10_000:
            want = f"{value/1_000:.1f}K"
        else:
            want = f"{int(value):,}"
        assert got == want, f"{value}: JS said {got!r}, server rules say {want!r}"
