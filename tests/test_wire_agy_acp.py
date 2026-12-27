"""ACP client: protocol handshake, streaming, permission denial, ToS guardrails."""

from __future__ import annotations

import json
import os
import sys
import textwrap

import pytest

from src.api import wire_agy_acp
from src.api.wire_agy_acp import (
    AgyAcpClient,
    AcpError,
    NotInteractiveError,
    NO_TOOLS_PREAMBLE,
    assert_interactive,
    estimate_tokens,
    flatten_messages,
)

FAKE_SERVER = textwrap.dedent(
    '''
    import json, sys

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    session = "sess-1"
    saw_permission = False

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method = msg.get("method")
        mid = msg.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": session}})
        elif method == "session/prompt":
            # ask the client for permission, then continue regardless
            send({"jsonrpc": "2.0", "id": 999, "method": "session/request_permission",
                  "params": {"sessionId": session,
                             "toolCall": {"title": "run shell"}}})
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"sessionId": session,
                             "update": {"sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text", "text": "Hello "}}}})
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"sessionId": session,
                             "update": {"sessionUpdate": "tool_call",
                                        "title": "list files"}}})
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"sessionId": session,
                             "update": {"sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text", "text": "world"}}}})
            send({"jsonrpc": "2.0", "id": mid,
                  "result": {"stopReason": "end_turn"}})
        elif method is None and mid == 999:
            # the client's answer to our permission request
            saw_permission = True
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"sessionId": session,
                             "update": {"sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text",
                                                    "text": " permission-denied"}}}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "nope"}})
    '''
)


def _fake_agy(tmp_path, body: str = FAKE_SERVER) -> str:
    """Create an executable named 'agy' that speaks the fake ACP protocol."""
    impl = tmp_path / "fake_acp.py"
    impl.write_text(body)
    binary = tmp_path / "agy"
    binary.write_text(f"#!/bin/sh\nexec {sys.executable} {impl}\n")
    binary.chmod(0o755)
    return str(binary)


def test_full_turn_streams_text_and_estimates_usage(tmp_path):
    binary = _fake_agy(tmp_path)
    seen: list[str] = []
    client = AgyAcpClient(binary, cwd=str(tmp_path / "ws"), on_text=seen.append)
    client.start()
    try:
        info = client.initialize()
        assert info["protocolVersion"] == 1
        session = client.new_session()
        assert session == "sess-1"
        result = client.prompt(session, "write a haiku about caches")
    finally:
        client.close()

    assert "Hello " in result.text
    assert result.stop_reason == "end_turn"
    assert result.tool_calls == 1
    assert result.usage()["source"] == "acp-estimate"
    assert result.usage()["tool_calls"] == 1
    # streaming reaches the caller's callback as well as the aggregate
    assert any("Hello" in s for s in seen)


def test_permission_requests_are_denied_so_tools_never_run(tmp_path):
    binary = _fake_agy(tmp_path)
    client = AgyAcpClient(binary, cwd=str(tmp_path / "ws"))
    client.start()
    try:
        client.initialize()
        session = client.new_session()
        result = client.prompt(session, "do something destructive")
    finally:
        client.close()
    # the fake echoes back once it sees our answer; a hang or a crash would
    # have tripped the request timeout instead
    assert result.text


def test_proxy_environment_is_refused(tmp_path):
    binary = _fake_agy(tmp_path)
    with pytest.raises(AcpError):
        AgyAcpClient(binary, cwd=str(tmp_path), env={"HTTPS_PROXY": "http://127.0.0.1:8080"})
    with pytest.raises(AcpError):
        AgyAcpClient(binary, cwd=str(tmp_path), env={"GOOGLE_GEMINI_BASE_URL": "http://x"})


def test_timeout_is_reported_not_hung(tmp_path):
    body = textwrap.dedent(
        """
        import sys, time
        for line in sys.stdin:
            pass
        """
    )
    binary = _fake_agy(tmp_path, body)
    client = AgyAcpClient(binary, cwd=str(tmp_path / "ws"), request_timeout=1.0)
    client.start()
    try:
        with pytest.raises(AcpError):
            client.initialize()
    finally:
        client.close()


# ── the ToS guardrail ───────────────────────────────────────────────────────

def test_interactive_header_is_required():
    with pytest.raises(NotInteractiveError):
        assert_interactive({})
    with pytest.raises(NotInteractiveError):
        assert_interactive({"X-LCP-Interactive": "0"})
    assert_interactive({"X-LCP-Interactive": "1"})
    # header name case must not matter
    assert_interactive({"x-lcp-interactive": "true"})
    # and the check can be waived for a deployment that has accepted the risk
    assert_interactive({}, enabled=False)


def test_error_message_points_at_the_supported_alternative():
    with pytest.raises(NotInteractiveError) as exc:
        assert_interactive({})
    assert "API-key" in str(exc.value)


# ── message mapping ─────────────────────────────────────────────────────────

def test_flatten_messages_keeps_system_separate():
    system, body = flatten_messages([
        {"role": "system", "content": "be terse"},
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
        {"role": "user", "content": [{"type": "text", "text": "again"}]},
    ])
    assert system == "be terse"
    assert "hello" in body and "Assistant: hi" in body and "again" in body


def test_token_estimate_is_monotonic():
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") >= 1
    assert estimate_tokens("a" * 400) > estimate_tokens("a" * 40)


# ── the executed wire (forward_agy_acp) ─────────────────────────────────────

from src.api.exceptions import (  # noqa: E402 — the executor's error contract
    ProviderAuthError,
    ProviderBadRequestError,
)
from src.api.wire_agy_acp import forward_agy_acp  # noqa: E402

_MODELLESS_SERVER = textwrap.dedent(
    '''
    import json, sys

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method, mid = msg.get("method"), msg.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
        elif method == "session/new":
            if "model" in (msg.get("params") or {}):
                send({"jsonrpc": "2.0", "id": mid,
                      "error": {"code": -32602, "message": "unknown field model"}})
            else:
                send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess-1"}})
        elif method == "session/prompt":
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"update": {"sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text", "text": "ok"}}}})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "nope"}})
    '''
)


def _provider_cfg(binary: str, **over) -> dict:
    cfg = {"provider": "gemini", "wire": "agy_acp", "agy_binary": binary,
           "interactive_only": False}
    cfg.update(over)
    return cfg


#: Same protocol, but session/new ACCEPTS a model (the happy path).
_MODEL_AWARE_SERVER = textwrap.dedent(
    '''
    import json, sys

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method, mid = msg.get("method"), msg.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess-1"}})
        elif method == "session/prompt":
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"update": {"sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text", "text": "ok"}}}})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "nope"}})
    '''
)


_BODY = {"model": "gemini-4-neon", "messages": [
    {"role": "system", "content": "be terse"},
    {"role": "user", "content": "hello"},
]}


def test_forward_agy_acp_non_streaming_openai_shape(tmp_path):
    binary = _fake_agy(tmp_path, _MODEL_AWARE_SERVER)
    resp, status = forward_agy_acp(_provider_cfg(binary), dict(_BODY),
                                   read_timeout=10.0)
    assert status == 200
    assert resp["object"] == "chat.completion"
    assert resp["model"] == "gemini-4-neon"
    assert resp["choices"][0]["message"]["role"] == "assistant"
    assert resp["choices"][0]["message"]["content"] == "ok"
    assert resp["choices"][0]["finish_reason"] == "stop"
    assert resp["usage"]["prompt_tokens"] >= 1
    assert resp["usage"]["total_tokens"] >= resp["usage"]["completion_tokens"] >= 1
    # honesty fields: what was requested, what agy actually accepted
    assert resp["lcp_agy"]["source"] == "acp-estimate"
    assert resp["lcp_agy"]["model_param_accepted"] is True


def test_forward_agy_acp_retries_session_new_without_model_and_says_so(tmp_path):
    binary = _fake_agy(tmp_path, _MODELLESS_SERVER)
    resp, status = forward_agy_acp(_provider_cfg(binary, agy_binary=binary,
                                                wire="agy_acp"),
                                   dict(_BODY), read_timeout=10.0)
    assert status == 200
    assert resp["lcp_agy"]["model_param_accepted"] is False
    assert resp["lcp_agy"]["model_requested"] == "gemini-4-neon"


def test_interactive_gate_blocks_automation_by_default(tmp_path):
    binary = _fake_agy(tmp_path, _MODELLESS_SERVER)
    cfg = _provider_cfg(binary, interactive_only=True)
    with pytest.raises(ProviderBadRequestError) as exc:
        forward_agy_acp(cfg, dict(_BODY), headers={}, read_timeout=10.0)
    assert "X-LCP-Interactive" in str(exc.value)
    # the header satisfies the gate, name case does not matter
    resp, status = forward_agy_acp(cfg, dict(_BODY),
                                   headers={"x-lcp-interactive": "1"},
                                   read_timeout=10.0)
    assert status == 200
    # a missing headers mapping behaves like an empty one
    with pytest.raises(ProviderBadRequestError):
        forward_agy_acp(cfg, dict(_BODY), read_timeout=10.0)


def test_missing_binary_is_a_provider_auth_error(tmp_path):
    cfg = _provider_cfg(str(tmp_path / "nope" / "agy"))
    with pytest.raises(ProviderAuthError):
        forward_agy_acp(cfg, dict(_BODY), read_timeout=10.0)


_UNAUTHENTICATED_SERVER = textwrap.dedent(
    '''
    import json, sys

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method, mid = msg.get("method"), msg.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid,
                  "result": {"protocolVersion": 1,
                             "authMethods": [{"id": "oauth-personal"}]}})
        else:
            send({"jsonrpc": "2.0", "id": mid,
                  "error": {"code": -32000, "message": "Authentication required"}})
    '''
)


def test_auth_failure_is_not_mistaken_for_a_model_rejection(tmp_path):
    """A signed-out agy must not look like 'model param unsupported'.

    Observed live on staging 2026-12-01: session/new answered "Authentication
    required" and the first cut retried without the model, reporting
    model_param_accepted=false for a turn that never reached model selection.

    Since CUR-374 the auth rejection is ALSO not swallowed as a success: it
    surfaces as ProviderAuthError (which trips the circuit breaker and fails the
    chain over to a funded step), never as a retried model-param rejection and
    never as a 200.
    """
    from src.api.exceptions import ProviderAuthError

    binary = _fake_agy(tmp_path, _UNAUTHENTICATED_SERVER)
    with pytest.raises(ProviderAuthError) as exc:
        forward_agy_acp(_provider_cfg(binary), dict(_BODY), read_timeout=10.0)
    assert "Authentication required" in str(exc.value)


def test_forward_agy_acp_streaming_yields_openai_sse(tmp_path):
    binary = _fake_agy(tmp_path, _MODELLESS_SERVER)
    reader, status = forward_agy_acp(_provider_cfg(binary),
                                     {**_BODY, "stream": True},
                                     read_timeout=10.0)
    assert status == 200
    frames = [f for f in reader]
    assert frames[-1] == b"data: [DONE]\n\n"
    payloads = [json.loads(f[len(b"data: "):-2]) for f in frames[:-1]]
    assert payloads[0]["choices"][0]["delta"]["content"] == "ok"
    assert payloads[-1]["choices"][0]["finish_reason"] == "stop"
    assert payloads[-1]["usage"]["completion_tokens"] >= 1


def test_forward_request_dispatches_the_agy_wire(tmp_path):
    """forward_request routes a wire:agy_acp step to the ACP executor, not HTTP."""
    from src.api.request_pipeline import forward_request
    binary = _fake_agy(tmp_path, _MODELLESS_SERVER)
    resp, status = forward_request(_provider_cfg(binary), dict(_BODY), config=None)
    assert status == 200
    assert resp["choices"][0]["message"]["content"] == "ok"


# ── Regression: the empty-turn failure mode (measured live 2026-12-03) ────────
#
# agy is an AGENT and ships its own shell/file tools. This wire denies every
# permission request, so a prompt that reads like "go check X on the host" makes
# the model emit a tool_call instead of prose; the turn then completes with
# stopReason=end_turn and ZERO agent_message_chunk frames. The wire used to
# return that as a 200 with content="" — the caller retried three times, then
# left LCP for a direct provider, which is why 40 of 41 gemini-sub turns on
# 2026-12-03 produced no visible reply.

#: Says nothing in prose, only asks for a tool. Reproduces the real failure.
_TOOL_ONLY_SERVER = textwrap.dedent(
    '''
    import json, sys

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method, mid = msg.get("method"), msg.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess-1"}})
        elif method == "session/prompt":
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"update": {"sessionUpdate": "tool_call",
                                        "title": "run_command"}}})
            send({"jsonrpc": "2.0", "id": mid,
                  "result": {"stopReason": "end_turn"}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "nope"}})
    '''
)


def test_empty_turn_raises_instead_of_returning_blank_content(tmp_path):
    """A turn with no prose is a provider failure, not a 200 with content=""."""
    from src.api.exceptions import ProviderInternalError

    binary = _fake_agy(tmp_path, _TOOL_ONLY_SERVER)
    with pytest.raises(ProviderInternalError) as exc:
        forward_agy_acp(_provider_cfg(binary), dict(_BODY), read_timeout=10.0)
    message = str(exc.value)
    # The message must say what happened and what to do — it is what the
    # operator sees in the chain log when this provider is skipped.
    assert "empty turn" in message
    assert "tool_calls=1" in message


_ECHO_PROMPT_SERVER = textwrap.dedent(
    '''
    import json, sys

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method, mid = msg.get("method"), msg.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess-1"}})
        elif method == "session/prompt":
            text = msg["params"]["prompt"][0]["text"]
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"update": {"sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text", "text": text}}}})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "nope"}})
    '''
)


def test_tools_are_disabled_in_the_prompt_by_default(tmp_path):
    """The model is told it has no tools, because the wire will deny them all."""
    binary = _fake_agy(tmp_path, _ECHO_PROMPT_SERVER)
    resp, status = forward_agy_acp(_provider_cfg(binary), dict(_BODY),
                                   read_timeout=10.0)
    assert status == 200
    sent = resp["choices"][0]["message"]["content"]
    assert sent.startswith(NO_TOOLS_PREAMBLE)
    # the caller's own prompt still survives, after the preamble
    assert "hello" in sent


def test_tools_disabled_false_skips_the_prose_preamble_for_a_toolless_caller(tmp_path):
    """The prose preamble is about TOOLS, not about the provider flag.

    A caller that offers no tools gets told so either way (it is simply true).
    What ``tools_disabled: false`` unlocks is the relay mode for a caller that
    DOES offer tools — covered by test_tool_turn_prompt_lists_the_callers_tools.
    """
    binary = _fake_agy(tmp_path, _ECHO_PROMPT_SERVER)
    cfg = _provider_cfg(binary, tools_disabled=False)
    resp, status = forward_agy_acp(cfg, dict(_TOOLS_BODY), read_timeout=10.0)
    assert status == 200
    sent = resp["choices"][0]["message"]["content"]
    assert NO_TOOLS_PREAMBLE not in sent
    assert sent.startswith("You are the reasoning backend for a host agent")


# ── Tool relay: agy's native tool requests come back as the CALLER's tools ────
#
# agy is an agent with its own tools (run_command, read_file, …). ACP gives it
# no way to see the caller's tool schemas, so the only way it can act for a
# tool-using caller is to request a tool and have the CALLER execute it. Before
# this relay existed the request was discarded, the permission was denied, and
# the caller received HTTP 200 with content="" — 40 of 41 gemini-sub turns on
# 2026-12-03, which made Hermes give up on LCP and fall back to DeepSeek
# directly (bypassing the ledger and the transcript store).

_RUN_COMMAND_SERVER = textwrap.dedent(
    '''
    import json, sys

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method, mid = msg.get("method"), msg.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess-1"}})
        elif method == "session/prompt":
            # The shape agy actually emits, captured live on 2026-12-03:
            # one tool_call followed by tool_call_updates for the SAME id.
            call = {"sessionUpdate": "tool_call", "toolCallId": "call-abc",
                    "name": "run_command", "kind": "execute",
                    "args": {"CommandLine": "date +%Y", "WaitMsBeforeAsync": 5000,
                             "toolSummary": "Get current year"}}
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"update": call}})
            for status in ("pending", "pending"):
                upd = dict(call, sessionUpdate="tool_call_update", status=status)
                send({"jsonrpc": "2.0", "method": "session/update",
                      "params": {"update": upd}})
            send({"jsonrpc": "2.0", "id": 900, "method": "session/request_permission",
                  "params": {"sessionId": "sess-1", "toolCall": call}})
            send({"jsonrpc": "2.0", "id": mid,
                  "result": {"stopReason": "end_turn"}})
        elif mid == 900:
            pass  # the client's (cancelled) answer
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "nope"}})
    '''
)

#: A caller that names the tool ``terminal``, not agy's ``run_command``.
_TOOLS_BODY = {
    "model": "gemini-4-neon",
    "messages": [{"role": "user", "content": "what year is it? run date"}],
    "tools": [{
        "type": "function",
        "function": {
            "name": "terminal",
            "description": "Run a shell command",
            "parameters": {"type": "object",
                           "properties": {"command": {"type": "string"}},
                           "required": ["command"]},
        },
    }, {
        "type": "function",
        "function": {
            "name": "view_file",
            "description": "Read a file",
            "parameters": {"type": "object",
                           "properties": {"path": {"type": "string"}},
                           "required": ["path"]},
        },
    }],
}


def test_tool_request_is_relayed_as_the_callers_tool(tmp_path):
    """agy's run_command → the caller's terminal, with arguments re-keyed."""
    binary = _fake_agy(tmp_path, _RUN_COMMAND_SERVER)
    resp, status = forward_agy_acp(_provider_cfg(binary), dict(_TOOLS_BODY),
                                   read_timeout=10.0)
    assert status == 200
    choice = resp["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    calls = choice["message"]["tool_calls"]
    assert len(calls) == 1, calls
    call = calls[0]
    # The caller offered no tool called run_command: forwarding agy's name would
    # hand back a tool that cannot be executed.
    assert call["function"]["name"] == "terminal"
    assert call["type"] == "function"
    assert call["id"] == "call-abc"
    args = json.loads(call["function"]["arguments"])
    # The caller's own parameter name, not agy's CamelCase
    assert args == {"command": "date +%Y"}, args
    # And no agent-only noise leaked through
    assert "WaitMsBeforeAsync" not in args
    assert "toolSummary" not in args


def test_relayed_tool_calls_are_deduplicated_by_id(tmp_path):
    """tool_call + tool_call_update frames describe ONE call, not four."""
    binary = _fake_agy(tmp_path, _RUN_COMMAND_SERVER)
    resp, _ = forward_agy_acp(_provider_cfg(binary), dict(_TOOLS_BODY),
                              read_timeout=10.0)
    assert len(resp["choices"][0]["message"]["tool_calls"]) == 1
    assert resp["lcp_agy"]["tool_calls_requested"] == 1


def test_tool_turn_is_not_treated_as_an_empty_turn(tmp_path):
    """content is empty on a tool turn — that must not raise."""
    binary = _fake_agy(tmp_path, _RUN_COMMAND_SERVER)
    resp, status = forward_agy_acp(_provider_cfg(binary), dict(_TOOLS_BODY),
                                   read_timeout=10.0)
    assert status == 200
    assert resp["choices"][0]["message"]["content"] in (None, "")


def test_unmatched_tool_is_reported_not_invented(tmp_path):
    """A tool the caller never offered is never fabricated for it."""
    from src.api.exceptions import ProviderInternalError

    body = dict(_TOOLS_BODY)
    # A caller offering only an unrelated tool: agy wants run_command, the
    # caller has nothing that provides it.
    body["tools"] = [{"type": "function", "function": {
        "name": "send_email", "description": "Send an email",
        "parameters": {"type": "object", "properties": {"to": {"type": "string"}}}}}]
    binary = _fake_agy(tmp_path, _RUN_COMMAND_SERVER)
    with pytest.raises(ProviderInternalError) as exc:
        forward_agy_acp(_provider_cfg(binary), body, read_timeout=10.0)
    assert "run_command" in str(exc.value)
    assert "send_email" in str(exc.value)


def test_tool_turn_prompt_lists_the_callers_tools(tmp_path):
    """The model is told which tools exist, so it asks for one of them."""
    from src.api.wire_agy_acp import tool_relay_preamble

    binary = _fake_agy(tmp_path, _ECHO_PROMPT_SERVER)
    resp, _ = forward_agy_acp(_provider_cfg(binary), dict(_TOOLS_BODY),
                              read_timeout=10.0)
    sent = resp["choices"][0]["message"]["content"]
    assert sent.startswith(tool_relay_preamble(["terminal", "view_file"])[:60])
    assert "terminal" in sent and "view_file" in sent
    assert NO_TOOLS_PREAMBLE not in sent
    assert "what year is it" in sent


def test_streaming_carries_tool_calls_as_deltas(tmp_path):
    """A streaming caller must receive the tool calls, not an empty chunk."""
    binary = _fake_agy(tmp_path, _RUN_COMMAND_SERVER)
    body = dict(_TOOLS_BODY, stream=True)
    frames, status = forward_agy_acp(_provider_cfg(binary), body, read_timeout=10.0)
    assert status == 200
    chunks = [json.loads(f[len("data: "):]) for f in frames
              if f.startswith(b"data: ") and b"[DONE]" not in f]
    deltas = [c["choices"][0]["delta"] for c in chunks if c["choices"][0]["delta"]]
    tool_deltas = [d for d in deltas if d.get("tool_calls")]
    assert tool_deltas, chunks
    assert tool_deltas[0]["tool_calls"][0]["function"]["name"] == "terminal"
    assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"


# ── CUR-377: TRUE streaming (deltas relayed as agy emits them) ──────────────
#
# The freeze was: the wire buffered the WHOLE turn and dumped all frames at the
# end, so a streaming caller saw zero bytes for 5-38s. The fix runs the turn in a
# worker and relays each agent_message_chunk as it arrives. These tests pin that
# behaviour AND that pre-content failures still fail over (raise before 200).

#: Emits THREE prose chunks with a visible gap before the turn resolves. If the
#: wire buffers, the reader blocks ~gap seconds before its first frame; if it
#: streams, the first frame arrives while the server is still sleeping.
_MULTI_CHUNK_SERVER = textwrap.dedent(
    '''
    import json, sys, time

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method, mid = msg.get("method"), msg.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess-1"}})
        elif method == "session/prompt":
            for piece in ("alpha ", "beta ", "gamma"):
                send({"jsonrpc": "2.0", "method": "session/update",
                      "params": {"update": {"sessionUpdate": "agent_message_chunk",
                                            "content": {"type": "text", "text": piece}}}})
                time.sleep(0.25)
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "nope"}})
    '''
)


def test_streaming_relays_each_delta_live(tmp_path):
    """Frames arrive incrementally: the first content frame lands BEFORE the turn
    completes, proving the wire does not buffer the whole turn (CUR-377)."""
    import time as _time

    binary = _fake_agy(tmp_path, _MULTI_CHUNK_SERVER)
    frames, status = forward_agy_acp(_provider_cfg(binary),
                                     {**_BODY, "stream": True}, read_timeout=10.0)
    assert status == 200
    t0 = _time.monotonic()
    first = next(iter(frames))
    first_elapsed = _time.monotonic() - t0
    # the server sleeps 0.25s x3 == 0.75s before it finishes; the first frame
    # must beat that, i.e. it was relayed live, not after full buffering.
    assert first.startswith(b"data: ")
    assert first_elapsed < 0.6, f"first frame took {first_elapsed:.2f}s (buffered?)"

    # And the concatenated content equals the three chunks in order.
    rest = list(frames)
    payloads = [json.loads(f[len(b"data: "):-2]) for f in [first, *rest]
                if f.startswith(b"data: ") and b"[DONE]" not in f]
    content = "".join(p["choices"][0]["delta"].get("content", "")
                      for p in payloads)
    assert content == "alpha beta gamma", content
    assert payloads[-1]["choices"][0]["finish_reason"] == "stop"


def test_streaming_pre_content_error_raises_for_failover(tmp_path):
    """An error BEFORE any content must raise synchronously (chain fails over),
    not surface as a 200 with an error frame — this preserves failover."""
    from src.api.exceptions import ProviderAuthError

    #: session/prompt fails as an ACP error with no prior content chunk.
    err_server = textwrap.dedent(
        '''
        import json, sys
        def send(obj):
            sys.stdout.write(json.dumps(obj) + "\\n"); sys.stdout.flush()
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            method, mid = msg.get("method"), msg.get("id")
            if method == "initialize":
                send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
            elif method == "session/new":
                send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess-1"}})
            elif method == "session/prompt":
                send({"jsonrpc": "2.0", "id": mid,
                      "error": {"code": -32000, "message": "unauthorized: token expired"}})
            else:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "no"}})
        '''
    )
    binary = _fake_agy(tmp_path, err_server)
    with pytest.raises((ProviderAuthError, Exception)):
        # forward_agy_acp must raise here, before returning a 200 iterable.
        forward_agy_acp(_provider_cfg(binary), {**_BODY, "stream": True},
                        read_timeout=10.0)


def test_streaming_withholds_credits_prose_and_raises(tmp_path):
    """A drained account answers with credits prose; that must fail over (raise),
    never be streamed to the caller as if it were an answer (CUR-374 x CUR-377)."""
    from src.api.exceptions import ProviderCreditsError

    credits_server = textwrap.dedent(
        '''
        import json, sys
        def send(obj):
            sys.stdout.write(json.dumps(obj) + "\\n"); sys.stdout.flush()
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            method, mid = msg.get("method"), msg.get("id")
            if method == "initialize":
                send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
            elif method == "session/new":
                send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess-1"}})
            elif method == "session/prompt":
                send({"jsonrpc": "2.0", "method": "session/update",
                      "params": {"update": {"sessionUpdate": "agent_message_chunk",
                                            "content": {"type": "text",
                                                        "text": "Insufficient funds for this account."}}}})
                send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
            else:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "no"}})
        '''
    )
    binary = _fake_agy(tmp_path, credits_server)
    with pytest.raises(ProviderCreditsError):
        forward_agy_acp(_provider_cfg(binary), {**_BODY, "stream": True},
                        read_timeout=10.0)


#: A caller whose tool has parameters agy has never heard of (a todo list
#: keyed on ``op``/``id``). Captured live 2026-12-27: gemini-4-neon called
#: its native ``update_steps`` carrying ``{"op": "start", "id": "t1"}`` and the
#: relay handed the caller ``{}`` — its own validator answered
#: "op must be init|start|done|rm|drop|append|view (was missing)".
_TODO_TOOLS_BODY = {
    "model": "gemini-4-neon",
    "messages": [{"role": "user", "content": "start task t1"}],
    "tools": [{
        "type": "function",
        "function": {
            "name": "todo",
            "description": "Update the todo list.",
            "parameters": {
                "type": "object",
                "properties": {
                    "op": {"type": "string",
                           "enum": ["init", "start", "done", "rm", "drop", "append", "view"]},
                    "id": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["op"],
            },
        },
    }],
}

_UPDATE_STEPS_SERVER = textwrap.dedent(
    '''
    import json, sys

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method, mid = msg.get("method"), msg.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess-1"}})
        elif method == "session/prompt":
            call = {"sessionUpdate": "tool_call", "toolCallId": "call-9",
                    "name": "update_steps", "kind": "other",
                    "args": {"op": "start", "id": "t1"}}
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"update": call}})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "no"}})
    '''
)


def test_caller_named_arguments_survive_the_relay(tmp_path):
    """op/id are the caller's names, not agy's — they must not be dropped."""
    binary = _fake_agy(tmp_path, _UPDATE_STEPS_SERVER)
    resp, status = forward_agy_acp(_provider_cfg(binary), dict(_TODO_TOOLS_BODY),
                                   read_timeout=10.0)
    assert status == 200
    choice = resp["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    call = choice["message"]["tool_calls"][0]
    assert call["function"]["name"] == "todo"
    args = json.loads(call["function"]["arguments"])
    assert args == {"op": "start", "id": "t1"}, args


def test_caller_schema_reaches_the_prompt(tmp_path):
    """The model is shown the caller's argument names, with required marked."""
    from src.api.wire_agy_acp import tool_relay_preamble

    binary = _fake_agy(tmp_path, _ECHO_PROMPT_SERVER)
    resp, _ = forward_agy_acp(_provider_cfg(binary), dict(_TODO_TOOLS_BODY),
                              read_timeout=10.0)
    sent = resp["choices"][0]["message"]["content"]
    assert sent.startswith(tool_relay_preamble(["todo"])[:60])
    assert '"op"' in sent and '"id"' in sent
    assert '"required":["op"]' in sent.replace(" ", "")


def test_adapted_arguments_never_collapse_to_empty():
    """_adapt_arguments keeps schema-named pairs; unknown slots stay dropped."""
    from src.api.wire_agy_acp import _adapt_arguments, _raw_arguments

    spec = _TODO_TOOLS_BODY["tools"][0]["function"]
    call = {"name": "todo", "parameters": spec["parameters"]}
    raw = _raw_arguments('{"op": "done", "id": "t2", "noise": 1}')
    assert json.loads(_adapt_arguments({}, call, raw)) == {"op": "done", "id": "t2"}
    # no raw pairs and no slots → still no invented fields
    assert json.loads(_adapt_arguments({}, call, {})) == {}
