"""Provider Health must not be blind to a stdio-wire (agy_acp) subscription provider.

Reported by the operator 2026-12-01: "gemini neon is not being recorded in provider
health, says it has no data". Two independent defects, both in the health prober:

1. ``_targets_from_config`` skipped any provider with an empty ``api_base``. A
   subscription provider is api_base-LESS **on purpose** (it owns its sign-in and
   is spawned over stdio, so no HTTP hop exists) — so the prober never built a
   target for gemini-sub and the panel had nothing to show. The only row that
   existed was a single failure left behind by an earlier real attempt.
2. There was no skip rule for a stdio wire. Once the target exists, the prober
   must NOT invent an HTTP verdict for it (probing would spawn the vendor binary
   and burn a subscription turn every interval), and it must NOT paint it green
   from a probe that never ran.

These tests pin both: the pair becomes VISIBLE, and its reason is honest.
"""
from __future__ import annotations

import types

import pytest

from src.api.health_prober import HealthProber, _targets_from_config


def _cfg(providers, profiles):
    return types.SimpleNamespace(providers=providers, profiles=profiles)


def test_acp_provider_with_empty_api_base_is_still_a_target():
    """The reported bug: gemini-sub never appeared because api_base is ''."""
    cfg = _cfg(
        providers={
            "gemini-sub": {"api_base": "", "wire": "agy_acp",
                           "interactive_only": True,
                           "models": ["gemini-4-neon", "gemini-4-carbon"]},
        },
        profiles={"l2": {"chain": [{"provider": "gemini-sub", "model": "gemini-4-neon"}]}},
    )
    targets = _targets_from_config(cfg)
    assert len(targets) == 1, "an acp provider must yield a target, not be skipped"
    t = targets[0]
    assert t["provider"] == "gemini-sub"
    assert t["profile"] == "l2"
    assert t["base_url"] == ""
    assert t["wire"] == "agy_acp"
    assert t["model"] == "gemini-4-neon"


def test_http_provider_with_empty_api_base_is_still_skipped():
    """A non-ACP provider with no base is a genuinely unusable chain step.

    Making the ACP case visible must not start emitting phantom targets for
    ordinary providers that simply have no endpoint configured.
    """
    cfg = _cfg(
        providers={"mystery": {"api_base": ""}},
        profiles={"l2": {"chain": [{"provider": "mystery", "model": "x"}]}},
    )
    assert _targets_from_config(cfg) == []


def test_step_base_url_override_wins_for_http_provider():
    """Regression guard on the pre-existing resolution order."""
    cfg = _cfg(
        providers={"openrouter": {"api_base": "https://ignored.example/v1"}},
        profiles={"l2": {"chain": [{"provider": "openrouter", "model": "m",
                                    "base_url": "https://step.example/v1/"}]}},
    )
    t = _targets_from_config(cfg)[0]
    assert t["base_url"] == "https://step.example/v1"  # rstrip("/") still applies


def test_step_naming_undeclared_provider_is_ignored():
    cfg = _cfg(providers={}, profiles={"l2": {"chain": [{"provider": "ghost"}]}})
    assert _targets_from_config(cfg) == []


def _prober():
    return HealthProber(_cfg({}, {}), settings=None, breaker=None, credential_store=None)


def test_acp_target_is_not_http_probed_and_gives_a_reason():
    """No synthetic probe, no fake green — an explicit, honest skip reason."""
    p = _prober()
    reason = p._skip_reason({"provider": "gemini-sub", "base_url": "", "profile": "l2",
                             "model": "gemini-4-neon", "wire": "agy_acp"})
    assert "agy_acp" in reason
    assert "not HTTP-probeable" in reason
    # and it must be a SKIP, not an empty string (empty string means "probe it")
    assert reason != ""


def test_skip_reason_precedes_the_no_breaker_branch():
    """The stdio rule must fire even when no breaker is wired.

    Order matters: with breaker=None the old code returned "no circuit breaker"
    first, which would have described the wrong problem for an acp pair.
    """
    p = _prober()  # breaker is None
    reason = p._skip_reason({"provider": "gemini-sub", "base_url": "", "profile": "l2",
                             "wire": "agy_acp"})
    assert "no circuit breaker" not in reason
    assert "agy_acp" in reason


def test_http_target_with_breaker_absent_still_reports_no_breaker():
    """Negative control: an ordinary HTTP pair keeps its original reason."""
    p = _prober()
    reason = p._skip_reason({"provider": "deepseek",
                             "base_url": "https://api.deepseek.com/v1",
                             "profile": "l2", "wire": ""})
    assert reason == "no circuit breaker"


def test_probe_cycle_records_the_acp_pair_as_skipped_not_failed():
    """End to end through _cycle: visible in `skipped`, never in `results` as ok/fail.

    This is what makes the panel able to say "nothing to probe" instead of
    "no data at all", and it must never call record_failure for such a pair.
    """
    cfg = _cfg(
        providers={"gemini-sub": {"api_base": "", "wire": "agy_acp"}},
        profiles={"l2": {"chain": [{"provider": "gemini-sub", "model": "gemini-4-neon"}]}},
    )
    p = HealthProber(cfg, settings=None, breaker=None, credential_store=None)
    out = p._cycle(force=True)
    assert len(out) == 1
    assert "skipped" in out[0]
    assert "agy_acp" in out[0]["skipped"]
    # the pair is now tracked, which is the whole point of the bug report
    assert p.status()["tracked"] == 1
    assert p.status()["skipped"].get("gemini-sub//l2")
