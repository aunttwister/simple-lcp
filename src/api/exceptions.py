"""Custom exception hierarchy for the LCP gateway.

Every exception carries:
  - ``code``        — stable machine-readable error code (``LCP-XXXX``)
  - ``status_code`` — HTTP status code to return to the client
  - ``details``     — optional sanitized detail payload

The code space is grouped by category:
  1xxx — client authentication / authorization
  2xxx — upstream provider errors
  3xxx — chain / circuit breaker failures
  4xxx — client request errors (policy, invalid body, config)
  5xxx — internal gateway errors
"""


class LCPError(Exception):
    """Base exception for all LCP gateway errors."""

    code = "LCP-0000"
    status_code = 500
    # Optional client-safe override for the message. When set, ``to_dict()``
    # returns this instead of the (possibly sensitive) exception message.
    client_message: str | None = None
    # Optional ``Retry-After`` seconds. Set on errors that are TRANSIENT by nature — a
    # full gateway (LCP-5030, every provider at capacity) is asking the caller to come
    # back, not reporting a fault, and telling it how long to wait is what stops it
    # retrying into the queue.
    retry_after: int | None = None

    def __init__(self, message: str = "", *, details: dict | None = None,
                 provider: str | None = None):
        super().__init__(message)
        self.details = details or {}
        #: Which provider this error is ABOUT. Deliberately NOT part of
        #: ``details``: details are rendered to the client, and some subclasses
        #: (``AllProvidersFailedError``) exist precisely to keep topology out of
        #: a client-facing message. This attribute is for the server's own
        #: ledger and logs.
        #:
        #: It exists because the ledger used to write ``provider='unknown'`` on
        #: every terminal failure — 314 rows in one 24 h window, 261 of them on
        #: one lane — which made "which provider is failing" unanswerable from
        #: the data the gateway keeps. An error that knows what it is about must
        #: be able to say so.
        self.provider = provider

    def to_dict(self) -> dict:
        """Return a client-safe, sanitized error payload.

        Only ``code`` and ``message`` are guaranteed. Subclasses may attach
        extra ``details`` (always assumed to be sanitized before raising).
        """
        message = self.client_message or (str(self) or self.__class__.__name__)
        payload = {"code": self.code, "message": message}
        if self.details:
            payload["details"] = self.details
        return payload


class ConfigError(LCPError):
    """Configuration validation or loading error."""
    code = "LCP-4001"
    status_code = 500


class AuthError(LCPError):
    """Client authentication or authorization failure."""
    code = "LCP-1001"
    status_code = 401


class ForbiddenError(LCPError):
    """Client authenticated, but lacks permission for the requested resource.

    Distinct from ``AuthError`` (missing/invalid credentials): here the key is
    valid but not allowed for the target profile.
    """
    code = "LCP-1003"
    status_code = 403


class CreditExhaustedError(LCPError):
    """User or team has exhausted their credit limit."""
    code = "LCP-1002"
    status_code = 429


class ProviderError(LCPError):
    """Upstream provider returned an error."""
    code = "LCP-2000"
    status_code = 502


class ProviderTimeoutError(ProviderError):
    """Upstream provider timed out or was unreachable."""
    code = "LCP-2001"
    status_code = 504


class ProviderRateLimitError(ProviderError):
    """Upstream provider rate limited us."""
    code = "LCP-2002"
    status_code = 429


class ProviderAuthError(ProviderError):
    """Upstream provider rejected our API key."""
    code = "LCP-2003"
    status_code = 502


class ProviderCreditsError(ProviderError):
    """Upstream provider account is out of credits / insufficient balance.

    A provider-side condition (e.g. opencode ``CreditsError``): the account
    needs top-up. It will not resolve by retrying the same request, so it
    should trip the circuit breaker and fall back to another provider rather
    than being re-attempted against the same drained account.
    """
    code = "LCP-2006"
    status_code = 402


class ProviderEmptyResponseError(ProviderError):
    """The provider completed a turn with no content and no tool calls.

    A drained or broken account answers HTTP 200 with an empty body; so does a
    turn that exhausted its thinking budget without emitting anything. Neither is
    a success. Recording them as ``success=1, completion_tokens=0`` is exactly
    what hid 134 zero-output gemini-sub calls on 2026-12-05 (CUR-390): the
    dashboard showed a healthy provider while the caller received nothing.
    """

    code = "LCP-2008"
    status_code = 502


class ProviderOverCapacityError(ProviderError):
    """The provider refused the request because it is already at its concurrency cap.

    Measured 2026-12-06 on the local engine with ``--max-inflight 4``: the fifth
    concurrent request is answered **HTTP 429**, ``code: max_inflight_exceeded``,
    ``{"message": "too many model requests in progress; retry after a request
    finishes"}``, in 0.0 s. Four are admitted, two of six refused.

    This is CONGESTION, not a fault: the box is healthy, it is simply full. It
    must therefore not be retried (the retry would be refused again), must not
    touch the circuit breaker (latching a full provider as broken would stop all
    traffic to it), and must advance the chain immediately. Distinct from
    ``ProviderRateLimitError``, which means a vendor quota was consumed.
    """

    code = "LCP-4091"
    status_code = 429
    # Fallback only. The relay measures a real wait (queue depth / lanes x service
    # time, raised to this request's own prefill) and publishes it as Retry-After;
    # ``refusal.exception_for`` sets it on the INSTANCE, which shadows this class
    # attribute. Before that, every caller was told 15s regardless (CUR-395 review C3).
    retry_after = 15
    client_message = (
        "The provider is at its concurrency ceiling. Retry shortly "
        "(see the Retry-After header)."
    )


class ProviderMemoryPressureError(ProviderError):
    """The engine's memory governor is shedding requests (LCP-4096).

    Distinct from ``ProviderOverCapacityError`` on purpose, and the distinction is
    the whole reason this class exists: concurrency can be waited out, memory
    pressure cannot. A caller that queues behind a full box helps it drain; a
    caller that queues behind a box whose governor is shedding work *is* the
    pressure. So this exception is deliberately not a subclass of the capacity
    error — nothing that keys on "queueable" can pick it up by accident.

    Like capacity it fails over immediately and records no circuit-breaker
    failure: the provider is healthy, it is protecting itself.
    """

    code = "LCP-4096"
    status_code = 503
    retry_after = 30
    client_message = (
        "The inference engine is under memory pressure and is shedding work. "
        "Retry later, or use another provider (see the Retry-After header)."
    )


class ProviderUnknownRefusalError(ProviderError):
    """The relay published a refusal class this gateway does not understand (LCP-4097).

    Deliberately loud and terminal for that provider: a class we do not know means
    the relay's vocabulary changed and this build's mapping is stale. Guessing
    (falling back to prose matching, or treating it as capacity) would either
    queue on something unqueueable or latch a healthy provider. Fail over, count
    it, and let the alert fire.
    """

    code = "LCP-4097"
    status_code = 502
    client_message = (
        "The provider refused the request in a way this gateway does not "
        "understand. It has not been retried."
    )


class ProviderFirstByteTimeoutError(ProviderTimeoutError):
    """The step produced NO first byte inside its configured budget.

    Distinct from a plain ``ProviderTimeoutError`` on purpose, because the two
    mean different things about the provider:

    * ``ProviderTimeoutError`` (a mid-stream or whole-body read timeout) is a
      provider that STARTED answering and then stalled — evidence of a real
      fault, so the chain records it against the provider's health.
    * THIS one is a step that was STILL WORKING when its budget ran out. The
      canonical case is a local engine whose admission queue is deep: it is
      healthy, it is serving, it simply could not reach this request within the
      budget. Counting that as an outage would latch a busy-but-fine provider
      degraded/dead (see the 2026-10-27 breaker-latch finding), so the chain
      FAILS OVER to the next step without recording a failure.

    Subclasses ``ProviderTimeoutError`` so every existing handler, HTTP status
    (504) and error-code consumer keeps working unchanged.
    """

    code = "LCP-2007"
    status_code = 504


class ProviderBadRequestError(ProviderError):
    """Upstream provider returned HTTP 400 — the request itself is invalid.

    These errors should NOT trigger fallback to another provider because
    the problem is in the request body, not the provider's availability.
    """
    code = "LCP-2004"
    status_code = 400


class ProviderInternalError(ProviderError):
    """Upstream provider returned a 5xx server error.

    Transient by nature — safe to retry, and safe to fall back to another
    provider when retries are exhausted.
    """
    code = "LCP-2005"
    status_code = 502


class AllProvidersFailedError(LCPError):
    """All providers in chain are unavailable."""
    code = "LCP-3001"
    status_code = 502
    # Don't leak provider names / failure details to the client — those go to
    # the server logs only.
    client_message = "All configured providers failed to fulfill the request. Please try again shortly."


class ProviderBudgetExceededError(LCPError):
    """Every step in the chain is over a provider-scoped spending budget.

    A budget with ``action='block'`` that ran out skips its provider per chain step
    (so a chain with headroom elsewhere keeps serving). This is raised only when NO
    step was left to try, i.e. the money really did run out, and it is deliberately
    not an ``AllProvidersFailedError``: nothing is broken. 402 says "pay, or raise the
    cap" instead of inviting a retry that will fail identically.
    """

    code = "LCP-4020"
    status_code = 402
    client_message = (
        "All providers available to this profile are over their spending budget. "
        "Raise or remove the budget, or route to another provider."
    )


class ProviderAtCapacityError(LCPError):
    """Every step in the chain is at its provider's declared concurrency ceiling.

    Distinct from ``AllProvidersFailedError`` (a provider BROKE) and from the gateway's
    per-profile admission cap (a CALLER's fairness limit). Here nothing is broken: the
    provider declared ``max_streams`` and is already serving that many, so the chain has
    nowhere to go. That is a 503 with ``Retry-After`` — the caller should come back — not
    a 502, which tells them the gateway is unhealthy when it is merely full.

    Capacity belongs to the provider because the provider is what runs out: 7 profiles may
    share one 8-slot engine, so a per-profile limit cannot bound what the engine receives.
    """
    code = "LCP-5030"
    status_code = 503
    retry_after = 5
    client_message = (
        "Every provider this profile may use is at its concurrency limit right now. "
        "Retry shortly (see the Retry-After header)."
    )


class RequestUnsupportedError(LCPError):
    """Every provider that was actually tried rejected the request body as invalid.

    Distinct from ``AllProvidersFailedError``: there, providers were unavailable or broke;
    here, every provider answered, and every one said "this request is wrong". The caller's
    body is the problem, so the honest status is 4xx, not 502. Measured 2026-10-24: 24 of ~737
    `l2` requests in 72h walked the whole five-step chain and were answered 502, when every
    step had in fact returned a 400 (unsupported `reasoning_effort`, unsupported
    `response_format`) — the operator saw "the gateway is broken" for a request no provider in
    the chain could serve.
    """
    code = "LCP-3002"
    status_code = 400
    client_message = (
        "Every provider in this profile rejected the request as invalid. The request body asks "
        "for something no configured model supports (for example an unsupported "
        "response_format or reasoning_effort). Adjust the request and retry."
    )


class ToolBlockedError(LCPError):
    """Requested tool is blocked by profile policy."""
    code = "LCP-4002"
    status_code = 403


class RequestTooLargeError(LCPError):
    """Request exceeds every routable model's context window.

    Raised before forwarding when the token count of the request (plus an
    output reserve) is larger than the largest context window among the
    models the profile can route to — so no model could ever serve it.
    The client should compact/truncate or use a longer-context profile.
    """
    code = "LCP-4003"
    status_code = 413
    client_message = (
        "Request is too large for any model in this profile's context window. "
        "Compact or shorten the conversation and retry."
    )
