"""An ACP provider legitimately declares no api_base — the validator must know that.

The Gemini subscription provider reaches Google through the vendor's own binary
over ACP/stdio. There is no HTTP hop, so ``api_base`` is empty ON PURPOSE.

``validate_gateway_config`` flagged every such chain as
``profile '<p>' chain step 0 has no base_url and provider '<p>' declares no
api_base`` — a warning on every boot of the live gateway (seen 2026-12-01 right
after the provider was created), which reads as a misconfiguration and trains the
operator to ignore the check.
"""

from src.api.config import validate_gateway_config


def _raw(provider_extra):
    return {
        "providers": {"gemini-sub": {"api_base": "", "models": ["gemini-4-neon"],
                                     **provider_extra}},
        "profiles": {"agy": {"chain": [{"provider": "gemini-sub",
                                        "model": "gemini-4-neon"}]}},
    }


def test_an_acp_provider_is_not_reported_as_missing_an_api_base():
    problems = validate_gateway_config(_raw({"wire": "agy_acp"}))
    assert not [p for p in problems if "declares no api_base" in p], problems


def test_a_plain_provider_with_no_api_base_is_still_reported():
    """The exemption must stay narrow — this is the check that catches a real typo."""
    problems = validate_gateway_config(_raw({}))
    assert any("declares no api_base" in p for p in problems), problems
