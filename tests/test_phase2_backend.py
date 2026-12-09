"""Phase 2 backend rework tests: /api/status/bar, Smart Routing HTTP API, migration 042."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from unittest.mock import MagicMock

from src.api.config import Config, PROVIDER_TYPES, infer_provider_type
from src.api.cost_cache import SettingsStore
from src.api.models import Base, Request as RequestModel, get_engine, get_session
from src.server import LCPHandler


class _Handler(LCPHandler):
    def __init__(self, path="/", method="GET", engine=None, config=None, body=None):
        self.path = path
        self.command = method
        self.headers = {}
        self.request_version = "HTTP/1.1"
        self.requestline = f"{method} {path} HTTP/1.1"
        self.raw_requestline = self.requestline.encode()
        self.client_address = ("127.0.0.1", 0)
        self.send_response = MagicMock()
        self.send_header = MagicMock()
        self.end_headers = MagicMock()
        self.wfile = MagicMock()
        self.rfile = MagicMock()
        raw = json.dumps(body) if isinstance(body, dict) else (body or "{}")
        raw_bytes = raw.encode() if isinstance(raw, str) else raw
        self.rfile.read = MagicMock(return_value=raw_bytes)
        if body is not None:
            self.headers["Content-Length"] = str(len(raw_bytes))
        self.log_error = MagicMock()
        self.engine = engine
        self.config = config


def _json_of(h) -> dict:
    for call in h.wfile.write.call_args_list:
        try:
            return json.loads(call[0][0])
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError):
            continue
    return {}


def _status_of(h):
    return h.send_response.call_args[0][0] if h.send_response.call_args else None


def test_status_bar_endpoint_returns_compact_summary(tmp_path):
    engine = get_engine(str(tmp_path / "bar.db"))
    Base.metadata.create_all(engine)
    store = SettingsStore(engine)
    cfg = Config(store=store)

    now = datetime.now(timezone.utc).isoformat()
    with get_session(engine) as s:
        s.add(RequestModel(
            timestamp=now, profile="l2", model="gpt-5", provider="openai",
            prompt_tokens=100, completion_tokens=50, cost=0.125, latency_ms=250, success=1,
        ))
        s.commit()

    h = _Handler("/api/status/bar", "GET", engine=engine, config=cfg)
    h.do_GET()
    assert _status_of(h) == 200
    body = _json_of(h)
    assert body["status"] in ("ok", "degraded", "alert")
    assert body["active_streams"] == 0
    assert body["today"]["requests"] == 1
    assert body["today"]["cost_usd"] == 0.125
    assert "providers" in body
    assert "active_alerts" in body
    assert "version" in body


def test_smart_routing_http_endpoints_roundtrip(tmp_path):
    engine = get_engine(str(tmp_path / "smart.db"))
    Base.metadata.create_all(engine)
    store = SettingsStore(engine)
    cfg = Config(store=store)
    cfg.save()

    # GET /api/routing/smart
    h = _Handler("/api/routing/smart", "GET", engine=engine, config=cfg)
    h.do_GET()
    assert _status_of(h) == 200
    body = _json_of(h)
    assert "classifier" in body and "profiles" in body and "available_models" in body

    # POST /api/routing/smart/classifier
    first_prov = next(iter(cfg.providers.keys()))
    first_mod = cfg.providers[first_prov]["models"][0]
    h2 = _Handler("/api/routing/smart/classifier", "POST", engine=engine, config=cfg, body={
        "provider": first_prov,
        "model": first_mod,
        "timeout_ms": 1500,
    })
    h2.do_POST()
    assert _status_of(h2) == 200
    assert _json_of(h2)["classifier"]["provider"] == first_prov

    # POST /api/routing/smart/profile
    first_prof = next(iter(cfg.profiles.keys()))
    h3 = _Handler("/api/routing/smart/profile", "POST", engine=engine, config=cfg, body={
        "profile": first_prof,
        "mode": "auto_tier",
    })
    h3.do_POST()
    assert _status_of(h3) == 200
    assert _json_of(h3)["smart"]["mode"] == "auto_tier"


def test_generalized_provider_types_and_clean_boot_tables(tmp_path):
    for vendor in ("openai", "anthropic", "deepseek", "openrouter", "google", "ollama", "vllm", "local"):
        assert vendor in PROVIDER_TYPES
    assert infer_provider_type("openai-prod") == "openai"
    assert infer_provider_type("ollama-desktop") == "ollama"

    # Clean non-Docker Base.metadata.create_all includes audit_logs & generalized provider_types
    db_path = str(tmp_path / "clean.db")
    engine = get_engine(db_path)
    Base.metadata.create_all(engine)
    con = sqlite3.connect(db_path)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "audit_logs" in tables
    assert "provider_types" in tables
    assert "model_capabilities" not in tables
    assert "routing_judgments" not in tables
    con.execute(
        "INSERT INTO provider_types (provider, type, created_at, updated_at) "
        "VALUES ('my-groq', 'groq', '2026-01-01', '2026-01-01')"
    )
    con.commit()
    con.close()
