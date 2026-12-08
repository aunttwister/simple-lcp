"""CUR-409: no module may log through stdlib `logging`.

THE DEFECT
----------
`main.py` calls `setup_logging()`, which configures structlog with
`PrintLoggerFactory` and never calls `logging.basicConfig`. The process therefore
has **no stdlib log handler at all**. Any module that does

    logger = logging.getLogger(__name__)
    ...
    logger.warning("something_broke", exc_info=True)

writes into a logger with no handler: the line is discarded silently. Worse, the
structlog-style keyword fields those modules pass (`prober=..., probed=...`) are
not valid stdlib `Logger` kwargs when the record is enabled, so the same call can
raise `TypeError` instead of logging.

Measured on prod 2026-12-07: ~139 prompt trims produced **zero** log lines,
because the sink emitting them was stdlib. `8fbdc4c` fixed `wire_agy_acp` only.

THE RULE LOCKED HERE
--------------------
`src/api/logging_config.py` is the only module allowed to call
`logging.getLogger`. Everywhere else uses `get_logger("lcp.<module>")`.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"

#: The one module allowed to touch stdlib logging (it configures structlog and
#: silences noisy library loggers).
ALLOWED = {"api/logging_config.py"}


def _python_files() -> list[Path]:
    return sorted(p for p in SRC.rglob("*.py") if "__pycache__" not in p.parts)


def _stdlib_logger_calls(path: Path) -> list[int]:
    """Line numbers of `logging.getLogger(...)` calls in this file."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except SyntaxError:  # pragma: no cover — a broken file is someone else's test
        return []

    hits: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        # match: logging.getLogger(...)
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "getLogger"
            and isinstance(func.value, ast.Name)
            and func.value.id == "logging"
        ):
            hits.append(node.lineno)
    return hits


def test_no_module_uses_stdlib_logging_getlogger():
    """A stdlib logger in this process is a black hole: no handler, no output."""
    offenders: list[str] = []
    for path in _python_files():
        rel = path.relative_to(SRC).as_posix()
        if rel in ALLOWED:
            continue
        lines = _stdlib_logger_calls(path)
        if lines:
            offenders.append(f"src/{rel}:{lines}")

    assert not offenders, (
        "stdlib logging.getLogger() found outside src/api/logging_config.py — "
        "these loggers emit nothing under structlog's PrintLoggerFactory "
        "(CUR-409). Use `from .logging_config import get_logger` and "
        "`get_logger(\"lcp.<module>\")` instead:\n  " + "\n  ".join(offenders)
    )


def _logger_name(logger) -> str | None:
    """The name a structlog lazy proxy was bound to, or None.

    structlog returns a `BoundLoggerLazyProxy` that keeps its name in
    `_logger_factory_args` (`('lcp.plugin_toggles',)`) until first use. A stdlib
    Logger has neither attribute, which is what makes this a structural check.
    """
    args = getattr(logger, "_logger_factory_args", None)
    if args:
        return args[0]
    name = getattr(logger, "name", None)   # a stdlib Logger's attribute
    return name if isinstance(name, str) else None


@pytest.mark.parametrize(
    "module, logger_name",
    [
        ("src.api.health_prober", "lcp.health_prober"),
        ("src.api.plugin_toggles", "lcp.plugin_toggles"),
    ],
)
def test_converted_modules_use_a_structlog_logger(module: str, logger_name: str):
    """The module-level logger must be the structlog bound logger, not stdlib.

    A structlog BoundLogger exposes `.bind`; a stdlib Logger does not. That is
    the cheap structural difference, and it is what makes the conversion real
    rather than a renamed import.
    """
    import importlib

    mod = importlib.import_module(module)
    logger = getattr(mod, "logger", None)
    assert logger is not None, f"{module} has no module-level logger"
    assert hasattr(logger, "bind"), (
        f"{module}.logger is not a structlog BoundLogger; it emits nothing "
        f"under this process's logging configuration (CUR-409)")
    assert _logger_name(logger) == logger_name, (
        f"{module}.logger should be bound to {logger_name!r}, got "
        f"{_logger_name(logger)!r}")


def test_converted_modules_log_a_structlog_record(capsys):
    """End-to-end: a converted module's log call lands on stdout as JSON.

    This is the half a structural assertion cannot prove — that the logger is
    actually wired to the process's output.
    """
    import importlib

    from src.api.logging_config import setup_logging

    setup_logging("INFO")
    mod = importlib.import_module("src.api.plugin_toggles")
    mod.logger.info("cur409_canary", marker="structured")
    out = capsys.readouterr()
    text = out.out + out.err
    assert "cur409_canary" in text, (
        "a converted module's log line did not reach the process output; the "
        "sink is still dead (CUR-409)")
    assert "structured" in text, "structlog keyword field was dropped"
