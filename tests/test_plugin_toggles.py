"""Optional vendor plugins: toggle storage, registry reconciliation, agy lifecycle."""

from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from src.api import plugin_toggles
from src.api.cost_plugins.base import CostPluginsComponent
from src.server.api.settings import SettingsEndpoints
from src.api.tools import agy_cli


class FakeSettings:
    """Minimal stand-in for SettingsStore: get/set over a dict."""

    def __init__(self, initial=None):
        self.data = dict(initial or {})

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = str(value)


class FakeRuntime:
    def __init__(self, engine=None, settings=None, config=None):
        self._services = {
            "engine": engine if engine is not None else object(),
            "settings": settings,
            "config": config,
        }

    def resolve(self, name):
        value = self._services.get(name)
        if value is None:
            raise KeyError(name)
        return value


# ── toggle storage ──────────────────────────────────────────────────────────

def test_a_store_with_no_decision_wires_everything():
    """Absence of the row is not a decision to switch vendors off.

    Failing closed here unwires deepseek/opencode/commandcode on a DB that
    predates the setting: the providers keep serving while their cost rows
    silently stop. Only an explicit list gates a vendor.
    """
    settings = FakeSettings()
    enabled = plugin_toggles.enabled_plugins(settings)
    assert enabled == set(plugin_toggles.DEFAULT_ENABLED)
    for vendor in plugin_toggles.OPTIONAL_PLUGINS:
        assert vendor in enabled


def test_an_explicit_list_is_what_turns_a_vendor_off():
    settings = FakeSettings({plugin_toggles.TOGGLE_KEY: json.dumps(["local", "llamacpp", "anthropic"])})
    enabled = plugin_toggles.enabled_plugins(settings)
    for vendor in plugin_toggles.OPTIONAL_PLUGINS:
        assert vendor not in enabled


def test_enable_then_disable_round_trips():
    settings = FakeSettings()
    plugin_toggles.set_enabled("gemini", True, settings)
    assert plugin_toggles.is_enabled("gemini", settings)
    assert json.loads(settings.get(plugin_toggles.TOGGLE_KEY)) == sorted(
        plugin_toggles.enabled_plugins(settings)
    )
    plugin_toggles.set_enabled("gemini", False, settings)
    assert not plugin_toggles.is_enabled("gemini", settings)


def test_custom_wrapper_cannot_be_disabled():
    settings = FakeSettings()
    with pytest.raises(plugin_toggles.ToggleError):
        plugin_toggles.set_enabled("local", False, settings)
    assert plugin_toggles.is_enabled("local", settings)


def test_unknown_vendor_is_refused():
    with pytest.raises(plugin_toggles.ToggleError):
        plugin_toggles.set_enabled("not-a-vendor", True, FakeSettings())


def test_hand_written_comma_list_is_accepted():
    settings = FakeSettings({plugin_toggles.TOGGLE_KEY: "local, deepseek"})
    assert plugin_toggles.is_enabled("deepseek", settings)
    assert not plugin_toggles.is_enabled("opencode", settings)


def test_describe_reports_the_binary_a_plugin_needs():
    settings = FakeSettings({plugin_toggles.TOGGLE_KEY: json.dumps(["local", "llamacpp", "anthropic"])})
    rows = {r["name"]: r for r in plugin_toggles.describe(settings)}
    assert rows["gemini"]["tool"] == "agy"
    assert rows["deepseek"]["tool"] is None
    assert rows["gemini"]["enabled"] is False


# ── component reconciliation ────────────────────────────────────────────────

class FakeSettingsComponent:
    """What ``Runtime.resolve("settings")`` actually returns: the COMPONENT.

    The store is published as its ``.service``, so a caller that reads
    ``plugins.enabled`` straight off the resolved object gets an
    AttributeError rather than the store. The regression test below exists
    because every other test here injected the store directly and therefore
    never exercised the real boot path.
    """

    def __init__(self, store):
        self.service = store


def _component(settings):
    comp = CostPluginsComponent()
    comp.setup(FakeRuntime(settings=settings))
    return comp


def test_setup_reads_the_store_behind_the_published_component():
    """A boot through the real runtime must honour ``plugins.enabled``.

    Regression for the deployed-2026-12-01 defect: ``setup()`` stored the
    SettingsComponent itself, ``enabled_plugins`` hit AttributeError on
    ``.get`` and fell back to DEFAULT_ENABLED, so DeepSeek/CommandCode/
    OpenCode were never registered and the Spend page showed no usage for
    them while the toggles API reported them enabled.
    """
    store = FakeSettings({plugin_toggles.TOGGLE_KEY: json.dumps(["local", "deepseek"])})
    comp = CostPluginsComponent()
    comp.setup(FakeRuntime(settings=FakeSettingsComponent(store)))
    assert "deepseek" in set(comp.registry.types.values())


def test_only_enabled_vendors_are_registered():
    settings = FakeSettings({plugin_toggles.TOGGLE_KEY: json.dumps(["local", "llamacpp", "anthropic"])})
    comp = _component(settings)
    names = set(comp.registry.types.values())
    assert "local" in names or "llamacpp" in names
    for vendor in ("deepseek", "opencode", "commandcode", "gemini"):
        assert vendor not in names


def test_enabling_a_vendor_registers_it_without_restart():
    settings = FakeSettings({plugin_toggles.TOGGLE_KEY: json.dumps(["local", "llamacpp", "anthropic"])})
    comp = _component(settings)
    plugin_toggles.set_enabled("deepseek", True, settings)
    result = comp.refresh_toggles()
    assert "deepseek" in result["added"]
    assert "deepseek" in set(comp.registry.types.values())


def test_disabling_a_vendor_unloads_it():
    settings = FakeSettings({plugin_toggles.TOGGLE_KEY: json.dumps(["local", "deepseek"])})
    comp = _component(settings)
    assert "deepseek" in set(comp.registry.types.values())
    plugin_toggles.set_enabled("deepseek", False, settings)
    result = comp.refresh_toggles()
    assert "deepseek" in result["removed"]
    assert "deepseek" not in set(comp.registry.types.values())


def test_disabled_vendor_cannot_be_wired_on_demand():
    settings = FakeSettings({plugin_toggles.TOGGLE_KEY: json.dumps(["local", "llamacpp", "anthropic"])})
    config = SimpleNamespace(providers={"deepseek": {"type": "deepseek"}})
    comp = CostPluginsComponent()
    comp.setup(FakeRuntime(settings=settings, config=config))
    assert comp.ensure_provider("deepseek") is False
    assert "deepseek" not in comp.registry.providers
    plugin_toggles.set_enabled("deepseek", True, settings)
    comp.refresh_toggles()
    # refresh_toggles binds the configured provider itself
    assert "deepseek" in comp.registry.providers
    # and a second account of the same vendor can still be wired on demand
    config.providers["deepseek2"] = {"type": "deepseek"}
    assert comp.ensure_provider("deepseek2") is True


# ── agy binary lifecycle ────────────────────────────────────────────────────

def _fake_installer(tmp_path, monkeypatch, *, works=True):
    """Stand in for Google's bootstrap script: write an executable 'agy'."""
    calls = {"installs": 0}

    def fake_download(url, dest):
        calls["url"] = url
        dest.write_text("#!/bin/bash\nexit 0\n")

    def fake_run(cmd, env, timeout):
        calls["cmd"] = cmd
        calls["env"] = env
        if "--version" in cmd:
            return SimpleNamespace(returncode=0, stdout="1.5.20\n", stderr="")
        calls["installs"] += 1
        target = cmd[cmd.index("-d") + 1]
        binary = os.path.join(target, "agy")
        if works:
            with open(binary, "w") as fh:
                fh.write("#!/bin/bash\necho 1.5.20\n")
            os.chmod(binary, 0o755)
        return SimpleNamespace(returncode=0 if works else 1, stdout="", stderr="" if works else "boom")

    monkeypatch.setattr(agy_cli, "_download", fake_download)
    monkeypatch.setattr(agy_cli, "_run", fake_run)
    return calls


def test_install_puts_the_binary_under_the_data_volume(tmp_path, monkeypatch):
    calls = _fake_installer(tmp_path, monkeypatch)
    tools = tmp_path / "tools" / "bin"
    status = agy_cli.install(tools)
    assert status.installed is True
    assert status.version == "1.5.20"
    assert (tools / "agy").exists()
    assert calls["url"] == agy_cli.INSTALLER_URL
    # installer must not be able to rewrite the real shell profile
    assert calls["env"]["HOME"] == str(agy_cli.home_dir(tools))


def test_install_is_idempotent(tmp_path, monkeypatch):
    calls = _fake_installer(tmp_path, monkeypatch)
    tools = tmp_path / "tools" / "bin"
    agy_cli.install(tools)
    installs = calls["installs"]
    agy_cli.install(tools)
    assert calls["installs"] == installs  # second call short-circuits


def test_failed_install_is_reported_not_swallowed(tmp_path, monkeypatch):
    _fake_installer(tmp_path, monkeypatch, works=False)
    with pytest.raises(agy_cli.AgyToolError):
        agy_cli.install(tmp_path / "tools" / "bin")


def test_uninstall_removes_binary_and_credentials(tmp_path, monkeypatch):
    _fake_installer(tmp_path, monkeypatch)
    tools = tmp_path / "tools" / "bin"
    agy_cli.install(tools)
    creds = agy_cli.home_dir(tools) / ".antigravity"
    creds.mkdir(parents=True)
    (creds / "token.json").write_text("{}")

    report = agy_cli.uninstall(tools)
    assert not (tools / "agy").exists()
    assert not creds.exists()
    assert any("agy" in p for p in report["removed"])
    assert agy_cli.status(tools).installed is False


# ── route-level: the handlers themselves ────────────────────────────────────
#
# The port first shipped `_serve_plugin_toggles_api` calling a bare
# `resolve_service(...)` that this line does not put in scope. The unit tests
# above all passed, the suite was green, and the live route answered an EMPTY
# REPLY (HTTP 000, NameError in the server log) the moment auth succeeded. Any
# handler change needs a test that invokes the handler.

class _HandlerStub(SettingsEndpoints):
    """Just enough LCPHandler for the two plugin routes."""

    def __init__(self, settings=None):
        self.config = SimpleNamespace(providers={})
        self.sent = None
        self.status = None
        self._settings = settings or FakeSettings()
        self._body = {}

    def _send_json(self, payload, status=200):
        self.sent, self.status = payload, status

    def _read_body(self):
        return self._body

    def _audit(self, *a, **kw):
        return None


def test_plugin_toggles_route_answers_without_a_runtime(monkeypatch):
    import src.api.runtime as runtime_mod
    import src.api.cost_cache as cache_mod
    store = FakeSettings({plugin_toggles.TOGGLE_KEY: json.dumps(["local", "llamacpp"])})
    monkeypatch.setattr(cache_mod, "get_settings", lambda: store)
    monkeypatch.setattr(runtime_mod, "_active_runtime", None, raising=False)

    h = _HandlerStub(store)
    h._serve_plugin_toggles_api()
    assert h.status == 200, h.sent
    assert "plugins" in h.sent and "tools" in h.sent
    assert any(r["name"] == "gemini" for r in h.sent["plugins"])


def test_plugin_toggle_update_route_flips_a_vendor(monkeypatch):
    import src.api.runtime as runtime_mod
    import src.api.cost_cache as cache_mod
    store = FakeSettings({plugin_toggles.TOGGLE_KEY: json.dumps(["local", "llamacpp"])})
    monkeypatch.setattr(cache_mod, "get_settings", lambda: store)
    monkeypatch.setattr(runtime_mod, "_active_runtime", None, raising=False)

    h = _HandlerStub(store)
    h._body = {"name": "gemini", "enabled": True}
    # agy provisioning shells out to Google's installer — stub it out.
    monkeypatch.setattr(agy_cli, "install",
                        lambda *a, **kw: SimpleNamespace(as_dict=lambda: {"ok": True}))
    h._serve_plugin_toggle_update_api()
    assert h.status == 200, h.sent
    assert h.sent["ok"] is True and h.sent["enabled"] is True
    assert plugin_toggles.is_enabled("gemini", store)
