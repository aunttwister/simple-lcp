"""Entity-owned HTTP endpoint mixin(s): Server-rendered HTML pages, traffic/logs, memory, and evidence export."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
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


class DashboardEndpoints:
    """The merged pages (M2): Activity, Models, Profiles, Alerts, Setup."""

    config: Any
    engine: Any
    headers: Any
    _send_json: Any
    send_response: Any
    send_header: Any
    end_headers: Any
    wfile: Any

    # ── M2 shared page plumbing ──────────────────────────────────────────────
    def _qs(self) -> dict:
        """Query-string params as a flat dict (first value wins)."""
        from urllib.parse import parse_qs, urlsplit
        return {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}

    def _send_html(self, html: str):
        """Send a rendered page, revalidatable.

        A page is dynamic, so it must not be cached blindly — but it usually has
        not changed since the same operator last loaded it a minute ago, and the
        body is now small enough (the per-page scripts moved to static assets)
        that the remaining cost is mostly the round trip. A strong ETag over the
        rendered bytes plus ``Cache-Control: no-cache`` (cache, but revalidate)
        turns a repeat navigation into a 304 with no body, while any real change
        — new numbers, a new tab, a new provider — changes the hash and sends the
        page.
        """
        raw = html.encode("utf-8")
        etag = '"' + hashlib.md5(raw, usedforsecurity=False).hexdigest() + '"'

        inm = (self.headers.get("If-None-Match") or "").strip()
        if inm and inm == etag:
            try:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Vary", "Accept-Encoding, Cookie")
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            return

        body, enc_headers = self._encode_body(raw, "text/html")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Vary", "Accept-Encoding, Cookie")
        for name, value in enc_headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location: str, code: int = 302):
        """Send the visitor to the page that now owns this content (M2).

        A 302 rather than a 301: these are UI re-organisations, and a permanent
        redirect would be cached by browsers long after the layout settles.
        """
        self.send_response(code)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _host_headers(self) -> dict:
        """The Host / scheme pair the overview needs to build share links."""
        host = self.headers.get("Host", "localhost:8734")
        scheme = "https" if (
            self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip() == "https"
            or self.headers.get("X-Forwarded-Scheme") == "https"
        ) else "http"
        return {"Host": host, "X-Forwarded-Proto": scheme}

    def _serve_traffic_page(self):
        """Server-rendered unified Traffic page (?tab=conversations|requests|decisions|evidence)."""
        from ...ui.pages import render_traffic_page
        self._send_html(render_traffic_page(self.config, self.engine, self._qs(), self._host_headers()))

    def _serve_conversation_view_page(self):
        """One conversation, full window — the panel's "Pop out" target.

        ``?cid=`` picks the conversation. Deliberately NOT auth-gated separately
        or rendered differently from the /traffic lane: it is the same aside and
        the same script, so the pop-out cannot show something the lane would not.
        """
        from ...ui.pages import render_conversation_standalone
        self._send_html(render_conversation_standalone(
            self.config, self.engine, self._qs(), self._host_headers()))

    def _serve_spend_page(self):
        """Server-rendered unified Spend & Alerts page (?tab=usage|budgets|alerts)."""
        from ...ui.pages import render_spend_page
        self._send_html(render_spend_page(self.config, self.engine, self._qs()))

    def _serve_activity_page(self):
        """Legacy /activity — redirects cleanly to /traffic (or / for overview)."""
        qs = self._qs()
        tab = str(qs.get("tab") or qs.get("view") or "").strip().lower()
        view = str(qs.get("view") or "").strip().lower()
        if tab == "overview":
            target = "/"
            if qs.get("profile"):
                from urllib.parse import quote
                target += "?profile=" + quote(str(qs["profile"]))
            self._redirect(target)
            return
        if tab == "conversations" or view == "conversations":
            from urllib.parse import urlencode
            q = {k: v for k, v in qs.items()
                 if k in ("profile", "q", "per", "sort", "page")}
            self._redirect("/traffic" + (("?" + urlencode(q)) if q else ""))
            return
        if tab == "evidence":
            self._redirect("/traffic?tab=evidence")
            return
        if view == "providers":
            self._redirect("/traffic?tab=decisions")
            return
        self._redirect("/traffic?tab=requests")






    def _serve_home_page(self):
        """Server-rendered Overview homepage — ``/`` (CUR-330).

        ``?period=7|14|30|90|all`` selects the date window every card, trend and
        breakdown is computed over (default 14). ``?profile=`` scopes the page —
        the old per-profile dropdown is gone, but the URL it produced keeps
        working.
        """
        qs = self._qs()
        from ...ui.pages import render_home_page
        self._send_html(render_home_page(
            self.config, self.engine, self._host_headers(),
            profile_filter=qs.get("profile") or None,
            period=qs.get("period") or "14"))

    def _serve_conversations_page(self):
        """Legacy /conversations — redirects to /traffic preserving filter query params."""
        from urllib.parse import urlencode
        q = self._qs()
        target = "/traffic" + (("?" + urlencode(q)) if q else "")
        self._redirect(target)

    def _serve_conversations_json(self):
        """``/api/conversations`` — a page of the history table, as JSON."""
        from ...ui.pages import conversations_payload
        self._send_json(conversations_payload(self.config, self.engine, self._qs()))

    def _serve_conversation_messages_json(self):
        """``/api/conversations/messages?cid=…`` — one conversation's transcript.

        ``after=<seq>&limit=<n>`` is the live tail: rows newer than ``seq``,
        oldest first, for the panel's poll while a conversation is open. Without
        ``after`` the call is unchanged (the newest ``limit`` of the transcript).
        A bad number is a 400, not a silent full fetch — a poll loop falling back
        to the whole transcript on every tick is the failure this prevents.
        """
        from ...api import conv_store
        cid = self._qs().get("cid")
        if not cid:
            self._send_json({"error": "cid required"}, 400)
            return
        qs = self._qs()
        kwargs = {}
        for key, default in (("limit", None), ("after", None), ("before", None)):
            raw = qs.get(key)
            if raw in (None, ""):
                continue
            try:
                val = int(raw)
            except (TypeError, ValueError):
                self._send_json({"error": f"{key} must be an integer"}, 400)
                return
            if val < 0:
                self._send_json({"error": f"{key} must not be negative"}, 400)
                return
            if default is not None and val == 0:
                val = default
            kwargs[key] = val
        if "limit" in kwargs and not kwargs["limit"]:
            kwargs.pop("limit")
        self._send_json(conv_store.messages_view(str(cid), **kwargs))

    def _serve_conversation_audit_json(self):
        """``/api/conversations/audit?cid=…`` — what was done in a conversation."""
        from ...api import conv_store
        cid = self._qs().get("cid")
        if not cid:
            self._send_json({"error": "cid required"}, 400)
            return
        self._send_json(conv_store.conversation_audit(str(cid)))

    def _serve_in_progress_page(self):
        """Legacy /in-progress — redirects to /traffic."""
        self._redirect("/traffic")

    def _serve_in_progress_json(self):
        """``/api/in-progress`` — the payload the page's own refresh loop polls."""
        from ...ui.pages import in_progress_payload
        self._send_json(in_progress_payload(self.engine))

    def _serve_dashboard(self, profile_filter: str | None = None):
        """Legacy /dashboard and /{profile}/dashboard — CUR-330 moved the overview
        to ``/``. A 302 (not 301): a UI re-organisation must not be cached forever."""
        target = "/"
        if profile_filter:
            from urllib.parse import quote
            target += "?profile=" + quote(profile_filter)
        self._redirect(target)

    def _serve_logs_page(self):
        """Legacy /logs — redirects to /traffic?tab=requests (or decisions)."""
        from urllib.parse import urlencode
        q = self._qs()
        view = str(q.pop("view", "") or "").strip().lower()
        q["tab"] = "decisions" if view == "providers" else "requests"
        self._redirect("/traffic?" + urlencode(q))

    def _serve_alerts_page(self):
        """Legacy /alerts — redirects to /spend?tab=alerts."""
        self._redirect("/spend?tab=alerts")

    def _serve_models_page(self):
        """Legacy /models — redirects to /providers."""
        q = self._qs()
        if str(q.get("tab") or "").strip().lower() == "providers":
            self._redirect("/providers")
            return
        self._redirect("/providers?tab=capabilities")

    def _serve_routing_definitions_page(self):
        """Legacy /routing-definitions — routing lives with Profiles."""
        self._redirect("/profiles")

    def _serve_model_limits_api(self):
        """GET /api/models/limits — the capability flags the vision gate reads.

        One row per ``model_limits`` entry: what the model may do (vision,
        thinking), its context window, and which providers and profile lanes use
        it — so a flag that closes a lane is visible where the lane is defined.
        """
        cfg = self.config
        limits = cfg.model_limits or {}

        model_providers: dict[str, list[str]] = {}
        model_lanes: dict[str, list[str]] = {}
        for lane, pcfg in (cfg.profiles or {}).items():
            for step in pcfg.get("chain", []):
                mid = step.get("model")
                if not mid:
                    continue
                prov = step.get("provider")
                if prov and prov not in model_providers.setdefault(mid, []):
                    model_providers[mid].append(prov)
                if lane not in model_lanes.setdefault(mid, []):
                    model_lanes[mid].append(lane)

        rows = []
        for mid, entry in limits.items():
            if not isinstance(entry, dict):
                continue
            rows.append({
                "model": mid,
                "context_window": entry.get("context_window"),
                "max_output_tokens": entry.get("max_output_tokens"),
                "supports_vision": bool(entry.get("supports_vision", False)),
                "supports_thinking": bool(entry.get("supports_thinking", False)),
                "description": entry.get("description", ""),
                "providers": model_providers.get(mid, []),
                "lanes": model_lanes.get(mid, []),
            })
        rows.sort(key=lambda r: str(r["model"]).lower())
        self._send_json({
            "models": rows,
            "providers": sorted((cfg.providers or {}).keys()),
        })

    def _serve_model_limits_update_api(self):
        """POST /api/models/limits {model, supports_vision?, …} — set a flag.

        Writes through the live Config object, so the change is in force for the
        very next request (no restart): the vision gate reads
        ``config.model_limits`` directly.
        """
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        model = str(body.get("model") or "").strip()
        if not model:
            self._send_json({"error": "missing 'model'"}, 400)
            return
        cfg = self.config
        limits = cfg.raw.setdefault("model_limits", {})
        entry = limits.setdefault(model, {})
        changed = []
        for key in ("supports_vision", "supports_thinking"):
            if key in body:
                entry[key] = bool(body[key])
                changed.append(key)
        for key in ("context_window", "max_output_tokens"):
            if key in body and body[key] is not None:
                try:
                    entry[key] = int(body[key])
                    changed.append(key)
                except (TypeError, ValueError):
                    self._send_json({"error": f"{key} must be an integer"}, 400)
                    return
        if "description" in body:
            entry["description"] = str(body["description"])
            changed.append("description")
        cfg.save()
        logger.info("model_limits_updated", model=model, fields=sorted(changed))
        self._send_json({"ok": True, "model": model, "changed": sorted(changed),
                         "entry": entry})

    def _serve_model_limits_probe_api(self):
        """POST /api/models/limits/probe {model, provider?, apply?}

        Send the fixture image to the model and report whether it read it back.
        With ``apply=true`` the verified answer is written to the flag — that is
        how a capability stops being an assumption (CUR-144).
        """
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        model = str(body.get("model") or "").strip()
        if not model:
            self._send_json({"error": "missing 'model'"}, 400)
            return
        cfg = self.config
        provider = str(body.get("provider") or "").strip()
        if not provider:
            # Default: the first provider in any lane chain that serves it.
            for _lane, pcfg in (cfg.profiles or {}).items():
                for step in pcfg.get("chain", []):
                    if step.get("model") == model:
                        provider = step.get("provider")
                        break
                if provider:
                    break
        if not provider:
            self._send_json(
                {"error": f"no provider serves {model} — pass 'provider'"},
                400)
            return
        pdata = (cfg.providers or {}).get(provider)
        if not pdata:
            self._send_json({"error": f"unknown provider {provider}"}, 400)
            return
        api_base = (pdata.get("api_base") or "").rstrip("/")
        ssrf = _ep._validate_api_base_destination(api_base)
        if ssrf:
            self._send_json({"error": f"api_base not allowed: {ssrf}"}, 400)
            return
        store = _ep._credential_store_for(self)
        api_key = None
        if store is not None:
            api_key = store.get(provider) or None
        from ...api.model_capabilities import probe_vision
        result = probe_vision(api_base, api_key, model, timeout=60,
                              browser_headers=_browser_headers(api_base))
        vision = result.get("status") == "vision"
        applied = False
        if body.get("apply") and result.get("status") in ("vision", "no_vision"):
            limits = cfg.raw.setdefault("model_limits", {})
            entry = limits.setdefault(model, {})
            entry["supports_vision"] = vision
            cfg.save()
            applied = True
            logger.info("model_vision_probed", model=model, provider=provider,
                        supports_vision=vision, applied=True)
        self._send_json({
            "model": model,
            "provider": provider,
            "status": result.get("status"),
            "supports_vision": vision,
            "applied": applied,
            "snippet": result.get("snippet", ""),
            "duration_ms": result.get("duration_ms"),
            "error": result.get("error"),
        })











    def _serve_daily_costs_api(self):
        """API endpoint: daily costs as JSON."""
        from sqlalchemy import func

        try:
            with _ep.get_session(self.engine) as session:
                rows = (
                    session.query(
                        func.substr(RequestModel.timestamp, 1, 10).label("date"),
                        func.coalesce(func.sum(RequestModel.cost), 0).label("cost"),
                        func.count(RequestModel.id).label("requests"),
                    )
                    .group_by(func.substr(RequestModel.timestamp, 1, 10))
                    .order_by(func.substr(RequestModel.timestamp, 1, 10).desc())
                    .limit(90)
                    .all()
                )
            data = [{"date": r.date, "cost": float(r.cost), "requests": r.requests} for r in rows]
            self._send_json({"daily_costs": data})
        except Exception as e:
            self._send_json({"error": str(e)}, 500)

    def _serve_recent_requests_api(self):
        """API endpoint: last 100 requests as JSON (with tokens + cache savings)."""
        try:
            with _ep.get_session(self.engine) as session:
                rows = (
                    session.query(RequestModel)
                    .order_by(RequestModel.id.desc())
                    .limit(100)
                    .all()
                )
            data = [
                {
                    "timestamp": r.timestamp,
                    "profile": r.profile,
                    "model": r.model,
                    "provider": r.provider,
                    "prompt_tokens": r.prompt_tokens,
                    "completion_tokens": r.completion_tokens,
                    "cache_hit_tokens": r.cache_hit_tokens,
                    "cache_miss_tokens": r.cache_miss_tokens,
                    "cost": r.cost,
                    "saved": _savings_for_model(self.config, str(r.model), int(r.cache_hit_tokens)),
                    "latency_ms": r.latency_ms,
                    "success": bool(r.success),
                    "error_type": r.error_type,
                    "error_detail": r.error_detail,
                }
                for r in rows
            ]
            self._send_json({"requests": data})
        except Exception as e:
            self._send_json({"error": str(e)}, 500)

    def _serve_logs_api(self):
        """API endpoint: filterable, paginated request logs.

        Query params: profile, provider, status (all/success/error),
                      limit (default 100), offset (default 0), sort (asc/desc).
        """
        from sqlalchemy import func

        qs = parse_qs(urlparse(self.path).query)
        profile = qs.get("profile", [None])[0]
        provider = qs.get("provider", [None])[0]
        status = qs.get("status", ["all"])[0]
        limit = min(int(qs.get("limit", ["100"])[0]), 1000)
        offset = int(qs.get("offset", ["0"])[0])
        sort_order = (qs.get("sort", ["desc"])[0] or "desc").lower()
        order_col = RequestModel.id.desc() if sort_order == "desc" else RequestModel.id.asc()

        try:
            with _ep.get_session(self.engine) as session:
                filters = []
                if profile:
                    filters.append(RequestModel.profile == profile)
                if provider:
                    filters.append(RequestModel.provider == provider)
                if status == "success":
                    filters.append(RequestModel.success == 1)
                elif status == "error":
                    filters.append(RequestModel.success == 0)

                total_q = session.query(func.count(RequestModel.id))
                rows_q = session.query(RequestModel)

                for f in filters:
                    total_q = total_q.filter(f)
                    rows_q = rows_q.filter(f)

                total = total_q.scalar() or 0
                rows = rows_q.order_by(order_col).offset(offset).limit(limit).all()

                # Distinct profiles and providers for filter dropdowns
                profiles_q = session.query(
                    RequestModel.profile, func.count(RequestModel.id).label("n")
                ).group_by(RequestModel.profile).order_by(func.count(RequestModel.id).desc())
                providers_q = session.query(
                    RequestModel.provider, func.count(RequestModel.id).label("n")
                ).group_by(RequestModel.provider).order_by(func.count(RequestModel.id).desc())

                log_rows = []
                for r in rows:
                    log_rows.append({
                        "id": r.id,
                        "timestamp": r.timestamp,
                        "profile": r.profile,
                        "model": r.model,
                        "provider": r.provider,
                        "prompt_tokens": r.prompt_tokens,
                        "completion_tokens": r.completion_tokens,
                        "cache_hit_tokens": r.cache_hit_tokens,
                        "cache_miss_tokens": r.cache_miss_tokens,
                        "cost": r.cost,
                        "saved": _savings_for_model(self.config, r.model, r.cache_hit_tokens),
                        "latency_ms": r.latency_ms,
                        "success": bool(r.success),
                        "error_type": r.error_type,
                        "error_detail": r.error_detail,
                    })

            self._send_json({
                "total": total,
                "limit": limit,
                "offset": offset,
                "rows": log_rows,
                "profiles": [{"name": p.profile, "count": p.n} for p in profiles_q.all()],
                "providers": [{"name": p.provider, "count": p.n} for p in providers_q.all()],
            })
        except Exception as e:
            self._send_json({"error": str(e)}, 500)

    def _serve_keys_dashboard(self):
        """Legacy /keys — API keys live on each profile; land on the directory."""
        self._redirect("/profiles")

    def _serve_providers_page(self):
        """Server-rendered Providers page (?tab=health|config|routing|capabilities).

        CUR-358 (2026-11-25): promoted from a tab of Models to its own page, because a
        provider is a subject — an endpoint, a credential, a family, a health record —
        not "where a model comes from". The redirect that used to live here is gone;
        ``/models?tab=providers`` now redirects TO this.
        """
        from ...ui.pages import render_providers_page
        self._send_html(render_providers_page(self.config, self.engine, self._qs()))

    def _serve_profiles_page(self):
        """Server-rendered Profiles page — the profile cards, and Config (M2c).

        M2b carried API Keys and Cron as tabs here. M2c moved both under the
        profile they describe (``/profiles/<name>``), so a request for the old tab
        lands on the directory rather than rendering a tab that no longer exists.
        """
        from ...ui.pages import render_profiles_page
        tab = str((self._qs() or {}).get("tab") or "").strip().lower()
        if tab in ("keys", "cron"):
            self._redirect("/profiles")
            return
        self._send_html(render_profiles_page(self.config, self.engine, self._qs()))

    def _serve_profile_detail_page(self, name: str):
        """Server-rendered level-3 page: one profile, five tabs (M2c).

        The name is handed to the renderer, which validates it before using it as
        a path or a config key — a bad name produces a page, not a traceback.
        """
        from ...ui.pages import render_profile_detail_page
        self._send_html(render_profile_detail_page(self.config, self.engine, name, self._qs()))

    def _serve_profile_avatar(self, name: str):
        """GET /api/profiles/{name}/avatar — the stored picture, or 404.

        A 404 rather than a placeholder image: the browser falls back to the
        initials the page already rendered, so "no picture" needs no bytes.
        """
        from ...api import profile_data
        try:
            found = profile_data.avatar_for(name)
        except profile_data.BadProfileName:
            found = None
        if not found:
            self._send_json({"error": "no avatar"}, 404)
            return
        path, ctype = found
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError:
            self._send_json({"error": "avatar unreadable"}, 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        # Replaceable by design, so a stale face must not survive in a cache.
        self.send_header("Cache-Control", "no-cache, max-age=0, must-revalidate")
        self.end_headers()
        self.wfile.write(data)

    def _serve_profile_avatar_put(self, name: str):
        """POST /api/profiles/{name}/avatar — store a picture sent as base64 JSON.

        Base64 in a JSON body rather than multipart: the HTTP layer here is a
        hand-rolled stdlib handler with no multipart parser, and writing one to
        accept a 256 KB profile picture would be the wrong trade. The content type
        is validated against the decoded bytes, never trusted.
        """
        from ...api import profile_data
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        raw = str(body.get("data_base64") or "")
        if raw.startswith("data:"):
            raw = raw.split(",", 1)[-1]
        try:
            data = base64.b64decode(raw, validate=True)
        except Exception:
            self._send_json({"ok": False, "error": "data_base64 is not valid base64"}, 400)
            return
        try:
            result = profile_data.save_avatar(name, str(body.get("content_type") or ""), data)
        except profile_data.BadProfileName:
            self._send_json({"ok": False, "error": "invalid profile name"}, 400)
            return
        except ValueError as e:
            self._send_json({"ok": False, "error": str(e)}, 400)
            return
        self._audit("profile.avatar_set", profile=name)
        self._send_json(result)

    def _serve_profile_avatar_delete(self, name: str):
        """DELETE /api/profiles/{name}/avatar — forget the picture."""
        from ...api import profile_data
        try:
            result = profile_data.delete_avatar(name)
            self._audit("profile.avatar_delete", profile=name)
            self._send_json(result)
        except profile_data.BadProfileName:
            self._send_json({"ok": False, "error": "invalid profile name"}, 400)


class MemoryEndpoints:
    """Per-profile semantic memory API: retain / recall / forget / count.

    Routes: ``/{profile}/memory/{action}``. Uses the same auth model as chat
    completions (profile ``auth_required``). Returns 501 with a Setup hint
    when the memory module is not installed/active.
    """

    config: Any
    engine: Any
    headers: Any
    _send_json: Any
    _read_body: Any

    _MEMORY_ACTIONS = ("retain", "recall", "forget", "count")

    def _memory_profile(self) -> str | None:
        """Return the profile from a ``/{profile}/memory/...`` path, or None."""
        path = self.path.rstrip("/")
        parts = path.split("/")
        if len(parts) >= 4 and parts[1] in self.config.profiles and parts[2] == "memory":
            return parts[1]
        return None

    def _memory_auth(self, profile: str) -> bool:
        """Validate the profile key like chat completions. Returns True when ok."""
        profile_cfg = self.config.get_profile(profile) or {}
        if not profile_cfg.get("auth_required", True):
            return True
        auth_header = self.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            self._send_json({"error": {"code": "LCP-4010",
                                       "message": "API key required for this profile."}}, 401)
            return False
        raw_key = auth_header[7:]
        try:
            from ...api.key_manager import get_key_manager
            km = _ep.resolve_service("key_manager", fallback=get_key_manager)
            if km is None:
                self._send_json({"error": {"code": "LCP-5001", "message": "internal error"}}, 500)
                return False
            key_info = km.validate_key(raw_key)
            if key_info is None:
                self._send_json({"error": {"code": "LCP-4011",
                                           "message": "invalid or revoked API key"}}, 401)
                return False
            allowed = key_info.get("allowed_profiles")
            if allowed:
                allowed_list = [p.strip() for p in allowed.split(",") if p.strip()]
                if profile not in allowed_list:
                    self._send_json({"error": {"code": "LCP-4030",
                                               "message": f"key does not have access to profile '{profile}'"}}, 403)
                    return False
            return True
        except Exception as exc:  # noqa: BLE001
            logger.error("memory_auth_failed", error=str(exc), profile=profile)
            self._send_json({"error": {"code": "LCP-5001", "message": "internal error"}}, 500)
            return False

    def _memory_backend_or_501(self):
        """Return the active backend or send a 501 + None."""
        try:
            from ...api.memory import get_memory
            backend = _ep.resolve_service("memory", fallback=get_memory)
        except Exception:
            backend = None
        if backend is None:
            self._send_json({
                "error": {
                    "code": "LCP-5010",
                    "message": "Memory plugin is not installed or disabled — "
                               "rebuild with WITH_MEMORY=1 to enable the Memory (LanceDB) module.",
                }
            }, 501)
            return None
        return backend

    def _serve_memory_api(self, profile: str, action: str):
        """Dispatch one memory action for a profile."""
        if action not in self._MEMORY_ACTIONS:
            self._send_json({"error": f"unknown memory action: {action}"}, 404)
            return
        if not self._memory_auth(profile):
            return
        backend = self._memory_backend_or_501()
        if backend is None:
            return

        try:
            if action == "count":
                self._send_json({"count": backend.count(profile)})
                return

            try:
                body = self._read_body()
            except Exception:
                self._send_json({"error": "invalid JSON body"}, 400)
                return

            if action == "retain":
                content = (body.get("content") or "").strip()
                if not content:
                    self._send_json({"error": "missing 'content' field"}, 400)
                    return
                memory_id = backend.retain(
                    content,
                    metadata=body.get("metadata"),
                    tags=body.get("tags"),
                    profile=profile,
                )
                self._send_json({"memory_id": memory_id})
            elif action == "recall":
                query = (body.get("query") or body.get("content") or "").strip()
                if not query:
                    self._send_json({"error": "missing 'query' field"}, 400)
                    return
                top_k = int(body.get("top_k", 10) or 10)
                results = backend.recall(
                    query, top_k=top_k,
                    tag_filter=body.get("tag_filter"),
                    profile=profile,
                )
                self._send_json({"results": results})
            elif action == "forget":
                memory_id = (body.get("memory_id") or "").strip()
                if not memory_id:
                    self._send_json({"error": "missing 'memory_id' field"}, 400)
                    return
                deleted = backend.forget(memory_id, profile=profile)
                self._send_json({"deleted": deleted})
        except Exception as exc:  # noqa: BLE001
            from ...api.memory.base import MemoryError as MemErr
            if isinstance(exc, MemErr):
                self._send_json({"error": str(exc)}, 400)
            else:
                logger.error("memory_api_failed", action=action, profile=profile, error=str(exc))
                self._send_json({"error": {"code": "LCP-5001", "message": "internal error"}}, 500)


class WorkEndpoints:
    """Work layer: the moments LCP records about sessions, tasks, providers.

    This is the work-surface half of LCP, merged in as a module by admin
    direction. It reads the decisions ledger read-only and renders moments --
    it never writes to the ledger, so a Work view cannot change what was
    published.
    """

    config: Any
    engine: Any
    _send_json: Any
    send_response: Any
    send_header: Any
    end_headers: Any
    wfile: Any

    def _serve_work_cron_page(self):
        """Legacy /work/cron — the Cron tab is gone, so land on the directory.

        Same reasoning as /work/config: the URL was in bookmarks, so it redirects
        rather than 404s, but there is no cron surface left to land on. A profile
        in the query string is dropped, because the directory has no per-profile
        view to carry it to.
        """
        self._redirect("/profiles")

    def _serve_work_config_page(self):
        """Legacy /work/config — the Config tab is gone, so land on the directory.

        Redirecting at all is better than a 404: this URL was in bookmarks and in
        the host-side collector's notes. It points at /profiles rather than at a
        tab, because /profiles no longer has one.
        """
        self._redirect("/profiles")

    def _serve_work_requests_api(self):
        """GET /api/work/requests — raw request log (paginated)."""
        from ...api import work_conversations
        from urllib.parse import parse_qs, urlsplit

        try:
            qs = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            self._send_json(work_conversations.requests_view(qs))
        except Exception as e:
            self._send_json({"error": str(e)}, 500)

    def _serve_work_provider_decisions_api(self):
        """GET /api/work/provider-decisions — routing decisions log."""
        from ...api import work_conversations
        from urllib.parse import parse_qs, urlsplit

        try:
            qs = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            self._send_json(work_conversations.provider_decisions_view(qs))
        except Exception as e:
            self._send_json({"error": str(e)}, 500)

    def _serve_work_decision_graph_api(self):
        """GET /api/work/decision-graph?request_id=N — read-only routing chain."""
        from ...api import work_conversations
        from urllib.parse import parse_qs, urlsplit

        try:
            qs = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            self._send_json(work_conversations.decision_graph_view(qs))
        except Exception as e:
            self._send_json({"error": str(e)}, 500)


class EvidenceEndpoints:
    """Evidence-pack export (Phase 4, EVIDENCE-EXPORT-SPEC.md).

    GET/POST /api/evidence/export — build and sign the pack, return the
    manifest. GET /api/evidence/public-key — the Ed25519 public key for
    offline verification. The admin guard is applied globally in do_GET /
    do_POST before dispatch, so no per-route guard is needed here.
    """

    config: Any
    _send_json: Any

    def _db_path(self) -> Optional[str]:
        """The raw SQLite path the pack is exported from.

        Prefers the bound SQLAlchemy engine's file (same DB the rest of the
        gateway writes to); falls back to the DB-backed config.
        """
        engine = getattr(self, "engine", None)
        url = getattr(getattr(engine, "url", None), "database", None)
        if url:
            return url
        try:
            return self.config.database["path"]
        except Exception:  # noqa: BLE001 — degraded config is a 500 below
            return None

    def _serve_evidence_export(self):
        try:
            from ...api.evidence_export import generate_evidence_pack
            db_path = self._db_path()
            if not db_path:
                self._send_json({"error": "no database configured"}, 500)
                return
            manifest = generate_evidence_pack(
                db_path=db_path,
                config=self.config,
                data_dir=os.environ.get("LCP_DATA_DIR", "data"),
            )
            self._send_json({"status": "ok", "manifest": manifest})
        except Exception as e:
            self._send_json({"error": str(e)}, 500)

    def _serve_evidence_download(self):
        """Stream the newest evidence pack as a tar.gz (guarded route)."""
        import io
        import tarfile
        from pathlib import Path
        try:
            packs_root = (Path(os.environ.get("LCP_DATA_DIR", "data"))
                          / "evidence-packs")
            packs = sorted(packs for packs in packs_root.iterdir()
                           if packs.is_dir()
                           and (packs / "MANIFEST.json").is_file())
            if not packs:
                self._send_json({"error": "no evidence pack exported yet"}, 404)
                return
            latest = packs[-1]
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                for fh in sorted(latest.rglob("*")):
                    if fh.is_file():
                        tf.add(fh, arcname=str(fh.relative_to(packs_root)))
            data = buf.getvalue()
            self.send_response(200)
            self.send_header("Content-Type", "application/gzip")
            self.send_header("Content-Disposition",
                             'attachment; filename="%s.tar.gz"' % latest.name)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:  # noqa: BLE001
            self._send_json({"error": str(e)}, 500)

    def _serve_evidence_public_key(self):
        """The Ed25519 public key PEM (the pack carries only its fingerprint).

        ``?format=pem`` streams the raw PEM (for ``--public-key`` in
        tools/verify_evidence_pack.py); default is a JSON envelope.
        """
        try:
            from ...api.evidence_export import (
                _resolve_signing_key, _public_key_pem, _public_key_fingerprint,
            )
            import os as _os
            key = _resolve_signing_key(
                None, _os.environ.get("LCP_DATA_DIR", "data"))
            from urllib.parse import parse_qs as _pqs
            _qs = _pqs(self.path.split("?", 1)[1]) if "?" in (self.path or "") else {}
            if _qs.get("format") == ["pem"]:
                pem = _public_key_pem(key)
                self.send_response(200)
                self.send_header("Content-Type",
                                 "application/x-pem-file")
                self.send_header("Content-Disposition",
                                 'attachment; filename="evidence_signing_pub.pem"')
                self.send_header("Content-Length", str(len(pem)))
                self.end_headers()
                self.wfile.write(pem)
                return
            self._send_json({
                "algorithm": "Ed25519",
                "public_key_pem": _public_key_pem(key).decode("utf-8"),
                "fingerprint": _public_key_fingerprint(key),
            })
        except FileNotFoundError as e:
            self._send_json({"error": f"signing key not found: {e}"}, 404)
        except Exception as e:
            self._send_json({"error": str(e)}, 500)
