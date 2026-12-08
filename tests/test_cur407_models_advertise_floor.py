"""CUR-407 — `/v1/models` must advertise a chain's context FLOOR, not its ceiling.

The 2026-12-07 incident: ``l2`` advertised 1,048,576 (its largest step) while
``gemini-4-neon`` — a real step in that chain — serves ~48k, and a 1.8M-token
conversation was trimmed to ~48k on every turn without a single log line.

``config.chain_context_window()`` returns the floor/ceiling, but the surface
clients actually read is ``_serve_models``, and it was never under test. These
tests lock the HTTP payload to that contract so a regression in the advertising
path (not just the pure function) fails CI.

* a profile whose chain mixes a 1M step and a 48k step must advertise 48000,
  and must carry ``chain_max_context`` showing the 1M ceiling,
* every per-step ``providers[].context_length`` must reflect its own limits,
* an unknown model must not silently zero the floor (its default still counts).
"""
import json
import os
import tempfile
from unittest.mock import MagicMock

from src.server import LCPHandler
from src.api.config import Config
from src.api.cost_cache import SettingsStore
from src.api.models import Base, get_engine


def _make_config(model_limits, profiles):
    """Build a real DB-backed Config with the given sections."""
    fd, db = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    engine = get_engine(db)
    Base.metadata.create_all(engine)
    store = SettingsStore(engine)
    store.set_config_section("model_limits", model_limits)
    store.set_config_section("profiles", profiles)
    cfg = Config(store=store)
    engine.dispose()
    for ext in ("", "-wal", "-shm"):
        try:
            os.unlink(db + ext)
        except FileNotFoundError:
            pass
    return cfg


class _Handler(LCPHandler):
    def __init__(self):
        self.path = "/v1/models"
        self.command = "GET"
        self.headers = {}
        self.request_version = "HTTP/1.1"
        self.requestline = "GET /v1/models HTTP/1.1"
        self.raw_requestline = self.requestline.encode()
        self.client_address = ("127.0.0.1", 0)
        self.send_response = MagicMock()
        self.send_header = MagicMock()
        self.end_headers = MagicMock()
        self.wfile = MagicMock()
        self.wfile.write = MagicMock()
        self.rfile = MagicMock()
        self.rfile.read = MagicMock(return_value=b"{}\n")
        self._write_chunk = MagicMock()
        self.engine = None
        self.log_error = MagicMock()


def _models_json(cfg):
    h = _Handler()
    h.config = cfg
    h._serve_models()
    data = b""
    for call in h.wfile.write.call_args_list:
        arg = call[0][0]
        data += arg.encode() if isinstance(arg, str) else bytes(arg)
    return json.loads(data)["data"]


def _by_id(items):
    return {m["id"]: m for m in items}


LIMITS = {
    "gemini-4-neon": {
        "context_window": 48000,
        "max_output_tokens": 32768,
        "supports_vision": False,
        "supports_thinking": True,
    },
    "deepseek-flash": {"context_window": 1048576, "supports_vision": False},
    "commandcode-flash": {"context_window": 128000, "supports_vision": False},
}

PROFILES = {
    "l2": {
        "forbidden_tools": [],
        "chain": [
            {"provider": "deepseek", "model": "deepseek-flash"},
            {"provider": "gemini-sub", "model": "gemini-4-neon"},
        ],
    },
    "l1": {
        "forbidden_tools": [],
        "chain": [
            {"provider": "commandcode", "model": "commandcode-flash"},
        ],
    },
}


def test_l2_advertises_floor_not_ceiling():
    models = _by_id(_models_json(_make_config(LIMITS, PROFILES)))
    l2 = models["l2"]
    # The chain's smallest step is gemini-4-neon at 48k; the largest is 1M.
    assert l2["context_window"] == 48000
    assert l2["max_model_len"] == 48000
    # The ceiling must still be visible, so the operator sees both numbers.
    assert l2["chain_max_context"] == 1048576


def test_per_step_context_length_is_that_models_own_limit():
    models = _by_id(_models_json(_make_config(LIMITS, PROFILES)))
    l2 = models["l2"]
    by_model = {p["model"]: p["context_length"] for p in l2["providers"]}
    assert by_model["gemini-4-neon"] == 48000
    assert by_model["deepseek-flash"] == 1048576


def test_vision_flagged_when_any_step_supports_it():
    limits = dict(LIMITS)
    limits["gemini-4-neon"] = dict(limits["gemini-4-neon"], supports_vision=True)
    models = _by_id(_models_json(_make_config(limits, PROFILES)))
    assert models["l2"]["supports_vision"] is True
    assert models["l1"]["supports_vision"] is False


def test_unknown_model_still_counts_with_default():
    """An unregistered chain model must not zero the floor; it defaults to 128k."""
    profiles = {
        "mystery": {
            "forbidden_tools": [],
            "chain": [{"provider": "x", "model": "no-limits-entry"}],
        }
    }
    models = _by_id(_models_json(_make_config(LIMITS, profiles)))
    assert models["mystery"]["context_window"] == 128000
    assert models["mystery"]["chain_max_context"] == 128000


def test_chain_max_context_is_ceiling_even_when_floor_matches_smallest():
    # Two steps of the same 48k limit: floor == ceiling == 48000.
    limits = {
        "a": {"context_window": 48000},
        "b": {"context_window": 48000},
    }
    profiles = {
        "p": {
            "forbidden_tools": [],
            "chain": [{"provider": "a", "model": "a"}, {"provider": "b", "model": "b"}],
        }
    }
    models = _by_id(_models_json(_make_config(limits, profiles)))
    assert models["p"]["context_window"] == 48000
    assert models["p"]["chain_max_context"] == 48000