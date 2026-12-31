"""Request pipeline — chat completion lifecycle.

Handles the full request flow:
  auth → strip tools → cache check → try provider chain → calculate cost → record
"""

import json
import os
import random
import select
import socket
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Optional, TypeVar

from sqlalchemy.exc import OperationalError as SAOperationalError

from .capabilities import prepare_body
from .circuit_breaker import get_circuit_breaker
from .cost_plugins import get_registry
from .cost_plugins.base import (
    select_rates,
    is_embedded_quota_error,
    embedded_quota_reason,
    streamed_quota_banner,
)
from .runtime import resolve_service
from . import inflight as in_flight
from . import refusal as relay_refusal
from . import capacity as provider_capacity
from . import empty_output
from .exceptions import (
    AllProvidersFailedError,
    ConfigError,
    ProviderAtCapacityError,
    ProviderBudgetExceededError,
    ProviderAuthError,
    ProviderBadRequestError,
    ProviderFirstByteTimeoutError,
    ProviderMemoryPressureError,
    ProviderUnknownRefusalError,
    RequestUnsupportedError,
    ProviderCreditsError,
    ProviderEmptyResponseError,
    ProviderError,
    ProviderOverCapacityError,
    ProviderInternalError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    RequestTooLargeError,
)
from .logging_config import get_logger
from .models import get_session, Request as RequestModel
from harness_messages import strip_client_context
from .router import get_dynamic_router
from .wire_anthropic import (
    ANTHROPIC_API_VERSION,
    ANTHROPIC_MESSAGES_PATH,
    ANTHROPIC_USER_AGENT,
    anthropic_error,
    from_anthropic,
    is_anthropic_model,
    sse_to_openai,
    to_anthropic,
)

logger = get_logger("lcp.pipeline")

# Generic return type for call_with_retry — it returns whatever request_fn returns.
T = TypeVar("T")

# Upstream socket read timeout for a single provider relay call.
# Hardcoded 180s used to kill legitimate long cache-MISS requests (Hermes
# context-compression summaries ~200k tokens can take 8-9+ min through the
# opencode relay before the first byte). Make it configurable so operators
# can tune per deployment; 900s default covers observed compression runs.
# NOTE: read timeout is per socket read — streaming requests (SSE) are
# unaffected because each 8KB chunk read resets the window.
_UPSTREAM_READ_TIMEOUT_DEFAULT = 900.0
_UPSTREAM_READ_TIMEOUT_ENV = "LCP_UPSTREAM_READ_TIMEOUT"

# Client-disconnect watch (2026-11-27). The relay blocks in ``resp.read()`` while
# the upstream is silent — a cold prefill emits nothing for minutes — so a client
# that gives up cannot be noticed until the read timeout expires. Measured before
# the fix: client killed at +5 s at a 60 s timeout, slot held 54.5 s after it left.
_CLIENT_WATCH_ENV = "LCP_CLIENT_DISCONNECT_WATCH"
_CLIENT_WATCH_TICK_S = 0.1

#: How often the admission gate re-checks for a freed provider slot while it
#: waits on a measured budget. Short enough that a caller starts as soon as a
#: slot frees, long enough that 30 s of waiting is 120 registry reads, not 3000.
_POOL_TICK_S = 0.25


class ClientDisconnectedError(Exception):
    """The client closed the connection while the upstream was still silent.

    Not a provider fault and not a client error to report: the caller is gone.
    Kept distinct from ``ProviderTimeoutError`` so the chain does NOT fail over
    into another provider for a request nobody is waiting for, and distinct from
    the write-time ``BrokenPipeError`` path because nothing was ever written.
    """

# Providers that hard-require a stored API key. Everything else (llama.cpp and
# any user-added endpoint) runs keyless.
_KEYED_PROVIDERS = ("deepseek", "opencode", "commandcode")


def _provider_needs_key(name: str) -> bool:
    return name in _KEYED_PROVIDERS


def _needs_session_header(provider_name: str, base_url: str) -> bool:
    """True when the destination REQUIRES the ``x-opencode-session`` header.

    OpenCode's inference routes are the only ones that do, and they differ: the
    Go route (``/inference/go/v1``) rejects a request without it (400
    ``MissingSessionID``), while the pay-as-you-go Models route tolerates the
    absence. The requirement is the vendor's, so it is keyed on the destination
    host, with the provider name as the fallback for a step whose ``base_url``
    override points at a proxy in front of the same route.

    Deliberately narrow: the OpenAI wire is asserted byte-identical to the
    pre-Anthropic implementation (``tests/test_wire_anthropic.py``), so no other
    provider's headers may change.
    """
    return ("opencode.ai" in (base_url or "").lower()
            or provider_name.startswith("opencode"))


def _upstream_read_timeout(provider_cfg: dict | None = None,
                           config: Any = None) -> float:
    """Return the upstream relay read timeout (seconds) for one provider.

    Resolution order, most specific first:

    1. ``providers.<name>.read_timeout_s`` — a provider's own ceiling. Cloud
       APIs and a local box differ by orders of magnitude, so a single global
       number is wrong for at least one of them.
    2. ``relay.upstream_read_timeout_s`` — the estate-wide default (Settings
       page). This is what bounds a provider nobody configured.
    3. ``LCP_UPSTREAM_READ_TIMEOUT`` — kept so a deployment/compose file can
       still pin the value without touching the DB.
    4. 900 s.

    Clamped to a 30 s floor: below that, a legitimately slow generation would
    be killed mid-stream and the chain would fail over to a paid provider for a
    request that was working.

    NOTE on the lookup: the ``provider_cfg`` handed to ``forward_request`` is a
    CHAIN STEP (``{provider, model, base_url, first_byte_timeout}``) and does not
    carry the provider's configured limits. Those live on the provider row, which
    is why ``provider_stream_cap`` also reads ``config.providers[name]``. Looking
    only at the step silently resolved every provider to the global default —
    the setting saved, displayed and unit-tested correctly while never reaching
    the wire. Check the step first (so a caller may override in flight), then the
    provider row, then the global default.
    """
    candidates: list[Any] = []
    if isinstance(provider_cfg, dict):
        candidates.append(provider_cfg.get("read_timeout_s"))

    provider_name = provider_cfg.get("provider") if isinstance(provider_cfg, dict) else None
    provider_row = None
    if provider_name:
        try:
            providers = getattr(config, "providers", None)
            if providers is None and config is not None:
                providers = (config.raw or {}).get("providers")
            if isinstance(providers, dict):
                provider_row = providers.get(provider_name)
        except Exception:  # noqa: BLE001 — never break a request on config shape
            provider_row = None
    if isinstance(provider_row, dict):
        candidates.append(provider_row.get("read_timeout_s"))

    section = getattr(config, "relay", None) if config is not None else None
    if not isinstance(section, dict) and config is not None:
        try:                                  # Config exposes raw sections too
            section = (config.raw or {}).get("relay")
        except Exception:  # noqa: BLE001 — never break a request on config shape
            section = None
    if isinstance(section, dict):
        candidates.append(section.get("upstream_read_timeout_s"))
    candidates.append(os.environ.get(_UPSTREAM_READ_TIMEOUT_ENV, ""))

    for raw in candidates:
        if raw in (None, "", 0, "0"):
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value > 0:
            return max(value, 30.0)
    return max(_UPSTREAM_READ_TIMEOUT_DEFAULT, 30.0)


def _client_disconnect_watch_enabled() -> bool:
    """Whether the streaming relay watches the client socket for EOF.

    ``LCP_CLIENT_DISCONNECT_WATCH=0`` (or false/no/off) restores the exact
    pre-2026-11-27 behaviour, so the fix can be turned off in place — no rebuild
    — if the hot path ever misbehaves. Default ON: the leak it closes held a
    PARALLEL slot for the full read timeout after the client had left.
    """
    raw = os.environ.get(_CLIENT_WATCH_ENV, "")
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _read_available(resp, limit: int) -> bytes:
    """Read what has actually arrived, never buffer-filling up to ``limit``.

    ``HTTPResponse.read(n)`` on a chunked body loops over chunks until it holds
    ``n`` bytes or hits EOF. For an SSE stream whose first chunk is tiny (the
    engine's 117-byte role delta) that turns a "readable" socket into a blocking
    read for the entire prefill — the exact stall the client watch exists to see
    through. ``read1()`` returns after one chunk/whatever is buffered.

    While more bytes are immediately available the loop keeps coalescing, so the
    relay still hands the handler multi-KiB blocks instead of one write per SSE
    frame. It stops at the first moment the socket is quiet, which is safe:
    ``select()`` already decided data was there, and the caller re-selects.

    Falls back to ``read()`` for responses without ``read1`` (file objects, test
    doubles), where the blocking behaviour is the historical one anyway.
    """
    read1 = getattr(resp, "read1", None)
    if read1 is None:
        return resp.read(limit)
    parts: list[bytes] = []
    size = 0
    while size < limit:
        piece = read1(limit - size)
        if not piece:
            break
        parts.append(piece)
        size += len(piece)
        try:
            fileno = resp.fileno()
        except Exception:  # noqa: BLE001 — no descriptor, no coalescing
            break
        try:
            ready, _, _ = select.select((fileno,), (), (), 0)
        except (OSError, ValueError):
            break
        if not ready:
            break
    return b"".join(parts)


def _wait_for_capacity_slot(provider_name: str, profile_name: str, provider_cfg: Any,
                            base_url: str, cap: int, self_token: Optional[str],
                            client_socket: Any, *, tick_s: Optional[float] = None
                            ) -> tuple[bool, float, int]:
    """Wait for an in-flight streaming slot on *provider_name*.

    Returns ``(admitted, waited_s, on_wire)``. The wait budget comes from
    measurements (``capacity.py``) or the provider's explicit ``capacity_wait_s``;
    0 means do not wait. Raises ``ClientDisconnectedError`` the moment a queued
    client has gone (matrix row 17) — the queue wait is released immediately and
    the request is not failed over for nobody.
    """
    override = provider_capacity.configured_wait(provider_cfg)
    if override is not None:
        budget, why = float(override), "configured"
    else:
        budget, why = provider_capacity.budget_and_reason(base_url)
    waited = 0.0
    on_wire = in_flight.streams_active_for_provider(provider_name, exclude=self_token)
    if on_wire < cap:
        return True, 0.0, on_wire
    if budget <= 0:
        provider_capacity.note(provider_name, "skipped:" + str(why))
    while budget > 0 and waited < budget:
        if client_socket is not None and _peer_eof(client_socket):
            provider_capacity.note(provider_name, "cancelled", waited)
            logger.info(
                "provider_capacity_cancelled",
                provider=provider_name,
                profile=profile_name,
                waited_s=round(waited, 3),
            )
            raise ClientDisconnectedError(
                f"client disconnected while queued for {provider_name} "
                f"({waited:.1f}s waited)")
        tick = min(tick_s if tick_s is not None else _POOL_TICK_S, budget - waited)
        time.sleep(tick)
        waited += tick
        on_wire = in_flight.streams_active_for_provider(provider_name,
                                                        exclude=self_token)
        if on_wire < cap:
            break
    return on_wire < cap, waited, on_wire


def _peer_eof(sock) -> bool:
    """True when the peer has closed its end. Never raises, never blocks.

    ``MSG_PEEK`` inspects without consuming, and ``MSG_DONTWAIT`` guarantees the
    call returns even if the readiness reported by ``select`` was raced away.
    Data means the peer is alive (a client that sends bytes mid-response is odd,
    not gone); only a zero-length read means EOF.
    """
    flags = socket.MSG_PEEK
    dontwait = getattr(socket, "MSG_DONTWAIT", 0)
    try:
        return sock.recv(1, flags | dontwait) == b""
    except (BlockingIOError, InterruptedError):
        return False
    except OSError:
        # EBADF/ENOTCONN/ECONNRESET: our handle is gone too, so the request
        # cannot be delivered either way.
        return True


def _upstream_raw_socket(resp):
    """A selectable handle on the upstream connection, or None.

    ``resp.fp.raw._sock`` is NOT usable here. Measured 2026-11-27: ``makefile()``
    leaves that socket object detached ("[closed]") while its fd is still live, so
    ``select()`` on it reports readable immediately, the loop returns "upstream",
    and the relay walks straight into a blocking ``read()`` — the watch looks
    installed and does nothing. Confirmed on an isolated harness: with the
    ``_sock`` handle the disconnect was still only noticed at the 60 s timeout;
    with the response object it was noticed at +0.0 s.

    The response itself exposes ``fileno()`` and is the documented selectable —
    verified readable-with-data and quiet-after-drain. Returning None is not a
    failure: the relay falls back to a blocking read.
    """
    for candidate in (resp, getattr(resp, "fp", None)):
        try:
            if candidate is not None and candidate.fileno() >= 0:
                return candidate
        except Exception:  # noqa: BLE001 — keep trying the next handle
            continue
    return None


def _await_upstream(upstream_sock, client_sock, gap_s: float, since: float) -> str:
    """Wait until the upstream has bytes, the client disappears, or the gap expires.

    Returns ``"upstream"``, ``"client_gone"`` or ``"timeout"``.

    Blocking on a socket read is what makes a silent upstream hide a dead
    client: no write is attempted, so no ``BrokenPipeError`` can fire. Watching
    BOTH descriptors turns that into a millisecond-scale event. The ``gap_s``
    deadline preserves the pre-existing read-timeout semantics — the socket
    timeout no longer fires on its own once reads are gated by ``select``.

    FAIL-OPEN, always: this is a watcher, and a watcher must never be able to
    break a request. Observed in prod 2026-11-28 on the first live call —
    ``HTTPResponse.fileno()`` raises ``AttributeError: 'NoneType' object has no
    attribute 'fileno'`` once the response's ``fp`` is gone, which the except
    clause below did not cover, so the request died mid-stream and failed over to
    a paid provider. Any error here means "cannot watch", which is the old
    behaviour: read and let the socket timeout do its job.
    """
    while True:
        remaining = gap_s - (time.monotonic() - since)
        if remaining <= 0:
            return "timeout"
        try:
            fds = (upstream_sock.fileno(), client_sock.fileno())
        except Exception:  # noqa: BLE001 — no descriptor: cannot watch, fail open
            # Callers pass raw descriptors so a missing ``fileno`` (the response
            # object closing under us) can never raise inside select().
            return "upstream"
        try:
            ready, _, _ = select.select(
                fds, (), (), min(remaining, _CLIENT_WATCH_TICK_S)
            )
        except (OSError, ValueError, AttributeError):
            # Descriptor already closed by us, or an invalid fd: the connection
            # is not deliverable, which is what a disconnect means here.
            return "client_gone"
        if fds[0] in ready:
            return "upstream"
        if fds[1] in ready and _peer_eof(client_sock):
            return "client_gone"


def provider_stream_cap(provider_cfg: dict | None) -> int | None:
    """The provider's declared concurrency ceiling (``max_streams``), or None.

    Capacity is the PROVIDER's property, not the profile's, because the provider is what
    runs out. Measured 2026-11-26: 7 profiles routed to one 8-slot engine, so a
    per-profile cap of 4 admitted up to 28 concurrent streams and the engine queued — the
    guard bounded each caller and nothing bounded the resource. A cloud provider has a
    different ceiling from a local box, which is why this is declared per provider rather
    than as one number for the gateway: a single global value would either strangle the
    cloud path or leave the local box unprotected.

    Absent, non-numeric or <= 0 means "no declared ceiling". LCP deliberately does not
    invent a capacity for an upstream it knows nothing about — that would bake THIS
    deployment's numbers into the product.
    """
    raw = (provider_cfg or {}).get("max_streams")
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def first_byte_timeout(profile_cfg: dict, step: dict, config=None) -> float | None:
    """The FIRST-BYTE budget for one chain step, or None for no budget.

    Behaviour this exists for (2026-11-15, postmortem
    ``okf-homelab-documentation/local-ai/playbooks-glm-queue-saturation-postmortem-20261114``):
    a request sent to a local engine whose admission queue is already deep sits
    in that queue producing nothing. LCP's relay ceiling is 900 s precisely
    because a legitimate long-context cloud compression can take 8-9 minutes
    before its first byte — but that same tolerance is what let a queued local
    request hang for 15 minutes. The budget is therefore PER STEP: "try this
    provider for N seconds; if it has produced nothing, move to the next in
    line".

    Precedence:
      1. the chain step's own ``timeout_s``   (finest: this hop only)
      2. the profile's ``step_timeout_s``     (the usual home — the latency
         budget belongs to the CALLER, not the provider: an l1/l2 agent turn
         tolerates a long prefill, a cron/titler call does not, and the same
         provider serves both)
      3. absent -> None -> the historical relay ceiling applies unchanged.

    Scope note: the budget is a STREAMING first-byte budget only. On a
    non-streaming request a first byte and the whole answer are the same
    read, so applying it there would silently become a total-request timeout
    and kill legitimately long generations. Non-streaming keeps the ceiling.
    """
    for src, key in ((step, "timeout_s"), (profile_cfg, "step_timeout_s")):
        if not isinstance(src, dict):
            continue
        raw = src.get(key)
        if raw is None:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def _relax_socket_timeout(resp, seconds: float) -> None:
    """Raise the live socket's timeout after the first byte arrived.

    Best-effort: this only reaches into ``http.client`` internals to let a
    legitimately long generation continue past the first-byte budget. If the
    socket cannot be reached, the request simply keeps the original timeout —
    which is the pre-existing behaviour, never a new failure.
    """
    try:
        sock = resp.fp.raw._sock
        sock.settimeout(max(float(seconds), 30.0))
    except Exception:  # noqa: BLE001 — never fail a request over a timeout tweak
        pass


# Substrings that identify an insufficient-balance / out-of-credits response from
# a provider. The vocabulary now lives in ONE place (`refusal.CREDITS_MARKERS`) so
# the HTTP path and the agy ACP path cannot drift apart — see CUR-410. Kept as a
# module alias because this name is referenced by existing tests.
_CREDITS_MARKERS = relay_refusal.CREDITS_MARKERS


def _is_credits_error(error_body: str, status: int) -> bool:
    """Return True when a provider error body indicates an out-of-credits state.

    The opencode API returns a ``CreditsError`` (often with an HTTP 401/403 or
    402) when the workspace balance is exhausted. These should trip the circuit
    breaker rather than be treated as a plain auth failure or a bad request.
    """
    return relay_refusal.is_credits_prose(error_body, status)


def _is_over_capacity_error(error_body: str, status: int) -> bool:
    """True when a provider refused the request for concurrency, not for a fault.

    Measured 2026-12-06 against the local engine running ``--max-inflight 4``:

        HTTP 429  {"error": {"code": "max_inflight_exceeded",
                             "message": "too many model requests in progress;
                                         retry after a request finishes"}}

    An HTTP 429 alone is ambiguous — a vendor quota and a full server both use
    it. The body's code/message is what separates them, and the difference
    matters: a full box must not trip the breaker (it is healthy) and must not be
    retried with backoff (the retry is refused again). Matched on the code
    string, then on the message, so a proxy that keeps only one still classifies.

    The marker list lives in `refusal.OVER_CAPACITY_MARKERS` so this path and the
    relay-header path cannot drift apart (CUR-410).
    """
    return relay_refusal.is_over_capacity_prose(error_body, status)


def _is_bare_4xx(error_body: str) -> bool:
    """True when a 4xx error body carries no descriptive error message.

    A bare 4xx (empty body, or JSON with no ``error``/``message`` field) is
    ambiguous — we cannot conclude the request body is the problem. Providers
    sometimes return a minimal envelope (e.g. opencode's
    ``{"object":"error","model":"deepseek-v4-flash"}``) for transient or
    content-specific rejections. Treating these as fatal bad requests aborts
    the whole chain even when healthy fallbacks exist; instead they should
    fall through to the next provider.

    A body that DOES carry an ``error`` or ``message`` field (e.g.
    ``{"error":"bad"}`` or ``{"error":{"message":"..."}})`` is NOT bare — it
    describes the problem, so it stays a fatal bad request.
    """
    body = (error_body or "").strip()
    if not body:
        return True
    try:
        data = json.loads(body)
    except Exception:
        # Non-JSON body: bare only when trivially short (no real message);
        # otherwise it likely carries a human-readable reason.
        return len(body) < 20
    if isinstance(data, dict):
        if "error" in data or "message" in data:
            return False
        return True
    return False


# ── Tool Stripping ───────────────────────────────────────────────────────────

def strip_forbidden_tools(body: dict, forbidden: list[str] | None) -> tuple[dict, list[str]]:
    """Remove forbidden tools from the request body. Returns (modified_body, blocked_tools)."""
    if forbidden is None:
        # ALL tools forbidden — strip everything
        blocked = []
        if "tools" in body and body["tools"]:
            blocked = [t.get("function", {}).get("name", "unknown") for t in body["tools"]]
            body["tools"] = []
        return body, blocked

    if not forbidden or "tools" not in body or not body["tools"]:
        return body, []

    blocked = []
    kept = []
    for tool in body["tools"]:
        name = tool.get("function", {}).get("name", "")
        if name in forbidden:
            blocked.append(name)
        else:
            kept.append(tool)

    body["tools"] = kept
    return body, blocked


# ── Prefix Cache Normalization ───────────────────────────────────────────────

def normalize_messages_for_cache(messages: list[dict]) -> list[dict]:
    """Make the cacheable prefix deterministic across requests.

    DeepSeek/OpenAI cache from token 0. Any difference in the prefix
    (trailing whitespace, different tool ordering) breaks the cache.
    This normalizes so identical logical prompts produce identical
    token sequences — maximizing cache-hit rate.

    IMPORTANT: Preserves tool_call_id on tool messages — providers require it.
    IMPORTANT: Preserves reasoning_content on assistant messages — DeepSeek
    thinking mode requires this field to be passed back in conversation history.
    """
    normalized = []
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if role == "system" and isinstance(content, str):
            content = content.rstrip()
        if role == "tool":
            # Preserve tool_call_id — providers require it for validation
            normalized.append({
                "role": role,
                "content": content,
                "tool_call_id": msg.get("tool_call_id", ""),
            })
        elif role == "assistant" and msg.get("tool_calls"):
            # Preserve tool_calls on assistant messages so sanitize_messages()
            # can match them to tool responses. Without this, normalize strips
            # tool_calls → sanitize orphans all tool messages → conversation
            # collapses to flat user/assistant history → provider sees no tool
            # context and stops responding mid-stream.
            entry = {
                "role": role,
                "content": content,
                "tool_calls": msg["tool_calls"],
            }
            if "reasoning_content" in msg:
                entry["reasoning_content"] = msg["reasoning_content"]
            if msg.get("name"):
                entry["name"] = msg["name"]
            normalized.append(entry)
        else:
            entry = {"role": role, "content": content}
            # DeepSeek thinking mode requires reasoning_content to be passed
            # back in subsequent requests — omit it and get HTTP 400.
            # Must include the field even when empty (falsy), because providers
            # (especially OpenCode's proxy) validate field presence, not the value.
            if role == "assistant" and "reasoning_content" in msg:
                entry["reasoning_content"] = msg["reasoning_content"]
            if msg.get("name"):
                entry["name"] = msg["name"]
            normalized.append(entry)
    return normalized


def normalize_tools_for_cache(tools: list[dict]) -> list[dict]:
    """Sort tool definitions by function name for deterministic ordering."""
    if not tools:
        return tools
    return sorted(tools, key=lambda t: t.get("function", {}).get("name", ""))


def has_image_content(messages: list[dict]) -> bool:
    """Return True if any message contains an image_url content block."""
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if block.get("type") == "image_url":
                    return True
    return False


# ── Message Sanitization ─────────────────────────────────────────────────────

def _stream_chunk_signals(raw: bytes) -> tuple[bool, bool]:
    """Classify one coalesced SSE chunk: ``(has_output, has_terminal)``.

    ``has_output`` — the provider produced something the caller can use: a
    non-empty ``delta.content``, a legacy ``message.content``, or a
    ``tool_calls`` delta (a tool-calling turn legitimately carries no text).
    ``has_terminal`` — the frame carries a non-null ``finish_reason`` or the
    ``[DONE]`` sentinel, i.e. the provider considers the turn over.

    Unknown shapes are treated as no-signal, never as output: the caller only
    concludes "empty" when the stream ENDED without ever producing content.
    """
    has_output = False
    has_terminal = False
    text = raw.decode("utf-8", errors="replace")
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload:
            continue
        if payload == "[DONE]":
            has_terminal = True
            continue
        try:
            frame = json.loads(payload)
        except (ValueError, TypeError):
            continue
        if not isinstance(frame, dict):
            continue
        usage = frame.get("usage")
        if isinstance(usage, dict) and (usage.get("completion_tokens") or 0) > 0:
            # Tokens were actually generated: this is not an empty turn, whatever
            # ended up in ``content`` (a reasoning model that spent its whole
            # budget thinking looks like this).
            has_output = True
        for choice in frame.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            if choice.get("finish_reason"):
                has_terminal = True
            for holder in (choice.get("delta"), choice.get("message")):
                if not isinstance(holder, dict):
                    continue
                if holder.get("tool_calls") or holder.get("function_call"):
                    has_output = True
                if holder.get("reasoning_content") or holder.get("reasoning"):
                    # The provider IS producing; empty ``content`` here is a
                    # token-budget outcome, not a dead provider. Retrying the
                    # same body on another provider would spend real quota to
                    # fail identically.
                    has_output = True
                content = holder.get("content")
                if isinstance(content, str) and content.strip():
                    has_output = True
                elif isinstance(content, list) and content:
                    has_output = True
    return has_output, has_terminal


#: How far the streaming peek will look for the first usable delta before it
#: gives up and hands the stream over unjudged. Bounded on purpose: a wire may
#: legitimately emit keepalives for a long prefill, and blocking on that is the
#: 240 s stall this code exists to avoid.
_EMPTY_STREAM_PEEK_CHUNKS = 40
_EMPTY_STREAM_PEEK_BYTES = 65536


def peek_stream_output(reader) -> tuple[list[bytes], str]:
    """Read the head of a stream and decide whether it carries any output.

    Returns ``(buffered_chunks, verdict)`` where verdict is:

    * ``"output"``  — a usable delta arrived (or the peek budget ran out).
      Deliver the buffered chunks and the rest of the stream unchanged.
    * ``"empty"``   — the provider TERMINATED the turn without ever emitting
      content or a tool call. This is the streaming half of CUR-390: HTTP 200,
      a role delta, ``finish_reason: stop``, nothing else. Hermes cannot use it
      and retries the same body, so it must fail over BEFORE the first byte
      reaches the client.
    * ``"empty_exhausted"`` — the same empty turn, detected a different way: the
      reader ENDED (EOF) without ever producing content or a tool call. CUR-397.
      Callers treat it exactly like ``"empty"``; it is a separate verdict only
      so the counter can report the cause, not just the fact.
    * ``"unknown"`` — nothing conclusive inside the peek budget; hand over.

    Two ways a stream can end with nothing, and they must be distinguished from
    the budget case (CUR-397):

    * a terminal frame arrived (``finish_reason``) with no content — ``"empty"``;
    * the reader was EXHAUSTED with no content — also ``"empty"``. This was the
      hole: ``StopIteration`` set neither flag, fell through to ``"unknown"``,
      and the caller only raises on ``"empty"``, so a zero-frame response became
      a 200 recorded as ``success=1, completion_tokens=0`` and the turn died at
      the client with no output and no message.

    The peek BUDGET running out is the only remaining ``"unknown"``: a wire may
    legitimately emit keepalives through a long prefill, and treating that as
    empty is the 240 s stall this code exists to avoid. Exhaustion is different
    in kind — the reader has ended, so no more frames are coming, and the peek
    has proven exactly as much as one that saw ``finish_reason``.

    Never raises on the stream itself: a read failure inside the peek is handed
    over unjudged. ``ClientDisconnectedError`` is the one exception that
    propagates — a gone client is not a provider verdict.
    """
    buf: list[bytes] = []
    total = 0
    has_output = False
    has_terminal = False
    exhausted = False
    for _ in range(_EMPTY_STREAM_PEEK_CHUNKS):
        try:
            chunk = next(reader)
        except StopIteration:
            exhausted = True
            break
        except ClientDisconnectedError:
            # The CLIENT left while the stream was still silent (typically while
            # queued behind a saturated upstream). That is not a statement about
            # the provider's content: propagating lets try_chain abort without
            # recording a provider success or failure, and stops the handler
            # from recording an empty-provider ledger row for a client cancel.
            raise
        except Exception:  # noqa: BLE001 — the relay reports real read errors
            # A read FAILURE is not proof of an empty turn: a broken socket, a
            # reset upstream or a decoding error must not be laundered into an
            # empty-response verdict, which would blame the provider's content
            # for a transport fault. Leave ``exhausted`` False so this falls
            # through to "unknown" and is handed over unjudged.
            return buf, "unknown"
        raw = chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8", "replace")
        buf.append(raw)
        total += len(raw)
        out, term = _stream_chunk_signals(raw)
        has_output = has_output or out
        has_terminal = has_terminal or term
        if has_output:
            return buf, "output"
        if has_terminal:
            return buf, "empty"
        if total >= _EMPTY_STREAM_PEEK_BYTES:
            break
    if has_output:
        return buf, "output"
    if has_terminal:
        return buf, "empty"
    if exhausted:
        # The stream ENDED without ever producing content or a tool call. Same
        # FACT as a bare finish_reason — an empty turn — but a different CAUSE,
        # and the cause is what an operator needs: "the provider answered and
        # stopped" is a content problem, "the provider answered nothing at all"
        # is a wire or session problem. Kept as its own verdict so the caller
        # can label the counter without guessing from buffered bytes.
        return buf, "empty_exhausted"
    return buf, "unknown"


def is_empty_completion(resp) -> bool:
    """True when a 2xx NON-STREAMING body carries no assistant output at all.

    A provider that answers HTTP 200 with an empty message is not a success:
    Hermes sees no text and no tool call, records "[interrupt: no assistant
    output]" and retries the same body, while the ledger records
    ``success=1, completion_tokens=0`` (CUR-390). Raising at this point makes
    the chain fail over BEFORE the empty body is returned to the caller.

    Deliberately narrow — only a parseable OpenAI-style body with ``choices``
    is judged, because guessing "empty" about an unrecognised shape is how a
    proxy starts eating real answers. A turn carrying tool_calls, or any
    non-whitespace content (string or multi-part list), is never empty.
    """
    if not isinstance(resp, dict):
        return False
    choices = resp.get("choices")
    if not isinstance(choices, list) or not choices:
        return False
    first = choices[0]
    if not isinstance(first, dict):
        return False
    message = first.get("message")
    if isinstance(message, dict):
        if message.get("tool_calls") or message.get("function_call"):
            return False
        # A reasoning model that spent its entire budget thinking returns
        # content="" with reasoning set. The provider DID generate; calling that
        # "empty" would fail a healthy provider over to a peer that fails the
        # same way, one quota unit later. (Measured: deepseek-flash with
        # max_tokens=24 answers only in reasoning_content.)
        if message.get("reasoning_content") or message.get("reasoning"):
            return False
        content = message.get("content")
    else:
        # Some providers put the text on the choice itself (legacy shape).
        content = first.get("text")
    if isinstance(content, str) and content.strip():
        return False
    if isinstance(content, list) and content:
        return False
    usage = resp.get("usage")
    if isinstance(usage, dict) and (usage.get("completion_tokens") or 0) > 0:
        # Real tokens were billed — the answer exists even if content is blank.
        return False
    return True


def stream_delivered_output(raw) -> bool:
    """True when a delivered SSE buffer carried any usable assistant output.

    Uses the same signal test as ``peek_stream_output`` and the post-handover
    audit: prose, a tool/function call (including partial argument fragments),
    reasoning deltas, or billed output tokens. The handler uses this so a
    reasoning-only stream (or a tool-call fragment stream) is not later
    misclassified as ``ProviderEmptyResponseError`` just because the final usage
    chunk never arrived or ``delta.content`` was empty.
    """
    if not raw:
        return False
    if isinstance(raw, str):
        raw = raw.encode("utf-8", "replace")
    return _stream_chunk_signals(raw)[0]


def delivered_turn_is_empty(text, tool_calls, completion_tokens) -> bool:
    """True when a STREAM that already reached the client carried no turn.

    The post-handover counterpart of ``is_empty_completion``. Both the pipeline
    audit (breaker + counter) and the handler's ledger row must agree on what
    "nothing happened" means, so the predicate lives here once.

    2026-12-11: a TP=2 engine deadlocked, held three requests for 601 s each,
    then EOF'd with no bytes at all. The peek had already handed the stream over
    (verdict ``unknown``), so nothing raised, ``try_chain`` called
    ``record_success``, and the ledger wrote ``success=1, completion_tokens=0``
    — 79 rows, 686 minutes of client wall clock, breaker never tripped, lane
    stayed first in the chain for 9.5 h.
    """
    if (text or "").strip():
        return False
    if tool_calls:
        return False
    try:
        if int(completion_tokens or 0) > 0:
            return False
    except (TypeError, ValueError):
        # An unparseable token count is not evidence of an empty turn.
        return False
    return True


def capture_reasoning_from_response(response_body: dict) -> None:
    """Capture reasoning_content from a non-streaming provider response.

    DeepSeek returns ``choices[0].message.reasoning_content`` alongside
    ``tool_calls``. We store it keyed by tool_call_id so a later request whose
    client stripped reasoning_content can be rehydrated with the real content.
    Best-effort; never raises.
    """
    try:
        message = (response_body or {}).get("choices", [{}])[0].get("message", {})
        reasoning = message.get("reasoning_content")
        tool_calls = message.get("tool_calls") or []
        ids = [tc.get("id", tc.get("tool_call_id")) for tc in tool_calls
               if tc.get("id", tc.get("tool_call_id"))]
        if ids and reasoning:
            from .reasoning_store import get_reasoning_store
            resolve_service("reasoning_store", fallback=get_reasoning_store).capture(ids, reasoning)
    except Exception:
        pass


def capture_reasoning_from_sse(raw_bytes: bytes) -> None:
    """Capture reasoning_content from a streaming (SSE) provider response.

    SSE deltas carry ``reasoning_content`` and ``tool_calls`` across chunks.
    We accumulate reasoning deltas and pair them with any tool_call ids seen
    in the same response, storing the real content keyed by tool_call_id.
    Best-effort; never raises.
    """
    try:
        text = raw_bytes.decode("utf-8", errors="replace")
        reasoning_buf: list[str] = []
        tool_ids: list[str] = []
        for line in text.split("\n"):
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if not data_str or data_str == "[DONE]":
                continue
            try:
                obj = json.loads(data_str)
            except Exception:
                continue
            for choice in obj.get("choices", []):
                delta = choice.get("delta") or {}
                rc = delta.get("reasoning_content")
                if rc:
                    reasoning_buf.append(rc)
                for tc in delta.get("tool_calls") or []:
                    tc_id = tc.get("id", tc.get("tool_call_id"))
                    if tc_id:
                        tool_ids.append(tc_id)
        if tool_ids and reasoning_buf:
            from .reasoning_store import get_reasoning_store
            resolve_service("reasoning_store", fallback=get_reasoning_store).capture(tool_ids, "".join(reasoning_buf))
    except Exception:
        pass


def ensure_thinking_reasoning_content(messages: list[dict], model: str,
                                      config) -> list[dict]:
    """Ensure tool-calling assistant turns carry a ``reasoning_content`` key.

    Per the official DeepSeek thinking-mode docs:
      - For requests carrying the ``tools`` parameter, ``reasoning_content``
        must be passed back on assistant messages that performed a tool call.
        Omitting it returns HTTP 400: "The `reasoning_content` in the thinking
        mode must be passed back to the API."
      - For assistant turns WITHOUT a tool call, ``reasoning_content`` is
        ignored by the API — no injection needed.

    The gateway preserves ``reasoning_content`` when the client sends it, but
    clients (agents / Copilot) often strip it when rebuilding multi-turn
    history. Two recovery layers:
      1. Rehydrate from the reasoning store — LCP remembers the real content
         keyed by tool_call_id (captured when the provider returned it) and
         re-attaches it, so the genuine chain-of-thought is passed back.
      2. Fallback: inject an empty string as a presence placeholder when no
         stored content exists, since DeepSeek's validation is on field
         presence for this error path.

    Only applied when the target model declares ``supports_thinking: true`` in
    ``model_limits`` (e.g. deepseek-v4-pro / deepseek-v4-flash).
    """
    try:
        limits = config.get_model_limits(model) if hasattr(config, "get_model_limits") else None
        supports_thinking = bool((limits or {}).get("supports_thinking", False))
    except Exception:
        supports_thinking = False
    if not supports_thinking:
        return messages

    # Layer 1: reattach genuinely captured reasoning content (by tool_call_id)
    try:
        from .reasoning_store import get_reasoning_store
        messages = resolve_service("reasoning_store", fallback=get_reasoning_store).rehydrate(messages)
    except Exception:
        pass

    # Layer 2: presence fallback for any tool-call turn still missing it
    for msg in messages:
        # Docs: only tool-calling assistant turns require reasoning_content.
        if msg.get("role") == "assistant" and msg.get("tool_calls") \
                and "reasoning_content" not in msg:
            msg["reasoning_content"] = ""
    return messages


# ── Per-chain bad-request memory ──────────────────────────────────────────
#
# A provider can reject a request as "invalid" (HTTP 400) for a reason that is
# request-shaped rather than provider-wide — e.g. a long tool-calling history
# whose reasoning_content a client stripped. Re-sending the *same* body to the
# *same* provider will fail identically, so that provider is skipped for the
# lifetime of the chain (cheap, no wasted round-trips). The next chain member
# gets a genuinely independent chance, and the chain is NOT aborted.
#
# Entry count / message are bounded so logging stays legible.
_BAD_REQUEST_MAX_ENTRIES = 256
_BAD_REQUEST_MSG_MAXLEN = 600

_bad_request_lock = threading.Lock()
_bad_request_this_chain: dict[str, str] = {}


def _bad_request_key(provider_name: str, base_url: str, model: str) -> str:
    """Cache key: the model is part of it because a chain can reuse a provider
    with different models."""
    return f"{provider_name}|{base_url}|{model}"


def _remember_bad_request(provider_name: str, base_url: str, model: str,
                          err: str) -> str:
    """Record that (provider, base_url, model) rejected THIS request body as
    invalid, and return the (truncated) message for the final error."""
    msg = (err or "")[:_BAD_REQUEST_MSG_MAXLEN]
    key = _bad_request_key(provider_name, base_url, model)
    with _bad_request_lock:
        if len(_bad_request_this_chain) >= _BAD_REQUEST_MAX_ENTRIES:
            _bad_request_this_chain.clear()
        _bad_request_this_chain[key] = msg
    return msg


def sanitize_messages(messages: list[dict]) -> list[dict]:
    """Fix malformed conversation histories before forwarding to providers.

    Two cases handled:
      1. Dangling assistant tool_calls (no matching tool response) ->
         remove the tool_calls AND the orphaned tool responses.
      2. Orphaned tool messages (tool_call_id not declared by any assistant) ->
         remove the orphaned tool messages.

    This prevents deepseek 400 errors:
      - 'missing field tool_call_id' (tool msg without id)
      - 'tool must be a response to preceding tool_calls' (tool msg with no
        assistant that declared the call)
    """
    if not messages:
        return messages

    # Build set of all tool_call_ids declared by assistant messages
    declared_ids = set()
    for msg in messages:
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            for tc in msg["tool_calls"]:
                tc_id = tc.get("id", tc.get("tool_call_id"))
                if tc_id:
                    declared_ids.add(tc_id)

    # Build set of tool_call_ids referenced by tool messages
    referenced_ids = set()
    for msg in messages:
        if msg.get("role") == "tool" and msg.get("tool_call_id"):
            referenced_ids.add(msg["tool_call_id"])

    # Dangling = declared by assistant but never answered by tool msg
    dangling_declared = declared_ids - referenced_ids
    # Orphaned = referenced by tool msg but never declared by assistant
    orphaned_referenced = referenced_ids - declared_ids

    if not dangling_declared and not orphaned_referenced:
        return messages

    ids_to_remove = dangling_declared | orphaned_referenced

    sanitized = []
    for msg in messages:
        if msg.get("role") == "tool" and msg.get("tool_call_id") in ids_to_remove:
            # Convert orphaned tool response to user message (preserve context)
            sanitized.append({"role": "user", "content": msg.get("content", "")})
            continue
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            kept_calls = [
                tc for tc in msg["tool_calls"]
                if tc.get("id", tc.get("tool_call_id")) not in ids_to_remove
            ]
            if kept_calls:
                sanitized.append({**msg, "tool_calls": kept_calls})
            elif msg.get("content"):
                sanitized.append({**msg, "tool_calls": None})
            # else: drop assistant msg that only had dangling tool_calls
        else:
            sanitized.append(msg)

    logger.warning(
        "messages_sanitized",
        dangling_declared=len(dangling_declared),
        orphaned_referenced=len(orphaned_referenced),
        converted_to_user=len(orphaned_referenced),
        removed_ids=len(ids_to_remove),
        original_len=len(messages),
        sanitized_len=len(sanitized),
    )
    return sanitized


# ── Cost Calculation ─────────────────────────────────────────────────────────

#: Where a cache-hit count can appear in a provider's ``usage`` block, in
#: preference order. Paths may be dotted.
#:
#: ``prompt_tokens_details.cached_tokens`` is the OpenAI-compatible nested
#: location, and **both OpenCode and CommandCode use it** (verified live
#: 2026-09-26: a repeated ~2k-token prefix returned ``cached_tokens: 2048`` and
#: ``1920`` respectively, matching each vendor's own cache-read counter).
#: Reading only the flat field silently scored every cached token as a miss,
#: which priced ~94% of prompt volume at the full input rate — a ~10x cost
#: overstatement on both providers.
_CACHE_HIT_FIELDS: tuple[str, ...] = (
    "prompt_cache_hit_tokens",              # DeepSeek native / OpenAI legacy
    "prompt_tokens_details.cached_tokens",  # OpenAI-compatible nested
    "cache_read_input_tokens",              # Anthropic
)


def _read_path(container: dict, path: str):
    """Read a possibly-dotted path out of nested dicts; None when absent."""
    node = container
    for part in path.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
        if node is None:
            return None
    return node


def read_cache_hit_tokens(provider_name: str, response_body: dict | None,
                          config) -> int:
    """Read cache-hit tokens from a provider response.

    Sets are tried in order: the provider's configured ``hit_field`` (which may
    be a dotted path), then the known spellings in ``_CACHE_HIT_FIELDS``. A
    field that is *present* wins even when it is 0 — a reported zero is
    authoritative, and only an absent field falls through to the next candidate.

    Returns 0 when the provider reports no cache information at all, which is
    the honest reading: the caller then treats every prompt token as a miss.
    """
    if response_body is None:
        return 0
    usage = response_body.get("usage", {})
    if not isinstance(usage, dict):
        return 0

    candidates: list[str] = []
    if hasattr(config, "get_provider_cache_config"):
        cc = config.get_provider_cache_config(provider_name)
        if isinstance(cc, dict) and cc.get("hit_field"):
            candidates.append(str(cc["hit_field"]))
    candidates.extend(_CACHE_HIT_FIELDS)

    for field in candidates:
        value = _read_path(usage, field)
        if value is None:
            continue
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            continue
    return 0


def _lookup_pricing(config, provider: str, model: str) -> dict | None:
    """Resolve a pricing row without ever raising. Returns a dict or ``None``.

    Prefers the config's registry-aware ``resolve_pricing`` (one price serves
    every provider spelling of one model) and falls back to ``get_pricing``
    for duck-typed configs that predate it. A non-dict return — a stub config
    whose attributes are mocks — is treated as "no answer" rather than being
    used for arithmetic.
    """
    for name in ("resolve_pricing", "get_pricing"):
        resolver = getattr(config, name, None)
        if not callable(resolver):
            continue
        try:
            row = resolver(provider, model)
        except Exception:  # noqa: BLE001 — a pricing miss is not fatal here
            continue
        if isinstance(row, dict):
            return row
    return None


def calculate_cost(provider: str, model: str, body: dict, response_body: dict | None,
                   config) -> dict:
    """Calculate token usage and cost from request+response.

    Tries the plugin registry first (for plugin-provided cost tracking),
    then falls back to the generic config-based pricing — which resolves
    through the model registry, so every provider spelling of one model is
    priced from the same row.

    **A missing price is not an error.** Returning a $0 row (and logging
    ``pricing_unresolved``) keeps the token counts and the request record
    while refusing to throw away a completion the upstream already produced
    and already billed for. This call sits on the response path: raising here
    turned a successful answer into an HTTP 500 LCP-4001.
    """
    usage = response_body.get("usage", {}) if response_body else {}
    prompt_tokens = usage.get("prompt_tokens", 0)
    completion_tokens = usage.get("completion_tokens", 0)
    cache_hit = read_cache_hit_tokens(provider, response_body, config)
    cache_miss = usage.get("prompt_cache_miss_tokens",
                           prompt_tokens - cache_hit if prompt_tokens > cache_hit else 0)

    # Billing timestamp. DeepSeek bills peak vs off-peak by REQUEST time, so the
    # rate triple is chosen from this moment. Cost is computed on the response
    # path — seconds after the request — so "now" is the request window barring
    # a request that straddles a boundary.
    request_ts = datetime.now(timezone.utc)

    usage_for_plugin = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "prompt_cache_hit_tokens": cache_hit,
        "prompt_cache_miss_tokens": cache_miss,
        "__ts": request_ts,
    }

    # Try plugin registry first
    plugin_cost = resolve_service("pricing", fallback=get_registry).calculate_cost(provider, model, usage_for_plugin)
    if plugin_cost is not None:
        return {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cache_hit_tokens": cache_hit,
            "cache_miss_tokens": cache_miss,
            "cost": round(plugin_cost, 8),
            "priced": True,
        }

    # Fall back to config-based pricing (registry-aware, never fatal).
    pricing = _lookup_pricing(config, provider, model)
    if pricing is None:
        logger.warning("pricing_unresolved", provider=provider, model=model,
                       reason="no plugin or config price — recording $0")
        return {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cache_hit_tokens": cache_hit,
            "cache_miss_tokens": cache_miss,
            "cost": 0.0,
            "priced": False,
        }

    rates = select_rates(pricing, request_ts)
    cache_hit_cost = (cache_hit / 1_000_000) * rates["cache_hit"]
    cache_miss_cost = (cache_miss / 1_000_000) * rates["cache_miss"]
    output_cost = (completion_tokens / 1_000_000) * rates["output"]

    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cache_hit_tokens": cache_hit,
        "cache_miss_tokens": cache_miss,
        "cost": round(cache_hit_cost + cache_miss_cost + output_cost, 8),
        "priced": True,
    }


# ── Request Forwarding ───────────────────────────────────────────────────────

#: Wire formats a provider step can speak. ``openai`` is the historical
#: (and still default) ``/chat/completions`` + Bearer shape; ``anthropic`` is
#: the Messages API shape required by ``claude-*`` on providers such as
#: commandcode (which answers 403 on /chat/completions for those models).
OPENAI_WIRE = "openai"
ANTHROPIC_WIRE = "anthropic"
#: LCP speaks ACP to Google's own `agy` binary over stdio; no HTTP hop exists.
AGY_ACP_WIRE = "agy_acp"
#: LCP spawns OpenAI's own `codex exec --json`; no HTTP hop exists.
CODEX_EXEC_WIRE = "codex_exec"


def _provider_row(provider_cfg: dict, config: Any = None) -> dict:
    """The provider's own config entry, or ``{}``.

    The ``provider_cfg`` handed to ``forward_request`` is a CHAIN STEP
    (``{provider, model, base_url, first_byte_timeout}``): it does NOT carry the
    provider row's settings. Anything configured per provider — ``wire``,
    ``interactive_only``, limits — has to be read from ``config.providers[name]``
    or it never reaches the wire. Same trap, same remedy as
    ``_upstream_read_timeout``.
    """
    name = provider_cfg.get("provider") if isinstance(provider_cfg, dict) else None
    if not name or config is None:
        return {}
    providers = getattr(config, "providers", None)
    if providers is None:
        providers = (getattr(config, "raw", None) or {}).get("providers")
    row = (providers or {}).get(name)
    return row if isinstance(row, dict) else {}


def _chain_has_available_trim_lane(chain, body, config, cb, profile_name: str) -> bool:
    """True when the chain holds an AVAILABLE trim-capable (ACP) lane.

    A trim-capable lane is one that speaks the AGY ACP wire: wire_agy_acp
    shrinks an oversized body down to ``AGY_PROMPT_BYTE_LIMIT`` and can serve a
    conversation far larger than any static ``context_window``. The context
    pre-flight uses this to decide whether an over-window request is genuinely
    unserviceable (hard-413) or merely needs the trim lane to do its job
    (warn-only). Availability is judged the same way ``try_chain`` does — the
    lane only counts if the circuit breaker currently lets it serve, because a
    breaker-open trim lane can't rescue the request and the body would just hit
    the same 400 wall one hop later.
    """
    body = body or {}
    for step in chain or []:
        if not isinstance(step, dict):
            continue
        provider = step.get("provider") or ""
        step_wire = _select_wire_format(step, body, config)
        if step_wire not in (AGY_ACP_WIRE, CODEX_EXEC_WIRE):
            continue
        base_url = step.get("base_url") or _provider_row(step, config).get("api_base", "")
        model = step.get("model") or ""
        try:
            if cb is None or cb.is_available(provider, base_url, profile_name):
                return True
        except Exception:  # noqa: BLE001 — availability must never break routing
            return True  # fail open: let the trim lane try
    return False


def _select_wire_format(provider_cfg: dict, body: dict, config: Any = None) -> str:
    """Pick the wire format for this hop.

    An explicit ``wire`` key on the provider step wins (``anthropic``/``messages``
    or ``openai``/``chat``); the operator sets it when a model id alone is not
    enough to tell. Otherwise the model id decides: anything ``claude*`` /
    ``anthropic*`` speaks the Messages API.

    Defaults to the OpenAI wire — an unknown or absent step never changes the
    historical behavior.
    """
    override = provider_cfg.get("wire") if isinstance(provider_cfg, dict) else None
    if not override:
        # Fall back to the provider ROW: a UI preset stores "wire": "agy_acp"
        # there, and chain steps never repeat it.
        row = _provider_row(provider_cfg, config)
        override = row.get("wire")
        if not override:
            # Last resort: the subscription TYPES imply their wire. A row saved
            # before "wire" was persisted (or hand-edited) must not silently fall
            # back to the OpenAI HTTP wire with an api_base that is empty.
            ptype = str(row.get("type") or (provider_cfg.get("type")
                                            if isinstance(provider_cfg, dict) else "") or "").lower()
            if ptype in ("gemini", "gemini_sub"):
                override = AGY_ACP_WIRE
            elif ptype in ("chatgpt", "chatgpt_sub"):
                override = CODEX_EXEC_WIRE
    if isinstance(override, str):
        value = override.strip().lower()
        if value in ("anthropic", "messages", "anthropic_messages", "anthropic_messages_api"):
            return ANTHROPIC_WIRE
        if value in ("agy", "agy_acp", "agy-acp", "acp", "antigravity"):
            return AGY_ACP_WIRE
        # No ``codeassist`` wire exists in this codebase: the Gemini subscription
        # is served by the agy binary over stdio ACP (handled above), so these
        # spellings always meant "the subscription wire". They previously returned
        # an UNDEFINED ``CODEASSIST_WIRE`` and raised NameError on any provider
        # that used them — proven by calling this function with wire="codeassist".
        # ``gemini_api`` must NOT be listed here: it is an HTTP vendor and rides
        # the OpenAI wire, selected by its own explicit "openai"/default path.
        if value in ("codeassist", "code_assist", "code-assist", "gemini", "gemini_sub"):
            return AGY_ACP_WIRE
        if value in ("codex", "codex_exec", "codex-exec", "chatgpt", "chatgpt_sub"):
            return CODEX_EXEC_WIRE
        if value in ("openai", "chat", "chat_completions", "openai_chat"):
            return OPENAI_WIRE
    model = ""
    if isinstance(body, dict):
        model = body.get("model") or ""
    if not model and isinstance(provider_cfg, dict):
        model = provider_cfg.get("model") or ""
    return ANTHROPIC_WIRE if is_anthropic_model(model) else OPENAI_WIRE


class _RelayStream:
    """Iterable byte-stream wrapper that carries a close-handle to the raw reader.

    Generators reject attribute assignment, so neither the raw relay generator
    nor the Anthropic-translated one can carry ``_lcp_upstream_reader`` directly.
    This thin wrapper exists only so the handler's cancel-on-disconnect path can
    close the RAW generator — the owner of the upstream socket — without relying
    on GeneratorExit propagating through a wrapper's yield (it never does, which
    is exactly why abandoned generations kept engines decoding into dead
    sockets during the 2026-11-26 retry storm).
    """

    __slots__ = ("_inner", "upstream_reader")

    def __init__(self, inner: Any, upstream_reader: Any) -> None:
        self._inner = inner
        self.upstream_reader = upstream_reader

    def __iter__(self) -> "_RelayStream":
        return self

    def __next__(self) -> Any:
        return next(self._inner)

    def close(self) -> None:
        close = getattr(self._inner, "close", None)
        if callable(close):
            close()


def _monitored_stream(reader: Any, head: Any, plugin, provider_name: str,
                      base_url: str, profile_name: str, cb) -> Any:
    """Deliver a stream untouched, then audit it once it has been consumed.

    The first-chunk peek in ``try_chain`` catches a quota banner that LEADS the
    stream, but a wire is free to emit a preamble chunk first (role delta,
    keepalive, reasoning) — and once the handler is writing SSE to the client
    the chain can no longer fail over: the bytes are gone. What made the
    operator's quota banner look like "no failover" was exactly this: a 200
    whose entire content was the warning, delivered as stream chunk two.

    So let the response go out and audit the CONCATENATED content when the
    reader is exhausted (or closed on a client disconnect). If the whole answer
    was a quota banner, record a breaker failure for the pair — the next request
    then fails over BEFORE the provider is touched, instead of every turn until
    the quota window resets being poisoned.

    Preserves the ``_RelayStream`` close/``upstream_reader`` contract so the
    handler's cancel-on-disconnect path still reaches the raw upstream socket.
    """
    inner = iter(reader)
    upstream = getattr(reader, "upstream_reader", None)
    buf: list[bytes] = []

    def _gen():
        completed = False
        try:
            if head is not None:
                buf.append(head if isinstance(head, bytes) else str(head).encode("utf-8", "replace"))
                yield head
            for chunk in inner:
                buf.append(chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8", "replace"))
                yield chunk
            completed = True
        except ClientDisconnectedError:
            # The client left mid-stream: the stream did not finish, so its
            # silence says nothing about the provider. Close-up (GeneratorExit)
            # lands in finally with completed False for the same reason.
            raise
        except Exception:
            # A provider-side read failure is still a failure of this stream;
            # keep auditing it as before rather than treating it as a cancel.
            completed = True
            raise
        finally:
            try:
                payload = b"".join(buf)
                reason = streamed_quota_banner(plugin, payload)
                if reason:
                    try:
                        cb.record_failure(provider_name, base_url, profile_name,
                                          error_type="ProviderCreditsError",
                                          error_reason=f"streamed quota banner: {reason}")
                    except Exception:  # noqa: BLE001 — breaker is not the response path
                        pass
                    logger.warning(
                        "chain_stream_quota_banner",
                        profile=profile_name,
                        provider=provider_name,
                        reason=reason,
                    )
                elif completed:
                    # The peek only judges the HEAD. A wire that emits a role
                    # delta (or keepalives) and then goes quiet for the whole
                    # relay ceiling reaches the client, so the peek's verdict is
                    # "unknown" — and on 2026-12-11 a TP=2 engine that had
                    # deadlocked returned exactly that: HTTP 200, no bytes for
                    # 601 s, then EOF. The turn was recorded success=1 with
                    # completion_tokens=0, so the breaker never tripped, the
                    # lane stayed first in the chain and every client burned its
                    # full read timeout before failing over. Audit the WHOLE
                    # stream here: if it produced no assistant output at all, it
                    # is the same FACT as the CUR-397 empty turn (the reader
                    # ended with nothing), so it is counted as `stream_exhausted`
                    # and the pair is marked broken for the NEXT request.
                    #
                    # Only a stream that ran to its end (or failed upstream)
                    # can prove the provider returned nothing. A stream the
                    # client disconnected from (or the handler closed early)
                    # has not finished; recording it as an empty response
                    # blamed healthy providers for client timeouts during
                    # saturation (2026-12-31: 4 of 5 empty ledger rows were
                    # client disconnects after reasoning deltas).
                    has_output, _ = _stream_chunk_signals(payload)
                    if not has_output:
                        empty_output.note(provider_name, "stream_exhausted")
                        try:
                            cb.record_failure(
                                provider_name, base_url, profile_name,
                                error_type="ProviderEmptyResponseError",
                                error_reason=("stream ended after handover with no "
                                              "assistant content or tool call"),
                            )
                        except Exception:  # noqa: BLE001 — breaker is not the response path
                            pass
                        logger.warning(
                            "chain_stream_empty_after_handover",
                            profile=profile_name,
                            provider=provider_name,
                            model=None,
                            bytes=len(payload),
                        )
            except Exception:  # noqa: BLE001 — an audit must never break the stream
                pass

    wrapped = _RelayStream(_gen(), upstream) if upstream is not None else _gen()
    return wrapped


def close_upstream_stream(reader: Any) -> None:
    """Close a streaming relay and the RAW upstream reader behind it. Never raises.

    The cancel-on-disconnect half of the 2026-11-26 retry-storm fix. The relay
    generator's own ``finally: resp.close()`` only runs when the generator is
    driven to exhaustion or explicitly closed — a client that vanishes mid-stream
    leaves it suspended at its yield, and the engine then keeps generating into a
    dead socket, holding a PARALLEL slot while every reconnect queues behind it.
    Closes both the relay (whose close delegates to its inner) and
    ``upstream_reader`` (the raw generator set by ``forward_request``); closing
    the upstream socket makes vLLM-derived engines abort the generation.
    """
    targets = [reader, getattr(reader, "upstream_reader", None)]
    for target in targets:
        if target is None:
            continue
        close = getattr(target, "close", None)
        if not callable(close):
            continue
        try:
            close()
        except Exception:  # noqa: BLE001 — cleanup must never fail the request path
            logger.debug("upstream_stream_close_failed", type=type(target).__name__)


def forward_request(provider_cfg: dict, body: dict, config, session_id: str | None = None,
                    client_socket: Any = None, headers: Any = None,
                    warning_sink: list | None = None):
    """Forward a request to a provider.

    If body['stream'] is True, returns (chunk_iterable, status_code) where
    chunk_iterable yields raw bytes as they arrive from the upstream.
    Otherwise returns (response_body_dict, status_code).

    ``client_socket`` (streaming only): the caller's connection. When given, the
    relay watches it for EOF alongside the upstream, so a client that gives up
    during a silent prefill is noticed in milliseconds instead of after the read
    timeout. Ignored on the non-streaming path, which is already bounded by one
    read deadline.

    ``session_id`` (optional): a stable per-conversation identifier forwarded as
    the ``x-opencode-session`` header. OpenCode requires this header to optimize
    its service; requests missing it may error (from 2026-09-06). The caller
    (handler) passes the client's header when present, else a stable per-profile
    ID so every outbound request carries it.

    A caller that passes NO session — the conversation titler does — would send
    no header at all, and OpenCode's Go route REJECTS that outright (400
    ``MissingSessionID``; the pay-as-you-go Models route tolerated it). For an
    OpenCode destination a per-provider default is therefore applied here rather
    than at each caller, so a request is never unroutable because a caller
    forgot. No other provider's headers change: the client handler already
    supplies a session on every round trip, and the default is gated on the
    destination (``_needs_session_header``).
    """
    api_key = ""
    provider_name = provider_cfg["provider"]
    if not session_id and _needs_session_header(provider_name,
                                                provider_cfg.get("base_url", "")):
        session_id = f"lcp-{provider_name}"
    # 1. Encrypted credential stored via the UI (sole source for provider keys)
    from .credential_store import get_credential_store
    store = resolve_service("credential_store", fallback=get_credential_store)
    api_key = ""
    if store is not None:
        api_key = store.get(provider_name) or ""
    # Local / self-hosted providers (e.g. llama.cpp, or any user-added endpoint)
    # run KEYLESS — the request is sent without an Authorization header. Only
    # the known API-keyed providers hard-require a stored key; a genuinely
    # keyed upstream without one then surfaces as a real ProviderAuthError
    # (a 401 from the upstream) instead of a synthetic ConfigError.
    if not api_key and _provider_needs_key(provider_name):
        raise ConfigError(
            f"No API key found for provider '{provider_name}'. "
            f"Add it in Models → Providers → Configuration."
        )

    streaming = body.get("stream", False)

    # Wire format for this hop. The OpenAI branch below must stay byte-identical
    # to the pre-Anthropic implementation (same URL, same headers in the same
    # order, same payload) — production risk has to be confined to the new
    # branch. tests/test_wire_anthropic.py asserts exactly that.
    wire = _select_wire_format(provider_cfg, body, config)
    anthropic_wire = wire == ANTHROPIC_WIRE
    wire_model = body.get("model") or provider_cfg.get("model") or ""

    if wire == AGY_ACP_WIRE:
        # ACP: no HTTP hop exists. Spawn the official agy binary, speak JSON-RPC
        # over stdio, and synthesise the OpenAI shape around its turn. The
        # caller's headers ride along because the interactive gate reads them
        # (X-LCP-Interactive); nothing else about them reaches agy.
        from .wire_agy_acp import forward_agy_acp
        # interactive_only lives on the provider row, never on the step.
        acp_cfg = {**_provider_row(provider_cfg, config), **provider_cfg}
        return forward_agy_acp(acp_cfg, body, headers=headers,
                               read_timeout=_upstream_read_timeout(provider_cfg, config),
                               warning_sink=warning_sink)

    if wire == CODEX_EXEC_WIRE:
        # ChatGPT subscription: no HTTP hop and no extractable key. Spawn the
        # official codex binary (`codex exec --json`), let it own the sign-in
        # under the provider's CODEX_HOME, and synthesise the OpenAI shape.
        from .wire_codex_exec import forward_codex_exec
        codex_cfg = {**_provider_row(provider_cfg, config), **provider_cfg}
        return forward_codex_exec(codex_cfg, body, headers=headers,
                                  read_timeout=_upstream_read_timeout(provider_cfg, config),
                                  warning_sink=warning_sink)

    if anthropic_wire:
        # Anthropic Messages API: POST {base}/messages with x-api-key +
        # anthropic-version (Bearer is rejected). The body must be translated:
        # system hoisted, tool_use/tool_result blocks, NO temperature,
        # max_tokens guaranteed. See src/api/wire_anthropic.py.
        url = f"{provider_cfg['base_url']}{ANTHROPIC_MESSAGES_PATH}"
        outbound_body = to_anthropic(body, wire_model)
        data = json.dumps(outbound_body).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            # Same product identity the OpenAI path sends. Verified by live probe
            # (2026-11-02) that it is accepted on /messages; an earlier invented UA
            # drew a Cloudflare "error code: 1010" that reads like a bad key, which
            # is why this is overridable per provider step rather than assumed.
            "User-Agent": provider_cfg.get("user_agent") or ANTHROPIC_USER_AGENT,
            "anthropic-version": ANTHROPIC_API_VERSION,
        }
        if session_id:
            headers["x-opencode-session"] = session_id
        if api_key:
            headers["x-api-key"] = api_key
    else:
        url = f"{provider_cfg['base_url']}/chat/completions"
        data = json.dumps(body).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "LLMControlPlane/1.0",
        }
        if session_id:
            headers["x-opencode-session"] = session_id
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    _read_timeout = _upstream_read_timeout(provider_cfg, config)
    # Per-step FIRST-BYTE budget (see first_byte_timeout). Streaming only: a step
    # that has produced nothing by the budget is abandoned so the chain can try
    # the next in line, while a step that DID start is relaxed to the full relay
    # ceiling so a legitimately long generation is never killed mid-stream.
    try:
        _budget = float(provider_cfg.get("first_byte_timeout") or 0) or None
    except (TypeError, ValueError):
        _budget = None
    if not streaming:
        _budget = None
    _open_timeout = _budget if _budget else _read_timeout
    try:
        try:
            resp = urllib.request.urlopen(req, timeout=_open_timeout)
        except TimeoutError as e:
            # ``urlopen`` waited for the RESPONSE HEAD and got nothing, so no
            # first byte has arrived at all. On a streaming step with a budget
            # that is precisely the deep-queue / long-prefill case this budget
            # exists for — the step is still WORKING, not faulty. Distinct from
            # the mid-stream timeout inside ``chunk_reader``: nothing has been
            # produced yet, so no generation is being killed mid-flight.
            #
            # Without this branch the TimeoutError escaped to the generic
            # handler below and came back as a plain ProviderTimeoutError
            # carrying the RELAY ceiling ("read timed out after 900s"), so the
            # chain took the ordinary timeout path and recorded a provider
            # FAILURE for a merely-busy lane, latching it degraded. Observed
            # live on staging 2026-11-15 with a 5s budget: the request 502'd at
            # 5.2s, the provider was marked failed, and no
            # chain_skip_step_timeout was emitted.
            if _budget:
                raise ProviderFirstByteTimeoutError(
                    f"Provider {provider_cfg['provider']} produced no first byte "
                    f"within its {_budget:.0f}s step budget"
                ) from e
            raise
        if streaming:
            # Return a closure that yields chunks and closes the response when done.
            # This avoids buffering the entire SSE stream in memory.
            #
            # Client-disconnect watch (2026-11-27): gate each read on BOTH sockets,
            # so a client that vanishes during a silent prefill is noticed in
            # milliseconds rather than after the read timeout. See
            # ClientDisconnectedError / _await_upstream.
            _client_sock = client_socket if _client_disconnect_watch_enabled() else None
            _upstream_sock = _upstream_raw_socket(resp) if _client_sock is not None else None
            _watch = _client_sock is not None and _upstream_sock is not None
            if _watch:
                # Resolve both descriptors ONCE. If either has no usable fd the
                # watch is simply off — a watcher that cannot watch must degrade
                # to the previous blocking behaviour, never to a failed request.
                try:
                    _upstream_sock.fileno()
                    _client_sock.fileno()
                except Exception:  # noqa: BLE001
                    _watch = False

            def chunk_reader():
                first = True
                # Deadline for upstream SILENCE. Once reads are gated by select()
                # the socket timeout never fires on its own, so the gap is
                # enforced here — preserving the previous semantics (and the
                # first-byte budget distinction) exactly.
                since = time.monotonic()
                try:
                    while True:
                        if _watch:
                            state = _await_upstream(_upstream_sock, _client_sock,
                                                    _read_timeout, since)
                            if state == "client_gone":
                                raise ClientDisconnectedError(
                                    f"client disconnected while {provider_cfg['provider']} "
                                    f"was still silent ({time.monotonic() - since:.1f}s in)"
                                )
                            if state == "timeout":
                                raise TimeoutError("upstream silent")
                            # ``resp.read(8192)`` is WRONG once select() gates the read:
                            # on a chunked response CPython keeps pulling chunk after
                            # chunk until it HAS 8192 bytes or sees EOF, so a small
                            # first chunk (the engine's role delta) makes select say
                            # "readable" and the read then parks in the socket for the
                            # whole prefill — the watch looks installed and does nothing.
                            # Measured 2026-11-28: 1 of 5 harness runs detected the
                            # disconnect, the other 4 blocked the full 60 s, depending
                            # only on whether >=8 KiB happened to be buffered.
                            # ``read1()`` returns what has actually arrived; coalesce
                            # while more is immediately available so the relay still
                            # hands the handler multi-KiB blocks instead of one write
                            # per SSE frame.
                            chunk = _read_available(resp, 8192)
                        else:
                            chunk = resp.read(8192)
                        if not chunk:
                            break
                        since = time.monotonic()
                        if first:
                            first = False
                            if _budget:
                                _relax_socket_timeout(resp, _read_timeout)
                        yield chunk
                except TimeoutError as e:
                    # Timed out with no first byte inside the step's budget: the
                    # step was still working (queue/prefill), which is NOT a
                    # provider fault — distinct exception so the chain fails over
                    # without recording a failure and latching a busy lane.
                    if first and _budget:
                        raise ProviderFirstByteTimeoutError(
                            f"Provider {provider_cfg['provider']} produced no first byte "
                            f"within its {_budget:.0f}s step budget"
                        ) from e
                    # Otherwise it STARTED and then stalled: a genuine fault.
                    # Mid-stream socket read timeout (socket.timeout == TimeoutError
                    # on py3.10+). Classify as ProviderTimeoutError so the chain
                    # fallback can engage instead of escaping as an untyped error.
                    raise ProviderTimeoutError(
                        f"Provider {provider_cfg['provider']} stream read timed out after "
                        f"{_read_timeout:.0f}s"
                    ) from e
                finally:
                    resp.close()
            # ``reader`` is a byte iterator on both wires; annotate loosely so the
            # OpenAI/Anthropic union does not widen this function's inferred
            # return type (callers unpack it as a chunk iterable when streaming).
            reader: Any = chunk_reader()
            if anthropic_wire:
                # Translate Anthropic SSE -> OpenAI SSE incrementally so clients
                # and the streaming cost accountant keep reading one format.
                reader = sse_to_openai(reader)
            # Cancel-on-disconnect contract (2026-11-26 storm): hand the handler
            # a close-handle to the RAW upstream generator. Closing the
            # Anthropic-translated generator alone does NOT close the upstream
            # socket — GeneratorExit stops at the wrapper's yield and never
            # reaches chunk_reader's `finally: resp.close()`, so the engine kept
            # decoding into a dead connection, holding a PARALLEL slot for the
            # rest of its thinking budget while every client reconnect queued
            # behind it. The handler closes the whole relay via
            # close_upstream_stream().
            return _RelayStream(reader, chunk_reader), resp.status
        else:
            raw = resp.read()
            resp.close()
            response_body = json.loads(raw.decode("utf-8"))
            if anthropic_wire:
                # Anthropic message -> OpenAI completion, so cost accounting and
                # every client keep the shape they already handle.
                response_body = from_anthropic(response_body, wire_model)
            return response_body, resp.status
    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8", errors="replace")[:500]
        status = e.code
        # Anthropic errors use their own envelope ({"type":"error","error":{...}}),
        # so translate them into a human message for the exception text. On the
        # OpenAI wire ``human_error`` IS the raw body, so the messages below stay
        # byte-identical to the pre-Anthropic implementation.
        human_error = error_body
        if anthropic_wire:
            human_error = anthropic_error(status, error_body)[0]
        # ── Published vocabulary beats guessing at prose (CUR-395) ───────────
        # sparkRelay answers every refusal with X-SparkRelay-Refusal: one of a
        # fixed set of classes. When that header is present it is the authority,
        # and it is consulted BEFORE any prose matcher below — including the
        # credits matcher, which is the one that used to fire on the wrong thing.
        #
        # When it is absent this block does nothing at all, which is what makes
        # the change safe for every non-relay provider: those responses never
        # carry the header, so every line below them behaves as before.
        _relay_class = relay_refusal.class_of(getattr(e, "headers", None))
        if _relay_class is not None:
            raise relay_refusal.exception_for(
                _relay_class,
                provider_cfg["provider"],
                human_error,
                getattr(e, "headers", None),
            )
        # Insufficient balance / credits error — provider-side funding issue.
        # Must be detected BEFORE the generic 4xx / auth branches so it gets a
        # dedicated exception that trips the circuit breaker (a drained account
        # won't self-heal, so fall back + break rather than retry).
        if _is_credits_error(error_body, status):
            raise ProviderCreditsError(
                f"Provider {provider_cfg['provider']} out of credits: {human_error}"
            )
        if _is_over_capacity_error(error_body, status):
            # Checked BEFORE the credits and generic 429 branches: "the box is
            # full" and "the account is drained" are both 429/402-shaped, and
            # confusing them either latches a healthy provider as broken or
            # sends the chain to a dead account.
            raise ProviderOverCapacityError(
                f"Provider {provider_cfg['provider']} at its concurrency ceiling: {human_error}"
            )
        if status == 401 or status == 403:
            reason = human_error.strip() if human_error.strip() else f"HTTP {status}"
            raise ProviderAuthError(
                f"Provider {provider_cfg['provider']} rejected auth: {reason}"
            )
        elif status == 429:
            raise ProviderRateLimitError(f"Provider {provider_cfg['provider']} rate limited")
        elif 400 <= status < 500:
            # 4xx (non-auth, non-rate-limit, non-credits). A body with a real
            # message is a bad request — the body is the problem, don't fall
            # back (the same body would fail again). But a BARE 4xx (empty
            # body or no error/message field) is ambiguous: it could be a
            # transient provider rejection. With healthy fallbacks in the
            # chain, fall through (ProviderInternalError) rather than abort
            # everything.
            if _is_bare_4xx(error_body):
                raise ProviderInternalError(
                    f"Provider {provider_cfg['provider']} HTTP {status}: {human_error}"
                )
            raise ProviderBadRequestError(
                f"Provider {provider_cfg['provider']} HTTP {status}: {human_error}"
            )
        elif status >= 500:
            # 5xx — provider-side transient failure. Distinct from auth so the
            # circuit breaker and retry logic can treat it appropriately.
            raise ProviderInternalError(
                f"Provider {provider_cfg['provider']} HTTP {status}: {human_error}"
            )
        raise ProviderAuthError(f"Provider {provider_cfg['provider']} HTTP {status}: {human_error}")
    except urllib.error.URLError as e:
        raise ProviderTimeoutError(f"Provider {provider_cfg['provider']} unreachable: {e.reason}")
    except TimeoutError as e:
        # Raw socket read timeout on the full-body (non-streaming) path.
        # ``urlopen`` wraps connect-level timeouts in URLError, but a timeout
        # mid-``resp.read()`` raises bare TimeoutError (socket.timeout) that
        # escapes the URLError handler above. Without this, try_chain's typed
        # fallback never engages and the client sees a generic LCP-5001
        # instead of a ProviderTimeoutError (verified 2026-09-06 — long
        # cache-miss compression summaries died with exactly this symptom).
        raise ProviderTimeoutError(
            f"Provider {provider_cfg['provider']} read timed out after "
            f"{_read_timeout:.0f}s"
        ) from e


def call_with_retry(request_fn: Callable[[], T], retry_cfg=None) -> T:
    """Call request_fn, retrying transient provider errors (5xx / 429) with backoff.

    ``retry_cfg`` is a dict with keys: max_attempts, backoff_base,
    backoff_multiplier, max_backoff, jitter. When missing or empty, a single
    attempt is made (no retry) — preserving prior behavior for callers that
    don't opt in.

    Retryable errors: ``ProviderInternalError`` (5xx), ``ProviderRateLimitError``
    (429) — transient, worth re-attempting.

    Non-retryable errors propagate immediately: ``ProviderBadRequestError``
    (the body is wrong — retrying can't help), ``ProviderAuthError`` (the key is
    rejected — retrying won't fix it), ``ProviderTimeoutError`` (provider may be
    down — the chain fallback handles it instead).

    Returns whatever ``request_fn`` returns on success; re-raises the last
    retryable error once attempts are exhausted.
    """
    retry_cfg = retry_cfg or {}
    max_attempts = max(1, int(retry_cfg.get("max_attempts", 1)))
    backoff_base = float(retry_cfg.get("backoff_base", 0.5))
    backoff_multiplier = float(retry_cfg.get("backoff_multiplier", 2))
    max_backoff = float(retry_cfg.get("max_backoff", 10))
    jitter = bool(retry_cfg.get("jitter", True))

    for attempt in range(1, max_attempts + 1):
        try:
            return request_fn()
        except (ProviderInternalError, ProviderRateLimitError) as e:
            if attempt >= max_attempts:
                # All retryable attempts exhausted — surface the last error so
                # the chain fallback (or caller) can decide what to do.
                raise
            delay = min(backoff_base * (backoff_multiplier ** (attempt - 1)), max_backoff)
            if jitter:
                delay *= random.uniform(0.5, 1.5)
            logger.info(
                "provider_retry",
                attempt=attempt,
                max_attempts=max_attempts,
                delay_ms=int(delay * 1000),
                error=str(e),
            )
            time.sleep(delay)
    # Unreachable — the loop body always returns (success) or re-raises, because
    # max_attempts is clamped to >= 1. Kept for the type checker's benefit.
    raise RuntimeError("retry loop exited unexpectedly")  # pragma: no cover


def _attribute(providers: list[str]) -> str | None:
    """Turn the names of the providers that failed into one ledger value.

    ``None`` rather than ``"unknown"`` when nothing can be named: the caller
    decides what to write, and a missing attribution should be visibly missing
    rather than indistinguishable from a provider literally called "unknown".
    """
    seen: list[str] = []
    for name in providers:
        name = (name or "").strip()
        if name and name not in seen:
            seen.append(name)
    if not seen:
        return None
    if len(seen) == 1:
        return seen[0]
    # A chain that failed at several steps: keep the order, which is the order
    # they were tried, so the head of the list is the first thing to look at.
    return ",".join(seen)


def try_chain(profile_name: str, profile_cfg: dict, body: dict, config,
              warning_sink: list | None = None,
              session_id: str | None = None,
              on_step=None,
              self_token: str | None = None,
              client_socket: Any = None,
              headers: Any = None,
              budget_gate=None,
              agent_hints: dict | None = None) -> tuple[dict | Any, int, str, str]:
    """Try each provider in the chain. Returns (response, status, provider, model).

    ``warning_sink`` (optional): a list that receives human-readable warnings
    (e.g. contextual near-limit notices) so the caller can surface them to the
    client without failing the request. Near-limit requests are NOT hard-413'd
    — the agent gets a signal instead of a silently truncated history.

    ``session_id`` (optional): stable per-conversation identifier forwarded
    upstream as ``x-opencode-session`` (see forward_request).

    ``on_step`` (optional): called as ``on_step(provider, model)`` immediately
    before each WIRE attempt — after the skip gates, so a step that is skipped
    (circuit breaker, capability gap, remembered bad request) never announces
    itself. The chat handler uses it to move the in-flight registry entry to the
    step being tried (CUR-329); called here, not in the handler's loop, because
    only the chain knows when a step actually starts. A raising callback must
    never break the chain, so it is guarded like every other observer here.

    ``self_token`` (optional): this request's own in-flight token. The handler
    registers the request BEFORE the chain runs, so without it the provider-capacity
    gate counts the request against itself and a provider capped at N admits N-1.

    ``client_socket`` (optional): the caller's connection, handed to every
    streaming attempt so a disconnect during a silent upstream is noticed
    immediately instead of after the read timeout.

    ``budget_gate`` (optional): ``budget_gate(provider) -> budget_name | None``,
    called once per chain step. A name means a provider-scoped budget with
    action='block' has run out, and the step is skipped so the chain falls
    through to a provider with headroom. None disables the gate entirely, which
    is what a caller without a ledger (and every existing test) gets.
    """
    # Pass ``client_socket`` only when there IS one, so a caller (or a test stub)
    # that never supplies a socket sees exactly the pre-2026-11-27 call shape.
    _forward_kwargs: dict = {"session_id": session_id}
    if client_socket is not None:
        _forward_kwargs["client_socket"] = client_socket
    if headers is not None:
        _forward_kwargs["headers"] = headers
    if warning_sink is not None:
        # CUR-408: a wire that shrinks the prompt (agy_acp trims to its byte
        # ceiling) reports it here, so the caller sees X-LCP-Context-Warning
        # instead of a silently-reduced answer that looks like a full one.
        _forward_kwargs["warning_sink"] = warning_sink

    cb = resolve_service("circuit_breaker", fallback=get_circuit_breaker)
    # Work on a COPY of the chain — a dynamic-router override must never mutate
    # the profile config in place, or every later request would use the rerouted
    # model permanently.
    chain = [
        dict(step) for step in profile_cfg["chain"]
        # CUR-328: a chain link can be taken out of rotation without being
        # deleted — `enabled: false` means the breaker never tries it and
        # the router never sees it. Missing key == enabled (old configs).
        if step.get("enabled", True) is not False
    ]
    chain_len = len(chain)
    errors = []
    # The names behind ``errors``, in order. Kept separately because ``errors``
    # is a human-readable list for a log line while this is the machine fact the
    # ledger needs: a terminal failure must be attributable to a provider, or
    # the only thing the data can say is "something failed" (which is how 314
    # rows ended up with provider='unknown' in a single 24 h window).
    failed_providers: list[str] = []
    # Count what actually went over the wire, and how many of those were the provider telling us
    # the request body is invalid. If every attempt was a body rejection, the answer is 400, not
    # 502 — see RequestUnsupportedError.
    attempted = 0
    rejected = 0
    # Steps skipped because their provider is at its declared concurrency ceiling
    # (2026-11-26). Tracked separately from failures: a full provider has not FAILED,
    # so it must not be recorded as a failure nor latched degraded.
    capacity_skipped = 0
    # Steps skipped because a provider-scoped budget with action='block' has run out
    # (alembic 044). Tracked apart from failures for the same reason as capacity: a
    # vendor that reached its cap has not FAILED, so the breaker must not latch it and
    # the chain should fall through to the next provider.
    budget_skipped = 0
    # Steps the PROVIDER ITSELF refused because it was at its concurrency ceiling
    # (2026-12-06, engine --max-inflight → HTTP 429 max_inflight_exceeded). The
    # request never reached the model, so this is congestion, not a failure: no
    # breaker failure, no retry, and the chain advances immediately.
    over_capacity = 0
    # Steps skipped *before the wire* because the provider cannot serve this request shape at all
    # (e.g. a json_schema response_format against a text-only provider). Like a rejection, this
    # means "no provider here can answer this", not "the gateway is broken".
    unservable = 0
    # Steps skipped because the provider's plan is cancelled (provider config
    # plan_status == "cancelled"). Like capacity/budget this is NOT a failure: the
    # account is gone, so nothing is attempted, no retry is burned and the breaker
    # is never touched — the chain falls through to the next live provider.
    cancelled_skipped = 0

    # Per-chain memory of providers that rejected THIS request body as invalid.
    # Cleared here (concurrent chains each track their own) so a 400 on one
    # request never affects the next.
    _bad_request_this_chain.clear()

    # ── Memory harness: auto-recall + inject relevant facts into the request ─
    # Opt-in via plugins.memory.auto_recall. No-op when memory is inactive.
    try:
        from .memory.harness import config_for, inject_memory_context
        _mc = config_for(config)
        if _mc["enabled"]:
            body["messages"] = inject_memory_context(
                body.get("messages", []),
                profile=profile_name,
                enabled=True,
                top_k=_mc["top_k"],
                min_score=_mc["min_score"],
                tag_filter=_mc["tag_filter"],
            )
    except Exception:  # noqa: BLE001 — never let memory break the request
        pass

    # ── Dynamic router: reorder chain so best (provider, model) step is first ─
    # Per-profile gating: a profile override (routing_enabled:<profile>) wins,
    # then the global toggle. select_step re-reads policy/rules per profile.
    router = resolve_service("dynamic_router", fallback=get_dynamic_router)
    # Auto Intent v2: the decision trace lets us record WHICH provider actually
    # served the request of the decision row (failover visible, not inferred).
    _decision_trace: dict = {}
    if router.is_enabled(config, profile_name) and chain_len > 0:
        try:
            _in_flight_provider = lambda prov: in_flight.streams_active_for_provider(  # noqa: E731
                prov, exclude=self_token)
        except Exception:  # noqa: BLE001
            _in_flight_provider = None
        reordered = router.select_step(
            messages=body.get("messages", []),
            tools=body.get("tools"),
            max_tokens=body.get("max_tokens", 1024),
            chain=chain,
            profile=profile_name,
            config=config,
            conversation_id=session_id,
            budget_gate=budget_gate,
            in_flight_provider=_in_flight_provider,
            hints=agent_hints,
            trace=_decision_trace,
        )
        if reordered:
            chain = reordered  # apply to the local copy only
            chain_len = len(chain)  # the router can grow/shrink the chain; the
            # all-at-capacity test below compares against the steps it actually walked.

    # ── Context pre-flight: never send a request bigger than ANY model in the
    #    chain can hold. The router already excludes too-small models per
    #    request; this is the final guarantee that a request which exceeds the
    #    profile's largest routable context fails cleanly (413) instead of
    #    hitting a provider 400 "exceed_context_size".
    try:
        from .cost_estimator import count_tokens as _count_tokens
        from .router import _CONTEXT_OUTPUT_RESERVE as _CTX_OUTPUT_RESERVE
        request_tokens = _count_tokens(
            strip_client_context(body.get("messages", [])),
            body.get("tools"),
        )
        if request_tokens > 0:
            max_ctx = router._max_routable_context(chain, config)
            if request_tokens + _CTX_OUTPUT_RESERVE > max_ctx:
                logger.warning(
                    "context_near_limit",
                    profile=profile_name,
                    request_tokens=request_tokens,
                    max_ctx=max_ctx,
                )
                if warning_sink is not None:
                    warning_sink.append(
                        f"[lcp] request {request_tokens} tokens is at/near the "
                        f"{max_ctx}-token context limit for profile '{profile_name}'; "
                        f"history may be truncated and the model may forget earlier turns"
                    )
                # CUR-414: a request whose token count exceeds the LARGEST context
                # window in the chain could never be served by ANY step — every
                # hop would 400 `context_length_exceeded`. Hard-fail (413) here
                # instead of walking the whole chain into identical 400s and
                # surfacing a misleading all_providers_failed (502/400). The one
                # legitimate exception is a trim-capable ACP lane (gemini-sub):
                # wire_agy_acp shrinks the body to AGY_PROMPT_BYTE_LIMIT and can
                # serve near-any size, so when such a lane is AVAILABLE we keep
                # the warning-only contract and let it trim.
                if not _chain_has_available_trim_lane(chain, body, config, cb, profile_name):
                    raise RequestTooLargeError(
                        f"Request is {request_tokens} tokens (reserve "
                        f"{_CTX_OUTPUT_RESERVE}); the largest context any model in "
                        f"profile '{profile_name}' can routably serve is {max_ctx}."
                    )
    except RequestTooLargeError:
        raise
    except Exception:  # noqa: BLE001 — never let the guard break routing
        pass

    for i, step in enumerate(chain):
        provider_name = step["provider"]
        base_url = step.get("base_url") or config.providers.get(provider_name, {}).get("api_base", "")
        model = step["model"]

        logger.info(
            "chain_attempt",
            profile=profile_name,
            provider=provider_name,
            model=model,
            attempt=i + 1,
            chain_len=chain_len,
        )

        # Skip a provider that already rejected THIS request body as invalid
        # earlier in this same chain (e.g. the same underlying provider named
        # twice with different models). Re-sending the identical body would
        # fail identically, so don't waste the round-trip.
        # NOTE: the memory key includes the model, so a same-provider step with
        # a DIFFERENT model is still attempted.
        if _bad_request_key(provider_name, base_url, model) in _bad_request_this_chain:
            logger.info(
                "chain_skip_remembered_bad_request",
                profile=profile_name,
                provider=provider_name,
                model=model,
                attempt=i + 1,
                chain_len=chain_len,
            )
            errors.append(f"{provider_name}/{model}: skipped (rejected this body as invalid)")
            failed_providers.append(provider_name)
            continue

        # Check vision support — fail gracefully so user knows why
        if has_image_content(body.get("messages", [])):
            model_limits = config.model_limits.get(model, {})
            if not model_limits.get("supports_vision", False):
                logger.warning(
                    "vision_not_supported",
                    profile=profile_name,
                    provider=provider_name,
                    model=model,
                )
                errors.append(f"{provider_name}/{model}: model does not support vision/image input")
                failed_providers.append(provider_name)
                continue

        # Check plan status — a provider whose subscription is cancelled cannot
        # serve. Skip it BEFORE the breaker so no failure is recorded against a
        # dead account (the breaker would otherwise log a trip/failover for a
        # vendor we are not paying), and so the record says why it was skipped.
        _pcfg_cancelled = (config.providers.get(provider_name) or {})
        if str(_pcfg_cancelled.get("plan_status") or "").strip().lower() == "cancelled":
            cancelled_skipped += 1
            _cancelled_at = str(_pcfg_cancelled.get("cancelled_at") or "")
            logger.warning(
                "provider_skipped_plan_cancelled",
                profile=profile_name,
                provider=provider_name,
                model=model,
                cancelled_at=_cancelled_at or None,
                attempt=i + 1,
                chain_len=chain_len,
            )
            errors.append(
                f"{provider_name}: plan cancelled"
                + (f" ({_cancelled_at})" if _cancelled_at else "")
            )
            failed_providers.append(provider_name)
            continue

        # Check circuit breaker
        if not cb.is_available(provider_name, base_url, profile_name):
            logger.warning(
                "provider_skipped_circuit_breaker",
                provider=provider_name,
                profile=profile_name,
            )
            errors.append(f"{provider_name}: circuit breaker open")
            failed_providers.append(provider_name)
            continue

        # Provider budget gate (alembic 044, 2026-12-05). A provider-scoped budget bounds
        # ONE vendor's spend. It is enforced here, per step, for the same reason the
        # capacity ceiling is: a chain spans providers, so blocking the whole request
        # because one vendor ran out would silence the fallbacks too — which is not what
        # a cap is for. `budget_gate` is supplied by the caller (the handler owns the
        # database); when absent, gating is simply off, so the pipeline stays usable by
        # any caller that has no ledger.
        if budget_gate is not None:
            try:
                _blocking = budget_gate(provider_name)
            except Exception as e:  # noqa: BLE001 — a gate lookup must never drop traffic
                logger.warning(
                    "provider_budget_gate_error",
                    provider=provider_name,
                    profile=profile_name,
                    error=str(e),
                )
                _blocking = None
            if _blocking:
                budget_skipped += 1
                logger.warning(
                    "provider_skipped_budget",
                    provider=provider_name,
                    profile=profile_name,
                    budget=_blocking,
                )
                errors.append(f"{provider_name}: budget '{_blocking}' exhausted")
                failed_providers.append(provider_name)
                continue

        # Provider capacity gate (2026-11-26). The provider is the resource, so its
        # declared ceiling is enforced HERE, beside the breaker, on every attempt that is
        # about to consume a slot. Congestion is handled exactly like every other reason a
        # step cannot serve this request: the step is skipped and the chain falls over —
        # which is only expressible per provider, since a chain spans providers and only
        # the one on the wire spends capacity. (A single global counter would either count
        # cloud capacity against the local box or reject a request that had room on the
        # cloud path.) Streaming only: a non-streaming call is bounded by its own step
        # timeout and does not hold a decode slot open.
        if bool(body.get("stream", False)):
            _cap = provider_stream_cap(config.providers.get(provider_name))
            if _cap is not None:
                _on_wire = in_flight.streams_active_for_provider(provider_name,
                                                                 exclude=self_token)
                if _on_wire >= _cap:
                    # CUR-392 step 4. Being at this gateway's own ceiling is not
                    # the same fact as "the provider cannot serve this soon": a
                    # slot usually frees in about one service time, and failing
                    # over instead pays a cold prefill somewhere else. Ask the
                    # relay in front of the provider how long its queue says the
                    # wait is, and wait at most that long.
                    #
                    # The budget comes from measurements (`capacity.py`) or from
                    # an explicit per-provider `capacity_wait_s`; 0 means "do not
                    # wait", which is the answer when the operator declared it
                    # (`configured`), when the endpoint is absent (every cloud
                    # provider), when no service time has been measured, and
                    # when the engine reports memory pressure — queueing makes
                    # pressure worse.
                    # Auto Intent v2: the wait loop lives in _wait_for_capacity_slot
                    # so the client-cancellation behaviour (matrix row 17) is unit
                    # testable without a live provider.
                    _admitted, _waited, _on_wire = _wait_for_capacity_slot(
                        provider_name, profile_name,
                        (config.providers or {}).get(provider_name),
                        base_url, _cap, self_token, client_socket)
                    if _admitted:
                        provider_capacity.note(provider_name, "admitted", _waited)
                        logger.info(
                            "provider_capacity_waited",
                            provider=provider_name,
                            profile=profile_name,
                            waited_s=round(_waited, 3),
                            on_wire=_on_wire,
                            cap=_cap,
                        )
                    else:
                        provider_capacity.note(provider_name, "exhausted", _waited)
                        capacity_skipped += 1
                        logger.warning(
                            "provider_skipped_at_capacity",
                            provider=provider_name,
                            profile=profile_name,
                            on_wire=_on_wire,
                            cap=_cap,
                            waited_s=round(_waited, 3),
                        )
                        errors.append(
                            f"{provider_name}: at capacity ({_on_wire}/{_cap})"
                            + (f" after {_waited:.1f}s" if _waited else "")
                        )
                        failed_providers.append(provider_name)
                        continue

        # NOTE (2026-10-27): a "degraded gating" block used to sit here and skip a
        # degraded step whenever any later step was healthy. It defeated the
        # half-open probe it was meant to cooperate with: by this point a
        # `degraded` status can only mean `tripped_until is None` (every other
        # degraded state already returned False one line above), i.e. exactly the
        # probe slot `is_available()` just granted — so the gate cancelled the
        # probe, `record_success()` never ran, and a provider that sat early in a
        # chain with healthy members behind it stayed degraded forever while
        # every request routed around it (prod, 2026-10-27: six minutes of
        # `provider_degraded_skipped` against a provider answering HTTP 200, all
        # traffic billed on paid fallbacks). Cooldown enforcement already lives in
        # `is_available()`; the gate was redundant with it and harmful on top.

        # Per-provider capability gate — measured 2026-10-24, 96 of 1015 chain attempts were a
        # provider refusing the client's body verbatim. Two different treatments:
        #   * a hint (reasoning_effort) is stripped and the step proceeds;
        #   * a contract (response_format) is not stripped — silently downgrading changes what
        #     comes back — so the provider is skipped, and if every provider is skipped the
        #     request ends as RequestUnsupportedError (400) rather than a wrong-shaped 200.
        # step_body is per-step: a parameter stripped for one provider must still reach the next.
        step_body, stripped_params, capability_gap = prepare_body(provider_name, body, config)
        if capability_gap:
            unservable += 1
            errors.append(f"{provider_name}/{model}: {capability_gap}")
            failed_providers.append(provider_name)
            logger.warning(
                "provider_capability_skip",
                profile=profile_name,
                provider=provider_name,
                model=model,
                reason=capability_gap,
            )
            continue
        if stripped_params:
            logger.info(
                "provider_params_stripped",
                profile=profile_name,
                provider=provider_name,
                stripped=stripped_params,
            )

        # Set model in body — translate the gateway model name to the
        # provider's API model ID when the provider's plugin overrides
        # get_api_model() (e.g. Command Code's prefixed catalog IDs).
        step_body["model"] = model
        plugin = resolve_service("pricing", fallback=get_registry).for_provider(provider_name)
        if plugin is not None:
            api_model = plugin.get_api_model(model)
            if api_model != model:
                logger.info(
                    "model_translated_for_provider",
                    provider=provider_name,
                    logical_model=model,
                    api_model=api_model,
                )
                step_body["model"] = api_model

        # Normalize for prefix caching — deterministic message/tool ordering
        # so repeated logical prompts hit the provider's KV-cache.
        if "messages" in step_body:
            step_body["messages"] = normalize_messages_for_cache(step_body["messages"])
        if "tools" in step_body and step_body["tools"]:
            step_body["tools"] = normalize_tools_for_cache(step_body["tools"])

        # Sanitize AFTER normalization — normalization strips tool_calls from
        # assistant messages, so any tool messages left behind become orphaned.
        # Running here ensures we see the final message shape before forwarding.
        if "messages" in step_body:
            step_body["messages"] = sanitize_messages(step_body["messages"])

        # Inject empty reasoning_content for thinking-mode models (DeepSeek).
        # Clients often strip it from history; DeepSeek requires presence.
        if "messages" in step_body:
            step_body["messages"] = ensure_thinking_reasoning_content(
                step_body["messages"], model, config
            )

        # Add base_url to step config (API keys now come from credential store)
        step_with_key = {
            **step,
            "base_url": base_url,
            # "Try this step for N seconds; if it has produced nothing, move to
            # the next in line." None = no per-step budget (relay ceiling only).
            "first_byte_timeout": first_byte_timeout(profile_cfg, step, config),
        }

        # Per-provider retry config (5xx/429 retried with backoff). Real Config
        # objects expose .retry; mocks without it fall back to a single attempt.
        retry_cfg = getattr(config, "retry", None)
        if not isinstance(retry_cfg, dict):
            retry_cfg = {}

        try:
            # Announce the step before it goes to the wire (see the docstring):
            # this is the last point where the step is known to be real — past
            # every skip gate — but not yet attempted.
            if on_step is not None:
                try:
                    on_step(provider_name, model)
                except Exception:  # noqa: BLE001 — an observer must not fail the observed
                    logger.debug("inflight_step_update_failed",
                                 provider=provider_name, model=model)
            attempted += 1
            t0 = time.time()
            try:
                resp, status = call_with_retry(
                    lambda: forward_request(step_with_key, step_body, config,
                                            **_forward_kwargs),
                    retry_cfg,
                )
            except ProviderError as _refused:
                # Count what the relay PUBLISHED against what this gateway
                # CONSUMED. The class travels on the exception's details (set by
                # refusal.exception_for), and only this frame knows the profile
                # and provider labels. Re-raised untouched — the handlers below
                # decide what happens; this line only observes.
                _cls = (_refused.details or {}).get("refusal_class")
                if _cls:
                    relay_refusal.note(_cls, profile_name, provider_name)
                raise
            hop_ms = int((time.time() - t0) * 1000)
            # A provider may answer an exhausted quota as HTTP 200 with the
            # warning INSIDE the body content (Antigravity/gemini-sub: "Individual
            # quota reached..."). forward_request only classifies NON-2xx into
            # typed errors, so a quota-in-200 would otherwise be recorded
            # success=1 / chain_success and the chain would never fail over.
            # Detection consults the provider's plugin (extensible markers via
            # embedded_quota_markers), so each plugin declares its own wording.
            streaming_flag = bool(body.get("stream", False))
            if not streaming_flag and is_embedded_quota_error(plugin, resp):
                raise ProviderCreditsError(embedded_quota_reason(plugin, resp))
            if not streaming_flag and is_empty_completion(resp):
                # 200 with no content and no tool calls. Hermes cannot use it and
                # retries the same body; the ledger used to call it a success with
                # completion_tokens=0 (CUR-390). Fail over now, while failover is
                # still possible — before the body reaches the caller.
                empty_output.note(provider_name, "nonstream")
                raise ProviderEmptyResponseError(
                    f"{provider_name}/{model} returned a 200 with no assistant "
                    f"content and no tool calls"
                )
            if streaming_flag:
                # Streaming: the reader is consumed by the handler, so try_chain
                # never sees its bytes. Peek the head here; if it embeds a quota
                # warning OR terminates without ever producing content, raise so
                # the same except block fails over before the handler writes
                # anything to the client. Otherwise re-emit the peeked bytes as
                # the head of the stream.
                if not isinstance(resp, dict):  # an actual iterable reader
                    try:
                        buffered, verdict = peek_stream_output(resp)
                    except ClientDisconnectedError:
                        close_upstream_stream(resp)
                        raise
                    if verdict in ("empty", "empty_exhausted"):
                        # HTTP 200 that terminated without content or a tool
                        # call. Two shapes, one verdict: a bare finish_reason
                        # (CUR-390), or a stream that simply ENDED with no
                        # frames at all (CUR-397). Hermes cannot use either,
                        # logs "[interrupt: no assistant output]" and retries
                        # the same body; the ledger used to record success=1 /
                        # completion_tokens=0.
                        #
                        # ``kind`` separates them because they have different
                        # causes: a provider that answers and stops is a content
                        # problem, a provider that answers nothing may be a wire
                        # or a session problem. Alerting should be able to tell.
                        empty_output.note(
                            provider_name,
                            "stream_terminal" if verdict == "empty" else "stream_exhausted",
                        )
                        close_upstream_stream(resp)
                        raise ProviderEmptyResponseError(
                            f"{provider_name}/{model} ended the stream with no "
                            f"content and no tool calls"
                        )
                    first_chunk = b"".join(buffered) if buffered else None
                    if first_chunk and is_embedded_quota_error(plugin, first_chunk):
                        close_upstream_stream(resp)
                        raise ProviderCreditsError(embedded_quota_reason(plugin, first_chunk))
                    # Not a banner in the head chunk — but a wire may emit a
                    # preamble (role delta / keepalive) before the warning, and
                    # once the handler is streaming to the client failover is
                    # impossible. _monitored_stream delivers this response
                    # untouched and audits the CONCATENATED content at
                    # end-of-stream, tripping the breaker for the pair so the
                    # NEXT request fails over instead of being poisoned too.
                    resp = _monitored_stream(resp, first_chunk, plugin,
                                             provider_name, base_url,
                                             profile_name, cb)
            cb.record_success(provider_name, base_url, profile_name)
            if _decision_trace.get("decision_id") is not None:
                try:
                    router.record_served(_decision_trace["decision_id"], provider_name, model)
                except Exception:  # noqa: BLE001 — observability never breaks a request
                    pass
            logger.info(
                "chain_success",
                profile=profile_name,
                provider=provider_name,
                model=model,
                attempt=i + 1,
                chain_len=chain_len,
                latency_ms=hop_ms,
            )
            return resp, status, provider_name, model
        except ProviderBadRequestError as e:
            # Bad request. The body is (probably) the problem, so re-sending it
            # to the SAME provider is pointless — but aborting the whole chain
            # is worse: when the head of the chain is a fragile aggregator (e.g.
            # Command Code returning an opaque "invalid request error"), every
            # remaining provider — including a healthy local one at the tail —
            # used to be skipped and the user got a hard 502.
            #
            # So: remember that this provider rejected this body (cheap skip if
            # the chain names it again), then fall through to the next provider,
            # which gets a genuinely independent chance.
            # NOTE: deliberately NOT calling cb.record_failure() — a 400 caused
            # by a bad client body is not a provider outage, and counting it
            # against provider health would falsely degrade healthy providers.
            rejected += 1
            reason = _remember_bad_request(provider_name, base_url, model, str(e))
            errors.append(f"{provider_name}/{model}: rejected as invalid: {reason}")
            failed_providers.append(provider_name)
            logger.error(
                "chain_bad_request",
                profile=profile_name,
                provider=provider_name,
                model=model,
                attempt=i + 1,
                chain_len=chain_len,
                next=chain[i + 1]["provider"] if i + 1 < chain_len else "none",
                error=reason,
            )
        except ProviderFirstByteTimeoutError as e:
            # The step was still WORKING when its budget ran out — a deep local
            # admission queue or a long prefill, not a fault. Fail over, but do
            # NOT record a circuit-breaker failure: counting a busy-but-serving
            # provider against its health would latch it degraded/dead (the
            # 2026-10-27 latch finding), which is exactly what a per-step budget
            # is meant to avoid. The health signal for this lane is the Spark
            # admission alert, not a false "provider down".
            errors.append(f"{provider_name}: {e}")
            failed_providers.append(provider_name)
            if i + 1 < chain_len:
                cb.record_failover(
                    profile_name, provider_name, chain[i + 1]["provider"],
                    reason="FirstByteTimeout", error_message=str(e),
                )
            logger.warning(
                "chain_skip_step_timeout",
                profile=profile_name,
                provider=provider_name,
                model=model,
                attempt=i + 1,
                chain_len=chain_len,
                budget_s=step_with_key.get("first_byte_timeout"),
                next=chain[i + 1]["provider"] if i + 1 < chain_len else "none",
                error=str(e),
            )
        except ProviderOverCapacityError as e:
            # The provider is FULL, not broken (engine-measured: HTTP 429
            # max_inflight_exceeded at --max-inflight+1). Fail over immediately
            # and do NOT record a circuit-breaker failure: latching a healthy
            # box as degraded for being busy would stop all traffic to it, which
            # is the 2026-10-27 latch finding all over again. No retry: the
            # retry is refused again for the same reason.
            over_capacity += 1
            errors.append(f"{provider_name}: at capacity: {e}")
            failed_providers.append(provider_name)
            if i + 1 < chain_len:
                cb.record_failover(
                    profile_name, provider_name, chain[i + 1]["provider"],
                    reason="OverCapacity", error_message=str(e),
                )
            logger.warning(
                "provider_over_capacity",
                profile=profile_name,
                provider=provider_name,
                model=model,
                attempt=i + 1,
                chain_len=chain_len,
                next=chain[i + 1]["provider"] if i + 1 < chain_len else "none",
            )
        except ProviderMemoryPressureError as e:
            # The engine's own memory governor shed this request. Congestion,
            # but NOT the kind you can wait out: a caller that queues behind a
            # box under memory pressure IS the pressure. So: fail over, do not
            # retry, do not latch the breaker (the provider is healthy and
            # protecting itself), and let lcp_refusals_total{class="memory_pressure"}
            # carry the signal to the alert instead of a false "provider dead".
            errors.append(f"{provider_name}: memory pressure: {e}")
            failed_providers.append(provider_name)
            if i + 1 < chain_len:
                cb.record_failover(
                    profile_name, provider_name, chain[i + 1]["provider"],
                    reason="MemoryPressure", error_message=str(e),
                )
            logger.warning(
                "provider_memory_pressure",
                profile=profile_name,
                provider=provider_name,
                model=model,
                attempt=i + 1,
                chain_len=chain_len,
                next=chain[i + 1]["provider"] if i + 1 < chain_len else "none",
            )
        except ProviderUnknownRefusalError as e:
            # The relay published a class this build does not know. Never guess,
            # never retry against the same provider, never treat it as capacity:
            # a vocabulary change reclassified as "busy" would queue traffic onto
            # a provider whose refusal never clears. Fail over loudly and let
            # the alert fire on lcp_refusals_total{class="__unknown_refusal_class__"}.
            errors.append(f"{provider_name}: unknown refusal class: {e}")
            failed_providers.append(provider_name)
            if i + 1 < chain_len:
                cb.record_failover(
                    profile_name, provider_name, chain[i + 1]["provider"],
                    reason="UnknownRefusalClass", error_message=str(e),
                )
            logger.error(
                "provider_unknown_refusal_class",
                profile=profile_name,
                provider=provider_name,
                model=model,
                details=getattr(e, "details", {}),
                error=str(e),
            )
        except (ProviderTimeoutError, ProviderAuthError, ProviderCreditsError,
                ProviderRateLimitError, ProviderInternalError,
                # An empty 200 is a provider fault, not a success: it must trip the
                # breaker and advance the chain exactly like the others (CUR-390).
                ProviderEmptyResponseError) as e:
            cb.record_failure(provider_name, base_url, profile_name,
                              error_type=type(e).__name__,
                              error_reason=str(e))
            errors.append(f"{provider_name}: {e}")
            failed_providers.append(provider_name)
            # Log a failover event when a next provider exists in the chain
            if i + 1 < chain_len:
                next_provider = chain[i + 1]["provider"]
                cb.record_failover(
                    profile_name, provider_name, next_provider,
                    reason=type(e).__name__,
                    error_message=str(e),
                )
            logger.warning(
                "chain_fallback",
                profile=profile_name,
                provider=provider_name,
                model=model,
                attempt=i + 1,
                chain_len=chain_len,
                error=str(e),
                next=chain[i + 1]["provider"] if i + 1 < chain_len else "none",
            )
        except ConfigError as e:
            # Provider config problem (e.g. missing API key) — this provider
            # can't work, but it is NOT a provider outage, so it must NOT trip
            # the circuit breaker: a misconfigured local/keyless provider would
            # otherwise be marked degraded/dead for a config issue. Log the
            # failover (observability) and fall through to the next provider.
            errors.append(f"{provider_name}: {e}")
            failed_providers.append(provider_name)
            if i + 1 < chain_len:
                next_provider = chain[i + 1]["provider"]
                cb.record_failover(
                    profile_name, provider_name, next_provider,
                    reason="ConfigError",
                    error_message=str(e),
                )
            logger.error(
                "chain_config_error",
                profile=profile_name,
                provider=provider_name,
                model=model,
                attempt=i + 1,
                chain_len=chain_len,
                error=str(e),
            )

    # Every provider that returned a VERDICT on the body said "too big" (CUR-414,
    # part two). Must be decided BEFORE the unsupported-shape branch below, which
    # raises a 400 for the same `rejected` hops and would otherwise swallow it.
    #
    # Keyed on ``rejected``, not ``attempted`` or ``chain_len``. Measured on the
    # incident chain (8 MB body to l2) across two runs: attempted 6 then 7 (breaker
    # state moves), rejected 4 both times, and all 4 of those size refusals — the
    # other hops were a drained funding lane and an auth rejection, which say
    # nothing about the body. Requiring ``size_refusals == attempted`` left it a 502;
    # requiring == chain_len could never fire, because breaker-open steps are skipped
    # without a verdict.
    #
    # ``rejected`` must be non-zero: with attempted == 0 (every provider skipped for a
    # capability gap) the sum is vacuously 0 == 0 and an unsupported ``response_format``
    # would be answered 413. Caught by
    # test_provider_capabilities::test_every_provider_unable_is_a_400_not_a_502.
    size_refusals = sum(1 for e in errors if relay_refusal.is_size_prose(e))
    logger.info(
        "chain_summary_size_check",
        profile=profile_name,
        attempted=attempted,
        rejected=rejected,
        size_refusals=size_refusals,
    )
    if rejected and size_refusals == rejected:
        logger.error(
            "all_providers_request_too_large",
            profile=profile_name,
            attempts=attempted,
            size_refusals=size_refusals,
        )
        raise RequestTooLargeError(
            f"Request is too large for every provider in profile {profile_name} that "
            f"returned a verdict on it; all {size_refusals} refused it on size: "
            f"{'; '.join(errors)}",
            provider=_attribute(failed_providers),
        )

    if attempted == rejected and (attempted + unservable) > 0:
        # Every step either answered "this body is invalid" or was skipped because the provider
        # cannot serve this request shape at all. That is a client error, not an outage: 502
        # tells the caller to retry a request that will fail again.
        #
        # The size-specific verdict (CUR-414) is NOT decided here: this branch needs
        # `attempted == rejected`, which a chain holding a drained or unauthorized
        # lane never satisfies (measured: 6 attempted, 4 rejected). It is decided
        # above, keyed on `rejected` alone.
        logger.error(
            "all_providers_rejected_request",
            profile=profile_name,
            attempts=attempted,
            rejected=rejected,
            unservable=unservable,
        )
        raise RequestUnsupportedError(
            f"All {attempted + unservable} provider(s) in profile {profile_name} could not serve "
            f"the request ({rejected} rejected it as invalid, {unservable} cannot support it): "
            f"{'; '.join(errors)}",
            provider=_attribute(failed_providers),
        )

    # Congestion is not a failure: if every step was skipped because its provider is at
    # its declared ceiling, nothing was tried, nothing broke, and the honest answer is
    # "come back shortly" (503 + Retry-After) rather than a 502 that reads as unhealthy.
    # Checked before the generic failure below so a full gateway is not reported as a
    # broken one — and so the caller is told to retry rather than to change their request.
    if attempted == 0 and capacity_skipped and capacity_skipped == chain_len:
        logger.warning(
            "all_providers_at_capacity",
            profile=profile_name,
            steps=chain_len,
        )
        raise ProviderAtCapacityError(
            f"All {chain_len} provider(s) in profile {profile_name} are at capacity: "
            f"{'; '.join(errors)}",
            provider=_attribute(failed_providers),
        )

    if attempted == 0 and budget_skipped and budget_skipped == chain_len:
        logger.warning(
            "all_providers_over_budget",
            profile=profile_name,
            steps=chain_len,
        )
        raise ProviderBudgetExceededError(
            f"All {chain_len} provider(s) in profile {profile_name} are over their spending "
            f"budget: {'; '.join(errors)}",
            provider=_attribute(failed_providers),
        )

    # Every step in the chain has a cancelled plan: no live provider is left, and
    # no request was attempted. Logged as its own event so the ledger shows a
    # configuration fact ("all plans cancelled") rather than a provider outage.
    if attempted == 0 and cancelled_skipped and cancelled_skipped == chain_len:
        logger.warning(
            "all_providers_plan_cancelled",
            profile=profile_name,
            steps=chain_len,
        )

    # Every step that was actually tried refused because the provider was full.
    # Nothing is broken, so answer 429 + Retry-After (LCP-4091) instead of a 502
    # that reads as an outage. Compared against ``attempted``, not ``chain_len``:
    # steps skipped by an open circuit breaker were never tried, so requiring
    # over_capacity == chain_len made a single capped provider at the end of a
    # chain report as "all providers failed" (measured on the cron lane, whose
    # head was breaker-open and whose tail is the 4-capped engine).
    if over_capacity and over_capacity == attempted:
        logger.warning(
            "all_providers_over_capacity",
            profile=profile_name,
            steps=chain_len,
            attempted=attempted,
        )
        raise ProviderOverCapacityError(
            f"Every provider tried in profile {profile_name} "
            f"({over_capacity} of {chain_len}) is at its concurrency ceiling: "
            f"{'; '.join(errors)}",
            provider=_attribute(failed_providers),
        )

    raise AllProvidersFailedError(
        f"All providers failed for {profile_name}: {'; '.join(errors)}",
        provider=_attribute(failed_providers),
    )


# ── Cost Recording ───────────────────────────────────────────────────────────

def _stamp_identity(provider: str, model: str, at: str, engine=None) -> dict:
    """Resolve ``(provider, model)`` into identity ids for storage (CUR-270).

    A thin, fail-open wrapper: the request has already been served by the time this runs,
    so nothing here may raise. ``model_identity.stamp`` itself never raises; the extra
    guard covers a failed import.

    The registry is read from the same database the row is written to — resolving against
    whatever the process-wide default happens to be would be the very mismatch this work
    exists to eliminate.
    """
    return {"deployment_id": None, "model_id": None, "release_id": None,
            "registry_version": None, "matched_by": None,
            "unresolved_reason": None}


def _record_write_retry_settings() -> tuple[int, int]:
    """Bounded retry policy for request accounting under SQLite write locks."""
    try:
        attempts = int(os.environ.get("LCP_DB_WRITE_RETRIES", "5"))
    except ValueError:
        attempts = 5
    try:
        backoff_ms = int(os.environ.get("LCP_DB_WRITE_BACKOFF_MS", "200"))
    except ValueError:
        backoff_ms = 200
    return max(1, min(attempts, 20)), max(0, min(backoff_ms, 5000))


def _is_locked_db_error(exc: Exception) -> bool:
    orig = getattr(exc, "orig", exc)
    return isinstance(orig, Exception) and "locked" in str(orig).lower()


def _insert_request_with_retry(session, make_request, *, profile, provider):
    attempts, backoff_ms = _record_write_retry_settings()
    for attempt in range(attempts):
        req = make_request()
        try:
            session.add(req)
            session.commit()
            return req
        except SAOperationalError as exc:
            session.rollback()
            if not _is_locked_db_error(exc) or attempt == attempts - 1:
                raise
            delay_ms = min(backoff_ms * (2 ** attempt), 5000)
            logger.warning("cost_record_retry", profile=profile,
                           provider=provider, attempt=attempt + 1,
                           delay_ms=delay_ms, error=str(exc)[:200])
            if delay_ms:
                time.sleep(delay_ms / 1000.0)
    raise RuntimeError("unreachable")


def record_cost(engine, profile: str, model: str, provider: str, cost_info: dict,
                success: bool, error_type: str | None, tools_blocked: list[str],
                error_detail: str | None = None,
                conversation_id: str | None = None,
                agent_generated: bool | None = None,
                agent_identity: str | None = None,
                api_key_id: int | None = None) -> None:
    """Record cost data to SQLite and track against budgets.

    ``conversation_id`` (optional): the resolved per-conversation id (client
    session header, body key, or content anchor). Stamped onto the new row AND the routing
    decisions written during this call, so the unified Conversations view can
    group request + provider logs by conversation. NULL (no header present /
    legacy) is later covered by the deterministic burst backfill.

    ``api_key_id`` (optional, alembic 044): the virtual key that authenticated this
    call, stamped so a key-scoped budget can sum real spend instead of carrying a
    counter. NULL for unauthenticated calls and for rows written before 044.

    ``agent_generated`` / ``agent_identity`` (optional): the caller's own declaration
    (``X-Agent-Generated`` / ``X-Agent-Identity``). Stored as a **tri-state** —
    True/False/None — because "the caller said it is not an agent" and "the caller said
    nothing" are different facts, and a NULL counted as ``0`` would let every unlabelled
    request be read as a person. Persisted only; nothing here changes routing, cost or
    which provider serves the call.
    """
    cost = cost_info.get("cost", 0)
    ts = datetime.now(timezone.utc).isoformat()

    # CUR-270: record what served this, not just what we asked for. `provider`/`model`
    # stay the raw strings; these ids are the resolved identity, NULL when unknowable.
    identity = _stamp_identity(provider, model, ts, engine)

    # None stays None; a declaration is stored as 1/0 so a SQL `= 1` filter is unambiguous.
    generated_flag = None if agent_generated is None else (1 if agent_generated else 0)

    rid = None
    with get_session(engine) as session:
        def _make_request():
            return RequestModel(
                timestamp=ts,
                profile=profile,
                model=model,
                provider=provider,
                prompt_tokens=cost_info.get("prompt_tokens", 0),
                completion_tokens=cost_info.get("completion_tokens", 0),
                cache_hit_tokens=cost_info.get("cache_hit_tokens", 0),
                cache_miss_tokens=cost_info.get("cache_miss_tokens", 0),
                cost=cost,
                latency_ms=cost_info.get("latency_ms", 0),
                success=1 if success else 0,
                error_type=error_type,
                error_detail=error_detail,
                tools_blocked=",".join(tools_blocked) if tools_blocked else None,
                deployment_id=identity["deployment_id"],
                release_id=identity["release_id"],
                registry_version=identity["registry_version"],
                agent_generated=generated_flag,
                agent_identity=(agent_identity or None),
                api_key_id=api_key_id,
            )
        req = _insert_request_with_retry(
            session, _make_request, profile=profile, provider=provider)
        rid = req.id

    # Stamp the conversation correlation id (client's real session header) onto
    # this request row + the routing rows written during the call. Best-effort:
    # a stamping failure must never fail the request that was already recorded.
    if conversation_id and rid is not None:
        try:
            from .work_conversations import stamp_new
            stamp_new(request_id=rid, conversation_id=conversation_id,
                      profile=profile, ts=ts)
        except Exception:  # noqa: BLE001
            logger.warning("conversation_stamp_failed", profile=profile,
                           error="")

    # Track spend against key (when key auth is wired in)

    # ── Plugin hooks ──────────────────────────────────────────────────────
    # If the provider has a plugin, let it record the tokens (e.g. llama.cpp
    # local tracking, or future plugins that need request-level callbacks).
    if success:
        plugin = resolve_service("pricing", fallback=get_registry).for_provider(provider)
        if plugin is not None and hasattr(plugin, "record_tokens"):
            try:
                plugin.record_tokens(
                    model,
                    prompt_tokens=cost_info.get("prompt_tokens", 0)
                                 + cost_info.get("cache_miss_tokens", 0),
                    completion_tokens=cost_info.get("completion_tokens", 0),
                    cache_hit_tokens=cost_info.get("cache_hit_tokens", 0),
                    latency_ms=cost_info.get("latency_ms", 0),
                )
            except Exception as exc:
                logger.warning("plugin_record_tokens_failed",
                               provider=provider, error=str(exc))
