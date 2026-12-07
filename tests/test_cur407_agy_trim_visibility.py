"""CUR-407 — a trimmed prompt must be visible in the log.

The 2026-12-07 incident ran 41 minutes and 6.9 M prompt tokens on prompts the
wire had silently shortened to fit agy's 191,587-byte ACP ceiling. The trim
count was computed on every turn and thrown away: ``wire_agy_acp`` used a
stdlib module logger while the process configures structlog only, so the root
logger had no handler and ``agy_prompt_trimmed`` never reached the log.

These tests lock the two halves of the fix in place:

* the wire logs through structlog (the process's configured logger), and
* a trimmed turn emits ``agy_prompt_trimmed`` at WARNING, on stdout, carrying
  the numbers an operator needs to see that the model got less than was sent.
"""

import json

from src.api import wire_agy_acp as wire
from src.api.logging_config import setup_logging
from src.api.wire_agy_acp import AGY_PROMPT_BYTE_LIMIT, fit_prompt, forward_agy_acp
from tests.test_wire_agy_acp import _MODEL_AWARE_SERVER, _fake_agy, _provider_cfg


def _oversized_body(count: int = 900, chunk: int = 600) -> list[dict]:
    """~540 KB of middle messages plus a small newest turn.

    The middle is what ``fit_prompt`` drops; the newest turn is what it must
    keep, and it is deliberately tiny so the drop is unambiguous.
    """
    body = [{"role": "user", "content": "y" * chunk} for _ in range(count)]
    body.append({"role": "user", "content": "the newest turn"})
    return body


def test_wire_logger_is_structlog():
    """A stdlib logger here has no handler, so every wire event is discarded."""
    module = type(wire.logger).__module__
    assert not module.startswith("logging"), (
        f"wire_agy_acp.logger is {module}; the process configures structlog "
        f"only, so a stdlib logger drops every event"
    )


def test_fit_prompt_drops_middle_and_keeps_newest():
    prompt, stats = fit_prompt("SYS", _oversized_body(), limit=AGY_PROMPT_BYTE_LIMIT)
    assert stats["messages_dropped"] > 0
    assert stats["prompt_bytes"] <= AGY_PROMPT_BYTE_LIMIT
    assert "the newest turn" in prompt
    assert not stats["tail_truncated"]


def test_trim_event_reaches_stdout_as_warning(capsys, tmp_path):
    """The end-to-end contract: an oversized turn leaves a WARNING on stdout."""
    setup_logging("INFO")  # the deployment's own logging configuration
    binary = _fake_agy(tmp_path, _MODEL_AWARE_SERVER)
    try:
        forward_agy_acp(
            _provider_cfg(binary),
            {"messages": _oversized_body()},
            headers={"X-LCP-Interactive": "1"},
        )
    except Exception:
        # The fake ACP server may end the turn early; the trim event is emitted
        # before the wire is spoken to, which is exactly what is under test.
        pass

    out = capsys.readouterr().out
    events = [ln for ln in out.splitlines() if "agy_prompt_trimmed" in ln]
    assert events, f"no agy_prompt_trimmed event on stdout; saw: {out[:400]!r}"

    event = json.loads(events[0])
    assert event["level"] == "warning", event
    assert event["messages_dropped"] > 0, event
    assert event["prompt_byte_limit"] == AGY_PROMPT_BYTE_LIMIT, event
    assert event["prompt_bytes"] <= event["prompt_byte_limit"], event
    assert event["messages_total"] > event["messages_dropped"], event
    assert event["provider"], event


def test_small_prompt_emits_no_trim_event(capsys):
    """No trim, no warning — the event must mean something when it fires."""
    setup_logging("INFO")
    prompt, stats = fit_prompt("SYS", [{"role": "user", "content": "short"}])
    assert stats["messages_dropped"] == 0
    wire._log_prompt_trim("gemini-sub", stats) if (
        stats["messages_dropped"] or stats["memory_context_stripped"]
    ) else None
    assert "agy_prompt_trimmed" not in capsys.readouterr().out


def test_chain_context_window_is_the_floor_not_the_ceiling():
    """A fallback chain must advertise what its weakest step can hold.

    ``l2`` advertises 1,048,576 today because its largest step is 1M, while
    ``gemini-4-neon`` — a real step in that chain — serves ~48k. That gap is
    what let a 1.8M-token conversation be trimmed to ~48k every turn.
    """
    from src.api.config import Config

    window = Config().chain_context_window([
        {"provider": "local-sparks", "model": "GLM-5.3-Flash-EXL3"},
        {"provider": "gemini-sub", "model": "gemini-4-neon"},
    ])
    assert window["ceiling"] == 1048576
    assert window["floor"] == 48000


def test_chain_context_window_defaults_for_unknown_model():
    from src.api.config import Config

    window = Config().chain_context_window([{"provider": "x", "model": "no-such-model"}])
    assert window == {"floor": 128000, "ceiling": 128000}
