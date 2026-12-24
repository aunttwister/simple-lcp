"""ChatGPT subscription plugin: toggle, vendor tooling, wire selection.

Pins the operator's requirement (2026-12-20): the ChatGPT subscription is its
own vendor PLUGIN, switched on/off by a toggle in Settings exactly like the
Gemini subscription — enabling it provisions the vendor binary (codex) into
the data volume, disabling it removes the binary and every codex-home, and a
failed provision rolls the toggle back with HTTP 502.

Commercial details (which binary, which flags) were checked against the vendor
CLI on 2026-12-20; nothing here reaches the network — a scripted fake binary
plays the codex CLI's three verbs.
"""

from __future__ import annotations

import json
import stat
import textwrap
from unittest.mock import MagicMock, patch

import pytest

from src.api import codex_login, plugin_toggles
from src.api.cost_plugins.chatgpt_sub import ChatGptSubCostPlugin
from src.api.request_pipeline import _select_wire_format
from src.api.tools import codex_cli, codex_identity


# ── fake codex: speaks --version / login status / login --device-auth ───────

FAKE_CODEX = textwrap.dedent("""\
    #!/bin/sh
    if [ "$1" = "--version" ]; then echo "codex-cli 0.179.0"; exit 0; fi
    if [ "$1" = "exec" ]; then
      cat >/dev/null
      echo '{"type":"thread.started","thread_id":"thr_test"}'
      echo '{"type":"turn.started"}'
      echo '{"type":"item.updated","item":{"id":"i1","type":"agentMessage","text":"Hel"}}'
      echo '{"type":"item.updated","item":{"id":"i1","type":"agentMessage","text":"Hello"}}'
      echo '{"type":"item.completed","item":{"id":"i1","type":"agentMessage","text":"Hello world"}}'
      echo '{"type":"turn.completed","usage":{"input_tokens":10,"cached_input_tokens":2,"output_tokens":5,"reasoning_output_tokens":1}}'
      exit 0
    fi
    if [ "$1" = "app-server" ]; then
      while IFS= read -r line; do
        case "$line" in
          *'initialize'*)
            echo '{"jsonrpc":"2.0","id":1,"result":{"userAgent":"fake"}}'
            ;;
          *'model/list'*)
            echo '{"id":2,"result":{"data":[{"id":"gpt-6.3-astra","displayName":"GPT-6.3-Astra","hidden":false},{"id":"gpt-6.2-sol","displayName":"GPT-6.2-Sol","hidden":false},{"id":"gpt-reserve","displayName":"GPT-Reserve","hidden":true}],"nextCursor":null}}'
            ;;
          *'account/rateLimits/read'*)
            echo '{"id":2,"result":{"ordinaryUsageAllowed":true,"rateLimits":{"limitId":"codex","primary":{"usedPercent":23,"windowDurationMins":300,"resetsAt":1797780000},"secondary":{"usedPercent":7,"windowDurationMins":10080,"resetsAt":1798300000},"credits":{"hasCredits":false,"unlimited":false,"balance":"0"},"planType":"plus"},"rateLimitResetCredits":{"availableCount":1,"credits":[{"title":"Full reset (Weekly + 5 hr)","status":"available","expiresAt":1798262213}]}}}'
            ;;
          *'account/usage/read'*)
            echo '{"id":3,"result":{"summary":{"lifetimeTokens":120880642,"peakDailyTokens":48972770,"longestRunningTurnSec":12657,"currentStreakDays":4,"longestStreakDays":11},"dailyUsageBuckets":[{"startDate":"2026-12-19","tokens":1000},{"startDate":"2026-12-20","tokens":2000}]}}'
            ;;
          *'method":"thread/start'*)
            echo '{"jsonrpc":"2.0","id":2,"result":{"thread":{"id":"thr_app"},"model":"gpt-5.1-codex"}}'
            ;;
          *'The host returned the latest tool result above'*)
            echo '{"jsonrpc":"2.0","id":3,"result":{"turn":{"id":"turn_app"}}}'
            echo '{"method":"item/agentMessage/delta","params":{"threadId":"thr_app","turnId":"turn_app","itemId":"msg_1","delta":"live-verify"}}'
            echo '{"method":"thread/tokenUsage/updated","params":{"threadId":"thr_app","turnId":"turn_app","tokenUsage":{"total":{"inputTokens":12,"cachedInputTokens":0,"outputTokens":3,"reasoningOutputTokens":0}}}}'
            echo '{"method":"turn/completed","params":{"threadId":"thr_app","turn":{"id":"turn_app","status":"completed"}}}'
            ;;
          *'method":"turn/start'*)
            echo '{"jsonrpc":"2.0","id":3,"result":{"turn":{"id":"turn_app"}}}'
            echo '{"jsonrpc":"2.0","id":77,"method":"item/tool/call","params":{"threadId":"thr_app","turnId":"turn_app","callId":"call_app_1","namespace":null,"tool":"terminal","arguments":{"command":"echo hi"}}}'
            ;;
          *'method":"turn/interrupt'*)
            echo '{"jsonrpc":"2.0","id":"lcp-interrupt","result":{}}'
            ;;
          *'"id":77'*)
            echo '{"method":"thread/tokenUsage/updated","params":{"threadId":"thr_app","turnId":"turn_app","tokenUsage":{"total":{"inputTokens":10,"cachedInputTokens":2,"outputTokens":5,"reasoningOutputTokens":1}}}}'
            echo '{"method":"turn/completed","params":{"threadId":"thr_app","turn":{"id":"turn_app","status":"interrupted"}}}'
            ;;
        esac
      done
      exit 0
    fi
    if [ "$1" = "login" ] && [ "$2" = "status" ]; then
      if [ -f "$CODEX_HOME/auth.json" ]; then echo "Logged in"; exit 0; fi
      echo "Not logged in"; exit 1
    fi
    if [ "$1" = "login" ] && [ "$2" = "--device-auth" ]; then
      echo "Open https://auth.openai.com/codex/device in a browser"
      echo "Enter code: ABCD-1234"
      # test knob: stay pending until the suite creates $CODEX_HOME/approved
      while [ ! -f "$CODEX_HOME/approved" ]; do sleep 0.05; done
      echo '{"token":"fake"}' > "$CODEX_HOME/auth.json"
      exit 0
    fi
    echo "unexpected argv: $@" >&2
    exit 2
""")


@pytest.fixture
def tools_tree(tmp_path, monkeypatch):
    """A private tools root; the fake codex sits where install puts it."""
    tools = tmp_path / "tools"
    (tools / "codex" / "bin").mkdir(parents=True)
    (tools / "codex" / "home").mkdir(parents=True)
    binary = tools / "codex" / "bin" / "codex"
    binary.write_text(FAKE_CODEX)
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(codex_cli, "TOOLS_DIR", tools / "bin")
    codex_identity.invalidate()
    codex_login.cancel_all("test setup")
    yield tools
    codex_login.cancel_all("test teardown")


# ── 1. the plugin is a first-class optional vendor ──────────────────────────


def test_chatgpt_is_an_optional_vendor_with_its_own_toggle():
    assert "chatgpt" in plugin_toggles.OPTIONAL_PLUGINS
    assert "chatgpt" in plugin_toggles.DEFAULT_ENABLED
    assert plugin_toggles.TOOL_FOR_PLUGIN["chatgpt"] == "codex"
    assert "chatgpt" in plugin_toggles.DESCRIPTIONS
    # the tool column in the settings card names the binary the toggle installs
    assert "codex" in plugin_toggles.DESCRIPTIONS["chatgpt"].lower()


def test_toggle_round_trips_chatgpt_through_the_settings_store():
    class _Store:
        def __init__(self):
            self.data = {plugin_toggles.TOGGLE_KEY: json.dumps(["local", "anthropic"])}

        def get(self, key, default=None):
            return self.data.get(key, default)

        def set(self, key, value):
            self.data[key] = value

    store = _Store()
    assert "chatgpt" not in plugin_toggles.enabled_plugins(store)
    plugin_toggles.set_enabled("chatgpt", True, store)
    assert "chatgpt" in plugin_toggles.enabled_plugins(store)
    plugin_toggles.set_enabled("chatgpt", False, store)
    assert "chatgpt" not in plugin_toggles.enabled_plugins(store)
    # always-on vendors stay on whatever the list says
    assert plugin_toggles.enabled_plugins(store) >= set(plugin_toggles.ALWAYS_ON)


def test_the_toggle_list_describes_chatgpt_with_its_tool():
    rows = {r["name"]: r for r in plugin_toggles.describe()}
    assert "chatgpt" in rows
    assert rows["chatgpt"].get("tool") == "codex"


def test_component_factory_builds_the_chatgpt_plugin():
    from src.api.cost_plugins.base import CostPluginsComponent

    factories = CostPluginsComponent()._build_factories(engine=object())
    assert "chatgpt" in factories
    plugin = factories["chatgpt"]()
    assert plugin.provider_name == "chatgpt"
    assert plugin.preset["type"] == "chatgpt"
    assert plugin.preset["wire"] == "codex_exec"
    assert plugin.preset["api_base"] == ""
    assert plugin.preset["interactive_only"] is False


def test_switching_the_toggle_off_keeps_the_chatgpt_plugin_out_of_the_registry():
    from src.api.cost_plugins.base import CostPluginsComponent

    comp = CostPluginsComponent()
    assert set(comp._build_factories(engine=object(), enabled={"chatgpt"})) == {"chatgpt"}
    assert "chatgpt" not in comp._build_factories(engine=object(), enabled={"gemini", "local"})


# ── 2. wire selection ───────────────────────────────────────────────────────


def test_codex_aliases_select_the_codex_wire():
    for wire in ("codex", "codex_exec", "codex-exec", "chatgpt", "chatgpt_sub"):
        assert _select_wire_format(
            {"provider": "gpt-sub", "type": "chatgpt", "wire": wire},
            {"model": "gpt-5.1-codex"},
        ) == "codex_exec", wire


def test_a_chatgpt_row_with_no_wire_still_lands_on_codex_exec():
    assert _select_wire_format(
        {"provider": "gpt-sub", "type": "chatgpt"}, {"model": "gpt-5.1-codex"},
    ) == "codex_exec"


# ── 3. vendor tooling: install, status, uninstall ───────────────────────────


def test_status_reads_the_binary_version(tools_tree):
    st = codex_cli.status()
    assert st.installed is True
    assert st.name == "codex"
    assert "0.179.0" in (st.version or "")


def test_install_runs_the_vendor_installer_into_the_data_volume(tmp_path, monkeypatch):
    tools = tmp_path / "tools"
    monkeypatch.setattr(codex_cli, "TOOLS_DIR", tools / "bin")

    def _fake_download(dest):
        dest.write_text(
            "#!/bin/sh\n"
            "set -e\n"
            'mkdir -p "$CODEX_INSTALL_DIR"\n'
            'printf \'#!/bin/sh\\necho "codex-cli 0.179.0"\\n\' > "$CODEX_INSTALL_DIR/codex"\n'
            'chmod +x "$CODEX_INSTALL_DIR/codex"\n'
        )
        dest.chmod(0o700)

    monkeypatch.setattr(codex_cli, "_download_installer", _fake_download)
    st = codex_cli.install(release=codex_cli.PINNED_VERSION)
    assert st.installed is True
    assert "0.179.0" in st.version
    assert (tools / "codex" / "bin" / "codex").exists()


def test_uninstall_removes_the_binary_and_reports_what_it_removed(tools_tree):
    out = codex_cli.uninstall()
    assert out["removed"], out
    assert not (tools_tree / "codex").exists()
    assert "leftovers" in out
    # idempotent second call
    assert codex_cli.uninstall()["removed"] == []


# ── 4. per-provider identity: one CODEX_HOME per provider ───────────────────


def test_each_provider_gets_its_own_codex_home(tools_tree):
    a = codex_identity.home_for("gpt-a")
    b = codex_identity.home_for("gpt-b")
    assert a != b
    assert a.name == "codex-home"
    env = codex_identity.child_env_for("gpt-a")
    assert env["CODEX_HOME"] == str(a)
    assert env["HOME"] == str(a)


def test_signed_in_uses_the_binary_and_sign_out_removes_auth_json(tools_tree):
    home = codex_identity.home_for("gpt-a")
    home.mkdir(parents=True)
    codex_identity.auth_json_path("gpt-a").write_text('{"token":"x"}')
    assert codex_identity.signed_in("gpt-a", force=True) is True
    out = codex_identity.sign_out("gpt-a")
    assert out["removed"] is True
    assert not codex_identity.auth_json_path("gpt-a").exists()
    assert codex_identity.signed_in("gpt-a", force=True) is False


def test_remove_all_identities_touches_only_codex_homes(tools_tree):
    for name in ("gpt-a", "gpt-b"):
        codex_identity.home_for(name).mkdir(parents=True)
        codex_identity.auth_json_path(name).write_text('{"token":"x"}')
    # a gemini home next door must survive
    gem = tools_tree / "gemini-sub" / "home"
    gem.mkdir(parents=True)
    (gem / "token.file").write_text("keep")
    removed = codex_identity.remove_all_identities()
    assert sorted(removed) == ["gpt-a", "gpt-b"]
    assert (gem / "token.file").read_text() == "keep"


# ── 5. device-code sign-in driver ───────────────────────────────────────────


def test_login_start_returns_url_and_code_from_the_binary(tools_tree):
    mgr = codex_login.manager_for("gpt-a")
    try:
        out = mgr.start(force=True)
        assert out["state"] == "pending"
        assert out["url"].startswith("https://auth.openai.com/codex/device")
        assert out["code"] == "ABCD-1234"
        assert codex_identity.home_for("gpt-a").is_dir()
    finally:
        mgr.cancel("test done")


def test_approving_in_the_browser_completes_the_sign_in(tools_tree):
    import time

    mgr = codex_login.manager_for("gpt-a")
    try:
        mgr.start(force=True)
        (codex_identity.home_for("gpt-a") / "approved").write_text("1")
        deadline = time.time() + 5
        while time.time() < deadline and mgr.status()["state"] == "pending":
            time.sleep(0.05)
        assert mgr.status()["state"] == "done", mgr.status()
        assert codex_identity.signed_in("gpt-a", force=True) is True
    finally:
        mgr.cancel("test done")


def test_submit_acknowledges_without_a_pending_session(tools_tree):
    mgr = codex_login.manager_for("gpt-a")
    with pytest.raises(codex_login.CodexLoginError):
        mgr.submit("ABCD-1234")
    mgr.start(force=True)
    out = mgr.submit("ABCD-1234")
    assert out["accepted"] == "pending"


def test_cancel_all_ends_every_provider_session(tools_tree):
    codex_login.manager_for("gpt-a").start(force=True)
    codex_login.manager_for("gpt-b").start(force=True)
    names = codex_login.cancel_all("plugin disabled")
    assert sorted(names) == ["gpt-a", "gpt-b"]
    assert codex_login._MANAGERS == {}


# ── 6. the Settings toggle endpoint (enable / disable / rollback) ───────────


class _H:
    def __init__(self, payload):
        self.payload = payload
        self.config = MagicMock()
        self.config.raw = {}
        self._audit = lambda *a, **k: None
        self.sent = {}

    def _read_body(self):
        return self.payload

    def _send_json(self, obj, code=200):
        self.sent["obj"] = obj
        self.sent["code"] = code


class _Store:
    def __init__(self, initial):
        self.data = {plugin_toggles.TOGGLE_KEY: json.dumps(initial)}
        self.writes = []

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.writes.append((key, value))
        self.data[key] = value


def _wire_endpoint(monkeypatch, store):
    from src.server.api import settings as settings_mod

    monkeypatch.setattr(settings_mod, "_ep", MagicMock())
    settings_mod._ep.resolve_service.side_effect = (
        lambda name, fallback=None: store if name == "settings" else None
    )


def test_enabling_chatgpt_installs_codex_and_flips_the_toggle(tools_tree, monkeypatch):
    from src.server.api.settings import SettingsEndpoints

    store = _Store(["anthropic", "deepseek", "local"])
    _wire_endpoint(monkeypatch, store)
    monkeypatch.setattr(codex_cli, "install", lambda *a, **k: codex_cli.status())
    h = _H({"name": "chatgpt", "enabled": True})

    SettingsEndpoints._serve_plugin_toggle_update_api(h)

    assert h.sent["code"] == 200, h.sent["obj"]
    assert h.sent["obj"]["ok"] is True
    assert "chatgpt" in plugin_toggles.enabled_plugins(store)
    assert any(e["event"] == "codex_install_done" for e in h.sent["obj"]["events"])
    # the response names the codex tool, not agy
    assert h.sent["obj"]["tool"]["name"] == "codex"


def test_a_failed_codex_install_rolls_the_toggle_back(monkeypatch):
    from src.server.api.settings import SettingsEndpoints

    store = _Store(["anthropic", "deepseek", "local"])
    _wire_endpoint(monkeypatch, store)

    def _boom(*a, **k):
        raise codex_cli.CodexToolError("download failed")

    monkeypatch.setattr(codex_cli, "install", _boom)
    h = _H({"name": "chatgpt", "enabled": True})

    SettingsEndpoints._serve_plugin_toggle_update_api(h)

    assert h.sent["code"] == 502
    assert h.sent["obj"]["enabled"] is False
    assert "chatgpt" not in plugin_toggles.enabled_plugins(store)
    assert store.writes == []


def test_disabling_chatgpt_kills_sign_ins_and_removes_everything(tools_tree, monkeypatch):
    from src.server.api.settings import SettingsEndpoints

    store = _Store(["anthropic", "deepseek", "local", "chatgpt"])
    _wire_endpoint(monkeypatch, store)
    codex_identity.home_for("gpt-a").mkdir(parents=True)
    codex_identity.auth_json_path("gpt-a").write_text('{"token":"x"}')
    codex_login.manager_for("gpt-a").start(force=True)
    h = _H({"name": "chatgpt", "enabled": False})

    SettingsEndpoints._serve_plugin_toggle_update_api(h)

    assert h.sent["code"] == 200, h.sent["obj"]
    assert "chatgpt" not in plugin_toggles.enabled_plugins(store)
    events = h.sent["obj"]["events"]
    assert any(e["event"] == "codex_uninstall_done" for e in events)
    assert any(e["event"] == "codex_identities_removed" for e in events)
    assert not (tools_tree / "codex").exists()
    assert not codex_identity.home_for("gpt-a").exists()
    assert codex_login._MANAGERS == {}


# ── 7. provider rows: type chatgpt persists its wire and gate ───────────────


class _P:
    """LCPHandler stand-in for the provider create/update endpoints."""

    def __init__(self, body, providers=None):
        self.path = "/api/providers/new"
        self.command = "POST"
        self.headers = {}
        self.request_version = "HTTP/1.1"
        self.requestline = "POST /api/providers/new HTTP/1.1"
        self.raw_requestline = b"POST /api/providers/new HTTP/1.1"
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
        self._body = json.dumps(body).encode()
        self._sent = {}

    def _read_body(self):
        return json.loads(self._body)

    def _send_json(self, data, status=200, headers=None):
        self._sent = {"data": data, "status": status, "headers": headers}

    def _audit(self, *a, **k):
        pass


@pytest.fixture
def _provider_no_side_effects():
    with patch("src.server.endpoints._auto_learn_model_contexts"), \
         patch("src.server.endpoints._wire_provider_plugin"), \
         patch("src.server.endpoints._credential_store_for", return_value=None), \
         patch("src.server.endpoints._provider_type_store_for", return_value=None), \
         patch("src.server.endpoints.resolve_service", return_value=None), \
         patch("src.api.cost_cache.get_refresher", return_value=MagicMock()):
        yield


def test_creating_a_chatgpt_provider_persists_the_codex_wire(_provider_no_side_effects):
    from src.server.api.providers import ProviderEndpoints

    written = {}

    class _TStore:
        def set(self, name, value):
            written[name] = value

    h = _P({"name": "gpt-sub", "type": "chatgpt", "api_base": "",
            "models": ["gpt-5.1-codex"]})
    with patch("src.server.endpoints._provider_type_store_for", return_value=_TStore()):
        ProviderEndpoints._serve_provider_create(h)
    assert h._sent["data"].get("ok") is True, h._sent
    # the type is the hard DB row; the wire + gate live in the config blob
    assert written.get("gpt-sub") == "chatgpt"
    stored = h.config.raw["providers"]["gpt-sub"]
    assert stored["wire"] == "codex_exec"
    assert stored["interactive_only"] is False


def test_the_plugin_probe_reports_binary_and_sign_in(tools_tree):
    plugin = ChatGptSubCostPlugin()
    out = plugin.probe_connection()
    # no provider bound yet and nobody signed in → not ok, but no crash
    assert out["ok"] is False
    assert "sign" in out["error"].lower()


# ── 8. the wire: env guards, argv, a real fake-binary turn ──────────────────


def _wire_cfg(provider="gpt-a", **extra):
    return {"provider": provider, "type": "chatgpt", "wire": "codex_exec",
            "api_base": "", "interactive_only": False, **extra}


def _clear_proxies(monkeypatch):
    from src.api.wire_codex_exec import PROXY_ENV_VARS

    for k in PROXY_ENV_VARS:
        monkeypatch.delenv(k, raising=False)


def test_wire_refuses_proxy_env_overrides():
    from src.api.wire_codex_exec import CodexWireError, refuse_proxy_overrides

    refuse_proxy_overrides({"HOME": "/x"})
    with pytest.raises(CodexWireError) as exc:
        refuse_proxy_overrides({"HTTPS_PROXY": "http://proxy:3128"})
    assert "HTTPS_PROXY" in str(exc.value)


def test_wire_argv_carries_the_documented_flags():
    from src.api.wire_codex_exec import _build_argv

    argv = _build_argv("/bin/codex", "gpt-5.1-codex", "/tmp/w")
    assert argv[:2] == ["/bin/codex", "exec"]
    assert "--json" in argv and "--ephemeral" in argv
    assert "--skip-git-repo-check" in argv
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    assert argv[argv.index("--cd") + 1] == "/tmp/w"
    assert argv[argv.index("-m") + 1] == "gpt-5.1-codex"
    assert argv[-1] == "-"


def test_wire_builds_image_args_before_the_stdin_marker(tmp_path):
    from src.api.wire_codex_exec import _build_argv

    argv = _build_argv("/bin/codex", "gpt-6.3-astra", "/tmp/w",
                       [str(tmp_path / "image-01.png")])
    assert argv[-1] == "-"
    assert f"--image={tmp_path / 'image-01.png'}" in argv
    assert argv.index(f"--image={tmp_path / 'image-01.png'}") < argv.index("-")


def test_wire_extracts_inline_data_url_images():
    from src.api.wire_codex_exec import _extract_inline_images

    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
    url = "data:image/png;base64," + __import__("base64").b64encode(png).decode()
    msgs = [{"role": "user", "content": [
        {"type": "text", "text": "read this"},
        {"type": "image_url", "image_url": {"url": url}},
    ]}]
    assert _extract_inline_images(msgs) == [png]


def test_wire_refuses_remote_image_urls():
    from src.api.exceptions import ProviderBadRequestError
    from src.api.wire_codex_exec import _extract_inline_images

    msgs = [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
    ]}]
    with pytest.raises(ProviderBadRequestError):
        _extract_inline_images(msgs)


def test_wire_writes_inline_images_into_the_turn_dir(tmp_path):
    import os
    from src.api.wire_codex_exec import _write_inline_images

    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
    paths = _write_inline_images(str(tmp_path), [png])
    assert len(paths) == 1 and paths[0].endswith(".png")
    assert os.path.getsize(paths[0]) == len(png)
    assert (os.stat(paths[0]).st_mode & 0o777) == 0o600


def test_wire_interactive_gate_only_bites_when_enabled():
    from src.api.wire_codex_exec import NotInteractiveError, assert_interactive

    assert_interactive({}, enabled=False)
    with pytest.raises(NotInteractiveError):
        assert_interactive({}, enabled=True)
    assert_interactive({"X-LCP-Interactive": "1"}, enabled=True)


def test_a_real_fake_binary_turn_returns_text_and_usage(tools_tree, monkeypatch):
    from src.api.wire_codex_exec import forward_codex_exec

    _clear_proxies(monkeypatch)
    home = codex_identity.home_for("gpt-a")
    home.mkdir(parents=True, exist_ok=True)
    codex_identity.auth_json_path("gpt-a").write_text('{"token":"fake"}')

    body = {"model": "gpt-5.1-codex",
            "messages": [{"role": "user", "content": "hi"}], "stream": False}
    resp, status = forward_codex_exec(_wire_cfg(), body, headers={})
    assert status == 200
    msg = resp["choices"][0]["message"]
    assert msg["content"] == "Hello world"
    assert msg["role"] == "assistant"
    assert resp["usage"]["prompt_tokens"] == 10
    assert resp["usage"]["completion_tokens"] == 5
    assert resp["usage"]["prompt_cache_hit_tokens"] == 2
    assert resp["usage"]["prompt_tokens_details"]["cached_tokens"] == 2
    assert resp["usage"]["reasoning_tokens"] == 1


def test_a_streaming_turn_emits_suffix_deltas_only_once(tools_tree, monkeypatch):
    from src.api.wire_codex_exec import forward_codex_exec

    _clear_proxies(monkeypatch)
    codex_identity.home_for("gpt-a").mkdir(parents=True, exist_ok=True)
    codex_identity.auth_json_path("gpt-a").write_text('{"token":"fake"}')

    body = {"model": "gpt-5.1-codex",
            "messages": [{"role": "user", "content": "hi"}], "stream": True}
    gen, status = forward_codex_exec(_wire_cfg(), body, headers={})
    assert status == 200
    text = ""
    seen_finish = False
    for raw in gen:
        line = raw.decode() if isinstance(raw, bytes) else raw
        for piece in line.splitlines():
            if not piece.startswith("data: "):
                continue
            payload = piece[6:]
            if payload == "[DONE]":
                continue
            obj = json.loads(payload)
            ch = obj["choices"][0]
            text += ch["delta"].get("content") or ""
            if ch.get("finish_reason"):
                seen_finish = True
    assert text == "Hello world"
    assert seen_finish


def _tool_body(stream: bool) -> dict:
    return {
        "model": "gpt-5.1-codex",
        "messages": [
            {"role": "system", "content": "You are Hermes."},
            {"role": "user", "content": "Run echo hi with the terminal tool."},
        ],
        "tools": [{
            "type": "function",
            "function": {
                "name": "terminal",
                "description": "Run a shell command",
                "parameters": {
                    "type": "object",
                    "properties": {"command": {"type": "string"}},
                    "required": ["command"],
                },
            },
        }],
        "stream": stream,
    }


def test_tool_bearing_request_relays_a_caller_tool_call(tools_tree, monkeypatch):
    from src.api.wire_codex_exec import forward_codex_exec

    _clear_proxies(monkeypatch)
    home = codex_identity.home_for("gpt-a")
    home.mkdir(parents=True, exist_ok=True)
    codex_identity.auth_json_path("gpt-a").write_text('{"token":"fake"}')

    resp, status = forward_codex_exec(_wire_cfg(), _tool_body(False), headers={})
    assert status == 200
    choice = resp["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    msg = choice["message"]
    assert msg["role"] == "assistant"
    assert msg["content"] is None
    assert len(msg["tool_calls"]) == 1
    call = msg["tool_calls"][0]
    assert call["id"] == "call_app_1"
    assert call["type"] == "function"
    assert call["function"]["name"] == "terminal"
    assert json.loads(call["function"]["arguments"]) == {"command": "echo hi"}
    # measured token usage from thread/tokenUsage/updated, not a placeholder
    assert resp["usage"]["prompt_tokens"] == 10
    assert resp["usage"]["completion_tokens"] == 5
    assert resp["usage"]["prompt_cache_hit_tokens"] == 2
    assert resp["usage"]["reasoning_tokens"] == 1
    assert resp["lcp_codex"]["tool_calls"] == 1
    assert "app-server" in resp["lcp_codex"]["transport"]


def test_tool_result_turn_does_not_replay_tool_call(tools_tree, monkeypatch):
    from src.api.wire_codex_exec import forward_codex_exec

    _clear_proxies(monkeypatch)
    home = codex_identity.home_for("gpt-a")
    home.mkdir(parents=True, exist_ok=True)
    codex_identity.auth_json_path("gpt-a").write_text('{"token":"fake"}')
    body = _tool_body(False)
    body["messages"] += [
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "call_app_1", "type": "function",
            "function": {"name": "terminal", "arguments": '{"command":"echo hi"}'},
        }]},
        {"role": "tool", "tool_call_id": "call_app_1", "name": "terminal",
         "content": "live-verify\n"},
    ]

    resp, status = forward_codex_exec(_wire_cfg(), body, headers={})
    assert status == 200
    choice = resp["choices"][0]
    assert choice["finish_reason"] == "stop"
    assert choice["message"]["content"] == "live-verify"
    assert not choice["message"].get("tool_calls")


def test_tool_call_stream_emits_openai_tool_call_deltas(tools_tree, monkeypatch):
    from src.api.wire_codex_exec import forward_codex_exec

    _clear_proxies(monkeypatch)
    home = codex_identity.home_for("gpt-a")
    home.mkdir(parents=True, exist_ok=True)
    codex_identity.auth_json_path("gpt-a").write_text('{"token":"fake"}')

    gen, status = forward_codex_exec(_wire_cfg(), _tool_body(True), headers={})
    assert status == 200
    tool_calls: dict[int, dict] = {}
    finish_reason = None
    usage = None
    for raw in gen:
        line = raw.decode() if isinstance(raw, bytes) else raw
        for piece in line.splitlines():
            if not piece.startswith("data: "):
                continue
            payload = piece[6:]
            if payload == "[DONE]":
                continue
            obj = json.loads(payload)
            ch = obj["choices"][0]
            if ch.get("finish_reason"):
                finish_reason = ch["finish_reason"]
            usage = obj.get("usage") or usage
            for tc in ch["delta"].get("tool_calls") or []:
                slot = tool_calls.setdefault(tc["index"], {"function": {}})
                slot["id"] = tc.get("id") or slot.get("id")
                slot["function"]["name"] = (tc.get("function") or {}).get("name", "")
                slot["function"]["arguments"] = (
                    (tc.get("function") or {}).get("arguments", "")
                )
    assert finish_reason == "tool_calls"
    assert usage["prompt_tokens"] == 10
    assert tool_calls[0]["id"] == "call_app_1"
    assert tool_calls[0]["function"]["name"] == "terminal"
    assert json.loads(tool_calls[0]["function"]["arguments"]) == {"command": "echo hi"}


def test_tool_history_is_preserved_in_the_codex_prompt():
    from src.api.wire_codex_exec import _prepare_messages_for_codex

    prepared = _prepare_messages_for_codex([
        {"role": "user", "content": "run it"},
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "call_1", "type": "function",
            "function": {"name": "terminal", "arguments": '{"command":"echo hi"}'},
        }]},
        {"role": "tool", "tool_call_id": "call_1", "name": "terminal", "content": "hi"},
    ])
    assert "terminal({\"command\":\"echo hi\"}) [id=call_1]" in prepared[1]["content"]
    assert prepared[2]["content"] == "[Tool result for terminal]\nhi"


def test_dynamic_tool_names_are_sanitized_and_mapped_back():
    from src.api.wire_codex_exec import _dynamic_tool_setup

    _specs, tools, aliases = _dynamic_tool_setup({"tools": [
        {"type": "function", "function": {
            "name": "mcp.weird/name", "description": "x",
            "parameters": {"type": "object", "properties": {}},
        }},
    ]})
    alias = tools[0]["name"]
    assert alias == "mcp_weird_name"
    assert aliases[alias] == "mcp.weird/name"


def test_wire_requires_a_sign_in_and_names_the_fix(tools_tree, monkeypatch):
    from src.api.exceptions import ProviderAuthError
    from src.api.wire_codex_exec import forward_codex_exec

    _clear_proxies(monkeypatch)
    body = {"model": "gpt-5.1-codex",
            "messages": [{"role": "user", "content": "hi"}], "stream": False}
    with pytest.raises(ProviderAuthError) as exc:
        forward_codex_exec(_wire_cfg(), body, headers={})
    assert "sign" in str(exc.value).lower()


def test_login_banner_with_ansi_and_a_five_char_code_parses_fast(tmp_path, monkeypatch):
    """codex-cli 0.179.0 colours the banner and prints codes like BK05-IXXWQ.

    Regression for the live 2026-12-20 run: the 4-4 regex missed the 5-char
    group and a blocking readline() on the waiting child never hit the deadline,
    so POST /identity/login hung instead of returning URL + code.
    """
    import time

    tools = tmp_path / "tools"
    (tools / "codex" / "bin").mkdir(parents=True)
    binary = tools / "codex" / "bin" / "codex"
    binary.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "codex-cli 0.179.0"; exit 0; fi\n'
        'if [ "$1" = "login" ] && [ "$2" = "status" ]; then echo "Not logged in"; exit 1; fi\n'
        "printf '\x1b[94mhttps://auth.openai.com/codex/device\x1b[0m\\n'\n"
        "printf '   \x1b[94mBK05-IXXWQ\x1b[0m\\n'\n"
        "sleep 30\n"
    )
    binary.chmod(0o755)
    monkeypatch.setattr(codex_cli, "TOOLS_DIR", tools / "bin")
    codex_identity.invalidate()
    codex_login.cancel_all("test setup")
    mgr = codex_login.manager_for("gpt-ansi")
    t0 = time.time()
    try:
        out = mgr.start(force=True)
        assert time.time() - t0 < 5
        assert out["url"] == "https://auth.openai.com/codex/device"
        assert out["code"] == "BK05-IXXWQ"
        assert "\x1b" not in out["code"]
    finally:
        mgr.cancel("test done")


# ── 9. setup UX: the sign-in panel shows the code and refreshes itself ────────


def test_signin_panel_renders_the_device_code_from_the_login_payload():
    """The API returned url+code but the UI only had a paste box — the code the
    operator must type at auth.openai.com/codex/device was never displayed."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    tpl = (root / "src/ui/templates/jinja/sections/sec_providers.html").read_text()
    js = (root / "src/ui/templates/jinja/static/js/providers-tab.js").read_text()
    assert 'id="provIdentityDeviceCodeRow"' in tpl
    assert 'id="provIdentityDeviceCode"' in tpl
    assert "devCode.textContent=(login&&login.code)" in js
    assert "provIdentityTitle" in tpl and "_provIdentityCopy" in js
    # waiting for OpenAI is automatic — the card polls itself while pending
    assert "refreshProviderIdentity()},3000)" in js
    # labels stay vendor-neutral: "Sign in", never "Sign in with Google"
    assert "btn.textContent=signed?'Sign out':'Sign in'" in js
    assert "Sign in with Google" not in tpl
    assert ">Sign in</button>" in tpl


def test_choosing_a_subscription_type_enables_save_without_a_test():
    """Sign-in needs the provider row saved first and Test needs the sign-in —
    Save must not sit disabled waiting for a Test the operator cannot pass."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    js = (root / "src/ui/templates/jinja/static/js/providers-config.js").read_text()
    assert "if(typeof _provIsSubscription==='function' && _provIsSubscription())" in js
    assert "sb.disabled=false" in js


def test_a_provider_named_like_the_vendor_still_owns_its_identity(tools_tree):
    """Provider name \"chatgpt\" collides with the vendor-keyed catalogue entry,
    which made probe/discover/Test see the catalogue (no identity) even after
    the row was saved. The credential home disambiguates the two."""
    plugin = ChatGptSubCostPlugin().bind_provider("chatgpt")
    assert plugin._identity() == ""            # bare catalogue entry: no home yet
    codex_identity.home_for("chatgpt").mkdir(parents=True)
    assert plugin._identity() == "chatgpt"     # saved provider: identity is its own
    # (the vendor-keyed catalogue instance resolves the same name/home — which
    # is exactly the provider the operator saved)


def test_models_for_reads_the_live_catalogue_and_hides_hidden_entries(tools_tree):
    home = codex_identity.home_for("gpt-a")
    home.mkdir(parents=True)
    codex_identity.auth_json_path("gpt-a").write_text('{"token":"x"}')
    models = codex_identity.models_for("gpt-a", timeout_s=5)
    assert models == [
        {"id": "gpt-6.3-astra", "name": "GPT-6.3-Astra"},
        {"id": "gpt-6.2-sol", "name": "GPT-6.2-Sol"},
    ]


def test_plugin_discover_uses_the_live_codex_catalogue(tools_tree):
    home = codex_identity.home_for("gpt-a")
    home.mkdir(parents=True)
    codex_identity.auth_json_path("gpt-a").write_text('{"token":"x"}')
    plugin = ChatGptSubCostPlugin().bind_provider("gpt-a")
    models = plugin.discover_models_local()
    assert [m["id"] for m in (models or [])] == ["gpt-6.3-astra", "gpt-6.2-sol"]


def test_discover_falls_back_to_the_plugin_model_family_when_signed_in(monkeypatch):
    """codex has no models subcommand; a signed-in chatgpt provider must still
    offer its documented model family instead of claiming there is no catalogue."""
    from src.server.api import providers as prov_mod
    from src.server.api.providers import ProviderEndpoints

    class P:
        def discover_models_local(self):
            return None

        def probe_connection(self):
            return {"ok": True, "model": "codex"}

        def get_supported_models(self):
            return ["gpt-5.1-codex", "gpt-5.1-codex-mini"]

    class Reg:
        def for_provider(self, name):
            return P()

    monkeypatch.setattr(
        prov_mod._ep, "resolve_service",
        lambda name, *a, **k: Reg() if name == "pricing" else None, raising=False)
    monkeypatch.setattr(prov_mod._ep, "_credential_store_for",
                        lambda h: None, raising=False)

    class H(ProviderEndpoints):
        def __init__(self, body):
            self._body = body
            self.sent = None
            self.code = None

        def _read_body(self):
            return self._body

        def _send_json(self, payload, status=200):
            self.sent, self.code = payload, status

    h = H({"api_base": "", "provider": "chatgpt"})
    h._serve_provider_discover()
    assert h.code == 200, h.sent
    assert h.sent["ok"] is True
    assert h.sent["models"] == [
        {"id": "gpt-5.1-codex"}, {"id": "gpt-5.1-codex-mini"}
    ], "the Discover UI reads m.id; bare strings render an empty list"


# ── Usage tracking: plan quota, credits, vendor usage via app-server ────────

def test_account_snapshot_reads_rate_limits_and_usage(tools_tree):
    codex_identity.home_for("gpt-a").mkdir(parents=True, exist_ok=True)
    codex_identity.auth_json_path("gpt-a").write_text('{"token":"x"}')
    snap = codex_identity.account_snapshot("gpt-a", timeout_s=5)
    assert snap is not None
    rl = snap["rate_limits"]["rateLimits"]
    assert rl["planType"] == "plus"
    assert rl["primary"]["usedPercent"] == 23
    assert rl["credits"] == {"hasCredits": False, "unlimited": False, "balance": "0"}
    assert snap["rate_limits"]["rateLimitResetCredits"]["availableCount"] == 1
    assert snap["usage"]["summary"]["lifetimeTokens"] == 120880642
    assert snap["usage"]["dailyUsageBuckets"][-1] == {"startDate": "2026-12-20", "tokens": 2000}


def test_chatgpt_fetch_subscription_surfaces_plan_quota_credits_and_vendor_usage(tools_tree):
    codex_identity.home_for("gpt-a").mkdir(parents=True, exist_ok=True)
    codex_identity.auth_json_path("gpt-a").write_text('{"token":"x"}')
    plugin = ChatGptSubCostPlugin().bind_provider("gpt-a")
    plugin.fetch_summary = lambda: {
        "daily": {"tokens": 123, "cost": 0.0, "requests": 1},
        "weekly": {"tokens": 456, "cost": 0.0, "requests": 2},
        "monthly": {"tokens": 789, "cost": 0.0, "requests": 3},
    }
    sub = plugin.fetch_subscription()
    assert sub is not None
    assert sub["billing"] == "flat" and sub["metered"] is False
    assert "list-price valuation" in sub["valuation"]
    assert sub["plan_type"] == "plus"
    assert sub["five_hour_pct"] == 23.0
    assert sub["weekly_pct"] == 7.0
    assert sub["five_hour_reset_at"].endswith("Z")
    assert sub["credits"] == {"has_credits": False, "unlimited": False, "balance": "0"}
    assert sub["reset_credits_available"] == 1
    assert sub["reset_credits"][0]["title"].startswith("Full reset")
    assert sub["vendor_usage"]["lifetime_tokens"] == 120880642
    assert sub["vendor_usage"]["peak_daily_tokens"] == 48972770
    assert sub["vendor_usage"]["current_streak_days"] == 4
    assert sub["vendor_daily_tokens"][-1] == {"date": "2026-12-20", "tokens": 2000}


def test_gpt63_astra_is_valued_at_openai_list_price():
    p = ChatGptSubCostPlugin().bind_provider("gpt-a")
    assert p.get_pricing("gpt-6.3-astra") == {
        "cache_hit": 0.40, "cache_miss": 8.00, "output": 40.00,
    }
    assert p.calculate_cost("gpt-6.3-astra", {
        "prompt_tokens": 200_000, "prompt_cache_hit_tokens": 50_000,
        "prompt_cache_miss_tokens": 150_000, "completion_tokens": 20_000,
    }) == pytest.approx(2.02)
    # above 272k prompt tokens the long-context rates price the whole request
    assert p.calculate_cost("gpt-6.3-astra", {
        "prompt_tokens": 300_000, "prompt_cache_hit_tokens": 100_000,
        "prompt_cache_miss_tokens": 200_000, "completion_tokens": 50_000,
    }) == pytest.approx(6.28)
    # a model with no sourced list-price row stays unpriced (None, not 0.0)
    assert p.calculate_cost("gpt-6.2-sol", {
        "prompt_tokens": 1000, "completion_tokens": 10,
    }) is None
    assert p.get_pricing("gpt-6.2-sol") is None


def test_usage_ui_renders_chatgpt_credits_and_vendor_usage_panel():
    from pathlib import Path
    js = (Path(__file__).resolve().parents[1]
          / "src/ui/templates/jinja/static/js/usage.js").read_text()
    start = js.index("function chatgptPanelHtml")
    end = js.index("\nwindow.refreshEngine", start)
    panel = js[start:end]
    for token in ("Reset Credits", "Plan", "Total Tokens", "Available Credits",
                  "Rolling (5h)", "Weekly"):
        assert token in panel, token
    for token in ("Vendor lifetime tokens", "Peak daily tokens", "Current streak",
                  "Flat subscription", "Estimated tokens (window)", "Turns",
                  "Today", "This month"):
        assert token not in panel, token
    assert "vType === 'chatgpt'" in js
    assert "typeof chatgptPanelHtml" not in js
