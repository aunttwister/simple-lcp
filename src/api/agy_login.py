"""Drive ``agy acp --login`` from the server, so sign-in happens at enable time.

Why this module exists: the Gemini plugin needs a Google sign-in that is
interactive — and the only thing the binary offers a headless caller is
``agy acp --login``, which PRINTS a Google authorize URL and then READS the
authorization code (or the full redirect URL) from stdin:

    Open this link in a browser to log in with Google:
      https://accounts.google.com/o/oauth2/auth?...
    Then paste the authorization code, or the full URL of the page you land on, and press Enter:

ACP ``authenticate`` is not an alternative — the server measured it answering
"No browser is available here (no graphical display is available to open a
browser)". So the flow the Settings card drives is:

    enable gemini -> install agy -> start() -> card shows the URL
    operator opens it, pastes the code -> submit(code) -> verify -> done

Success is never taken from the CLI's word: after the process exits the token
is proven by running ``agy models`` (exit 0 = the stored token works; signed
out it fails with "Please sign in"). One session at a time; a session dies at
its deadline and is killed outright when the plugin is switched off.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

URL_RE = re.compile(r"https://\S*accounts\.google\.com/o/oauth2/auth\S+")

#: The authorize step is a human-sized wait, not a machine one.
SESSION_TTL_S = 600

_LOGIN_LOCK = threading.Lock()


class AgyLoginError(RuntimeError):
    """The login session could not be started or completed."""


@dataclass
class LoginState:
    state: str = "idle"          # idle | pending | submitting | done | failed
    url: str = ""
    detail: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    #: WHICH provider identity this login belongs to. Empty = the shared v1
    #: identity. A login session is per-provider state since 75077aa's
    #: per-provider credential work: two Gemini subscriptions sign in
    #: independently, so "the pending login" is always "the pending login OF a
    #: provider" and the card must never show one under the other's row.
    provider: str = ""
    _proc: Optional[subprocess.Popen] = field(default=None, repr=False)

    def as_dict(self) -> dict:
        return {
            "state": self.state,
            "url": self.url,
            "detail": self.detail,
            "started_at": self.started_at,
            "expires_at": (self.started_at + SESSION_TTL_S) if self.state == "pending" else None,
            "provider": self.provider,
        }


def _load_login_script_path() -> list[str]:
    return ["agy", "acp", "--login"]


class LoginManager:
    """One pending ``agy acp --login`` at a time, on the shared credential HOME."""

    def __init__(self, tools_module: Any = None, provider: str = ""):
        # ``tools_module`` is for tests only. Production resolves the real
        # agy_cli lazily on first use: a module-level singleton constructed at
        # import time must not capture a half-initialized dependency — the
        # first live toggle crashed with "'NoneType' object has no attribute
        # 'status'" because the singleton held _tools=None.
        #
        # ``provider`` scopes this manager to one credential identity. Empty =
        # the shared v1 identity (one Google account per container), which is
        # what every pre-isolation deployment keeps using.
        self._injected = tools_module
        self._state = LoginState(provider=provider)
        self.provider = provider

    @property
    def _tools(self):
        if self._injected is not None:
            return self._injected
        from .tools import agy_cli  # lazy: the singleton outlives import order
        return agy_cli

    # ── status ──────────────────────────────────────────────────────────
    def _expired(self) -> bool:
        s = self._state
        return s.state == "pending" and s._proc is not None and (
            time.time() - s.started_at > SESSION_TTL_S
        )

    def status(self) -> dict:
        with _LOGIN_LOCK:
            if self._expired():
                self.cancel("expired after %ss" % SESSION_TTL_S)
            s = self._state
            out = s.as_dict()
            if s.state == "pending" and s._proc is not None and s._proc.poll() is not None:
                out["state"] = "failed"
                out["detail"] = "the login process exited before a code was submitted"
            return out

    # ── identity ────────────────────────────────────────────────────────
    def _identity_env(self, tools: Any) -> dict:
        """The env the login CLI runs under: THIS provider's HOME and binary dir.

        The token the helper writes lands in this provider's credential HOME, so
        a login can never bleed into another provider's identity — which is the
        whole point of per-provider subscriptions.
        """
        if not self.provider:
            return tools.child_env()
        from .tools import agy_identity
        return agy_identity.child_env_for(self.provider)

    def _identity_signed_in(self, tools: Any, timeout_s: int = 60) -> bool:
        """Prove THIS provider's token works — never another provider's."""
        if not self.provider:
            return tools.signed_in(timeout_s=timeout_s)
        from .tools import agy_identity
        return agy_identity.signed_in_for(self.provider, timeout_s=timeout_s)

    def _identity_login_argv(self) -> list[str]:
        """The login argv: THIS provider's binary when an identity is named.

        PATH inside ``_identity_env`` already prefers the provider's binary dir,
        but argv is pinned explicitly so the shared binary can never be run by
        mistake against another provider's credential HOME.
        """
        argv = _load_login_script_path()
        if self.provider:
            from .tools import agy_identity
            argv = [str(agy_identity.tools_dir_for(self.provider) / "agy")] + argv[1:]
        return argv

    def _identity_status(self, tools: Any):
        """Install status of THIS provider's binary (never the shared one)."""
        if not self.provider:
            return tools.status()
        from .tools import agy_identity
        from .tools.agy_cli import ToolStatus
        st = agy_identity.status_for(self.provider)
        return ToolStatus(**{k: st.get(k) for k in
                             ("name", "installed", "path", "version", "detail")})

    # ── lifecycle ───────────────────────────────────────────────────────
    def start(self, force: bool = False) -> dict:
        """Spawn the login process and return the authorize URL.

        Idempotent: an already-pending session is returned as-is (and the card
        re-shows its URL). ``force`` abandons a pending session first.
        """
        tools = self._tools
        with _LOGIN_LOCK:
            if self._expired():
                self.cancel("expired after %ss" % SESSION_TTL_S)
            s = self._state
            if s.state == "pending" and s._proc is not None and s._proc.poll() is None:
                if not force:
                    return s.as_dict()
                self._kill()

            if s.state == "done":
                # Signed in already; a re-login is a deliberate re-auth.
                if not force:
                    return s.as_dict()

            status = self._identity_status(tools)
            if not status.installed:
                raise AgyLoginError(
                    "agy is not installed for this provider — enable the gemini plugin first"
                )

            proc = subprocess.Popen(  # noqa: S603 — fixed argv from our own tools module
                self._identity_login_argv(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=self._identity_env(tools),
            )
            self._state = LoginState(state="pending", started_at=time.time(), _proc=proc)

            url_box: list[str] = []
            lines_box: list[str] = []

            def read_out():
                assert proc.stdout is not None
                for line in proc.stdout:
                    line = line.rstrip()
                    lines_box.append(line)
                    m = URL_RE.search(line)
                    if m and not url_box:
                        url_box.append(m.group(0))

            threading.Thread(target=read_out, daemon=True).start()

            deadline = time.time() + 20
            while time.time() < deadline and not url_box:
                if proc.poll() is not None:
                    break
                time.sleep(0.2)

            if not url_box:
                tail = "\n".join(lines_box[-6:])
                self._state = LoginState(state="failed", finished_at=time.time(),
                                         detail="no authorize URL appeared" + (f": {tail}" if tail else ""))
                raise AgyLoginError(self._state.detail)

            self._state.url = url_box[0]
            return self._state.as_dict()

    def submit(self, code: str) -> dict:
        """Feed the pasted code (or full redirect URL) to the waiting CLI."""
        tools = self._tools
        with _LOGIN_LOCK:
            s = self._state
            if s.state == "done":
                return {"state": "done", "detail": "already signed in"}
            if s.state != "pending" or s._proc is None or s._proc.poll() is not None:
                raise AgyLoginError(
                    "no login is waiting for a code — start the sign-in again"
                )
            code = (code or "").strip()
            if not code:
                raise AgyLoginError("empty code")
            s.state = "submitting"

        proc = self._state._proc
        assert proc is not None and proc.stdin is not None
        try:
            proc.stdin.write(code + "\n")
            proc.stdin.flush()
        except (OSError, ValueError) as exc:
            self._state.state = "failed"
            self._state.detail = f"could not hand the code to the CLI: {exc}"
            raise AgyLoginError(self._state.detail) from exc

        try:
            rc = proc.wait(timeout=120)
        except subprocess.TimeoutExpired:
            self._kill()
            self._state.state = "failed"
            self._state.detail = "the CLI did not finish after the code was submitted"
            raise AgyLoginError(self._state.detail)

        # Success is PROVEN, not assumed: the stored token has to actually work.
        verified = self._identity_signed_in(tools, timeout_s=60)
        self._state.finished_at = time.time()
        if rc == 0 and verified:
            self._state.state = "done"
            self._state.detail = ""
        else:
            self._state.state = "failed"
            self._state.detail = (
                f"the CLI exited {rc} and the token did not verify"
                if rc != 0 else "the token did not verify — sign in again"
            )
        return {"state": self._state.state, "detail": self._state.detail}

    def cancel(self, why: str = "cancelled") -> dict:
        """Abandon the sign-in and go back to IDLE, not to a failed state.

        ``failed`` renders as "still working" with the previous authorize URL on
        screen (measured on prod: pressing Cancel left the Google link and the
        code box visible, so the panel looked stuck mid sign-in). A cancelled
        sign-in is not an error the operator has to act on — it is nothing.
        """
        s = self._state
        self._kill()
        if s.state not in ("idle", "done"):
            s.state = "idle"
            s.detail = why
            s.url = ""
            s.finished_at = time.time()
        return {"state": s.state, "detail": s.detail}

    def _kill(self) -> None:
        proc = self._state._proc
        if proc is None:
            return
        try:
            proc.kill()
        except OSError:
            pass
        self._state._proc = None

    def reset(self) -> None:
        """Forget a completed session (used when the plugin is disabled)."""
        self._kill()
        self._state = LoginState()


#: Process-wide manager. One login at a time is the contract the card uses.
manager = LoginManager()

#: Per-provider managers. The shared `manager` stays for the v1 identity and
#: for callers that do not name a provider; a named provider always gets its
#: own LoginManager so two subscriptions can hold independent sessions.
_managers: dict = {}
_MANAGERS_LOCK = threading.Lock()


def manager_for(provider: str = "") -> "LoginManager":
    """The login manager for ONE provider identity (empty = shared)."""
    if not provider or provider == "shared":
        return manager
    with _MANAGERS_LOCK:
        m = _managers.get(provider)
        if m is None:
            m = LoginManager(provider=provider)
            _managers[provider] = m
        return m


def drop_manager(provider: str) -> None:
    """Forget a provider's manager (called when its identity is removed)."""
    with _MANAGERS_LOCK:
        m = _managers.pop(provider, None)
    if m is not None:
        m.reset()
