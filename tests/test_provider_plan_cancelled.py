"""Cancelled provider plans: marked in LCP config, identifiable in the API-call record.

Pavle's request (2026-12-23): "i would like to mark in lcp somehow the plans that
are cancelled. For example commandcode2 and opencode subs are cancelled right now,
can we somehow identify in the api calls?"

Mechanism under test (no schema change — the flag lives on the provider's config
entry in ``gateway_config:providers.<name>``):

  * ``plan_status: "cancelled"`` + ``cancelled_at`` is written by the admin API
    (PUT /api/providers/{name}) and reported back by GET /api/providers;
  * the router EXCLUDES a cancelled provider with its own reason
    ``plan_cancelled`` (not breaker / budget / provider_disabled), and that
    exclusion lands in the routing decision row read by the usage views;
  * the wire-time chain gate never attempts the provider: no forward_request, no
    retry, no breaker failure, and the chain falls through to the next provider;
  * a chain where every step is cancelled fails WITHOUT touching the wire and
    says "plan cancelled" in the error;
  * /v1/models stops advertising a cancelled provider as an option;
  * the health prober skips cancelled pairs instead of manufacturing FAILURES.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from src.api import routing_governance as gov
from src.api.config import Config
from src.api.cost_cache import init_settings
from src.api.health_prober import HealthProber
from src.api.models import Base, get_engine
from src.api.request_pipeline import AllProvidersFailedError, try_chain
from src.server import LCPHandler


# ── shared fixtures ──────────────────────────────────────────────────────────

def _cfg(tmp_path):
    engine = get_engine(str(tmp_path / "t.db"))
    Base.metadata.create_all(engine)
    store = init_settings(engine)
    cfg = Config(store=store)
    cfg.raw.setdefault("providers", {}).update({
        "opencode": {"api_base": "https://opencode.ai/inference/go/v1", "models": []},
        "commandcode2": {"api_base": "https://api.commandcode.ai/provider/v1",
                         "models": ["deepseek-v4-flash"]},
        "deepseek": {"api_base": "https://api.deepseek.com/v1",
                     "models": ["deepseek-v4-flash"]},
    })
    cfg.raw.setdefault("profiles", {})["l2"] = {"chain": [
        {"provider": "opencode", "model": "deepseek-v4-pro"},
        {"provider": "commandcode2", "model": "deepseek-v4-flash"},
        {"provider": "deepseek", "model": "deepseek-v4-flash"},
    ]}
    cfg.save()
    return cfg, engine


class _Handler(LCPHandler):
    """Minimal handler double, same shape as test_provider_max_streams_api."""

    def __init__(self, path="/api/providers/opencode", method="PUT", body=None):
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
        self.config.providers = {"opencode": {"api_base": "https://opencode.ai/inference/go/v1",
                                              "models": []}}
        self.config.raw = {"providers": {"opencode": {"api_base": "https://opencode.ai/inference/go/v1",
                                                      "models": []}}}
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
         patch("src.server.endpoints._provision_identity_for", return_value=None), \
         patch("src.server.endpoints.resolve_service", return_value=None), \
         patch("src.server.endpoints._validate_api_base_destination", return_value=None), \
         patch("src.api.cost_cache.get_refresher", return_value=MagicMock()):
        yield


def _chain_config(providers=None):
    cfg = MagicMock()
    cfg.providers = providers or {
        "opencode": {"api_base": "https://opencode.ai/inference/go/v1",
                     "plan_status": "cancelled", "cancelled_at": "2026-12-23"},
        "deepseek": {"api_base": "https://api.deepseek.com/v1"},
    }
    cfg.model_limits = {}
    cfg.profiles = {}
    cfg.settings = {}
    cfg.raw = {}
    return cfg


def _chain():
    return {"chain": [{"provider": "opencode", "model": "deepseek-v4-pro"},
                      {"provider": "deepseek", "model": "deepseek-v4-flash"}]}


BODY = {"messages": [{"role": "user", "content": "hi"}], "model": "x"}


# ── admin surface: mark / clear ─────────────────────────────────────────────

class TestPlanStatusApi:
    def test_marking_cancelled_writes_status_and_timestamp(self):
        h = _Handler(body={"plan_status": "cancelled"})
        h._serve_provider_update("opencode")
        assert h._sent["status"] == 200
        pdata = h.config.raw["providers"]["opencode"]
        assert pdata["plan_status"] == "cancelled"
        assert pdata["cancelled_at"], "cancelled_at must be stamped so spend has a cut-off"

    def test_explicit_date_is_kept(self):
        h = _Handler(body={"plan_status": "cancelled", "cancelled_at": "2026-12-23",
                           "cancelled_note": "sub ended"})
        h._serve_provider_update("opencode")
        pdata = h.config.raw["providers"]["opencode"]
        assert pdata["cancelled_at"] == "2026-12-23"
        assert pdata["cancelled_note"] == "sub ended"

    def test_clearing_removes_every_field(self):
        h = _Handler(body={"plan_status": "active"})
        h.config.raw["providers"]["opencode"].update({
            "plan_status": "cancelled", "cancelled_at": "2026-12-23",
            "cancelled_note": "sub ended"})
        h._serve_provider_update("opencode")
        pdata = h.config.raw["providers"]["opencode"]
        assert "plan_status" not in pdata
        assert "cancelled_at" not in pdata
        assert "cancelled_note" not in pdata

    def test_empty_string_also_clears(self):
        h = _Handler(body={"plan_status": ""})
        h.config.raw["providers"]["opencode"]["plan_status"] = "cancelled"
        h._serve_provider_update("opencode")
        assert "plan_status" not in h.config.raw["providers"]["opencode"]

    def test_garbage_is_rejected_and_not_written(self):
        h = _Handler(body={"plan_status": "paused"})
        h._serve_provider_update("opencode")
        assert h._sent["status"] == 400
        assert "plan_status" not in h.config.raw["providers"]["opencode"]

    def test_absent_field_leaves_the_status_alone(self):
        h = _Handler(body={"max_streams": 4})
        h.config.raw["providers"]["opencode"].update({
            "plan_status": "cancelled", "cancelled_at": "2026-12-23"})
        h._serve_provider_update("opencode")
        assert h.config.raw["providers"]["opencode"]["plan_status"] == "cancelled"

    def test_list_reports_status_and_date(self):
        h = _Handler(method="GET")
        h.config.providers = {
            "opencode": {"api_base": "u", "plan_status": "cancelled",
                         "cancelled_at": "2026-12-23", "cancelled_note": "ended"},
            "deepseek": {"api_base": "u"},
        }
        h._serve_providers_list()
        data = h._sent["data"]["providers"]
        assert data["opencode"]["plan_status"] == "cancelled"
        assert data["opencode"]["cancelled_at"] == "2026-12-23"
        assert data["opencode"]["cancelled_note"] == "ended"
        assert data["deepseek"]["plan_status"] == "active"
        assert data["deepseek"]["cancelled_at"] is None


# ── governance: excluded with its OWN reason ────────────────────────────────

def test_governance_excludes_cancelled_plan_with_plan_cancelled_reason(tmp_path):
    cfg, _ = _cfg(tmp_path)
    cfg.raw["providers"]["opencode"].update({
        "plan_status": "cancelled", "cancelled_at": "2026-12-23"})
    cfg.raw["providers"]["commandcode2"].update({
        "plan_status": "cancelled", "cancelled_at": "2026-12-23"})
    cfg.save()
    chain = [{"provider": "opencode", "model": "deepseek-v4-pro"},
             {"provider": "commandcode2", "model": "deepseek-v4-flash"},
             {"provider": "deepseek", "model": "deepseek-v4-flash"}]
    gv = gov.apply_hard_constraints(chain, cfg, gov.make_context(
        cfg, profile="l2", has_vision=False, request_tokens=10))
    assert [s["provider"] for s in gv.eligible] == ["deepseek"]
    assert gv.reason_counts().get(gov.REASON_PLAN_CANCELLED) == 2
    ex = [e for e in gv.exclusions if e["reason"] == "plan_cancelled"]
    assert {e["provider"] for e in ex} == {"opencode", "commandcode2"}
    assert all("2026-12-23" in e["detail"] for e in ex)
    # the reason vocabulary itself must know the value (metrics explode on it)
    assert gov.REASON_PLAN_CANCELLED in gov.EXCLUSION_REASONS


def test_decision_row_carries_plan_cancelled_as_the_exclusion_reason(tmp_path):
    """The per-call record (routing_decisions.excluded_json) names the reason."""
    import test_auto_intent_v2 as t2

    cfg, _ = t2._cfg(tmp_path)
    cfg.raw.setdefault("providers", {}).setdefault("opencode", {})
    cfg.raw["providers"]["opencode"].update({
        "plan_status": "cancelled", "cancelled_at": "2026-12-23"})
    cfg.save()
    from src.api import smart_routing as sr
    sr.set_classifier_config(cfg, "deepseek", t2.MODEL_CHEAP, timeout_ms=1200)
    sr.set_profile_smart_config(cfg, "coder", "auto_intent", intents={
        "code": t2.MODEL_CLOUD, "qa": t2.MODEL_CHEAP}, default="qa")
    chain = [{"provider": "opencode", "model": t2.MODEL_CLOUD},
             {"provider": "deepseek", "model": t2.MODEL_CHEAP}]
    router = t2._router()
    with patch("src.api.smart_routing.classify_intent", return_value=t2._intent("code")):
        _, res = sr.resolve_smart_chain(router, chain, t2._user("fix the parser bug"),
                                        None, "coder", cfg)
    # the cancelled step is not chosen even though the intent maps to its model
    assert res[0]["provider"] == "deepseek"
    excluded = json.loads(t2._decision(router)["excluded_json"])
    hit = [e for e in excluded
           if e["provider"] == "opencode" and e["reason"] == "plan_cancelled"]
    assert hit, f"decision row must name plan_cancelled, got {excluded}"
    assert "2026-12-23" in hit[0]["detail"]


# ── wire-time gate: never attempted, chain falls over ────────────────────────

def test_cancelled_provider_is_never_attempted_and_chain_falls_over():
    seen = []

    def fwd(step_cfg, body, config, **kw):
        seen.append({"provider": step_cfg.get("provider"),
                     "base_url": step_cfg.get("base_url")})
        return ({"ok": True}, 200)

    with patch("src.api.request_pipeline.forward_request", side_effect=fwd) as m:
        resp, status, provider, model = try_chain("l2", _chain(), BODY, _chain_config())
    assert provider == "deepseek" and status == 200
    assert m.call_count == 1
    assert seen and seen[0]["provider"] == "deepseek"
    assert "deepseek" in str(seen[0]["base_url"])


def test_cancelled_skip_never_touches_the_breaker():
    cb = MagicMock()
    cb.is_available.return_value = True

    def resolve(name, fallback=None):
        if name == "circuit_breaker":
            return cb
        return fallback() if callable(fallback) else fallback

    with patch("src.api.request_pipeline.resolve_service", side_effect=resolve), \
         patch("src.api.request_pipeline.forward_request",
               return_value=({"ok": True}, 200)):
        _, _, provider, _ = try_chain("l2", _chain(), BODY, _chain_config())
    assert provider == "deepseek"
    # the cancelled provider never reached the breaker: no failure can be latched
    called = [c.args[0] for c in cb.is_available.call_args_list]
    assert "opencode" not in called


def test_all_cancelled_fails_without_attempting_and_says_why():
    cfg = _chain_config({
        "opencode": {"api_base": "https://opencode.ai/inference/go/v1",
                     "plan_status": "cancelled", "cancelled_at": "2026-12-23"},
        "commandcode2": {"api_base": "https://api.commandcode.ai/provider/v1",
                         "plan_status": "cancelled", "cancelled_at": "2026-12-23"},
    })
    chain = {"chain": [{"provider": "opencode", "model": "deepseek-v4-pro"},
                       {"provider": "commandcode2", "model": "deepseek-v4-flash"}]}
    with patch("src.api.request_pipeline.forward_request") as fwd:
        with pytest.raises(AllProvidersFailedError) as exc:
            try_chain("l2", chain, BODY, cfg)
    fwd.assert_not_called()
    msg = str(exc.value)
    assert msg.count("plan cancelled") == 2
    assert "opencode" in msg and "commandcode2" in msg
    assert "2026-12-23" in msg


def test_active_plan_is_still_routed_normally():
    with patch("src.api.request_pipeline.forward_request",
               return_value=({"ok": True}, 200)):
        _, _, provider, _ = try_chain("l2", _chain(), BODY, _chain_config({
            "opencode": {"api_base": "https://opencode.ai/inference/go/v1"},
            "deepseek": {"api_base": "https://api.deepseek.com/v1"},
        }))
    assert provider == "opencode", "no plan_status key == active, unchanged behaviour"


# ── /v1/models stops advertising it ─────────────────────────────────────────

def test_models_endpoint_drops_cancelled_provider_but_keeps_the_profile(tmp_path):
    cfg, _ = _cfg(tmp_path)
    cfg.raw["providers"]["opencode"].update({
        "plan_status": "cancelled", "cancelled_at": "2026-12-23"})
    cfg.save()
    out = json.loads(json.dumps(_models_payload(cfg)))
    l2 = [m for m in out if m["id"] == "l2"][0]
    assert [p["provider"] for p in l2["providers"]] == ["commandcode2", "deepseek"]


def test_models_endpoint_hides_a_profile_with_no_live_plan_left(tmp_path):
    cfg, _ = _cfg(tmp_path)
    cfg.raw["profiles"]["only-dead"] = {"chain": [
        {"provider": "opencode", "model": "deepseek-v4-pro"}]}
    cfg.raw["providers"]["opencode"].update({
        "plan_status": "cancelled", "cancelled_at": "2026-12-23"})
    cfg.save()
    out = _models_payload(cfg)
    assert "only-dead" not in [m["id"] for m in out]


def _models_payload(cfg):
    class _H(LCPHandler):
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

    h = _H()
    h.config = cfg
    h._serve_models()
    data = b""
    for call in h.wfile.write.call_args_list:
        arg = call[0][0]
        data += arg.encode() if isinstance(arg, str) else bytes(arg)
    return json.loads(data)["data"]


# ── health prober: a cancelled plan is not a failure ────────────────────────

class _FakeBreaker:
    def __init__(self):
        self.calls = []

    def get_health(self, provider, base_url, profile):
        return {"manual_override": None}

    def record_success(self, *a, **k):
        self.calls.append(("success",) + a)

    def record_failure(self, *a, **k):
        self.calls.append(("failure",) + a)


class _FakeSettings:
    def get(self, key):
        return None


class _FakeCreds:
    def get(self, provider):
        return "k"


class _FakeConfig:
    def __init__(self, providers):
        self.profiles = {"l2": {"chain": [{"provider": "opencode", "model": "m"}]}}
        self.providers = providers


def test_prober_skips_a_cancelled_plan_and_records_nothing():
    cfg = _FakeConfig({"opencode": {"api_base": "https://opencode.ai/inference/go/v1",
                                    "plan_status": "cancelled",
                                    "cancelled_at": "2026-12-23"}})
    b = _FakeBreaker()
    p = HealthProber(cfg, settings=_FakeSettings(), breaker=b,
                     credential_store=_FakeCreds())
    t = {"provider": "opencode", "base_url": "https://opencode.ai/inference/go/v1",
         "profile": "l2", "plan_status": "cancelled"}
    assert "plan cancelled" in p._skip_reason(t)
    res = p._cycle(force=True)
    assert res and res[0].get("skipped")
    assert b.calls == [], "a cancelled plan must not manufacture provider failures"


def test_prober_target_carries_plan_status():
    from src.api.health_prober import _targets_from_config
    cfg = _FakeConfig({"opencode": {"api_base": "https://opencode.ai/inference/go/v1",
                                    "plan_status": "cancelled"}})
    targets = _targets_from_config(cfg)
    assert targets and targets[0]["plan_status"] == "cancelled"


# ── visibility: a cancelled plan must read as "not active", not "dead" ───────

from src.server.api.health import HealthEndpoints  # noqa: E402


def _cancelled_cfg(tmp_path):
    cfg, engine = _cfg(tmp_path)
    cfg.raw["providers"]["commandcode2"].update({
        "plan_status": "cancelled", "cancelled_at": "2026-12-23",
        "cancelled_note": "sub lapsed"})
    cfg.raw["providers"]["opencode"].update({
        "plan_status": "cancelled", "cancelled_at": "2026-12-23"})
    cfg.save()
    return cfg, engine


class _HealthSurface:
    """Bare carrier for the HealthEndpoints methods — no sockets, no dispatch."""

    def __init__(self, config, skipped=None):
        self.config = config
        self.engine = None
        self._skipped = skipped or {}
        self._sent = {}
        self._got_breaker = None

    def _uptime_windows(self):
        return {}

    def _prober(self):
        p = MagicMock()
        p.skipped_pairs.return_value = self._skipped
        return p

    def _credentials(self):
        return None

    def _send_json(self, data, status=200, headers=None):
        self._sent = {"data": data, "status": status}

    _cancelled_plan_of = HealthEndpoints._cancelled_plan_of
    _build_providers_health_payload = HealthEndpoints._build_providers_health_payload
    _serve_health = HealthEndpoints._serve_health
    _serve_providers_health_api = HealthEndpoints._serve_providers_health_api


def _dead_row():
    return {"status": "dead", "consecutive_failures": 32360, "last_success": None,
            "last_failure": "2026-12-23T19:11:07Z", "last_failure_reason": "timeout",
            "manual_override": None, "tripped_until": None}


def _healthy_row():
    return {"status": "healthy", "consecutive_failures": 0,
            "last_success": "2026-12-24T19:00:00Z", "last_failure": None,
            "last_failure_reason": None, "manual_override": None,
            "tripped_until": None}


def _surface_for(tmp_path, skipped=None):
    cfg, _engine = _cancelled_cfg(tmp_path)
    breaker = MagicMock()
    breaker.get_all_health.return_value = {
        ("commandcode2", "https://api.commandcode.ai/provider/v1", "l2"): _dead_row(),
        ("deepseek", "https://api.deepseek.com/v1", "l2"): _healthy_row(),
    }
    s = _HealthSurface(cfg, skipped=skipped)
    s._got_breaker = breaker
    return s, breaker


def test_providers_health_reports_a_cancelled_plan_as_cancelled(tmp_path):
    HealthEndpoints._health_cache = None
    s, breaker = _surface_for(
        tmp_path,
        skipped={("opencode", "https://opencode.ai/inference/go/v1", "l2"):
                 "plan cancelled — not probed"})
    with patch("src.server.api.health._ep.resolve_service",
               side_effect=lambda k, fallback=None: breaker if k == "circuit_breaker"
               else (fallback() if callable(fallback) else fallback)):
        payload = s._build_providers_health_payload()

    row = payload["providers"]["commandcode2/l2"]
    assert row["status"] == "cancelled", "stored 'dead' row must be overridden"
    assert row["plan_status"] == "cancelled"
    assert row["cancelled_at"] == "2026-12-23"
    assert row["cancelled_note"] == "sub lapsed"
    # A skipped cancelled pair with no stored row is cancelled too, not unprobeable.
    assert payload["providers"]["opencode/l2"]["status"] == "cancelled"
    # Counted apart: nothing cancelled inflates the dead bucket any more.
    assert payload["summary"]["cancelled"] == 2
    assert payload["summary"]["dead"] == 0
    assert payload["summary"]["healthy"] == 1
    assert payload["summary"]["total"] == 3


def test_health_json_marks_cancelled_providers_not_dead(tmp_path):
    s, breaker = _surface_for(tmp_path)
    s._got_breaker = breaker
    with patch("src.server.api.health._ep.resolve_service",
               side_effect=lambda k, fallback=None: breaker if k == "circuit_breaker"
               else (fallback() if callable(fallback) else fallback)):
        s._serve_health()
    ps = s._sent["data"]["providers"]
    assert ps["commandcode2/l2"]["status"] == "cancelled"
    assert ps["deepseek/l2"]["status"] == "healthy"


def test_render_page_publishes_cancelled_plan_for_ui(tmp_path):
    cfg, engine = _cancelled_cfg(tmp_path)
    from src.ui.render import render_page
    html = render_page("pages/spend.html", cfg, engine, tab="usage")
    assert "var providerPlan = " in html
    assert '"opencode"' in html and '"commandcode2"' in html
    assert '"cancelled"' in html
    assert "usage.js" in html


def test_usage_ui_tells_the_operator_the_sub_is_not_active():
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    js = (root / "src/ui/templates/jinja/static/js/usage.js").read_text()
    assert "function planBanner" in js
    assert "no longer active" in js
    assert "tab-note" in js
    ph = (root / "src/ui/templates/jinja/static/js/providers-health.js").read_text()
    assert "st === 'cancelled'" in ph
    assert "not active" in ph
    assert "hcCancelled" in ph
