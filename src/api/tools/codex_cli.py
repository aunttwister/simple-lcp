"""Vendor Codex CLI: install, locate and run OpenAI's own binary.

The chatgpt subscription wire never speaks to OpenAI over HTTP itself — it
spawns the official ``codex`` binary (``codex exec --json``) and lets the
binary own the ChatGPT sign-in and the network. This module owns the ONE
machine-level install (binary + package tree) under the data volume, so the
image carries no vendor binary and an operator can delete it without touching
the image.

Layout (all under the data volume, disposable)::

    <tools>/codex/bin/codex      -> symlink the official installer creates
    <tools>/codex/home/          CODEX_HOME of the install (packages tree)

Per-provider sign-in state lives in ``codex_identity`` (its own CODEX_HOME);
this module only holds the shared binary.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

from ..logging_config import get_logger

#: Cloudflare rejects urllib's default UA with HTTP 403 on chatgpt.com; an
#: honest product UA passes (verified 2026-12-20: 200, 45 KB).
_USER_AGENT = "simple-lcp/0.7 (+codex-install)"

logger = get_logger("lcp.tools.codex")

#: Official installer (the same script a human would run).
INSTALLER_URL = "https://chatgpt.com/codex/install.sh"

#: The release the installer is pinned to. Pinned so a provider that worked
#: yesterday still works today; bump deliberately after re-reading the CLI
#: docs for flag/JSON-event drift.
PINNED_VERSION = "0.179.0"
INSTALL_TIMEOUT_S = 900

#: Where the shared binary lives. Under the data volume so it survives a
#: rebuild and can be removed by an operator without touching the image.
TOOLS_DIR = Path(os.environ.get("LCP_TOOLS_DIR", "/app/data/tools/bin"))

_INSTALL_LOCK = threading.Lock()


class CodexToolError(RuntimeError):
    """Install/uninstall failed in a way the operator has to see."""


@dataclass
class ToolStatus:
    name: str
    installed: bool
    path: str
    version: Optional[str] = None
    detail: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


def _root() -> Path:
    return Path(TOOLS_DIR).parent / "codex"


def codex_root() -> Path:
    return _root()


def binary_path() -> Path:
    return _root() / "bin" / "codex"


def home_dir() -> Path:
    """CODEX_HOME of the install (holds the package tree the binary needs)."""
    return _root() / "home"


def install_dir() -> Path:
    return _root() / "bin"


def _child_env() -> dict:
    env = dict(os.environ)
    env["HOME"] = str(home_dir())
    env["CODEX_HOME"] = str(home_dir())
    env["PATH"] = f"{binary_path().parent}:{env.get('PATH', '')}"
    # The installer must never talk to a terminal.
    env["CODEX_NON_INTERACTIVE"] = "1"
    return env


def child_env() -> dict:
    """Env for spawning codex against the SHARED install (no sign-in lives here)."""
    return _child_env()


def _exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def version(timeout: int = 30) -> Optional[str]:
    """Installed CLI version string, or None when the binary cannot run."""
    binary = binary_path()
    if not _exists(binary):
        return None
    try:
        proc = subprocess.run(  # noqa: S603 — fixed argv, no shell
            [str(binary), "--version"],
            env=_child_env(), capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    out = (proc.stdout or proc.stderr or "").strip().splitlines()
    return out[0].strip() if out else ""


def status() -> ToolStatus:
    binary = binary_path()
    ver = version()
    return ToolStatus(
        name="codex",
        installed=_exists(binary) and ver is not None,
        path=str(binary),
        version=ver,
        detail="" if ver else ("not installed" if not _exists(binary)
                               else "binary present but --version failed"),
    )


def _download_installer(dest: Path) -> None:
    # chatgpt.com sits behind Cloudflare: urllib's default UA ("Python-urllib/x.y")
    # gets HTTP 403. The same lesson as the Command Code classifier call — name
    # ourselves honestly instead of hiding.
    req = urllib.request.Request(
        INSTALLER_URL,
        headers={"User-Agent": _USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:  # noqa: S310 — fixed https URL
        body = resp.read()
    if not body or b"codex" not in body[:4096].lower():
        raise CodexToolError(
            f"{INSTALLER_URL} did not return the Codex installer script"
        )
    dest.write_bytes(body)
    dest.chmod(0o600)


def install(timeout: int = INSTALL_TIMEOUT_S, release: str = PINNED_VERSION) -> ToolStatus:
    """Install the official Codex CLI into the data volume (idempotent).

    Runs the vendor's own installer with a pinned release. Raises
    ``CodexToolError`` with the installer's stderr when it fails, so the
    plugin toggle can surface HTTP 502 instead of leaving a half-installed
    provider behind.
    """
    with _INSTALL_LOCK:
        root = _root()
        (root / "bin").mkdir(parents=True, exist_ok=True)
        (root / "home").mkdir(parents=True, exist_ok=True)
        if status().installed and version() == f"codex-cli {release}":
            return status()

        tmp = Path(tempfile.mkdtemp(prefix="codex-installer-", dir=str(root)))
        try:
            script = tmp / "install.sh"
            _download_installer(script)
            env = _child_env()
            env["CODEX_HOME"] = str(home_dir())
            env["CODEX_INSTALL_DIR"] = str(install_dir())
            env["CODEX_RELEASE"] = release
            proc = subprocess.run(  # noqa: S603 — fixed argv, no shell
                ["/bin/sh", str(script)],
                env=env, capture_output=True, text=True, timeout=timeout,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()[-1500:]
                logger.error("codex_install_failed", release=release,
                             rc=proc.returncode, detail=detail)
                raise CodexToolError(
                    f"codex installer failed (rc={proc.returncode}): {detail}"
                )
        except (OSError, subprocess.SubprocessError) as exc:
            raise CodexToolError(f"codex installer could not run: {exc}") from exc
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

        st = status()
        if not st.installed:
            raise CodexToolError(
                "codex installer finished but the binary is not runnable at "
                f"{binary_path()}"
            )
        logger.info("codex_installed", version=st.version, path=st.path)
        return st


def uninstall() -> dict:
    """Remove the shared install (binary + package tree). Idempotent.

    Mirrors ``agy_cli.uninstall``: reports exactly what was removed and any
    image-level copy that would defeat the toggle, so the card can show it.
    """
    root = _root()
    removed: list[str] = []
    leftovers: list[str] = []
    if not root.exists():
        return {"removed": removed, "leftovers": leftovers}
    binary = binary_path()
    if _exists(binary):
        removed.append(str(binary))
    home = home_dir()
    if home.exists():
        removed.append(str(home))
    shutil.rmtree(root, ignore_errors=False)
    if root.exists():
        removed.append(str(root))
    for cand in (Path("/usr/local/bin/codex"),
                 Path.home() / ".local" / "bin" / "codex"):
        try:
            if cand.exists():
                leftovers.append(str(cand))
        except OSError:
            pass
    logger.info("codex_uninstall_done", removed=removed, leftovers=leftovers)
    return {"removed": removed, "leftovers": leftovers}
