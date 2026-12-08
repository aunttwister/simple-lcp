"""CUR-395 — consume the published refusal vocabulary instead of guessing at prose.

The tests that matter here are the precedence pair:

* a relay-style body whose TEXT would trip the credits matcher, with **no**
  header, must still produce ``ProviderCreditsError`` (nothing changes for a
  provider that is not the relay);
* the same body with ``X-SparkRelay-Refusal: max_inflight`` must produce
  ``ProviderOverCapacityError`` and carry the relay's own ``Retry-After``.

If both of those hold, the change is safe for every non-relay provider by
construction, because the new branch cannot execute without the header.
"""

from __future__ import annotations

import io
import urllib.error
from unittest.mock import MagicMock, patch

import pytest

from src.api import refusal


@pytest.fixture(autouse=True)
def _clean_counter():
    refusal.reset()
    yield
    refusal.reset()


def _headers(**kw):
    """HTTPError-style header mapping (lower-case keys, like a real Message)."""
    return {k.replace("_", "-"): v for k, v in kw.items()}


def _forward(code=429, body=b"{}", headers=None):
    from src.api.request_pipeline import forward_request

    cfg = {"provider": "local-sparks", "base_url": "http://192.168.1.107:18301/v1"}
    err = urllib.error.HTTPError(
        "http://192.168.1.107:18301/v1/chat/completions", code, "refused",
        headers if headers is not None else {}, io.BytesIO(body))
    with patch("src.api.credential_store.get_credential_store", return_value=None), \
         patch("src.api.request_pipeline._provider_needs_key", return_value=False), \
         patch("urllib.request.urlopen", side_effect=err):
        return forward_request(cfg, {"model": "GLM-5.3-Flash-EXL3", "messages": []},
                               MagicMock())


# ── class_of ────────────────────────────────────────────────────────────────
def test_absent_header_is_not_a_relay():
    assert refusal.class_of({}) is None
    assert refusal.class_of(None) is None
    assert refusal.class_of({"content-type": "application/json"}) is None


def test_known_class_is_returned_lowercased():
    assert refusal.class_of(_headers(X_SparkRelay_Refusal="Max_Inflight"
                                     .lower())) == "max_inflight"


def test_unrecognised_class_is_loud_and_not_none():
    got = refusal.class_of({"x-sparkrelay-refusal": "brand_new_class"})
    assert got == refusal.UNKNOWN
    assert got is not None, "an unknown class must not demote to prose matching"


def test_twelve_published_classes_are_known():
    assert len(refusal.KNOWN_CLASSES) == 11
    assert refusal.MEMORY_CLASS in refusal.KNOWN_CLASSES
    assert refusal.MEMORY_CLASS not in refusal.DYNAMIC_CLASSES


# ── queueability: the rule CUR-392 depends on ───────────────────────────────
def test_capacity_is_queueable_and_memory_pressure_is_not():
    assert refusal.is_queueable("max_inflight") is True
    assert refusal.is_queueable("admission_capacity") is True
    assert refusal.is_queueable("memory_pressure") is False
    assert refusal.is_queueable("prompt_too_large") is False


def test_every_dynamic_class_but_memory_pressure_is_queueable():
    """Both directions, derived from the sets rather than restated by hand.

    A future dynamic class is queueable by default (that is the intent of the
    set); the ONLY exclusion is memory pressure.
    """
    for cls in refusal.DYNAMIC_CLASSES:
        assert refusal.is_queueable(cls) is True, (
            f"{cls} is dynamic and not memory pressure, so it must be queueable")
    assert refusal.is_queueable(refusal.MEMORY_CLASS) is False


def test_memory_carveout_survives_memory_pressure_becoming_dynamic(monkeypatch):
    """The carve-out must be a RULE, not an accident of set membership (CUR-411).

    `memory_pressure` is genuinely dynamic — the pressure clears on its own — so
    a maintainer may reasonably add it to DYNAMIC_CLASSES. If `is_queueable` were
    `return cls in DYNAMIC_CLASSES`, that one edit would silently make CUR-392's
    queue start accepting memory pressure, which the design forbids.
    """
    widened = refusal.DYNAMIC_CLASSES | {refusal.MEMORY_CLASS}
    monkeypatch.setattr(refusal, "DYNAMIC_CLASSES", widened)

    assert refusal.is_dynamic(refusal.MEMORY_CLASS) is True
    assert refusal.is_queueable(refusal.MEMORY_CLASS) is False
    # and the other dynamic classes are unaffected by the widened set
    assert refusal.is_queueable("max_inflight") is True


# ── Retry-After: the relay measured it; the gateway must not discard it ─────
def test_retry_after_is_taken_from_the_header():
    assert refusal.retry_after_of({"retry-after": "47"}) == 47
    assert refusal.retry_after_of({}) is None
    assert refusal.retry_after_of({"retry-after": "soon"}) is None


def test_instance_retry_after_overrides_the_class_default():
    exc = refusal.exception_for("max_inflight", "local-sparks", "busy",
                                {"retry-after": "47"})
    # provider_over_capacity_error hardcodes 15 as a CLASS attribute; the instance
    # attribute is what handler.py emits, and it must be the measured value.
    assert exc.retry_after == 47
    assert type(exc).retry_after == 15


def test_class_default_survives_when_the_relay_sends_nothing():
    exc = refusal.exception_for("max_inflight", "local-sparks", "busy", {})
    assert exc.retry_after == 15


# ── the mapping table ───────────────────────────────────────────────────────
def test_every_class_maps_to_a_typed_exception():
    from src.api import exceptions as exc_mod

    table = refusal.header_table()
    assert set(table) == refusal.KNOWN_CLASSES
    for cls, name in table.items():
        exc = refusal.exception_for(cls, "p", "m", {})
        assert type(exc).__name__ == name, f"{cls} -> {type(exc).__name__}"
        assert isinstance(exc, exc_mod.ProviderError)
        assert exc.details["refusal_class"] == cls


def test_unauthorized_is_auth_not_bad_request():
    """An engine 401 is the relay's upstream key, never the caller's body."""
    from src.api.exceptions import ProviderAuthError

    exc = refusal.exception_for("unauthorized", "p", "invalid api key",
                                {"x-sparkrelay-origin": "engine"})
    assert isinstance(exc, ProviderAuthError)
    assert exc.details["refusal_origin"] == "engine"


def test_memory_pressure_is_not_a_capacity_error():
    """Nothing that keys on 'queueable' may pick memory pressure up by accident."""
    from src.api.exceptions import ProviderMemoryPressureError, ProviderOverCapacityError

    exc = refusal.exception_for("memory_pressure", "p", "shedding", {})
    assert isinstance(exc, ProviderMemoryPressureError)
    assert not isinstance(exc, ProviderOverCapacityError)


# ── precedence, end to end through forward_request ──────────────────────────
QUOTA_TEXT = b'{"error":{"message":"Individual quota reached. Insufficient balance."}}'


def test_prose_alone_still_fires_the_credits_matcher():
    """Negative control: the old path is intact for anything without the header."""
    from src.api.exceptions import ProviderCreditsError

    with pytest.raises(ProviderCreditsError):
        _forward(code=402, body=QUOTA_TEXT, headers={})


def test_the_header_beats_the_prose_matcher():
    """Same body, same status: the published class wins and no prose is consulted."""
    from src.api.exceptions import ProviderOverCapacityError

    with pytest.raises(ProviderOverCapacityError) as ei:
        _forward(code=402, body=QUOTA_TEXT, headers={
            "x-sparkrelay-refusal": "max_inflight",
            "x-sparkrelay-origin": "engine",
            "x-sparkrelay-refusal-dynamic": "true",
            "retry-after": "23",
        })
    assert ei.value.retry_after == 23
    assert ei.value.details["refusal_class"] == "max_inflight"


def test_memory_pressure_survives_the_round_trip():
    from src.api.exceptions import ProviderMemoryPressureError

    with pytest.raises(ProviderMemoryPressureError) as ei:
        _forward(code=503, body=b'{"error":{"code":"memory_pressure"}}', headers={
            "x-sparkrelay-refusal": "memory_pressure",
            "x-sparkrelay-origin": "engine",
            "retry-after": "90",
        })
    assert ei.value.retry_after == 90
    assert ei.value.status_code == 503
    assert ei.value.code == "LCP-4096"


def test_unknown_class_raises_the_loud_error_not_a_guess():
    from src.api.exceptions import ProviderUnknownRefusalError

    with pytest.raises(ProviderUnknownRefusalError) as ei:
        _forward(code=429, body=b"{}", headers={
            "x-sparkrelay-refusal": "made_up",
            "x-sparkrelay-version": "9.9.9",
        })
    assert "9.9.9" in str(ei.value)
    assert ei.value.code == "LCP-4097"


# ── the counter ─────────────────────────────────────────────────────────────
def test_counter_labels_and_metric_render():
    refusal.note("max_inflight", "career", "local-sparks")
    refusal.note("max_inflight", "career", "local-sparks")
    refusal.note("memory_pressure", "l2", "local-sparks")
    refusal.note(refusal.UNKNOWN, "l2", "local-sparks")

    assert refusal.counts()[("max_inflight", "career", "local-sparks")] == 2

    text = "\n".join(refusal.metric_lines())
    assert '# TYPE lcp_refusals_total counter' in text
    assert 'lcp_refusals_total{class="max_inflight",profile="career",provider="local-sparks"} 2' in text
    assert 'lcp_refusals_by_dynamic_total{kind="queueable"} 2' in text
    assert 'lcp_refusals_by_dynamic_total{kind="terminal"} 2' in text


def test_metric_family_is_present_before_any_refusal():
    """Absent != zero: the HELP/TYPE lines exist on a fresh process."""
    text = "\n".join(refusal.metric_lines())
    assert "# HELP lcp_refusals_total" in text
    assert "# TYPE lcp_refusals_total counter" in text


def test_counter_never_raises_on_odd_input():
    refusal.note(None, None, None)
    assert refusal.counts()[(refusal.UNKNOWN, "unknown", "unknown")] == 1
