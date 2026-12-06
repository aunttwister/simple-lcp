"""Phase B pilot tests: cost_plugins as a runtime component."""

import pytest

from src.api.cost_plugins import (
    CostPluginsComponent,
    PluginRegistry,
    bind_runtime,
    get_registry,
)
from src.api.cost_plugins.base import CostPlugin
from src.api.runtime import Runtime, UndeclaredDependency


class _ShutdownRecorderPlugin(CostPlugin):
    """Fake plugin that records its on_shutdown calls."""

    def __init__(self, calls):
        self._calls = calls
        self.provider = "dummy"
        self.on_startup_calls = 0

    @property
    def provider_name(self) -> str:
        return self.provider

    def on_startup(self) -> None:
        self.on_startup_calls += 1

    def on_shutdown(self) -> None:
        self._calls.append("shutdown:dummy")


@pytest.fixture
def rt(monkeypatch):
    """A Runtime with the cost_plugins component started, runtime bound.

    The optional vendors (deepseek/opencode/commandcode/gemini) are opt-in, so
    this fixture also publishes a settings store that has them all switched on —
    these tests exercise component behaviour, not the toggles themselves
    (tests/test_plugin_toggles.py owns those).
    """
    from src.api import cost_plugins as cp
    import src.api.cost_plugins.base as base_mod

    class _AllOn:
        def get(self, key, default=None):
            if key.endswith("enabled"):
                return ["local", "llamacpp", "anthropic", "deepseek",
                        "opencode", "commandcode", "gemini"]
            return default

        def set(self, key, value):
            return None

    monkeypatch.setattr(base_mod, "_settings_store_for_tests", _AllOn(), raising=False)
    rt = Runtime(engine=object())
    comp = CostPluginsComponent()
    comp._settings = _AllOn()
    rt.register(comp)
    rt.start()
    cp.bind_runtime(rt)
    yield rt
    # Reset the central active-runtime accessor so other tests see the legacy
    # singleton.
    monkeypatch.setattr("src.api.runtime._active_runtime", None)


def test_component_registers_and_provides(rt):
    assert rt.is_active("cost_plugins") is True
    assert rt.resolve("cost_plugins") is rt.resolve("pricing")
    assert rt.resolve("cost_plugins").registry is not None


def test_component_builds_all_builtin_plugins(rt):
    reg = rt.resolve("cost_plugins").registry
    assert isinstance(reg, PluginRegistry)
    for provider in ("deepseek", "opencode", "llamacpp", "commandcode"):
        assert reg.for_provider(provider) is not None


def test_component_injects_engine_at_construction(rt):
    reg = rt.resolve("cost_plugins").registry
    # opencode/commandcode need the engine for DB queries — injected at
    # construction, NOT via the hasattr/set_engine probe.
    assert reg.for_provider("opencode")._engine is not None
    assert reg.for_provider("commandcode")._engine is not None


def test_get_registry_delegates_to_runtime_when_bound(rt):
    assert get_registry() is rt.resolve("cost_plugins").registry


def test_get_registry_falls_back_to_legacy_when_unbound(monkeypatch):
    import src.api.cost_plugins.base as base_mod
    monkeypatch.setattr("src.api.runtime._active_runtime", None)
    base_mod._registry = None
    reg = get_registry()
    assert isinstance(reg, PluginRegistry)
    # No runtime bound → returns the module-level singleton (idempotent).
    assert get_registry() is reg


def test_shutdown_runs_plugin_on_shutdown_disposers(monkeypatch):
    """Runtime.shutdown must run each plugin's on_shutdown (e.g. llamacpp's
    persist) via the component's disposer, in LIFO order."""
    calls = []
    extra = _ShutdownRecorderPlugin(calls)
    rt = Runtime(engine=object())
    rt.register(CostPluginsComponent(extra_plugins=[extra]))
    rt.start()
    assert extra.on_startup_calls == 1
    rt.shutdown()
    assert "shutdown:dummy" in calls


def test_component_active_with_engine_none(monkeypatch):
    """'engine' is a ROOT key — always satisfiable. With no engine supplied,
    the component still starts and plugins operate engine-less (matching the
    legacy behavior of engine=None construction).

    With NO settings store published the toggle set is unknowable, and the
    component fails OPEN: unwiring a vendor the account actually uses silently
    drops its cost rows while the provider keeps serving traffic. "Off" must be
    an explicit operator decision, so a missing store cannot mean it.
    """
    rt = Runtime()
    rt.register(CostPluginsComponent())
    rt.start()
    assert rt.is_active("cost_plugins") is True
    reg = rt.resolve("cost_plugins").registry
    assert reg.for_provider("opencode") is not None
    assert reg.for_provider("llamacpp") is not None


def test_an_explicit_toggle_list_still_gates_a_vendor(monkeypatch):
    """The fail-open above must not become "always on" once storage answers."""
    import src.api.cost_plugins.base as base_mod

    class _OnlyLocal:
        def get(self, key, default=None):
            if key.endswith("enabled"):
                return ["local", "llamacpp", "anthropic"]
            return default

        def set(self, key, value):
            return None

    monkeypatch.setattr(base_mod, "_settings_store_for_tests", _OnlyLocal(), raising=False)
    rt = Runtime(engine=object())
    comp = CostPluginsComponent()
    comp._settings = _OnlyLocal()
    rt.register(comp)
    rt.start()
    reg = rt.resolve("cost_plugins").registry
    assert reg.for_provider("opencode") is None
    assert reg.for_provider("llamacpp") is not None


def test_bind_runtime_cleared_returns_legacy(monkeypatch):
    rt = Runtime(engine=object())
    rt.register(CostPluginsComponent())
    rt.start()
    monkeypatch.setattr("src.api.runtime._active_runtime", None)
    # Legacy singleton used when no runtime bound.
    import src.api.cost_plugins.base as base_mod
    base_mod._registry = None
    assert isinstance(get_registry(), PluginRegistry)
