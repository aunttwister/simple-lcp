"""The sign-in that starts at enable time (CUR-368, operator request 2026-12-01).

Two live facts this pins:

1. The ONLY headless login the binary offers is ``agy acp --login`` — it prints a
   Google authorize URL, then reads the code (or the whole redirect URL) on
   stdin. ``authenticate`` over ACP answers "No browser is available here".
   So the card drives exactly that process, and success is PROVEN by running
   ``agy models`` (exit 0 = the token works), never by the CLI's own word.

2. The operator asked to SEE install/uninstall happen. agy_cli therefore logs
   structlog events (``agy_install_done`` with version + seconds), the toggle
   audits ``agy.install`` / ``agy.uninstall``, and the GET returns those audit
   rows so the card can show them.
"""
from __future__ import annotations

import json
import os
import stat
import textwrap

import pytest
from unittest.mock import MagicMock

from src.api import agy_login
from src.api.tools import agy_cli


# ── fixtures: a fake agy that speaks the real login protocol ────────────────

LOGIN_SCRIPT = textwrap.dedent("""
    #!/bin/sh
    # Speaks the three verbs the real binary is probed with:
    #   --version   -> the status check (must exit 0 with a string)
    #   models      -> the signed-in proof (exit 0 only when a token exists)
    #   acp --login -> the login protocol: URL on stdout, code on stdin
    if [ "$1" = "--version" ]; then echo "9.9-fake"; exit 0; fi
    if [ "$1" = "models" ]; then
      if [ -f "$HOME/token.file" ]; then exit 0; fi
      echo "Error: Please sign in to view available models."
      exit 1
    fi
    echo "Open this link in a browser to log in with Google:"
    echo "  https://accounts.google.com/o/oauth2/auth?client_id=x&state=y"
    echo "Then paste the authorization code, or the full URL of the page you land on:"
    read -r code
    if [ -z "$code" ]; then echo "login cancelled"; exit 1; fi
    touch "$HOME/token.file"
    echo "Logged in."
""")


@pytest.fixture
def fake_tools(tmp_path):
    """A tools module stand-in pointing at a scripted fake agy."""
    bin_dir = tmp_path / "tools" / "bin"
    bin_dir.mkdir(parents=True)
    home = tmp_path / "tools" / "home"
    home.mkdir(parents=True)
    binary = bin_dir / "agy"
    binary.write_text(LOGIN_SCRIPT.lstrip("\n"))  # shebang must be line 1
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)

    class FakeTools:
        def status(self):
            s = agy_cli.status(bin_dir)
            return s

        def child_env(self):
            env = agy_cli.child_env(bin_dir)
            return env

        def signed_in(self, timeout_s: int = 30, force: bool = False) -> bool:
            return agy_cli.signed_in(bin_dir, timeout_s=timeout_s, force=force)

    agy_cli._SIGNED_IN_CACHE.update(checked_at=0.0, value=False)
    return FakeTools(), bin_dir, home


@pytest.fixture(autouse=True)
def clean_manager():
    agy_login.manager.reset()
    agy_login.manager._state = agy_login.LoginState()
    yield
    agy_login.manager.reset()


# ── 1. the session hands back a URL and proves the code ─────────────────────

def test_start_returns_the_google_authorize_url(fake_tools):
    tools, _, _ = fake_tools
    out = agy_login.LoginManager(tools).start()
    assert out["state"] == "pending"
    assert out["url"].startswith("https://accounts.google.com/o/oauth2/auth?")


def test_start_is_idempotent_while_pending(fake_tools):
    tools, _, _ = fake_tools
    m = agy_login.LoginManager(tools)
    first = m.start()
    again = m.start()
    assert again["url"] == first["url"]
    assert again["started_at"] == first["started_at"]


def test_submit_with_a_code_proves_the_token_and_finishes(fake_tools):
    tools, _, _ = fake_tools
    m = agy_login.LoginManager(tools)
    m.start()
    out = m.submit("4/0AxxxMyTestCode")
    assert out["state"] == "done", out
    assert agy_cli._SIGNED_IN_CACHE["value"] is True


def test_submit_accepts_the_full_redirect_url_too(fake_tools):
    tools, _, _ = fake_tools
    m = agy_login.LoginManager(tools)
    m.start()
    out = m.submit("https://antigravity.google/oauth-callback?code=4%2F0Axxx&scope=email")
    assert out["state"] == "done", out


def test_submit_without_a_session_is_an_error(fake_tools):
    tools, _, _ = fake_tools
    m = agy_login.LoginManager(tools)
    with pytest.raises(agy_login.AgyLoginError):
        m.submit("4/0Axxx")


def test_submit_when_the_cli_rejects_the_code_reports_failure_not_done(fake_tools, tmp_path):
    tools, bin_dir, _ = fake_tools
    # a fake that offers the URL (so the session starts) but rejects every code
    binary = bin_dir / "agy"
    binary.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = \"--version\" ]; then echo 9.9; exit 0; fi\n"
        "if [ \"$1\" = \"models\" ]; then exit 1; fi\n"
        "echo \"Open this link in a browser to log in with Google:\"\n"
        "echo \"  https://accounts.google.com/o/oauth2/auth?client_id=x&state=y\"\n"
        "read -r code\n"
        "echo 'invalid code'\n"
        "exit 1\n")
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    m = agy_login.LoginManager(tools)
    m.start()
    out = m.submit("bad")
    assert out["state"] == "failed"
    assert "did not verify" in out["detail"]


# ── 2. the real env: file-token storage is forced on the shared env ─────────

def test_child_env_forces_file_token_storage(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    env = agy_cli.child_env(bin_dir)
    assert env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"
    assert env["HOME"] == str(agy_cli.home_dir(bin_dir))


# ── 3. the routes, driven as handler objects (the HTTP-000 lesson) ──────────

class _Body:
    def __init__(self, payload=None, fail=False):
        self.payload = payload or {}
        self.fail = fail

    def _read_body(self):
        if self.fail:
            raise ValueError("bad json")
        return self.payload


def _handler(monkeypatch, payload=None, fail=False):
    h = _Body(payload, fail)
    h.config = MagicMock()
    h._audit = lambda *a, **k: None
    sent = {}

    def _send_json(obj, code=200):
        sent["obj"] = obj
        sent["code"] = code

    h._send_json = _send_json
    return h, sent


def test_login_status_route_answers_without_a_session(monkeypatch):
    from src.server.api.settings import SettingsEndpoints
    h, sent = _handler(monkeypatch)
    SettingsEndpoints._serve_plugin_login_api(h)
    assert sent["code"] == 200
    assert sent["obj"]["state"] == "idle"


def test_login_submit_route_validates_the_body(monkeypatch):
    from src.server.api.settings import SettingsEndpoints
    h, sent = _handler(monkeypatch, payload={"nope": 1})
    SettingsEndpoints._serve_plugin_login_update_api(h)
    assert sent["code"] == 400


def test_toggle_enable_response_carries_the_login_session(monkeypatch, fake_tools):
    """The whole point: enabling gemini hands back the sign-in, not a docker command."""
    from src.server.api import settings as settings_mod
    from src.server.api.settings import SettingsEndpoints

    tools, _, _ = fake_tools
    # settings.py imports `from ...api import agy_login` inside the handler, so
    # patching the module attribute is exactly how the running code sees it.
    monkeypatch.setattr(agy_login, "manager", agy_login.LoginManager(tools))

    h, sent = _handler(monkeypatch, payload={"name": "gemini", "enabled": True})
    # stub the store + registry so the handler can run without a live process
    class _Store:
        def get(self, key, default=None):
            return json.dumps(["anthropic", "commandcode", "deepseek", "gemini",
                               "llamacpp", "local", "opencode"])
        def set(self, key, value):
            pass
    import src.api.cost_cache as cc
    monkeypatch.setattr(settings_mod, "_ep", MagicMock())
    settings_mod._ep.resolve_service.side_effect = lambda name, fallback=None: _Store() \
        if name == "settings" else None

    # and stub the real installer so no 280 MB download happens in a test
    import src.api.tools.agy_cli as real_cli
    monkeypatch.setattr(real_cli, "install",
                        lambda *a, **k: real_cli.ToolStatus(
                            name="agy", installed=True, path="/x/agy", version="9.9"))

    SettingsEndpoints._serve_plugin_toggle_update_api(h)
    assert sent["code"] == 200, sent.get("obj")
    assert sent["obj"]["ok"] is True
    assert sent["obj"]["login"]["state"] == "pending"
    assert sent["obj"]["login"]["url"].startswith("https://accounts.google.com/")
    assert any(e["event"] == "agy_install_done" for e in sent["obj"]["events"])


def test_toggle_disable_kills_the_login_and_uninstalls(monkeypatch, fake_tools):
    from src.server.api import settings as settings_mod
    from src.server.api.settings import SettingsEndpoints

    tools, bin_dir, home = fake_tools
    mgr = agy_login.LoginManager(tools)
    monkeypatch.setattr(agy_login, "manager", mgr)

    h, sent = _handler(monkeypatch, payload={"name": "gemini", "enabled": False})

    class _Store:
        def get(self, key, default=None):
            return json.dumps(["anthropic", "commandcode", "deepseek", "gemini",
                               "llamacpp", "local", "opencode"])
        def set(self, key, value):
            pass
    monkeypatch.setattr(settings_mod, "_ep", MagicMock())
    settings_mod._ep.resolve_service.side_effect = lambda name, fallback=None: _Store() \
        if name == "settings" else None

    # start a pending login, then switch the plugin off
    mgr.start()
    assert home.exists()

    import src.api.tools.agy_cli as real_cli
    monkeypatch.setattr(real_cli, "uninstall",
                        lambda *a, **k: {"removed": [str(bin_dir / "agy")], "leftovers": []})

    SettingsEndpoints._serve_plugin_toggle_update_api(h)
    assert sent["code"] == 200
    events = sent["obj"]["events"]
    assert any(e["event"] == "agy_uninstall_done" for e in events)
    # the login session did not outlive the plugin
    assert sent["obj"]["login"]["state"] != "pending"



def test_the_production_singleton_resolves_tools_lazily():
    """The live defect: manager = LoginManager() had _tools=None, so the first
    real toggle died with "'NoneType' object has no attribute 'status'" while
    every test (which injects a fake) passed. The singleton must lazy-resolve."""
    m = agy_login.LoginManager()          # no injection — production shape
    from src.api.tools import agy_cli
    assert m._tools is agy_cli


def test_an_empty_binary_dir_still_yields_a_clear_error(tmp_path):
    """Not-installed must name the remedy, not crash on None."""
    empty = tmp_path / "nope"
    class T:
        def status(self):
            return agy_cli.status(empty)
        def child_env(self):
            return agy_cli.child_env(empty)
        def signed_in(self, timeout_s=30, force=False):
            return False
    m = agy_login.LoginManager(T())
    with pytest.raises(agy_login.AgyLoginError, match="not installed"):
        m.start()
