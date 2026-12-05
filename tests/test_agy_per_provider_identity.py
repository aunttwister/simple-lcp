"""Per-provider agy identity: one Google sign-in per Gemini subscription.

The v1 contract was one sign-in per DEPLOYMENT (a single ``agy`` credential
HOME), which made a second Gemini subscription impossible: both provider rows
would have driven the same Google account. These tests pin the isolation that
fixes it, and the two api_base-less surfaces (Test / Discover) the operator
could not use at all before 2026-12-01.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock
from types import SimpleNamespace

import pytest

from src.api.tools import agy_identity, agy_cli
from src.api.cost_plugins.gemini_sub import GeminiSubCostPlugin

from page_js import page_js


@pytest.fixture
def tools_root(tmp_path, monkeypatch):
    """A throwaway tools root, so nothing touches the real /app/data/tools."""
    root = tmp_path / "tools"
    (root / "bin").mkdir(parents=True)
    monkeypatch.setattr(agy_identity, "SHARED_TOOLS_DIR", root / "bin")
    monkeypatch.setattr(agy_identity, "_tools_root", lambda: root)
    # agy_cli keeps its OWN module-level TOOLS_DIR; without this the "copy"
    # branch saw no shared binary and the installer ran for real — a test that
    # silently downloads 280 MB over the network.
    monkeypatch.setattr(agy_cli, "TOOLS_DIR", root / "bin")
    monkeypatch.setattr(agy_identity, "SHARED_TOOLS_DIR", root / "bin")
    return root


@pytest.fixture(autouse=True)
def no_network_install(monkeypatch):
    """A test must never download the 280 MB installer."""
    def boom(*a, **k):
        raise AssertionError("test tried to install agy from the network")
    monkeypatch.setattr(agy_cli, "install", boom)


def _fake_binary(root: Path, provider: str) -> Path:
    d = root / provider / "bin"
    d.mkdir(parents=True, exist_ok=True)
    b = d / "agy"
    b.write_text("#!/bin/sh\necho fake\n")
    b.chmod(0o755)
    return b


# ── isolation ───────────────────────────────────────────────────────────────

def test_each_provider_gets_its_own_binary_and_home(tools_root):
    a = agy_identity.tools_dir_for("gemini-sub", create=True)
    b = agy_identity.tools_dir_for("gemini-sub2", create=True)
    assert a != b
    assert a == tools_root / "gemini-sub" / "bin"
    assert b == tools_root / "gemini-sub2" / "bin"
    assert agy_identity.home_for("gemini-sub") != agy_identity.home_for("gemini-sub2")


def test_home_is_per_provider_and_not_shared(tools_root):
    """The token lives under HOME, so a different HOME IS a different account."""
    assert agy_identity.home_for("gemini-sub") == tools_root / "gemini-sub" / "home"
    assert agy_identity.home_for("gemini-sub2") == tools_root / "gemini-sub2" / "home"
    # The shared/v1 identity is still reachable and distinct.
    assert agy_identity.home_for("") != agy_identity.home_for("gemini-sub")


def test_child_env_points_home_and_path_at_that_provider(tools_root):
    env = agy_identity.child_env_for("gemini-sub2")
    assert env["HOME"] == str(agy_identity.home_for("gemini-sub2"))
    assert str(tools_root / "gemini-sub2" / "bin") in env["PATH"]
    # Token storage must be file-based or the login and the turn see different stores.
    assert env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"


def test_blank_provider_uses_the_shared_v1_identity(tools_root):
    """Every pre-isolation provider keeps working unchanged."""
    assert agy_identity.tools_dir_for("") == agy_identity.SHARED_TOOLS_DIR
    assert agy_identity.tools_dir_for("shared") == agy_identity.SHARED_TOOLS_DIR
    env = agy_identity.child_env_for("")
    assert env["HOME"] == str(agy_cli.home_dir())


def test_removing_one_identity_leaves_the_other_intact(tools_root):
    _fake_binary(tools_root, "gemini-sub")
    _fake_binary(tools_root, "gemini-sub2")
    gone = agy_identity.remove_identity("gemini-sub2")
    assert str(tools_root / "gemini-sub2") in " ".join(gone["removed"])
    assert (tools_root / "gemini-sub" / "bin" / "agy").exists()
    assert not (tools_root / "gemini-sub2").exists()


def test_ensure_binary_copies_instead_of_redownloading(tools_root):
    """A second subscription must cost seconds, not another 280 MB download."""
    shared = tools_root / "bin" / "agy"
    shared.write_text("#!/bin/sh\necho shared\n")
    shared.chmod(0o755)
    agy_identity.ensure_binary("gemini-sub")
    copied = tools_root / "gemini-sub" / "bin" / "agy"
    assert copied.exists()
    assert copied.read_bytes() == shared.read_bytes()
    assert copied.stat().st_ino != shared.stat().st_ino  # a copy, not a link to delete under them


# ── the api_base-less surfaces ──────────────────────────────────────────────

def test_subscription_test_reports_missing_binary_rather_than_demanding_a_url(tools_root):
    plugin = GeminiSubCostPlugin().bind_provider("gemini-sub")
    result = plugin.probe_connection()
    assert result["ok"] is False
    assert "not installed" in result["error"]
    assert "api_base" not in result["error"].lower()


def test_subscription_test_reports_signed_out(tools_root, monkeypatch):
    _fake_binary(tools_root, "gemini-sub")
    monkeypatch.setattr(agy_identity, "signed_in_for", lambda *a, **k: False)
    plugin = GeminiSubCostPlugin().bind_provider("gemini-sub")
    result = plugin.probe_connection()
    assert result["ok"] is False
    assert "not signed in" in result["error"]


def test_subscription_test_passes_when_signed_in(tools_root, monkeypatch):
    _fake_binary(tools_root, "gemini-sub")
    monkeypatch.setattr(agy_identity, "signed_in_for", lambda *a, **k: True)
    monkeypatch.setattr(agy_identity, "status_for",
                        lambda p: {"installed": True, "path": "x", "version": "1.5.20",
                                   "name": "agy", "detail": ""})
    plugin = GeminiSubCostPlugin().bind_provider("gemini-sub")
    result = plugin.probe_connection()
    assert result["ok"] is True
    assert result["identity"] == "gemini-sub"


def test_catalogue_instance_has_no_identity(tools_root):
    """The unbound registry instance serves the VENDOR name, not a sign-in."""
    plugin = GeminiSubCostPlugin()
    assert plugin._identity() == ""
    assert plugin.discover_models_local() is None


def test_discover_reads_the_providers_own_catalogue(tools_root, monkeypatch):
    monkeypatch.setattr(agy_identity, "models_for",
                        lambda p, **k: [{"id": "gemini-4-neon-high", "name": "Neon (High)"}])
    plugin = GeminiSubCostPlugin().bind_provider("gemini-sub2")
    models = plugin.discover_models_local()
    assert models and models[0]["id"] == "gemini-4-neon-high"


def test_discover_returns_none_when_signed_out(tools_root, monkeypatch):
    """Never invent a catalogue for an account that cannot serve one."""
    monkeypatch.setattr(agy_identity, "models_for", lambda p, **k: None)
    plugin = GeminiSubCostPlugin().bind_provider("gemini-sub")
    assert plugin.discover_models_local() is None


# ── the server's api_base-free routing decisions ────────────────────────────

class _Handler:
    """Enough of LCPHandler for the two endpoints under test."""

    def __init__(self, body, config=None):
        self._body = body
        self.config = config
        self.sent = None
        self.code = None

    def _read_body(self):
        return self._body

    def _send_json(self, payload, status=200):
        self.sent, self.code = payload, status


def _endpoint_handler():
    from src.server.api.providers import ProviderEndpoints
    return type("H", (ProviderEndpoints, _Handler), {})


def _stub_plugin(monkeypatch, *, models=None, probe=None):
    from src.server.api import providers as prov_mod

    class Reg:
        providers: list = []

        def for_provider(self, name):
            class P:
                def discover_models_local(self_inner):
                    return models

                def probe_connection(self_inner):
                    return probe or {}
            return P() if name == "gemini-sub" else None

    def _resolve(name, *a, **k):
        # 'pricing' is the plugin registry; anything else (credential store) has
        # no business answering here — return None so the endpoint behaves as it
        # does for a provider with no stored key.
        return Reg() if name == "pricing" else None

    monkeypatch.setattr(prov_mod._ep, "resolve_service", _resolve, raising=False)
    monkeypatch.setattr(prov_mod._ep, "_credential_store_for", lambda h: None,
                        raising=False)


def test_discover_without_api_base_reads_the_plugin(monkeypatch):
    """The operator's complaint: Discover demanded api_base on a subscription."""
    _stub_plugin(monkeypatch, models=[{"id": "gemini-4-neon-high"}])
    H = _endpoint_handler()
    h = H({"api_base": "", "provider": "gemini-sub"})
    h._serve_provider_discover()
    assert h.code == 200, h.sent
    assert h.sent["via"] == "plugin"
    assert h.sent["models"][0]["id"] == "gemini-4-neon-high"


def test_discover_on_a_signed_out_subscription_says_so_not_missing_api_base(monkeypatch):
    _stub_plugin(monkeypatch, models=None,
                 probe={"ok": False, "error": "not signed in — finish the Google sign-in"})
    H = _endpoint_handler()
    h = H({"api_base": "", "provider": "gemini-sub"})
    h._serve_provider_discover()
    assert h.code == 502
    assert "signed in" in h.sent["error"]
    assert "api_base" not in h.sent["error"]


def test_discover_still_requires_api_base_for_an_http_provider(monkeypatch):
    """The check MOVED after the plugin branch; it was not removed."""
    _stub_plugin(monkeypatch, models=None)
    H = _endpoint_handler()
    h = H({"api_base": "", "provider": "some-http-vendor"})
    h._serve_provider_discover()
    assert h.code == 400
    assert "missing 'api_base'" in h.sent["error"]


def test_test_endpoint_uses_the_plugin_when_there_is_no_api_base(monkeypatch):
    _stub_plugin(monkeypatch, probe={"ok": True, "model": "agy"})
    H = _endpoint_handler()
    h = H({"api_base": "", "provider": "gemini-sub"})
    h._serve_provider_test()
    assert h.sent["ok"] is True
    assert h.sent["via"] == "plugin"


# ── adoption: an existing sign-in must not be orphaned by the upgrade ───────

def _plant_token(home: Path) -> Path:
    d = home / ".gemini" / "antigravity-cli"
    d.mkdir(parents=True, exist_ok=True)
    t = d / "antigravity-oauth-token"
    t.write_text('{"token":"planted"}')
    return t


def test_the_first_provider_adopts_the_existing_shared_sign_in(tools_root):
    """An operator already signed in on the shared HOME must stay signed in.

    Scoping identity per provider would otherwise move the goalposts: the token
    is still on disk, but the provider looks somewhere else and reports "not
    signed in" — a silent sign-out on a live gateway.
    """
    shared_home = agy_cli.home_dir()
    _plant_token(shared_home)
    result = agy_identity.adopt_shared_identity("gemini-sub")
    assert result["adopted"] is True
    assert agy_identity._has_token(agy_identity.home_for("gemini-sub"))
    # and the claim is recorded so the NEXT provider cannot inherit it
    assert agy_identity.claimed_by() == "gemini-sub"


def test_a_second_provider_never_inherits_the_first_account(tools_root):
    """The whole point of isolation: a new sub signs in to its OWN account."""
    _plant_token(agy_cli.home_dir())
    agy_identity.adopt_shared_identity("gemini-sub")
    second = agy_identity.adopt_shared_identity("gemini-sub2")
    assert second["adopted"] is False
    assert "belongs to provider 'gemini-sub'" in second["reason"]
    assert not agy_identity._has_token(agy_identity.home_for("gemini-sub2"))


def test_adoption_is_idempotent_for_the_same_provider(tools_root):
    _plant_token(agy_cli.home_dir())
    agy_identity.adopt_shared_identity("gemini-sub")
    again = agy_identity.adopt_shared_identity("gemini-sub")
    assert again["adopted"] is False
    assert again["reason"] == "already signed in"


def test_nothing_to_adopt_is_not_an_error(tools_root):
    result = agy_identity.adopt_shared_identity("gemini-sub")
    assert result["adopted"] is False
    assert "no existing sign-in" in result["reason"]


def test_adoption_never_touches_the_shared_token(tools_root):
    """Copy, don't move: a rollback image still reads the shared HOME."""
    shared = _plant_token(agy_cli.home_dir())
    agy_identity.adopt_shared_identity("gemini-sub")
    assert shared.exists(), "the shared token was MOVE'd — a rollback would sign the operator out"


# ── "I cannot test connection either" — the URL that was already in the box ──

def test_test_uses_the_plugin_even_when_the_form_carries_a_url(monkeypatch):
    """The operator's second report, reproduced.

    The form still held the preset's placeholder ``https://api.openai.com/v1``.
    The endpoint then took its HTTP path and answered a 401 "Authentication
    failed" — an account with a Google sign-in and no API key can never pass an
    HTTP probe, so the button looked broken. The provider's WIRE decides, not
    whether a field happens to be empty.
    """
    _stub_plugin(monkeypatch, probe={"ok": True, "model": "agy"})
    H = _endpoint_handler()
    h = H({"api_base": "https://api.openai.com/v1", "provider": "gemini-sub"})
    h.config = _stdio_config()
    h._serve_provider_test()
    assert h.sent.get("ok") is True, h.sent
    assert h.sent.get("via") == "plugin"


def test_discover_uses_the_plugin_even_when_the_form_carries_a_url(monkeypatch):
    _stub_plugin(monkeypatch, models=[{"id": "gemini-4-neon-high"}])
    H = _endpoint_handler()
    h = H({"api_base": "https://api.openai.com/v1", "provider": "gemini-sub"})
    h.config = _stdio_config()
    h._serve_provider_discover()
    assert h.code == 200, h.sent
    assert h.sent.get("via") == "plugin"


def test_an_http_provider_with_a_url_still_gets_an_http_probe(monkeypatch):
    """The wire check must not turn every provider into a plugin probe."""
    _stub_plugin(monkeypatch, probe={"ok": True})
    H = _endpoint_handler()
    h = H({"api_base": "https://api.deepseek.com/v1", "provider": "deepseek"})
    h.config = _http_config()
    assert h._wire_is_stdio("deepseek") is False
    # a provider this config does not contain is not stdio either — it must not
    # inherit the subscription branch merely by being unknown
    assert h._wire_is_stdio("gemini-sub") is False
    assert h._wire_is_stdio("") is False
    s = H({})
    s.config = _stdio_config()
    assert s._wire_is_stdio("gemini-sub") is True


def _stdio_config():
    from types import SimpleNamespace
    return SimpleNamespace(
        providers={"gemini-sub": {"type": "gemini", "api_base": "",
                                  "wire": "agy_acp", "models": ["gemini-4-neon"]}},
        profiles={})


def _http_config():
    from types import SimpleNamespace
    return SimpleNamespace(
        providers={"deepseek": {"api_base": "https://api.deepseek.com/v1",
                                "models": ["deepseek-flash"]}},
        profiles={})


def _pages():
    from src.ui import pages
    return pages


def test_the_form_never_persists_or_sends_a_url_for_a_subscription():
    """Client side of the same fix: the field is cleared, and both calls blank it."""
    c = MagicMock()
    c.providers = {"gemini-sub": {"type": "gemini", "api_base": ""}}
    c.profiles = {}
    c.server = {"port": 8734}
    html = page_js(_pages().render_providers_page(c, None, {}))
    assert "api_base:_provIsSubscription()?'':" in html, (
        "the api_base is unconditional again — a leftover URL will be sent and "
        "the subscription will be probed over HTTP"
    )
    assert "_url.disabled=true" in html, "the URL field is editable on a subscription again"


# ── adding a SECOND subscription from the preset (found live on prod) ───────

def test_the_gemini_preset_declares_its_type_and_wire():
    """Without these the add-provider form saved an untyped, HTTP-wired provider.

    Measured on prod after the first cut: picking the `gemini` preset left the
    Type select EMPTY (providerTypeOf only knows CONFIGURED providers, and this
    one did not exist yet), so the row was saved with no type — and the Test
    button then took the HTTP path for a provider with no HTTP surface.
    """
    preset = GeminiSubCostPlugin().preset  # a property on the plugin
    assert preset["type"] == "gemini"
    assert preset["wire"] == "agy_acp"
    assert preset["api_base"] == ""


def test_saving_type_gemini_implies_the_stdio_wire():
    """The form sends `type`, not `wire`: the wire must be implied server-side."""
    src = (Path(__file__).resolve().parents[1]
           / "src/server/api/providers.py").read_text()
    assert 'provider_data["wire"] = "agy_acp"' in src
    assert 'pdata["wire"] = "agy_acp"' in src


def test_a_second_subscription_gets_a_free_name_not_the_first_ones():
    """Preset naming: adding a second sub must not overwrite the first row."""
    c = MagicMock()
    c.providers = {"gemini": {"type": "gemini"}, "gemini2": {"type": "gemini"}}
    c.profiles = {}
    c.server = {"port": 8734}
    html = page_js(_pages().render_providers_page(c, None, {}))
    assert "while(taken.indexOf(nm)!==-1)" in html, (
        "the preset naming no longer avoids an existing provider — a second "
        "subscription would overwrite the first"
    )


def test_adding_a_second_subscription_closes_the_url_field_before_save():
    """Found live on prod while adding a second subscription.

    The URL field was closed only when EDITING an existing row, so after pressing
    "Add provider" and picking the gemini preset the field was editable again —
    the exact field whose leftover value sent the probe to an HTTP endpoint. The
    panel also showed nothing at all, which reads as "this is broken".
    """
    c = MagicMock()
    c.providers = {"gemini-sub": {"type": "gemini"}}
    c.profiles = {}
    c.server = {"port": 8734}
    html = page_js(_pages().render_providers_page(c, None, {}))
    body = html.split("function refreshProviderIdentity")[1].split("function ")[0]
    assert body.index("_urlNew.value=''") < body.index("_editingProvider.length"), (
        "the URL field is closed only after the editing check again — adding a "
        "second subscription would offer an editable URL and could be probed over HTTP"
    )
    assert "not used — this provider has no HTTP endpoint" in body
    assert "save first" in body, (
        "adding a subscription shows an empty identity panel, which reads as broken"
    )


def test_cancel_returns_the_panel_to_idle_and_drops_the_stale_url():
    """Found on prod: pressing Cancel left the Google link and code box visible.

    ``cancel`` set the state to "failed", which the panel renders as
    still-in-progress (``show = pending|failed|submitting``) — so the sign-in
    card looked stuck on the URL it had just abandoned.
    """
    from src.api.agy_login import LoginManager, LoginState
    sess = LoginManager.__new__(LoginManager)
    sess._state = LoginState(state="pending", url="https://accounts.google.com/x",
                             detail="", provider="gemini-sub2")
    out = sess.cancel()
    assert out["state"] == "idle", out
    assert sess._state.url == "", "the abandoned authorize URL is still on the card"
    assert sess._state.detail, "nothing tells the operator the sign-in was abandoned"
