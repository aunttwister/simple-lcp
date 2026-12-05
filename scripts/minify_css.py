#!/usr/bin/env python3
"""Generate ``<name>.min.css`` next to every CSS file passed on the command line.

Conservative by design: this runs at image build and a subtly wrong transform
would silently restyle the whole admin UI. What it does:

* strips ``/* ... */`` comments — outside string literals only, so a
  ``content: "/*"``, an SVG data URI or a ``url("a?b=c/*d")`` survives;
* collapses every whitespace run to a single space;
* removes the spaces hugging ``;``, ``,``, ``{`` and ``}``.

What it deliberately does NOT do: touch spaces around ``:`` (``a :hover`` and
``a:hover`` mean different things), around ``+ - * /`` (``calc(100% - 20px)``
needs its spaces), or glue tokens before ``(`` beyond what those two rules
already do. Measured on dashboard.css: 191,514 → 127,255 bytes (34%); the
comment block alone was 51 KB shipping to every first visit.
"""
from __future__ import annotations

import sys
from pathlib import Path


def _strip_comments(css: str) -> str:
    out: list[str] = []
    i = 0
    n = len(css)
    quote: str | None = None
    while i < n:
        ch = css[i]
        if quote is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n:          # escaped char inside a string
                out.append(css[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("\"", "'"):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and css[i + 1] == "*":
            end = css.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def minify(css: str) -> str:
    min = _strip_comments(css)
    min = " ".join(min.split())                  # every run → one space
    for sep in (";", ",", "{", "}"):
        min = min.replace(f" {sep}", sep).replace(f"{sep} ", sep)
    return min.strip()


def main(argv: list[str]) -> int:
    changed = 0
    for arg in argv:
        src = Path(arg)
        css = src.read_text(encoding="utf-8")
        min = minify(css)
        dst = src.with_name(src.stem + ".min.css")
        old = dst.read_text(encoding="utf-8") if dst.exists() else None
        dst.write_text(min, encoding="utf-8")
        if old != min:
            changed += 1
        print(f"{src.name}: {len(css)} -> {len(min)} bytes -> {dst.name}")
    return 0 if argv else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
