"""A provider's own settings must reach the wire — the chain step does not carry them.

``try_chain`` builds each attempt as ``{**step, "base_url": ...}``: a CHAIN STEP,
which holds only ``{provider, model, base_url, first_byte_timeout}``. Provider-row
settings (``wire``, ``interactive_only``, ``read_timeout_s``) are therefore absent
unless read from ``config.providers[name]``.

``read_timeout_s`` already documents this trap and solves it with a second lookup.
``wire`` did not: a Gemini provider stored ``"wire": "agy_acp"``, the pipeline took
the OpenAI default, and the first turn went to ``urllib`` with an empty api_base —
``ValueError: unknown url type: '/chat/completions'`` — i.e. a 500 with no hint of
the cause. Measured on the live prod container 2026-12-01 immediately after this
provider was created through the API.
"""

from types import SimpleNamespace

from src.api.request_pipeline import (
    AGY_ACP_WIRE,
    ANTHROPIC_WIRE,
    OPENAI_WIRE,
    _provider_row,
    _select_wire_format,
)

STEP = {"provider": "gemini-sub", "model": "gemini-4-neon",
        "base_url": "", "first_byte_timeout": None}


def _config(providers):
    return SimpleNamespace(providers=providers, raw={"providers": providers})


class TestProviderRowIsVisibleToWireSelection:
    def test_wire_on_the_provider_row_is_honoured(self):
        cfg = _config({"gemini-sub": {"api_base": "", "wire": "agy_acp"}})
        assert _select_wire_format(dict(STEP), {"model": "gemini-4-neon"}, cfg) \
            == AGY_ACP_WIRE

    def test_a_step_level_wire_still_wins(self):
        cfg = _config({"gemini-sub": {"wire": "agy_acp"}})
        step = dict(STEP, wire="openai")
        assert _select_wire_format(step, {"model": "gemini-4-neon"}, cfg) == OPENAI_WIRE

    def test_no_provider_row_keeps_the_old_behaviour(self):
        cfg = _config({})
        assert _select_wire_format(dict(STEP), {"model": "gpt-5.6-luna"}, cfg) \
            == OPENAI_WIRE
        assert _select_wire_format(dict(STEP), {"model": "claude-opus-4-9"}, cfg) \
            == ANTHROPIC_WIRE

    def test_reading_the_row_survives_a_config_without_providers(self):
        assert _provider_row(dict(STEP), SimpleNamespace()) == {}
        assert _provider_row(dict(STEP), None) == {}


class TestTheGateValueAlsoComesFromTheRow:
    def test_interactive_only_is_merged_under_the_step_for_the_executor(self):
        """forward_agy_acp reads interactive_only off the dict it is handed."""
        cfg = _config({"gemini-sub": {"wire": "agy_acp", "interactive_only": False}})
        merged = {**_provider_row(dict(STEP), cfg), **dict(STEP)}
        assert merged["interactive_only"] is False
        # and the step still wins on the fields the chain owns
        assert merged["model"] == "gemini-4-neon"
