"""Provider Health must SHOW a stdio-wire pair, honestly.

The first fix made the prober build a target for an api_base-less subscription
provider. That was necessary but not sufficient: the panel endpoint
(/api/providers/health) built its rows only from the circuit breaker, so a pair
that is deliberately never probed still rendered as "no data" — the exact
symptom reported. These tests pin the second half: a skipped pair has to reach
the payload as an assessed verdict, not as an absence.
"""

import pytest

from src.api.health_prober import HealthProber


class _FakeBreaker:
    """No stored health; a read must not create rows."""

    def __init__(self):
        self.created = []

    def peek(self, provider, base_url, profile):
        # A real breaker returns a state dict, never None; the prober reads keys
        # off it (manual_override, status, ...). Returning None here would make
        # the test double weaker than the code it stands in for.
        return {"status": "healthy", "manual_override": None,
                "consecutive_failures": 0, "last_success": None,
                "last_failure": None}

    def get_health(self, provider, base_url, profile):
        self.created.append((provider, base_url, profile))
        return {"status": "healthy", "manual_override": None,
                "consecutive_failures": 0, "last_success": None,
                "last_failure": None}

    def get_all_health(self):
        return {}


def _prober_with_skips():
    cfg = {
        "providers": {
            "gemini-sub": {"wire": "agy_acp", "api_base": ""},
        },
        "profiles": {"l2": {"chain": [{"provider": "gemini-sub", "model": "gemini-4-neon"}]}},
    }

    class _Cfg:
        providers = cfg["providers"]
        profiles = cfg["profiles"]

    p = HealthProber(_Cfg(), None, _FakeBreaker(), None)
    p._cycle(force=True)
    return p


def test_a_skipped_pair_is_exposed_for_reading():
    p = _prober_with_skips()
    skips = p.skipped_pairs()
    assert ("gemini-sub", "", "l2") in skips
    assert "stdio wire" in skips[("gemini-sub", "", "l2")]


def test_skipped_pairs_is_a_copy_so_a_reader_cannot_corrupt_state():
    p = _prober_with_skips()
    snap = p.skipped_pairs()
    snap.clear()
    # Mutating the returned dict must not empty the prober's own record.
    assert p.skipped_pairs(), "returned a live reference instead of a snapshot"


def test_an_http_pair_is_never_skipped_as_unprobeable():
    """Only a wire with no HTTP endpoint earns the stdio-wire verdict.

    An HTTP pair can still be skipped for an unrelated, transient reason (no
    credential store, breaker tripped, ...). What must never happen is an HTTP
    provider being labelled unprobeable — that would hide a real fault behind
    "cannot be monitored".
    """

    class _Cfg:
        providers = {"deepseek": {"api_base": "https://api.deepseek.com/v1"}}
        profiles = {"l2": {"chain": [{"provider": "deepseek", "model": "x"}]}}

    p = HealthProber(_Cfg(), None, _FakeBreaker(), None)
    p._cycle(force=True)
    reasons = list(p.skipped_pairs().values())
    assert not any("stdio wire" in r for r in reasons), reasons


def test_reading_skips_never_materialises_breaker_rows():
    """A read-only assessor must not write. get_health() creates entries."""
    breaker = _FakeBreaker()

    class _Cfg:
        providers = {"gemini-sub": {"wire": "agy_acp", "api_base": ""}}
        profiles = {"l2": {"chain": [{"provider": "gemini-sub", "model": "m"}]}}

    p = HealthProber(_Cfg(), None, breaker, None)
    p._cycle(force=True)
    p.skipped_pairs()
    assert breaker.created == [], "reading health created registry rows"
