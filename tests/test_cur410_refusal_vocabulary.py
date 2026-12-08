"""CUR-410: one refusal vocabulary, and header/prose must converge.

THE DEFECT
----------
Three classification paths matched provider **prose substrings** with
hand-rolled, drifting copies of the keyword lists:

  1. `request_pipeline._is_over_capacity_error` — "max_inflight_exceeded",
     "too many model requests in progress", "max inflight"
  2. `wire_agy_acp` ACP credits/auth scan — its own credits tuple and its own
     auth tuple
  3. `relay_refusal` — the published `X-SparkRelay-Refusal` header vocabulary

Each list was maintained separately, so the SAME real-world refusal could
classify differently depending on which wire carried it. That is how the
funding classifier drifted into deleting 19 correct answers (CUR-374/CUR-390):
the ACP list had grown "individual quota reached" while the HTTP list never
learned it, and nothing could notice because no test compared the two.

THE RULE LOCKED HERE
--------------------
1. One home for the vocabulary: `refusal.CREDITS_MARKERS` / `AUTH_MARKERS` /
   `OVER_CAPACITY_MARKERS`, with `is_*_prose()` predicates.
2. The header is authoritative; prose is only consulted when it is absent.
3. Header and prose hits converge on the same typed exception for the same
   intent — so a provider that starts publishing the header cannot silently
   change how a refusal is handled.
"""

from __future__ import annotations

import pytest

from src.api import refusal
from src.api.exceptions import (
    ProviderAuthError,
    ProviderCreditsError,
    ProviderOverCapacityError,
)


# ── 1. one home for the vocabulary ──────────────────────────────────────────
def test_request_pipeline_uses_the_shared_credits_vocabulary():
    """The HTTP path must not keep its own copy of the credits markers."""
    from src.api import request_pipeline as rp

    assert rp._CREDITS_MARKERS is refusal.CREDITS_MARKERS, (
        "request_pipeline._CREDITS_MARKERS is a separate list from "
        "refusal.CREDITS_MARKERS — that is the drift CUR-410 removes")


@pytest.mark.parametrize("module_path", [
    "src/api/request_pipeline.py",
    "src/api/wire_agy_acp.py",
])
def test_no_module_redeclares_a_credits_marker_tuple(module_path):
    """No file may define its own credits/auth marker tuple again.

    Scans the AST so a future `_credits_markers = ("insufficient ...",)` fails
    here rather than silently re-introducing a second vocabulary.
    """
    import ast
    from pathlib import Path

    src = Path(__file__).resolve().parent.parent / module_path
    tree = ast.parse(src.read_text(encoding="utf-8"))

    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        value = node.value
        # only literal tuples/sets of strings are a re-declared vocabulary
        if not isinstance(value, (ast.Tuple, ast.Set)):
            continue
        strings = [e.value for e in value.elts
                   if isinstance(e, ast.Constant) and isinstance(e.value, str)]
        if len(strings) < 3:
            continue
        joined = " ".join(strings).lower()
        # The funding wording is the one that drifted (CUR-374/CUR-390).
        if "insufficient" in joined or "out of credits" in joined:
            for t in targets:
                if isinstance(t, ast.Name):
                    offenders.append(f"{t.id} (line {node.lineno})")

    assert not offenders, (
        f"{module_path} declares its own credits vocabulary again: {offenders}. "
        "Import refusal.CREDITS_MARKERS instead (CUR-410).")


# ── 2/3. header and prose converge on the same typed exception ──────────────
def _prose_class_and_exc(text: str, status: int = 0):
    """Classify by prose, then build the exception the same way the header does."""
    if refusal.is_over_capacity_prose(text, status):
        return "max_inflight", ProviderOverCapacityError
    if refusal.is_credits_prose(text, status):
        return "credits", ProviderCreditsError
    if refusal.is_auth_prose(text):
        return "unauthorized", ProviderAuthError
    return None, None


@pytest.mark.parametrize("prose, expected_cls, expected_exc", [
    # congestion — the local engine's real 429 body
    ('{"error":{"code":"max_inflight_exceeded","message":"too many model '
     'requests in progress; retry after a request finishes"}}',
     "max_inflight", ProviderOverCapacityError),
    ("max inflight limit reached", "max_inflight", ProviderOverCapacityError),
    # funding — agy's individual-quota banner, the one the HTTP list never had
    ("⚠ Individual quota reached. Resets in 98h33m32s", "credits",
     ProviderCreditsError),
    ("insufficient funds", "credits", ProviderCreditsError),
    ('{"error":{"type":"CreditsError"}}', "credits", ProviderCreditsError),
    ("RESOURCE_EXHAUSTED (code 429): Resource has been exhausted",
     "credits", ProviderCreditsError),
    # auth
    ("API key has been revoked", "unauthorized", ProviderAuthError),
    ("not authenticated", "unauthorized", ProviderAuthError),
])
def test_prose_hits_the_right_class(prose, expected_cls, expected_exc):
    cls, exc = _prose_class_and_exc(prose)
    assert cls == expected_cls, f"{prose!r} classified as {cls!r}"
    assert exc is expected_exc


@pytest.mark.parametrize("cls, prose", [
    ("max_inflight", "max_inflight_exceeded: the engine is full"),
    ("unauthorized", "API key has been revoked"),
])
def test_header_and_prose_converge_on_the_same_exception(cls, prose):
    """A provider that starts publishing the header must not change handling.

    This is the whole point of the unification: the refusal class the relay
    PUBLISHES and the class we INFER from the same words must map to the same
    exception type, or a provider upgrade silently re-routes its failures.
    """
    header_exc = refusal.exception_for(cls, "local-sparks", prose)
    _pcls, prose_exc = _prose_class_and_exc(prose)
    assert type(header_exc) is prose_exc, (
        f"header class {cls!r} -> {type(header_exc).__name__} but the same "
        f"prose -> {prose_exc.__name__}")


def test_header_beats_prose_when_they_disagree():
    """If the relay publishes a class, prose must not override it.

    A relay that says `memory_pressure` must be believed even when the body
    reads like a rate limit — the relay measured the engine, we only read words.
    """
    headers = {"x-sparkrelay-refusal": "memory_pressure"}
    cls = refusal.class_of(headers)
    assert cls == "memory_pressure"
    # The prose matcher would have said "credits" for this body; the header wins.
    assert refusal.is_credits_prose("insufficient balance") is True
    from src.api.exceptions import ProviderMemoryPressureError
    assert type(refusal.exception_for(cls, "engine", "insufficient balance")) \
        is ProviderMemoryPressureError


def test_402_is_credits_even_with_an_empty_body():
    """402 Payment Required is the canonical funding status — no wording needed."""
    assert refusal.is_credits_prose("", 402) is True
    assert refusal.is_credits_prose("", 400) is False


def test_over_capacity_is_not_widened_to_a_400():
    """A 400 must never be read as congestion; only 429/503 may."""
    body = "too many requests in progress"
    assert refusal.is_over_capacity_prose(body, 400) is False
    assert refusal.is_over_capacity_prose(body, 429) is True
    assert refusal.is_over_capacity_prose(body, 503) is True
