"""CUR-329 — in-flight provider fix, background titler, settings page.

Three behaviours land together and each can rot without raising:

1. **the in-flight entry lying** — a chain that falls back used to keep the
   PRIMARY step's provider on the live table for the whole call, so the page
   showed one provider while another was being billed;
2. **the titler failing loudly or doubly** — it runs out of band against a
   live provider, so a raise, a non-200, or a repeated call for an already
   titled conversation are all silent-wrong states worth pinning;
3. **the settings surface** — the toggle/picker page, its API, and the
   conversations-page hint that explains the "Untitled" rows.
"""

import json
import sqlite3
from unittest.mock import MagicMock, patch

import pytest

from src.api import conv_store
from src.api import conv_titler as ct
from src.api import inflight as fl

from page_js import page_js, section_js


@pytest.fixture(autouse=True)
def _clean_registry():
    fl.clear()
    yield
    fl.clear()


@pytest.fixture(autouse=True)
def _reset_titler():
    """The titler's queue and worker are process-global; tests start clean.

    ``_run_worker`` is stubbed so an ``enqueue`` in one test cannot start a
    real loop that races the assertions with live upstream calls.
    """
    with patch.object(ct, "_run_worker", lambda: None):
        ct.reset_for_tests()
        yield
    ct.reset_for_tests()


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("LCP_COSTS_DB", str(tmp_path / "costs.db"))
    conv_store.ensure_store()
    return tmp_path / "costs.db"


@pytest.fixture
def conv(store):
    """A conversation with a transcript long enough to be a titling candidate."""
    conv_store.capture_request(
        "sess-t", {"messages": [
            {"role": "user", "content": "audit the spark thermals"},
            {"role": "assistant", "content": "on it"},
            {"role": "user", "content": "also check the l2 budget"},
            {"role": "assistant", "content": "checked, 40% used"},
        ]},
        reply="done", profile="l2", model="m1",
        ts="2026-11-07T10:00:00+00:00")
    conv_store.upsert_conversation("sess-t", profile="l2", model="m1",
                                   source="live")
    conv_store.recount_conversation("sess-t")
    return "sess-t"


def _config(enabled=True, model=None, chain_head="head-model"):
    cfg = MagicMock()
    cfg.conversation_titling = {"enabled": enabled, "model": model}
    cfg.server = {"default_profile": "l2", "port": 8734}
    cfg.profiles = {"l2": {"chain": [
        {"provider": "prov", "model": chain_head, "base_url": "https://p/v1"}]}}
    cfg.providers = {"prov": {"api_base": "https://p/v1"}}
    return cfg


# ── 1. the in-flight registry: update() ──────────────────────────────────────

def test_update_moves_the_entry_to_the_step_on_the_wire():
    tok = fl.begin("l1", "head-model", "local-sparks")
    fl.update(tok, provider="deepseek", model="deepseek-v4-pro")
    row = fl.snapshot()[0]
    assert row["provider"] == "deepseek"
    assert row["model"] == "deepseek-v4-pro"


def test_update_keeps_fields_that_arrive_empty():
    """A partial announcement must not blank the other field."""
    tok = fl.begin("l1", "head-model", "local-sparks")
    fl.update(tok, provider="deepseek", model=None)
    row = fl.snapshot()[0]
    assert row["provider"] == "deepseek"
    assert row["model"] == "head-model"


def test_update_tolerates_none_and_unknown_tokens():
    """The chain calls this on every attempt; it must never be the thing that
    fails one."""
    fl.update(None, provider="p")
    fl.update("not-a-token", provider="p")
    assert fl.count() == 0


def test_update_cannot_resurrect_an_ended_entry():
    tok = fl.begin("l1", "m", "p")
    fl.end(tok)
    fl.update(tok, provider="other")
    assert fl.count() == 0


# ── 2. try_chain announces each attempted step ───────────────────────────────

@pytest.fixture
def chain_config():
    cfg = MagicMock()
    cfg.plugins = {}
    cfg.circuit_breaker = {
        "failures_dead": 5, "dead_cooldown_seconds": 300,
        "failures_degraded": 3, "degraded_cooldown_seconds": 60,
    }
    cfg.profiles = {"l2": {"chain": [
        {"provider": "first", "base_url": "https://first.com/v1", "model": "m1"},
        {"provider": "second", "base_url": "https://second.com/v1", "model": "m2"},
    ], "forbidden_tools": []}}
    cfg.providers = {
        "first": {"api_key_env": "KEY", "base_url": "https://first.com/v1"},
        "second": {"api_key_env": "KEY", "base_url": "https://second.com/v1"},
    }
    cfg.model_limits = {}
    cfg.get_provider_key.return_value = None
    cfg.retry = {}
    from src.api.circuit_breaker import get_circuit_breaker
    get_circuit_breaker(cfg)
    return cfg


def _body():
    return {"messages": [{"role": "user", "content": "hi"}]}


def test_on_step_fires_for_each_wire_attempt(chain_config):
    """First the primary, then — after it fails — the fallback step."""
    from src.api.exceptions import ProviderInternalError
    from src.api.request_pipeline import try_chain
    seen = []

    def fwd(step_cfg, body, config, session_id=None):
        if step_cfg["provider"] == "first":
            raise ProviderInternalError("boom")  # transient → chain falls through
        return {"ok": True}, 200

    with patch("src.api.request_pipeline.forward_request", side_effect=fwd):
        try_chain("l2", chain_config.profiles["l2"], _body(), chain_config,
                  on_step=lambda p, m: seen.append((p, m)))
    assert seen == [("first", "m1"), ("second", "m2")]


def test_on_step_does_not_fire_for_skipped_steps(chain_config):
    """A step the breaker refuses never reaches the wire, so announcing it
    would put a lie back on the live table."""
    from src.api.circuit_breaker import get_circuit_breaker
    from src.api.request_pipeline import try_chain
    cb = get_circuit_breaker(chain_config)
    cb.record_failure("first", "https://first.com/v1", "l2")
    cb.record_failure("first", "https://first.com/v1", "l2")
    cb.record_failure("first", "https://first.com/v1", "l2")
    cb.record_failure("first", "https://first.com/v1", "l2")
    cb.record_failure("first", "https://first.com/v1", "l2")
    seen = []
    with patch("src.api.request_pipeline.forward_request",
               return_value=({"ok": True}, 200)):
        try_chain("l2", chain_config.profiles["l2"], _body(), chain_config,
                  on_step=lambda p, m: seen.append((p, m)))
    assert seen == [("second", "m2")]


def test_a_raising_on_step_never_breaks_the_chain(chain_config):
    """The registry is an observation aid; a broken aid must not 502 the call
    it observes."""
    from src.api.request_pipeline import try_chain
    with patch("src.api.request_pipeline.forward_request",
               return_value=({"ok": True}, 200)):
        body, status, *_ = try_chain(
            "l2", chain_config.profiles["l2"], _body(), chain_config,
            on_step=lambda p, m: (_ for _ in ()).throw(RuntimeError("nope")))
    assert status == 200


def test_the_chat_handler_wires_on_step_and_enqueues_the_titler():
    """Structural, like the registry's cleanup guard: driving a real request
    would need a live provider, and the property is that the handler PASSES
    the pieces."""
    path = "src/server/handler.py"
    src = open(path, encoding="utf-8").read()
    assert "on_step=_note_inflight_step" in src, \
        "the chain is not moving the in-flight entry"
    assert src.count("conv_titler.enqueue(conversation_id") >= 2, \
        "the titler is not fed from both capture sites (stream + buffered)"


# ── 3. the titler: queue ─────────────────────────────────────────────────────

def test_enqueue_dedups_and_counts(conv):
    ct.enqueue("sess-t", config=_config())
    ct.enqueue("sess-t", config=_config())
    assert ct.pending_count() == 1


def test_enqueue_ignores_none_and_empty(conv):
    ct.enqueue(None, config=_config())
    ct.enqueue("", config=_config())
    assert ct.pending_count() == 0


def test_enqueue_drops_ids_when_disabled(conv):
    ct.enqueue("sess-t", config=_config(enabled=False))
    assert ct.pending_count() == 0


def test_enabled_flag_fails_open(conv):
    """An unreadable config must not silently switch titling off — the flag
    gates an improvement, and failing closed disables it by accident."""
    broken = MagicMock()
    broken.conversation_titling = property(lambda self: (_ for _ in ()).throw(
        RuntimeError("unreadable")))
    assert ct._enabled(broken) is True


def test_take_next_skips_already_titled_conversations(conv):
    conv_store.upsert_conversation("sess-t", name="Spark thermals")
    ct.enqueue("sess-t", config=_config())
    assert ct._take_next() is None, "an already-named conversation became an upstream call"


def test_take_next_skips_tiny_conversations(conv):
    conv_store.capture_request(
        "sess-small", {"messages": [{"role": "user", "content": "hi"}]},
        reply="hello", profile="l2", model="m1",
        ts="2026-11-07T10:01:00+00:00")
    conv_store.upsert_conversation("sess-small", profile="l2", model="m1")
    conv_store.recount_conversation("sess-small")
    ct.enqueue("sess-small", config=_config())
    assert ct._take_next() is None


def test_take_next_returns_a_real_candidate(conv):
    ct.enqueue("sess-t", config=_config())
    assert ct._take_next() == "sess-t"


# ── 4. the titler: the call and the write ────────────────────────────────────

def test_parse_title_reply_extracts_both_lines():
    name, summary = ct._parse_title_reply(
        "NAME: Spark thermal audit\nSUMMARY: Checked DGX Spark temps and the l2 budget.\n")
    assert name == "Spark thermal audit"
    assert summary == "Checked DGX Spark temps and the l2 budget."


def test_parse_title_reply_survives_junk():
    assert ct._parse_title_reply("I am a chatty model and will not comply") == (None, None)
    assert ct._parse_title_reply("") == (None, None)


def test_parse_title_reply_caps_lengths():
    name, summary = ct._parse_title_reply(
        "NAME: %s\nSUMMARY: %s" % ("x" * 500, "y" * 500))
    assert len(name) == ct._MAX_NAME
    assert len(summary) == ct._MAX_SUMMARY


def test_resolve_step_prefers_the_configured_model():
    cfg = _config(model="other-model")
    cfg.profiles["career"] = {"chain": [
        {"provider": "prov2", "model": "other-model", "base_url": "https://q/v1"}]}
    step = ct._resolve_step(cfg)
    assert step["model"] == "other-model"
    assert step["provider"] == "prov2"


def test_resolve_step_without_a_match_is_none():
    cfg = _config(model="not-chained-anywhere")
    assert ct._resolve_step(cfg) is None, \
        "an unresolvable model must stop the titler, not send it somewhere random"


def test_resolve_step_default_is_the_default_profiles_chain_head():
    step = ct._resolve_step(_config())
    assert step["model"] == "head-model"


def _title_one_with_reply(cid, reply, status=200, cfg=None):
    with patch("src.api.config.get_config", return_value=cfg or _config()), \
         patch("src.api.request_pipeline.forward_request",
               return_value=({"choices": [{"message": {"content": reply}}]}, status)):
        ct._title_one(cid)


def test_title_one_writes_name_and_summary(conv):
    _title_one_with_reply(
        conv, "NAME: Spark thermal audit\nSUMMARY: Audited the DGX Spark thermals.")
    info = conv_store.conversation_audit(conv)
    assert info["name"] == "Spark thermal audit"
    assert info["summary"] == "Audited the DGX Spark thermals."


def test_title_one_leaves_conversation_untitled_on_non_200(conv):
    _title_one_with_reply(conv, "NAME: never", status=502)
    assert conv_store.conversation_audit(conv)["name"] is None


def test_title_one_writes_nothing_for_a_junk_reply(conv):
    _title_one_with_reply(conv, "no structured content here")
    info = conv_store.conversation_audit(conv)
    assert info["name"] is None
    assert info["summary"] is None


def test_title_one_honours_the_disabled_flag(conv):
    _title_one_with_reply(conv, "NAME: never", cfg=_config(enabled=False))
    assert conv_store.conversation_audit(conv)["name"] is None


def test_title_one_swallows_an_upstream_exception(conv):
    with patch("src.api.config.get_config", return_value=_config()), \
         patch("src.api.request_pipeline.forward_request",
               side_effect=RuntimeError("connection refused")):
        ct._title_one(conv)  # must not raise
    assert conv_store.conversation_audit(conv)["name"] is None


# ── 5. the settings surface ──────────────────────────────────────────────────

def _make_handler(path="/", method="GET", body=None, config=None):
    """A handler that skips BaseHTTPRequestHandler.__init__ (see
    test_settings_endpoints for the origin of this pattern)."""
    from src.server.handler import LCPHandler

    class H(LCPHandler):
        def __init__(self):
            self.path = path
            self.command = method
            self.headers = {}
            self.request_version = "HTTP/1.1"
            self.requestline = "%s %s HTTP/1.1" % (method, path)
            self.raw_requestline = b""
            self.client_address = ("127.0.0.1", 0)
            self.send_response = MagicMock()
            self.send_header = MagicMock()
            self.end_headers = MagicMock()
            self.wfile = MagicMock()
            self.rfile = MagicMock()
            self._write_chunk = MagicMock()
            self.engine = None
            self.config = config
            self.log_error = MagicMock()
            if body is not None:
                raw = json.dumps(body).encode()
                self.rfile.read = MagicMock(return_value=raw)
                self.headers["Content-Length"] = str(len(raw))

    return H()


def _status(h):
    return h.send_response.call_args[0][0] if h.send_response.call_args else None


def _sent(h):
    return json.loads(h.wfile.write.call_args[0][0].decode("utf-8"))


class _Cfg:
    """A minimal config double: the properties the settings surface reads and
    writes, without a DB (``save`` is recorded, not executed)."""

    def __init__(self, enabled=True, model=None):
        self.raw = {"conversation_titling": {"enabled": enabled, "model": model,
                                         "interval_hours": 24, "scope": "untitled"}}
        self.server = {"default_profile": "l2"}
        self.profiles = {"l2": {"chain": [
            {"provider": "prov", "model": "m-a", "base_url": "https://p/v1"},
            {"provider": "prov", "model": "m-b", "base_url": "https://p/v1"},
        ]}}
        self.conversation_titling = self.raw["conversation_titling"]
        self.saved = 0

    def save(self):
        self.saved += 1


def test_settings_routes_are_registered():
    from src.server.handler import LCPHandler
    rt = LCPHandler._route_table()
    names = [r.name for r in rt.rules]
    assert "page.settings" in names
    assert "api.settings.conversations" in names


def test_settings_page_renders_toggle_picker_and_hint():
    from src.ui.pages import render_settings_page
    html = page_js(render_settings_page(_Cfg()))
    assert "/api/settings/conversations" in html, "the save button has no endpoint"
    assert 'id="titlingEnabled"' in html
    assert 'id="titlingModel"' in html
    assert "Default profile chain head" in html
    assert "<option value=\"m-b\">" in html, "a chained model is missing from the picker"


def test_settings_page_marks_the_sidebar_entry_active():
    from src.ui.pages import render_settings_page
    html = page_js(render_settings_page(_Cfg()))
    assert 'href="/settings"' in html
    assert 'aria-current="page"' in html


def test_settings_payload_lists_chained_models_only():
    cfg = _Cfg()
    cfg.profiles["l2"]["chain"][0]["model"] = "m-a"
    p = _payload(cfg)
    assert p["titling"] == {"enabled": True, "model": "",
                            "interval_hours": 24, "scope": "untitled",
                            "last_run": ""}
    assert p["models"] == ["m-a", "m-b"]


def _payload(cfg):
    from src.ui.pages import settings_payload
    return settings_payload(cfg)


def test_settings_get_api_returns_the_section():
    h = _make_handler(path="/api/settings/conversations", config=_Cfg())
    h._serve_conversations_settings_api()
    assert _status(h) == 200
    body = _sent(h)
    assert body["titling"]["enabled"] is True
    assert body["models"] == ["m-a", "m-b"]


def test_settings_post_persists_and_audits():
    cfg = _Cfg()
    h = _make_handler(path="/api/settings/conversations", method="POST",
                      body={"enabled": False, "model": "m-b"}, config=cfg)
    h._serve_conversations_settings_update_api()
    assert _status(h) == 200
    assert _sent(h)["ok"] is True
    assert cfg.raw["conversation_titling"] == {"enabled": False, "model": "m-b",
                                               "interval_hours": 24,
                                               "scope": "untitled"}
    assert cfg.saved == 1


def test_settings_post_empty_model_means_chain_head():
    """``""``/null must be STORED as unset — the runtime meaning is "default
    profile's chain head", and storing "" would make _resolve_step search for
    a model literally named ""."""
    cfg = _Cfg()
    h = _make_handler(path="/api/settings/conversations", method="POST",
                      body={"enabled": True, "model": ""}, config=cfg)
    h._serve_conversations_settings_update_api()
    assert cfg.raw["conversation_titling"]["model"] is None


def test_settings_post_rejects_non_boolean_enabled():
    h = _make_handler(path="/api/settings/conversations", method="POST",
                      body={"enabled": "yes"}, config=_Cfg())
    h._serve_conversations_settings_update_api()
    assert _status(h) == 400


def test_settings_post_rejects_an_unchained_model():
    """The picker cannot offer it; a hand-built request must not store it —
    an unresolvable model means the titler silently titles nothing."""
    h = _make_handler(path="/api/settings/conversations", method="POST",
                      body={"enabled": True, "model": "not-in-any-chain"},
                      config=_Cfg())
    h._serve_conversations_settings_update_api()
    assert _status(h) == 400


def test_settings_post_rejects_invalid_json():
    h = _make_handler(path="/api/settings/conversations", method="POST",
                      config=_Cfg())
    h.rfile.read = MagicMock(return_value=b"{not json")
    h.headers["Content-Length"] = "9"
    h._serve_conversations_settings_update_api()
    assert _status(h) == 400


def test_conversations_page_hints_at_the_titler(store):
    """The "Untitled" rows now have a cause and a fix; both must be visible
    from the page that shows the rows."""
    from src.ui.pages import render_conversations_page
    html = page_js(render_conversations_page(_Cfg(), None, {}))
    assert 'href="/settings"' in html
    assert "Untitled" in html


def test_conversations_page_marks_untitled_rows(store):
    conv_store.capture_request(
        "sess-hint", {"messages": [{"role": "user", "content": "check"}]},
        reply="ok", profile="l2", model="m1",
        ts="2026-11-07T11:00:00+00:00")
    conv_store.upsert_conversation("sess-hint", profile="l2", model="m1",
                                   source="live")
    conv_store.recount_conversation("sess-hint")
    from src.ui.pages import render_conversations_page
    html = page_js(render_conversations_page(_Cfg(), None, {}))
    assert 'class="muted conv-untitled"' in html


def test_conversations_page_still_shows_real_names(store):
    """The class is additive; a titled row must not regress to the muted
    untitled treatment."""
    conv_store.capture_request(
        "sess-named", {"messages": [{"role": "user", "content": "check"}]},
        reply="ok", profile="l2", model="m1",
        ts="2026-11-07T11:00:00+00:00")
    conv_store.upsert_conversation("sess-named", name="Spark thermals",
                                   profile="l2", model="m1", source="live")
    conv_store.recount_conversation("sess-named")
    from src.ui.pages import render_conversations_page
    html = page_js(render_conversations_page(_Cfg(), None, {}))
    assert "Spark thermals" in html


# ── 6. the persistent third column (panel, not a modal) ──────────────────────

def test_conversations_page_has_a_persistent_panel(store):
    """The lane is an <aside> in the markup — always rendered with the table,
    not opened on demand."""
    from src.ui.pages import render_conversations_page
    html = page_js(render_conversations_page(_Cfg(), None, {}))
    assert '<aside class="conv-panel" id="convPanel"' in html
    assert 'aria-label="Conversation detail"' in html


def test_conversations_page_has_no_transcript_modal(store):
    """The modal era is over: a dialog that reflows nothing and persists is the
    shape the operator approved for drill-downs (CUR-330 detail-panel rules)."""
    from src.ui.pages import render_conversations_page
    html = page_js(render_conversations_page(_Cfg(), None, {}))
    assert 'id="convModal"' not in html, "the transcript modal came back"


def test_conversation_rows_are_the_click_target(store):
    """The whole row opens the panel — keyboard reachable (role=button +
    tabindex) and named for screen readers — replacing the per-row View
    button that duplicated the affordance."""
    conv_store.capture_request(
        "sess-row", {"messages": [{"role": "user", "content": "check"}]},
        reply="ok", profile="l2", model="m1",
        ts="2026-11-07T11:00:00+00:00")
    conv_store.upsert_conversation("sess-row", name="Row target",
                                   profile="l2", model="m1", source="live")
    conv_store.recount_conversation("sess-row")
    from src.ui.pages import render_conversations_page
    import re
    html = page_js(render_conversations_page(_Cfg(), None, {}))
    m = re.search(r'<tr class="conv-row[^"]*"[^>]*data-cid="sess-row".*?>', html, re.S)
    row = m.group(0)
    assert 'role="button"' in row
    assert 'tabindex="0"' in row
    assert 'data-name="Row target"' in row
    assert "conv-toggle" not in html, "the per-row View button is still rendered"


def test_conversations_page_loads_the_newest_conversation_by_default(store):
    """The panel is never an empty slab on arrival: the newest conversation in
    the current filter loads on first paint (the IIFE clicks the first row)."""
    conv_store.capture_request(
        "sess-first", {"messages": [{"role": "user", "content": "check"}]},
        reply="ok", profile="l2", model="m1",
        ts="2026-11-07T11:00:00+00:00")
    conv_store.upsert_conversation("sess-first", name="Newest one",
                                   profile="l2", model="m1", source="live")
    conv_store.recount_conversation("sess-first")
    from src.ui.pages import render_conversations_page
    html = page_js(render_conversations_page(_Cfg(), None, {}))
    assert "first.click()" in html, "the panel does not auto-load the newest row"
    assert "CONV_EMPTY_HINT" in html, "the reset action has no empty-state hint"
    assert "keydown" in html, "rows are not keyboard operable"


def test_conversations_css_reserves_the_panel_lane():
    """The lane is a FIXED full-height panel: on desktop the body margin
    reserves its width (the panel is out of flow, like the overview's
    detail-panel), below 1100px it is a slide-over sheet with a backdrop."""
    path = "src/ui/templates/jinja/static/dashboard.css"
    css = open(path, encoding="utf-8").read()
    assert ".conv-panel {\n  position: fixed; top: 0; right: 0; bottom: 0;" in css, \
        "the panel is not a full-height fixed lane"
    assert "width: var(--conv-width, var(--detail-width))" in css
    assert "body:has(.conv-panel) .main-content" in css, "the lane is not reserved"
    assert "min-width: 1100px" in css, "the reservation has no desktop breakpoint"
    # The token is defined once (by the conversations block on this tree), and
    # the dragged width overrides it without redefining it.
    assert css.count("--detail-width: ") == 1, "--detail-width is defined more than once"
    assert "--conv-width" in css
    # The rejected sticky-in-grid shape must not come back.
    assert ".conv-panel { position: sticky" not in css
    # The rejected modal-era mechanics must not come back.
    assert ".detail-open" not in css


def _conv_template_src() -> str:
    """The conversations markup PLUS the scripts it loads.

    CUR-381 moved the panel's behaviour into /static/js/traffic-conversations.js
    so it can be cached; a source assertion that only read the markup would pass
    vacuously for every function it looks for.
    """
    return (
        section_js("conversations") + section_js("conversations_script")
        + "\n"
        + open("src/ui/templates/jinja/sections/sec_conversations_script.html", encoding="utf-8").read()
    )


def test_conversations_panel_has_a_drag_handle():
    """File-explorer-style splitter: the resizer exists, is keyboard/pointer
    driven, clamps its width, persists it, and double-click resets."""
    html = _conv_template_src()
    assert 'id="convResizer"' in html, "no drag handle in the template"
    assert "pointerdown" in html and "pointermove" in html and "pointerup" in html
    assert "CONV_MIN_W" in html and "CONV_MAX_W" in html, "the drag is unclamped"
    assert "conv-panel-width" in html, "the dragged width does not persist"
    assert "dblclick" in html, "double-click does not reset the width"
    css = open("src/ui/templates/jinja/static/dashboard.css", encoding="utf-8").read()
    assert ".conv-resizer" in css and "col-resize" in css


def test_conversations_panel_works_on_mobile():
    """Below 1100px the panel is a slide-over sheet: a backdrop exists, row
    tap opens the sheet, backdrop/Escape dismiss it, and the sheet does NOT
    auto-open on page load (covering the table would be a modal)."""
    html = _conv_template_src()
    assert 'id="convBackdrop"' in html, "no backdrop element"
    assert "CONV_DESKTOP" in html and "matchMedia" in html, "no viewport split"
    assert "convPanelHide" in html, "the sheet cannot be dismissed"
    assert "Escape" in html, "the sheet is not Escape-dismissable on mobile"
    assert "if (!CONV_DESKTOP.matches) { convPanelSetEmpty(); return; }" in html, \
        "the sheet auto-opens on mobile page load"
    assert "convPanelShow();" in html, "a row tap does not open the sheet"
    assert "convSyncOpenToViewport" in html, "viewport flips (rotate/resize) do not resync the sheet"
    assert "addEventListener('change', convSyncOpenToViewport)" in html
    # A mobile arrival must start closed even if some path left .open set
    # (back/forward-cache restore, viewport flip without a change event):
    # the guard runs before the desktop auto-load IIFE.
    assert "if (!CONV_DESKTOP.matches) convPanelHide();" in html


def test_overview_cost_breakdown_autoloads_desktop_only():
    """The overview's detail panel opens the Cost breakdown on init on DESKTOP
    only; a mobile arrival (reload, navbar click, bfcache restore) lands on
    the dashboard itself, and the sheet only opens on a card/trend tap."""
    # The behaviour is a static asset since CUR-381; read what the page loads.
    html = section_js("dashboard_script")
    assert "DP_DESKTOP = window.matchMedia('(min-width: 1100px)')" in html
    assert "if (DP_DESKTOP.matches) {\n  openDetail('cost');" in html, \
        "the overview auto-opens the cost breakdown regardless of viewport"
    assert "} else {\n  closeDetail();" in html, "mobile init does not force the sheet closed"
    assert "DP_DESKTOP.addEventListener('change'" in html, \
        "viewport flips do not resync the overview sheet"

# ── 7. the chat-style transcript (bubbles, diffs, tool chips, bottom-start) ──

def test_conversations_transcript_is_chat_bubbles():
    """User messages render on the right (the operator's side), assistant on
    the left, and the transcript column flexes so the bubbles honour their
    side instead of a flat list."""
    html = _conv_template_src()
    assert "conv-msg-right" in html, "no right-side (user) chat class"
    assert "conv-msg-left" in html, "no left-side (assistant) chat class"
    css = open("src/ui/templates/jinja/static/dashboard.css", encoding="utf-8").read()
    assert "flex-direction: column" in css and ".conv-msg-right" in css


def test_assistant_patch_uses_a_real_diff_view():
    """A patch-shaped assistant message (---/+++ or @@) renders as a stacked
    unified-diff view — removed lines red, added lines green, hunks emphasised —
    not as a raw wall of +/- prefixes."""
    html = _conv_template_src()
    assert "looksLikeDiff" in html, "no diff detector"
    assert "renderDiff" in html, "no diff renderer"
    assert "conv-diff" in html and "conv-diff-add" in html and "conv-diff-del" in html
    css = open("src/ui/templates/jinja/static/dashboard.css", encoding="utf-8").read()
    assert ".conv-diff" in css and ".conv-diff-add" in css and ".conv-diff-del" in css


def test_tool_calls_render_as_compact_chips():
    """Tool calls are a dotted chip per call (name + expandable args) instead of
    a sea of text; the chip is a `details` that opens on demand."""
    html = _conv_template_src()
    assert "conv-call-chip" in html and "conv-call-sum" in html
    assert "conv-call-detail" in html, "the chip has no expandable body"
    css = open("src/ui/templates/jinja/static/dashboard.css", encoding="utf-8").read()
    assert ".conv-call-chip" in css


def test_transcript_starts_at_the_bottom():
    """The transcript loads the TAIL (newest) and anchors at the bottom — like a
    chat — and grows upward with 'Show older', not the old top-first pager.

    The anchor must be set on the element that actually SCROLLS. The previous
    assertion looked for ``scroll.scrollTop = scroll.scrollHeight``, which passed
    against a line that was a no-op: ``.conv-scroll`` has no overflow of its own,
    so the panel really opened at its oldest message. Checking for the string
    encoded the bug; this checks the container it addresses.
    """
    html = _conv_template_src()
    assert "rows.slice(-CONV.shown)" in html, "the transcript does not load the tail"
    assert "scrollerOf()" in html, "the transcript does not resolve the scrolling container"
    assert ".conv-panel-body" in html, "the anchor must target the panel body, not .conv-scroll"
    assert "s.scrollTop = s.scrollHeight" in html, "the transcript is not bottom-anchored"
    # The bug this replaced: setting scrollTop on the non-scrolling div.
    assert "scroll.scrollTop = scroll.scrollHeight" not in html, \
        "bottom anchor set on .conv-scroll again — that element does not scroll"
    assert "older" in html, "the growth direction is not reversed"


def test_conversation_detail_drops_the_usage_widget():
    """The Tokens/Cost usage figures were removed from the conversation detail
    (redundant with the third column): the audit frames the transcript with
    First/Last seen only. They stay in the HISTORY table."""
    html = _conv_template_src()
    assert "First seen" in html and "Last seen" in html
    assert "['Tokens', ipFmt(a.tokens)]" not in html, "the usage widget came back"
    assert "['Cost', ipFmt(a.cost)]" not in html, "the usage/cost cell came back"


def test_unnamed_tool_resolves_the_name_from_the_calling_turn(store):
    """A generic OpenAI tool result that carries only a tool_call_id is stored
    with the name of the call that produced it (from the assistant's tool_calls),
    so transcripts stop showing '(unnamed)' for tools that have a name.

    Goes through ``capture_request`` — the function the request handler calls.
    The earlier version of this test handed ``_prepare`` raw client dicts, a
    shape the live path never passes, and stayed green while every real capture
    stored a NULL name.
    """
    conv_store.capture_request("sess-tool-name", {"messages": [
        {"role": "user", "content": "list the spark cards"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "call_1", "type": "function",
                         "function": {"name": "list_spark_cards", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "out"},
    ]})
    con = sqlite3.connect(f"file:{store}?mode=ro", uri=True)
    name = con.execute("SELECT tool_name FROM conv_messages WHERE conversation_id=? "
                       "AND role='tool'", ("sess-tool-name",)).fetchone()[0]
    con.close()
    assert name == "list_spark_cards", "the tool result is still stored unnamed"


def test_tool_result_without_a_caller_stays_unnamed():
    msgs = [{"role": "tool", "tool_call_id": "x", "content": "y"}]
    prepped = [conv_store._prepare(m, conv_store._tool_name_lookup(msgs)) for m in msgs]
    assert prepped[0]["tool_name"] is None


# ── 8. scheduled + manual titling (interval, scope, run-now) ────────────────

def test_interval_hours_defaults_to_24():
    cfg = _Cfg()
    assert ct.interval_hours(cfg) == 24


def test_real_config_exposes_conversation_titling_section():
    """Regression: Config lacked a `conversation_titling` property, so
    config.conversation_titling raised AttributeError and the titler
    fail-opened into doing nothing (run-now counted attempts, typed none).
    Every sibling section (circuit_breaker, retry, plugins…) is exposed as a
    property; this one had no accessor. A duck-typed _Cfg in the unit tests
    masked the defect."""
    from src.api.config import Config
    import copy
    # A seed that carries all required sections so _hydrate/_validate succeed,
    # plus the conversation_titling block the accessor must surface.
    seed = {
        "server": {"port": 1, "default_profile": ""},
        "profiles": {},
        "providers": {},
        "pricing": [],
        "conversation_titling": {"enabled": True, "model": "m-x",
                                 "interval_hours": 6, "scope": "all"},
    }
    cfg = Config(store=None, seed=copy.deepcopy(seed))
    assert hasattr(cfg, "conversation_titling")
    assert cfg.conversation_titling == seed["conversation_titling"]
    # The titler reads through the same accessor.
    from src.api import conv_titler
    assert conv_titler.interval_hours(cfg) == 6
    assert conv_titler.scope(cfg) == "all"


def test_interval_hours_reads_config_and_clamps():
    cfg = _Cfg()
    cfg.conversation_titling["interval_hours"] = 4
    assert ct.interval_hours(cfg) == 4
    cfg.conversation_titling["interval_hours"] = 0
    assert ct.interval_hours(cfg) == 24  # clamped up
    cfg.conversation_titling["interval_hours"] = "bad"
    assert ct.interval_hours(cfg) == 24  # parse failure → default


def test_scope_defaults_to_untitled():
    assert ct.scope(_Cfg()) == "untitled"


def test_scope_reads_config_and_falls_back():
    cfg = _Cfg()
    cfg.conversation_titling["scope"] = "all"
    assert ct.scope(cfg) == "all"
    cfg.conversation_titling["scope"] = "bogus"
    assert ct.scope(cfg) == "untitled"


def test_candidate_ids_untitled_filters_named(store):
    conv_store.capture_request(
        "sess-named2", {"messages": [{"role": "user", "content": "check"}]},
        reply="ok", profile="l2", model="m1",
        ts="2026-11-07T11:00:00+00:00")
    conv_store.upsert_conversation("sess-named2", name="Named one",
                                   summary="has both", profile="l2", model="m1")
    conv_store.recount_conversation("sess-named2")
    conv_store.capture_request(
        "sess-anon", {"messages": [{"role": "user", "content": "check"}]},
        reply="ok", profile="l2", model="m1",
        ts="2026-11-07T11:05:00+00:00")
    conv_store.upsert_conversation("sess-anon", profile="l2", model="m1")
    conv_store.recount_conversation("sess-anon")
    ids = ct._candidate_ids("untitled")
    assert "sess-named2" not in ids, "a fully named conversation was offered again"
    assert "sess-anon" in ids, "an untitled conversation is not offered"


def test_candidate_ids_all_includes_every_conversation(store):
    conv_store.capture_request(
        "sess-named3", {"messages": [{"role": "user", "content": "check"}]},
        reply="ok", profile="l2", model="m1",
        ts="2026-11-07T11:00:00+00:00")
    conv_store.upsert_conversation("sess-named3", name="x", summary="y",
                                   profile="l2", model="m1")
    conv_store.recount_conversation("sess-named3")
    ids = ct._candidate_ids("all")
    assert "sess-named3" in ids, "scope=all must offer already-named conversations"


def test_run_titling_pass_titles_candidates(store, monkeypatch):
    conv_store.capture_request(
        "sess-pass", {"messages": [{"role": "user", "content": "check"}]},
        reply="ok", profile="l2", model="m1",
        ts="2026-11-07T11:00:00+00:00")
    conv_store.upsert_conversation("sess-pass", profile="l2", model="m1")
    conv_store.recount_conversation("sess-pass")
    called = {}
    with patch.object(ct, "_title_one", side_effect=lambda cid, force=False: called.update({cid: force})):
        stats = ct.run_titling_pass(scope_value="untitled")
    assert stats["scope"] == "untitled"
    assert stats["at"]
    assert "sess-pass" in called
    assert called["sess-pass"] is False


def test_run_titling_pass_all_forces():
    with patch.object(ct, "_candidate_ids", return_value=["c1"]), \
         patch.object(ct, "_title_one") as title:
        ct.run_titling_pass(scope_value="all")
    title.assert_called_once_with("c1", force=True)


def test_run_titling_pass_never_raises(store, monkeypatch):
    with patch.object(ct, "_candidate_ids", side_effect=RuntimeError("boom")):
        stats = ct.run_titling_pass()
    assert "error" in stats
    assert stats["titled"] == 0


def test_scheduler_route_is_registered():
    from src.server.handler import LCPHandler
    rt = LCPHandler._route_table()
    names = [r.name for r in rt.rules]
    assert "api.settings.conversations.title" in names


def test_settings_post_persists_interval_and_scope():
    cfg = _Cfg()
    h = _make_handler(path="/api/settings/conversations", method="POST",
                      body={"enabled": True, "model": "m-b",
                            "interval_hours": 6, "scope": "all"}, config=cfg)
    h._serve_conversations_settings_update_api()
    assert _status(h) == 200
    assert _sent(h)["interval_hours"] == 6
    assert _sent(h)["scope"] == "all"
    assert cfg.raw["conversation_titling"]["interval_hours"] == 6
    assert cfg.raw["conversation_titling"]["scope"] == "all"


def test_settings_post_rejects_out_of_range_interval():
    h = _make_handler(path="/api/settings/conversations", method="POST",
                      body={"enabled": True, "interval_hours": 0}, config=_Cfg())
    h._serve_conversations_settings_update_api()
    assert _status(h) == 400


def test_settings_post_rejects_bad_scope():
    h = _make_handler(path="/api/settings/conversations", method="POST",
                      body={"enabled": True, "scope": "nope"}, config=_Cfg())
    h._serve_conversations_settings_update_api()
    assert _status(h) == 400


def test_settings_title_api_runs_a_pass():
    h = _make_handler(path="/api/settings/conversations/title", method="POST",
                      body={"scope": "untitled"}, config=_Cfg())
    with patch("src.api.conv_titler.run_titling_pass",
               return_value={"titled": 2, "scanned": 2, "scope": "untitled", "at": "t"}):
        h._serve_conversations_title_api()
    assert _status(h) == 200
    body = _sent(h)
    assert body["ok"] is True and body["titled"] == 2


def test_settings_page_has_interval_scope_and_run_now():
    from src.ui.pages import render_settings_page
    html = page_js(render_settings_page(_Cfg()))
    assert 'id="titlingInterval"' in html, "no interval field"
    assert 'name="titlingScope"' in html, "no scope radio group"
    assert 'id="titlingRun"' in html, "no run-now button"
    assert "api/settings/conversations/title" in html, "run-now has no endpoint call"
    assert 'id="titlingLastRun"' in html, "no last-run status"
