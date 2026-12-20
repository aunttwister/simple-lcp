"""Which optional cost plugins are loaded into the running LCP.

The four vendors below each pull in code — and one of them a 280 MB native CLI —
that a deployment which does not use that vendor should never pay for. They are
therefore opt-in: ``plugins.enabled`` in the ``settings`` table holds the list,
and the cost-plugin component builds its registry from that list.

Default is the self-hosted path only: ``local`` (the local-sparks wrapper). A
deployment that wants DeepSeek/OpenCode/CommandCode/Gemini turns that vendor on
from Settings, which both loads the plugin and, for Gemini, provisions the
``agy`` binary it drives.

``anthropic`` is not in the optional set: it is a plain API vendor with no
external tool and no OAuth surface, so it costs nothing to keep registered.

State lives in the generic ``SettingsStore`` (key/value, cached, effective
without a restart) rather than in a new table: the toggle is one string and the
component already resolves that store at boot.
"""

from __future__ import annotations

import json
from typing import Any, Iterable, Optional

from .logging_config import get_logger

# structlog, not stdlib — see CUR-409: this process runs a structlog
# PrintLoggerFactory and never configures stdlib logging, so a module-level
# stdlib logger is a sink that emits nothing.
logger = get_logger("lcp.plugin_toggles")

TOGGLE_KEY = "plugins.enabled"

#: Vendors the operator can turn on and off.
OPTIONAL_PLUGINS: tuple[str, ...] = ("commandcode", "opencode", "deepseek",
                                    "gemini", "gemini_api", "chatgpt")

#: Registry keys that are always registered, toggle or not.
ALWAYS_ON: tuple[str, ...] = ("local", "llamacpp", "anthropic")

#: What a store with NO recorded decision runs with.
#:
#: Everything, deliberately. "Never decided" is not "off": a deployment whose DB
#: predates this setting (or whose row was lost) would otherwise have its
#: account vendors unwired — deepseek/opencode/commandcode keep serving traffic
#: while their cost rows silently stop. Turning a vendor OFF is an explicit act
#: that persists a list; a fresh install importing an unused plugin costs an
#: import, while dropping a used one costs the spend record.
DEFAULT_ENABLED: tuple[str, ...] = (
    "local", "llamacpp", "anthropic",
    "commandcode", "opencode", "deepseek",
    # Two Gemini surfaces, two toggles: a subscription costs a 280 MB binary and
    # a Google sign-in, an API key costs nothing to enable. Off by default so a
    # deployment that uses neither never pays for the download.
    "gemini", "gemini_api",
    # ChatGPT subscription: same shape as gemini — a ~490 MB codex binary and a
    # per-provider sign-in. In the default set so "no decision row" wires every
    # optional vendor; a store with an explicit list turns it on with the toggle.
    "chatgpt",
)

#: A plugin that needs a binary provisioned (and removed) alongside it.
TOOL_FOR_PLUGIN: dict[str, str] = {"gemini": "agy", "chatgpt": "codex"}

#: Human-readable purpose, used by the API/UI so the toggle is not a bare name.
DESCRIPTIONS: dict[str, str] = {
    "commandcode": "CommandCode account — credit balance, spend and request rows.",
    "opencode": "OpenCode account — credit balance, spend and request rows.",
    "deepseek": "DeepSeek platform account — balance and spend.",
    "gemini": "Google Gemini subscription via the Antigravity CLI (agy).",
    "gemini_api": "Google Gemini API — an AI Studio key over HTTP (no binary).",
    "chatgpt": "ChatGPT subscription via the Codex CLI (codex login / codex exec).",
}


class ToggleError(ValueError):
    """Raised for a plugin name that cannot be toggled."""


def _settings(settings: Any = None) -> Any:
    """Resolve the settings store, preferring an injected one."""
    if settings is not None:
        return settings
    try:
        from .cost_cache import get_settings  # local import: avoids a cycle

        return get_settings()
    except Exception:  # noqa: BLE001 — no store published yet
        return None


def _parse(raw: Any) -> Optional[list[str]]:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple, set)):
        return [str(x).strip().lower() for x in raw if str(x).strip()]
    text = str(raw).strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        # A comma list is accepted too: the settings table is edited by hand
        # often enough that being strict here buys nothing.
        return [p.strip().lower() for p in text.split(",") if p.strip()]
    if isinstance(parsed, str):
        return [parsed.strip().lower()] if parsed.strip() else []
    if isinstance(parsed, Iterable):
        return [str(p).strip().lower() for p in parsed if str(p).strip()]
    return None


def enabled_plugins(settings: Any = None) -> set[str]:
    """Return the registry keys that should be registered right now.

    Unknown names in storage are preserved but never enable anything: the
    caller compares against the factory table, so a stale name is inert.
    """
    store = _settings(settings)
    if store is None:
        # No settings store published yet (boot order, or a unit test without
        # one). Fail OPEN: "off" must be an explicit operator decision, never the
        # absence of a store. Failing closed here unwires every account vendor —
        # deepseek/opencode/commandcode lose their cost rows with no error while
        # the providers keep serving traffic.
        logger.warning("plugin_toggles_no_settings_store_failing_open")
        return set(ALWAYS_ON) | set(OPTIONAL_PLUGINS)
    raw = None
    try:
        raw = store.get(TOGGLE_KEY, None)
    except Exception:  # noqa: BLE001 — a stub without .get() must not break boot
        raw = None
    parsed = _parse(raw)
    if parsed is None:
        logger.info("plugin_toggles_no_row_using_default_set")
        parsed = DEFAULT_ENABLED
    chosen = set(parsed)
    chosen.update(ALWAYS_ON)
    return chosen


def is_enabled(name: str, settings: Any = None) -> bool:
    key = (name or "").strip().lower()
    if not key:
        return False
    if key in ALWAYS_ON:
        return True
    return key in enabled_plugins(settings)


def set_enabled(name: str, on: bool, settings: Any = None) -> set[str]:
    """Persist one vendor's state and return the resulting set.

    Refuses names outside ``OPTIONAL_PLUGINS`` and names in ``ALWAYS_ON``: a
    caller that asks to disable the local wrapper is a bug, not a preference.
    """
    key = (name or "").strip().lower()
    if key in ALWAYS_ON:
        raise ToggleError(f"{key} is not optional and cannot be toggled")
    if key not in OPTIONAL_PLUGINS:
        raise ToggleError(f"unknown plugin {key!r}; known: {', '.join(OPTIONAL_PLUGINS)}")
    store = _settings(settings)
    if store is None:
        raise ToggleError("settings store is not available")
    current = enabled_plugins(store)
    if on:
        current.add(key)
    else:
        current.discard(key)
    store.set(TOGGLE_KEY, json.dumps(sorted(current)))
    logger.info("plugin_toggle", plugin=key, enabled=bool(on))
    return current


def describe(settings: Any = None) -> list[dict]:
    """The toggle list the Settings page and the API render."""
    current = enabled_plugins(settings)
    out: list[dict] = []
    for name in OPTIONAL_PLUGINS:
        out.append({
            "name": name,
            "enabled": name in current,
            "tool": TOOL_FOR_PLUGIN.get(name),
            "description": DESCRIPTIONS.get(name, ""),
        })
    return out
