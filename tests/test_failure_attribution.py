"""CUR-397 follow-on: a terminal failure must be attributable to a provider.

Found by the live gate, not by reading code. The gate asserted that the ledger
would record the zero-frame provider as a failure; it recorded a failure with
``provider='unknown'``. Reproduced from the handler: every terminal failure path
called ``record_cost(..., "unknown", "unknown", ...)``.

That is not cosmetic. In the 24 h window that closed CUR-391 there were 314 rows
with ``provider='unknown'``, 261 of them on one lane, and the gateway's own data
could not say WHICH provider failed — the only usable clue was which lane they
clustered on. An error that knows what it is about has to be able to say so.
"""

from __future__ import annotations

import pytest

from src.api.exceptions import (
    AllProvidersFailedError,
    ProviderError,
    ProviderOverCapacityError,
)
from src.api.request_pipeline import _attribute
from src.server.handler import _attributed_provider


def test_attribute_is_none_when_nothing_can_be_named():
    # None, not "unknown": a missing attribution must be visibly missing rather
    # than indistinguishable from a provider literally called "unknown".
    assert _attribute([]) is None
    assert _attribute(["", "  "]) is None


def test_attribute_single_provider():
    assert _attribute(["gemini-sub"]) == "gemini-sub"


def test_attribute_deduplicates_and_keeps_try_order():
    # Order is the order they were tried, so the head is the first thing to look
    # at. A repeat is the same provider failing twice, not new information.
    assert _attribute(["commandcode", "gemini-sub", "commandcode"]) == "commandcode,gemini-sub"


def test_attributed_provider_reads_the_exception_attribute():
    err = AllProvidersFailedError("boom", provider="gemini-sub")
    assert _attributed_provider(err) == "gemini-sub"


def test_attributed_provider_falls_back_to_unknown():
    # A client error that never reached the wire genuinely has no provider.
    assert _attributed_provider(ProviderError("no provider known")) == "unknown"
    assert _attributed_provider(RuntimeError("x")) == "unknown"


def test_provider_is_not_leaked_into_the_client_payload():
    """AllProvidersFailedError deliberately hides topology from callers.

    The attribution is for the ledger and the logs. If it ever appeared in
    ``details`` it would be rendered into the client's error body, which is the
    exact thing that subclass's client_message exists to prevent.
    """
    err = AllProvidersFailedError("internals", provider="gemini-sub,commandcode")
    payload = err.to_dict()
    assert payload["message"] == AllProvidersFailedError.client_message
    assert "gemini-sub" not in str(payload)
    assert "details" not in payload


def test_over_capacity_carries_attribution_too():
    err = ProviderOverCapacityError("full", provider="local-sparks")
    assert _attributed_provider(err) == "local-sparks"
