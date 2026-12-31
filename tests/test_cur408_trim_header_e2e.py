"""CUR-408 end-to-end: a trimmed ACP turn reaches the caller's HTTP header.

The unit test in `test_cur408_trim_reaches_caller.py` proves the wire builds the
notice. This file proves the notice survives the actual path:

    handler.do_POST -> try_chain -> forward_request -> forward_agy_acp
                    -> _agy_openai_body -> warning_sink -> X-LCP-Context-Warning

Only the agy turn itself is stubbed (`_run_turn` / the transport), so every
argument-passing hop in between is the real code. A test that stubbed `try_chain`
— as the older near-limit tests do — would pass even if `forward_request` dropped
the sink on the floor, which is precisely the defect being prevented.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from unittest.mock import MagicMock, patch

import pytest

from src.server import LCPHandler


class _TestHandler(LCPHandler):
    def __init__(self, path="/", method="GET", engine=None):
        self.path = path
        self.command = method
        self.headers = {}
        self.request_version = "HTTP/1.1"
        self.requestline = f"{method} {path} HTTP/1.1"
        self.raw_requestline = f"{method} {path} HTTP/1.1".encode()
        self.client_address = ("127.0.0.1", 0)
        self.send_response = MagicMock()
        self.send_header = MagicMock()
        self.end_headers = MagicMock()
        self.wfile = MagicMock()
        self.wfile.write = MagicMock()
        self.rfile = MagicMock()
        self.rfile.read = MagicMock(return_value=b"{}")
        self._write_chunk = MagicMock()
        self.engine = engine
        self.log_error = MagicMock()


@pytest.fixture
def temp_db():
    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    from src.api.models import Base, get_engine
    engine = get_engine(db_path)
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()
    for ext in ["", "-wal", "-shm"]:
        try:
            os.unlink(db_path + ext)
        except FileNotFoundError:
            pass


def _acp_handler(temp_db, provider="gemini-sub"):
    """A handler whose ONLY provider is an agy_acp lane."""
    h = _TestHandler(path="/l2/chat/completions", method="POST", engine=temp_db)
    h.handler_config = MagicMock()
    LCPHandler.config = MagicMock()
    LCPHandler.config.profiles = {"l2": {
        "chain": [{"provider": provider, "model": "gemini-4-neon"}],
        "forbidden_tools": [],
        "auth_required": False,
    }}
    LCPHandler.config.get_profile = lambda name: LCPHandler.config.profiles.get(name)
    # `agy_binary` short-circuits the install check, which runs BEFORE the client
    # is constructed; sys.executable exists on every platform (macOS has no
    # /bin/true) and is never executed here because AgyAcpClient itself is
    # stubbed at the transport seam.
    LCPHandler.config.providers = {provider: {
        "wire": "agy_acp", "models": ["gemini-4-neon"],
        "prompt_byte_limit": 191_587, "agy_binary": sys.executable,
        "identity_scoped": False,
    }}
    LCPHandler.config.get_provider = lambda name: LCPHandler.config.providers.get(name)
    LCPHandler.config.get_pricing = MagicMock(return_value={
        "cache_hit": 0.01, "cache_miss": 0.5, "output": 1.0})
    LCPHandler.config.model_limits = {"gemini-4-neon": {"context_window": 48000}}
    return h


def _set_body(h, body: dict, extra_headers: dict | None = None):
    raw = json.dumps(body)
    h.headers = {"Content-Length": str(len(raw.encode()))}
    if extra_headers:
        h.headers.update(extra_headers)
    h.rfile.read = MagicMock(return_value=raw.encode())


def _fake_turn(text="OK"):
    """Stand-in for a successful agy turn."""
    turn = MagicMock()
    turn.text = text
    turn.requested_tool_calls = []
    turn.stop_reason = "end_turn"
    # Real ints: the wire copies these straight into usage and the token
    # verifier then does arithmetic on them.
    turn.input_tokens_est = 100
    turn.output_tokens_est = 1
    # A REAL dict, not a MagicMock: the response is post-processed by the token
    # verifier (token_verifier.verify), which does arithmetic on these numbers.
    turn.usage.return_value = {
        "input_tokens": 100, "output_tokens": 1, "source": "acp-estimate",
        "input_chars": 400, "output_chars": 2, "turns": 1, "tool_calls": 0,
        "duration_seconds": 0.1,
    }
    return turn


def _fake_client_class():
    """A stand-in AgyAcpClient.

    Stubbed at the transport, BELOW `fit_prompt` — so the real budgeting, the
    real `messages_dropped` count and the real sink append all execute. Stubbing
    `_agy_openai_body` (one level higher) would skip exactly the code under test
    and the test would pass no matter what the trim logic did.
    """
    class _Client:
        def __init__(self, *a, **k):
            self.on_text = k.get("on_text")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def initialize(self):
            return None

        def new_session(self, model=None):
            return "sess-1"

        def prompt(self, session_id, prompt, timeout=None):
            if self.on_text:
                self.on_text("OK")
            return _fake_turn()

    return _Client


def _big_conversation(n=45, filler=1500):
    msgs = [{"role": "user", "content": "filler " * filler} for _ in range(n)]
    msgs.append({"role": "user", "content": "Reply with exactly: OK"})
    return msgs


class TestTrimReachesTheHeader:
    def test_trimmed_turn_sets_the_context_warning_header(self, temp_db):
        """THE REQUIREMENT: a trim that happened inside the wire is visible outside."""
        h = _acp_handler(temp_db)
        _set_body(h, {"model": "gemini-4-neon", "stream": False,
                      "messages": _big_conversation()},
                  extra_headers={"X-LCP-Interactive": "1"})

        resp = {"id": "chatcmpl-x", "object": "chat.completion",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": "OK"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

        with patch("src.api.wire_agy_acp.AgyAcpClient", _fake_client_class()):
            h.do_POST()

        headers = {c[0][0]: c[0][1] for c in h.send_header.call_args_list}
        warning = headers.get("X-LCP-Context-Warning", "")
        assert warning, (
            "a trimmed ACP turn produced no X-LCP-Context-Warning header; the "
            "caller cannot tell a reduced answer from a complete one (CUR-408)")
        assert "trimmed" in warning
        assert "gemini-sub" in warning
        # It must name how much was dropped — a bare "trimmed" is not actionable.
        assert "older message(s) dropped" in warning

    def test_untrimmed_turn_sets_no_header(self, temp_db):
        """NEGATIVE CONTROL: a short conversation must not warn.

        Without this, the test above would pass even if the wire warned on every
        request — which would train the caller to ignore the header.
        """
        h = _acp_handler(temp_db)
        _set_body(h, {"model": "gemini-4-neon", "stream": False,
                      "messages": [{"role": "user", "content": "hi"}]},
                  extra_headers={"X-LCP-Interactive": "1"})

        resp = {"id": "chatcmpl-x", "object": "chat.completion",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": "OK"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

        with patch("src.api.wire_agy_acp.AgyAcpClient", _fake_client_class()):
            h.do_POST()

        headers = {c[0][0]: c[0][1] for c in h.send_header.call_args_list}
        assert "X-LCP-Context-Warning" not in headers, (
            "an untrimmed turn warned anyway; the header must mean something")

    def test_the_sink_survives_forward_request(self):
        """The defect hop: try_chain -> forward_request must not drop it.

        `try_chain` builds `_forward_kwargs`; if the sink is not added there, the
        wire is never given one and every test above still passes when it stubs
        the wire. Assert the wiring directly.
        """
        import inspect

        from src.api import request_pipeline
        src = inspect.getsource(request_pipeline.try_chain)
        assert '_forward_kwargs["warning_sink"] = warning_sink' in src, (
            "try_chain never hands warning_sink to forward_request, so a trim "
            "inside the wire cannot reach the caller (CUR-408)")
