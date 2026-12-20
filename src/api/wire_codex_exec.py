"""Codex exec wire — LCP spawns OpenAI's own ``codex exec --json``.

Why a subprocess and not HTTP. A ChatGPT subscription is a SIGN-IN, not an API
key: there is no bearer token LCP is allowed to extract, and OpenAI's terms
forbid reproducing the client's fingerprint. So this wire does what a human
would do — runs the official binary, lets it own the credential store under a
per-provider ``CODEX_HOME``, and reads its documented machine interface:
``codex exec --json`` prints JSONL events, ending in ``turn.completed`` with
measured token usage (``input_tokens`` / ``cached_input_tokens`` /
``output_tokens`` / ``reasoning_output_tokens``).

What this module never does:

  * read, copy or log ``auth.json`` (the binary owns it);
  * accept a proxy or base-URL override — if ``HTTPS_PROXY``/``OPENAI_BASE_URL``
    is set in the environment the wire raises instead of silently routing the
    vendor's own traffic somewhere else;
  * pass tool calls back to the caller: codex runs its own agent loop inside a
    read-only sandbox and this wire returns its final assistant text only.

Same return contract as ``forward_request``: non-streaming returns
``(response_body_dict, 200)``; streaming returns ``(chunk_iterable, 200)``.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Optional

from .logging_config import get_logger
from .refusal import CREDITS_MARKERS, is_auth_prose, is_credits_prose

logger = get_logger("lcp.wire.codex")

CODEX_EXEC_WIRE = "codex_exec"
#: Spellings ``_select_wire_format``/UI accept for this wire.
CODEX_WIRE_ALIASES = ("codex", "codex_exec", "codex-exec")

#: Same header contract as the Gemini subscription wire.
INTERACTIVE_HEADER = "x-lcp-interactive"

#: Environment variables this wire REFUSES to run under. The vendor binary
#: must talk to OpenAI directly; a proxy or a base-URL override set in LCP's
#: environment would silently redirect the vendor's own traffic.
PROXY_ENV_VARS = (
    "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
    "ALL_PROXY", "all_proxy",
    "OPENAI_BASE_URL", "OPENAI_API_BASE", "CODEX_BASE_URL",
)

#: Prompt ceiling handed to ``fit_prompt`` (reused from the Gemini wire: it
#: budgets from the tail so the newest turn survives). Codex has no measured
#: truncation ceiling like agy's 191,587 bytes, so this is a conservative
#: operator-tunable default (``prompt_byte_limit`` on the provider).
CODEX_PROMPT_BYTE_LIMIT = 120_000

#: Codex messages about the plan's own window/throttle — used to classify
#: vendor prose as a rate-limit failure (breaker trips, chain falls over).
_RATE_LIMIT_RE = re.compile(
    r"(rate[\s_-]?limit|usage limit|too many requests|\b429\b|resets? (?:in|at)|quota)",
    re.IGNORECASE,
)
_CREDITS_RE = re.compile(
    r"(insufficient[_ ]quota|insufficient funds|credit balance|out of credits|billing hard limit)",
    re.IGNORECASE,
)


class CodexWireError(RuntimeError):
    """Base class for failures raised by this wire before a response exists."""


class NotInteractiveError(CodexWireError):
    """Caller did not mark a request as human-initiated."""


def assert_interactive(headers: dict, *, enabled: bool = True) -> None:
    """Refuse a request that is not marked human-initiated (when enabled)."""
    if not enabled:
        return
    value = ""
    for key, val in (headers or {}).items():
        if str(key).lower() == INTERACTIVE_HEADER:
            value = str(val).strip().lower()
            break
    if value in ("1", "true", "yes"):
        return
    raise NotInteractiveError(
        "this ChatGPT subscription provider serves interactive turns only — "
        "send X-LCP-Interactive: 1 from a human-driven session, or set "
        "interactive_only=false on the provider"
    )


def refuse_proxy_overrides(env: dict) -> None:
    """Raise when a proxy/base-URL override is present in the spawn env."""
    found = sorted(k for k in PROXY_ENV_VARS if (env or {}).get(k))
    if found:
        raise CodexWireError(
            "the codex_exec wire refuses proxy/base-URL overrides in its "
            f"environment ({', '.join(found)}); the vendor binary must reach "
            "OpenAI directly — unset them or use an HTTP provider"
        )


def _usage_from_event(event: dict) -> dict:
    """Map codex's ``turn.completed.usage`` to OpenAI's usage shape."""
    raw = event.get("usage") or {}
    if not isinstance(raw, dict):
        raw = {}
    prompt = int(raw.get("input_tokens") or 0)
    cached = int(raw.get("cached_input_tokens") or 0)
    completion = int(raw.get("output_tokens") or 0)
    reasoning = int(raw.get("reasoning_output_tokens") or 0)
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        # OpenAI legacy + nested spellings — request_pipeline._CACHE_HIT_FIELDS
        # reads either, so a reported cached count is billed as a cache hit.
        "prompt_cache_hit_tokens": cached,
        "prompt_tokens_details": {"cached_tokens": cached},
        "reasoning_tokens": reasoning,
    }


class _Turn:
    """Result of parsing one ``codex exec --json`` event stream."""

    __slots__ = ("text", "usage", "error", "thread_id", "event_count",
                 "item_emitted")

    def __init__(self) -> None:
        self.text = ""
        self.usage: dict = {
            "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
            "prompt_cache_hit_tokens": 0,
            "prompt_tokens_details": {"cached_tokens": 0},
        }
        self.error: Optional[str] = None
        self.thread_id = ""
        self.event_count = 0
        #: per agent_message item id → text already handed to ``on_text``
        self.item_emitted: dict = {}


def _is_agent_message(item: dict) -> bool:
    """True for the assistant-message item in either vendor spelling.

    codex-cli spells the Rust enum ``agentMessage`` (camelCase over the JSON
    bridge) in some releases and ``agent_message`` in others; both mean the
    same item, and a wrong guess would silently drop every answer.
    """
    kind = str(item.get("type") or "").replace("_", "").replace("-", "").lower()
    return kind == "agentmessage"


def parse_event(line: str, turn: _Turn, on_text=None) -> None:
    """Fold ONE JSONL line of ``codex exec --json`` into ``turn``.

    Raises nothing: a line that is not JSON is ignored (a vendor notice on
    stdout must not kill a healthy turn), and a ``turn.failed``/``error``
    event is recorded in ``turn.error`` for the caller to classify.
    """
    line = (line or "").strip()
    if not line or not line.startswith("{"):
        return
    try:
        ev = json.loads(line)
    except ValueError:
        return
    if not isinstance(ev, dict):
        return
    turn.event_count += 1
    kind = ev.get("type") or ""
    if kind == "thread.started":
        turn.thread_id = ev.get("thread_id") or ev.get("threadId") or ""
        return
    if kind == "item.updated":
        item = ev.get("item") or {}
        if isinstance(item, dict) and _is_agent_message(item):
            # item.updated carries the item's CUMULATIVE text. Emit only the
            # suffix that has not been streamed yet (and never re-emit after a
            # completed item already settled its text).
            item_id = str(item.get("id") or item.get("item_id") or "0")
            new_text = item.get("text") or ""
            if on_text is not None and new_text:
                already = turn.item_emitted.get(item_id, "")
                if new_text.startswith(already):
                    delta = new_text[len(already):]
                else:
                    delta = new_text
                if delta:
                    turn.item_emitted[item_id] = new_text
                    on_text(delta)
        return
    if kind == "item.completed":
        item = ev.get("item") or {}
        if isinstance(item, dict) and _is_agent_message(item):
            piece = item.get("text") or ""
            item_id = str(item.get("id") or item.get("item_id") or "0")
            if on_text is not None and piece:
                already = turn.item_emitted.get(item_id, "")
                if piece.startswith(already) and len(piece) > len(already):
                    on_text(piece[len(already):])
                    turn.item_emitted[item_id] = piece
            piece = piece.strip()
            if piece:
                if turn.text:
                    turn.text += "\n\n" + piece
                else:
                    turn.text = piece
        return
    if kind == "turn.completed":
        turn.usage = _usage_from_event(ev)
        return
    if kind in ("turn.failed", "error"):
        err = ev.get("error") or ev.get("message") or ev
        if isinstance(err, dict):
            msg = err.get("message") or json.dumps(err)[:500]
        else:
            msg = str(err)
        turn.error = msg or "codex reported a failure"
        return


def _classify_error(text: str, provider_name: str):
    """Vendor prose → the LCP exception the breaker/chain understands."""
    from .exceptions import (
        ProviderAuthError,
        ProviderCreditsError,
        ProviderInternalError,
        ProviderRateLimitError,
    )

    body = (text or "").strip()
    low = body.lower()
    if _CREDITS_RE.search(body) or _looks_like_funding_banner(body, CREDITS_MARKERS) \
            or is_credits_prose(body):
        return ProviderCreditsError(f"Provider {provider_name}: codex credits failure: {body[:300]}")
    if _RATE_LIMIT_RE.search(body):
        return ProviderRateLimitError(f"Provider {provider_name}: codex rate limited: {body[:300]}")
    if "not logged in" in low or is_auth_prose(body) or "unauthorized" in low \
            or "token expired" in low or "401" in low:
        return ProviderAuthError(f"Provider {provider_name}: codex auth failure: {body[:300]}")
    return ProviderInternalError(f"Provider {provider_name}: codex failed: {body[:300]}")


def _looks_like_funding_banner(text: str, markers: tuple) -> bool:
    from .wire_agy_acp import _looks_like_funding_banner as _f

    return _f(text, markers)


def _extract_inline_images(messages) -> list[bytes]:
    """Collect inline ``data:image/...`` parts from OpenAI messages.

    Codex exec accepts local image files via ``--image=<path>``; the wire
    writes each decoded data URL into the per-turn workdir. Remote URLs are
    refused rather than fetched (no outbound download from inside a request).
    """
    from .exceptions import ProviderBadRequestError

    out: list[bytes] = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") not in ("image_url", "input_image"):
                continue
            url = part.get("image_url")
            if isinstance(url, dict):
                url = url.get("url")
            if not isinstance(url, str) or not url:
                continue
            if not url.startswith("data:"):
                raise ProviderBadRequestError(
                    "codex_exec wire supports inline data: image URLs only "
                    "(remote image URLs cannot be fetched inside a request)."
                )
            _header, _, data = url.partition(",")
            if not data:
                continue
            try:
                raw = base64.b64decode(data, validate=False)
            except (ValueError, binascii.Error) as exc:
                raise ProviderBadRequestError(
                    f"codex_exec wire could not decode an inline image: {exc}"
                ) from exc
            if raw:
                out.append(raw)
    return out


def _image_ext(raw: bytes) -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if raw.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    return ".png"


def _write_inline_images(workdir: str, images: list[bytes]) -> list[str]:
    """Write images into the turn workdir, mode 600; return their paths."""
    from .exceptions import ProviderBadRequestError

    paths: list[str] = []
    if len(images) > 8:
        raise ProviderBadRequestError(
            f"codex_exec wire accepts at most 8 images per request (got {len(images)})"
        )
    for idx, raw in enumerate(images, 1):
        if len(raw) > 15 * 1024 * 1024:
            raise ProviderBadRequestError(
                f"codex_exec wire image {idx} is too large ({len(raw)} bytes; max 15 MB)"
            )
        path = os.path.join(workdir, f"image-{idx:02d}{_image_ext(raw)}")
        with open(path, "wb") as fh:
            fh.write(raw)
        os.chmod(path, 0o600)
        paths.append(path)
    return paths


def _flatten_and_fit(provider_cfg: dict, body: dict, provider_name: str,
                     warning_sink=None, *, has_images: bool = False) -> str:
    from .exceptions import ProviderBadRequestError
    from .wire_agy_acp import fit_prompt, flatten_messages

    messages = body.get("messages") or []
    system_text, body_text = flatten_messages(messages)
    if not (system_text or body_text).strip():
        if not has_images:
            raise ProviderBadRequestError(
                f"Provider {provider_name}: the request carries no text content the "
                f"codex_exec wire can send (image-only prompts are not supported here)."
            )
        body_text = "See the attached image(s)."
    non_system = [m for m in messages if (m.get("role") or "").strip().lower() != "system"]
    limit = int(provider_cfg.get("prompt_byte_limit") or CODEX_PROMPT_BYTE_LIMIT)
    prompt, stats = fit_prompt(system_text, non_system, limit=limit)
    if stats.get("tail_truncated"):
        raise ProviderBadRequestError(
            f"Provider {provider_name}: the conversation does not fit the "
            f"{limit}-byte codex prompt limit even after dropping "
            f"{stats.get('messages_dropped', 0)} older messages "
            f"(prompt is {stats.get('prompt_bytes', 0)} bytes)."
        )
    if stats.get("messages_dropped") or stats.get("memory_context_stripped"):
        logger.info("codex_prompt_trimmed", provider=provider_name,
                    dropped=stats.get("messages_dropped"),
                    bytes=stats.get("prompt_bytes"))
        if warning_sink is not None:
            try:
                from .wire_agy_acp import _trim_notice

                warning_sink.append(_trim_notice(provider_name, stats))
            except Exception:  # noqa: BLE001 — a warning is never fatal
                pass
    return prompt


def _build_argv(binary: str, model: str, workdir: str,
                image_paths: list[str] | None = None) -> list[str]:
    argv = [
        binary, "exec", "--json",
        "--skip-git-repo-check", "--ephemeral",
        "--color", "never", "--sandbox", "read-only",
        "--cd", workdir,
    ]
    if model:
        argv += ["-m", model]
    for path in image_paths or []:
        argv.append(f"--image={path}")
    argv.append("-")
    return argv


def _spawn_env(provider: str) -> dict:
    from .tools import codex_identity

    env = codex_identity.child_env_for(provider)
    refuse_proxy_overrides(env)
    return env


def _run_turn(provider_cfg: dict, body: dict, headers: dict | None,
              read_timeout: float, on_text=None, warning_sink=None) -> tuple[dict, dict]:
    """Run one ``codex exec`` turn. Returns ``(response_body, detail)``."""
    from .exceptions import (
        ProviderAuthError,
        ProviderBadRequestError,
        ProviderCreditsError,
        ProviderEmptyResponseError,
        ProviderInternalError,
        ProviderTimeoutError,
    )
    from .tools import codex_cli, codex_identity

    provider_name = provider_cfg.get("provider") or "chatgpt"
    interactive_only = bool(provider_cfg.get("interactive_only", False))
    try:
        assert_interactive(headers or {}, enabled=interactive_only)
    except NotInteractiveError as exc:
        raise ProviderBadRequestError(f"Provider {provider_name}: {exc}") from exc

    api_base = (provider_cfg.get("api_base") or "").strip()
    if api_base:
        raise ProviderBadRequestError(
            f"Provider {provider_name}: a chatgpt subscription provider must have "
            f"api_base empty (it delegates to the codex binary, got {api_base!r})."
        )

    binary = codex_cli.binary_path()
    if not codex_cli.status().installed:
        raise ProviderAuthError(
            f"Provider {provider_name}: the codex binary is not installed at "
            f"{binary}. Enable the chatgpt vendor plugin in Settings "
            f"(POST /api/settings/plugins {{name: 'chatgpt', enabled: true}}), "
            f"then sign in once."
        )
    if not codex_identity.signed_in(provider_name):
        raise ProviderAuthError(
            f"Provider {provider_name}: no ChatGPT sign-in in "
            f"{codex_identity.home_for(provider_name)}. Start the device sign-in "
            f"(codex login --device-auth) for this provider and approve it in a browser."
        )

    images = _extract_inline_images(body.get("messages") or [])
    prompt = _flatten_and_fit(provider_cfg, body, provider_name,
                              warning_sink=warning_sink, has_images=bool(images))
    wire_model = (body.get("model") or provider_cfg.get("model") or "").strip()
    if wire_model in ("default", "auto"):
        wire_model = ""

    home = codex_identity.home_for(provider_name)
    workroot = home / "work"
    workroot.mkdir(parents=True, exist_ok=True)
    workdir = tempfile.mkdtemp(prefix="turn-", dir=str(workroot))
    env = _spawn_env(provider_name)
    try:
        image_paths = _write_inline_images(workdir, images)
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    argv = _build_argv(str(binary), wire_model, workdir, image_paths)

    turn = _Turn()
    started = time.time()
    stderr_tail = ""
    try:
        proc = subprocess.Popen(  # noqa: S603 — fixed argv, no shell
            argv, env=env, cwd=workdir, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            bufsize=1,
        )
    except OSError as exc:
        shutil.rmtree(workdir, ignore_errors=True)
        raise ProviderInternalError(
            f"Provider {provider_name}: could not spawn codex: {exc}"
        ) from exc

    try:
        stdin = proc.stdin
        if stdin is not None:
            try:
                stdin.write(prompt)
                stdin.close()
            except (BrokenPipeError, OSError):
                pass

        def _drain_stderr():
            nonlocal stderr_tail
            try:
                stderr_pipe = proc.stderr
                stderr_tail = (stderr_pipe.read() or "")[-2000:] if stderr_pipe is not None else ""
            except Exception:  # noqa: BLE001
                pass

        t_err = threading.Thread(target=_drain_stderr, daemon=True)
        t_err.start()

        timed_out = False
        while True:
            if time.time() - started > read_timeout:
                timed_out = True
                proc.kill()
                break
            line = proc.stdout.readline() if proc.stdout else ""
            if line == "":
                if proc.poll() is not None:
                    break
                continue
            parse_event(line, turn, on_text=on_text)
            if turn.error:
                # keep reading briefly for the exit code, then stop
                pass
        try:
            rc = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = proc.wait(timeout=10)
        t_err.join(timeout=1)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    detail = {
        "wire": CODEX_EXEC_WIRE,
        "model_requested": wire_model,
        "interactive_only": interactive_only,
        "prompt_bytes": len(prompt.encode("utf-8")),
        "images": len(image_paths),
        "thread_id": turn.thread_id,
        "events": turn.event_count,
        "exit_code": rc,
        "elapsed_s": round(time.time() - started, 2),
        "usage_source": "codex turn.completed (measured)",
    }

    if timed_out:
        raise ProviderTimeoutError(
            f"Provider {provider_name}: codex turn timed out after {read_timeout:.0f}s"
        )
    if turn.error:
        # Vendor failure reported inside the stream — classify by its prose.
        raise _classify_error(turn.error, provider_name)
    if rc != 0:
        tail = (stderr_tail or "").strip() or (turn.text or "")
        if _CREDITS_RE.search(tail):
            raise ProviderCreditsError(
                f"Provider {provider_name}: codex credits failure: {tail[-300:]}"
            )
        if is_auth_prose(tail) or "not logged in" in tail.lower():
            raise ProviderAuthError(
                f"Provider {provider_name}: codex auth failure: {tail[-300:]}"
            )
        raise _classify_error(tail, provider_name)

    text = (turn.text or "").strip()
    if not text:
        raise ProviderEmptyResponseError(
            f"Provider {provider_name}: codex completed with no assistant text"
        )

    detail["prompt_tokens"] = turn.usage.get("prompt_tokens", 0)
    detail["completion_tokens"] = turn.usage.get("completion_tokens", 0)

    resp_id = f"chatcmpl-codex-{uuid.uuid4().hex[:24]}"
    resp = {
        "id": resp_id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": wire_model or (provider_cfg.get("models") or ["chatgpt"])[0],
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
        "usage": turn.usage,
        "lcp_codex": detail,
    }
    return resp, detail


def _sse(obj: dict) -> bytes:
    return f"data: {json.dumps(obj)}\n\n".encode("utf-8")


def forward_codex_exec(provider_cfg: dict, body: dict, headers: dict | None = None,
                       read_timeout: float = 300.0, warning_sink: list | None = None):
    """Execute the codex_exec wire. Same contract as ``forward_request``."""
    provider_name = provider_cfg.get("provider") or "chatgpt"
    if not body.get("stream"):
        resp, _detail = _run_turn(provider_cfg, body, headers, read_timeout,
                                  warning_sink=warning_sink)
        return resp, 200

    q: "queue.Queue" = queue.Queue()

    def _worker():
        try:
            resp, detail = _run_turn(
                provider_cfg, body, headers, read_timeout,
                on_text=lambda piece: q.put(("delta", piece)),
                warning_sink=warning_sink,
            )
            q.put(("done", resp, detail))
        except BaseException as exc:  # noqa: BLE001 — hand to the consumer
            q.put(("error", exc))

    threading.Thread(target=_worker, name="codex-stream-turn", daemon=True).start()

    # Block until the first event so a pre-content failure raises HERE (failover).
    first = q.get()
    if first[0] == "error":
        raise first[1]

    model = body.get("model") or provider_cfg.get("model") or "chatgpt"

    def _chunk(delta: dict, finish, resp_id: str, model_name: str) -> bytes:
        return _sse({
            "id": resp_id, "object": "chat.completion.chunk",
            "created": int(time.time()), "model": model_name,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        })

    if first[0] == "done":
        resp, detail = first[1], first[2]
        text = resp["choices"][0]["message"]["content"]
        resp_id, resp_model = resp["id"], resp["model"]

        def _buffered():
            yield _chunk({"role": "assistant", "content": text}, None, resp_id, resp_model)
            yield _sse({
                "id": resp_id, "object": "chat.completion.chunk",
                "created": int(time.time()), "model": resp_model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": resp["usage"],
            })
            yield b"data: [DONE]\n\n"

        return _buffered(), 200

    resp_id = f"chatcmpl-codex-{uuid.uuid4().hex[:24]}"

    def _frames():
        first_piece = first[1] or ""
        streamed = False
        if first_piece:
            streamed = True
            yield _chunk({"role": "assistant", "content": first_piece}, None, resp_id, model)
        while True:
            ev = q.get()
            if ev[0] == "delta":
                piece = ev[1] or ""
                if not piece:
                    continue
                if not streamed:
                    yield _chunk({"role": "assistant", "content": piece}, None, resp_id, model)
                    streamed = True
                else:
                    yield _chunk({"content": piece}, None, resp_id, model)
            elif ev[0] == "error":
                exc = ev[1]
                logger.warning("codex_stream_post_content_error",
                               provider=provider_name, error=f"{type(exc).__name__}: {exc}")
                yield _sse({"error": {"message": str(exc), "type": type(exc).__name__,
                                      "code": getattr(exc, "status", None)}})
                yield b"data: [DONE]\n\n"
                return
            elif ev[0] == "done":
                resp, detail = ev[1], ev[2]
                if not streamed:
                    yield _chunk({"role": "assistant",
                                  "content": resp["choices"][0]["message"]["content"]},
                                 None, resp["id"], resp["model"])
                yield _sse({
                    "id": resp["id"], "object": "chat.completion.chunk",
                    "created": int(time.time()), "model": resp["model"],
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": resp["usage"],
                })
                yield b"data: [DONE]\n\n"
                return

    return _frames(), 200
