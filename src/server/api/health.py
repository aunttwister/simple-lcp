"""Entity-owned HTTP endpoint mixin(s): Health, status bar, metrics, and models."""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import time
from datetime import timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlparse, parse_qs

from ...api.logging_config import get_logger
from ...api.provider_type import type_of
from ...api.models import Request as RequestModel, Budget, ApiKey, FailoverEvent
from ...api.wire_anthropic import (
    ANTHROPIC_API_VERSION,
    ANTHROPIC_MESSAGES_PATH,
    is_anthropic_model,
    to_anthropic,
)
from .. import endpoints as _ep
from .common import *  # noqa: F401, F403

logger = get_logger("lcp.server")


def _plan_cancelled(config, provider: str):
    """Return (cancelled_at, cancelled_note) when the provider's plan is cancelled.

    Reads the same provider config dict the router reads
    (``gateway_config:providers.<name>``). ``None`` means "not cancelled".
    Module-level so a mock handler (tests, doubles) cannot fake the answer by
    holding an unrelated attribute of the same name.
    """
    try:
        from ...api.routing_governance import PLAN_STATUS_CANCELLED, plan_status_of
        pd = (getattr(config, "providers", {}) or {}).get(provider)
        if isinstance(pd, dict) and plan_status_of(pd) == PLAN_STATUS_CANCELLED:
            return (pd.get("cancelled_at"), pd.get("cancelled_note"))
    except Exception:  # noqa: BLE001 — a broken lookup must not break health
        pass
    return None


class HealthEndpoints:
    """Health, models, errors, cache stats, metrics, export."""

    config: Any
    engine: Any
    _send_json: Any
    # Provided by the composed handler (LCPHandler), same as the other endpoint
    # classes: declared here so the annotations agree with run time.
    _read_body: Any
    _audit: Any
    send_response: Any
    send_header: Any
    end_headers: Any
    wfile: Any

    def _serve_health(self):
        provider_status = {}
        cb = _ep.resolve_service("circuit_breaker", fallback=_ep.get_circuit_breaker)

        # One provider+profile pair can hold several rows, because the health map is keyed by
        # (provider, base_url, profile) and a provider may be configured with more than one
        # base_url over time. The payload key is only "provider/profile", so those rows collapse
        # into one key — and which one wins used to depend on dict iteration order, which is
        # insertion order of an in-memory dict seeded from the DB. Measured on prod 2026-10-24:
        # 20 rows collapsed to 17 keys; `opencode/l2` had a stale `degraded/6` row and a live
        # `dead/117` row, and the live one won by luck, not by rule.
        #
        # Rule now: the freshest row wins, judged by the most recent of last_success,
        # last_failure and tripped_until. Ties go to the worse status, so a dead lane is never
        # masked by a healthy one with the same timestamp.
        candidates = {}
        prov_of = {}
        malformed = []
        for key, h in cb.get_all_health().items():
            provider, url, profile = key
            # The payload key is "provider/profile". A row with an empty component would render
            # as "/" or "/l1" or "provider/" — a phantom key that names no provider. Nothing
            # legitimate creates one; skip it rather than publish it. (This is the "/" key that
            # Phase 1 flagged: it is not load-bearing, it is a malformed row, and the right
            # answer is to not emit it.)
            if not provider or not profile:
                malformed.append(key)
                continue
            slot = candidates.setdefault(f"{provider}/{profile}", [])
            prov_of.setdefault(f"{provider}/{profile}", provider)
            slot.append(h)

        if malformed:
            logger.warning(
                "health: skipped %d malformed provider_health row(s) with an empty "
                "provider or profile: %s", len(malformed), malformed,
            )

        severity = {"healthy": 0, "degraded": 1, "dead": 2}

        def _freshness(h):
            stamps = [h.get("last_success"), h.get("last_failure")]
            if h.get("tripped_until"):
                stamps.append(
                    _ep.datetime.fromtimestamp(h["tripped_until"], tz=timezone.utc).isoformat()
                )
            return max([s for s in stamps if s] or [""])

        for name, rows in candidates.items():
            chosen = max(rows, key=lambda h: (_freshness(h), severity.get(h.get("status"), 0)))
            entry = _health_entry(chosen)
            # A cancelled subscription is a fact about the account, not a breaker
            # transition: the router skips it and the prober stopped probing it, so
            # the last stored breaker row (often "dead" from the day the plan
            # lapsed) is stale. Say "cancelled" rather than reporting a dead lane
            # that nothing will ever revive.
            if _plan_cancelled(self.config, str(prov_of.get(name) or name.split("/", 1)[0])) is not None:
                entry["status"] = "cancelled"
            provider_status[name] = entry
        self._send_json({
            "status": "ok",
            "profiles": list(self.config.profiles.keys()),
            "providers": provider_status,
        })

    def _serve_status_bar(self):
        """GET /api/status/bar — compact status payload for desktop/bar widgets (e.g. Quickshell)."""
        from sqlalchemy import func
        from ... import __version__ as _lcp_version

        healthy = degraded = dead = 0
        try:
            cb = _ep.resolve_service("circuit_breaker", fallback=_ep.get_circuit_breaker)
            seen: dict[str, str] = {}
            sev = {"healthy": 0, "degraded": 1, "dead": 2}
            for (provider, _url, _profile), h in cb.get_all_health().items():
                if not provider:
                    continue
                if _plan_cancelled(self.config, provider) is not None:
                    # Cancelled plans are not active: not routed, not probed.
                    # Counting their stale breaker row as dead would make the
                    # bar read "dead" forever while nothing is broken.
                    continue
                st = (h or {}).get("status") or "healthy"
                prev = seen.get(provider)
                if prev is None or sev.get(st, 0) > sev.get(prev, 0):
                    seen[provider] = st
            for st in seen.values():
                if st == "dead":
                    dead += 1
                elif st == "degraded":
                    degraded += 1
                else:
                    healthy += 1
        except Exception:  # noqa: BLE001
            pass

        active_streams = 0
        try:
            from ...api import inflight
            active_streams = len(inflight.snapshot())
        except Exception:  # noqa: BLE001
            pass

        today_cost = 0.0
        today_requests = 0
        active_alerts = 0
        try:
            today_prefix = _ep.datetime.now(timezone.utc).strftime("%Y-%m-%d")
            with _ep.get_session(self.engine) as session:
                row = (
                    session.query(
                        func.coalesce(func.sum(RequestModel.cost), 0.0),
                        func.count(RequestModel.id),
                    )
                    .filter(RequestModel.timestamp >= today_prefix)
                    .first()
                )
                if row:
                    today_cost = round(float(row[0] or 0.0), 6)
                    today_requests = int(row[1] or 0)
        except Exception:  # noqa: BLE001
            pass

        try:
            am = _ep.resolve_service("alert_manager", fallback=_ep.get_alert_manager)
            if am is not None:
                active_alerts = len(am.get_active_alerts() or [])
        except Exception:  # noqa: BLE001
            pass

        overall = "ok"
        if dead > 0 or active_alerts > 0:
            overall = "alert"
        elif degraded > 0:
            overall = "degraded"

        self._send_json({
            "status": overall,
            "active_streams": active_streams,
            "providers": {
                "healthy": healthy,
                "degraded": degraded,
                "dead": dead,
                "total": healthy + degraded + dead,
            },
            "today": {
                "cost_usd": today_cost,
                "requests": today_requests,
            },
            "active_alerts": active_alerts,
            "version": _lcp_version,
        })

    def _serve_circuit_breaker_reset(self):
        """POST /api/circuit-breaker/reset — force-reset a provider to healthy."""
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        provider = body.get("provider")
        base_url = body.get("base_url")
        profile = body.get("profile")
        if not provider or not base_url or not profile:
            self._send_json({"error": "missing provider, base_url, or profile"}, 400)
            return
        cb = _ep.resolve_service("circuit_breaker", fallback=_ep.get_circuit_breaker)
        cb.reset(provider, base_url, profile)
        self._audit("circuit_breaker.reset", provider=provider, profile=profile)
        self._send_json({"ok": True, "provider": provider, "profile": profile})

    # ── Cancelled plans ───────────────────────────────────────────────────

    def _cancelled_plan_of(self, provider: str):
        """Method form, kept for callers/tests that go through the instance."""
        return _plan_cancelled(self.config, provider)

    # ── Active health probing (health_prober.py) ──────────────────────────

    def _prober(self):
        from ...api.health_prober import get_health_prober
        from ...api.cost_cache import get_settings
        return get_health_prober(
            config=self.config,
            settings=_ep.resolve_service("settings", fallback=get_settings),
            breaker=_ep.resolve_service("circuit_breaker", fallback=_ep.get_circuit_breaker),
            credential_store=self._credentials(),
        )

    def _credentials(self):
        engine = getattr(self, "engine", None)
        return _ep.resolve_service("credential_store", fallback=lambda: _ep.get_credential_store(engine))

    def _serve_health_probe_status(self):
        """GET /api/providers/probe — is the prober running, and on what cadence?

        Reports what it would assess as well as what it last did, because the
        actionable question is "which configured pairs has nothing ever tested".
        """
        try:
            from ...api.health_prober import probe_once_targets
            p = self._prober()
            payload = {"ok": True, "prober": p.status(),
                       "targets": probe_once_targets(self.config)}
        except Exception as exc:  # noqa: BLE001 - never 500 the health page
            payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        self._send_json(payload)

    def _serve_health_probe_action(self):
        """POST /api/providers/probe — {"action": "check"} or {"action": "config", ...}.

        ``check`` runs one cycle now instead of waiting for the interval, because
        an operator looking at a stale cell wants it assessed immediately.
        ``config`` moves the cadence; both are audited.
        """
        from ...api.health_prober import SETTINGS_KEY, load_probe_config

        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        action = (body or {}).get("action")

        if action == "check":
            try:
                results = self._prober().probe_now()
            except Exception as exc:  # noqa: BLE001
                self._send_json({"error": f"{type(exc).__name__}: {exc}"}, 500)
                return
            self._audit("providers.health_probe_check", probed=len(results))
            self._send_json({"ok": True, "results": results})
            return

        if action == "config":
            from ...api.cost_cache import get_settings
            settings = _ep.resolve_service("settings", fallback=get_settings)
            if settings is None:
                self._send_json({"error": "settings store unavailable"}, 503)
                return
            cur = load_probe_config(settings)
            want = {"enabled": body.get("enabled", cur["enabled"]),
                    "interval_seconds": body.get("interval_seconds", cur["interval_seconds"]),
                    "timeout_seconds": body.get("timeout_seconds", cur["timeout_seconds"])}
            if not isinstance(want["enabled"], bool):
                self._send_json({"error": "'enabled' must be true or false"}, 400)
                return
            try:
                settings.set(SETTINGS_KEY, json.dumps(want))
            except Exception as exc:  # noqa: BLE001
                self._send_json({"error": f"could not save: {exc}"}, 500)
                return
            applied = load_probe_config(settings)
            self._audit("providers.health_probe_config", **applied)
            self._send_json({"ok": True, "effective": applied,
                             "note": "applies from the next cycle; no restart"})
            return

        self._send_json({"error": "action must be 'check' or 'config'"}, 400)

    # ── Provider health / failover / failure endpoints ────────────────────

    def _uptime_windows(self) -> dict:
        """Return uptime %, totals and failure breakdown for ALL pairs at once.

        One pass over the three windows instead of seven SQL round trips per
        provider/profile pair. The old shape called ``_uptime_for`` three times
        (each opening its own session and running two COUNTs) plus
        ``_failure_breakdown`` for every pair: ~7 queries × ~20 pairs = ~140
        statements, each a full scan of the ``requests`` table, which measured
        2.64 s on the live box with 189k rows and no index on
        ``(provider, profile, timestamp)``.

        Returns ``{(provider, profile): {"uptime_24h":%, "uptime_7d":%,
        "uptime_30d":%, "failures_24h": {error_type: count}}}``. A pair with no
        rows in a window is absent from the dict; the caller keeps its existing
        100.0 default so an idle provider still reads as healthy.
        """
        from sqlalchemy import and_, case, func

        now = _ep.datetime.now(timezone.utc)
        cut_24 = (now - timedelta(hours=24)).isoformat()
        cut_7d = (now - timedelta(hours=24 * 7)).isoformat()
        cut_30d = (now - timedelta(hours=24 * 30)).isoformat()
        out: dict = {}
        try:
            with _ep.get_session(self.engine) as session:
                # One grouped scan: three windowed totals + their success
                # counts, grouped by the pair. SUM(CASE…) is cheaper than three
                # separate queries because the table is read once.
                rows = session.query(
                    RequestModel.provider,
                    RequestModel.profile,
                    func.sum(case((RequestModel.timestamp >= cut_30d, 1), else_=0)),
                    func.sum(case((and_(RequestModel.timestamp >= cut_30d,
                                        RequestModel.success == 1), 1), else_=0)),
                    func.sum(case((RequestModel.timestamp >= cut_7d, 1), else_=0)),
                    func.sum(case((and_(RequestModel.timestamp >= cut_7d,
                                        RequestModel.success == 1), 1), else_=0)),
                    func.sum(case((RequestModel.timestamp >= cut_24, 1), else_=0)),
                    func.sum(case((and_(RequestModel.timestamp >= cut_24,
                                        RequestModel.success == 1), 1), else_=0)),
                ).filter(
                    RequestModel.timestamp >= cut_30d
                ).group_by(RequestModel.provider, RequestModel.profile).all()

                def _pct(total, ok):
                    total = int(total or 0)
                    if total == 0:
                        return None
                    return round(int(ok or 0) / total * 100, 2)

                for prov, prof, t30, o30, t7, o7, t24, o24 in rows:
                    out[(prov, prof)] = {
                        "uptime_24h": _pct(t24, o24),
                        "uptime_7d": _pct(t7, o7),
                        "uptime_30d": _pct(t30, o30),
                        "failures_24h": {},
                    }

                # Failure breakdown for the last 24 h, same session.
                frows = session.query(
                    RequestModel.provider,
                    RequestModel.profile,
                    RequestModel.error_type,
                    func.count(RequestModel.id),
                ).filter(
                    RequestModel.timestamp >= cut_24,
                    RequestModel.success == 0,
                ).group_by(
                    RequestModel.provider, RequestModel.profile, RequestModel.error_type
                ).all()
                for prov, prof, etype, cnt in frows:
                    cell = out.setdefault((prov, prof), {
                        "uptime_24h": None, "uptime_7d": None,
                        "uptime_30d": None, "failures_24h": {},
                    })
                    cell["failures_24h"][etype or "unknown"] = int(cnt)
        except Exception:  # noqa: BLE001 — a broken query must not 500 the page
            logger.warning("uptime_windows_failed", error=True)
        return out

    def _uptime_for(self, provider: str, profile: str, window_hours: int) -> float:
        """Return uptime % for a provider+profile over a rolling window.

        Kept for callers/tests that need a single figure; the provider-health
        endpoint uses :meth:`_uptime_windows` so it reads the table once.
        """
        from sqlalchemy import func
        cutoff = (_ep.datetime.now(timezone.utc) - timedelta(hours=window_hours)).isoformat()
        try:
            with _ep.get_session(self.engine) as session:
                total = session.query(func.count(RequestModel.id)).filter(
                    RequestModel.provider == provider,
                    RequestModel.profile == profile,
                    RequestModel.timestamp >= cutoff,
                ).scalar() or 0
                ok = session.query(func.count(RequestModel.id)).filter(
                    RequestModel.provider == provider,
                    RequestModel.profile == profile,
                    RequestModel.timestamp >= cutoff,
                    RequestModel.success == 1,
                ).scalar() or 0
        except Exception:
            return 100.0
        if total == 0:
            return 100.0
        return round(ok / total * 100, 2)

    def _failure_breakdown(self, provider: str, profile: str,
                           window_hours: int) -> dict:
        """Return failure counts grouped by error_type over a rolling window."""
        cutoff = (_ep.datetime.now(timezone.utc) - timedelta(hours=window_hours)).isoformat()
        from sqlalchemy import func
        try:
            with _ep.get_session(self.engine) as session:
                rows = session.query(
                    RequestModel.error_type,
                    func.count(RequestModel.id),
                ).filter(
                    RequestModel.provider == provider,
                    RequestModel.profile == profile,
                    RequestModel.timestamp >= cutoff,
                    RequestModel.success == 0,
                ).group_by(RequestModel.error_type).all()
        except Exception:
            return {}
        return {r[0] or "unknown": int(r[1]) for r in rows}

    # The payload is two grouped queries over an indexed table plus a breaker
    # walk — 40-60 ms — but the admin health page polls it every 10-15 s, so a
    # short TTL serves most polls from memory. Long enough to collapse a page's
    # burst of parallel fetches, short enough that a breaker transition shows
    # within one poll interval. ?refresh=1 bypasses it (the UI's reload button).
    _HEALTH_CACHE_TTL = 5.0
    _health_cache: tuple[float, dict] | None = None
    # Fingerprint of the configured providers/profiles the cached payload was
    # built for. Two handlers with different configs (tests, reloads) must not
    # share a cached matrix just because the TTL has not expired.
    _health_cache_key: tuple | None = None

    def _build_providers_health_payload(self, include_orphans: bool = False) -> dict:
        cb = _ep.resolve_service("circuit_breaker", fallback=_ep.get_circuit_breaker)
        summary = {"total": 0, "healthy": 0, "degraded": 0, "dead": 0,
                   "unprobeable": 0, "cancelled": 0}
        providers_out: dict[str, dict] = {}
        # Only pairs the gateway can actually route to are shown by default:
        # provider_health outlives deleted providers and renamed profiles, and
        # a matrix of 30 stale probe rows hides the handful of live lanes.
        cfg_providers = set((getattr(self.config, "providers", {}) or {}).keys())
        cfg_profiles = set((getattr(self.config, "profiles", {}) or {}).keys())
        # Every uptime % and 24 h failure breakdown for every pair, in two
        # grouped queries. This used to be ~7 full-table scans per pair.
        windows = self._uptime_windows()

        for key, h in cb.get_all_health().items():
            provider, url, profile = key
            if not include_orphans and (
                provider not in cfg_providers or profile not in cfg_profiles
            ):
                continue
            status = h["status"]
            cancel = _plan_cancelled(self.config, provider)
            # The stored breaker row predates the cancellation; showing it as
            # dead re-reports a failure the prober will never refresh.
            if cancel is not None:
                status = "cancelled"

            def _w(field, default):
                """Windowed figure for THIS pair, falling back to the old default.

                ``None`` from ``_uptime_windows`` means "no rows in the window",
                which is the same meaning the pre-batch code gave 100.0 (nothing
                was called, so nothing failed).
                """
                cell = windows.get((provider, profile))
                if not cell:
                    return default
                val = cell.get(field)
                return default if val is None else val

            summary["total"] += 1
            if status == "cancelled":
                summary["cancelled"] += 1
            elif status == "healthy":
                summary["healthy"] += 1
            elif status == "degraded":
                summary["degraded"] += 1
            elif status == "dead":
                summary["dead"] += 1
            tripped_until = None
            if h.get("tripped_until"):
                tripped_until = _ep.datetime.fromtimestamp(
                    h["tripped_until"], tz=timezone.utc
                ).isoformat()
            # Two configs can share a provider name and profile with different base
            # URLs (opencode's zen gateway and its OpenAI-compatible endpoint both
            # serve l2). Keying only by provider/profile made the second one
            # overwrite the first, so `summary.total` counted a provider that the
            # payload did not contain — the page showed 10 rows under a heading
            # claiming 11, and whichever entry lost was invisible.
            key = f"{provider}/{profile}"
            if key in providers_out:
                u = urlparse(url)
                suffix = (u.netloc + u.path).strip("/").rstrip("/")
                if suffix.endswith("/v1"):
                    suffix = suffix[:-3]
                key = f"{key} ({suffix})"
                n = 2
                while key in providers_out:
                    key = f"{provider}/{profile} ({suffix}) #{n}"
                    n += 1
            providers_out[key] = {
                "provider": provider,
                "profile": profile,
                "base_url": url,
                "status": status,
                "manual_override": h.get("manual_override"),
                "failures": h["consecutive_failures"],
                "last_success": h["last_success"],
                "last_failure": h["last_failure"],
                "last_failure_reason": h.get("last_failure_reason"),
                "tripped_until": tripped_until,
                "uptime_24h": _w("uptime_24h", 100.0),
                "uptime_7d": _w("uptime_7d", 100.0),
                "uptime_30d": _w("uptime_30d", 100.0),
                "failures_24h": _w("failures_24h", {}),
            }
            if cancel is not None:
                providers_out[key].update({
                    "plan_status": "cancelled",
                    "cancelled_at": cancel[0],
                    "cancelled_note": cancel[1],
                })

        # A pair the prober deliberately does NOT probe (a stdio wire has no HTTP
        # endpoint to call) must still appear. It is not healthy — nothing
        # answered — and it is not absent: it was assessed and found
        # unprobeable by design. Without this, Provider Health showed "no data"
        # for gemini-sub forever, which reads as "the monitor is broken" rather
        # than "this provider cannot be probed".
        try:
            prober = self._prober()
            for (prov, url, prof), why in prober.skipped_pairs().items():
                if not include_orphans and (
                    prov not in cfg_providers or prof not in cfg_profiles
                ):
                    continue
                key = f"{prov}/{prof}"
                if key in providers_out:
                    continue
                cancel = _plan_cancelled(self.config, prov)
                if cancel is not None:
                    # A cancelled plan has a target (it carries api_base) so the
                    # prober lists it as skipped; with no stored row of its own
                    # it must appear as cancelled, not as unprobeable.
                    summary["total"] += 1
                    summary["cancelled"] += 1
                    providers_out[key] = {
                        "provider": prov,
                        "profile": prof,
                        "base_url": url,
                        "status": "cancelled",
                        "manual_override": None,
                        "failures": 0,
                        "last_success": None,
                        "last_failure": None,
                        "last_failure_reason": why,
                        "tripped_until": None,
                        "uptime_24h": None,
                        "uptime_7d": None,
                        "uptime_30d": None,
                        "failures_24h": {},
                        "plan_status": "cancelled",
                        "cancelled_at": cancel[0],
                        "cancelled_note": cancel[1],
                    }
                    continue
                summary["total"] += 1
                summary["unprobeable"] += 1
                providers_out[key] = {
                    "provider": prov,
                    "profile": prof,
                    "base_url": url,
                    "status": "unprobeable",
                    "manual_override": None,
                    "failures": 0,
                    "last_success": None,
                    "last_failure": None,
                    "last_failure_reason": why,
                    "tripped_until": None,
                    "uptime_24h": None,
                    "uptime_7d": None,
                    "uptime_30d": None,
                    "failures_24h": {},
                }
        except Exception:  # noqa: BLE001 — never 500 the health page
            pass

        return {"summary": summary, "providers": providers_out}

    def _serve_providers_health_api(self):
        """GET /api/providers/health — all provider health with uptime + failures.

        Defaults to configured (provider, profile) pairs only; ?include_orphans=1
        includes stale rows left by deleted providers / renamed profiles.
        Served from a 5 s TTL cache (see _HEALTH_CACHE_TTL); ?refresh=1 rebuilds.
        """
        qs = parse_qs(urlparse(self.path).query)
        include_orphans = qs.get("include_orphans", ["0"])[0].lower() in ("1", "true", "yes")
        if include_orphans:
            # Orphan view is an explicit diagnostic toggle, not a poll target:
            # bypass the cache so a prune shows up immediately.
            self._send_json(self._build_providers_health_payload(include_orphans=True))
            return
        now = time.monotonic()
        key = (
            frozenset((getattr(self.config, "providers", {}) or {}).keys()),
            frozenset((getattr(self.config, "profiles", {}) or {}).keys()),
        )
        cached = HealthEndpoints._health_cache
        if (qs.get("refresh", ["0"])[0] not in ("1", "true")
                and cached is not None
                and HealthEndpoints._health_cache_key == key):
            built_at, payload = cached
            if (now - built_at) < HealthEndpoints._HEALTH_CACHE_TTL:
                self._send_json(payload)
                return
        payload = self._build_providers_health_payload()
        HealthEndpoints._health_cache = (now, payload)
        HealthEndpoints._health_cache_key = key
        self._send_json(payload)

    def _serve_providers_health_prune(self):
        """POST /api/providers/health/prune — delete stale provider_health rows.

        Always removes rows whose provider or profile is no longer configured.
        With ``{"include_stale_urls": true}`` also removes a configured pair's
        row whose base_url matches no configured endpoint when another row for
        the same pair does match (the retired duplicate-endpoint artefact).
        Audited; returns the number of rows deleted.
        """
        try:
            body = self._read_body()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        include_stale_urls = bool(body.get("include_stale_urls"))

        cfg_providers = getattr(self.config, "providers", {}) or {}
        cfg_profiles = getattr(self.config, "profiles", {}) or {}
        cb = _ep.resolve_service("circuit_breaker", fallback=_ep.get_circuit_breaker)
        engine = getattr(self, "engine", None) or getattr(cb, "_engine", None)

        from ...api.models import ProviderHealth, get_session
        if engine is not None:
            try:
                with get_session(engine) as session:
                    all_keys = [
                        (r.provider, r.base_url, r.profile)
                        for r in session.query(ProviderHealth).all()
                    ]
            except Exception as exc:  # noqa: BLE001
                self._send_json({"error": f"could not read provider_health: {exc}"}, 500)
                return
        else:
            all_keys = list(cb.get_all_health().keys())

        urls_by_pair: dict[tuple[str, str], set] = {}
        for prov, url, prof in all_keys:
            if prov in cfg_providers and prof in cfg_profiles:
                urls_by_pair.setdefault((prov, prof), set()).add(url)

        def _expected_urls(prov: str, prof: str) -> set:
            expected = set()
            pd = cfg_providers.get(prov)
            if isinstance(pd, dict) and pd.get("api_base"):
                expected.add(pd.get("api_base"))
            prof_cfg = cfg_profiles.get(prof) or {}
            for step in (prof_cfg.get("chain") or []):
                if (isinstance(step, dict) and step.get("provider") == prov
                        and step.get("base_url")):
                    expected.add(step["base_url"])
            return expected

        orphans: list[tuple] = []
        stale_urls: list[tuple] = []
        for prov, url, prof in all_keys:
            if prov not in cfg_providers or prof not in cfg_profiles:
                orphans.append((prov, url, prof))
            elif include_stale_urls:
                expected = _expected_urls(prov, prof)
                others = urls_by_pair.get((prov, prof), set()) - {url}
                if expected and url not in expected and (expected & others):
                    stale_urls.append((prov, url, prof))

        targets = orphans if not include_stale_urls else orphans + stale_urls
        for key in targets:
            health = getattr(cb, "_health", None)
            if isinstance(health, dict):
                health.pop(key, None)

        deleted = 0
        if engine is not None and targets:
            try:
                with get_session(engine) as session:
                    for prov, url, prof in targets:
                        deleted += session.query(ProviderHealth).filter_by(
                            provider=prov, base_url=url, profile=prof,
                        ).delete(synchronize_session=False)
                    session.commit()
            except Exception as exc:  # noqa: BLE001
                self._send_json({"error": f"prune failed: {exc}"}, 500)
                return
        elif engine is None:
            deleted = len(targets)

        HealthEndpoints._health_cache = None
        HealthEndpoints._health_cache_key = None
        self._audit(
            "providers.health_prune",
            deleted=deleted,
            orphans=len(orphans),
            stale_url_rows=len(stale_urls),
            include_stale_urls=include_stale_urls,
        )
        self._send_json({
            "ok": True,
            "deleted": deleted,
            "orphans_removed": len(orphans),
            "stale_url_rows_removed": len(stale_urls),
            "include_stale_urls": include_stale_urls,
        })

    def _serve_provider_failures_api(self, name: str):
        """GET /api/providers/{name}/failures?window=24h|7d|30d — breakdown by error_type."""
        qs = parse_qs(urlparse(self.path).query)
        window = qs.get("window", ["24h"])[0]
        window_hours = {"24h": 24, "7d": 24 * 7, "30d": 24 * 30}.get(window, 24)
        profile = qs.get("profile", [None])[0]

        from sqlalchemy import func
        cutoff = (_ep.datetime.now(timezone.utc) - timedelta(hours=window_hours)).isoformat()
        try:
            with _ep.get_session(self.engine) as session:
                q = session.query(
                    RequestModel.error_type,
                    func.count(RequestModel.id),
                ).filter(
                    RequestModel.provider == name,
                    RequestModel.timestamp >= cutoff,
                    RequestModel.success == 0,
                )
                if profile:
                    q = q.filter(RequestModel.profile == profile)
                rows = q.group_by(RequestModel.error_type).all()
        except Exception as exc:
            self._send_json({"error": str(exc)}, 500)
            return

        breakdown = {r[0] or "unknown": int(r[1]) for r in rows}
        total = sum(breakdown.values())
        # Normalized buckets for the chart (matches spec: timeout/5xx/rate_limit/auth).
        # Accept both exception-class names ("ProviderTimeoutError") and short
        # legacy names ("timeout") so seeded/older data also groups correctly.
        def _bucket(et: str) -> str:
            e = (et or "").lower()
            if "timeout" in e:
                return "timeout"
            if "credit" in e or "balance" in e or "insufficient" in e or "funds" in e:
                return "credits"
            if "rate" in e or "429" in e:
                return "rate_limit"
            if "auth" in e or "401" in e or "403" in e:
                return "auth"
            if "bad" in e or "400" in e or "invalid" in e:
                return "bad_request"
            if "internal" in e or "5" in e or "server" in e:
                return "internal_error"
            return "other"

        buckets = {"timeout": 0, "internal_error": 0, "rate_limit": 0,
                   "auth": 0, "bad_request": 0, "credits": 0, "other": 0}
        for et, n in breakdown.items():
            buckets[_bucket(et)] += n
        self._send_json({
            "provider": name,
            "window": window,
            "breakdown": breakdown,
            "buckets": buckets,
            "total": total,
        })

    def _serve_providers_failovers_api(self):
        """GET /api/providers/failovers?profile=&from=&to=&limit= — failover event log."""
        qs = parse_qs(urlparse(self.path).query)
        profile = qs.get("profile", [None])[0]
        from_provider = qs.get("from", [None])[0]
        to_provider = qs.get("to", [None])[0]
        try:
            limit = int(qs.get("limit", ["20"])[0])
        except ValueError:
            limit = 20
        limit = max(1, min(limit, 200))

        try:
            with _ep.get_session(self.engine) as session:
                q = session.query(FailoverEvent)
                if profile:
                    q = q.filter(FailoverEvent.profile == profile)
                if from_provider:
                    q = q.filter(FailoverEvent.from_provider == from_provider)
                if to_provider:
                    q = q.filter(FailoverEvent.to_provider == to_provider)
                rows = q.order_by(FailoverEvent.id.desc()).limit(limit).all()
                failovers = [
                    {
                        "id": r.id,
                        "timestamp": r.timestamp,
                        "profile": r.profile,
                        "from_provider": r.from_provider,
                        "to_provider": r.to_provider,
                        "reason": r.reason,
                        "error_message": r.error_message,
                    }
                    for r in rows
                ]
        except Exception as exc:
            self._send_json({"error": str(exc)}, 500)
            return
        self._send_json({"failovers": failovers})

    def _serve_provider_toggle(self, name: str):
        """POST /api/providers/{name}/toggle — body {profile, action: degrade|resume|kill}."""
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        profile = body.get("profile")
        action = body.get("action")
        if not profile or not action:
            self._send_json({"error": "missing 'profile' or 'action' field"}, 400)
            return
        if action not in ("degrade", "resume", "kill"):
            self._send_json({"error": "action must be 'degrade', 'resume', or 'kill'"}, 400)
            return

        # Resolve the provider's base_url for this profile
        base_url = None
        pcfg = self.config.profiles.get(profile, {})
        for step in pcfg.get("chain", []):
            if step.get("provider") == name:
                base_url = step.get("base_url") or \
                    self.config.providers.get(name, {}).get("api_base", "")
                break

        cb = _ep.resolve_service("circuit_breaker", fallback=_ep.get_circuit_breaker)
        if base_url:
            status = cb.force_status(name, base_url, profile, action)
            self._audit("provider.toggle", provider=name, profile=profile,
                        toggle=action, status=status)
            self._send_json({"ok": True, "provider": name, "profile": profile,
                             "action": action, "status": status})
        else:
            self._send_json({"error": f"provider '{name}' not found in profile '{profile}'"}, 404)

    def _serve_models(self, profile: str | None = None):
        # Collect all providers per model: {model_id: [provider_names]}
        model_providers = {}
        model_provider_seen = {}  # {model_id: set(provider_names)} for dedup
        model_owned_by = {}

        model_limits = self.config.model_limits

        # A provider whose plan is cancelled cannot serve, so it must not be
        # advertised as an option: a client that saw it would size/select against
        # a lane that always falls through. Same fact the router records as
        # reason "plan_cancelled".
        def _plan_cancelled(provider: str) -> bool:
            pdata = (getattr(self.config, "providers", None) or {}).get(provider) or {}
            return str(pdata.get("plan_status") or "").strip().lower() == "cancelled"

        profiles_iter = (
            [(profile, self.config.profiles[profile])]
            if profile
            else self.config.profiles.items()
        )

        for _prof_name, prof_cfg in profiles_iter:
            for step in prof_cfg["chain"]:
                mid = step["model"]
                provider = step["provider"]
                if _plan_cancelled(provider):
                    continue

                if mid not in model_provider_seen:
                    model_provider_seen[mid] = set()
                    model_providers[mid] = []

                if provider not in model_provider_seen[mid]:
                    model_provider_seen[mid].add(provider)
                    model_providers[mid].append(provider)

                # First-seen provider becomes owned_by
                if mid not in model_owned_by:
                    model_owned_by[mid] = provider

        models = []
        # ── Emit profile entries as virtual models ──
        for prof_name, prof_cfg in profiles_iter:
            chain = prof_cfg.get("chain", [])
            if not chain:
                continue
            # Only the steps that can actually serve count: a cancelled plan is
            # dropped before the floor is computed and before the option list is
            # built. A profile with nothing live left is not advertised at all.
            chain = [s for s in chain if not _plan_cancelled(s["provider"])]
            if not chain:
                continue

            profile_providers = []
            max_context = 0
            profile_description = ""
            profile_supports_vision = False

            for step in chain:
                mid = step["model"]
                provider = step["provider"]
                limits = model_limits.get(mid, {})
                ctx = limits.get("context_window", 128000)
                profile_providers.append({
                    "provider": provider,
                    "model": mid,
                    "context_length": ctx,
                    "supports_tools": True,
                })
                if ctx > max_context:
                    max_context = ctx
                if limits.get("supports_vision", False):
                    profile_supports_vision = True
                # Use first model's description as fallback
                if not profile_description and limits.get("description"):
                    profile_description = limits["description"]

            # CUR-407: advertise the FLOOR of the chain, not its ceiling. Any
            # step may serve a request, so a client that sizes to the largest
            # will one day fall through to a step that cannot hold it — which is
            # precisely how a 1.8M-token conversation got trimmed to ~48k on
            # every turn. Both numbers are returned so the ceiling stays visible.
            window = self.config.chain_context_window(chain)
            advertised = window["floor"] or max_context

            models.append({
                "id": prof_name,
                "object": "model",
                "owned_by": "lcp",
                "kind": "profile",
                "context_window": advertised,
                "max_model_len": advertised,
                "context_length": advertised,
                "chain_max_context": max_context,
                "supports_vision": profile_supports_vision,
                "description": profile_description or f"Profile with {len(chain)} provider(s) in chain",
                "providers": profile_providers,
            })

        self._send_json({"object": "list", "data": models})

    def _serve_errors(self):
        """Show recent errors from the database."""
        try:
            with _ep.get_session(self.engine) as session:
                recents = (
                    session.query(RequestModel)
                    .filter(RequestModel.success == 0)
                    .order_by(RequestModel.id.desc())
                    .limit(50)
                    .all()
                )
                errors_list = [
                    {
                        "timestamp": r.timestamp,
                        "profile": r.profile,
                        "error_type": r.error_type,
                    }
                    for r in recents
                ]
            self._send_json({"errors": errors_list})
        except Exception as e:
            self._send_json({"error": str(e)}, 500)

    def _serve_cache_stats(self):
        """Prompt cache hit/miss statistics."""
        cache = _ep.resolve_service("prompt_cache", fallback=_ep.get_prompt_cache)
        self._send_json(cache.stats)

    def _alert_metric_lines(self, engine) -> list:
        """Prometheus lines for the alert ledger.

        Two fixes, operator GO 2026-11-28, both measured on prod:
        - `lcp_alerts_open` counts DISTINCT dedup keys, not rows. The insert path
          only dedupes within a 300 s cooldown, so one dead lane regrew 20 duplicate
          rows in two hours and Grafana read ledger growth as 23 conditions.
        - `lcp_alert_oldest_open_timestamp_seconds` is published per provider. The
          single global scalar sat pinned at 2026-11-22 on funding-dry lanes, so the
          Grafana ">24h open" rule could never go quiet. The global series is kept
          until the rule is migrated to the labelled one.
        """
        from sqlalchemy import func

        from ...api.models import Alert as _Alert
        from ...api.models import get_session

        with _ep.get_session(engine) as s:
            rows = (
                s.query(_Alert.severity, func.count(func.distinct(_Alert.dedup_key)))
                .filter(_Alert.status == "firing")
                .group_by(_Alert.severity)
                .all()
            )
            firing = (
                s.query(_Alert.dedup_key, _Alert.timestamp)
                .filter(_Alert.status == "firing")
                .order_by(_Alert.timestamp.asc())
                .all()
            )

        def _ts(stamp):
            try:
                return _ep.datetime.fromisoformat(str(stamp)).timestamp()
            except Exception:
                return None

        out = [
            "# HELP lcp_alerts_open Distinct alert conditions currently firing",
            "# TYPE lcp_alerts_open gauge",
        ]
        total_open = 0
        for sev, cnt in rows:
            sev = (sev or "unknown")
            total_open += int(cnt or 0)
            out.append('lcp_alerts_open{severity="%s"} %d' % (sev, int(cnt or 0)))
        out.append('lcp_alerts_open{severity="all"} %d' % total_open)

        out.append(
            "# HELP lcp_alert_oldest_open_timestamp_seconds "
            "Firing time of the oldest still-firing alert, per provider and global (0 = none)"
        )
        out.append("# TYPE lcp_alert_oldest_open_timestamp_seconds gauge")
        ts = 0.0
        per_provider = {}
        for dedup_key, stamp in firing:
            t = _ts(stamp)
            if t is None:
                continue
            if ts == 0.0 or t < ts:
                ts = t
            # dedup_key shape: provider:{provider}:{base_url}:{status} — base_url
            # itself contains colons, so the provider is always segment 1.
            parts = (dedup_key or "").split(":")
            provider = parts[1].replace('"', "") if len(parts) >= 3 and parts[0] == "provider" else "other"
            if provider not in per_provider or t < per_provider[provider]:
                per_provider[provider] = t
        for provider, t in sorted(per_provider.items()):
            out.append('lcp_alert_oldest_open_timestamp_seconds{provider="%s"} %.3f' % (provider, t))
        out.append("lcp_alert_oldest_open_timestamp_seconds %.3f" % ts)
        return out

    def _breaker_metric_lines(self, engine) -> list:
        """Prometheus lines for breaker / provider health.

        Operator GO 2026-11-28: each open lane publishes a `reason` label,
        classified from the persisted `last_failure_reason` by
        `circuit_breaker.classify_reason`. Without it, Grafana could only express
        "funding" as a hard-coded provider name list — which misread the opencode
        subscription rejection as a provider fault. `reason` is empty while a lane
        is closed: a healthy lane has no reason.
        """
        from ...api.circuit_breaker import classify_reason
        from ...api.models import ProviderHealth as _PH
        from ...api.models import get_session

        with _ep.get_session(engine) as s:
            ph_rows = s.query(_PH).all()

        out = [
            "# HELP lcp_breaker_open Provider circuit breaker is open (1) or closed (0)",
            "# TYPE lcp_breaker_open gauge",
            "# HELP lcp_consecutive_failures Consecutive failures recorded for the provider lane",
            "# TYPE lcp_consecutive_failures gauge",
        ]
        for r in ph_rows:
            prov = (r.provider or "unknown").replace('"', "")
            prof = (r.profile or "").replace('"', "")
            is_open = 1 if (r.status or "") in ("dead", "degraded") else 0
            fails = int(r.consecutive_failures or 0)
            reason = classify_reason(r.last_failure_reason) if is_open else ""
            lbl = '{provider="%s",profile="%s",reason="%s"}' % (prov, prof, reason)
            out.append("lcp_breaker_open%s %d" % (lbl, is_open))
            out.append("lcp_consecutive_failures%s %d" % (lbl, fails))
        return out

    def _budget_metric_lines(self, engine) -> list:
        """Per-subject budget state and resolved policy for /metrics (CUR-104).

        Three families, named in the CUR-284 vocabulary (`lcp_*`, quoted labels,
        one series per subject so a lane cannot hide in a total):

            lcp_budget_spend_pct{profile,name}   current spend as % of the budget
            lcp_budget_exceeded{profile,name}    1 when the budget is exhausted
            lcp_budget_policy_pct{profile,side}  the EFFECTIVE threshold after the
                                                 subject layering: side=warning,
                                                 critical or block

        The policy series carries what the request path will actually enforce —
        `profile="all"` is the estate layer (defaults + the ``global`` subject),
        the sentinel pattern `lcp_alerts_open{severity="all}"` already uses.
        A subject with an override but zero budget rows still emits its policy:
        the config is real state even when nothing enforces it yet.
        """
        from ...api import subject_alerts

        out: list[str] = []
        subjects: set[str] = set()
        rows: list = []
        try:
            with _ep.get_session(engine) as session:
                rows = session.query(Budget).all()
        except Exception:  # noqa: BLE001 — no ledger, no state series
            rows = []

        out.append("# HELP lcp_budget_spend_pct Budget spend as percent of its limit")
        out.append("# TYPE lcp_budget_spend_pct gauge")
        out.append("# HELP lcp_budget_exceeded Budget is at or past its limit (1) or not (0)")
        out.append("# TYPE lcp_budget_exceeded gauge")
        for budget in rows:
            profile = (budget.profile or "all").replace('"', "")
            name = (budget.name or "").replace('"', "").replace("\\", "")
            labels = f'profile="{profile}",name="{name}"'
            pct = (budget.current_spend / budget.amount * 100.0) \
                if budget.amount and budget.amount > 0 else 0.0
            exceeded = 1 if (budget.status == "exceeded"
                             or (budget.amount and budget.amount > 0
                                 and budget.current_spend >= budget.amount)) else 0
            out.append("lcp_budget_spend_pct{%s} %.4f" % (labels, pct))
            out.append("lcp_budget_exceeded{%s} %d" % (labels, exceeded))
            if budget.profile:
                subjects.add(budget.profile)

        # The resolved policy per subject: stored overrides win over the
        # "global" layer, which wins over the built-in defaults. Subjects named
        # only in the settings store are emitted too — a policy with no budget
        # rows is configured, not absent.
        try:
            from ...api.cost_cache import get_settings  # local import: no cycle
            stored = subject_alerts.load(
                _ep.resolve_service("settings", fallback=get_settings))
        except Exception:  # noqa: BLE001 — no store: defaults only
            stored = {}
        subjects.update(s for s in stored if s != subject_alerts.GLOBAL_SUBJECT)

        out.append("# HELP lcp_budget_policy_pct Effective budget threshold percent per subject")
        out.append("# TYPE lcp_budget_policy_pct gauge")
        for subject in sorted(subjects):
            policy = subject_alerts.policy_for(
                subject, stored) if stored else dict(subject_alerts.DEFAULTS)
            profile = subject.replace('"', "")
            for side, key in (("warning", "warn_pct"), ("critical", "critical_pct"),
                              ("block", "block_pct")):
                out.append('lcp_budget_policy_pct{profile="%s",side="%s"} %.4f'
                           % (profile, side, float(policy.get(key) or 0)))
        # The estate layer, for the same reason `severity="all"` exists: a rule
        # that watches the default must have a series to watch.
        estate = dict(subject_alerts.DEFAULTS)
        if stored:
            estate = subject_alerts.policy_for("__estate__", {
                **stored, "__estate__": stored.get(subject_alerts.GLOBAL_SUBJECT) or {}})
        for side, key in (("warning", "warn_pct"), ("critical", "critical_pct"),
                          ("block", "block_pct")):
            out.append('lcp_budget_policy_pct{profile="all",side="%s"} %.4f'
                       % (side, float(estate.get(key) or 0)))
        return out

    def _serve_metrics(self):
        """Prometheus-compatible metrics endpoint."""
        from sqlalchemy import func

        try:
            with _ep.get_session(self.engine) as session:
                total_req = session.query(func.count(RequestModel.id)).scalar() or 0
                total_cost = session.query(func.sum(RequestModel.cost)).scalar() or 0
                failed = (
                    session.query(func.count(RequestModel.id))
                    .filter(RequestModel.success == 0)
                    .scalar() or 0
                )
        except Exception:
            total_req = 0
            total_cost = 0
            failed = 0

        cache = _ep.resolve_service("prompt_cache", fallback=_ep.get_prompt_cache)
        verifier = _ep.resolve_service("token_verifier", fallback=_ep.get_token_verifier)

        lines = [
            "# HELP lcp_requests_total Total requests processed",
            "# TYPE lcp_requests_total counter",
            f"lcp_requests_total {total_req}",
            "# HELP lcp_cost_total Total cost in USD",
            "# TYPE lcp_cost_total gauge",
            f"lcp_cost_total {total_cost}",
            "# HELP lcp_errors_total Total failed requests",
            "# TYPE lcp_errors_total counter",
            f"lcp_errors_total {failed}",
            "# HELP lcp_cache_hits_total Cache hits",
            "# TYPE lcp_cache_hits_total counter",
            f"lcp_cache_hits_total {cache.stats['hits']}",
            "# HELP lcp_cache_misses_total Cache misses",
            "# TYPE lcp_cache_misses_total counter",
            f"lcp_cache_misses_total {cache.stats['misses']}",
            "# HELP lcp_cache_entries Current cache entries",
            "# TYPE lcp_cache_entries gauge",
            f"lcp_cache_entries {cache.stats['entries']}",
            "# HELP lcp_token_warnings_total Token discrepancy warnings",
            "# TYPE lcp_token_warnings_total counter",
            f"lcp_token_warnings_total {verifier.stats['warnings']}",
        ]

        # ── Risk-carrying state (CUR-284) ──────────────────────────────────────
        # LCP does not alert (decision D-D, 2026-11-01) — it publishes. These are the
        # series that map to real risk and that were previously readable only by curling
        # /health or opening the alerts table. Every block is independently guarded so a
        # failure in one adds nothing and never breaks the endpoint.
        lines.extend(self._metrics_risk_lines())

        # ── Consumed refusals (CUR-395) ───────────────────────────────────────
        # The relay publishes sparkrelay_refusals_total; this is the other half:
        # what the gateway actually CONSUMED and acted on. Only the pair tells
        # "the engine refused us" apart from "the engine refused us and we
        # mishandled it" — one counter cannot, and that ambiguity is exactly
        # what hid the class of bug this workstream exists to end.
        try:
            from ...api import refusal as _refusal
            lines.extend(_refusal.metric_lines())
        except Exception:  # noqa: BLE001 — metrics must never break the endpoint
            pass

        # Admission at a provider's declared ceiling, split by outcome: waited
        # and got in, waited and gave up, and (recorded by the gate) would not
        # wait because the engine measured memory pressure. Without this, the
        # only trace of a queue is a log line.
        try:
            from ...api import capacity as _capacity
            lines.extend(_capacity.metric_lines())
        except Exception:  # noqa: BLE001
            pass

        # Empty turns (CUR-397). A provider that answers 2xx with nothing now
        # fails over, and a failover is visible only as a CONSEQUENCE — the
        # ledger records whoever served the retry, not who returned nothing. So
        # without this counter the defect leaves no trace a rule can read, and
        # "the model said nothing" stays invisible until an operator notices a
        # silent turn by hand.
        try:
            from ...api import empty_output as _empty_output
            lines.extend(_empty_output.metric_lines())
        except Exception:  # noqa: BLE001
            pass

        # Terminal failures by attributed provider (CUR-397). The ledger names the
        # provider; this makes that name alertable, so a new failure path that
        # forgets to attribute shows up as a rising provider="unknown" rate rather
        # than quietly degrading the data again.
        try:
            from ...api import failure_stats as _failure_stats
            lines.extend(_failure_stats.metric_lines())
        except Exception:  # noqa: BLE001
            pass

        # Auto Intent v2: classification outcomes (classifier / cache / coalesced /
        # error / shadow), classifier latency + cost, governance exclusions, routing
        # selections and fallbacks (live counters) plus a restart-proof window over
        # routing_decisions (24 h). A cache hit and a governance exclusion are both
        # invisible in the decision row alone — they exist only as counters.
        try:
            from ...api import intent_metrics as _intent_metrics
            from ...api.classification_cache import get_default_cache as _get_cls_cache
            try:
                _cls_cache = _get_cls_cache()
            except Exception:  # noqa: BLE001
                _cls_cache = None
            lines.extend(_intent_metrics.metric_lines(
                cache=_cls_cache, engine=self.engine if hasattr(self, "engine") else None))
        except Exception:  # noqa: BLE001
            pass


        body = "\n".join(lines) + "\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def _metrics_risk_lines(self) -> list[str]:
        """Risk-carrying series for /metrics (CUR-284).

        Each block is independently try/except'd: a broken source contributes no lines
        rather than an exception, because a metrics endpoint that 500s is worse than one
        missing a family — the scrape target drops to `down` and every rule built on it
        silently stops evaluating.
        """
        from sqlalchemy import func
        out: list[str] = []

        # Alerts: what is open, by severity, and how old the oldest one is.
        # The point is the AGE. Measured 2026-11-27: 922 alerts firing, 779 critical,
        # oldest open since 2026-10-24 — a 34-day-old "critical" that nothing surfaced.
        try:
            out.extend(self._alert_metric_lines(self.engine))
        except Exception:
            pass

        # Breaker / provider health: the "6.5-hour wedged worker" class. One series per
        # (provider, profile) so a single dead lane cannot hide inside a healthy total.
        try:
            out.extend(self._breaker_metric_lines(self.engine))
        except Exception:
            pass

        # Budget state and the EFFECTIVE per-subject policy (R10): the same
        # lane isolation as the breaker series, plus the resolved thresholds a
        # subject actually enforces — so an override that silently lost the
        # layering fight is visible in Grafana, not just in the settings row.
        try:
            out.extend(self._budget_metric_lines(self.engine))
        except Exception:
            pass

        # Spend per profile — a gauge, not the monotonic global counter, so a rule can
        # compare it to a ceiling. Recorded since the budgets table carries `profile`.
        try:
            with _ep.get_session(self.engine) as s:
                spend = (
                    s.query(RequestModel.profile, func.sum(RequestModel.cost))
                    .group_by(RequestModel.profile)
                    .all()
                )
            # counter, not gauge: monotonic within a DB lifetime (it only resets if the
            # costs DB is rebuilt), so increase()/rate() give a real spend RATE per profile.
            # That is what makes "one lane is eating the estate" visible without inventing
            # an absolute ceiling — a share-of-spend rule needs no budget policy to be true.
            out.append("# HELP lcp_spend_usd_total Cumulative spend in USD per profile")
            out.append("# TYPE lcp_spend_usd_total counter")
            for prof, amt in spend:
                p = (prof or "unknown").replace('"', "")
                out.append('lcp_spend_usd_total{profile="%s"} %.6f' % (p, float(amt or 0)))
        except Exception:
            pass

        return out


    def _serve_export(self):
        """CSV export of cost data."""
        try:
            with _ep.get_session(self.engine) as session:
                q = session.query(RequestModel).order_by(RequestModel.id.desc())
                rows = q.limit(min(1000, 10000)).all()

            csv_lines = [
                "timestamp,profile,model,provider,prompt_tokens,completion_tokens,"
                "cache_hit_tokens,cache_miss_tokens,cost,latency_ms,success,error_type"
            ]
            for r in rows:
                csv_lines.append(
                    f"{r.timestamp},{r.profile},{r.model},{r.provider},"
                    f"{r.prompt_tokens},{r.completion_tokens},{r.cache_hit_tokens},"
                    f"{r.cache_miss_tokens},{r.cost},{r.latency_ms},{r.success},"
                    f"{r.error_type or ''}"
                )

            body = "\n".join(csv_lines)
            self.send_response(200)
            self.send_header("Content-Type", "text/csv")
            self.send_header("Content-Disposition", "attachment; filename=lcp-export.csv")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))
        except Exception as e:
            self._send_json({"error": str(e)}, 500)
