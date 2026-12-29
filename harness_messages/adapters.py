"""Per-harness message adapters.

Each adapter handles one confirmed wire shape observed from a live harness
capture or its source. Unknown clients stay on the generic OpenAI-style path.
Prepared messages keep their original order and length, so provenance indices
point back to the caller's input.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Callable

from ._core import content_text


@dataclass(frozen=True)
class HarnessAdapter:
    name: str
    detect: Callable[[list[dict]], bool]
    prepare: Callable[[list[dict]], list[dict]]
    confidence: str


def _copy(messages: list[dict]) -> list[dict]:
    return [dict(m) if isinstance(m, dict) else {} for m in (messages or [])]


@lru_cache(maxsize=None)
def _inline_patterns(tags: tuple[str, ...]) -> tuple[re.Pattern, re.Pattern]:
    """Compile (and cache) the tag-stripping patterns for *tags*.

    The pair body uses an atomic chunk ``(?=(?P<chunk>[^<]+))(?P=chunk)`` so a
    long wrapper body is consumed in chunks instead of one tempered character
    at a time; the matched language is identical to
    ``(?:(?!<\\s*/?\\s*(?:names)\\b).)*?``.
    """
    names = "|".join(re.escape(t) for t in tags)
    pair = re.compile(
        rf"<(?P<tag>{names})\b[^>]*>"
        rf"(?:(?=(?P<chunk>[^<]+))(?P=chunk)|<(?!\s*/?\s*(?:{names})\b))*?"
        rf"</(?P=tag)\s*>",
        re.I | re.S,
    )
    self_closing = re.compile(rf"<\s*(?:{names})\b[^>]*/\s*>", re.I)
    return pair, self_closing


def _clean_inline(text: str, tags: tuple[str, ...]) -> str:
    raw = text or ""
    if "<" not in raw:
        return raw.strip()
    pair, self_closing = _inline_patterns(tuple(tags))
    prev = None
    while prev != raw:
        prev = raw
        if "<" not in raw:
            break
        raw = pair.sub("", raw)
        if "/" in raw:
            raw = self_closing.sub("", raw)
    return raw.strip()


def _clean_text_blocks(content, cleaner) -> object:
    if isinstance(content, str):
        return cleaner(content)
    if isinstance(content, list):
        blocks = []
        for block in content:
            if not isinstance(block, dict) or block.get("type") == "tool_result":
                continue
            if isinstance(block.get("text"), str):
                cleaned = cleaner(block["text"])
                if cleaned:
                    blocks.append({**block, "text": cleaned})
        return blocks
    return content


def _system_text(messages: list[dict]) -> str:
    parts = []
    for m in messages or []:
        if isinstance(m, dict) and m.get("role") in ("system", "developer"):
            parts.append(content_text(m))
    return "\n".join(parts).lower()


def _all_text(messages: list[dict]) -> str:
    return "\n".join(content_text(m) for m in messages or [] if isinstance(m, dict)).lower()


# VS Code Copilot Chat: explicit <userRequest> container, attachments and
# inline @file:/#attachment references.
_USER_REQUEST_RE = re.compile(
    r"<\s*user[\s_-]*request\b[^>]*>(.*?)<\s*/\s*user[\s_-]*request\s*>",
    re.I | re.S,
)
_COPILOT_CONTEXT = ("attachment", "context", "editorContext", "environment_info",
                    "references", "workspace", "file")
_CHAT_MENTION_RE = re.compile(r"@[a-zA-Z][\w-]*:[^\s]+")
_ATTACHMENT_REF_RE = re.compile(r"#attachment:[^\n]*")
_TRAILING_HSPACE_RE = re.compile(r"[ \t]+\n")
_MULTI_HSPACE_RE = re.compile(r"[ \t]{2,}")


def _clean_copilot_chat(text: str) -> str:
    raw = text or ""
    match = _USER_REQUEST_RE.search(raw)
    if match:
        raw = match.group(1)
    else:
        raw = _clean_inline(raw, _COPILOT_CONTEXT)
    if "@" in raw or "#attachment" in raw:
        raw = _ATTACHMENT_REF_RE.sub("", _CHAT_MENTION_RE.sub("", raw))
    raw = _TRAILING_HSPACE_RE.sub("\n", raw)
    raw = _MULTI_HSPACE_RE.sub(" ", raw)
    return raw.strip()


def _detect_copilot_chat(messages: list[dict]) -> bool:
    for m in messages or []:
        raw = content_text(m)
        low = raw.lower()
        if "<attachment" in low or "#attachment:" in low or "<userrequest" in low:
            return True
        if "<userrequest" in low.replace(" ", "").replace("_", "").replace("-", ""):
            return True
    return False


def _prepare_copilot_chat(messages: list[dict]) -> list[dict]:
    out = _copy(messages)
    for m in out:
        if m.get("role") == "user":
            m["content"] = _clean_text_blocks(m.get("content"), _clean_copilot_chat)
    return out


# GitHub Copilot CLI: OpenAI chat completions with <system_reminder> and
# <current_datetime> blocks in user-role messages.
_COPILOT_CLI_TAGS = ("system_reminder", "system-reminder", "environment_limitations",
                     "current_datetime")
_COPILOT_CLI_DETECT_RE = re.compile(
    r"<\s*(?:system_reminder|current_datetime)\b", re.I
)


def _clean_copilot_cli(text: str) -> str:
    return _clean_inline(text, _COPILOT_CLI_TAGS)


def _detect_copilot_cli(messages: list[dict]) -> bool:
    if "github copilot cli" in _system_text(messages):
        return True
    for m in messages or []:
        t = content_text(m)
        if _COPILOT_CLI_DETECT_RE.search(t):
            return True
    return False


def _prepare_copilot_cli(messages: list[dict]) -> list[dict]:
    out = _copy(messages)
    for m in out:
        if m.get("role") == "user":
            m["content"] = _clean_text_blocks(m.get("content"), _clean_copilot_cli)
    return out


# Claude Code: Anthropic content blocks, tool_result messages stored as role
# user, and injected XML context blocks.
_CLAUDE_TAGS = (
    "system-reminder", "local-command-caveat", "command-name",
    "command-message", "command-args", "local-command-stdout",
    "task-notification", "ide_opened_file", "ide_selection",
)


def _clean_claude(text: str) -> str:
    return _clean_inline(text, _CLAUDE_TAGS)


_CLAUDE_TAG_RE = re.compile(
    r"<\s*(?:" + "|".join(re.escape(t) for t in _CLAUDE_TAGS) + r")\b", re.I
)


def _has_claude_tags(messages: list[dict]) -> bool:
    return any(
        _CLAUDE_TAG_RE.search(content_text(m))
        for m in messages or []
    )


def _claude_tool_result(msg: dict) -> bool:
    if not isinstance(msg, dict):
        return False
    content = msg.get("content")
    return isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content
    )


def _detect_claude(messages: list[dict]) -> bool:
    sys = _system_text(messages)
    if "claude agent" in sys or "claude code" in sys:
        return True
    return _has_claude_tags(messages) or any(_claude_tool_result(m) for m in messages or [])


def _prepare_anthropic_like(messages: list[dict], cleaner) -> list[dict]:
    out = _copy(messages)
    for m in out:
        if m.get("role") == "assistant":
            # Tool-use blocks are not instruction data and would make the
            # generic walker treat the following user message as a tool echo.
            m.pop("tool_calls", None)
            if isinstance(m.get("content"), list):
                m["content"] = [
                    b for b in m["content"]
                    if not (isinstance(b, dict) and b.get("type") in ("tool_use", "tool_call"))
                ]
            continue
        if m.get("role") != "user":
            continue
        content = m.get("content")
        if isinstance(content, list):
            had_tool = any(
                isinstance(b, dict) and b.get("type") == "tool_result"
                for b in content
            )
            cleaned = _clean_text_blocks(content, cleaner)
            has_text = bool(cleaned)
            if had_tool and not has_text:
                m["role"] = "tool"
                m["content"] = ""
            else:
                m["content"] = cleaned if has_text else ""
        elif isinstance(content, str):
            m["content"] = cleaner(content)
    return out


def _prepare_claude(messages: list[dict]) -> list[dict]:
    return _prepare_anthropic_like(messages, _clean_claude)


# Codex Responses API: input items use developer role and input_text blocks;
# user-role environment context is a separate injected message.
_CODEX_TAGS = ("environment_context",)
_CODEX_TAG_RE = re.compile(r"<\s*environment_context\b", re.I)


def _clean_codex(text: str) -> str:
    return _clean_inline(text, _CODEX_TAGS)


def _detect_codex(messages: list[dict]) -> bool:
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        if m.get("role") == "developer":
            return True
        if m.get("type") in ("function_call", "function_call_output",
                             "reasoning", "computer_call_output"):
            return True
        content = m.get("content")
        if isinstance(content, list) and any(
            isinstance(b, dict) and b.get("type") == "input_text" for b in content
        ):
            return True
        if m.get("role") == "user" and _CODEX_TAG_RE.search(content_text(m)):
            return True
    return False


def _prepare_codex(messages: list[dict]) -> list[dict]:
    out = _copy(messages)
    for m in out:
        role = m.get("role")
        if role == "developer":
            m["role"] = "system"
            continue
        if role is None:
            typ = m.get("type")
            if typ in ("function_call", "reasoning"):
                m["role"] = "assistant"
            elif typ in ("function_call_output", "computer_call_output"):
                m["role"] = "tool"
            continue
        if role == "user":
            m["content"] = _clean_text_blocks(m.get("content"), _clean_codex)
    return out


# Gemini native contents: role=user/model with parts[]; session context is a
# leading text part wrapped in <session_context>.
_GEMINI_TAGS = ("session_context", "system-reminder", "system_reminder")


def _clean_gemini(text: str) -> str:
    return _clean_inline(text, _GEMINI_TAGS)


def _detect_gemini(messages: list[dict]) -> bool:
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        if isinstance(m.get("parts"), list) or m.get("role") == "model":
            return True
    return False


def _prepare_gemini(messages: list[dict]) -> list[dict]:
    out = _copy(messages)
    for m in out:
        parts = m.get("parts")
        if isinstance(parts, list):
            blocks = []
            has_non_text = False
            for part in parts:
                if not isinstance(part, dict):
                    continue
                if isinstance(part.get("text"), str):
                    cleaned = _clean_gemini(part["text"])
                    if cleaned:
                        blocks.append({"type": "text", "text": cleaned})
                else:
                    has_non_text = True
            m["content"] = blocks
            m.pop("parts", None)
            if m.get("role") == "model":
                m["role"] = "assistant"
            elif m.get("role") == "user" and not blocks:
                m["content"] = ""
                if has_non_text:
                    m["role"] = "tool"
        elif m.get("role") == "model":
            m["role"] = "assistant"
    return out


# DeepSeek Harness: Anthropic Messages shape with <system-reminder> blocks.
_DEEPSEEK_TAGS = ("system-reminder", "system_reminder")


def _clean_deepseek(text: str) -> str:
    return _clean_inline(text, _DEEPSEEK_TAGS)


def _detect_deepseek(messages: list[dict]) -> bool:
    sys = _system_text(messages)
    if "deepseek harness" in sys or "powered by deepseek" in sys:
        return True
    text = _all_text(messages)
    return "describes your current session" in text or "current dsh file policy" in text


def _prepare_deepseek(messages: list[dict]) -> list[dict]:
    return _prepare_anthropic_like(messages, _clean_deepseek)


# OMP: OpenAI chat completions with <system-reminder> blocks, toolResult roles
# and system notices.
_OMP_TAGS = ("system-reminder", "system-notice", "irc")
_OMP_TOOL_ROLES = ("toolResult", "tool_result")
_OMP_WHEN_RE = re.compile(r"<system-reminder>\s*today:.*?current working directory:", re.I | re.S)
_OMP_NOTICE_TAG_RE = re.compile(r"<\s*system-notice\b", re.I)


def _clean_omp(text: str) -> str:
    return _clean_inline(text, _OMP_TAGS)


def _detect_omp(messages: list[dict]) -> bool:
    if "omp's trusted coding assistant" in _system_text(messages):
        return True
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        if m.get("role") in _OMP_TOOL_ROLES:
            return True
        raw = content_text(m)
        if _OMP_NOTICE_TAG_RE.search(raw) or _OMP_WHEN_RE.search(raw):
            return True
    return False


def _prepare_omp(messages: list[dict]) -> list[dict]:
    out = _copy(messages)
    for m in out:
        if m.get("role") in _OMP_TOOL_ROLES:
            m["role"] = "tool"
            continue
        if m.get("role") == "user":
            m["content"] = _clean_text_blocks(m.get("content"), _clean_omp)
    return out


# Pi: OpenAI chat completions, text blocks, system prompt from pi-coding-agent.
_PI_TAGS = ("system-reminder", "system-notice", "system_reminder")


def _clean_pi(text: str) -> str:
    return _clean_inline(text, _PI_TAGS)


def _detect_pi(messages: list[dict]) -> bool:
    sys = _system_text(messages)
    return "running inside pi" in sys or "pi documentation" in sys


def _prepare_pi(messages: list[dict]) -> list[dict]:
    out = _copy(messages)
    for m in out:
        if m.get("role") == "user":
            m["content"] = _clean_text_blocks(m.get("content"), _clean_pi)
    return out


# OpenCode: OpenAI chat completions; user content is JSON-stringified (the wire
# value itself begins and ends with a double quote).
_OPENCODE_TAGS = ("system-reminder", "system_reminder")


def _unquote_json_string(text: str) -> str:
    raw = text or ""
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        try:
            value = json.loads(raw)
        except (ValueError, TypeError):
            return raw
        if isinstance(value, str):
            return value
    return raw


def _clean_opencode(text: str) -> str:
    return _clean_inline(_unquote_json_string(text), _OPENCODE_TAGS)


def _detect_opencode(messages: list[dict]) -> bool:
    sys = _system_text(messages)
    return (
        "you are opencode" in sys
        or "you output only a thread title" in sys
        or "you are a title generator" in sys
    )


def _prepare_opencode(messages: list[dict]) -> list[dict]:
    out = _copy(messages)
    for m in out:
        if m.get("role") == "user":
            m["content"] = _clean_text_blocks(m.get("content"), _clean_opencode)
    return out


# Qwen Code: OpenAI chat completions with <system-reminder> context blocks.
_QWEN_TAGS = ("system-reminder", "system_reminder")


def _clean_qwen(text: str) -> str:
    return _clean_inline(text, _QWEN_TAGS)


def _detect_qwen(messages: list[dict]) -> bool:
    sys = _system_text(messages)
    if "you are qwen code" in sys or "qwen code, a non-interactive cli agent" in sys:
        return True
    text = _all_text(messages)
    return "qwen code version:" in text


def _prepare_qwen(messages: list[dict]) -> list[dict]:
    out = _copy(messages)
    for m in out:
        if m.get("role") == "user":
            m["content"] = _clean_text_blocks(m.get("content"), _clean_qwen)
    return out


# Kimi Code: OpenAI chat completions; prompt first, then reminder-only user
# messages carrying <system-reminder> blocks.
_KIMI_TAGS = ("system-reminder", "system_reminder")


def _clean_kimi(text: str) -> str:
    return _clean_inline(text, _KIMI_TAGS)


def _detect_kimi(messages: list[dict]) -> bool:
    sys = _system_text(messages)
    if "you are kimi code" in sys or "kimi code cli" in sys:
        return True
    text = _all_text(messages)
    return (
        "local client machine's timezone" in text
        or "auto permission mode is active" in text
    )


def _prepare_kimi(messages: list[dict]) -> list[dict]:
    out = _copy(messages)
    for m in out:
        if m.get("role") == "user":
            m["content"] = _clean_text_blocks(m.get("content"), _clean_kimi)
    return out


# Hermes Agent: OpenAI chat completions; memory/context blocks, synthetic
# compaction/notice rows, mid-turn steer frames and skill invocation scaffolds
# are injected as user-role content.
_HERMES_CONTEXT_TAGS = ("memory-context", "memory-provider-context", "skill")
_HERMES_MEMORY_TAG_RE = re.compile(
    r"<\s*(?:memory-context|memory-provider-context)\b", re.I
)
_HERMES_STEER_OPEN = "[OUT-OF-BAND USER MESSAGE"
_HERMES_STEER_CLOSE = "[/OUT-OF-BAND USER MESSAGE]"
_HERMES_SKILL_INVOCATION_PREFIX = "[IMPORTANT: The user has invoked the "
_HERMES_SINGLE_SKILL_MARKER = "The full skill content is loaded below.]"
_HERMES_SINGLE_SKILL_INSTRUCTION = (
    "The user has provided the following instruction alongside the skill invocation: "
)
_HERMES_BUNDLE_USER_INSTRUCTION = "\nUser instruction: "
_HERMES_AUTO_LOAD_PREFIX = '[IMPORTANT: The "'
_HERMES_SKILL_DIR_NOTE_END = (
    "Resolve any relative paths in this skill (e.g. `scripts/foo.js`, "
    "`templates/config.yaml`) against that directory, then run them "
    "with the terminal tool using the absolute path."
)
_HERMES_SUPPORTING_FILES_END = "/scripts/foo.js`)."
_HERMES_COMPACTION_PREFIXES = (
    "[CONTEXT COMPACTION",
    "[CONTEXT SUMMARY]",
    "[PRIOR CONTEXT",
)
_HERMES_SYNTHETIC_PREFIXES = (
    "[SYSTEM]",
    "[IMPORTANT: Background",
    "[Your active task list",
    "[Planning state preserved",
    "[ASYNC DELEGATION",
    "Cronjob Response:",
)
_HERMES_TIMESTAMP_RE = re.compile(
    r"^\[[A-Z][a-z]{2} \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [^\]]+\]\s*"
)
_HERMES_REPLY_RE = re.compile(
    r'^\[Replying to(?: your previous message| an earlier scheduled cron delivery '
    r'\([^)\n]*\))?: ".*?"\]\s*',
    re.S,
)
_HERMES_NOTICE_RE = re.compile(
    r"^\[(?:System note|System|Runtime note):[^\n\]]*\]\s*"
)
_HERMES_RUNTIME_NOTE_RE = re.compile(r"\n\n\[Runtime note:.*?\]\s*$", re.S)
_HERMES_AUTO_LOAD_RE = re.compile(
    r'^\[IMPORTANT: The ".*?" skill is auto-loaded\..*?\]\s*', re.S
)
_HERMES_TRAILING_BLOCK_RE = (
    ("[Skill config (", "\n]"),
    ("[Skill setup note: ", "]\n\n"),
    ("[This skill has supporting files", _HERMES_SUPPORTING_FILES_END),
)


def _hermes_auto_load_user_text(text: str) -> str:
    raw = text
    dir_idx = raw.rfind(_HERMES_SKILL_DIR_NOTE_END)
    sup_idx = raw.rfind(_HERMES_SUPPORTING_FILES_END)
    if dir_idx >= 0 or sup_idx >= 0:
        if dir_idx >= sup_idx:
            raw = raw[dir_idx + len(_HERMES_SKILL_DIR_NOTE_END):]
        else:
            raw = raw[sup_idx + len(_HERMES_SUPPORTING_FILES_END):]
        raw = raw.lstrip("\n")
    else:
        raw = _HERMES_AUTO_LOAD_RE.sub("", raw)
    for start, end in _HERMES_TRAILING_BLOCK_RE:
        if raw.startswith(start):
            pos = raw.find(end)
            if pos >= 0:
                raw = raw[pos + len(end):].lstrip("\n")
    return raw.strip()


def _clean_hermes(text: str) -> str:
    raw = text or ""
    raw = _clean_inline(raw, _HERMES_CONTEXT_TAGS)
    if "\n\n[Runtime note:" in raw:
        raw = _HERMES_RUNTIME_NOTE_RE.sub("", raw)

    while True:
        match = _HERMES_TIMESTAMP_RE.match(raw)
        if not match:
            break
        raw = raw[match.end():]
    raw = raw.lstrip("\n")

    if raw.startswith(_HERMES_STEER_OPEN):
        close = raw.find(_HERMES_STEER_CLOSE)
        body = raw.split("\n", 1)[1] if "\n" in raw else ""
        if close >= 0:
            body = raw.split("\n", 1)[1] if "\n" in raw else ""
            body = body[:body.rfind(_HERMES_STEER_CLOSE)]
        return body.strip()

    stripped = raw.lstrip()
    if stripped.startswith(_HERMES_SKILL_INVOCATION_PREFIX) and _HERMES_SINGLE_SKILL_MARKER in stripped:
        idx = stripped.rfind(_HERMES_SINGLE_SKILL_INSTRUCTION)
        if idx < 0:
            idx = stripped.find(_HERMES_BUNDLE_USER_INSTRUCTION)
            if idx >= 0:
                return stripped[idx + len(_HERMES_BUNDLE_USER_INSTRUCTION):].strip()
            return ""
        return stripped[idx + len(_HERMES_SINGLE_SKILL_INSTRUCTION):].strip()

    if stripped.startswith(_HERMES_AUTO_LOAD_PREFIX) and "skill is auto-loaded" in stripped:
        return _hermes_auto_load_user_text(stripped)

    for prefix in _HERMES_COMPACTION_PREFIXES:
        if stripped.startswith(prefix):
            return ""

    for prefix in _HERMES_SYNTHETIC_PREFIXES:
        if stripped.startswith(prefix):
            return ""

    while True:
        changed = False
        for pattern in (_HERMES_REPLY_RE, _HERMES_NOTICE_RE):
            match = pattern.match(raw)
            if match:
                raw = raw[match.end():]
                changed = True
                break
        if not changed:
            break
        raw = raw.lstrip("\n")

    if "\n\n[Runtime note:" in raw:
        raw = _HERMES_RUNTIME_NOTE_RE.sub("", raw)
    raw = raw.strip()
    for prefix in _HERMES_SYNTHETIC_PREFIXES:
        if raw.startswith(prefix):
            return ""
    return raw


def _detect_hermes(messages: list[dict]) -> bool:
    sys = _system_text(messages)
    if "you are hermes agent" in sys or "hermes agent, built by nous research" in sys:
        return True
    text = _all_text(messages)
    if _HERMES_MEMORY_TAG_RE.search(text):
        return True
    return any(
        marker in text
        for marker in (
            "[out-of-band user message",
            "[context compaction",
            "[context summary]",
            "[prior context — for reference only; not a new message]",
             '[important: the user has invoked the "',
             "skill is auto-loaded",
             "[system note:",
        )
    )


def _prepare_hermes(messages: list[dict]) -> list[dict]:
    out = _copy(messages)
    for m in out:
        if m.get("role") != "user":
            continue
        content = m.get("content")
        if isinstance(content, str):
            m["content"] = _clean_hermes(content)
        elif isinstance(content, list):
            m["content"] = _clean_text_blocks(content, _clean_hermes)
    return out


def _identity(messages: list[dict]) -> list[dict]:
    return _copy(messages)


GENERIC = HarnessAdapter(
    name="generic",
    detect=lambda messages: True,
    prepare=_identity,
    confidence="medium",
)

ADAPTERS: tuple[HarnessAdapter, ...] = (
    HarnessAdapter("codex", _detect_codex, _prepare_codex, "high"),
    HarnessAdapter("gemini", _detect_gemini, _prepare_gemini, "high"),
    HarnessAdapter("copilot-chat", _detect_copilot_chat, _prepare_copilot_chat, "high"),
    HarnessAdapter("copilot", _detect_copilot_cli, _prepare_copilot_cli, "high"),
    HarnessAdapter("deepseek", _detect_deepseek, _prepare_deepseek, "high"),
    HarnessAdapter("qwen", _detect_qwen, _prepare_qwen, "high"),
    HarnessAdapter("kimi", _detect_kimi, _prepare_kimi, "high"),
    HarnessAdapter("omp", _detect_omp, _prepare_omp, "high"),
    HarnessAdapter("pi", _detect_pi, _prepare_pi, "high"),
    HarnessAdapter("opencode", _detect_opencode, _prepare_opencode, "high"),
    HarnessAdapter("hermes", _detect_hermes, _prepare_hermes, "high"),
    HarnessAdapter("claude-code", _detect_claude, _prepare_claude, "high"),
    GENERIC,
)

_BY_NAME = {a.name: a for a in ADAPTERS}


def select_adapter(messages: list[dict], harness: str = "auto") -> HarnessAdapter:
    if harness and harness != "auto":
        try:
            return _BY_NAME[harness]
        except KeyError as exc:
            raise ValueError(f"unknown harness {harness!r}; choose from {list_harnesses()}") from exc
    for adapter in ADAPTERS:
        if adapter is not GENERIC and adapter.detect(messages):
            return adapter
    return GENERIC


def list_harnesses() -> tuple[str, ...]:
    return tuple(a.name for a in ADAPTERS)
