"""gemini-api as its own type, and the three subscription-form defects.

Context (operator report, 2026-12-01):
  * "what is the difference between gemini and gemini sub preset?" — none: the
    SAME preset was published under both keys.
  * "we should have gemini-api instead of just gemini preset; gemini-api should
    be a new type".
  * "in gemini sub we should have api key greyed out as well".
  * "in an existing gemini sub we see that we are logged in, and are only
    eligible to logout" — the card offered Sign in on an already-signed-in row.
"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.api.cost_plugins.base import get_registry
from src.api.cost_plugins.gemini_api import GeminiApiCostPlugin
from src.api.cost_plugins.gemini_sub import GeminiSubCostPlugin

from page_js import page_js

ROOT = Path(__file__).resolve().parents[1]


# ── the preset duplicate ──────────────────────────────────────────────────

def test_one_preset_per_vendor_type_not_per_configured_provider():
    """`gemini` and `gemini-sub` were the same preset, published twice.

    ``_wire_typed_providers`` binds an instance per configured provider NAME, so
    a row named ``gemini-sub`` of type ``gemini`` made the registry hold both
    keys. The quick-add dropdown then offered two identical entries, and the
    operator asked what the difference was. There is none.
    """
    from src.api.cost_plugins.base import PluginRegistry
    reg = PluginRegistry()
    reg.register(GeminiSubCostPlugin())
    reg.add_bound("gemini-sub", GeminiSubCostPlugin())
    reg.add_bound("gemini-sub2", GeminiSubCostPlugin())
    keys = sorted(reg.presets)
    assert keys.count("gemini") == 1, keys
    assert "gemini-sub" not in keys, f"a provider name leaked into the preset list: {keys}"
    assert "gemini-sub2" not in keys, keys


def test_the_two_gemini_presets_are_genuinely_different():
    """A key-based Gemini and a subscription Gemini must not look alike."""
    sub = GeminiSubCostPlugin().preset
    api = GeminiApiCostPlugin().preset
    assert sub["type"] == "gemini" and api["type"] == "gemini_api"
    assert sub["api_base"] == "", "a subscription has no HTTP endpoint"
    assert api["api_base"].startswith("https://generativelanguage.googleapis.com")
    assert sub.get("wire") == "agy_acp"
    assert "wire" not in api, "an HTTP vendor must not claim the stdio wire"
    assert sub.get("interactive_only") is True
    assert not api.get("interactive_only"), "an API key is not interactive-only"


# ── gemini_api is wired as HTTP, never stdio ──────────────────────────────

def test_gemini_api_is_registered_as_its_own_vendor_key():
    """The factory table is what makes a TYPE servable; a missing key means the
    provider type resolves but nothing can serve it."""
    from src.api.cost_plugins.base import CostPluginsComponent
    comp = CostPluginsComponent.__new__(CostPluginsComponent)
    factories = comp._build_factories(engine=None, enabled=None)
    assert "gemini_api" in factories
    assert "gemini" in factories
    assert factories["gemini_api"]() is not None
    assert factories["gemini"]().provider_name == "gemini"
    assert factories["gemini_api"]().provider_name == "gemini_api"


def test_gemini_api_selects_the_openai_wire_not_the_acp_wire():
    from src.api.request_pipeline import (AGY_ACP_WIRE, OPENAI_WIRE,
                                          _select_wire_format)
    cfg = {"provider": "gemini-api", "model": "gemini-4-neon"}
    # No explicit wire on the row: nothing may smuggle it onto the stdio path.
    assert _select_wire_format(cfg, {"model": "gemini-4-neon"}) == OPENAI_WIRE
    assert _select_wire_format(cfg, {"model": "gemini-4-neon"}) != AGY_ACP_WIRE


def test_a_codeassist_wire_no_longer_raises_nameerror():
    """Latent crash found while adding the type.

    ``_select_wire_format`` returned an UNDEFINED ``CODEASSIST_WIRE`` for
    ``codeassist|code_assist|code-assist|gemini|gemini_sub``, so any provider
    using one of those spellings raised NameError on every request.
    """
    from src.api.request_pipeline import AGY_ACP_WIRE, _select_wire_format
    for alias in ("codeassist", "code_assist", "code-assist", "gemini", "gemini_sub"):
        out = _select_wire_format({"provider": "x", "wire": alias}, {"model": "m"})
        assert out == AGY_ACP_WIRE, (alias, out)


# ── the form: API key greyed out for a subscription ───────────────────────

def _render():
    from src.ui import pages
    c = MagicMock()
    c.providers = {"gemini-sub": {"type": "gemini"}}
    c.profiles = {}
    c.server = {"port": 8734}
    return page_js(pages.render_providers_page(c, None, {}))


def test_the_subscription_form_greys_out_the_api_key():
    html = _render()
    assert "not used — a subscription signs in with a Google account" in html, (
        "the key field is still editable on a subscription — the operator can "
        "type an AI Studio key into a row that will never read it"
    )
    body = html.split("function refreshProviderIdentity")[1].split("function ")[0]
    assert "_keyNew.disabled=true" in body, "the key is not actually disabled"
    # and it must be re-enabled for every HTTP type (including gemini_api)
    assert "_k.disabled=false" in body, (
        "the key field is never re-enabled — switching Type to gemini-api would "
        "leave it disabled and unusable"
    )


def test_the_type_select_offers_both_gemini_surfaces():
    html = _render()
    assert '<option value="gemini">' in html
    assert '<option value="gemini_api">' in html, (
        "gemini-api cannot be chosen as a type, so an API-key Gemini provider "
        "still has to masquerade as a subscription"
    )
    assert "gemini (subscription — Google sign-in)" in html
    assert "gemini-api (API key)" in html


# ── the sign-in card must reflect an existing sign-in ─────────────────────

def test_a_signed_in_provider_is_offered_sign_out_not_sign_in():
    html = _render()
    assert "btn.textContent=signed?'Sign out':'Sign in with Google'" in html, (
        "the card still offers Sign in on an already-signed-in provider, which "
        "reads as though the sign-in had been lost"
    )
    assert "identity/signout" in html, "no sign-out endpoint is called"


def test_the_sign_out_branch_confirms_before_removing_a_credential():
    html = _render()
    body = html.split("function providerIdentityStart")[1].split("function ")[0]
    assert "confirm(" in body, (
        "signing out deletes a credential with no confirmation"
    )
    assert "identity/signout" in body


# ── server: sign-out is scoped to ONE provider ────────────────────────────

def test_sign_out_removes_only_this_providers_token(tmp_path, monkeypatch):
    from src.api.tools import agy_identity

    monkeypatch.setattr(agy_identity, "_tools_root", lambda: tmp_path)
    for name in ("gemini-sub", "gemini-sub2"):
        tok = tmp_path / name / "home" / ".gemini" / "antigravity-cli"
        tok.mkdir(parents=True)
        (tok / "antigravity-oauth-token").write_text("{}")

    out = agy_identity.sign_out("gemini-sub")
    assert out["ok"] and out["token_removed"], out

    still = tmp_path / "gemini-sub2" / "home" / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    assert still.is_file(), "signing one provider out deleted another provider's token"
    gone = tmp_path / "gemini-sub" / "home" / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    assert not gone.exists()
    # the binary must survive: signing out is not an uninstall
    assert (tmp_path / "gemini-sub").is_dir()


def test_sign_out_never_touches_the_binary(tmp_path, monkeypatch):
    from src.api.tools import agy_identity
    monkeypatch.setattr(agy_identity, "_tools_root", lambda: tmp_path)
    b = tmp_path / "gemini-sub" / "agy"
    b.parent.mkdir(parents=True)
    b.write_text("#!/bin/sh\n")
    out = agy_identity.sign_out("gemini-sub")
    assert out["ok"], out
    assert b.is_file(), "sign-out removed the agy binary — that is remove_identity's job"


# ── audit findings (operator: "revise the entire process and see if we have any holes") ──

def test_every_preset_declares_a_type():
    """A preset without a type saves an UNTYPED row.

    An untyped row resolves its vendor from its NAME, so a provider called
    ``claude-work`` gets no plugin, no pricing and no credits card while looking
    perfectly configured. Five of the seven presets shipped without a type.
    """
    from src.api.cost_plugins.base import CostPluginsComponent
    comp = CostPluginsComponent.__new__(CostPluginsComponent)
    factories = comp._build_factories(engine=None, enabled=None)
    missing = []
    for key, build in factories.items():
        preset = build().preset
        if preset is None:
            continue
        if not preset.get("type"):
            missing.append(key)
    assert not missing, f"presets with no declared type: {missing}"


def test_every_preset_type_is_selectable_in_the_form():
    """The hole the operator hit: a preset whose type the Type select cannot hold.

    Picking such a preset leaves the select showing nothing (or the previous
    value), the row saves untyped, and the provider then behaves as whichever
    vendor its name happens to suggest.
    """
    import re
    from src.api.cost_plugins.base import CostPluginsComponent
    tpl = (ROOT / "src/ui/templates/jinja/sections/sec_providers.html").read_text()
    block = tpl.split('id="provType"')[1].split("</select>")[0]
    offered = {v for v in re.findall(r'<option value="([a-z_]+)">', block) if v}
    comp = CostPluginsComponent.__new__(CostPluginsComponent)
    required = set()
    for key, build in comp._build_factories(engine=None, enabled=None).items():
        preset = build().preset or {}
        if preset.get("type"):
            required.add(preset["type"])
    assert required <= offered, (
        f"preset types not selectable in the form: {sorted(required - offered)}"
    )


def test_commandcode2_does_not_publish_a_second_preset():
    """Operator: "remove commandcode2 preset, we need only commandcode".

    It was the same duplicate as gemini-sub: a provider row named commandcode2 of
    type commandcode republishing the identical preset.
    """
    from src.api.cost_plugins.base import PluginRegistry
    from src.api.cost_plugins.commandcode import CommandCodeCostPlugin
    reg = PluginRegistry()
    reg.register(CommandCodeCostPlugin())
    reg.add_bound("commandcode2", CommandCodeCostPlugin())
    assert sorted(reg.presets) == ["commandcode"], list(reg.presets)


def test_a_subscription_saved_from_the_form_stays_interactive_only():
    """The gate was only ever carried by the preset.

    The form sends `type`, not `interactive_only`, so a subscription created or
    edited in the UI lost the consumer-quota gate and would happily serve an
    automated caller. The wire IS the fact: agy_acp means interactive-only.
    """
    src = (ROOT / "src/server/api/providers.py").read_text()
    create = src.split("def _serve_provider_create")[1].split("def _serve_provider_update")[0]
    update = src.split("def _serve_provider_update")[1].split("def _serve_provider_delete")[0]
    for name, body in (("create", create), ("update", update)):
        assert 'wire") == "agy_acp"' in body, name
        assert '"interactive_only"] = True' in body, (
            f"{name} does not derive interactive_only from the wire"
        )


def test_the_form_explains_the_selected_type():
    """UX: greyed fields with no explanation read as a broken form."""
    html = _render()
    assert 'id="provTypeSummary"' in html
    assert "_provTypeSummary" in html
    for phrase in ("Subscription — signs in a Google account",
                   "API key — Google AI Studio key over HTTP"):
        assert phrase in html, phrase


def test_gemini_api_is_a_toggleable_vendor():
    """It must be enableable at all, or the plugin never instantiates and no
    preset is published — which is exactly how the first cut failed its own gate.

    The saved enable-list is authoritative by design (an explicit list is exactly
    what is on), so a pre-existing row MUST be given the name explicitly rather
    than having it folded in behind the operator's back. The cut script does that.
    """
    from src.api.plugin_toggles import OPTIONAL_PLUGINS, DESCRIPTIONS
    assert "gemini_api" in OPTIONAL_PLUGINS
    assert DESCRIPTIONS.get("gemini_api")


def test_gemini_api_needs_no_binary_provisioning():
    """Enabling it must not trigger a 280 MB download; only `gemini` does."""
    from src.api.plugin_toggles import TOOL_FOR_PLUGIN
    assert "gemini_api" not in TOOL_FOR_PLUGIN
    assert TOOL_FOR_PLUGIN.get("gemini") == "agy"
