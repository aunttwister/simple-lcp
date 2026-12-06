"""Per-provider credential identity for agy (Gemini subscription accounts).

ONE Google sign-in per ``agy`` was the v1 contract: the binary keeps its OAuth
token under a single HOME, so a second Gemini subscription provider would have
shared the first one's account — silently billing the wrong subscription and
making "add another gemini-sub" impossible. This module gives every provider
its own credential HOME and its own binary directory under the data volume:

    /app/data/tools/<provider>/bin/agy          (own copy of the binary)
    /app/data/tools/<provider>/home/.gemini/... (own OAuth token)

Isolation is REAL, not cosmetic: ``agy acp`` takes ``--app-data-dir`` and the
token lives under ``$HOME/.gemini/antigravity-cli/``, so a login performed for
provider A is unreadable to provider B because B's HOME simply does not contain
it. The shared v1 layout (``/app/data/tools/bin`` + ``/app/data/tools/home``)
remains the identity of the default provider so nothing existing breaks.

Every function here is a thin ``tools_dir`` remap over ``src/api/tools/agy_cli.py``
— the install/uninstall/status/sign-in logic is NOT duplicated; it is called
with a per-provider directory. The binary is shared-on-demand: a second provider
copies the already-downloaded 280 MB binary instead of re-downloading it.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Optional

from ..logging_config import get_logger
from . import agy_cli

logger = get_logger("lcp.tools.agy_identity")

#: The v1 (shared) layout — every provider without an explicit identity uses it.
SHARED_TOOLS_DIR = agy_cli.TOOLS_DIR

#: Providers registered here get their own binary + credential HOME.
#: Keyed by provider NAME (the config key, e.g. ``gemini-sub``, ``gemini-sub2``).
_identity_roots: dict[str, Path] = {}


def identity_root(provider: str, tools_root: Optional[Path] = None) -> Path:
    """The per-provider directory: ``<tools_root>/<provider>``.

    ``bin/`` and ``home/`` live under it. Created lazily by the first call that
    needs it; reading functions must NOT create it (a provider that was never
    logged in has no identity yet, and inventing one would mask that).
    """
    root = Path(tools_root or _tools_root()) / provider
    return root


def _tools_root() -> Path:
    return SHARED_TOOLS_DIR.parent


def _is_dir(path: Path) -> bool:
    """``is_dir`` for paths that may sit under a directory we cannot traverse.

    ``Path.is_dir()`` raises ``PermissionError`` when a parent is unreadable
    (``/root`` for a non-root uid). A probe that only answers "is this layout
    here?" must return False instead of throwing out of the caller.
    """
    try:
        return Path(path).is_dir()
    except OSError:
        return False


def tools_dir_for(provider: str, *, create: bool = False) -> Path:
    """The tools dir agy runs from for this provider.

    ``None``/empty provider (or a provider that never opted into isolation)
    resolves to the SHARED layout, which is what v1 providers keep using.
    """
    if not provider or provider == "shared":
        return SHARED_TOOLS_DIR
    d = identity_root(provider) / "bin"
    if create:
        d.mkdir(parents=True, exist_ok=True)
    return d


def home_for(provider: str) -> Path:
    """The credential HOME for this provider (never created here)."""
    if not provider or provider == "shared":
        return agy_cli.home_dir()
    return identity_root(provider) / "home"


def child_env_for(provider: str) -> dict:
    """The env agy must run under for this provider's identity.

    Same shape as ``agy_cli.child_env()`` — HOME and PATH remapped — so every
    subprocess (login helper, ACP server, ``agy models`` probe) reads and
    writes THIS provider's token and no other's.

    Building an env must be side-effect free: it must NOT create the identity
    directory. The old ``create=True`` here made a plain ``mkdir`` at the
    default ``/app/data/tools`` path, which raises ``PermissionError`` for any
    uid that cannot create ``/app`` (CI runners, a native install under a
    normal user) — a request path that fails before it ever touches agy.
    """
    if not provider or provider == "shared":
        return agy_cli.child_env()
    import os
    tdir = tools_dir_for(provider)
    env = dict(os.environ)
    env["HOME"] = str(home_for(provider))
    # PATH points at the identity's bin dir whether or not it exists yet: an
    # installed binary must be found first, and a missing dir on PATH is inert.
    env["PATH"] = f"{tdir}:{env.get('PATH', '')}"
    env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    return env


def ensure_binary(provider: str, *, timeout: int = 900) -> dict:
    """This provider's binary exists — install or copy-on-first-use.

    The 280 MB download happens once per MACHINE (the first provider to enable);
    later providers hard-link/copy the existing binary into their own directory,
    so "add another subscription" costs seconds, not a re-download.
    """
    tdir = tools_dir_for(provider, create=True)
    target = tdir / "agy"
    shared_binary = agy_cli.binary_path()

    if target.exists() and target.stat().st_size > 0:
        return agy_cli.status(tdir).as_dict()

    if shared_binary.exists():
        shutil.copy2(shared_binary, target)
        logger.info("agy_binary_copied", provider=provider,
                    src=str(shared_binary), dst=str(target))
    else:
        agy_cli.install(tdir, timeout=timeout)
    return agy_cli.status(tdir).as_dict()


#: Who adopted the v1 shared sign-in. One file, one line, written once.
CLAIM_FILE = ".identity-claim"


def _claim_path() -> Path:
    return _tools_root() / CLAIM_FILE


def claimed_by() -> str:
    """Provider name that adopted the shared v1 sign-in, or ""."""
    try:
        return _claim_path().read_text().strip()
    except OSError:
        return ""


def adopt_shared_identity(provider: str) -> dict:
    """Give the FIRST subscription provider the sign-in that already exists.

    Before this change a deployment had exactly one ``agy`` identity: the shared
    HOME at ``/app/data/tools/home``. An operator who had already signed in there
    would find themselves signed OUT the moment their provider was scoped to its
    own directory — the token would still be on disk, just not where the provider
    looks. That is unacceptable for a live gateway, so the first provider to be
    provisioned ADOPTS the existing token.

    It is adopted at most once: the claim is recorded, and a later provider gets
    a fresh empty HOME and must sign in to its own Google account. That is the
    whole point of the isolation — a second subscription must never silently
    inherit the first one's account.

    Returns ``{"adopted": bool, "reason": str, "home": str}``. Never raises.
    """
    if not provider or provider == "shared":
        return {"adopted": False, "reason": "shared identity has nothing to adopt",
                "home": str(agy_cli.home_dir())}
    dest = home_for(provider)
    # Already has its own token? Nothing to do.
    if _has_token(dest):
        return {"adopted": False, "reason": "already signed in", "home": str(dest)}
    owner = claimed_by()
    if owner and owner != provider:
        return {"adopted": False,
                "reason": f"the shared sign-in belongs to provider '{owner}'",
                "home": str(dest)}
    src = agy_cli.home_dir()
    if not _has_token(src):
        return {"adopted": False, "reason": "no existing sign-in to adopt",
                "home": str(dest)}
    try:
        dest.mkdir(parents=True, exist_ok=True)
        # Copy the whole agy tree under HOME: the token is one file, but the CLI
        # also keeps project/state files beside it and a partial copy can make a
        # valid token look corrupt.
        for entry in src.iterdir():
            target = dest / entry.name
            if entry.is_dir():
                shutil.copytree(entry, target, dirs_exist_ok=True)
            elif not target.exists():
                shutil.copy2(entry, target)
        _claim_path().write_text(provider + "\n")
        logger.info("agy_identity_adopted_shared", provider=provider,
                    src=str(src), dst=str(dest))
        return {"adopted": True, "reason": "adopted the existing shared sign-in",
                "home": str(dest)}
    except OSError as exc:  # noqa: PERF203 — report, never break provisioning
        logger.warning("agy_identity_adopt_failed", provider=provider,
                       error=str(exc))
        return {"adopted": False, "reason": f"adoption failed: {exc}",
                "home": str(dest)}


def _has_token(home: Path) -> bool:
    """Does this HOME hold an agy OAuth token?

    Checked by path, not by calling the binary: provisioning must stay cheap and
    must not spend a network round-trip on every provider create.
    """
    t = home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    try:
        return t.is_file() and t.stat().st_size > 0
    except OSError:
        return False


def sign_out(provider: str) -> dict:
    """Remove ONLY this provider's Google token, keeping its binary.

    Distinct from :func:`remove_identity`, which deletes the whole per-provider
    directory: signing out must leave a usable ``agy`` behind so signing in
    again is one round-trip rather than a 280 MB re-provision. The shared v1
    HOME is never touched, so signing out ``gemini-sub2`` cannot sign out
    ``gemini-sub``.
    """
    if not provider or provider == "shared":
        return {"ok": False, "error": "a shared identity cannot be signed out here"}
    token = home_for(provider) / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    removed = False
    try:
        if token.is_file():
            token.unlink()
            removed = True
    except OSError as exc:
        logger.warning("agy_sign_out_failed", provider=provider, error=str(exc))
        return {"ok": False, "error": f"could not remove the token: {exc}"}
    # ``signed_in_for`` below is NOT cached for a per-provider identity (it runs
    # this provider's own ``agy models`` each time), so deleting the token is
    # enough for the next status read to answer correctly. Only the legacy
    # shared path in ``agy_cli.signed_in`` caches, and that path cannot be
    # signed out here.
    #
    # Login state is per provider; a pending session would otherwise keep
    # offering a URL for an account the operator just abandoned.
    try:
        from .. import agy_login
        agy_login.manager_for(provider).cancel("signed out from the UI")
    except Exception:  # noqa: BLE001 — cancellation is best-effort
        pass
    logger.info("agy_signed_out", provider=provider, token_removed=removed)
    return {"ok": True, "provider": provider, "token_removed": removed,
            "home": str(home_for(provider))}


def remove_identity(provider: str) -> dict:
    """Delete this provider's binary AND its credential HOME.

    The shared layout is never touched: uninstalling ``gemini-sub2`` must not
    sign out ``gemini-sub``. Returns what was removed, agy_cli-style.
    """
    if not provider or provider == "shared":
        return agy_cli.uninstall()
    root = identity_root(provider)
    removed: list[str] = []
    if root.is_dir():
        shutil.rmtree(root, ignore_errors=True)
        removed.append(str(root))
    logger.info("agy_identity_removed", provider=provider, removed=removed)
    return {"removed": removed, "leftovers": []}


def status_for(provider: str) -> dict:
    """Tool status for this provider's own binary (never the shared one)."""
    if not provider or provider == "shared":
        return agy_cli.status().as_dict()
    tdir = tools_dir_for(provider)
    st = agy_cli.status(tdir).as_dict()
    st["identity"] = provider
    return st


def signed_in_for(provider: str, timeout_s: int = 30, force: bool = False) -> bool:
    """Does THIS provider's token authorize a Google call?"""
    if not provider or provider == "shared":
        return agy_cli.signed_in(timeout_s=timeout_s, force=force)
    tdir = tools_dir_for(provider)
    binary = tdir / "agy"
    if not binary.exists():
        return False
    import subprocess
    try:
        proc = subprocess.run(  # noqa: S603 — fixed argv from our own tools module
            [str(binary), "models"], env=child_env_for(provider), timeout=timeout_s,
            capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def models_for(provider: str, timeout_s: int = 30) -> Optional[list[dict]]:
    """The live model catalog THIS provider's account can see.

    Parsed from ``agy models`` (``id\\tHuman Name`` per line). Returns None when
    the binary is absent, the provider is signed out, or the output does not
    parse — the caller falls back rather than inventing a catalog.
    """
    if not provider or provider == "shared":
        return None  # the shared path has no Discover contract yet
    tdir = tools_dir_for(provider)
    binary = tdir / "agy"
    if not binary.exists():
        return None
    import subprocess
    try:
        proc = subprocess.run(  # noqa: S603
            [str(binary), "models"], env=child_env_for(provider), timeout=timeout_s,
            capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    out: list[dict] = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if "\t" not in line:
            continue
        parts = line.split("\t", 1)
        entry = {"id": parts[0].strip()}
        if len(parts) > 1 and parts[1].strip():
            entry["name"] = parts[1].strip()
        out.append(entry)
    return out or None
