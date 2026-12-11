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

# Per-1M-token rates, USD, per-1M as the vendor publishes them. ``cache_hit`` is
# the implicit-cache read rate (Gemini exposes no explicit-cache path on these
# models), ``cache_miss`` the uncached input rate, ``output`` includes thinking
# tokens.
#
# Source: https://ai.google.dev/gemini-api/docs/pricing — read and transcribed
# 2026-12-05, Standard (paid) tier. Nothing here may be added without re-reading
# that page: a wrong rate silently corrupts the Spend page instead of failing
# loudly, which is why this table was empty until the list was actually cited.
#
# Gemini prices some models in two input tiers (>200k prompt tokens costs more).
# These five are single-tier at this date, so one rate is the whole truth; a
# model that gains a second tier must not be squeezed into this shape.
#
# ``gemini-3.8-flash`` carries a promotional rate through 2026-12-31 that DOUBLES
# on 2027-01-01 (1.50 in / 7.50 out / 0.15 cache). The promotional rate is what
# bills today, so it is what is recorded — revisit this row at the turn of the
# year rather than letting the cost model drift 2x low.
_PRICING: dict[str, dict[str, float]] = {
    "gemini-4-neon": {"cache_hit": 0.15, "cache_miss": 3.00, "output": 15.00},
    "gemini-4-carbon": {"cache_hit": 0.20, "cache_miss": 4.00, "output": 20.00},
    "gemini-4-argon": {"cache_hit": 0.20, "cache_miss": 4.00, "output": 20.00},
    "gemini-4-hydrogen": {"cache_hit": 0.075, "cache_miss": 1.50, "output": 7.50},
    "gemini-3.8-flash": {"cache_hit": 0.075, "cache_miss": 0.75, "output": 3.75},
}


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
