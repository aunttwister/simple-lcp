"""Cost tracking plugin for the Gemini API — Google's API-KEY surface.

This is the sibling of :mod:`gemini_sub`, and the distinction is the whole point
of the type:

* ``gemini`` (subscription) — a Google ACCOUNT signed in through the ``agy``
  binary over stdio ACP. No HTTP endpoint, no key, no per-token price; quota is
  the consumer plan. ``type = "gemini"``, ``wire = "agy_acp"``.
* ``gemini_api`` (this module) — a Google AI Studio API KEY against
  ``generativelanguage.googleapis.com``. A normal HTTP vendor: an ``api_base``,
  a stored key, per-token pricing and a ``/models`` catalogue.

They must never be conflated. Before this module existed LCP had no way to reach
Gemini with a key at all (``grep generativelanguage|v1beta src/`` found nothing),
so every Gemini provider had to be a subscription even when the operator had a
key in hand.

Wire: Google publishes an OpenAI-compatible surface for the Gemini API, so this
vendor rides the EXISTING ``openai`` wire with a bearer key — it deliberately
does not define a new wire module, and it must never be added to the
``codeassist|code_assist|…|gemini`` tuple in ``request_pipeline._select_wire_format``
(that tuple names subscription wires and references an undefined
``CODEASSIST_WIRE``).
"""

from typing import Optional

from .base import CostPlugin, get_registry

#: OpenAI-compatible surface of the Gemini API. The trailing path is what the
#: OpenAI SDKs append ``/chat/completions`` to, so it is stored WITHOUT that
#: suffix and WITHOUT a trailing slash, matching every other preset in LCP.
_API_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"

#: Model ids the Gemini API serves. Declared here so the quick-add preset is
#: usable before a key is entered; "Discover models" replaces this list with the
#: account's real catalogue once a key is stored.
_SUPPORTED_MODELS = [
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
]

# Per-1M-token rates, USD. Gemini prices input in two tiers (<=200k and >200k
# prompt tokens); the paid tier is the one modelled, and ``cache_hit`` is the
# implicit-cache read rate. Kept EMPTY on purpose: a rate that is not sourced
# from the published price list must not be invented here, because a wrong
# number silently corrupts the Spend page rather than failing loudly. Populate
# per model when the list has been read and cited; until then
# ``get_pricing`` returns None and the Spend page shows the provider's usage
# WITHOUT a cost figure, which is the honest answer.
_PRICING: dict[str, dict[str, float]] = {}


class GeminiApiCostPlugin(CostPlugin):
    """Cost tracking for the Gemini API (API key, HTTP)."""

    @property
    def provider_name(self) -> str:
        return "gemini_api"

    @property
    def preset(self) -> Optional[dict]:
        return {
            "api_base": _API_BASE,
            "models": self.get_supported_models(),
            # The type the form must select. Same reason as gemini_sub's: a
            # preset without a type saves an untyped row, and an untyped row
            # then takes whichever wire its name happens to suggest.
            "type": "gemini_api",
        }

    def get_supported_models(self) -> list[str]:
        return list(_SUPPORTED_MODELS)

    def get_pricing(self, model: str) -> Optional[dict]:
        """Rates for *model*, or None when the rate is not sourced (see _PRICING)."""
        return _PRICING.get(model)

    def calculate_cost(self, model: str, usage: dict) -> Optional[float]:
        pricing = _PRICING.get(model)
        if pricing is None:
            return None
        cache_hit = usage.get("prompt_cache_hit_tokens", 0)
        cache_miss = usage.get("prompt_cache_miss_tokens",
                               max(0, usage.get("prompt_tokens", 0) - cache_hit))
        output = usage.get("completion_tokens", 0)
        return (
            (cache_hit / 1_000_000) * pricing["cache_hit"]
            + (cache_miss / 1_000_000) * pricing["cache_miss"]
            + (output / 1_000_000) * pricing["output"]
        )


# ── Auto-register ──────────────────────────────────────────────────────────
_registry = get_registry()
_registry.register(GeminiApiCostPlugin())
