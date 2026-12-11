"""Tests for the Gemini API (API-key) cost plugin.

The distinction this file protects: ``gemini_api`` is an HTTP vendor billed per
token through a Google AI Studio key, and ``gemini`` is a consumer subscription
served by the ``agy`` binary. Conflating them either invents a per-token price
for a subscription (which has none) or leaves a billed vendor unpriced.

Rates are asserted against the values transcribed from
https://ai.google.dev/gemini-api/docs/pricing on 2026-12-05 so that a silent
edit to the table — the failure mode that corrupts the Spend page rather than
raising — shows up as a test failure.
"""

from src.api.cost_plugins.gemini_api import GeminiApiCostPlugin, _PRICING


class TestGeminiApiPreset:
    def setup_method(self):
        self.plugin = GeminiApiCostPlugin()

    def test_provider_name_is_the_api_type_not_the_subscription(self):
        assert self.plugin.provider_name == "gemini_api"

    def test_preset_declares_its_own_type(self):
        # A preset without a type saves an untyped provider row, and an untyped
        # row then takes whichever wire its name happens to suggest.
        preset = self.plugin.preset or {}
        assert preset.get("type") == "gemini_api"

    def test_preset_points_at_the_openai_compatible_surface(self):
        # The trailing path is what the OpenAI SDK appends /chat/completions to,
        # so it is stored without that suffix and without a trailing slash.
        preset = self.plugin.preset or {}
        assert preset.get("api_base") == (
            "https://generativelanguage.googleapis.com/v1beta/openai"
        )
        assert not preset["api_base"].endswith("/")

    def test_preset_models_are_priced(self):
        # The preset is a starting catalogue the operator can replace with
        # "Discover models"; every model it advertises must carry a rate, but a
        # priced model may legitimately sit outside it (argon) because the
        # preset only lists what the author could confirm was reachable.
        preset = self.plugin.preset or {}
        assert set(preset.get("models") or []) <= set(_PRICING)
        assert set(preset.get("models") or []) == {
            "gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen", "gemini-3.8-flash",
        }


class TestGeminiApiPricing:
    def setup_method(self):
        self.plugin = GeminiApiCostPlugin()

    def test_every_preset_model_is_priced(self):
        preset = self.plugin.preset or {}
        for model in preset.get("models") or []:
            assert self.plugin.get_pricing(model) is not None, f"{model} is unpriced"

    def test_rates_match_the_published_price_list(self):
        # Transcribed 2026-12-05, Standard tier. USD per 1M tokens.
        assert self.plugin.get_pricing("gemini-4-neon") == {
            "cache_hit": 0.15, "cache_miss": 3.00, "output": 15.00,
        }
        assert self.plugin.get_pricing("gemini-4-carbon") == {
            "cache_hit": 0.20, "cache_miss": 4.00, "output": 20.00,
        }
        assert self.plugin.get_pricing("gemini-4-argon") == {
            "cache_hit": 0.20, "cache_miss": 4.00, "output": 20.00,
        }
        assert self.plugin.get_pricing("gemini-4-hydrogen") == {
            "cache_hit": 0.075, "cache_miss": 1.50, "output": 7.50,
        }
        # Promotional rate through 2026-12-31; doubles 2027-01-01.
        assert self.plugin.get_pricing("gemini-3.8-flash") == {
            "cache_hit": 0.075, "cache_miss": 0.75, "output": 3.75,
        }

    def test_unknown_model_has_no_pricing(self):
        # A miss must stay a miss: None makes the Spend page show usage with no
        # cost figure, which is honest. A fabricated rate would not be.
        assert self.plugin.get_pricing("gemini-9-imaginary") is None

    def test_cost_of_one_million_mixed_tokens(self):
        # 1M prompt tokens, half of them served from the implicit cache, plus
        # 1M output tokens → 0.5*0.15 + 0.5*3.00 + 1*15.00.
        usage = {
            "prompt_tokens": 1_000_000,
            "prompt_cache_hit_tokens": 500_000,
            "completion_tokens": 1_000_000,
        }
        assert self.plugin.calculate_cost("gemini-4-neon", usage) == (
            500_000 / 1_000_000 * 0.15
            + 500_000 / 1_000_000 * 3.00
            + 1_000_000 / 1_000_000 * 15.00
        )

    def test_cost_is_none_for_an_unpriced_model(self):
        assert self.plugin.calculate_cost(
            "gemini-9-imaginary", {"prompt_tokens": 10, "completion_tokens": 10}
        ) is None

    def test_zero_usage_costs_nothing(self):
        assert self.plugin.calculate_cost("gemini-4-carbon", {}) == 0.0
