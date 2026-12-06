"""CUR-350 regression pins — the two provider surfaces the issue names.

Both were broken while the chat path worked:

1. **The Test button** probed OpenCode's Go route without
   ``x-opencode-session``. That route rejects a session-less request with
   ``400 MissingSessionID``, so a route the proxy serves fine reported as
   broken from the UI. The chat path (``request_pipeline.forward_request``)
   has sent the header since CUR-350; the probe did not.

2. **The vision probe** imported ``src.api.model_capabilities``, a module the
   2026-11-29 platform overhaul (``ab0f2e4``) deleted along with the
   ``model_capabilities`` table. The import raised ``ModuleNotFoundError``
   inside the request handler, so the endpoint died instead of answering.

These tests drive the REAL handler method (``do_POST`` -> ``_serve_provider_test``)
and the REAL ``probe_vision``, not a description of them.
"""

import json

import pytest

from tests.test_endpoint_usage import TestHandler, _json_body
from tests.test_provider_test_model_resolution import _ok


def _handler(temp_db, body, config=None):
    engine = temp_db[1] if isinstance(temp_db, tuple) else temp_db
    h = TestHandler(path="/api/providers/test", method="POST",
                    engine=engine, body=body)
    if config is not None:
        h.config = config
    return h


def _sent_headers(mock_urlopen):
    req = mock_urlopen.call_args[0][0]
    # urllib normalises header names to Capitalised-Form.
    return {k.lower(): v for k, v in req.header_items()}


@pytest.fixture
def cfg(mock_config):
    return mock_config


class TestProbeSendsSessionHeader:
    """The probe must satisfy the vendor, not describe the failure."""

    def test_opencode_go_route_gets_a_session_header(self, temp_db, cfg):
        """The exact destination the issue names: the Go inference route."""
        h = _handler(temp_db, {
            "provider": "opencode",
            "api_base": "https://opencode.ai/inference/go/v1",
            "api_key": "sk-test",
            "model": "test-model",
        }, config=cfg)
        with _ok() as m:
            h.do_POST()
        headers = _sent_headers(m)
        assert "x-opencode-session" in headers, (
            "the probe still omits the header OpenCode's Go route requires; "
            f"sent: {sorted(headers)}"
        )
        assert headers["x-opencode-session"].strip(), "session header was empty"

    def test_opencode_provider_name_is_enough_without_the_host(self, temp_db, cfg):
        """A base_url override in front of the same route must still get it."""
        h = _handler(temp_db, {
            "provider": "opencode2",
            "api_base": "https://proxy.internal/v1",
            "api_key": "sk-test",
            "model": "test-model",
        }, config=cfg)
        with _ok() as m:
            h.do_POST()
        assert "x-opencode-session" in _sent_headers(m)

    def test_other_providers_headers_are_untouched(self, temp_db, cfg):
        """The OpenAI wire is asserted byte-stable elsewhere; don't leak headers."""
        for provider, base in (("test_prov", "https://test.api/v1"),
                               ("deepseek", "https://api.deepseek.com/v1"),
                               ("commandcode", "https://api.commandcode.ai/v1")):
            h = _handler(temp_db, {"provider": provider, "api_base": base,
                                   "api_key": "sk-test", "model": "test-model"},
                         config=cfg)
            with _ok() as m:
                h.do_POST()
            assert "x-opencode-session" not in _sent_headers(m), provider

    def test_every_probe_uses_a_distinct_session(self, temp_db, cfg):
        """A reused id would look like one client stream to the vendor."""
        seen = set()
        for _ in range(3):
            h = _handler(temp_db, {
                "provider": "opencode",
                "api_base": "https://opencode.ai/inference/go/v1",
                "api_key": "sk-test", "model": "test-model",
            }, config=cfg)
            with _ok() as m:
                h.do_POST()
            seen.add(_sent_headers(m)["x-opencode-session"])
        assert len(seen) == 3


class TestVisionProbeModuleExists:
    """``probe_vision`` must be importable — a deleted module is the bug."""

    def test_module_imports(self):
        from src.api.model_capabilities import probe_vision  # noqa: F401

    def test_module_does_not_depend_on_the_dropped_table(self):
        """The overhaul dropped ``model_capabilities``; the probe must not need it."""
        import inspect
        import src.api.model_capabilities as mc

        src_text = inspect.getsource(mc)
        for forbidden in ("sqlalchemy", "CREATE TABLE", "from ...api.models import"):
            assert forbidden not in src_text, (
                f"probe_vision must stay pure HTTP; found {forbidden!r}"
            )

    def test_empty_base_returns_error_instead_of_raising(self):
        """A probe must never break its caller (documented contract)."""
        from src.api.model_capabilities import probe_vision

        result = probe_vision("", None, "any-model", timeout=1)
        assert result["status"] == "error"
        assert result["error"]

    def test_unreachable_base_returns_error_instead_of_raising(self):
        from src.api.model_capabilities import probe_vision

        result = probe_vision("http://127.0.0.1:1", None, "any-model", timeout=1)
        assert result["status"] == "error"
        assert result["error"]

    def test_fixture_is_a_real_image_data_url(self):
        """The probe is worthless if the fixture stops being an image."""
        from src.api.model_capabilities import fixture_data_url

        url = fixture_data_url()
        assert url.startswith("data:image/")
        assert ";base64," in url
        import base64
        raw = base64.b64decode(url.split(",", 1)[1])
        assert raw[:4] in (b"\x89PNG", b"\xff\xd8\xff\xe0", b"\xff\xd8\xff\xe1")
        assert len(raw) > 500, "fixture truncated"
