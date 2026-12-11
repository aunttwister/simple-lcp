"""Entity-owned HTTP endpoint mixin(s): Alerts, budgets, cost plugins, and usage stats."""

from __future__ import annotations

import base64
import ipaddress
import json
import os
from datetime import timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlparse, parse_qs

from ...api.logging_config import get_logger
from ...api.provider_type import type_of
from ...api.models import Request as RequestModel, Budget, ApiKey, FailoverEvent
from ...api import budget_scope
from ...api.wire_anthropic import (
    ANTHROPIC_API_VERSION,
    ANTHROPIC_MESSAGES_PATH,
    is_anthropic_model,
    to_anthropic,
)
from .. import endpoints as _ep
from .common import *  # noqa: F401, F403

logger = get_logger("lcp.server")


class AlertEndpoints:
    """Alert listing, config, webhook testing, credit/allowance floors."""

    path: Any
    config: Any
    _send_json: Any
    _read_body: Any
    _audit: Any

    def _serve_alerts_list(self):
        am = _ep.resolve_service("alert_manager", fallback=_ep.get_alert_manager)
        limit = 100
        status = None
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        if "limit" in params:
            limit = int(params["limit"][0])
        if "status" in params:
            status = params["status"][0]
        alerts = am.list_alerts(limit=limit, status=status)
        self._send_json({"alerts": alerts})

    def _serve_alerts_active(self):
        am = _ep.resolve_service("alert_manager", fallback=_ep.get_alert_manager)
        self._send_json({"alerts": am.get_active_alerts()})

    def _serve_alerts_config(self):
        am = _ep.resolve_service("alert_manager", fallback=_ep.get_alert_manager)
        self._send_json({"config": am.config})

    def _serve_alerts_config_update(self):
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        am = _ep.resolve_service("alert_manager", fallback=_ep.get_alert_manager)
        config = am.update_config(body)
        self._audit("alerts.config_update")
        self._send_json({"ok": True, "config": config})

    # ── credit / allowance floors ─────────────────────────────────────────
    # The Alerts page's Thresholds panel and the L2 provider watch read the SAME
    # payload, so what the panel shows is what the watch applies. Floors live in the
    # settings store (one overrides object), never in the watch script.

    def _serve_alert_thresholds(self):
        """Per-provider, per-window floors + which windows the vendor reports."""
        from ...api import alert_thresholds as at
        from ...api.cost_cache import cached_plugin_payloads, get_cost_cache, get_settings
        settings = _ep.resolve_service("settings", fallback=get_settings)
        registry = _ep.resolve_service("pricing", fallback=_ep.get_registry)
        cache = _ep.resolve_service("cost_cache", fallback=get_cost_cache)
        if cache is None:
            balances = registry.fetch_all_balances()
            subs = registry.fetch_all_subscriptions()
        else:
            balances = cached_plugin_payloads(cache, "balance", registry)
            subs = cached_plugin_payloads(cache, "subscription", registry)
        configured = sorted((self.config.providers or {}).keys()) if self.config else []
        stored = at.load(settings)
        merged = at.effective(settings)
        providers: dict[str, dict] = {}
        # Every provider that is configured, plus any the plugin cache still carries
        # (a payload for a provider no longer in the config is a real finding), plus any
        # provider that already has a stored floor.
        for name in sorted(set(configured) | set(balances) | set(subs) | set(stored)):
            published = at.published_windows(name, balances, subs)
            rows = []
            for window in at.windows_for(name, balances, subs):
                spec = at.WINDOWS[window]
                floor = (merged.get(name) or {}).get(window) or {}
                value, unit = at.reported_value(name, window, balances, subs)
                source_payload = ((balances if window in ("balance", "available_credits")
                                   else subs).get(name) or {})
                age_min, is_stale = at.staleness(source_payload)
                rows.append({
                    "window": window,
                    "label": spec["label"],
                    "hint": spec["hint"],
                    "unit": spec["unit"],
                    "direction": spec["direction"],
                    "warn": floor.get("warn", spec["warn"]),
                    "critical": floor.get("critical", spec["critical"]),
                    "enabled": bool(floor.get("enabled", True)),
                    "default_warn": spec["warn"],
                    "default_critical": spec["critical"],
                    "customised": window in (stored.get(name) or {}),
                    "published": window in published,
                    "reported": value,
                    "reported_unit": unit,
                    # A number nobody re-read is not a current number: the panel must not
                    # show a six-day-old 0.00 as if it just came from the vendor.
                    "stale": is_stale,
                    "age_min": round(age_min, 1) if age_min is not None else None,
                    "fetched_at": source_payload.get("fetched_at"),
                    "read_error": source_payload.get("_error") or source_payload.get("_stale_error"),
                })
            providers[name] = {
                "configured": name in configured,
                "plugin": bool(balances.get(name) or subs.get(name)),
                "windows": rows,
            }
        self._send_json({
            "providers": providers,
            "configured_providers": configured,
            "note": at.DEFAULTS_NOTE,
            "settings_key": at.SETTINGS_KEY,
        })

    def _serve_alert_thresholds_update(self):
        """Persist floors. Body: ``{"thresholds": {...}}`` (or the object itself)."""
        from ...api import alert_thresholds as at
        from ...api.cost_cache import get_settings
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        settings = _ep.resolve_service("settings", fallback=get_settings)
        payload = body.get("thresholds") if isinstance(body, dict) else body
        try:
            # Validate FIRST: a floor that could never fire is the operator's mistake and
            # must be reported as such even if the store happens to be unavailable.
            normalised = at.validate(payload or {})
        except at.ThresholdError as exc:
            self._send_json({"error": str(exc)}, 400)
            return
        if settings is None:
            self._send_json({"error": "no settings store available"}, 503)
            return
        written = at.persist(settings, normalised)
        self._audit("alerts.thresholds_update")
        self._send_json({"ok": True, "thresholds": written,
                         "effective": at.effective(settings)})

    # ── subject-scoped budget policy (R10 / CUR-104) ──────────────────────
    # One object, layered defaults < "global" < per-profile. The request-path
    # budget check, the breach alerter and /metrics all read the SAME resolver,
    # so what this page shows is what they enforce.

    def _serve_alert_subject_thresholds(self):
        """GET /api/alerts/subject-thresholds — stored overrides + resolved policy."""
        from ...api import subject_alerts as sa
        from ...api.cost_cache import get_settings
        settings = _ep.resolve_service("settings", fallback=get_settings)
        stored = sa.load(settings)
        subjects = {name: sa.policy_for(name, stored) for name in sorted(stored)
                    if name != sa.GLOBAL_SUBJECT}
        self._send_json({
            "subjects": subjects,
            "stored": stored,
            "defaults": dict(sa.DEFAULTS),
            "global": sa.policy_for("__estate__", stored) if stored
                      else dict(sa.DEFAULTS),
            "settings_key": sa.SETTINGS_KEY,
            "knobs": list(sa.KNOBS),
            "note": ("Layers: built-in defaults < 'global' < per-profile. "
                     "Only overrides are stored; removing one restores the "
                     "layer beneath it."),
        })

    def _serve_alert_subject_thresholds_update(self):
        """PUT /api/alerts/subject-thresholds — body ``{"thresholds": {...}}``."""
        from ...api import subject_alerts as sa
        from ...api.cost_cache import get_settings
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        payload = body.get("thresholds") if isinstance(body, dict) else body
        try:
            normalised = sa.validate(payload or {})
        except sa.SubjectPolicyError as exc:
            self._send_json({"error": str(exc)}, 400)
            return
        settings = _ep.resolve_service("settings", fallback=get_settings)
        if settings is None:
            self._send_json({"error": "no settings store available"}, 503)
            return
        sa.persist(settings, normalised)
        self._audit("alerts.subject_thresholds_update")
        self._send_json({"ok": True, "stored": normalised,
                         "subjects": {name: sa.policy_for(name, sa.load(settings))
                                      for name in sorted(sa.load(settings))
                                      if name != sa.GLOBAL_SUBJECT}})

    def _serve_alert_acknowledge(self, alert_id: str):
        am = _ep.resolve_service("alert_manager", fallback=_ep.get_alert_manager)
        ok = am.acknowledge(alert_id)
        if ok:
            self._audit("alerts.acknowledge", alert_id=alert_id)
            self._send_json({"ok": True, "acknowledged": alert_id})
        else:
            self._send_json({"error": "alert not found"}, 404)

    def _serve_alerts_test_webhook(self):
        am = _ep.resolve_service("alert_manager", fallback=_ep.get_alert_manager)
        result = am.test_webhook()
        self._send_json(result)


class BudgetEndpoints:
    """Budget CRUD and status."""

    path: Any
    engine: Any
    _send_json: Any
    _read_body: Any

    def _pct_reading(self, provider: str, window: str):
        """Vendor window percentage for this deployment's cache, or None."""
        try:
            return budget_scope.cache_pct_reader(self.engine)(provider, window)
        except Exception as e:  # noqa: BLE001 — a display path must not 500 on a scrape gap
            logger.warning("budget_pct_reading_failed", provider=provider,
                           window=window, error=str(e))
            return None

    def _serve_budgets_list(self):
        """GET /api/budgets — list all budgets."""
        try:
            with _ep.get_session(self.engine) as session:
                budgets = session.query(Budget).order_by(Budget.created_at.desc()).all()
                result = []
                for b in budgets:
                    key_name = None
                    if b.key_id:
                        key = session.query(ApiKey).filter(ApiKey.id == b.key_id).first()
                        key_name = key.name if key else None
                    # Measured value, percentage, window and "exceeded" all come from
                    # budget_scope.snapshot — the same call the gate makes — so what this
                    # endpoint reports and what enforcement acts on are the same number
                    # by construction.
                    derived = budget_scope.snapshot(b, session, pct_reader=self._pct_reading)
                    result.append({
                        "id": b.id,
                        "name": b.name,
                        "key_id": b.key_id,
                        "key_name": key_name,
                        "profile": b.profile,
                        "provider": b.provider,
                        "amount": b.amount,
                        # What the cap is expressed in, and — for a percentage cap — the
                        # vendor window it measures. Without these the page cannot say
                        # whether "100" means dollars or percent.
                        "unit": derived["unit"],
                        "window": derived["window"],
                        "measured_source": derived["measured_source"],
                        "current_spend": derived["current_spend"],
                        "spend_pct": derived["spend_pct"],
                        "remaining": derived["remaining"],
                        "window_start": derived["window_start"],
                        "window_end": derived["window_end"],
                        "period": derived["period"],
                        "threshold_pct": b.threshold_pct,
                        "action": b.action,
                        "status": b.status,
                        "exceeded": derived["exceeded"],
                        "created_at": b.created_at,
                        "last_alert_at": b.last_alert_at,
                    })
                self._send_json({"budgets": result})
        except Exception as e:
            logger.error("budgets_list_failed", error=str(e))
            self._send_json({"error": str(e)}, 500)

    def _serve_budget_create(self):
        """POST /api/budgets — create a budget."""
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        unit = str(body.get("unit") or "usd").strip().lower()
        provider = (body.get("provider") or None)
        window = (body.get("window") or None)
        if unit not in budget_scope.UNITS:
            self._send_json({"error": f"unit must be one of {', '.join(budget_scope.UNITS)}"}, 400)
            return
        if unit == "pct":
            # Whose allowance? A percentage cap with no provider is meaningless, and a
            # percentage with no window is a number nobody can check.
            if not provider:
                self._send_json({"error": "a percentage budget must name a provider"}, 400)
                return
            if window not in budget_scope.PCT_WINDOWS:
                self._send_json({"error": f"a percentage budget needs a window: "
                                          f"{', '.join(budget_scope.PCT_WINDOWS)}"}, 400)
                return
            if not 0 < float(body.get("amount", 0)) <= 100:
                self._send_json({"error": "a percentage cap must be between 0 and 100"}, 400)
                return
        try:
            with _ep.get_session(self.engine) as session:
                budget = Budget(
                    name=body.get("name", ""),
                    key_id=body.get("key_id") or None,
                    profile=body.get("profile") or None,
                    # Provider-scoped budget (alembic 044): the axis that matches the
                    # expense. Empty string from a form means "no constraint".
                    provider=provider,
                    amount=float(body.get("amount", 0)),
                    unit=unit,
                    window=window if unit == "pct" else None,
                    period=body.get("period", "monthly"),
                    threshold_pct=body.get("threshold_pct", "80"),
                    action=body.get("action", "log"),
                )
                session.add(budget)
                session.commit()
                self._audit("budget.create", budget_id=budget.id,
                            name=budget.name, profile=body.get("profile") or None,
                            provider=budget.provider, unit=budget.unit,
                            window=budget.window)
                self._send_json({"ok": True, "budget": {"id": budget.id, "name": budget.name}})
        except Exception as e:
            logger.error("budget_create_failed", error=str(e))
            self._send_json({"error": str(e)}, 500)

    def _serve_budget_update(self, budget_id: str):
        """PUT /api/budgets/{id} — update a budget."""
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        try:
            bid = int(budget_id)
        except ValueError:
            self._send_json({"error": "invalid budget id"}, 400)
            return
        try:
            with _ep.get_session(self.engine) as session:
                budget = session.query(Budget).filter(Budget.id == bid).first()
                if not budget:
                    self._send_json({"error": "budget not found"}, 404)
                    return
                if "name" in body:
                    budget.name = body["name"]
                if "key_id" in body:
                    budget.key_id = body["key_id"] or None
                if "profile" in body:
                    budget.profile = body["profile"] or None
                if "provider" in body:
                    budget.provider = body["provider"] or None
                if "unit" in body:
                    new_unit = str(body["unit"] or "usd").strip().lower()
                    if new_unit not in budget_scope.UNITS:
                        self._send_json({"error": f"unit must be one of "
                                                  f"{', '.join(budget_scope.UNITS)}"}, 400)
                        return
                    budget.unit = new_unit
                if "window" in body:
                    budget.window = body["window"] or None
                # Re-validate the pair as it now stands: an edit that flips the unit to
                # pct without a provider or a window would otherwise create a budget
                # that can never be measured.
                if budget_scope.unit_of(budget) == "pct":
                    if not budget.provider:
                        self._send_json({"error": "a percentage budget must name a provider"}, 400)
                        return
                    if budget.window not in budget_scope.PCT_WINDOWS:
                        self._send_json({"error": f"a percentage budget needs a window: "
                                                  f"{', '.join(budget_scope.PCT_WINDOWS)}"}, 400)
                        return
                if "amount" in body:
                    budget.amount = float(body["amount"])
                if budget_scope.unit_of(budget) == "pct" and not 0 < float(budget.amount or 0) <= 100:
                    self._send_json({"error": "a percentage cap must be between 0 and 100"}, 400)
                    return
                if "period" in body:
                    budget.period = body["period"]
                if "threshold_pct" in body:
                    budget.threshold_pct = body["threshold_pct"]
                if "action" in body:
                    budget.action = body["action"]
                if "status" in body:
                    budget.status = body["status"]
                session.commit()
                self._audit("budget.update", budget_id=bid)
                self._send_json({"ok": True, "updated": budget_id})
        except Exception as e:
            logger.error("budget_update_failed", error=str(e))
            self._send_json({"error": str(e)}, 500)

    def _serve_budget_delete(self, budget_id: str):
        """DELETE /api/budgets/{id} — delete a budget."""
        try:
            bid = int(budget_id)
        except ValueError:
            self._send_json({"error": "invalid budget id"}, 400)
            return
        try:
            with _ep.get_session(self.engine) as session:
                budget = session.query(Budget).filter(Budget.id == bid).first()
                if not budget:
                    self._send_json({"error": "budget not found"}, 404)
                    return
                session.delete(budget)
                session.commit()
                self._audit("budget.delete", budget_id=bid)
                self._send_json({"ok": True, "deleted": bid})
        except Exception as e:
            logger.error("budget_delete_failed", error=str(e))
            self._send_json({"error": str(e)}, 500)

    def _serve_budgets_status(self):
        """GET /api/budgets/status — current spend vs budget for all active budgets."""
        try:
            with _ep.get_session(self.engine) as session:
                budgets = session.query(Budget).filter(Budget.status == "active").all()
                result = []
                for b in budgets:
                    # Ledger-derived, exactly like the list endpoint and the gate, so the
                    # three can never disagree about how much a budget has spent.
                    derived = budget_scope.snapshot(b, session, pct_reader=self._pct_reading)
                    result.append({
                        "id": b.id,
                        "name": b.name,
                        "profile": b.profile,
                        "provider": b.provider,
                        "amount": b.amount,
                        "unit": derived["unit"],
                        "window": derived["window"],
                        "measured_source": derived["measured_source"],
                        "current_spend": derived["current_spend"],
                        "spend_pct": derived["spend_pct"],
                        "remaining": derived["remaining"],
                        "window_start": derived["window_start"],
                        "period": derived["period"],
                        "action": b.action,
                        "exceeded": derived["exceeded"],
                        "thresholds": [int(t) for t in (b.threshold_pct or "").split(",") if t.strip()],
                    })
                self._send_json({"budgets": result})
        except Exception as e:
            logger.error("budgets_status_failed", error=str(e))
            self._send_json({"error": str(e)}, 500)


class PluginEndpoints:
    """Cost tracking plugin endpoints."""

    path: Any
    _send_json: Any

    def _serve_plugin_usage(self):
        """Return aggregated usage from all cost tracking plugins."""
        qs = parse_qs(urlparse(self.path).query)
        start = qs.get("start", [None])[0]
        end = qs.get("end", [None])[0]
        data = _ep.resolve_service("pricing", fallback=_ep.get_registry).fetch_all_usage(start_date=start, end_date=end)
        self._send_json({"plugin_usage": data})

    def _serve_plugin_balances(self):
        """Return account balances from all cost tracking plugins.

        Served from the DB cache (refreshed by the background scraper) when
        the cache is initialized; otherwise falls back to a live fetch.
        """
        from ...api.cost_cache import cached_plugin_payloads, get_cost_cache
        cache = _ep.resolve_service("cost_cache", fallback=get_cost_cache)
        if cache is None:
            data = _ep.resolve_service("pricing", fallback=_ep.get_registry).fetch_all_balances()
        else:
            data = cached_plugin_payloads(cache, "balance", _ep.resolve_service("pricing", fallback=_ep.get_registry))
        self._send_json({"plugin_balances": data})

    def _serve_plugin_summary(self):
        """Return rich provider summaries (usage limits, balance, etc.)."""
        data = _ep.resolve_service("pricing", fallback=_ep.get_registry).fetch_all_summaries()
        self._send_json({"plugin_summaries": data})

    def _serve_plugin_subscriptions(self):
        """Return subscription usage snapshots from all cost plugins.

        Served from the DB cache (refreshed by the background scraper) when
        the cache is initialized; otherwise falls back to a live fetch.
        """
        from ...api.cost_cache import cached_plugin_payloads, get_cost_cache
        cache = _ep.resolve_service("cost_cache", fallback=get_cost_cache)
        if cache is None:
            data = _ep.resolve_service("pricing", fallback=_ep.get_registry).fetch_all_subscriptions()
        else:
            data = cached_plugin_payloads(cache, "subscription", _ep.resolve_service("pricing", fallback=_ep.get_registry))
        self._send_json({"plugin_subscriptions": data})

    def _serve_plugin_cookie_get(self, provider: str):
        """Return whether a UI-managed cookie exists for a provider (never the value)."""
        store = _ep._credential_store_for(self)
        has = bool(store and store.has_cookie(provider))
        self._send_json({"provider": provider, "has_cookie": has})

    def _serve_credential_status(self):
        """Every provider's credential presence in ONE response.

        The usage page used to ask five times: a cookie probe per credential
        card (opencode, commandcode, commandcode2…) plus a workspace-id probe
        for the opencode card. Those are five round trips on a keep-alive
        connection just to learn three booleans per provider, and each one
        builds its own credential store handle. All of it is a local dict
        lookup, so one call answering for every provider is strictly cheaper
        and the page cannot drift between an added provider and its probes.
        """
        store = _ep._credential_store_for(self)
        out: dict = {}
        providers = list((self.config.providers or {}).keys()) if self.config else []
        for prov in providers:
            out[prov] = {
                "has_cookie": bool(store and store.has_cookie(prov)),
                "has_workspace_id": bool(store and store.has_workspace_id(prov)),
            }
        self._send_json({"credentials": out})

    def _serve_plugin_cookie_set(self, provider: str):
        """POST body {cookie: '...'} to upsert (or clear) a UI-managed cookie."""
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        cookie = (body.get("cookie") or "").strip()
        store = _ep._credential_store_for(self)
        if store is None:
            self._send_json({"error": "credential store not initialized"}, 500)
            return
        store.set_cookie(provider, cookie)
        # New/cleared credentials invalidate the cached scrape for this provider
        # and re-scrape it in the background (never blocking this request).
        from ...api.cost_cache import get_cost_cache, get_refresher
        cache = _ep.resolve_service("cost_cache", fallback=get_cost_cache)
        if cache is not None:
            cache.invalidate(provider=provider)
        refresher = _ep.resolve_service("refresher", fallback=get_refresher)
        if refresher is not None:
            refresher.request_refresh(provider=provider)
        self._audit("plugin.cookie_set", provider=provider, has_cookie=bool(cookie))
        self._send_json({"ok": True, "provider": provider, "has_cookie": bool(cookie)})

    def _serve_plugin_workspace_id_get(self, provider: str):
        """Return whether a UI-managed workspace ID exists for a provider."""
        store = _ep._credential_store_for(self)
        has = bool(store and store.has_workspace_id(provider))
        self._send_json({"provider": provider, "has_workspace_id": has})

    def _serve_plugin_workspace_id_set(self, provider: str):
        """POST body {workspace_id: 'wrk_...'} to upsert (or clear) a UI-managed workspace ID."""
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        ws_id = (body.get("workspace_id") or "").strip()
        store = _ep._credential_store_for(self)
        if store is None:
            self._send_json({"error": "credential store not initialized"}, 500)
            return
        store.set_workspace_id(provider, ws_id)
        # Invalidate + background re-scrape (see cookie-set handler).
        from ...api.cost_cache import get_cost_cache, get_refresher
        cache = _ep.resolve_service("cost_cache", fallback=get_cost_cache)
        if cache is not None:
            cache.invalidate(provider=provider)
        refresher = _ep.resolve_service("refresher", fallback=get_refresher)
        if refresher is not None:
            refresher.request_refresh(provider=provider)
        self._audit("plugin.workspace_id_set", provider=provider,
                    has_workspace_id=bool(ws_id))
        self._send_json({"ok": True, "provider": provider, "has_workspace_id": bool(ws_id)})


class UsageEndpoints:
    """Usage statistics and usage page."""

    config: Any
    engine: Any
    path: Any
    _send_json: Any
    send_response: Any
    send_header: Any
    end_headers: Any
    wfile: Any

    def _serve_usage_stats_api(self):
        """Per-provider aggregates: daily spending, by-model, by-profile.

        Accepts ?provider=X&days=N or ?provider=X&start=YYYY-MM-DD&end=YYYY-MM-DD.

        Also accepts ?providers=a,b,c to answer every panel in ONE request. The
        usage page used to issue this once per provider — six requests, six
        engine checkouts and six sessions to paint six cards from one database.
        The per-provider payload is unchanged; only the envelope differs.
        """
        qs = parse_qs(urlparse(self.path).query)
        days = int(qs.get("days", ["30"])[0])
        start_str = qs.get("start", [None])[0]
        end_str = qs.get("end", [None])[0]
        many = qs.get("providers", [None])[0]

        if many:
            wanted = [x.strip() for x in many.split(",") if x.strip()]
            try:
                with _ep.get_session(self.engine) as session:
                    out = {}
                    for prov in wanted:
                        out[prov] = self._usage_stats_payload(
                            session, prov, days, start_str, end_str)
                self._send_json({"providers": out})
            except Exception as e:
                self._send_json({"error": str(e)}, 500)
            return

        provider = qs.get("provider", [None])[0]
        try:
            with _ep.get_session(self.engine) as session:
                payload = self._usage_stats_payload(
                    session, provider, days, start_str, end_str)
            self._send_json(payload)
        except Exception as e:
            self._send_json({"error": str(e)}, 500)

    def _usage_stats_payload(self, session, provider, days, start_str, end_str):
        """One provider's aggregates, computed on the caller's session.

        Split out of _serve_usage_stats_api so several providers can share one
        session and one engine checkout. The expressions are unchanged.
        """
        from sqlalchemy import func

        base_filter = [RequestModel.success == 1]
        if provider:
            base_filter.append(RequestModel.provider == provider)

        # Date range: use start/end if provided, else use days limit.
        #
        # The `days` branch used to leave the daily query with NO lower
        # bound at all — `daily_date_filter` was `true()` — so the chart
        # grouped the provider's ENTIRE history and then kept the last N
        # groups. Correct output, but it scanned every row ever recorded
        # for that provider on every render (measured 23.4 ms vs 0.3 ms
        # on the same data) and the usage page asks for it once per
        # provider. The window is now the same calendar window the chart
        # labels, so it is also the same window the model/profile tables
        # use.
        if start_str and end_str:
            base_filter.append(RequestModel.timestamp >= start_str)
            base_filter.append(RequestModel.timestamp <= end_str + "T23:59:59")
            date_end = _ep.datetime.strptime(end_str, "%Y-%m-%d").date()
            date_start = _ep.datetime.strptime(start_str, "%Y-%m-%d").date()
            daily_date_filter = RequestModel.timestamp.between(
                start_str, end_str + "T23:59:59")
        else:
            date_end = _ep.datetime.utcnow().date()
            date_start = date_end - timedelta(days=days - 1)
            daily_date_filter = (RequestModel.timestamp
                                 >= date_start.isoformat())

        # Daily spending trend
        daily_q = (
            session.query(
                func.substr(RequestModel.timestamp, 1, 10).label("date"),
                func.coalesce(func.sum(RequestModel.cost), 0).label("cost"),
                func.count(RequestModel.id).label("requests"),
                func.coalesce(func.sum(RequestModel.prompt_tokens), 0).label("prompt_tokens"),
                func.coalesce(func.sum(RequestModel.completion_tokens), 0).label("completion_tokens"),
                func.coalesce(func.sum(RequestModel.cache_hit_tokens), 0).label("cache_hit_tokens"),
                func.coalesce(func.sum(RequestModel.cache_miss_tokens), 0).label("cache_miss_tokens"),
                func.coalesce(func.sum(RequestModel.latency_ms), 0).label("latency_ms"),
            )
        )
        for f in base_filter:
            daily_q = daily_q.filter(f)
        if not (start_str and end_str):
            daily_q = daily_q.filter(daily_date_filter)
        daily_rows = (
            daily_q
            .group_by(func.substr(RequestModel.timestamp, 1, 10))
            .order_by(func.substr(RequestModel.timestamp, 1, 10).desc())
            .limit(days)
            .all()
        )

        # Build lookup of existing data keyed by date
        daily_map = {}
        for r in daily_rows:
            total_tok = r.prompt_tokens + r.completion_tokens
            daily_map[r.date] = {
                "cost": float(r.cost),
                "requests": r.requests,
                "prompt_tokens": r.prompt_tokens,
                "completion_tokens": r.completion_tokens,
                "cache_hit_tokens": r.cache_hit_tokens,
                "cache_miss_tokens": r.cache_miss_tokens,
                "tokens": total_tok,
                "latency_ms": r.latency_ms,
            }

        # date_start/date_end were resolved above, before the daily
        # query, so the query and the gap-filling shape agree by
        # construction instead of by two copies of the same rule.

        # Generate every date in the range, inserting zeros for missing days
        daily = []
        d = date_start
        while d <= date_end:
            ds = d.strftime("%Y-%m-%d")
            if ds in daily_map:
                daily.append({"date": ds, **daily_map[ds]})
            else:
                daily.append({
                    "date": ds, "cost": 0, "requests": 0,
                    "prompt_tokens": 0, "completion_tokens": 0,
                    "cache_hit_tokens": 0, "cache_miss_tokens": 0,
                    "tokens": 0, "latency_ms": 0,
                })
            d += timedelta(days=1)

        # Per-model AND per-profile aggregates in ONE pass.
        #
        # These were two statements over the same window and the same
        # filter: `GROUP BY model` and `GROUP BY profile`. Each is a
        # full window scan plus a temp B-tree, and the usage page asks
        # for this once per provider — 12 scans for six panels. Grouping
        # by the pair and summing the model rows together in Python
        # gives byte-identical numbers for both tables from one scan
        # (profile totals are the sum over that profile's models, which
        # is what `GROUP BY profile` computes).
        #
        # Same first day as the daily chart above. The chart fills CALENDAR
        # days (date_start..date_end), while this filter used to be a
        # rolling utcnow-days window — so at days=7 the totals and both
        # breakdown tables described 11/16 06:00 onward while the chart and
        # its min/max described 11/17 onward, and the cards read 8.8M
        # tokens the chart could not show (30d: 94.5M / 7.3%). One range,
        # named once.
        window = [RequestModel.timestamp >= date_start.isoformat()] if not (start_str and end_str) else []
        pair_q = (
            session.query(
                RequestModel.model,
                RequestModel.profile,
                func.coalesce(func.sum(RequestModel.cost), 0).label("cost"),
                func.count(RequestModel.id).label("requests"),
                func.coalesce(func.sum(RequestModel.prompt_tokens), 0).label("prompt_tokens"),
                func.coalesce(func.sum(RequestModel.completion_tokens), 0).label("completion_tokens"),
                func.coalesce(func.sum(RequestModel.cache_hit_tokens), 0).label("cache_hit_tokens"),
                func.coalesce(func.sum(RequestModel.cache_miss_tokens), 0).label("cache_miss_tokens"),
            )
        )
        for f in base_filter + window:
            pair_q = pair_q.filter(f)
        pair_rows = pair_q.group_by(RequestModel.model, RequestModel.profile).all()

        model_acc: dict = {}
        profile_acc: dict = {}
        for r in pair_rows:
            m = model_acc.setdefault(r.model, {
                "cost": 0.0, "requests": 0, "prompt_tokens": 0,
                "completion_tokens": 0, "cache_hit_tokens": 0,
                "cache_miss_tokens": 0,
            })
            m["cost"] += float(r.cost)
            m["requests"] += r.requests
            m["prompt_tokens"] += r.prompt_tokens
            m["completion_tokens"] += r.completion_tokens
            m["cache_hit_tokens"] += r.cache_hit_tokens
            m["cache_miss_tokens"] += r.cache_miss_tokens

            p = profile_acc.setdefault(r.profile, {
                "cost": 0.0, "requests": 0, "prompt_tokens": 0,
                "completion_tokens": 0,
            })
            p["cost"] += float(r.cost)
            p["requests"] += r.requests
            p["prompt_tokens"] += r.prompt_tokens
            p["completion_tokens"] += r.completion_tokens

        # Compute cache savings from gateway config pricing
        total_cache_savings = 0.0
        for _model, row in model_acc.items():
            try:
                pricing = self.config.get_pricing(provider or "deepseek", _model)
                if pricing and row["cache_hit_tokens"] > 0:
                    savings = (row["cache_hit_tokens"] / 1_000_000) * (
                        pricing["cache_miss"] - pricing["cache_hit"]
                    )
                    total_cache_savings += savings
            except Exception:
                pass

        # Preserve the previous ordering contract: heaviest first.
        by_model = dict(sorted(model_acc.items(),
                               key=lambda kv: kv[1]["cost"], reverse=True))
        by_profile = dict(sorted(profile_acc.items(),
                                 key=lambda kv: kv[1]["cost"], reverse=True))

        # Totals (respect date range) — same window as model/profile
        total_q = (
            session.query(
                func.coalesce(func.sum(RequestModel.cost), 0).label("cost"),
                func.count(RequestModel.id).label("requests"),
                func.coalesce(func.sum(RequestModel.prompt_tokens + RequestModel.completion_tokens), 0).label("tokens"),
                func.coalesce(func.sum(RequestModel.latency_ms), 0).label("latency_ms"),
            )
        )
        for f in base_filter + window:
            total_q = total_q.filter(f)
        total_row = total_q.first()
        total_cost = float(total_row.cost) if total_row else 0
        total_requests = total_row.requests if total_row else 0
        total_tokens = int(total_row.tokens) if total_row and total_row.tokens else 0
        total_latency_ms = int(total_row.latency_ms) if total_row else 0

        # Aggregate cache stats (no second query: these are the same
        # sums already accumulated per model).
        cache_hit = sum(c["cache_hit_tokens"] for c in model_acc.values())
        cache_miss = sum(c["cache_miss_tokens"] for c in model_acc.values())

        return {
                        "provider": provider,
                        "daily": daily,
                        "by_model": by_model,
                        "by_profile": by_profile,
                        "totals": {
                            "cost": total_cost,
                            "requests": total_requests,
                            "tokens": total_tokens,
                            "prompt_tokens": sum(c["prompt_tokens"] for c in model_acc.values()),
                            "completion_tokens": sum(c["completion_tokens"] for c in model_acc.values()),
                            "latency_ms": total_latency_ms,
                        },
                        "cache": {
                            "hit_tokens": cache_hit,
                            "miss_tokens": cache_miss,
                            "savings": round(total_cache_savings, 6),
                        },
        }

    def _serve_usage_totals_api(self):
        """Return just the totals for a date range — lightweight endpoint for date-filter pills."""
        from sqlalchemy import func

        qs = parse_qs(urlparse(self.path).query)
        provider = qs.get("provider", [None])[0]
        start_str = qs.get("start", [None])[0]
        end_str = qs.get("end", [None])[0]

        try:
            with _ep.get_session(self.engine) as session:
                filters = [RequestModel.success == 1]
                if provider:
                    filters.append(RequestModel.provider == provider)
                if start_str and end_str:
                    filters.append(RequestModel.timestamp >= start_str)
                    filters.append(RequestModel.timestamp <= end_str + "T23:59:59")

                total_q = (
                    session.query(
                        func.coalesce(func.sum(RequestModel.cost), 0).label("cost"),
                        func.count(RequestModel.id).label("requests"),
                        func.coalesce(func.sum(RequestModel.prompt_tokens + RequestModel.completion_tokens), 0).label("tokens"),
                    )
                )
                for f in filters:
                    total_q = total_q.filter(f)
                row = total_q.first()
                result = {
                    "provider": provider,
                    "start": start_str,
                    "end": end_str,
                    "cost": float(row.cost) if row else 0,
                    "requests": row.requests if row else 0,
                    "tokens": int(row.tokens) if row and row.tokens else 0,
                }
            self._send_json(result)
        except Exception as e:
            self._send_json({"error": str(e)}, 500)

    def _serve_usage_profile_series_api(self):
        """Per-profile daily series, for the braille sparklines on /profiles.

        One query for every profile at once (`GROUP BY profile, date`) so the
        page can render N cards from a single request instead of N. Days with
        no successful calls are filled with 0 so a gap in the sparkline means
        "no traffic", not "no data" — the two must not look alike.
        """
        from sqlalchemy import func
        from datetime import date, timedelta

        qs = parse_qs(urlparse(self.path).query)
        try:
            days = max(1, min(365, int(qs.get("days", ["30"])[0])))
        except (TypeError, ValueError):
            days = 30

        end_day = date.today()
        start_day = end_day - timedelta(days=days - 1)
        dates = [(start_day + timedelta(days=i)).isoformat() for i in range(days)]

        try:
            with _ep.get_session(self.engine) as session:
                rows = (
                    session.query(
                        RequestModel.profile,
                        func.substr(RequestModel.timestamp, 1, 10).label("date"),
                        func.coalesce(func.sum(RequestModel.cost), 0).label("cost"),
                        func.count(RequestModel.id).label("requests"),
                    )
                    .filter(RequestModel.success == 1)
                    .filter(RequestModel.timestamp >= start_day.isoformat())
                    .group_by(RequestModel.profile, func.substr(RequestModel.timestamp, 1, 10))
                    .all()
                )
        except Exception as e:  # noqa: BLE001 — a sparkline must never 500 a page
            logger.warning("usage_profile_series_failed", error=str(e))
            self._send_json({"days": days, "dates": dates, "profiles": {}})
            return

        by_profile: dict = {}
        for r in rows:
            name = r.profile or "—"
            slot = by_profile.setdefault(name, {"cost": [0.0] * days, "requests": [0] * days})
            if r.date in dates:
                idx = dates.index(r.date)
                slot["cost"][idx] = float(r.cost)
                slot["requests"][idx] = int(r.requests)

        out = {}
        for name, slot in by_profile.items():
            out[name] = {
                "cost": [round(v, 6) for v in slot["cost"]],
                "requests": slot["requests"],
                "total_cost": round(sum(slot["cost"]), 6),
                "total_requests": sum(slot["requests"]),
            }

        self._send_json({"days": days, "start": start_day.isoformat(),
                         "end": end_day.isoformat(), "dates": dates,
                         "profiles": out})

    def _serve_usage_page(self):
        """Legacy /usage — redirects to unified Spend & Alerts page."""
        self._redirect("/spend")
