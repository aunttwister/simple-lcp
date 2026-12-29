"""Harness-by-harness extraction of the current user instruction.

The package understands confirmed client formats instead of guessing one
generic wrapper grammar. Callers can pass an explicit harness name, or let
auto-detection pick an adapter from structural markers. Both paths fall back
to the generic extraction rules on unknown input.
"""
from __future__ import annotations

from typing import Sequence

from ._core import (
    content_text,
    extract_context_artifacts,
    extract_intent_text,
    strip_client_context,
)
from .adapters import list_harnesses, select_adapter
from .model import ExtractionResult

__all__ = [
    "ExtractionResult",
    "content_text",
    "detect_harness",
    "extract_context_artifacts",
    "extract_intent_text",
    "list_harnesses",
    "normalize",
    "strip_client_context",
]


def detect_harness(messages: Sequence[dict], hint: str = "auto") -> str:
    """Return the selected harness adapter name without changing messages."""
    return select_adapter(list(messages or []), hint).name


def normalize(
    messages: Sequence[dict],
    *,
    harness: str = "auto",
) -> ExtractionResult:
    """Extract the current instruction using the selected harness adapter.

    Input messages are not mutated. message_index in the result refers to
    the original input list.
    """
    original = list(messages or [])
    adapter = select_adapter(original, harness)
    prepared = adapter.prepare(original)
    instruction, meta = extract_intent_text(prepared)
    source = meta.get("source", "none")
    if source == "last_instruction":
        confidence = adapter.confidence
    elif source == "none":
        confidence = "none"
    else:
        confidence = "low"
    skipped = {
        k: meta[k] for k in
        ("skipped_tool", "skipped_cont", "skipped_context", "skipped_preamble")
    }
    return ExtractionResult(
        instruction=instruction,
        harness=adapter.name,
        source=source,
        method=f"{adapter.name}:{source}",
        confidence=confidence,
        message_index=meta.get("message_index"),
        preamble=bool(meta.get("preamble")),
        skipped=skipped,
        messages=tuple(original),
        cleaned_messages=tuple(prepared),
    )
