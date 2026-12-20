"""Shared helpers for entity-owned HTTP endpoint mixins."""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import socket
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlparse, parse_qs

from ...api.logging_config import get_logger
from ...api.circuit_breaker import get_circuit_breaker
from ...api.key_manager import get_key_manager
from ...api.credential_store import get_credential_store
from ...api.alert_manager import get_alert_manager
from ...api.cost_plugins import get_registry
from ...api.provider_type import type_of
from ...api.models import get_session, Request as RequestModel, Budget, ApiKey, FailoverEvent
from ...api.prompt_cache import get_prompt_cache
from ...api.token_verifier import get_token_verifier
from ...api.runtime import resolve_service
from ...api.wire_anthropic import (
    ANTHROPIC_API_VERSION,
    ANTHROPIC_MESSAGES_PATH,
    is_anthropic_model,
    to_anthropic,
)
from ...ui.dashboard import render_dashboard
from .. import endpoints as _ep

logger = get_logger("lcp.server")


def _credential_store_for(handler):
    """Resolve the credential store from the active runtime, falling back to
    the legacy lazy-init against the handler's engine when no runtime is bound
    (standalone/tests)."""
    return _ep.resolve_service(
        "credential_store",
        fallback=lambda: _ep.get_credential_store(handler.engine),
    )


def _provider_type_store_for(handler):
    """Resolve the provider-type store from the active runtime, else a lazy
    store against the handler's engine (standalone/tests). ``None`` when there
    is no runtime store AND no usable engine — the same degradation as the
    credential store, so a mock/standalone handler never explodes on the
    unbound mapper."""
    from ...api.provider_type_store import ProviderTypeStore, get_provider_type_store
    store = get_provider_type_store(getattr(handler, "engine", None))
    if store is not None:
        return store
    engine = getattr(handler, "engine", None)
    if engine is not None:
        return ProviderTypeStore(engine)
    return None


_PRIVATE_NETWORKS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
    ipaddress.ip_network("2001:db8::/32"),
)


def _ssrf_allowlist() -> list:
    """Parse LCP_SSRF_ALLOWLIST (comma-separated CIDRs) into ip_network objects.

    Invalid entries are logged and skipped; the default (unset) policy is
    public-only, i.e. provider test/discover may only fetch public addresses.
    Set it (e.g. ``LCP_SSRF_ALLOWLIST=192.168.1.0/24`` in docker-compose) for
    operators who deliberately test providers that live on private networks.
    """
    networks: list = []
    for token in os.environ.get("LCP_SSRF_ALLOWLIST", "").split(","):
        token = token.strip()
        if not token:
            continue
        try:
            networks.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            logger.warning("ssrf_allowlist_invalid_cidr", cidr=token)
    # Loopback has two representations (127.0.0.0/8 and ::1). Allowlisting
    # either one must permit both, otherwise dual-stack localhost resolution
    # (127.0.0.1 + ::1) still gets rejected despite an explicit 127/8 allow.
    if any(ipaddress.ip_network("127.0.0.0/8").subnet_of(net) for net in networks):
        networks.append(ipaddress.ip_network("::1/128"))
    return networks


def _validate_api_base_destination(api_base: str) -> str | None:
    """Return None when *api_base* may be fetched by provider test/discover,
    else a human-readable rejection reason.

    Rules:
      * scheme must be http or https (no file://, gopher://, ...)
      * host must be present and the port valid
      * every resolved address must be PUBLIC unless it matches an entry in
        LCP_SSRF_ALLOWLIST (comma-separated IPv4/IPv6 CIDRs)
      * a host that fails to resolve is allowed through — the subsequent
        urlopen fails naturally and no internal address is reachable.

    The all-resolved-addresses check runs against the post-resolution IPs so
    literal loopback/link-local forms are handled explicitly, and mixed
    public+private result sets are rejected.
    """
    parsed = urlparse(api_base)
    if parsed.scheme not in ("http", "https"):
        return f"unsupported scheme '{parsed.scheme or 'none'}' — only http/https are allowed"
    host = parsed.hostname
    if not host:
        return "missing host"
    try:
        port = parsed.port
    except ValueError:
        return "invalid port"
    if port is not None and not (1 <= port <= 65535):
        return "invalid port"
    try:
        infos = _ep.socket.getaddrinfo(
            host, port or (443 if parsed.scheme == "https" else 80),
            proto=_ep.socket.IPPROTO_TCP,
        )
    except _ep.socket.gaierror:
        return None  # unresolvable → urlopen fails naturally; nothing reachable
    allow = _ssrf_allowlist()
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if any(ip in net for net in _PRIVATE_NETWORKS) and not any(ip in net for net in allow):
            return f"destination '{host}' resolves to non-public address {ip}"
    return None


def _provider_types() -> tuple:
    """The known provider types.

    Lazy import, like every other `src.api.config` use in this module: the
    config package must not be pulled in at module load from the server side.
    """
    from ...api.config import PROVIDER_TYPES
    return PROVIDER_TYPES


def _resolved_provider_type(cfg, name: str) -> str:
    """The provider's type, resolved, always a plain string.

    Prefers the config's own accessor; falls back to name inference when the
    object has no accessor (older mocks, fixtures) or answers with something
    that is not a string. Never publishes a non-string into a JSON payload.
    """
    getter = getattr(cfg, "provider_type", None)
    if callable(getter):
        try:
            got = getter(name)
            if isinstance(got, str) and got:
                return got
        except Exception:
            pass
    from ...api.config import provider_type_of
    entry = None
    try:
        entry = (cfg.providers or {}).get(name)
    except Exception:
        entry = None
    return provider_type_of(name, entry)


def _normalise_provider_type(raw: Any):
    """``(ok, value, error)`` for a ``type`` field arriving from the API."""
    from ...api.config import is_valid_provider_type
    if raw is None:
        return True, None, None
    if not isinstance(raw, str):
        return False, None, "'type' must be a string"
    val = raw.strip().lower()
    if not val:
        return True, None, None
    if not is_valid_provider_type(val):
        return False, None, "'type' must be a lowercase slug (e.g. openai, anthropic, deepseek, ollama, local)"
    return True, val, None


def _engine_get_json(url: str, timeout: float = 3.0):
    """``(payload, error)`` for a JSON GET against a provider's own box.

    Never raises: an engine that is down, slow or answering non-JSON is a
    *value* the caller renders ("unreachable"), not an exception to propagate
    into a request path.
    """
    import urllib.error
    import urllib.request
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
        return json.loads(body), None
    except Exception as exc:  # noqa: BLE001 — any failure is "unreachable"
        return None, f"{type(exc).__name__}: {exc}"


def _engine_get_counters(url: str, names: tuple, timeout: float = 3.0) -> dict:
    """Read a few named Prometheus counters/gauges off the engine's /metrics.

    Only the names asked for are returned, so a new metric in the engine's
    exposition cannot change this payload's shape.
    """
    import urllib.request
    out: dict = {}
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 — metrics are optional enrichment
        return out
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        head, _, value = line.partition(" ")
        metric = head.split("{", 1)[0].strip()
        if metric in names:
            try:
                out[metric] = float(value.strip())
            except ValueError:
                continue
    return out


def _pct(numerator, denominator, digits: int = 1):
    """Percentage, or None when it is not measurable (never a fake 0.0)."""
    try:
        n = float(numerator)
        d = float(denominator)
    except (TypeError, ValueError):
        return None
    if not d:
        return None
    return round(n / d * 100.0, digits)


def _rate(numerator, denominator, digits: int = 1):
    """Ratio, or None when it is not measurable."""
    try:
        n = float(numerator)
        d = float(denominator)
    except (TypeError, ValueError):
        return None
    if not d:
        return None
    return round(n / d, digits)


_ENGINE_METRIC_FALLBACKS = {
    "prompt_tokens_total": "prompt_tokens_total",
    "completion_tokens_total": "generation_tokens_total",
    "cached_tokens_total": "prompt_tokens_cached_total",
    "prefill_seconds_total": "request_prefill_seconds_sum",
    "decode_seconds_total": "request_decode_seconds_sum",
    "drafted_total": "mtp_drafted_total",
    "accepted_total": "mtp_accepted_total",
    "pool_tokens": "kv_pool_capacity_tokens",
    "pool_free_tokens": "kv_pool_available_tokens",
    "kept_bytes": "prompt_cache_bytes",
    "kept_bytes_cap": "prompt_cache_budget_bytes",
    "requests_total": "requests_started_total",
}


_ENGINE_COUNTER_NAMES = tuple(sorted(
    {
        "tensorfold:requests_waiting",
        "tensorfold:kv_cache_usage_ratio",
        "tensorfold:requests_running",
        "tensorfold:lanes",
    } | {f"tensorfold:{name}" for name in _ENGINE_METRIC_FALLBACKS.values()}
))


def _derive_engine_metrics(health: Any, counters: dict) -> dict:
    """Normalise a self-hosted engine's own /health into the fields the UI shows.

    Deliberately generic-with-a-tensorfold-bias: the key names below are what
    the estate's engine (tensorfold) publishes. A different engine returns a
    dict with the same shape and `None`s where it has no counterpart, so the
    panel degrades instead of breaking — and nothing here is invented: a value
    with no source is None, which the panel renders as an em-dash.

    Two sources, in that order: the /health payload (older engines put the
    counters there), then the /metrics exposition via ``counters`` (TensorFold
    1.3.0 moved them there). Health wins where it has the key, so an engine that
    publishes both is read the same way as before.
    """
    def num(key):
        v = health.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
        alt = _ep._ENGINE_METRIC_FALLBACKS.get(key)
        if alt is not None:
            got = counters.get(f"tensorfold:{alt}")
            if isinstance(got, (int, float)) and not isinstance(got, bool):
                return float(got)
        return None

    streams = health.get("streams") if isinstance(health.get("streams"), dict) else {}
    decoding = streams.get("decoding")
    prefilling = streams.get("prefilling")
    running = health.get("requests_running")
    if running is None and (isinstance(decoding, (int, float)) or isinstance(prefilling, (int, float))):
        running = (decoding or 0) + (prefilling or 0)
    # The engine's own gauge, when the health payload carries no running count.
    if running is None and "tensorfold:requests_running" in counters:
        running = counters["tensorfold:requests_running"]

    lanes = streams.get("max")
    if lanes is None and "tensorfold:lanes" in counters:
        lanes = counters["tensorfold:lanes"]

    waiting = counters.get("tensorfold:requests_waiting")

    prompt = num("prompt_tokens_total")
    completion = num("completion_tokens_total")
    cached = num("cached_tokens_total")
    prefill_s = num("prefill_seconds_total")
    decode_s = num("decode_seconds_total")
    drafted = num("drafted_total")
    accepted = num("accepted_total")
    pool = num("pool_tokens")
    pool_free = num("pool_free_tokens")
    kept = num("kept_bytes")
    kept_cap = num("kept_bytes_cap")

    pool_used_pct = None
    if pool is not None and pool_free is not None:
        pool_used_pct = _pct(pool - pool_free, pool)

    return {
        "model_backend": health.get("backend"),
        # TensorFold v1.1.9+ answers {"status": "ok"} and no longer emits a
        # boolean "ok" key — accept either shape or a healthy engine reads failed.
        "ok": bool(health.get("ok") or (health.get("status") == "ok")),
        "busy": bool(health.get("busy")),
        "requests_running": running,
        "requests_waiting": waiting,
        "requests_total": num("requests_total"),
        "lanes": lanes,
        "context_length": num("context_length"),
        "decode_tokens_per_s": _rate(completion, decode_s),
        "prefill_tokens_per_s": _rate(prompt, prefill_s),
        "prompt_cache_hit_pct": _pct(cached, prompt),
        "mtp_accept_pct": _pct(accepted, drafted),
        "pool_used_pct": pool_used_pct,
        "kept_bytes": kept,
        "kept_bytes_cap": kept_cap,
        "kept_cap_used_pct": _pct(kept, kept_cap),
        "kv_cache_usage_pct": (
            round(counters["tensorfold:kv_cache_usage_ratio"] * 100.0, 1)
            if "tensorfold:kv_cache_usage_ratio" in counters else None
        ),
        "prompt_tokens_total": prompt,
        "completion_tokens_total": completion,
        "cached_tokens_total": cached,
    }


def _engine_db_path(engine) -> str:
    """Return the SQLite file path backing *engine* (fallback ``data/costs.db``)."""
    try:
        if getattr(engine, "url", None) is not None:
            path = str(engine.url.database)
            if path and path != ":memory:":
                return path
    except Exception:  # noqa: BLE001 — duck-typed engines in tests
        pass
    return "data/costs.db"


def _fmt_params(n: int) -> str:
    """Format parameter count: 27320697856 → '27.3B'"""
    if n >= 1_000_000_000:
        return f"{n/1_000_000_000:.1f}B"
    if n >= 1_000_000:
        return f"{n/1_000_000:.1f}M"
    return str(n)


def _auto_learn_model_contexts(config, provider: str, api_base: str) -> int:
    """Best-effort: record each discovered model's served context window.

    Calls the provider's ``discover_models`` (llama.cpp returns ``meta.n_ctx``,
    the SERVED context, e.g. 200192) and upserts ``context_window`` into
    ``config.model_limits`` so BOTH the context-aware router and ``/v1/models``
    advertise the model's true capacity instead of the 128000 default.

    Returns the number of models whose context was learned. Never raises.
    """
    try:
        registry = _ep.resolve_service("pricing", fallback=_ep.get_registry)
        plugin = registry.for_provider(provider)
        if plugin is None or not hasattr(plugin, "discover_models"):
            return 0
        models = plugin.discover_models(api_base)
        if not models:
            return 0
        learned = 0
        limits = config.raw.setdefault("model_limits", {})
        for m in models:
            if not isinstance(m, dict):
                continue
            mid = (m.get("id") or "").strip()
            ctx = m.get("context_length") or m.get("n_ctx")
            if not mid or not ctx:
                continue
            try:
                ctx_int = int(ctx)
            except (TypeError, ValueError):
                continue
            entry = limits.setdefault(mid, {})
            entry["context_window"] = ctx_int
            learned += 1
        if learned:
            config.save()
        return learned
    except Exception:  # noqa: BLE001 — discovery must never break provider CRUD
        return 0


def _sync_dynamic_routing_enabled(settings, enabled: bool) -> None:
    """Update the DB-backed ``dynamic_routing`` config section's ``enabled``.

    Keeps ``config.dynamic_routing`` (which reads the settings DB first) in
    sync with the global routing toggle, so the section reflects the current
    runtime state. Best-effort: never breaks the request on failure.
    """
    try:
        section = settings.get_config_section("dynamic_routing", None)
        if not isinstance(section, dict):
            section = {}
        section["enabled"] = bool(enabled)
        settings.set_config_section("dynamic_routing", section)
    except Exception:  # noqa: BLE001 — best-effort sync
        logger.warning("dynamic_routing_config_sync_failed", error=True)


def _savings_for_model(config, model: str, hit_tokens: int) -> float:
    """Estimate dollars saved via provider prefix caching for a model."""
    if hit_tokens <= 0:
        return 0.0
    for p_name, p_cfg in config.providers.items():
        if model in p_cfg.get("models", []):
            try:
                pricing = config.get_pricing(p_name, model)
                return (hit_tokens / 1_000_000) * (
                    pricing["cache_miss"] - pricing["cache_hit"]
                )
            except Exception:
                pass
    return 0.0


def _browser_headers(api_base: str, extra: dict | None = None) -> dict:
    """Build request headers that look like a real browser session.

    Cloudflare flags Python's default ``Python-urllib/x.y`` User-Agent as a bot
    and answers with HTTP 403 / "error code: 1010" (verified against
    api.commandcode.ai). Sending a Chrome User-Agent plus Origin/Referer derived
    from the target host avoids the block — same urllib transport, no TLS change.
    """
    from urllib.parse import urlparse
    parsed = urlparse(api_base)
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else ""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/143.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
    }
    if origin:
        headers["Origin"] = origin
        headers["Referer"] = origin + "/"
    if extra:
        headers.update(extra)
    return headers


def _friendly_provider_error(provider: str, status: int, body: str) -> tuple[str, str, str]:
    """Map a provider's raw error response to a human-friendly message.

    Command Code returns an OpenAI-style envelope::

        {"error": {"message": ..., "type": ..., "code": ..., "param": ...}}

    Common Command Code cases:
      - ``unsupported_model`` + "Anthropic" -> must go via /provider/v1/messages
      - ``MODEL_NOT_IN_PLAN`` / ``permission_error`` -> plan-gated model
      - ``authentication_error`` (401)        -> bad key
      - ``upgrade_required`` (403)            -> needs Provider plan or higher
      - ``rate_limit_error`` (429)            -> rate limited

    Returns ``(friendly_message, error_code, error_type)``. Falls back to the
    raw body when the response isn't a recognized envelope.
    """
    code = ""
    etype = ""
    message = body[:300]
    try:
        data = json.loads(body)
        err = data.get("error") or {}
        if isinstance(err, dict):
            message = err.get("message") or message
            code = str(err.get("code") or "")
            etype = str(err.get("type") or "")
    except Exception:
        pass

    if not code and status == 401:
        code, etype = "authentication_error", "authentication_error"
    if not code and status == 403:
        code, etype = "upgrade_required", "permission_error"

    low = message.lower()
    if (code == "unsupported_model"
            or "must be called via /provider/v1/messages" in low
            or ("anthropic" in low and "messages" in low)):
        return (
            f"{message} — this model uses the Anthropic /provider/v1/messages "
            f"shape, not /chat/completions.",
            code or "unsupported_model", etype or "invalid_request_error",
        )
    if code in ("MODEL_NOT_IN_PLAN", "permission_error") \
            or "model_not_in_plan" in low or "not in plan" in low:
        return (
            f"Model not available on your current plan: {message}. "
            f"Pick another model, upgrade your plan, or use extra on-demand usage.",
            code or "MODEL_NOT_IN_PLAN", etype or "permission_error",
        )
    if code == "authentication_error" or "authentication_error" in low \
            or "invalid api key" in low:
        return ("Authentication failed — check your API key.",
                "authentication_error", etype or "authentication_error")
    if code == "upgrade_required" or "upgrade_required" in low \
            or "provider plan" in low:
        return ("API access requires the Command Code Provider plan or higher.",
                "upgrade_required", etype or "permission_error")
    if code == "rate_limit_error" or "rate_limit_error" in low or status == 429:
        return ("Rate limited by the provider — retry in a moment.",
                "rate_limit_error", etype or "rate_limit_error")
    return (message, code, etype)


def _parse_multipart_upload(body: bytes, content_type: str) -> tuple[bytes, str, str]:
    """Manually parse a ``multipart/form-data`` upload body for the ``file`` field.

    Returns ``(file_bytes, release_value, filename)``. Handles quoted
    boundaries and the standard ``name="file"`` / ``name="release"`` fields.
    Raises ``ValueError`` on malformed input or a missing file field.
    """
    import re

    m = re.search(r'boundary="?([^";]+)"?', content_type)
    if not m:
        raise ValueError("multipart boundary not found in Content-Type")
    boundary = m.group(1).encode("utf-8")

    # Split into parts by the boundary.
    parts = body.split(b"--" + boundary)
    file_bytes: bytes = b""
    release: str = ""
    filename: str = ""
    found_file = False

    for part in parts:
        if not part or part in (b"\r\n", b"\n"):
            continue
        # A part starts with headers then a blank line then the body.
        try:
            header_blob, payload = part.split(b"\r\n\r\n", 1)
        except ValueError:
            continue
        headers_text = header_blob.decode("utf-8", errors="replace")
        payload = payload.rstrip(b"\r\n")

        name_match = re.search(r'name="([^"]+)"', headers_text)
        if not name_match:
            continue
        field_name = name_match.group(1)

        if field_name == "file":
            found_file = True
            file_bytes = payload
            file_match = re.search(r'filename="([^"]+)"', headers_text)
            if file_match:
                filename = file_match.group(1)
        elif field_name == "release":
            release = payload.decode("utf-8", errors="replace").strip()

    if not found_file or not file_bytes:
        raise ValueError("missing 'file' field in upload")
    return file_bytes, release, filename


def _health_entry(h):
    """Shape one provider's health for /health, with the disclosure guard applied."""
    tripped_until = None
    if h.get("tripped_until"):
        tripped_until = _ep.datetime.fromtimestamp(h["tripped_until"], tz=timezone.utc).isoformat()
    return {
        "status": h["status"],
        "failures": h["consecutive_failures"],
        "last_success": h["last_success"],
        "last_failure": h["last_failure"],
        "tripped_until": tripped_until,
        # base_url / last_failure_reason are intentionally REDACTED:
        # /health is served unauthenticated (uptime checks, link
        # checkers). The private provider endpoint map was disclosed
        # through this route (CWE-200, Strix 09-10); status/failure
        # counters are all the health consumers need.
    }


def _fire_alert(rule: str, severity: str, title: str, message: str,
                dedup_key: str = "") -> None:
    """Best-effort alert. Alerting must never fail the operation that raised it."""
    try:
        from ...api.alert_manager import get_alert_manager
        am = _ep.resolve_service("alert_manager", fallback=_ep.get_alert_manager)
        if am is not None:
            am.fire(rule=rule, severity=severity, title=title, message=message,
                    dedup_key=dedup_key)
    except Exception as exc:  # noqa: BLE001
        logger.warning("alert_fire_failed", rule=rule, error=str(exc))


def _strip_provider_from_registry(engine: Any, provider: str) -> tuple[int, int]:
    """No-op hook retained for callers after removing the MDM registry."""
    del engine, provider
    return 0, 0


def _rekey_provider_in_registry(engine: Any, old: str, new: str) -> int:
    """Re-point persisted provider_health rows from *old* to *new* on rename."""
    from ...api.models import ProviderHealth

    health_moved = 0
    try:
        with _ep.get_session(engine) as session:
            for row in session.query(ProviderHealth).filter(
                    ProviderHealth.provider == old).all():
                row.provider = new
                health_moved += 1
            if health_moved:
                session.commit()
            logger.info("provider_rename_cascade", old=old, new=new,
                        health_rows=health_moved)
    except Exception as exc:  # noqa: BLE001
        logger.warning("provider_health_rekey_failed", old=old, new=new, error=str(exc))
    return health_moved


def _cost_plugins_component() -> Any:
    """The ``cost_plugins`` component itself (not its registry), or None."""
    from ...api.runtime import get_runtime
    rt = get_runtime()
    if rt is None:
        return None
    try:
        return rt.resolve("cost_plugins")
    except Exception:  # noqa: BLE001
        return None


def _wire_provider_plugin(provider: str) -> bool:
    """Give a just-created/edited provider its plugin in the LIVE registry."""
    try:
        comp = _cost_plugins_component()
        ensure = getattr(comp, "ensure_provider", None)
        return bool(ensure(provider)) if callable(ensure) else False
    except Exception as exc:  # noqa: BLE001
        logger.warning("cost_plugin_wire_failed", provider=provider, error=str(exc))
        return False


def _provision_identity_for(handler: Any, provider: str) -> Optional[dict]:
    """Give a just-saved subscription provider its own agy binary + credential HOME.

    Only providers typed ``gemini`` get one: every other vendor is an API key,
    and inventing a credential directory for it would be a lie about what the
    provider needs. Never raises — a provisioning failure must not roll back the
    provider row the operator just saved; it is REPORTED and the sign-in button
    retries it.
    """
    try:
        from ...api.provider_type import type_of
        from ...api.tools import agy_identity, agy_cli
        cfg = getattr(handler, "config", None)
        if cfg is None or provider not in cfg.providers:
            return None
        ptype = type_of(cfg, provider)
        if ptype == "chatgpt":
            # ChatGPT subscription: the shared codex binary is installed once
            # (by the plugin toggle) and this provider gets its own CODEX_HOME.
            from ...api.tools import codex_identity
            tool = codex_identity.ensure_binary(provider)
            return {"provider": provider, "tools": tool,
                    "home": str(codex_identity.home_for(provider)),
                    "binary": tool.get("binary") or tool.get("path")}
        if ptype != "gemini":
            return None
        tool = agy_identity.ensure_binary(provider)
        # A provider that was signed in BEFORE identities were per-provider keeps
        # its session: the first one adopts the shared token, every later one gets
        # an empty HOME and must sign in to its own Google account.
        adoption = agy_identity.adopt_shared_identity(provider)
        return {"provider": provider, "tools": tool,
                "home": str(agy_identity.home_for(provider)),
                "identity": adoption}
    except Exception as exc:  # noqa: BLE001 — see docstring
        logger.warning("provider_identity_provision_failed", provider=provider,
                       error=str(exc))
        return {"provider": provider, "error": str(exc)}


def _unwire_provider_plugin(provider: str) -> bool:
    """Drop a deleted provider's plugin from the live registry. Never raises."""
    try:
        comp = _cost_plugins_component()
        drop = getattr(comp, "drop_provider", None)
        return bool(drop(provider)) if callable(drop) else False
    except Exception as exc:  # noqa: BLE001
        logger.warning("cost_plugin_unwire_failed", provider=provider, error=str(exc))
        return False


def validate_routing_rules(rules) -> Optional[str]:
    """Validate a routing-rules list. Returns an error message, or ``None``.

    Each rule: ``{task, profile, action (prefer|block|policy), provider?,
    model?, min_score?, policy?, enabled?}``.

    **One rule per (profile, intent).** Two rules for the same intent in the
    same scope make the outcome depend on list ORDER, which is exactly what a
    prefer/block rule exists to remove. The second rule is rejected rather than
    silently winning or losing. The key matches the router's own matching
    semantics (``Router._rule_matches``), which compares a rule's ``profile``
    and ``task`` — so the API cannot accept a pair the resolver would treat as
    ambiguous. A list-valued task is keyed as a tuple.
    """
    if not isinstance(rules, list):
        return "'rules' must be a list"
    seen: dict = {}
    for i, rule in enumerate(rules):
        if not isinstance(rule, dict):
            return f"rule {i} must be an object"
        action = rule.get("action")
        if action not in ("prefer", "block", "policy"):
            return f"rule {i}: action must be prefer | block | policy"
        if action != "policy":
            if not rule.get("provider") and not rule.get("model"):
                return f"rule {i}: prefer/block need provider and/or model"
        if action == "policy" and rule.get("policy") not in ("eager", "cost_first", "explore"):
            return f"rule {i}: policy rule needs a valid policy"
        if rule.get("min_score") is not None:
            try:
                float(rule["min_score"])
            except (TypeError, ValueError):
                return f"rule {i}: min_score must be a number"

        raw_task = rule.get("task")
        if isinstance(raw_task, list):
            task_key: object = tuple(str(t).strip() for t in raw_task)
        else:
            task_key = str(raw_task or "*").strip() or "*"
        profile_key = str(rule.get("profile") or "*").strip() or "*"
        key = (profile_key, task_key)
        if key in seen:
            shown = ", ".join(task_key) if isinstance(task_key, tuple) else task_key
            return (f"rule {i}: intent '{shown}' (profile {profile_key}) already has a "
                    f"rule — rule {seen[key]}. One rule per intent; edit that one "
                    "instead of adding a second.")
        seen[key] = i
    return None

__all__ = [
    '_credential_store_for',
    '_provider_type_store_for',
    '_PRIVATE_NETWORKS',
    '_ssrf_allowlist',
    '_validate_api_base_destination',
    '_provider_types',
    '_resolved_provider_type',
    '_normalise_provider_type',
    '_engine_get_json',
    '_engine_get_counters',
    '_pct',
    '_rate',
    '_ENGINE_METRIC_FALLBACKS',
    '_ENGINE_COUNTER_NAMES',
    '_derive_engine_metrics',
    '_engine_db_path',
    '_fmt_params',
    '_auto_learn_model_contexts',
    '_sync_dynamic_routing_enabled',
    '_savings_for_model',
    '_browser_headers',
    '_friendly_provider_error',
    '_parse_multipart_upload',
    '_health_entry',
    '_fire_alert',
    '_strip_provider_from_registry',
    '_rekey_provider_in_registry',
    '_cost_plugins_component',
    '_wire_provider_plugin',
    '_unwire_provider_plugin',
    '_provision_identity_for',
    'validate_routing_rules',
]
