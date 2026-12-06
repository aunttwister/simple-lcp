"""agy path handling must work for any uid, not just the container's root.

Regression (2026-12-06, CI red on both Python versions, 58 failures while the
same suite passed on the dev host):

* ``agy_identity.child_env_for()`` built the child env with
  ``tools_dir_for(..., create=True)``, so *reading* an env did a ``mkdir`` at
  the default ``/app/data/tools/<provider>/bin``. A process that cannot create
  ``/app`` (a GitHub runner, a native install under a normal user) raised
  ``PermissionError`` from a plain request path — the ACP wire failed before it
  ever touched agy, and the failure surfaced as a raw PermissionError rather
  than the ProviderAuthError/ProviderCreditsError the caller expects.
* ``agy_cli.uninstall()`` probed a hardcoded ``/root/.local/bin/agy``. For any
  non-root uid ``/root`` is 0700, so the stat raised ``PermissionError``.

What is locked down here:
1. Building the env for an identity creates no directories and changes no PATH.
2. An existence/size probe that cannot stat returns False instead of raising.
3. ``uninstall()`` survives a probe whose stat is denied and reports no
   leftovers, rather than turning a toggle-off into a 500.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.api.tools import agy_cli, agy_identity


def _point_shared_tools_at(monkeypatch, root: Path) -> Path:
    """Re-root the identity layout at ``root`` (SHARED_TOOLS_DIR is a constant)."""
    monkeypatch.setattr(agy_identity, "SHARED_TOOLS_DIR", root / "tools" / "bin")
    return root / "tools"


# ── 1. env building is side-effect free ───────────────────────────────────


def test_child_env_for_does_not_create_the_identity_dir(tmp_path, monkeypatch):
    tools = _point_shared_tools_at(monkeypatch, tmp_path)

    env = agy_identity.child_env_for("gemini-sub")

    assert env["HOME"] == str(tools / "gemini-sub" / "home")
    assert env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"
    # PATH may name the identity's bin dir (inert until the binary is there),
    # but reading the env must not create anything on disk.
    assert env["PATH"].split(":")[0] == str(tools / "gemini-sub" / "bin")
    assert not tools.exists(), f"child_env_for created {tools}"
    assert not (tools / "gemini-sub").exists()


def test_child_env_for_puts_an_existing_binary_dir_on_path(tmp_path, monkeypatch):
    tools = _point_shared_tools_at(monkeypatch, tmp_path)
    bindir = agy_identity.tools_dir_for("gemini-sub")
    bindir.mkdir(parents=True)

    env = agy_identity.child_env_for("gemini-sub")

    assert env["PATH"].split(":")[0] == str(bindir)


def test_child_env_for_shared_provider_uses_the_v1_layout(monkeypatch):
    # "shared"/empty keeps the single-binary contract; no identity is created.
    assert agy_identity.child_env_for("shared")["HOME"] == str(agy_cli.home_dir())


# ── 2. probes must not raise ─────────────────────────────────────────────


def _deny_stat(monkeypatch):
    """Make every Path.exists()/is_dir() raise EACCES, as /root does for non-root."""

    def _denied(self, *a, **kw):
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "exists", _denied)
    monkeypatch.setattr(Path, "is_dir", _denied)


def test_exists_answers_false_when_the_stat_is_denied(monkeypatch):
    _deny_stat(monkeypatch)
    assert agy_cli._exists(Path("/root/.local/bin/agy")) is False
    assert agy_cli._is_dir(Path("/root/.local/bin")) is False


def test_is_dir_answers_false_when_the_stat_is_denied(monkeypatch):
    _deny_stat(monkeypatch)
    assert agy_identity._is_dir(Path("/root/.local/bin")) is False


# ── 3. uninstall tolerates a denied probe ────────────────────────────────


def test_uninstall_survives_a_denied_leftover_probe(tmp_path, monkeypatch):
    tools = tmp_path / "tools" / "bin"
    tools.mkdir(parents=True)
    (tools / "agy").write_bytes(b"#!/bin/sh\n")

    _deny_stat(monkeypatch)

    report = agy_cli.uninstall(tools)

    # The binary itself is reported (unlink uses the same denied patch, so keep
    # the assertion to the part this test is about: the probe cannot raise).
    assert isinstance(report, dict)
    assert report["leftovers"] == []


def test_leftover_candidates_use_the_current_users_home():
    # The second probe must follow $HOME — hardcoding /root is what raised
    # PermissionError for a non-root uid (the CI runner).
    assert agy_cli._leftover_candidates() == (
        Path("/usr/local/bin/agy"),
        Path.home() / ".local" / "bin" / "agy",
    )


# ── 4. the ACP child's scratch cwd ───────────────────────────────────────


def test_default_workspace_follows_the_data_dir(monkeypatch):
    from src.api import wire_agy_acp

    monkeypatch.delenv(wire_agy_acp.WORKSPACE_ENV, raising=False)
    monkeypatch.setenv("LCP_DATA_DIR", "/srv/lcp/data")
    assert wire_agy_acp.default_workspace() == "/srv/lcp/data/agy-workspace"

    monkeypatch.setenv(wire_agy_acp.WORKSPACE_ENV, "/srv/ws")
    assert wire_agy_acp.default_workspace() == "/srv/ws"


def test_workspace_falls_back_when_it_cannot_be_created(monkeypatch):
    """A cwd under an uncreatable path must not fail the turn.

    This is the CI case: ``/app`` does not exist and cannot be created by the
    runner, so ``os.makedirs`` raised PermissionError out of the request path.
    """
    from src.api import wire_agy_acp

    client = wire_agy_acp.AgyAcpClient("/bin/true", cwd="/proc/lcp-no-such-dir/ws")
    with pytest.raises(OSError):
        Path(client.cwd).mkdir(parents=True, exist_ok=True)  # sanity: the path is unusable

    monkeypatch.setattr(wire_agy_acp.subprocess, "Popen", lambda *a, **k: _NullProc())
    client.start()

    assert client.cwd != "/proc/lcp-no-such-dir/ws"
    assert Path(client.cwd).is_dir()
    client.close()


class _NullProc:
    """Minimal Popen stand-in so start() can be exercised without a binary."""

    def __init__(self):
        import io
        self.stdin = io.StringIO()
        self.stdout = io.StringIO("")
        self.stderr = io.StringIO("")
        self.returncode = None

    def poll(self):
        return None

    def wait(self, timeout=None):
        return 0

    def terminate(self):
        return None

    def kill(self):
        return None
