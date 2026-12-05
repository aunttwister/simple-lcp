"""Install and remove the Antigravity CLI (``agy``) inside the container.

The Gemini subscription plugin drives ``agy`` as a subprocess. That binary is
280 MB and most deployments never touch it, so it is not baked into the image:
it is provisioned when the Gemini plugin is turned on and deleted when it is
turned off.

Location matters. The binary lands under the data volume
(``LCP_TOOLS_DIR``, default ``/app/data/tools/bin``) — not ``/usr/local/bin`` —
so a container rebuild does not silently drop it, and a toggle off really does
remove it from the deployment. Credential state is purged with it: an off
switch must not leave a Google token behind in a container nobody is watching.

The installer itself is Google's own bootstrap script, fetched at run time and
executed with a throwaway HOME so it cannot rewrite shell profiles.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from datetime import datetime, timezone
import tempfile
import threading
import time
import urllib.request
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Optional

from ..logging_config import get_logger

#: structlog, NOT stdlib logging: every install/uninstall step must land in
#: ``docker logs`` as JSON with its numbers attached. The previous stdlib
#: ``logging.getLogger(__name__).info(..., extra={...})`` rendered NOTHING —
#: structlog drops stdlib ``extra`` — which is why an operator watching the
#: container log saw a 13-second gap and had to take the UI's word for it.
logger = get_logger("lcp.tools.agy")

INSTALLER_URL = "https://antigravity.google/cli/install.sh"

#: Where the binary lives. Under the data volume so it survives a rebuild and
#: can be removed by an operator without touching the image.
TOOLS_DIR = Path(os.environ.get("LCP_TOOLS_DIR", "/app/data/tools/bin"))

#: Where agy keeps its token profile, in the order it has been observed to use.
CREDENTIAL_PATHS = (
    ".antigravity",
    ".config/antigravity",
    ".gemini",
)

_INSTALL_LOCK = threading.Lock()


class AgyToolError(RuntimeError):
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


def binary_path(tools_dir: Optional[Path] = None) -> Path:
    return Path(tools_dir or TOOLS_DIR) / "agy"


def home_dir(tools_dir: Optional[Path] = None) -> Path:
    """Credential HOME for agy, kept inside the tools dir so it is disposable."""
    return Path(tools_dir or TOOLS_DIR).parent / "home"


def _run(cmd: list[str], env: dict, timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603 — fixed argv, no shell
        cmd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _download(url: str, dest: Path) -> None:
    with urllib.request.urlopen(url, timeout=120) as resp:  # noqa: S310 — fixed https URL
        dest.write_bytes(resp.read())


def version(tools_dir: Optional[Path] = None) -> Optional[str]:
    """Return the installed version string, or None when it cannot be run."""
    binary = binary_path(tools_dir)
    if not binary.exists():
        return None
    try:
        proc = _run([str(binary), "--version"], env=_child_env(tools_dir), timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    out = (proc.stdout or proc.stderr or "").strip().splitlines()
    return out[0].strip() if out else ""


def _child_env(tools_dir: Optional[Path] = None) -> dict:
    env = dict(os.environ)
    env["HOME"] = str(home_dir(tools_dir))
    env["PATH"] = f"{binary_path(tools_dir).parent}:{env.get('PATH', '')}"
    # No keyring exists in the container, so token storage must be forced to
    # files — this is the flag that makes a sign-in done by one process visible
    # to every other (the login helper writes it, the ACP turn reads it).
    env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    return env


def child_env(tools_dir: Optional[Path] = None) -> dict:
    """Public env for spawning agy: credential HOME + binary dir on PATH.

    This is the SAME environment the ACP client must launch agy with, so the
    sign-in state the operator created is the sign-in state the turn uses.
    """
    return _child_env(tools_dir)


#: Negative cache for the signed-in probe: it runs ``agy models``, a network
#: call, so the card's polling must not trigger it every second.
_SIGNED_IN_CACHE: dict = {"checked_at": 0.0, "value": False}
_SIGNED_IN_TTL_S = 60.0


def signed_in(tools_dir: Optional[Path] = None, timeout_s: int = 30,
              force: bool = False) -> bool:
    """Does the stored credential actually authorize a Google call?

    ``agy models`` is the cheapest command that proves it: signed out it exits
    non-zero with "Please sign in"; signed in it lists models. The answer is
    cached briefly because it costs a network round-trip.
    """
    import time as _time
    now = _time.time()
    if (not force and _SIGNED_IN_CACHE["value"]
            and now - _SIGNED_IN_CACHE["checked_at"] < _SIGNED_IN_TTL_S):
        return True
    binary = binary_path(tools_dir)
    if not binary.exists():
        _SIGNED_IN_CACHE.update(checked_at=now, value=False)
        return False
    try:
        proc = _run([str(binary), "models"], env=_child_env(tools_dir), timeout=timeout_s)
    except (OSError, subprocess.SubprocessError):
        _SIGNED_IN_CACHE.update(checked_at=now, value=False)
        return False
    ok = proc.returncode == 0 and "sign in" not in (proc.stdout or "").lower()
    _SIGNED_IN_CACHE.update(checked_at=now, value=ok)
    logger.info("agy_signed_in_probe", result=ok, exit_code=proc.returncode)
    return ok


def status(tools_dir: Optional[Path] = None) -> ToolStatus:
    binary = binary_path(tools_dir)
    installed = binary.exists() and os.access(binary, os.X_OK)
    ver = version(tools_dir) if installed else None
    return ToolStatus(
        name="agy",
        installed=bool(installed and ver is not None),
        path=str(binary),
        version=ver,
        detail="" if installed else "not installed",
    )


#: A normalised view of one quota bucket from ``agy usage``. ``used_pct`` is
#: ``(1 - remainingFraction) * 100`` — the honest "percent of the window used",
#: matching the shape commandcode/opencode present. ``window`` is ``"5h"`` or
#: ``"weekly"``. Either value may be None when the field is absent/failed.
def _bucket_used_pct(bucket: dict) -> Optional[float]:
    """``used%`` from a quota bucket, handling both JSON field spellings."""
    sellar = bucket.get("remainingFraction")
    if sellar is None:
        sellar = bucket.get("remaining_fraction")
    frac = _coerce_float(sellar)
    if frac is None:
        return None
    frac = min(max(frac, 0.0), 1.0)
    return round((1.0 - frac) * 100.0, 1)


def _coerce_float(value: Any) -> Optional[float]:
    """Return value as float, or None when it is missing/not numeric."""
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f


def _bucket_window(bucket: dict) -> Optional[str]:
    """Normalise the window identifier: '5h' | 'weekly' | None."""
    raw = str(
        bucket.get("window")
        or bucket.get("pool") or bucket.get("id") or bucket.get("display_name") or ""
    ).lower()
    if "week" in raw:
        return "weekly"
    if any(k in raw for k in ("5h", "five", "5-hour", "five-hour", "hourly")):
        return "5h"
    return None


def _bucket_reset(bucket: dict) -> Optional[str]:
    """Reset timestamp (ISO), from either field spelling."""
    val = bucket.get("resetTime") or bucket.get("reset_at")
    if isinstance(val, str) and val:
        # ``agy`` may hand back epoch seconds as a bare number string.
        if val.replace(".", "").isdigit() and len(val) < 16:
            try:
                secs = float(val)
                val = datetime.fromtimestamp(secs, tz=timezone.utc).isoformat()
            except (ValueError, OSError):
                pass
        return val
    return None


def usage_snapshot(tools_dir: Optional[Path] = None, timeout: int = 60) -> Optional[dict]:
    """Fetch the account's model-quota snapshot (``agy usage --json``).

    CLI 1.5.22+ exposes ``agy usage``; on older binaries (e.g. the 1.5.21
    currently provisioned) the subcommand does not exist and this returns
    ``None`` — the caller degrades to the ledger-only card, which is the honest
    answer until the binary is upgraded. The command checks quota WITHOUT
    starting a conversation, so it neither spends quota nor writes a stray chat.

    The JSON shape is not contractual across versions, so the parser is
    defensive (camelCase + snake_case field spellings) and never raises — a
    malformed response becomes ``None`` rather than an exception.
    """
    binary = binary_path(tools_dir)
    if not binary.exists():
        return None
    try:
        for args in (
            [str(binary), "usage", "--json"],
            # Fall back to the text form if a version rejects --json.
            [str(binary), "usage"],
        ):
            proc = _run(args, env=_child_env(tools_dir), timeout=timeout)
            if proc.returncode != 0:
                # Failed because the subcommand is unknown → not supported.
                if "unexpected argument" in (proc.stderr or ""):
                    return None
                continue
            out = (proc.stdout or proc.stderr or "").strip()
            if not out:
                continue
            payload = _parse_usage_text(out)
            if payload is not None:
                return payload
            break
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _parse_usage_text(text: str) -> Optional[dict]:
    """Normalise raw ``agy usage`` output (JSON or text-ish) into the card shape.

    Returns None when no quota buckets could be recognised (wrong version,
    signed-out, or an unrecognised layout).
    """
    import json
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            return None
        buckets = _extract_buckets(data)
        if not buckets:
            return None
        groups = []
        for b in buckets:
            used = _bucket_used_pct(b)
            if used is None:
                continue
            w = _bucket_window(b)
            groups.append({
                "window": w or "unknown",
                "used_pct": used,
                "remaining_pct": round(100.0 - used, 1) if used is not None else None,
                "reset_at": _bucket_reset(b),
                "name": str(b.get("pool_display_name") or b.get("display_name")
                            or b.get("modelId") or b.get("id") or "quota"),
            })
        if not groups:
            return None
        five = next((g for g in groups if g["window"] == "5h"), None)
        weekly = next((g for g in groups if g["window"] == "weekly"), None)
        return {
            "source": "agy usage",
            "five_hour_pct": five["used_pct"] if five else None,
            "weekly_pct": weekly["used_pct"] if weekly else None,
            "five_hour_reset_at": five["reset_at"] if five else None,
            "weekly_reset_at": weekly["reset_at"] if weekly else None,
            "groups": groups,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }
    # Not JSON (e.g. --json unsupported and text returned): no reliable parse.
    return None


def _extract_buckets(data: Any) -> list:
    """Walk a parsed ``agy usage`` response for a list of quota buckets.

    Accommodates the shapes seen across versions: a top-level ``buckets``
    list, a ``{quota: {buckets: [...]}}`` nesting, or a list under ``groups``/
    ``quotas``. Returns [] when none found.
    """
    if isinstance(data, list):
        return [b for b in data if isinstance(b, dict)]
    if not isinstance(data, dict):
        return []
    for key in ("buckets", "groups", "quotas", "pools"):
        val = data.get(key)
        if isinstance(val, list):
            got = [b for b in val if isinstance(b, dict)]
            if got:
                return got
    for val in data.values():
        got = _extract_buckets(val)
        if got:
            return got
    return []


def install(tools_dir: Optional[Path] = None, timeout: int = 900) -> ToolStatus:
    """Provision agy. Idempotent: an already-working binary is left alone.

    Every step is logged as a structlog event so ``docker logs lcp`` shows the
    install happening — ``agy_install_start`` / ``agy_install_done`` with the
    version and wall time, or ``agy_install_failed`` with the reason.
    """
    target = Path(tools_dir or TOOLS_DIR)
    with _INSTALL_LOCK:
        current = status(target)
        if current.installed:
            logger.info("agy_install_skipped", reason="already installed",
                        version=current.version, path=current.path)
            return current

        target.mkdir(parents=True, exist_ok=True)
        home_dir(target).mkdir(parents=True, exist_ok=True)

        logger.info("agy_install_start", destination=str(binary_path(target)))
        t0 = time.time()
        tmp = Path(tempfile.mkdtemp(prefix="agy-install-"))
        script = tmp / "install.sh"
        try:
            _download(INSTALLER_URL, script)
        except Exception as exc:  # noqa: BLE001 — network failure is reported, not retried blindly
            shutil.rmtree(tmp, ignore_errors=True)
            logger.info("agy_install_failed", step="download",
                        seconds=round(time.time() - t0, 1), error=str(exc))
            raise AgyToolError(f"could not download the Antigravity CLI installer: {exc}") from exc
        logger.info("agy_install_download_done", seconds=round(time.time() - t0, 1))

        env = _child_env(target)
        env["HOME"] = str(home_dir(target))
        try:
            proc = _run(["bash", str(script), "-d", str(target)], env=env, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            logger.info("agy_install_failed", step="installer",
                        seconds=round(time.time() - t0, 1), error=f"timed out after {timeout}s")
            raise AgyToolError(f"agy install timed out after {timeout}s") from exc
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip()[-800:]
            logger.info("agy_install_failed", step="installer",
                        seconds=round(time.time() - t0, 1),
                        exit_code=proc.returncode, tail=tail[-300:])
            raise AgyToolError(f"agy installer failed (exit {proc.returncode}): {tail}")

        after = status(target)
        if not after.installed:
            logger.info("agy_install_failed", step="verify",
                        seconds=round(time.time() - t0, 1),
                        error=f"binary does not run at {after.path}")
            raise AgyToolError(
                "agy installer reported success but the binary does not run — "
                f"path {after.path}"
            )
        logger.info("agy_install_done", version=after.version,
                    seconds=round(time.time() - t0, 1), path=after.path)
        return after


def uninstall(tools_dir: Optional[Path] = None) -> dict:
    """Remove the binary and every credential path agy could have written.

    Returns what was actually removed so the caller can report it rather than
    claim a clean uninstall it did not perform.
    """
    target = Path(tools_dir or TOOLS_DIR)
    removed: list[str] = []
    logger.info("agy_uninstall_start")

    binary = binary_path(target)
    if binary.exists():
        binary.unlink()
        removed.append(str(binary))

    home = home_dir(target)
    for rel in CREDENTIAL_PATHS:
        path = home / rel
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
            removed.append(str(path))
        elif path.exists():
            path.unlink()
            removed.append(str(path))

    # A binary left in the image or a stray PATH entry would defeat the
    # toggle, so report it instead of pretending the container is clean.
    leftovers = [p for p in ("/usr/local/bin/agy", "/root/.local/bin/agy") if Path(p).exists()]
    logger.info("agy_uninstall_done", removed=removed, leftovers=leftovers)
    return {"removed": removed, "leftovers": leftovers}
