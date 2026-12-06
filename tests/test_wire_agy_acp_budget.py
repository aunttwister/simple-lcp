
# ── Prompt byte budget (agy truncates the TAIL over 191,587 bytes) ───────────
#
# Measured live 2026-12-03 against agy 1.5.21: every oversized prompt reported a
# deficit of exactly ``sent - 191587`` bytes (193250-1663, 197000-5413,
# 272000-80413, 512000-320413 all = 191587). The marker is a Go format string
# inside the vendor binary, so the cap cannot be raised from LCP — only respected.
# These tests lock in WHY that matters: agy eats the newest bytes, which are the
# only ones the model can act on.

import pytest  # noqa: E402

from src.api.exceptions import ProviderBadRequestError  # noqa: E402
from src.api.wire_agy_acp import (  # noqa: E402
    AGY_PROMPT_BYTE_LIMIT,
    MEMORY_CONTEXT_OMITTED,
    flatten_messages,
    fit_prompt,
    forward_agy_acp,
    strip_memory_context,
)
from tests.test_wire_agy_acp import (  # noqa: E402
    _ECHO_PROMPT_SERVER,
    _fake_agy,
    _provider_cfg,
)


def _mk(role: str, content: str) -> dict:
    return {"role": role, "content": content}


def test_fit_prompt_keeps_under_budget_untouched():
    """A conversation that already fits must come back byte-identical."""
    from src.api.wire_agy_acp import flatten_messages, fit_prompt

    msgs = [
        _mk("user", "hello"),
        _mk("assistant", "hi there"),
        _mk("user", "what year is it"),
    ]
    system, body = flatten_messages(msgs)
    prompt, stats = fit_prompt(system, msgs)
    assert prompt == "\n\n".join(p for p in (system, body) if p)
    assert stats["messages_dropped"] == 0
    assert stats["tail_truncated"] is False
    assert stats["prompt_bytes"] == len(prompt.encode("utf-8"))


def test_newest_user_message_survives_a_prompt_ten_times_over_budget():
    """The whole point: agy would eat this. The budget must not."""
    from src.api.wire_agy_acp import fit_prompt

    oldest = "ANCIENT-CONTEXT-" + ("x" * 40_000)
    middle = [_mk("user", f"middle {i} " + ("y" * 20_000)) for i in range(10)]
    newest = _mk("user", "NEWEST-QUESTION-ZQ what is the kernel version")
    prompt, stats = fit_prompt("SYSTEM-PROMPT", [ _mk("user", oldest), *middle, newest])

    assert "NEWEST-QUESTION-ZQ" in prompt
    assert stats["messages_dropped"] > 0
    assert stats["tail_truncated"] is False
    assert stats["prompt_bytes"] <= stats["prompt_byte_limit"]


def test_newest_tool_result_survives():
    """A tool turn is exactly where the old behaviour looped forever."""
    from src.api.wire_agy_acp import fit_prompt

    msgs = [_mk("user", "padding " + ("a" * 30_000)) for _ in range(8)]
    msgs.append(_mk("assistant", "Assistant: running uname"))
    msgs.append(_mk("tool", "TOOL-RESULT-ZQ Linux 7.0.14-20-pve x86_64"))
    prompt, stats = fit_prompt("SYS", msgs)
    assert "TOOL-RESULT-ZQ" in prompt
    assert stats["prompt_bytes"] <= stats["prompt_byte_limit"]


def test_system_prompt_survives():
    from src.api.wire_agy_acp import fit_prompt

    msgs = [_mk("user", "noise " + ("b" * 25_000)) for _ in range(10)]
    msgs.append(_mk("user", "FINAL-ZQ"))
    prompt, _ = fit_prompt("SYSTEM-RULES-ZQ be careful", msgs)
    assert "SYSTEM-RULES-ZQ" in prompt
    assert "FINAL-ZQ" in prompt


def test_oldest_middle_message_is_dropped_first():
    from src.api.wire_agy_acp import fit_prompt

    msgs = [_mk("user", f"MSG{i:02d}-" + ("z" * 25_000)) for i in range(12)]
    prompt, stats = fit_prompt("SYS", msgs)
    assert stats["messages_dropped"] > 0
    # The oldest goes first; the newest must never go.
    assert "MSG00-" not in prompt
    assert "MSG11-" in prompt


def test_memory_context_stripped_from_all_but_newest():
    """Hindsight re-injects a large block on every turn; older copies are dead weight."""
    from src.api.wire_agy_acp import fit_prompt

    block = "<memory-context>\n" + ("recalled fact. " * 400) + "\n</memory-context>"
    msgs = [
        _mk("user", f"turn 1 {block}\nquestion one"),
        _mk("assistant", "answer one"),
        _mk("user", f"turn 2 {block}\nquestion two"),
        _mk("assistant", "answer two"),
        _mk("user", f"NEWEST {block}\nquestion three"),
    ]
    prompt, stats = fit_prompt("SYS", msgs)
    assert stats["memory_context_stripped"] == 2
    # The newest block is kept (current context), older ones are marked omitted.
    assert prompt.count("<memory-context>") == 1
    assert "question three" in prompt
    assert "earlier memory context omitted" in prompt


def test_unclosed_memory_context_is_left_intact():
    """A block that was itself truncated must not eat the rest of the message."""
    from src.api.wire_agy_acp import strip_memory_context

    text = "before <memory-context> no closing tag and real content follows"
    assert strip_memory_context(text) == text


def test_strip_memory_context_is_case_insensitive_and_handles_attrs():
    from src.api.wire_agy_acp import MEMORY_CONTEXT_OMITTED, strip_memory_context

    text = 'a <MEMORY-CONTEXT source="hindsight">junk</MEMORY-CONTEXT> b'
    assert strip_memory_context(text) == f"a {MEMORY_CONTEXT_OMITTED} b"


def test_oversize_even_after_dropping_raises_rather_than_sending_a_maimed_prompt(tmp_path):
    """The newest message alone is bigger than the whole budget: refuse, do not truncate.

    Dropping older messages cannot help — the part that does not fit IS the part
    the model must act on. Sending it would hand the model half a sentence and
    call that a success, which is exactly the bug this change removes.
    """
    binary = _fake_agy(tmp_path, _ECHO_PROMPT_SERVER)
    huge = "H" * (AGY_PROMPT_BYTE_LIMIT + 50_000)
    body = {
        "model": "gemini-4-neon",
        "messages": [
            {"role": "user", "content": "an older question"},
            {"role": "user", "content": huge},
        ],
    }
    with pytest.raises(ProviderBadRequestError) as exc:
        forward_agy_acp(_provider_cfg(binary), body, read_timeout=10.0)
    assert "does not fit" in str(exc.value)
    assert str(AGY_PROMPT_BYTE_LIMIT) in str(exc.value)


def test_an_oversize_OLDER_message_is_dropped_not_fatal(tmp_path):
    """The mirror case: a huge old message must be dropped, not abort the turn."""
    binary = _fake_agy(tmp_path, _ECHO_PROMPT_SERVER)
    huge = "H" * (AGY_PROMPT_BYTE_LIMIT + 50_000)
    body = {
        "model": "gemini-4-neon",
        "messages": [
            {"role": "user", "content": huge},
            {"role": "user", "content": "the real question ZQ"},
        ],
    }
    resp, _ = forward_agy_acp(_provider_cfg(binary), body, read_timeout=10.0)
    assert "the real question ZQ" in resp["choices"][0]["message"]["content"]
    assert resp["lcp_agy"]["messages_dropped"] == 1


def test_prompt_byte_limit_is_overridable_per_provider(tmp_path):
    """A future agy build that changes the ceiling is a config change."""
    binary = _fake_agy(tmp_path, _ECHO_PROMPT_SERVER)
    cfg = _provider_cfg(binary)
    cfg["prompt_byte_limit"] = 5_000
    msgs = [{"role": "user", "content": "q" * 12_000},
            {"role": "user", "content": "keep me ZQ"}]
    resp, _ = forward_agy_acp(cfg, {"model": "gemini-4-neon", "messages": msgs},
                              read_timeout=10.0)
    detail = resp["lcp_agy"]
    assert detail["prompt_byte_limit"] == 5_000
    assert detail["prompt_bytes"] <= 5_000
    assert "keep me ZQ" in resp["choices"][0]["message"]["content"]


def test_trim_is_reported_in_the_response_detail(tmp_path):
    """A trimmed prompt must be visible, not silently smaller."""
    binary = _fake_agy(tmp_path, _ECHO_PROMPT_SERVER)
    msgs = [{"role": "user", "content": "old " + ("o" * 30_000)} for _ in range(8)]
    msgs.append({"role": "user", "content": "the newest question ZQ"})
    resp, _ = forward_agy_acp(_provider_cfg(binary),
                              {"model": "gemini-4-neon", "messages": msgs},
                              read_timeout=10.0)
    detail = resp["lcp_agy"]
    assert detail["messages_dropped"] > 0
    assert detail["prompt_bytes"] <= detail["prompt_byte_limit"]
    assert "the newest question ZQ" in resp["choices"][0]["message"]["content"]
