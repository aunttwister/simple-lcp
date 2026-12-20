"""Cost plugin + quick-add preset for the ChatGPT subscription provider.

A ChatGPT plan is a SIGN-IN, not an API key. The provider IS the official
``codex`` binary holding the sign-in; LCP spawns ``codex exec --json``
(``src/api/wire_codex_exec.py``) and never sees or copies a token. The plugin:

  * gives the add-provider dropdown a ``chatgpt`` entry (the dropdown is served
    from the cost-plugin registry);
  * declares the preset the form saves: ``type: chatgpt``, ``wire: codex_exec``,
    ``api_base: ""`` (by design — nothing is fetched over HTTP by LCP);
  * answers "Test connection" from the binary + sign-in, not an HTTP probe;
  * leaves pricing undeclared: a flat subscription has no sourced per-token
    rate, so spend stays "not computable" instead of inventing a number.

Auth mode
---------
Subscription sign-in is the shipped mode. A provider of type ``chatgpt`` may
instead be an API-key provider (``type: openai`` with a real api_base and key)
— the switch is the provider row itself, not a flag inside the binary.

Loaded only when the operator turns the ``chatgpt`` vendor plugin on in
Settings, which also provisions the codex binary
(``src/api/tools/codex_cli.py``) into the data volume.
"""

from typing import Any, Optional

from ..logging_config import get_logger
from .base import CostPlugin, get_registry

logger = get_logger("lcp.cost.chatgpt_sub")

#: Models the preset pre-selects. Discovery is LIVE: ``discover_models_local``
#: asks codex's app-server (``model/list``) for the signed-in account's
#: catalogue, so this is only the snapshot used by the preset/fallback and is
#: refreshed from the live catalogue (observed 2026-12-20: gpt-6.3-astra,
#: gpt-6.2-astra, gpt-6.2-sol, gpt-6.1-terra, gpt-6.1-sol, gpt-6-astra,
#: gpt-6-sol, gpt-6-luna, gpt-5.6-luna).
_SUPPORTED_MODELS: list[str] = [
    "gpt-6.3-astra",
    "gpt-6.2-astra",
    "gpt-6.2-sol",
    "gpt-6.1-terra",
    "gpt-6.1-sol",
    "gpt-6-astra",
    "gpt-6-sol",
    "gpt-6-luna",
    "gpt-5.6-luna",
]


class ChatGptSubCostPlugin(CostPlugin):
    """Cost tracking + preset for a ChatGPT Plus/Pro consumer subscription."""

    @property
    def provider_name(self) -> str:
        return "chatgpt"

    def embedded_quota_markers(self) -> tuple[str, ...]:
        # Codex reports the plan's usage window as vendor prose in a failed
        # turn ("usage limit", "resets in ...") — documented here so a wording
        # change only touches this file.
        return (
            "usage limit",
            "rate limit",
            "rate_limit",
            "resets in",
            "try again in",
            "too many requests",
            "quota exceeded",
            "insufficient quota",
            "out of quota",
        )

    @property
    def preset(self) -> Optional[dict]:
        return {
            # No api_base: the binary runs locally and talks to OpenAI itself.
            "api_base": "",
            "models": self.get_supported_models(),
            "wire": "codex_exec",
            # The hard TYPE the form must select (spelled the same as the
            # gemini preset, which needed it for the same reason: an untyped
            # row took the HTTP Test path for a provider with no HTTP surface).
            "type": "chatgpt",
            # Automation is documented for codex (non-interactive mode), so a
            # chatgpt provider is NOT interactive-only by default.
            "interactive_only": False,
        }

    def get_supported_models(self) -> list[str]:
        return list(_SUPPORTED_MODELS)

    def discover_models_local(self) -> Optional[list[dict]]:
        """The live catalogue ``codex app-server`` reports for this sign-in.

        None → the caller falls back to ``get_supported_models()``; a
        signed-out provider must not be answered from the static list.
        """
        from ..tools import codex_identity
        ident = self._identity()
        if not ident:
            return None
        return codex_identity.models_for(ident)

    def get_pricing(self, model: str) -> Optional[dict]:
        """None: a flat subscription has no sourced per-token rate."""
        return None

    def calculate_cost(self, model: str, usage: dict) -> Optional[float]:
        """None: token counts do not price a flat subscription."""
        return None

    # ── engine binding (same contract as the gemini plugin) ────────────────

    def __init__(self, engine: Any = None) -> None:
        self._engine = engine

    def set_engine(self, engine: Any) -> None:
        self._engine = engine

    # ── surfaces the UI needs (no api_base exists) ─────────────────────────

    def supports_balance(self) -> bool:
        """A flat subscription exposes no credit balance to read."""
        return False

    def fetch_balance(self) -> Optional[dict]:
        return None

    def _identity(self) -> str:
        """Provider NAME this instance is bound to ("" = catalogue-level)."""
        name = (self.provider or "").strip()
        if not name:
            return ""
        if name != self.provider_name:
            return name
        # A configured provider may be named exactly like the vendor
        # ("chatgpt"): the registry's vendor-keyed entry then serves it because
        # add_bound cannot take the key. Tell that apart from the bare
        # catalogue entry by the credential home — created when the provider
        # row is saved, absent for a catalogue-only instance.
        try:
            from ..tools import codex_identity
            if codex_identity.home_for(name).exists():
                return name
        except Exception:  # noqa: BLE001 — unreadable home is catalogue-level
            pass
        return ""

    def probe_connection(self) -> dict:
        """'Test connection' for a subscription: binary + sign-in, no HTTP."""
        from ..tools import codex_cli, codex_identity

        ident = self._identity()
        st = codex_cli.status().as_dict()
        if not st.get("installed"):
            return {
                "ok": False,
                "error": ("codex is not installed — switch the chatgpt vendor "
                          "plugin on in Settings, then complete the ChatGPT "
                          "sign-in for this provider"),
            }
        if not ident:
            # Catalogue-level probe (no provider row bound): the download is
            # there, but sign-in is per provider — do not claim a sign-in that
            # was never verified.
            return {
                "ok": False,
                "error": ("sign-in is per provider — save the chatgpt provider "
                          "row, then Test from its card"),
                "installed": True,
                "version": st.get("version") or "",
            }
        st = codex_identity.status_for(ident)
        signed = codex_identity.signed_in(ident, force=True)
        if not signed:
            return {
                "ok": False,
                "error": ("not signed in — start the device sign-in for this "
                          "provider and approve it in a browser"),
            }
        return {
            "ok": True,
            "model": "codex (subscription, no HTTP probe)",
            "identity": ident or "shared",
            "version": st.get("version") or "",
        }


# ── Auto-register ──────────────────────────────────────────────────────────
_registry = get_registry()
_registry.register(ChatGptSubCostPlugin())
