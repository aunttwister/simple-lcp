"""Device-code sign-in driver for OpenAI's codex CLI.

``codex login --device-auth`` prints an authorize URL and a one-time code and
then polls OpenAI itself until the operator approves in a browser. LCP never
performs the login: it spawns the vendor's command under the provider's
CODEX_HOME, reads the URL + code off its stdout and hands them to the operator.

There is no code to submit back to the CLI (unlike the Gemini copy/paste
flow), so ``submit()`` only records that the operator says it is done and
reports the truth — the login completes when the process exits 0 and
``codex login status`` says signed in.
"""

from __future__ import annotations

import os
import queue
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from .logging_config import get_logger
from .tools import codex_cli, codex_identity

logger = get_logger("lcp.codex_login")

#: Device codes are short-lived on the vendor side (the banner says 15 min);
#: reap our own session a little before that.
SESSION_TTL_S = 900
_LOCK = threading.RLock()

#: The CLI styles its banner with ANSI colours even on a pipe; strip
#: them before matching or the escapes end up glued to the code.
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_URL_RE = re.compile(r"https://\S*openai\.com/codex/device\S*")
#: Real codes are NOT always 4-4: codex-cli 0.179.0 printed "BK05-IXXWQ"
#: (4-5) on 2026-12-20. Accept any two short alphanumeric groups.
_CODE_RE = re.compile(r"\b([A-Z0-9]{4,8}-[A-Z0-9]{4,8})\b")


class CodexLoginError(RuntimeError):
    """The login flow cannot be started or answered."""


@dataclass
class LoginState:
    provider: str = ""
    state: str = "idle"          # idle | pending | done | failed | cancelled
    url: str = ""
    code: str = ""
    detail: str = ""
    exit_code: Optional[int] = None
    started_at: float = 0.0
    finished_at: float = 0.0
    expires_at: float = 0.0
    _proc: Any = None

    def as_dict(self) -> dict:
        return {
            "provider": self.provider,
            "state": self.state,
            "status": self.state,
            "url": self.url,
            "code": self.code,
            "detail": self.detail,
            "exit_code": self.exit_code,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "expires_at": self.expires_at,
        }


class CodexLoginManager:
    """One login session per provider name."""

    def __init__(self, provider: str):
        self.provider = provider
        self._state = LoginState(provider=provider)
        self._buf = ""

    # ── internals ───────────────────────────────────────────────────────
    def _expired(self) -> bool:
        s = self._state
        return bool(s.expires_at and time.time() > s.expires_at)

    def _kill(self) -> None:
        proc = self._state._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001 — best-effort reap
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        self._state._proc = None

    def _read_banner(self, proc: subprocess.Popen) -> None:
        """Read stdout lines until URL + code are parsed (or the process ends).

        A blocking ``readline()`` on a quiet child (the CLI prints its banner
        and then WAITS for the browser) never returns, so the deadline could
        not fire: pump stdout on a reader thread and wait on a queue instead.
        """
        q: "queue.Queue[str]" = queue.Queue()

        def _pump() -> None:
            try:
                stream = proc.stdout
                if stream is None:
                    return
                for line in stream:
                    q.put(line)
            except Exception:  # noqa: BLE001 — EOF on a reaped child
                pass
            finally:
                q.put("")

        threading.Thread(target=_pump, name=f"codex-login-io-{self.provider}",
                         daemon=True).start()
        deadline = time.time() + 60
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            try:
                line = q.get(timeout=min(remaining, 1.0))
            except queue.Empty:
                if proc.poll() is not None and q.empty():
                    break
                continue
            if line == "":
                break
            self._buf += line
            clean = _ANSI_RE.sub("", self._buf)
            m = _URL_RE.search(clean)
            if m:
                self._state.url = m.group(0)
            m2 = _CODE_RE.search(clean)
            if m2:
                self._state.code = m2.group(1)
            if self._state.url and self._state.code:
                return
        if not self._state.url:
            self._state.detail = (
                "codex login did not print an authorize URL: "
                + (self._buf or "").strip()[-300:]
            )

    def _wait_for_exit(self, proc: subprocess.Popen) -> None:
        """Approval completes when the CLI exits 0 with a usable sign-in."""
        rc = proc.wait()
        with _LOCK:
            if self._state.state != "pending":
                # cancel() already settled this session (and killed the child):
                # a SIGTERM exit must not resurrect it as "failed".
                return
            self._state.exit_code = rc
            self._state.finished_at = time.time()
            if rc == 0 and codex_identity.signed_in(self.provider, force=True):
                self._state.state = "done"
                self._state.detail = "signed in with ChatGPT"
                logger.info("codex_login_done", provider=self.provider)
            else:
                self._state.state = "failed"
                tail = (self._buf or "").strip()[-300:]
                self._state.detail = (
                    "codex login failed (rc=%s)%s" % (rc, (": " + tail) if tail else "")
                )
                logger.warning("codex_login_failed", provider=self.provider, rc=rc)

    # ── public API (same shape as agy_login.LoginManager) ───────────────
    def status(self) -> dict:
        with _LOCK:
            if self._expired() and self._state.state == "pending":
                self.cancel("expired after %ss" % SESSION_TTL_S)
            s = self._state
            if s.state == "pending" and s._proc is not None and s._proc.poll() is not None:
                out = s.as_dict()
                out["state"] = "done" if s.exit_code == 0 else "failed"
                return out
            return s.as_dict()

    def start(self, force: bool = False) -> dict:
        """Spawn ``codex login --device-auth`` and return the URL + code."""
        with _LOCK:
            s = self._state
            if self._expired() and s.state == "pending":
                self.cancel("expired after %ss" % SESSION_TTL_S)
            if s.state == "pending" and s._proc is not None and s._proc.poll() is None:
                if not force:
                    return s.as_dict()
                self._kill()

            st = codex_identity.ensure_binary(self.provider)
            if not st.get("installed"):
                raise CodexLoginError(
                    "the codex binary is not installed — enable the chatgpt "
                    "plugin in Settings first"
                )
            if st.get("is_signed_in") and not force:
                self._state = LoginState(
                    provider=self.provider, state="done",
                    detail="already signed in with ChatGPT",
                    started_at=time.time(), finished_at=time.time(),
                )
                return self._state.as_dict()

            binary = codex_cli.binary_path()
            env = codex_identity.child_env_for(self.provider)
            # The vendor binary would create its home, but the directory must
            # exist before the spawn so a failed/early exit cannot land a
            # credential path outside the provider's own home.
            try:
                codex_identity.home_for(self.provider).mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise CodexLoginError(f"could not prepare codex home: {exc}") from exc
            try:
                proc = subprocess.Popen(  # noqa: S603 — fixed argv, no shell
                    [str(binary), "login", "--device-auth"],
                    env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, text=True, bufsize=1,
                )
            except OSError as exc:
                raise CodexLoginError(f"could not start codex login: {exc}") from exc

            self._buf = ""
            self._state = LoginState(
                provider=self.provider, state="pending", started_at=time.time(),
                expires_at=time.time() + SESSION_TTL_S, _proc=proc,
            )
            self._read_banner(proc)
            if not self._state.code:
                self._kill()
                raise CodexLoginError(
                    "codex login printed no device code"
                    + (": " + self._buf.strip()[-200:] if self._buf else "")
                )
            threading.Thread(
                target=self._wait_for_exit, args=(proc,),
                name=f"codex-login-{self.provider}", daemon=True,
            ).start()
            logger.info("codex_login_started", provider=self.provider)
            return self._state.as_dict()

    def submit(self, code: str = "") -> dict:
        """The device flow polls OpenAI by itself; record the operator's word."""
        with _LOCK:
            s = self._state
            if s.state != "pending":
                raise CodexLoginError(
                    f"no sign-in is pending (state={s.state!r})"
                )
            return {
                **s.as_dict(),
                "detail": ("code %s is approved in the browser — waiting for "
                           "OpenAI to confirm" % s.code),
                "accepted": "pending",
            }

    def cancel(self, reason: str = "cancelled by operator") -> dict:
        with _LOCK:
            s = self._state
            if s.state == "pending":
                self._kill()
                s.state = "cancelled"
                s.detail = reason
                s.finished_at = time.time()
                logger.info("codex_login_cancelled", provider=self.provider,
                            reason=reason)
            return s.as_dict()

    def reset(self) -> dict:
        with _LOCK:
            self._kill()
            self._state = LoginState(provider=self.provider)
            return self._state.as_dict()


_MANAGERS: dict[str, CodexLoginManager] = {}


def cancel_all(reason: str = "plugin disabled") -> list[str]:
    """Cancel every pending per-provider sign-in session (plugin disable)."""
    with _LOCK:
        names = list(_MANAGERS)
        for mgr in list(_MANAGERS.values()):
            mgr.cancel(reason)
        _MANAGERS.clear()
    return names


def manager_for(provider: str = "") -> CodexLoginManager:
    key = provider or "shared"
    with _LOCK:
        if key not in _MANAGERS:
            _MANAGERS[key] = CodexLoginManager(provider)
        return _MANAGERS[key]


def drop_manager(provider: str) -> None:
    with _LOCK:
        m = _MANAGERS.pop(provider, None)
        if m is not None:
            m.reset()


manager = manager_for("")
