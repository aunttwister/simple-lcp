"""CUR-390 regression tests: a 200 with no assistant output is a FAILURE.

Background: gemini-sub answered 135 calls with 129 zero-output "successes" in a
day, and 152 rows across providers were recorded ``success=1,
completion_tokens=0``. Hermes cannot use such a turn — it logs
``[interrupt: no assistant output]`` and retries the same body — so the ledger,
the dashboard and the chain all lied. ``is_empty_completion`` is the generic
(non-agy) gate that turns that into a typed failure and advances the chain.
"""

from __future__ import annotations

from src.api.request_pipeline import is_empty_completion
from src.api.exceptions import ProviderEmptyResponseError


def _body(message: dict) -> dict:
    return {"choices": [{"index": 0, "message": message, "finish_reason": "stop"}]}


def test_empty_string_content_is_empty():
    assert is_empty_completion(_body({"role": "assistant", "content": ""})) is True


def test_whitespace_only_content_is_empty():
    assert is_empty_completion(_body({"role": "assistant", "content": "  \n\t "})) is True


def test_null_content_without_tool_calls_is_empty():
    assert is_empty_completion(_body({"role": "assistant", "content": None})) is True


def test_reasoning_only_turn_is_not_empty():
    """deepseek-flash with a tiny max_tokens answers in reasoning_content only."""
    body = _body({"role": "assistant", "content": "",
                  "reasoning_content": "The user wants a greeting..."})
    assert is_empty_completion(body) is False


def test_billed_tokens_make_it_not_empty():
    body = _body({"role": "assistant", "content": ""})
    body["usage"] = {"prompt_tokens": 10, "completion_tokens": 7}
    assert is_empty_completion(body) is False


def test_missing_message_is_empty():
    assert is_empty_completion({"choices": [{"index": 0, "finish_reason": "stop"}]}) is True


def test_real_answer_is_not_empty():
    assert is_empty_completion(_body({"role": "assistant", "content": "hi"})) is False


def test_tool_call_turn_is_not_empty():
    """A tool-calling turn legitimately carries no text."""
    body = _body({
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "c1", "type": "function",
                        "function": {"name": "terminal", "arguments": "{}"}}],
    })
    assert is_empty_completion(body) is False


def test_multipart_content_is_not_empty():
    body = _body({"role": "assistant",
                  "content": [{"type": "text", "text": "partial answer"}]})
    assert is_empty_completion(body) is False


def test_unknown_shape_is_passed_through():
    """Never guess 'empty' about a body we cannot parse — that eats real answers."""
    assert is_empty_completion(b"data: {...}") is False
    assert is_empty_completion(None) is False
    assert is_empty_completion({"choices": []}) is False
    assert is_empty_completion({"object": "chat.completion"}) is False


def test_legacy_text_choice_shape():
    assert is_empty_completion({"choices": [{"text": ""}]}) is True
    assert is_empty_completion({"choices": [{"text": "answer"}]}) is False


def test_error_code_is_lcp_2008_502():
    e = ProviderEmptyResponseError("no output")
    assert e.code == "LCP-2008"
    assert e.status_code == 502
