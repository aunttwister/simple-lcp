"""Per-provider Codex identity: one CODEX_HOME per chatgpt provider.

A ChatGPT subscription is a SIGN-IN, not an API key. The codex binary owns the
sign-in (``auth.json`` under ``$CODEX_HOME``) and LCP never reads, copies or
prints its contents. Identity is per provider NAME, exactly like the Gemini
subscription stack: N ChatGPT subscriptions are N provider rows, each with its
own ``CODEX_HOME`` and its own device-code sign-in.

Layout::

    <tools>/<provider>/codex-home/    CODEX_HOME for this provider (auth.json)
    <tools>/codex/bin/codex           the ONE shared vendor binary
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Optional

from ..logging_config import get_logger
from . import codex_cli

logger = get_logger("lcp.tools.codex_identity")

#: Negative/positive cache for the signed-in probe (spawns the binary).
_SIGNED_IN_CACHE: dict = {}
_SIGNED_IN_TTL_S = 60.0


def _tools_root() -> Path:
    return Path(codex_cli.TOOLS_DIR).parent


def identity_root(provider: str) -> Path:
    if not provider or provider == "shared":
        raise ValueError("codex identity needs a provider name")
    return _tools_root() / provider


def home_for(provider: str) -> Path:
    """CODEX_HOME for this provider. Never created here (env building is pure)."""
    if not provider or provider == "shared":
        return codex_cli.home_dir()
    return identity_root(provider) / "codex-home"


def auth_json_path(provider: str) -> Path:
    return home_for(provider) / "auth.json"


def child_env_for(provider: str) -> dict:
    """Env codex must run under for this provider's identity.

    HOME and CODEX_HOME both point at the provider's codex-home so every
    subprocess (login helper, ``exec`` turn, ``login status`` probe) reads and
    writes THIS provider's sign-in and no other's. Side-effect free.
    """
    env = dict(os.environ)
    home = home_for(provider)
    env["HOME"] = str(home)
    env["CODEX_HOME"] = str(home)
    env["PATH"] = f"{codex_cli.binary_path().parent}:{env.get('PATH', '')}"
    return env


def _exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _auth_file_present(provider: str) -> bool:
    """Cheap presence check — auth.json exists AND parses as a JSON object.

    Never returns or logs the contents: auth.json is a credential file
    ("treat it like a password").
    """
    p = auth_json_path(provider)
    if not _exists(p):
        return False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and bool(data)


def signed_in(provider: str, *, force: bool = False, timeout: int = 30) -> bool:
    """Does this provider's stored sign-in authorize the binary?

    The binary is the authority: ``codex login status`` exits 0 only when the
    CODEX_HOME holds a usable sign-in. Cached 60s so UI polling never spawns
    the binary once a second.
    """
    now = time.time()
    hit = _SIGNED_IN_CACHE.get(provider)
    if hit and not force and now - hit[0] < _SIGNED_IN_TTL_S:
        return hit[1]
    if not _auth_file_present(provider):
        _SIGNED_IN_CACHE[provider] = (now, False)
        return False
    binary = codex_cli.binary_path()
    if not _exists(binary):
        _SIGNED_IN_CACHE[provider] = (now, False)
        return False
    try:
        proc = subprocess.run(  # noqa: S603 — fixed argv, no shell
            [str(binary), "login", "status"],
            env=child_env_for(provider), capture_output=True, text=True,
            timeout=timeout,
        )
        ok = proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    _SIGNED_IN_CACHE[provider] = (now, ok)
    return ok


def invalidate(provider: Optional[str] = None) -> None:
    if provider:
        _SIGNED_IN_CACHE.pop(provider, None)
    else:
        _SIGNED_IN_CACHE.clear()


def ensure_binary(provider: str, *, timeout: int = codex_cli.INSTALL_TIMEOUT_S) -> dict:
    """Install the shared binary if missing and prepare this provider's home."""
    home = home_for(provider)
    home.mkdir(parents=True, exist_ok=True)
    if not codex_cli.status().installed:
        codex_cli.install(timeout=timeout)
    return status_for(provider)


def status_for(provider: str) -> dict:
    st = codex_cli.status()
    home = home_for(provider)
    signed = signed_in(provider) if st.installed else False
    return {
        "provider": provider,
        "installed": st.installed,
        "is_signed_in": signed,
        "signed_in": signed,
        "auth_present": _auth_file_present(provider),
        "binary": st.path,
        "version": st.version,
        "home": str(home),
        "path": st.path,
        "identity_dir": str(home),
    }


def sign_out(provider: str) -> dict:
    """Delete this provider's sign-in (auth.json). Binary stays installed."""
    invalidate(provider)
    p = auth_json_path(provider)
    removed = False
    if _exists(p):
        p.unlink()
        removed = True
        logger.info("codex_signed_out", provider=provider)
    # Anything else the binary persisted next to auth.json (caches, session
    # state) is not a credential; leave it. Only auth.json is the sign-in.
    return {"provider": provider, "removed": removed, "path": str(p)}


def remove_all_identities() -> list[str]:
    """Remove every provider's codex-home (plugin disable path).

    Only directories that actually hold a ``codex-home`` are touched, so this
    can never reach a Gemini ``home`` or any other tool's state.
    """
    import shutil

    root = _tools_root()
    removed: list[str] = []
    if not root.is_dir():
        return removed
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        home = child / "codex-home"
        if home.is_dir():
            shutil.rmtree(home, ignore_errors=False)
            try:
                child.rmdir()
            except OSError:
                pass
            removed.append(child.name)
    invalidate()
    if removed:
        logger.info("codex_identities_removed", providers=removed)
    return removed


def remove(provider: str) -> dict:
    """Remove this provider's identity directory (provider delete path)."""
    invalidate(provider)
    import shutil

    home = home_for(provider)
    if not _exists(home):
        return {"provider": provider, "removed": False, "path": str(home)}
    shutil.rmtree(home, ignore_errors=False)
    # If the provider dir is now empty, drop it too.
    try:
        home.parent.rmdir()
    except OSError:
        pass
    logger.info("codex_identity_removed", provider=provider, path=str(home))
    return {"provider": provider, "removed": True, "path": str(home)}
