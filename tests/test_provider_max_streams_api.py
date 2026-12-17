"""The admin API can SET the provider ceiling — otherwise max_streams is not a product feature.

A config key that can only be written by hand into the DB is a deployment hack, not a feature:
the operator must be able to declare "this provider serves N streams" from the provider surface,
the same place api_base and models are set.
"""
import json
from unittest.mock import MagicMock, patch

import pytest

from src.server import LCPHandler


class _H(LCPHandler):
    def __init__(self, path="/api/providers/sparks", method="POST", body=None):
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
        self.config.providers = {"sparks": {"api_base": "http://s/v1", "models": ["m"]}}
        self.config.raw = {"providers": {"sparks": {"api_base": "http://s/v1", "models": ["m"]}}}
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


class TestProviderMaxStreamsApi:
    def test_set_cap(self):
        h = _H(body={"max_streams": 8})
        h._serve_provider_update("sparks")
        assert h._sent["status"] == 200, h._sent
        assert h.config.raw["providers"]["sparks"]["max_streams"] == 8
        h.config.save.assert_called_once()

    def test_string_number_is_accepted(self):
        """Admin surfaces and JSON forms send strings; reject the value, not the syntax."""
        h = _H(body={"max_streams": "8"})
        h._serve_provider_update("sparks")
        assert h.config.raw["providers"]["sparks"]["max_streams"] == 8

    def test_zero_or_null_clears_the_ceiling(self):
        h = _H(body={"max_streams": 0})
        h.config.raw["providers"]["sparks"]["max_streams"] = 8
        h._serve_provider_update("sparks")
        assert "max_streams" not in h.config.raw["providers"]["sparks"]
        assert h._sent["status"] == 200

    def test_garbage_is_rejected_and_not_written(self):
        h = _H(body={"max_streams": "eight"})
        h._serve_provider_update("sparks")
        assert h._sent["status"] == 400
        assert "max_streams" not in h.config.raw["providers"]["sparks"]
        h.config.save.assert_not_called()

    def test_other_fields_are_untouched(self):
        h = _H(body={"max_streams": 4})
        h._serve_provider_update("sparks")
        assert h.config.raw["providers"]["sparks"]["api_base"] == "http://s/v1"
        assert h.config.raw["providers"]["sparks"]["models"] == ["m"]

    def test_absent_field_leaves_no_key(self):
        """Not sending max_streams must not create one — that would gate a provider
        the operator never capped."""
        h = _H(body={"api_base": "http://new/v1"})
        h._serve_provider_update("sparks")
        assert "max_streams" not in h.config.raw["providers"]["sparks"]


class TestProviderReadTimeoutApi:
    """The relay's silence ceiling is per provider, set from the same panel that
    owns api_base and models. A key only the DB can write is a deployment hack."""

    def test_set_timeout(self):
        h = _H(body={"read_timeout_s": 120})
        h._serve_provider_update("sparks")
        assert h._sent["status"] == 200, h._sent
        assert h.config.raw["providers"]["sparks"]["read_timeout_s"] == 120.0
        h.config.save.assert_called_once()

    def test_fractional_seconds_are_accepted(self):
        h = _H(body={"read_timeout_s": 90.5})
        h._serve_provider_update("sparks")
        assert h.config.raw["providers"]["sparks"]["read_timeout_s"] == 90.5

    def test_below_the_floor_is_raised_not_rejected(self):
        """A 5 s ceiling kills a working generation and fails over to a PAID
        provider, so the floor is enforced rather than punished with a 400."""
        h = _H(body={"read_timeout_s": 5})
        h._serve_provider_update("sparks")
        assert h.config.raw["providers"]["sparks"]["read_timeout_s"] == 30.0

    def test_zero_or_null_clears_the_override(self):
        """Cleared means 'inherit the global default' — NOT 'unbounded'."""
        for blank in (0, None, "", "0"):
            h = _H(body={"read_timeout_s": blank})
            h.config.raw["providers"]["sparks"]["read_timeout_s"] = 120
            h._serve_provider_update("sparks")
            assert "read_timeout_s" not in h.config.raw["providers"]["sparks"], blank

    def test_garbage_is_rejected_and_not_written(self):
        h = _H(body={"read_timeout_s": "soon"})
        h._serve_provider_update("sparks")
        assert h._sent["status"] == 400
        assert "read_timeout_s" not in h.config.raw["providers"]["sparks"]
        h.config.save.assert_not_called()

    def test_absent_field_leaves_no_key(self):
        h = _H(body={"api_base": "http://new/v1"})
        h._serve_provider_update("sparks")
        assert "read_timeout_s" not in h.config.raw["providers"]["sparks"]


class TestProviderCapacityWaitApi:
    """``capacity_wait_s`` is the operator's own budget at the max_streams ceiling."""

    def test_zero_is_persisted_not_treated_as_clear(self):
        s = _H(body={"capacity_wait_s": 0})
        s._serve_provider_update("sparks")
        assert s._sent["status"] == 200, s._sent
        assert s.config.raw["providers"]["sparks"]["capacity_wait_s"] == 0.0
        s.config.save.assert_called_once()

    def test_string_number_is_accepted(self):
        s = _H(body={"capacity_wait_s": "5"})
        s._serve_provider_update("sparks")
        assert s.config.raw["providers"]["sparks"]["capacity_wait_s"] == 5.0

    def test_null_clears_back_to_the_measured_budget(self):
        for blank in (None, ""):
            s = _H(body={"capacity_wait_s": blank})
            s.config.raw["providers"]["sparks"]["capacity_wait_s"] = 0
            s._serve_provider_update("sparks")
            assert "capacity_wait_s" not in s.config.raw["providers"]["sparks"], blank

    def test_garbage_and_negatives_are_rejected(self):
        for bad in ("soon", -1):
            s = _H(body={"capacity_wait_s": bad})
            s._serve_provider_update("sparks")
            assert s._sent["status"] == 400
            assert "capacity_wait_s" not in s.config.raw["providers"]["sparks"]
            s.config.save.assert_not_called()

    def test_absent_field_leaves_no_key(self):
        s = _H(body={"api_base": "http://new/v1"})
        s._serve_provider_update("sparks")
        assert "capacity_wait_s" not in s.config.raw["providers"]["sparks"]

    def test_list_includes_the_budget(self):
        h = _H(path="/api/providers", method="GET")
        h.config.providers = {"sparks": {"api_base": "http://s/v1", "models": ["m"],
                                         "capacity_wait_s": 0}}
        with patch("src.server.endpoints._resolved_provider_type", return_value="local"), \
             patch("src.server.endpoints._credential_store_for", return_value=None):
            h._serve_providers_list()
        assert h._sent["data"]["providers"]["sparks"]["capacity_wait_s"] == 0


class TestProviderListExposesTheLimits:
    """The list payload is what the edit form pre-fills from, and the form always
    posts the fields back. If the list omits a declared ceiling, opening a
    provider to change its model list sends blank and CLEARS the cap."""

    def test_list_includes_declared_values(self):
        h = _H(path="/api/providers", method="GET")
        h.config.providers = {"sparks": {"api_base": "http://s/v1", "models": ["m"],
                                         "max_streams": 8, "read_timeout_s": 120}}
        with patch("src.server.endpoints._resolved_provider_type", return_value="local"), \
             patch("src.server.endpoints._credential_store_for", return_value=None):
            h._serve_providers_list()
        p = h._sent["data"]["providers"]["sparks"]
        assert p["max_streams"] == 8
        assert p["read_timeout_s"] == 120

    def test_list_reports_undeclared_as_null(self):
        h = _H(path="/api/providers", method="GET")
        with patch("src.server.endpoints._resolved_provider_type", return_value="local"), \
             patch("src.server.endpoints._credential_store_for", return_value=None):
            h._serve_providers_list()
        p = h._sent["data"]["providers"]["sparks"]
        assert p["max_streams"] is None
        assert p["read_timeout_s"] is None
