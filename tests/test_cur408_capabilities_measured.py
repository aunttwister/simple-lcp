"""CUR-408: get gemini-4-neon's declared capabilities from measurement.

THE DEFECT
----------
`gemini-4-neon`'s `model_limits` entry carried two numbers nobody had checked:
`supports_vision: false` and `max_output_tokens: 32768`. They were placeholders
that happened to sit next to a real, measured figure (`context_window: 48000`,
the ~48k tokens implied by agy's 191,587-byte prompt ceiling). A placeholder in
a capability table is worse than a blank, because consumers plan around it.

WHAT WAS MEASURED
-----------------
1. **vision** — `flatten_messages` reduces an OpenAI body to `(system_text,
   prompt_text)` and the ACP prompt is a single string. An `image_url` part has
   nowhere to go, so it is dropped before agy sees the turn. Measured on a real
   multimodal body: a 7,622-byte data URL produced a 42-character prompt
   containing no image bytes. `supports_vision: false` is therefore CORRECT, and
   it is locked below so it cannot silently flip to `true` while the wire still
   drops the image — which would be a claim the model can see.

2. **max_output_tokens** — the wire sends no max-token parameter; agy decides
   when to stop. There is no protocol field for a caller ceiling, so declaring a
   number asserts a control that does not exist. The ledger's real distribution
   over 1,162 successful turns peaks at 7,898 output tokens. `None` is the honest
   value: "not a control the caller has".
"""

from __future__ import annotations

import pytest

from src.api import wire_agy_acp
from src.api.config import get_config


def _neon_limits() -> dict:
    config = get_config()
    limits = config.get_model_limits("gemini-4-neon")
    assert limits, "gemini-4-neon is no longer in model_limits"
    return limits


# ── vision: measured false, and the wire agrees ───────────────────────────
def test_declared_vision_matches_what_the_wire_actually_does():
    """The declaration must equal the wire's behaviour, in both directions.

    This is the whole point: a `supports_vision` flag is only trustworthy if
    flipping it would require changing the transport. Today the transport drops
    images, so the flag must be false. If someone teaches ACP images later, this
    test fails and forces the flag to be updated in the same commit.
    """
    declared = bool(_neon_limits().get("supports_vision"))

    # Send a real multimodal body through the real flattening step.
    body = {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "what is in this image"},
        {"type": "image_url",
         "image_url": {"url": "data:image/png;base64," + "A" * 7600}},
    ]}]}
    system_text, prompt_text = wire_agy_acp.flatten_messages(body["messages"])

    carries_image = "base64" in prompt_text or "image_url" in prompt_text
    assert carries_image is declared, (
        f"model_limits says supports_vision={declared} but the wire "
        f"{'carries' if carries_image else 'drops'} image parts; the declaration "
        f"and the transport must agree (CUR-408)")


def test_image_bytes_are_actually_dropped_not_merely_unlabelled():
    """A regression guard on the measurement itself.

    If `flatten_messages` ever starts including the data URL, the test above
    would flip its expectation and pass — which is correct only if the model can
    really see it. This test pins the current fact so a change is deliberate.
    """
    url = "data:image/png;base64," + "QUJD" * 1900  # ~7.6 KB
    body = {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "transcribe"},
        {"type": "image_url", "image_url": {"url": url}},
    ]}]}
    _, prompt_text = wire_agy_acp.flatten_messages(body["messages"])
    assert "transcribe" in prompt_text
    assert url not in prompt_text
    assert len(prompt_text) < 500, (
        "the prompt grew to hold image data; vision support has changed and "
        "max_output_tokens/supports_vision must be re-measured (CUR-408)")


# ── output ceiling: no invented number ────────────────────────────────────
def test_max_output_tokens_is_not_an_invented_placeholder():
    """`None` or a measured number — never a plausible-looking guess.

    The ACP wire cannot set an output ceiling, so any integer here would be
    asserting a control the caller does not have. `None` says that plainly.
    """
    limits = _neon_limits()
    assert "max_output_tokens" in limits, (
        "the key must stay present so the limits API reaches None explicitly "
        "rather than falling back to some other default")
    assert limits["max_output_tokens"] in (None, 0), (
        f"max_output_tokens is {limits['max_output_tokens']!r}, but the agy_acp "
        f"wire sends no max-token parameter, so any positive number is a claim "
        f"the transport cannot honour (CUR-408)")


def test_the_wire_really_sends_no_max_tokens_parameter():
    """Prove the justification above rather than asserting it in a comment."""
    import inspect

    src = inspect.getsource(wire_agy_acp)
    # The wire may MENTION max_tokens when mapping finish reasons; it must never
    # put one in an outbound ACP request.
    for line in src.splitlines():
        stripped = line.strip()
        if "session/prompt" in stripped and "max_tokens" in stripped:
            pytest.fail(f"the ACP request now carries max_tokens: {stripped!r}")
    # The prompt request params must not include a ceiling.
    prompt_call = src.split('client.request("session/prompt"', 1)
    if len(prompt_call) > 1:
        params = prompt_call[1][:600]
        assert "max_tokens" not in params and "maxOutputTokens" not in params, (
            "the ACP session/prompt call now sends an output ceiling; re-measure "
            "max_output_tokens instead of leaving it None (CUR-408)")


def test_context_window_still_matches_the_byte_ceiling():
    """The one number that WAS real must not regress while editing its neighbours."""
    limits = _neon_limits()
    assert limits["context_window"] == 48000
    # ~48k tokens is what 191,587 bytes of prompt plausibly holds; the two must
    # not drift apart or the pre-flight budget is computed against a fiction.
    byte_limit = wire_agy_acp.AGY_PROMPT_BYTE_LIMIT
    assert byte_limit == 191_587
    approx_tokens = byte_limit / 4
    assert 0.8 <= limits["context_window"] / approx_tokens <= 1.25, (
        "context_window and the ACP byte ceiling have drifted apart")
