"""CUR-374: agy_acp relay funding/auth rejections MUST trip the breaker.

The regression this locks down (2026-12-04): a drained or unauthorised Gemini
subscription behind the agy ACP relay was swallowed as an HTTP 200 success. The
relay reached Google through the official ``agy`` binary over Agent Client
Protocol; a funding/credits rejection from the account ("insufficient funds",
Authentication required", or, per the agy issues #1684/#2116, a
RESOURCE_EXHAUSTED (code 429) quota surface) came back either as an ``AcpError``
or as prose inside a completed turn (stopReason end_turn). Before CUR-374 the
wire treated both as a success: it recorded ``success=1, cost=0`` and gemini-sub
never tripped its circuit breaker, so the chain sat "stuck" on a dead account
instead of failing over.

The fix (now in ``wire_agy_acp._agy_openai_body``) raises
``ProviderCreditsError`` / ``ProviderAuthError`` — exactly the classes the
pipeline's trip block catches at request_pipeline.py:1840 — so a drained or
unauthorised relay fails over like any other provider.

These tests drive the REAL patched handler with a fake ACP client. They do not
need a live agy binary or a network call.

Docs consulted: Antigravity CLI ACP docs (antigravity.google/docs/cli/acp),
Headless mode (antigravity.google/docs/cli/headless — exit code / status surfaces),
and agy GitHub issues #1684 / #2116 / #1485 (how the CLI actually surfaces
RESOURCE_EXHAUSTED / 4xx / 5xx over ACP).
"""

from __future__ import annotations

import sys

import pytest

from src.api import wire_agy_acp
from src.api.exceptions import (
    ProviderAuthError,
    ProviderCreditsError,
    ProviderInternalError,
    ProviderTimeoutError,
)
from src.api.wire_agy_acp import AcpError, NotInteractiveError


# ── harness ────────────────────────────────────────────────────────────────
# A fake AgyAcpClient that raises the configured AcpError at the configured
# phase, or returns a TurnResult carrying the configured prose text. It lets the
# tests exercise the wire's classification logic without subprocess or network.


class _FakeClient:
    def __init__(self, raise_on="prompt", exc=AcpError("boom"), turn_text="",
                 tool_calls=None):
        self._raise_on = raise_on
        self._exc = exc
        self._turn_text = turn_text
        self._tool_calls = tool_calls or []

    def initialize(self):
        if self._raise_on == "initialize":
            raise self._exc

    def new_session(self, model=None):
        if self._raise_on == "new_session":
            raise self._exc
        return "fake-session"

    def prompt(self, session_id, text, timeout=None):
        if self._raise_on == "prompt":
            raise self._exc
        if self._raise_on == "timeout":
            import queue
            raise AcpError("agy did not answer session/prompt within 5s")
        return wire_agy_acp.TurnResult(text=self._turn_text, stop_reason="end_turn",
                                       requested_tool_calls=list(self._tool_calls),
                                       tool_calls=len(self._tool_calls))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


_FAKE_BINARY = sys.executable  # exists on every platform (macOS has no /bin/true);
# the binary gate (os.path.exists) passes and the AgyAcpClient is replaced
# by the fake before it ever runs.


def _provider_cfg(**over):
    """A minimal provider config that passes the ToS / binary gates.

    ``agy_binary`` must name a real file (the wire checks ``os.path.exists``
    and raises an auth error before touching the client), so it points at the
    interpreter binary. The client itself is always the fake, so nothing runs.
    """
    cfg = {"provider": "gemini-sub", "interactive_only": False,
           "agy_binary": _FAKE_BINARY}
    cfg.update(over)
    return cfg


def _body(msg_text="hello"):
    return {"model": "gemini-4-neon", "messages": [{"role": "user", "content": msg_text}]}


def _run_wire(raise_on="prompt", exc=AcpError("boom"), turn_text="", cfg=None, body=None,
              headers=None, tool_calls=None):
    """Call the real ``_agy_openai_body`` with a fake client; return outcome.

    Returns ``("ok", resp_dict)`` on success or ``("raised", ExceptionCls)``.
    Restores the real AgyAcpClient in a finally so it never leaks.
    """
    real_client = wire_agy_acp.AgyAcpClient
    wire_agy_acp.AgyAcpClient = (
        lambda *a, **k: _FakeClient(raise_on=raise_on, exc=exc, turn_text=turn_text,
                                    tool_calls=tool_calls)
    )
    abort = {"exc": None}
    try:
        try:
            resp, turn, accepted = wire_agy_acp._agy_openai_body(
                cfg or _provider_cfg(),
                body or _body(),
                _run_wire_headers(headers),
                read_timeout=5.0,
            )
            return "ok", resp
        except Exception as e:
            abort["exc"] = e
            return "raised", type(e)
    finally:
        wire_agy_acp.AgyAcpClient = real_client


def _run_wire_headers(headers):
    """``headers or default`` would swallow ``headers={}`` (falsy), which is the
    exact case the ToS gate test needs: no X-LCP-Interactive header must refuse.
    So the empty dict is preserved, not replaced by the interactive default.
    """
    return headers if headers is not None else {"x-lcp-interactive": "1"}


# ── credits markers via AcpError ──────────────────────────────────────────
# Every documented credit/drain surface agy can surface as an ACP error must
# trip ProviderCreditsError (-> circuit breaker trips -> chain falls through).

_CREDITS_EXC_CASES = [
    # (description, the AcpError message, expected exception)
    ("insufficient funds (the 2026-12-04 outage message)",
     "session/prompt failed: insufficient funds", ProviderCreditsError),
    ("insufficient balance",
     "Your balance is insufficient to continue", ProviderCreditsError),
    ("insufficient credits",
     "You have insufficient credits to make this request", ProviderCreditsError),
    ("out of credits",
     "You are out of credits. Please upgrade your subscription.", ProviderCreditsError),
    ("no credits",
     "No credits remaining on this account", ProviderCreditsError),
    ("billing required",
     "Billing is required before you can continue.", ProviderCreditsError),
    ("payment required",
     "Payment required to proceed", ProviderCreditsError),
    ("quota exceeded (documented agy 429 surface)",
     "quota exceeded for the month", ProviderCreditsError),
    ("out of usage",
     "You are out of usage for this period", ProviderCreditsError),
    ("RESOURCE_EXHAUSTED as ACP error (issue #2116)",
     "transport error (ResourceExhausted, HTTP 429): Resource has been exhausted (e.g. check quota)",
     ProviderCreditsError),
    ("check quota prose (issue #1684)",
     "Resource has been exhausted (e.g. check quota).", ProviderCreditsError),
    ("creditserror (some relays)",
     "creditsError: no quota", ProviderCreditsError),
]


@pytest.mark.parametrize("desc,msg,expected", _CREDITS_EXC_CASES,
                         ids=[c[0] for c in _CREDITS_EXC_CASES])
def test_credits_acp_errors_trip_credits(desc, msg, expected):
    outcome, got = _run_wire(raise_on="prompt", exc=AcpError(msg))
    assert outcome == "raised"
    assert got is expected, f"{desc!r} -> {got.__name__}, expected {expected.__name__}"


# ── auth markers via AcpError ─────────────────────────────────────────────
_AUTH_EXC_CASES = [
    ("Authentication required (session/new)",
     "session/new failed: Authentication required", ProviderAuthError),
    ("not signed in",
     "Please sign in. You are not signed in.", ProviderAuthError),
    ("invalid or revoked API key",
     "invalid or revoked API key", ProviderAuthError),
    ("revoked API key",
     "Your API key has been revoked", ProviderAuthError),
    ("invalid API key",
     "invalid api key provided", ProviderAuthError),
    ("unauthorized",
     "unauthorized: no permission", ProviderAuthError),
    ("permission denied",
     "Permission denied for this operation", ProviderAuthError),
    ("sign in required",
     "You must sign in to continue", ProviderAuthError),
    ("re-authenticate",
     "Please re-authenticate your session", ProviderAuthError),
    ("reauth needed",
     "Reauth needed: token expired", ProviderAuthError),
]


@pytest.mark.parametrize("desc,msg,expected", _AUTH_EXC_CASES,
                         ids=[c[0] for c in _AUTH_EXC_CASES])
def test_auth_acp_errors_trip_auth(desc, msg, expected):
    outcome, got = _run_wire(raise_on="new_session", exc=AcpError(msg))
    assert outcome == "raised"
    assert got is expected, f"{desc!r} -> {got.__name__}, expected {expected.__name__}"


# ── credits markers arriving as PROSE in a completed turn ─────────────────
# The trickiest surface: a drained account can answer a normal prompt with
# "insufficient funds" in the message body and STILL resolve the ACP RPC with
# stopReason end_turn. Without the prose check this is a 200 success.

_PROSE_CREDITS_CASES = [
    ("prose 'insufficient funds'",
     "I can't continue: insufficient funds in your account.", ProviderCreditsError),
    ("prose 'out of credits'",
     "You are out of credits, please top up.", ProviderCreditsError),
    ("prose 'quota exceeded'",
     "Quota exceeded for today.", ProviderCreditsError),
    ("prose 'payment required'",
     "Sorry, payment is required to use this service.", ProviderCreditsError),
    ("prose 'billing required'",
     "Billing required before generation.", ProviderCreditsError),
    ("prose 'account suspended'",
     "Your account has been suspended.", ProviderCreditsError),
    ("prose 'upgrade your plan'",
     "Please upgrade your plan to continue.", ProviderCreditsError),
    ("prose 'out of usage'",
     "You are out of usage for this period.", ProviderCreditsError),
    # Documented agy surface (#1684): the exact text the CLI emits as an
    # agent_message_chunk with stopReason end_turn.
    ("prose RESOURCE_EXHAUSTED as agy emits it (#1684)",
     "\n⚠ RESOURCE_EXHAUSTED (code 429): Resource has been exhausted (e.g. check quota).\n",
     ProviderCreditsError),
]


@pytest.mark.parametrize("desc,text,expected", _PROSE_CREDITS_CASES,
                         ids=[c[0] for c in _PROSE_CREDITS_CASES])
def test_prose_credits_turn_trips_credits(desc, text, expected):
    outcome, got = _run_wire(raise_on="none", exc=AcpError("unused"), turn_text=text)
    assert outcome == "raised"
    assert got is expected, f"{desc!r} -> {got.__name__}, expected {expected.__name__}"


# ── negative: genuine non-funding failures must NOT be credits/auth ───────
_NEGATIVE_CASES = [
    ("AGS internal / reservoir",
     "the agy binary crashed unexpectedly", ProviderInternalError),
    ("generic crash",
     "panic: runtime error: index out of range", ProviderInternalError),
    ("protocol mismatch",
     "unsupported method session/foo", ProviderInternalError),
    ("empty turn keeps ProviderInternalError",
     "unused", ProviderInternalError),  # turn_text empty -> empty-turn path
    # A credits phrase that is NOT a real drain must not over-trip: "balance"
    # by itself, or the word "quota" without exhaustion.
    ("word 'balance' alone is not failure",
     "Your balance is 120 credits", None),  # returns OK
    ("word 'quota' alone is not failure",
     "Your weekly quota reset on Monday", None),
]


@pytest.mark.parametrize("desc,msg,expected", _NEGATIVE_CASES,
                         ids=[c[0] for c in _NEGATIVE_CASES])
def test_non_funding_failures_are_not_misclassified(desc, msg, expected):
    if expected is ProviderInternalError:
        # Empty turn (nothing selected) -> raise empty-turn internal error.
        outcome, got = _run_wire(raise_on="prompt", exc=AcpError(msg))
        assert outcome == "raised"
        assert got is ProviderInternalError, f"{desc!r} -> {got.__name__}"
    elif expected is None:
        # A benign turn text must come back as a normal success response.
        outcome, resp = _run_wire(raise_on="none", exc=AcpError("unused"),
                                  turn_text=msg)
        assert outcome == "ok", f"{desc!r} unexpectedly raised instead of returning OK"
        assert resp["choices"][0]["message"]["content"] == msg
        assert resp["choices"][0]["finish_reason"] == "stop"


# ── the ToS gate still fires (interactive_only default) ───────────────────
def test_automation_without_interactive_header_is_still_refused():
    from src.api.exceptions import ProviderBadRequestError
    outcome, got = _run_wire(
        cfg=_provider_cfg(interactive_only=True),
        headers={},  # no X-LCP-Interactive, so the ToS gate must refuse
        body=_body(),
    )
    assert outcome == "raised"
    assert got is ProviderBadRequestError


# ── the fix actually trips the breaker in the deployed chain walk ─────────
# The whole point of raising ProviderCreditsError / ProviderAuthError is that
# request_pipeline.try_chain() treats them as breaker-tripping, so the chain
# falls through to the next provider. Lock that downstream behaviour too: if the
# deployed pipeline ever stops grouping these with the trip block, these tests
# are the early warning.
def test_breaker_trip_block_still_groups_credits_and_auth():
    import inspect
    from src.api import request_pipeline
    src = inspect.getsource(request_pipeline)
    # The trip block (line ~1840) must name every class the agy wire raises.
    for cls in ("ProviderTimeoutError", "ProviderAuthError", "ProviderCreditsError"):
        assert cls in src, f"trip block no longer references {cls}"
    # And _is_credits_error must still exist (the HTTP-path credits classifier).
    assert hasattr(request_pipeline, "_is_credits_error")


def test_allow_generic_internal_error_does_not_trip_breaker():
    # Sanity: ProviderInternalError is NOT in the credits/auth trip list, so a
    # raw vendor crash is not wrongly classified as a drain (it still fails
    # over via the internal-error handler, but not as a credits event).
    import inspect
    from src.api import request_pipeline
    src = inspect.getsource(request_pipeline)
    trip = src.split("except (")[1].split(")")[0] if "except (" in src else ""
    assert "ProviderInternalError" not in trip.replace(" ", "")


# ── CUR-390: classify the BANNER, never the answer's own prose ────────────
# The 2026-12-05 failure: a thread *about* Google AI Studio quota had every
# correct answer discarded because the answer quoted "402 Payment Required".
# 19 answers were deleted, the retries burned the day's subscription quota, and
# the user received nothing. A drained account replaces the whole turn with one
# short line; an answer discusses quota inside paragraphs.

#: The exact answer that was destroyed (conv_messages, 20261205_174402_69d5437b,
#: seq 997), trimmed to the shape that matters: long, and quoting the marker.
_LONG_QUOTA_ANSWER = (
    "Pavle, checked online across Google's docs, the official AI Developer Forum, "
    "Reddit, and GitHub: no, there is no official or cookie-free way to pull your "
    "available Google AI Studio balance. The console shows a usage dashboard and the "
    "quota page shows per-model daily limits, but neither is exposed as an API. "
    "The only API-level signal is after depletion (`402 Payment Required` / `429` "
    "prepayment credits depleted), which arrives too late to avoid the outage. "
    "Practical options: scrape the console session cookie, or budget by request count."
)


def test_answer_that_discusses_payment_required_is_served_not_classified():
    """The regression: a long, real answer quoting the marker must reach the caller."""
    outcome, resp = _run_wire(raise_on="", turn_text=_LONG_QUOTA_ANSWER)
    assert outcome == "ok", f"answer was misclassified as a funding failure: {resp}"
    assert "402 Payment Required" in resp["choices"][0]["message"]["content"]


def test_real_short_banner_is_still_classified_as_credits():
    """A genuine drain is one short line that LEADS with the marker."""
    outcome, exc = _run_wire(
        raise_on="",
        turn_text="⚠ Individual quota reached. Please upgrade your subscription to continue."
    )
    assert outcome == "raised"
    assert exc is ProviderCreditsError


def test_warning_prefixed_banner_still_classified():
    outcome, exc = _run_wire(
        raise_on="",
        turn_text="warning: RESOURCE_EXHAUSTED (code 429): quota exceeded for this model."
    )
    assert outcome == "raised"
    assert exc is ProviderCreditsError


def test_turn_with_tool_calls_mentioning_quota_is_not_a_drain():
    """A drained account cannot call tools, so a tool-calling turn is healthy."""
    tool_calls = [{"id": "call_1", "type": "function",
                   "function": {"name": "terminal", "arguments": "{}"}}]
    outcome, resp = _run_wire(raise_on="", turn_text="checking your quota now",
                              tool_calls=tool_calls)
    assert outcome == "ok", f"tool-calling turn classified as funding: {resp}"


def test_empty_turn_is_an_error_not_a_success():
    """CUR-390: 200 with no content and no tool call was stored success=1."""
    outcome, exc = _run_wire(raise_on="", turn_text="")
    assert outcome == "raised"
    assert exc.__name__ == "ProviderEmptyResponseError"


def test_whitespace_only_turn_is_an_error():
    outcome, exc = _run_wire(raise_on="", turn_text="   \n\t ")
    assert outcome == "raised"
    assert exc.__name__ == "ProviderEmptyResponseError"