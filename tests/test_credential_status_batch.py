"""The usage page's credential badges come from ONE request, not five.

Before CUR-381 the page asked `/api/cost-plugins/cookie/<prov>` once per
credential card plus `/api/cost-plugins/workspace-id/opencode`, i.e. five round
trips to learn three booleans per provider, each rebuilding the same local
credential-store handle. This pins the batched endpoint and its shape.
"""
import re
from pathlib import Path

from page_js import page_js

ROOT = Path(__file__).resolve().parent.parent
USAGE_JS = ROOT / "src/ui/templates/jinja/static/js/usage.js"


def _handlers():
    from src.server.handler import LCPHandler
    return LCPHandler


def test_route_is_registered():
    import inspect
    from src.server import handler as handler_mod
    src = inspect.getsource(handler_mod)
    assert '"/api/cost-plugins/credential-status"' in src
    assert "_serve_credential_status" in src


def test_endpoint_answers_every_provider(monkeypatch):
    """Shape: {"credentials": {prov: {has_cookie, has_workspace_id}}}."""
    from src.server.api.spend import PluginEndpoints

    sent = {}

    class Fake(PluginEndpoints):
        def __init__(self):
            self.config = type("C", (), {"providers": {
                "opencode": {}, "commandcode": {}, "gemini-sub": {}}})()
            self.engine = None

        def _send_json(self, data, status=200):
            sent["data"] = data
            sent["status"] = status

    class Store:
        def has_cookie(self, p):
            return p == "opencode"

        def has_workspace_id(self, p):
            return p == "commandcode"

    monkeypatch.setattr("src.server.api.spend._ep._credential_store_for",
                        lambda h: Store())
    Fake()._serve_credential_status()

    assert sent["status"] == 200
    creds = sent["data"]["credentials"]
    assert set(creds) == {"opencode", "commandcode", "gemini-sub"}
    for row in creds.values():
        assert set(row) == {"has_cookie", "has_workspace_id"}
        assert isinstance(row["has_cookie"], bool)
    assert creds["opencode"]["has_cookie"] is True
    assert creds["commandcode"]["has_workspace_id"] is True
    assert creds["gemini-sub"]["has_cookie"] is False


def test_client_makes_exactly_one_status_request():
    src = USAGE_JS.read_text(encoding="utf-8")
    # The badge loader is the batched call...
    assert "'/api/cost-plugins/credential-status'" in src
    # ...and no status loader probes a single provider over HTTP any more.
    # (The cookie/workspace-id URLs that remain are POST writes and the
    # post-save refresh, which must hit the write path, not the read one.)
    read_probes = re.findall(r"fetch\('/api/cost-plugins/(?:cookie|workspace-id)/'[^)]*\n?\s*\)\.then\(function\(r\)\{return r\.json\(\)\}\)", src)
    assert read_probes == [], f"per-provider status probes remain: {read_probes}"


def test_badge_renderers_read_the_local_snapshot():
    src = USAGE_JS.read_text(encoding="utf-8")
    for fn in ("loadOcCredStatus", "loadCcCredStatus"):
        body = src.split("function " + fn, 1)[1].split("\n}", 1)[0]
        assert "_credStatus[key]" in body, f"{fn} must read the page-wide snapshot"
        assert "fetch(" not in body, f"{fn} must not issue its own request"


def test_render_awaits_the_snapshot_before_painting_badges():
    """A badge painted from an empty snapshot would say 'not set' to everyone."""
    src = USAGE_JS.read_text(encoding="utf-8")
    build = src.split("function buildPage", 1)[1].split("window.switchTab", 1)[0]
    assert "loadCredentialStatus()" in build, (
        "buildPage must include the credential snapshot in its initial fan-out")
