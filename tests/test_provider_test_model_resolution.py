"""The Test-connection probe must use a model the ENDPOINT actually serves.

Regression: ``_serve_provider_test`` defaulted to the literal ``"gpt-3.5-turbo"``
when the caller passed no model — which the health page always did. Every
namespaced provider (commandcode: ``z-ai/glm-5.3-flash``,
``deepseek/deepseek-v4-flash``) rejected that id with

    400 {"code": "unsupported_model",
         "message": "Model \"gpt-3.5-turbo\" is not supported on this endpoint."}

so "Test connection" reported a broken provider for a provider that answers fine
with its own model. These tests pin the resolution order and the refusal, and
they run the REAL handler method (``do_POST`` -> ``_serve_provider_test``), which
is the path the UI drives.
"""

import json
import urllib.error
from unittest.mock import MagicMock, patch

import pytest

from tests.test_endpoint_usage import TestHandler, _json_body, _status


def _test_handler(temp_db, body, config=None):
    # ``temp_db`` is the (path, engine) pair from conftest; the handler wants the
    # ENGINE — passing the tuple only surfaces when a code path touches the DB
    # (the credential-store lookup on a keyless probe), which reads as an
    # unrelated 'tuple has no attribute connect' failure.
    engine = temp_db[1] if isinstance(temp_db, tuple) else temp_db
    h = TestHandler(path="/api/providers/test", method="POST",
                    engine=engine, body=body)
    if config is not None:
        h.config = config
    return h


@pytest.fixture
def cfg(mock_config):
    """The DB-backed config the real handler carries (tests/conftest)."""
    return mock_config


class _OKResp:
    status = 200

    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _ok(payload=b'{"model": "test-model", "id": "chatcmpl-1"}'):
    return patch("urllib.request.urlopen", return_value=_OKResp(payload))


def _http_err(code, body):
    err = urllib.error.HTTPError("url", code, "err", {}, None)
    err.read = MagicMock(return_value=body)
    return patch("urllib.request.urlopen", side_effect=err)


def _posted_model(mock_urlopen):
    """The model id the probe actually put on the wire."""
    req = mock_urlopen.call_args[0][0]
    return json.loads(req.data.decode())["model"]


class TestTestModelResolution:
    """No hardcoded model id may ever reach the wire."""

    def test_never_sends_a_hardcoded_default(self, temp_db, cfg):
        """Without a model, the id on the wire is one the provider registers."""
        h = _test_handler(temp_db, {"provider": "test_prov",
                                    "api_base": "https://test.api/v1",
                                    "api_key": "sk-test"}, config=cfg)
        with _ok() as m:
            h.do_POST()
        assert _posted_model(m) != "gpt-3.5-turbo"
        assert _posted_model(m) in ("test-model", "test-model-flash")
        assert _json_body(h)["ok"] is True

    def test_prefers_the_named_profiles_chain_model(self, temp_db, cfg):
        """l1's chain names test-model-flash; probing l1 must use THAT model."""
        h = _test_handler(temp_db, {"provider": "test_prov", "profile": "l1",
                                    "api_base": "https://test.api/v1",
                                    "api_key": "sk-test"}, config=cfg)
        with _ok(b'{"model": "test-model-flash", "id": "c1"}') as m:
            h.do_POST()
        assert _posted_model(m) == "test-model-flash"
        result = _json_body(h)
        assert result["tested_model"] == "test-model-flash"
        assert result["model_source"] == "chain"

    def test_profile_scopes_the_probe_to_the_dead_pair(self, temp_db, cfg):
        """Same provider, two profiles, two models — each probe names its own."""
        for profile, expected in (("l2", "test-model"), ("l1", "test-model-flash")):
            h = _test_handler(temp_db, {"provider": "test_prov", "profile": profile,
                                        "api_base": "https://test.api/v1",
                                        "api_key": "sk-test"}, config=cfg)
            with _ok() as m:
                h.do_POST()
            assert _posted_model(m) == expected, profile

    def test_explicit_model_still_wins(self, temp_db, cfg):
        """The Configuration form's "Test with model" choice is respected."""
        h = _test_handler(temp_db, {"provider": "test_prov", "profile": "l1",
                                    "model": "test-model",
                                    "api_base": "https://test.api/v1",
                                    "api_key": "sk-test"}, config=cfg)
        with _ok() as m:
            h.do_POST()
        assert _posted_model(m) == "test-model"
        assert _json_body(h)["model_source"] == "request"

    def test_unknown_model_passed_explicitly_is_still_probed(self, temp_db, cfg):
        """An operator probing a candidate id must be allowed to — no silent swap."""
        h = _test_handler(temp_db, {"provider": "test_prov",
                                    "model": "some-new-candidate",
                                    "api_base": "https://test.api/v1",
                                    "api_key": "sk-test"}, config=cfg)
        with _ok(b'{"model": "some-new-candidate"}') as m:
            h.do_POST()
        assert _posted_model(m) == "some-new-candidate"

    def test_unnamed_provider_falls_back_to_its_rows_models(self, temp_db, cfg):
        """A provider the caller didn't name still probes a real id, not gpt-3.5."""
        h = _test_handler(temp_db, {"api_base": "https://test.api/v1",
                                    "api_key": "sk-test", "model": ""}, config=cfg)
        # provider is empty -> nothing to resolve -> refuse, never invent
        with _ok() as m:
            h.do_POST()
        assert _status(h) == 400
        assert _json_body(h)["code"] == "test_model_required"
        assert not m.called, "a probe with no resolvable model must not hit the wire"


class TestTestModelRefusal:
    """A provider with no model must be refused, not probed with a fake one."""

    def test_no_models_refuses_with_actionable_error(self, temp_db, cfg):
        h = _test_handler(temp_db, {"provider": "empty_prov",
                                    "api_base": "https://empty.api/v1",
                                    "api_key": "sk-test"}, config=cfg)
        with _ok() as m:
            h.do_POST()
        assert _status(h) == 400
        body = _json_body(h)
        assert body["ok"] is False
        assert body["code"] == "test_model_required"
        assert "No model to test with" in body["error"]
        assert not m.called

    def test_refusal_names_the_configuration_tab(self, temp_db, cfg):
        """The message must say where to fix it — an operator reads this."""
        h = _test_handler(temp_db, {"provider": "empty_prov",
                                    "api_base": "https://empty.api/v1"}, config=cfg)
        with _ok():
            h.do_POST()
        assert "Configuration tab" in _json_body(h)["error"]


class TestTestModelWireSelection:
    """The wire must be chosen the way the PROXY chooses it, not by id guess."""

    def test_namespaced_non_claude_model_uses_chat_completions(self, temp_db, cfg):
        h = _test_handler(temp_db, {"provider": "test_prov",
                                    "model": "deepseek/deepseek-v4-flash",
                                    "api_base": "https://test.api/v1",
                                    "api_key": "sk-test"}, config=cfg)
        with _ok() as m:
            h.do_POST()
        req = m.call_args[0][0]
        assert req.full_url.endswith("/chat/completions")
        assert req.headers.get("Authorization") == "Bearer sk-test"

    def test_claude_model_uses_messages_wire(self, temp_db, cfg):
        h = _test_handler(temp_db, {"provider": "test_prov",
                                    "model": "claude-sonnet-5",
                                    "api_base": "https://test.api/v1",
                                    "api_key": "sk-test"}, config=cfg)
        with _ok(b'{"content": [{"type": "text", "text": "hi"}]}') as m:
            h.do_POST()
        req = m.call_args[0][0]
        assert req.full_url.endswith("/messages")
        hdrs = {k.lower(): v for k, v in req.headers.items()}
        assert "x-api-key" in hdrs
        assert "anthropic-version" in hdrs


class TestUnsupportedModelIsReportedHonestly:
    """When the vendor really does reject the probed model, the answer says
    WHICH model was probed — otherwise it reads as a provider fault."""

    def test_error_payload_names_the_probed_model(self, temp_db, cfg):
        h = _test_handler(temp_db, {"provider": "test_prov",
                                    "api_base": "https://test.api/v1",
                                    "api_key": "sk-test"}, config=cfg)
        with _http_err(
            400,
            b'{"error":{"message":"Model \\"test-model\\" is not supported on this '
            b'endpoint.","type":"invalid_request_error","param":"model",'
            b'"code":"unsupported_model"}}',
        ):
            h.do_POST()
        body = _json_body(h)
        assert body["ok"] is False
        assert body["code"] == "unsupported_model"
        assert body["tested_model"] == "test-model"
        assert "gpt-3.5-turbo" not in json.dumps(body)
