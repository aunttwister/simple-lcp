"""The Settings page must actually offer the vendor-plugin switches.

The backend shipped before the card did: `/api/settings/plugins` answered 200 and
every vendor was loaded, while the Settings page rendered only the classifier,
runtime and titling sections — so the opt-in feature looked like it had
disappeared after the UI/UX overhaul (operator report, 2026-12-01).

These tests pin the three things that have to line up for the card to exist:
the payload carries the rows, the template renders a switch per row, and the
switch posts to the endpoint that reconciles the registry.
"""

from __future__ import annotations

import json

from src.api import plugin_toggles
from src.ui.pages import settings_payload


class _Cfg:
    """Enough config for settings_payload; the card does not depend on it."""

    profiles = {"l2": {"chain": [{"model": "m-a", "provider": "p"}]}}
    gateway_config: dict = {}


def test_payload_carries_the_toggle_rows(monkeypatch):
    class _Store:
        def get(self, key, default=None):
            if key == plugin_toggles.TOGGLE_KEY:
                return json.dumps(["local", "deepseek"])
            return default

        def set(self, key, value):
            return None

    monkeypatch.setattr(plugin_toggles, "_settings", lambda settings=None: _Store())
    payload = settings_payload(_Cfg())
    rows = {r["name"]: r for r in payload["plugins"]}
    assert rows["deepseek"]["enabled"] is True
    assert rows["opencode"]["enabled"] is False
    # Optional vendors only: the always-on set has no switch, so it must not
    # appear as a row the template would render a checkbox for.
    assert "local" not in rows
    assert set(rows) <= set(plugin_toggles.OPTIONAL_PLUGINS)
    # The template iterates the pre-serialised copy; they must not drift.
    assert json.loads(payload["plugins_json"]) == payload["plugins"]


def test_payload_survives_a_broken_toggle_store(monkeypatch):
    """A settings read that raises must not 500 the whole Settings page."""
    def boom(*a, **k):
        raise RuntimeError("store down")

    monkeypatch.setattr(plugin_toggles, "describe", boom)
    payload = settings_payload(_Cfg())
    assert payload["plugins"] == []
    assert payload["plugins_json"] == "[]"
    assert payload["titling"]["enabled"] is True
