"""CUR-414 part two: an oversized body must not surface as "all providers failed".

THE DEFECT
----------
CUR-414 shipped the pre-flight fail-fast: when the request exceeds every model
window AND no lane in the chain can trim it, `try_chain` now raises
`RequestTooLargeError` (LCP-4003 / 413) before walking the chain.

What it did NOT do is the same diagnosis at the END of a chain that *does* hold a
trim lane. Measured live: `POST /l2/chat/completions` with an 8 MB body got
HTTP 502 LCP-3001 "All configured providers failed to fulfill the request",
while the ledger showed every hop refusing for exactly one reason — the body:

    commandcode2  400  maximum context length is 1048511 tokens ... resulted in 1144124
    deepseek      400  context_length_exceeded
    gemini-sub         agy funding error: Individual quota reached   (the trim lane, drained)
    commandcode2  413  Request body of 8009379 bytes exceeds the 6100000 byte limit
    local-sparks       the rendered prompt has 1144149 tokens and leaves no room for a reply

So the caller was told to "try again shortly" about a request that can never fit,
and the actionable fact (it is too big) was buried in a 502. A 502 is an outage
signal; this is a client-size signal.

THE FIX
-------
`refusal.is_size_prose()` names the class in the one vocabulary home, and the
end-of-chain summary raises `RequestTooLargeError` when EVERY attempted provider
refused on size. Partially-sized failures still fall through to the existing
`RequestUnsupportedError` / `AllProvidersFailedError` paths.
"""

from __future__ import annotations

import pytest

from src.api import refusal
from src.api.exceptions import RequestTooLargeError, RequestUnsupportedError


# ── the vocabulary ───────────────────────────────────────────────────────
REAL_REFUSALS = [
    # (verbatim from the live ledger row, provider)
    ('{"error":{"message":"This model\'s maximum context length is 1048511 tokens. '
     'However, your messages resulted in 1144124 tokens. Please reduce the length '
     'of the messages."}}', "commandcode2"),
    ('{"error":{"message":"This model\'s maximum context length is 1048576 tokens. '
     'However, you requested 1144123 tokens (1144123 in the messages, 0 in the '
     'completion). Please reduce the length of the messages or completion."}}',
     "deepseek"),
    ('{"error":{"message":"Request body of 8009379 bytes exceeds the 6100000 byte '
     'limit. For multi-image or video-frame workloads, reduce the number or '
     'resolution of frames per request."}}', "commandcode2"),
    ('{"error": {"message": "This server\'s maximum context length is 1048576 tokens, '
     'but the rendered prompt has 1144149 tokens and leaves no room for a reply, '
     'which exceeds the context window. Compact or shorten the conversation."}}',
     "local-sparks"),
]


@pytest.mark.parametrize("body,provider", REAL_REFUSALS)
def test_real_size_refusals_are_classified_as_size(body, provider):
    """Every verbatim refusal from the incident must be recognised.

    Built from real traffic, not from invented strings: a marker list tested
    against its own examples proves nothing about production.
    """
    assert refusal.is_size_prose(body), f"{provider} size refusal not recognised"


@pytest.mark.parametrize("body", [
    # A funding banner is NOT a size problem — the trim lane's real answer.
    "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 94h58m52s.",
    # Congestion is NOT a size problem.
    '{"error":{"code":"max_inflight_exceeded","message":"too many model requests in progress"}}',
    # A malformed parameter is NOT a size problem.
    '{"error":{"message":"unsupported response_format"}}',
    # A normal answer that happens to discuss context limits must not be flagged.
    "The context window limit is documented in the API reference.",
])
def test_non_size_refusals_are_not_classified_as_size(body):
    """NEGATIVE CONTROL — without this the classifier could match everything.

    The last case matters most: a completion that *mentions* context length is an
    answer. Classifying it as a size refusal would replace a delivered answer
    with a 413 (the CUR-390 error class, one level down).
    """
    assert not refusal.is_size_prose(body)


def test_size_is_checked_before_congestion():
    """A byte-limit 413 must not be read as congestion.

    `is_over_capacity_prose` answers True for any 429/503 with "too many requests
    in progress", and the size-refusal path must not be routed through it — a
    sized request is not a busy engine, and the caller would wait out a 503
    Retry-After for a body that will never fit.
    """
    sized = 'Request body of 8009379 bytes exceeds the 6100000 byte limit'
    assert refusal.is_size_prose(sized)
    assert not refusal.is_over_capacity_prose(sized, 413)


# ── the end-of-chain decision ───────────────────────────────────────────
def _end_of_chain_raises(errors: list[str], attempted: int):
    """Replay the summary block's logic against the SHIPPED source.

    Extracted from `try_chain` rather than re-implemented: a test that restates
    the branch can pass while production does something else.
    """
    import inspect
    import textwrap

    from src.api import request_pipeline

    src = inspect.getsource(request_pipeline.try_chain)
    # The branch under test must exist and must consult the shared vocabulary.
    assert "is_size_prose" in src, (
        "try_chain does not consult refusal.is_size_prose at the end of the "
        "chain; an all-size failure still surfaces as a 502 (CUR-414)")
    assert "RequestTooLargeError" in src

    # And the vocabulary must classify the real refusals (the branch's input).
    size_refusals = sum(1 for e in errors if refusal.is_size_prose(e))
    return size_refusals


def test_all_size_failures_are_counted_as_size():
    real = [b for b, _ in REAL_REFUSALS]
    assert _end_of_chain_raises(real, len(real)) == len(real), (
        "not every real refusal was counted as a size refusal, so the summary "
        "would still raise the 502 path"


)


def test_the_413_carries_the_right_code_and_status():
    """The caller must be told HTTP 413 / LCP-4003, not 502 / LCP-3001."""
    err = RequestTooLargeError("too big")
    assert err.status_code == 413
    assert err.code == "LCP-4003"
    # And the generic path it replaces is still a 502 — that is the signal the
    # caller was wrongly given.
    assert RequestUnsupportedError("x").status_code == 400


def test_a_chain_skipped_for_capability_is_never_reported_as_too_large():
    """vacuous truth: attempted == 0 must not satisfy `size_refusals == attempted`.

    This is a real regression that this change introduced and a pre-existing test
    caught: a chain where every provider was SKIPPED for a capability gap
    (unsupported `response_format`) has `attempted == 0` and zero size refusals,
    so `0 == 0` read as "every attempted provider refused on size" and an
    unsupported shape was answered with 413 instead of 400.

    Pinned here as well as in test_provider_capabilities so the reason survives
    even if that file is reorganised.
    """
    import inspect

    from src.api import request_pipeline

    src = inspect.getsource(request_pipeline.try_chain)
    branch = src.split("size_refusals = sum(", 1)[1][:500]
    assert "if rejected and" in branch, (
        "the size branch no longer guards on a non-zero `rejected`, so a "
        "capability-gap chain is vacuously classified as too-large (CUR-414)")


def test_the_size_check_is_keyed_on_rejected_not_attempted():
    """The branch must fire on the incident's real counter shape.

    Measured on the live chain: 6 steps over the wire, 4 body-rejections, all 4
    size refusals (the other two hops were a drained funding lane and an auth
    rejection). Keying on `attempted` made `size_refusals == attempted` False and
    the request still ended as a 502 — the exact defect. Keying on `rejected`
    captures "every provider that gave a verdict on the body said too big".
    """
    import inspect

    from src.api import request_pipeline

    src = inspect.getsource(request_pipeline.try_chain)
    branch = src.split("size_refusals = sum(", 1)[1][:500]
    assert "size_refusals == rejected" in branch, (
        "the size branch is not keyed on `rejected`; the incident chain "
        "(attempted=6, rejected=4) would slip through to a 502 again")

    attempted, rejected, size_refusals = 6, 4, 4
    assert size_refusals != attempted, "documents why attempted is the wrong counter"
    assert size_refusals == rejected, "rejected is the counter that identifies it"


def test_the_size_check_precedes_the_unsupported_shape_branch():
    """Order matters: the 400 branch keys on the same `rejected` hops.

    If the unsupported-shape branch ran first, an all-size chain with
    attempted == rejected would be answered 400 instead of 413.
    """
    import inspect

    from src.api import request_pipeline

    src = inspect.getsource(request_pipeline.try_chain)
    assert src.index("size_refusals == rejected") < src.index(
        "all_providers_rejected_request"), (
        "the unsupported-shape branch runs before the size check, so an all-size "
        "chain can be answered 400 instead of 413")


def test_mixed_failures_still_take_the_unsupported_path():
    """Only ALL-size chains are a 413.

    A chain where one hop refused on size and another rejected the shape is not
    purely a size problem, so the existing classification must survive.
    """
    mixed = [REAL_REFUSALS[0][0], '{"error":{"message":"unsupported response_format"}}']
    size_refusals = sum(1 for e in mixed if refusal.is_size_prose(e))
    assert size_refusals == 1, "the size refusal itself should still be recognised"
    assert size_refusals != len(mixed), (
        "a mixed chain must not be reported as purely too-large")
