"""The provider API must persist the fields a UI preset supplies.

The Gemini subscription preset (``cost_plugins/gemini_sub.py``) ships
``{"wire": "agy_acp", "interactive_only": True}``. The create/update endpoints
ignored both, so ``_select_wire_format`` fell back to the OpenAI wire and POSTed
to the provider's deliberately-empty ``api_base`` — a Gemini provider could be
added from the UI and never answer a single turn, with nothing in the response
saying why.

Verified against the live prod container 2026-12-01: a provider created with the
preset carried only api_base + models.
"""
import json
from unittest.mock import MagicMock, patch

import pytest

from src.server import LCPHandler


class _H(LCPHandler):
    def __init__(self, path="/api/providers/new", method="POST", body=None,
                 providers=None):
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
        self.rfile = MagicMock()
        self.engine = None
        self.config = MagicMock()
        self.config.providers = providers or {}
        self.config.raw = {"providers": dict(providers or {})}
        self._body = json.dumps(body or {}).encode()
        self._sent = {}

    def _read_body(self):
        return json.loads(self._body)

    def _send_json(self, data, status=200, headers=None):
        self._sent = {"data": data, "status": status, "headers": headers}

    def _audit(self, *a, **k):
        pass


@pytest.fixture(autouse=True)
def _no_side_effects():
    with patch("src.server.endpoints._auto_learn_model_contexts"), \
         patch("src.server.endpoints._wire_provider_plugin"), \
         patch("src.server.endpoints._credential_store_for", return_value=None), \
         patch("src.server.endpoints._provider_type_store_for", return_value=None), \
         patch("src.server.endpoints.resolve_service", return_value=None), \
         patch("src.api.cost_cache.get_refresher", return_value=MagicMock()):
        yield


class TestGeminiPresetFieldsSurviveTheApi:
    def test_create_persists_wire_and_gate(self):
        h = _H(body={"name": "gemini-sub", "type": "gemini", "api_base": "",
                     "models": ["gemini-4-neon"], "wire": "agy_acp",
                     "interactive_only": True})
        h._serve_provider_create()
        assert h._sent["data"].get("ok") is True, h._sent
        stored = h.config.raw["providers"]["gemini-sub"]
        assert stored["wire"] == "agy_acp"
        assert stored["interactive_only"] is True

    def test_update_can_relax_the_gate_without_touching_the_wire(self):
        h = _H(path="/api/providers/gemini-sub", method="PUT",
               body={"interactive_only": False},
               providers={"gemini-sub": {"api_base": "", "models": ["gemini-4-neon"],
                                         "wire": "agy_acp", "interactive_only": True}})
        h._serve_provider_update("gemini-sub")
        stored = h.config.raw["providers"]["gemini-sub"]
        assert stored["interactive_only"] is False
        assert stored["wire"] == "agy_acp"

    def test_an_absent_wire_is_not_invented(self):
        """A plain OpenAI-compatible provider must not gain a wire key."""
        h = _H(body={"name": "plain", "api_base": "http://127.0.0.1:9999",
                     "models": ["m"]})
        h._serve_provider_create()
        assert "wire" not in h.config.raw["providers"]["plain"]
