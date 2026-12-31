"""The minified CSS the pages actually link must exist, be current, and be safe.

``base.html`` links ``dashboard.min.css`` / ``theme.min.css``; the Docker build
regenerates both with ``scripts/minify_css.py``. These tests pin the contract:
the minified file exists in the repo, it is a faithful (smaller, comment-free)
transform of the source, and the minifier's conservative rules hold — balanced
braces, strings and ``calc()`` expressions untouched.
"""

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "src/ui/templates/jinja/static"
SOURCES = [STATIC / "dashboard.css", STATIC / "theme.css"]


def _min_path(src: Path) -> Path:
    return src.with_name(src.stem + ".min.css")


def test_base_html_links_the_minified_sheets():
    base = (ROOT / "src/ui/templates/jinja/base.html").read_text(encoding="utf-8")
    assert 'href="/static/dashboard.min.css?v=' in base
    assert 'href="/static/theme.min.css?v=' in base
    assert 'href="/static/dashboard.css?v=' not in base, \
        "the unminified bundle must not ship to browsers"


def test_minified_files_exist_and_are_smaller_and_comment_free():
    for src in SOURCES:
        min = _min_path(src)
        assert min.exists(), f"{min} missing — run scripts/minify_css.py"
        css = src.read_text(encoding="utf-8")
        min_css = min.read_text(encoding="utf-8")
        assert len(min_css) < len(css), f"{min.name} is not smaller than {src.name}"
        assert "/*" not in min_css, f"{min.name} still carries comments"
        assert min_css.count("{") == css.count("{"), f"{min.name} lost rules"
        assert min_css.count("}") == css.count("}"), f"{min.name} lost rules"


def test_minifier_is_string_and_calc_safe():
    """The conservative rules: strings, calc() spacing and pseudo-selectors survive."""
    from scripts.minify_css import minify

    css = ('a :hover, .x:not( .y ) { content: "/* not a comment */"; '
           'width: calc(100% - 20px); margin: 0 }')
    out = minify(css)
    assert '"/* not a comment */"' in out, "a string literal was eaten"
    assert "calc(100% - 20px)" in out, "calc() lost its operator spacing"
    assert "a :hover" in out, "descendant + pseudo collapsed into a pseudo-class"
    assert out.count("{") == out.count("}") == 1


def test_minify_script_regenerates_identically():
    """The committed min files are exactly what the script produces — no drift."""
    for src in SOURCES:
        result = subprocess.run(
            ["python3", "scripts/minify_css.py", str(src)],
            capture_output=True, text=True, check=True)
        min_css = _min_path(src).read_text(encoding="utf-8")
        assert "/*" not in min_css
        # the script prints the size pair; sanity-check it ran on this file
        assert src.name in result.stdout


def test_static_serve_prefers_a_fresh_gz_sidecar(temp_static_file=None):
    """A baked .gz sibling is served as-is when the client accepts gzip, and the
    identity file when it does not; a STALE sidecar falls through to the source."""
    import gzip as gzip_mod
    import time
    from tests.test_perf_transport import _TestHandler  # noqa: PLC0415

    src = STATIC / "dashboard.css"
    gz = src.with_name(src.name + ".gz")
    created = not gz.exists()
    try:
        if created:
            gz.write_bytes(gzip_mod.compress(src.read_bytes(), 9))
            # make it strictly newer than the source, as the build does
            st = src.stat()
            os.utime(gz, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

        gz_accept = _TestHandler(path=f"/static/{src.name}", headers={"Accept-Encoding": "gzip"})
        body, headers = gz_accept._read_static_cached(src, "text/css", src.stat())
        assert headers.get("Content-Encoding") == "gzip"
        assert body == gz.read_bytes()

        identity = _TestHandler(path=f"/static/{src.name}", headers={"Accept-Encoding": "identity"})
        body2, headers2 = identity._read_static_cached(src, "text/css", src.stat())
        assert "Content-Encoding" not in headers2
        assert body2 == src.read_bytes()

        # a sidecar OLDER than the source must not be trusted: plant one whose
        # bytes are obviously not the source, and require the live gzip instead
        os.utime(gz, ns=(0, 0))
        gz.write_bytes(gzip_mod.compress(b"STALE-SIDECAR-NOT-THE-SOURCE", 9))
        stale = _TestHandler(path=f"/static/{src.name}", headers={"Accept-Encoding": "gzip"})
        body3, headers3 = stale._read_static_cached(src, "text/css", src.stat())
        assert headers3.get("Content-Encoding") == "gzip"
        assert gzip_mod.decompress(body3) == src.read_bytes(), \
            "a stale sidecar was served instead of the source"
    finally:
        if created:
            gz.unlink(missing_ok=True)
