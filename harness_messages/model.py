"""Public result type for harness-aware extraction."""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import cached_property


@dataclass(frozen=True)
class ExtractionResult:
    """Normalized instruction plus where it came from."""

    instruction: str
    harness: str
    source: str
    method: str
    confidence: str
    message_index: int | None
    preamble: bool = False
    skipped: dict[str, int] = field(default_factory=dict)
    messages: tuple[dict, ...] = field(default_factory=tuple)
    cleaned_messages: tuple[dict, ...] = field(default_factory=tuple)

    @cached_property
    def context(self) -> tuple[dict, ...]:
        """Lazily index stripped context with source-message provenance."""
        from ._core import extract_context_artifacts

        return tuple(extract_context_artifacts(self.messages))

    def as_meta(self) -> dict:
        """Return the compatibility metadata dictionary."""
        return {
            **self.skipped,
            "source": self.source,
            "preamble": self.preamble,
            "message_index": self.message_index,
            "harness": self.harness,
            "method": self.method,
        }

    def to_dict(self) -> dict:
        """Return a JSON-serializable, lossless envelope.

        ``messages`` is the untouched original payload, ``cleaned_messages`` is
        the adapter-prepared copy used for classification, and ``context``
        indexes every stripped context artifact with its original message
        provenance.
        """
        return {
            "instruction": self.instruction,
            "harness": self.harness,
            "source": self.source,
            "method": self.method,
            "confidence": self.confidence,
            "message_index": self.message_index,
            "preamble": self.preamble,
            "skipped": dict(self.skipped),
            "meta": self.as_meta(),
            "messages": list(self.messages),
            "cleaned_messages": list(self.cleaned_messages),
            "context": list(self.context),
        }

    def to_json(self, **kwargs) -> str:
        """Serialize :meth:`to_dict` to JSON."""
        import json

        kwargs.setdefault("ensure_ascii", False)
        return json.dumps(self.to_dict(), **kwargs)
