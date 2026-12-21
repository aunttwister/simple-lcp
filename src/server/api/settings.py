"""Entity-owned HTTP endpoint mixin(s): Gateway settings, conversation titling, and Smart Routing."""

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
from ...api.wire_anthropic import (
    ANTHROPIC_API_VERSION,
    ANTHROPIC_MESSAGES_PATH,
    is_anthropic_model,
    to_anthropic,
)
from .. import endpoints as _ep
from .common import *  # noqa: F401, F403

logger = get_logger("lcp.server")


class SettingsEndpoints:
    """Admin settings API: cost-cache TTL, routing policy, cache management.

    The UI for these lives in the Providers page's Cache / Routing tabs; these
    endpoints back them. CUR-329 restored a standalone /settings page for the
    estate-level switches that have no per-provider home (conversation titling
    first); the page and its ``/api/settings/conversations`` endpoints live in
    this class too.
    """

    config: Any
    _send_json: Any
    _read_body: Any
    path: Any
    command: Any
    _audit: Any
    # Provided by the DashboardEndpoints mixin / LCPHandler itself; declared so
    # the titling page served from this mixin reads like its siblings.
    engine: Any
    _send_html: Any
    _qs: Any

    def _serve_settings_api(self):
        """GET /api/settings — default TTL, per-provider TTLs, cache entries."""
        from ...api.cost_cache import get_cost_cache, get_refresher, get_settings
        settings = _ep.resolve_service("settings", fallback=get_settings)
        ttl = settings.get_ttl_minutes() if settings is not None else 30
        cache = _ep.resolve_service("cost_cache", fallback=get_cost_cache)
        refresher = _ep.resolve_service("refresher", fallback=get_refresher)
        self._send_json({
            "ttl_minutes": ttl,
            "per_provider_ttl": settings.ttl_overrides() if settings is not None else {},
            "entries": cache.entries() if cache is not None else [],
            "refresh": refresher.diagnostics() if refresher is not None else {},
        })

    def _serve_settings_update_api(self):
        """POST /api/settings — persist the cache TTL.

        Body ``{ttl_minutes: N}`` sets the global default.
        Body ``{provider: p, ttl_minutes: N}`` sets a per-provider override.
        Body ``{provider: p}`` (no ttl_minutes) resets that provider to the
        default.
        """
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        provider = (body.get("provider") or "").strip().lower() or None
        from ...api.cost_cache import get_refresher, get_settings
        settings = _ep.resolve_service("settings", fallback=get_settings)
        if settings is None:
            self._send_json({"error": "settings store not initialized"}, 500)
            return
        refresher = _ep.resolve_service("refresher", fallback=get_refresher)

        if provider and "ttl_minutes" not in body:
            # Reset this provider to the global default.
            settings.clear_ttl_minutes(provider)
            if refresher is not None:
                refresher.request_refresh(provider=provider)
            self._audit("settings.ttl_reset", provider=provider)
            self._send_json({
                "ok": True, "provider": provider,
                "ttl_minutes": settings.get_ttl_minutes(provider=provider),
                "per_provider_ttl": settings.ttl_overrides(),
            })
            return

        try:
            ttl = max(1, int(body.get("ttl_minutes")))
        except (TypeError, ValueError):
            self._send_json({"error": "ttl_minutes must be an integer >= 1"}, 400)
            return
        settings.set_ttl_minutes(ttl, provider=provider)
        # TTL changed → affected entries may now be stale; re-scrape in background.
        if refresher is not None:
            refresher.request_refresh(provider=provider)
        self._audit("settings.ttl_update", provider=provider, ttl_minutes=ttl)
        self._send_json({
            "ok": True, "provider": provider, "ttl_minutes": ttl,
            "per_provider_ttl": settings.ttl_overrides(),
        })

    def _serve_relay_settings_api(self):
        """GET /api/settings/relay — the estate-wide relay defaults.

        ``upstream_read_timeout_s`` is what a provider that declares no
        ``read_timeout_s`` gets. ``source`` says where the effective value came
        from, because "900 because nobody said otherwise" and "900 because the
        compose file pinned it" look identical in the UI and behave differently
        the moment somebody edits this page.
        """
        import os as _os
        from ...api.request_pipeline import _upstream_read_timeout
        section = getattr(self.config, "relay", None)
        if not isinstance(section, dict):
            section = (getattr(self.config, "raw", {}) or {}).get("relay") or {}
        stored = section.get("upstream_read_timeout_s")
        # ``section`` comes from the seed when the DB has no row for it, so it
        # always *looks* set. Ask the store directly: only a real row is an
        # operator decision, and "set here" must never be shown for a default
        # nobody chose — it would tell the operator their edit was applied when
        # what they are reading is the shipped value.
        db_stored = None
        try:
            store = getattr(self.config, "_store", None)
            if store is not None:
                db_section = store.get_config_section("relay", None)
                if isinstance(db_section, dict):
                    db_stored = db_section.get("upstream_read_timeout_s")
        except Exception:  # noqa: BLE001 — the page must render, not 500
            db_stored = None
        env_raw = _os.environ.get("LCP_UPSTREAM_READ_TIMEOUT", "")
        effective = _upstream_read_timeout({}, self.config)
        if db_stored not in (None, "", 0, "0"):
            source = "settings"
        elif env_raw:
            source = "env"
        else:
            source = "default"
        overrides = {}
        for pname, pdata in (getattr(self.config, "providers", {}) or {}).items():
            if isinstance(pdata, dict) and pdata.get("read_timeout_s") not in (None, ""):
                overrides[pname] = pdata.get("read_timeout_s")
        self._send_json({
            "upstream_read_timeout_s": stored if stored not in (None, "") else None,
            "effective_s": effective,
            "source": source,
            "env_value": env_raw or None,
            "provider_overrides": overrides,
            "min_s": 30,
        })

    def _serve_relay_settings_update_api(self):
        """POST /api/settings/relay — persist the global relay defaults."""
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        if "upstream_read_timeout_s" not in body:
            self._send_json({"error": "upstream_read_timeout_s is required"}, 400)
            return
        raw = body["upstream_read_timeout_s"]
        if raw in (None, "", 0, "0"):
            self._send_json({"error": "upstream_read_timeout_s must be a number >= 30"}, 400)
            return
        try:
            value = float(raw)
        except (TypeError, ValueError):
            self._send_json({"error": "upstream_read_timeout_s must be a number >= 30"}, 400)
            return
        if value < 30:
            self._send_json(
                {"error": "upstream_read_timeout_s must be at least 30 seconds — below that "
                          "a legitimate slow generation is killed mid-stream and the chain "
                          "fails over to a paid provider for a working request"}, 400)
            return
        section = getattr(self.config, "relay", None)
        if not isinstance(section, dict):
            section = {}
        section = dict(section)
        section["upstream_read_timeout_s"] = value
        self.config.raw["relay"] = section
        try:
            self.config.relay = section
        except Exception:  # noqa: BLE001 — some Config shapes expose read-only props
            pass
        self.config.save()
        self._audit("settings.relay_update", upstream_read_timeout_s=value)
        self._send_json({"ok": True, "upstream_read_timeout_s": value,
                         "effective_s": value, "source": "settings"})

    def _serve_settings_refresh_api(self):
        """POST /api/settings/cache/refresh — enqueue a background re-scrape."""
        from ...api.cost_cache import get_refresher
        refresher = _ep.resolve_service("refresher", fallback=get_refresher)
        if refresher is not None:
            refresher.request_refresh()
            self._audit("settings.cache_refresh")
            self._send_json({"ok": True, "refreshing": True})
        else:
            self._send_json({"error": "refresher not initialized"}, 500)

    def _serve_settings_cache_clear(self):
        """POST /api/settings/cache/clear — wipe the cache (refreshes after)."""
        from ...api.cost_cache import get_cost_cache, get_refresher
        cache = _ep.resolve_service("cost_cache", fallback=get_cost_cache)
        if cache is not None:
            cache.clear()
        refresher = _ep.resolve_service("refresher", fallback=get_refresher)
        if refresher is not None:
            refresher.request_refresh()
        self._audit("settings.cache_clear")
        self._send_json({"ok": True})

    def _serve_settings_page(self):
        """Server-rendered Settings page (CUR-329) — estate-level switches."""
        from ...ui.pages import render_settings_page
        self._send_html(render_settings_page(self.config, self.engine, self._qs()))

    def _serve_conversations_settings_api(self):
        """GET /api/settings/conversations — the titling switch + model options."""
        from ...ui.pages import settings_payload
        self._send_json(settings_payload(self.config))

    def _serve_conversations_settings_update_api(self):
        """POST /api/settings/conversations — persist the titling config.

        Body ``{enabled: bool, model: str|null}``. The whole section is written
        through ``config.save()`` like every other UI edit, so it survives a
        restart (the settings table is the source of truth; see config.py).
        """
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        if not isinstance(body, dict):
            self._send_json({"error": "body must be an object"}, 400)
            return

        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            self._send_json({"error": "enabled must be a boolean"}, 400)
            return

        # The picker only offers chained models; the API holds the same line, so
        # a hand-built request cannot store a model the titler cannot resolve to
        # a chain step (it would then silently never title anything). The value
        # is matched VERBATIM against the chains — re-spelling it here would
        # make the stored string diverge from the step the titler must find it
        # at (a spelling is not an identity; see test_model_identity_guard).
        model = body.get("model")
        if model is not None and not isinstance(model, str):
            self._send_json({"error": "model must be a string or null"}, 400)
            return
        if model:
            chained = set()
            for prof in (self.config.profiles or {}).values():
                for step in (prof.get("chain") or []):
                    chained.add(step.get("model"))
            if model not in chained:
                self._send_json({"error": "model is not in any profile chain"}, 400)
                return
            stored_model: str | None = model
        else:
            stored_model = None  # unset = default profile's chain head

        # CUR-329: interval_hours (how often the scheduled pass runs) and scope
        # (untitled|all) extend the section. interval clamped to [1, 168]; scope
        # falls back to 'untitled' if not one of the two valid values.
        interval_raw = body.get("interval_hours")
        if interval_raw is not None and not isinstance(interval_raw, (int, float)):
            self._send_json({"error": "interval_hours must be a number"}, 400)
            return
        try:
            interval = int(interval_raw) if interval_raw is not None else 24
            if interval < 1 or interval > 168:
                self._send_json({"error": "interval_hours must be 1..168"}, 400)
                return
        except (TypeError, ValueError):
            self._send_json({"error": "interval_hours must be an integer 1..168"}, 400)
            return

        scope_raw = body.get("scope")
        if scope_raw is None:
            stored_scope = "untitled"
        elif isinstance(scope_raw, str) and scope_raw.strip().lower() in ("untitled", "all"):
            stored_scope = scope_raw.strip().lower()
        else:
            self._send_json({"error": "scope must be 'untitled' or 'all'"}, 400)
            return

        # Start the scheduler so the interval applies immediately; it
        # self-governs (no-op if already alive).
        try:
            from ...api import conv_titler
            conv_titler.ensure_scheduler()
        except Exception:  # noqa: BLE001 — scheduling must not fail the save
            pass

        self.config.raw["conversation_titling"] = {
            "enabled": enabled,
            "model": stored_model,
            "interval_hours": interval,
            "scope": stored_scope,
        }
        self.config.save()
        self._audit("settings.conversation_titling", enabled=enabled,
                    model=stored_model, interval_hours=interval, scope=stored_scope)
        self._send_json({"ok": True, "enabled": enabled, "model": stored_model,
                         "interval_hours": interval, "scope": stored_scope})

    def _serve_conversations_title_api(self):
        """POST /api/settings/conversations/title — run a titling pass now.

        Body ``{scope?: 'untitled'|'all'}`` (defaults to config.scope).
        ``scope='all'`` forces a fresh re-title of every conversation. Runs
        synchronously in the request; a bad pass returns the error rather than
        failing the connection. Returns the pass stats.
        """
        try:
            body = self._read_body()
        except Exception:
            body = {}
        if body is None:
            body = {}
        req_scope = body.get("scope") if isinstance(body, dict) else None
        if req_scope is not None and req_scope not in ("untitled", "all"):
            self._send_json({"error": "scope must be 'untitled' or 'all'"}, 400)
            return
        from ...api import conv_titler
        stats = conv_titler.run_titling_pass(scope_value=req_scope)
        if stats.get("error"):
            self._send_json({"error": stats["error"]}, 500)
            return
        self._audit("settings.conversation_titling.run", scope=stats.get("scope"),
                    titled=stats.get("titled"), scanned=stats.get("scanned"))
        self._send_json({"ok": True, **stats})

    def _serve_routing_status_api(self):
        """GET /api/routing/status — dynamic-routing snapshot for the UI.

        Accepts ``?profile=<name>`` to return just that profile's effective
        block; without it, returns the global snapshot + a ``per_profile`` map.
        """
        from urllib.parse import parse_qs, urlparse
        from ...api.router import routing_status, _status_for_profile, get_dynamic_router

        qs = parse_qs(urlparse(self.path).query)
        profile = (qs.get("profile") or [None])[0]
        if profile:
            router = _ep.resolve_service("dynamic_router", fallback=get_dynamic_router)
            snap = routing_status(self.config)
            block = _status_for_profile(router, self.config, profile)
            block["recent_decisions"] = snap["recent_decisions"]
            block["profiles"] = snap["profiles"]
            block["providers"] = snap["providers"]
            block["profile"] = profile
            self._send_json(block)
            return
        self._send_json(routing_status(self.config))

    def _serve_routing_policy_api(self):
        """POST /api/routing/policy {policy?, min_score?, enabled?, profile?}
        — persist routing policy for a scope.

        ``profile`` (optional) scopes the change to that profile's override
        (``routing_*:<profile>`` keys); without it the global value is set.
        ``policy`` ∈ eager | cost_first | explore; ``min_score`` is a 0–1 floor.
        Applies immediately, no restart.
        """
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        from ...api.cost_cache import get_settings
        settings = _ep.resolve_service("settings", fallback=get_settings)
        if settings is None:
            self._send_json({"error": "settings store not initialized"}, 500)
            return
        profile = (body.get("profile") or "").strip() or None
        if "clear_profile" in body and body.get("clear_profile") is True and profile:
            settings.clear_routing_enabled(profile)
            settings.clear_routing_policy(profile)
            settings.clear_routing_min_score(profile)
            settings.clear_route_by(profile)
            settings.clear_routing_rules(profile)
            self._audit("routing.policy_clear", profile=profile)
            from ...api.router import routing_status
            self._send_json(routing_status(self.config))
            return
        if "policy" in body:
            policy = (body.get("policy") or "").strip().lower()
            if policy not in ("eager", "cost_first", "explore"):
                self._send_json({"error": "policy must be eager | cost_first | explore"}, 400)
                return
            settings.set_routing_policy(policy, profile=profile)
        if "min_score" in body:
            try:
                min_score = max(0.0, min(1.0, float(body["min_score"])))
            except (TypeError, ValueError):
                self._send_json({"error": "min_score must be a number 0–1"}, 400)
                return
            settings.set_routing_min_score(min_score, profile=profile)
        if "route_by" in body:
            route_by = (body.get("route_by") or "").strip().lower()
            if route_by not in settings.ROUTE_BY_ALL_ACCEPTED:
                self._send_json(
                    {"error": "route_by must be static | intent | arena | rules"}, 400)
                return
            settings.set_route_by(route_by, profile=profile)
        if "enabled" in body:
            enabled = body.get("enabled")
            if not isinstance(enabled, bool):
                self._send_json({"error": "enabled must be a boolean"}, 400)
                return
            settings.set_routing_enabled(enabled, profile=profile)
            # Keep the DB-backed dynamic_routing config section in sync so
            # ``config.dynamic_routing`` reflects the current global toggle.
            if not profile:
                _sync_dynamic_routing_enabled(settings, enabled)
        self._audit("routing.policy_update", profile=profile,
                    fields=sorted(k for k in ("policy", "min_score", "enabled",
                                              "route_by")
                                  if k in body))
        from ...api.router import routing_status
        self._send_json(routing_status(self.config))

    def _serve_smart_routing_get_api(self):
        """GET /api/routing/smart — global classifier, per-profile smart configs, and model choices."""
        from ...api import smart_routing as sr
        profs = {}
        for pname in sorted((getattr(self.config, "profiles", None) or {}).keys()):
            profs[pname] = sr.get_profile_smart_config(self.config, pname)
        try:
            cache_snap = sr.classification_cache_snapshot()
        except Exception:  # noqa: BLE001
            cache_snap = {}
        self._send_json({
            "classifier": sr.get_classifier_config(self.config),
            "profiles": profs,
            "available_models": sr.available_classifier_models(self.config),
            "backends": sr._ic.BACKENDS,
            "classification_cache": cache_snap,
        })

    def _serve_smart_routing_classifier_api(self):
        """POST /api/routing/smart/classifier {provider, model, timeout_ms} — save global classifier."""
        from ...api import smart_routing as sr
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        if not isinstance(body, dict):
            self._send_json({"error": "body must be a JSON object"}, 400)
            return
        try:
            saved = sr.set_classifier_config(
                self.config,
                provider=body.get("provider", ""),
                model=body.get("model", ""),
                timeout_ms=body.get("timeout_ms", sr.DEFAULT_TIMEOUT_MS),
                backend=body.get("backend") or sr._ic.DEFAULT_BACKEND,
            )
        except ValueError as exc:
            self._send_json({"error": str(exc)}, 400)
            return
        self._audit("routing.smart_classifier", backend=saved["backend"],
                    provider=saved["provider"], model=saved["model"],
                    timeout_ms=saved["timeout_ms"])
        self._send_json({"ok": True, "classifier": saved})

    def _serve_smart_routing_test_api(self):
        """POST /api/routing/smart/test {message, provider?, model?, timeout_ms?} — live classifier test."""
        from ...api import smart_routing as sr
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        if not isinstance(body, dict):
            self._send_json({"error": "body must be a JSON object"}, 400)
            return
        msg = str(body.get("message") or "").strip()
        if not msg:
            self._send_json({"ok": False, "error": "Enter a sample message to classify."}, 400)
            return
        res = sr.classify_effort(
            msg,
            self.config,
            engine=self.engine,
            provider_override=body.get("provider") if "provider" in body else None,
            model_override=body.get("model") if "model" in body else None,
            timeout_ms_override=body.get("timeout_ms") if "timeout_ms" in body else None,
        )
        self._send_json({
            "ok": res.tier is not None,
            "tier": res.tier,
            "latency_ms": res.latency_ms,
            "provider": res.provider,
            "model": res.model,
            "backend": res.backend,
            "raw": res.raw,
            "error": res.error,
        })

    def _serve_smart_routing_intent_test_api(self):
        """POST /api/routing/smart/intent-test {profile, message, provider?, model?, timeout_ms?}.

        Live ranked-intent classification for one profile: ranks *message* over
        the profile's configured intents and returns the proposed winner plus
        the full percentage ranking. Read-only — nothing is persisted and no
        routing decision is recorded.
        """
        from ...api import smart_routing as sr
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        if not isinstance(body, dict):
            self._send_json({"error": "body must be a JSON object"}, 400)
            return
        profile = str(body.get("profile") or "").strip()
        msg = str(body.get("message") or "").strip()
        if not profile:
            self._send_json({"ok": False, "error": "Enter a profile to classify for."}, 400)
            return
        if not msg:
            self._send_json({"ok": False, "error": "Enter a sample message to classify."}, 400)
            return
        smart = sr.get_profile_smart_config(self.config, profile)
        intents = smart.get("intents") if isinstance(smart, dict) else None
        labels = [str(lbl) for lbl in (intents or {}).keys() if str(lbl).strip()] if isinstance(intents, dict) else []
        if not labels:
            self._send_json({
                "ok": False,
                "error": (f"Profile {profile!r} has no intents configured — set mode "
                          f"'auto_intent' with an intent map on /profiles/{profile} first."),
            }, 400)
            return
        res = sr.classify_intent(
            msg,
            self.config,
            engine=self.engine,
            provider_override=body.get("provider") if "provider" in body else None,
            model_override=body.get("model") if "model" in body else None,
            timeout_ms_override=body.get("timeout_ms") if "timeout_ms" in body else None,
            allowed_labels=labels,
            descriptions=(smart.get("intent_descriptions") if isinstance(smart, dict) else None)
            or sr._intent_descriptions(intents, labels),
        )
        self._audit("routing.smart_intent_test", profile=profile, proposed=res.proposed)
        self._send_json({
            "ok": res.proposed is not None,
            "profile": profile,
            "proposed": res.proposed,
            "ranking": [{"intent": lbl, "fraction": frac} for lbl, frac in (res.ranking or [])],
            "latency_ms": res.latency_ms,
            "provider": res.provider,
            "model": res.model,
            "backend": res.backend,
            "cost_usd": res.cost_usd,
            "usage": res.usage if isinstance(res.usage, dict) else {},
            "raw": res.raw,
            "error": res.error,
        })

    def _serve_smart_routing_profile_api(self):
        """POST /api/routing/smart/profile {profile, mode, tiers?} — save 3-mode profile config."""
        from ...api import smart_routing as sr
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        if not isinstance(body, dict):
            self._send_json({"error": "body must be a JSON object"}, 400)
            return
        profile = str(body.get("profile") or "").strip()
        if not profile or profile not in (getattr(self.config, "profiles", None) or {}):
            self._send_json({"error": f"Unknown profile: {profile!r}"}, 400)
            return
        try:
            saved = sr.set_profile_smart_config(
                self.config,
                profile=profile,
                mode=body.get("mode", "static"),
                tiers=body.get("tiers"),
                intents=body.get("intents"),
                default=body.get("default"),
                margin_gate=body.get("margin_gate"),
                shadow=body.get("shadow") if "shadow" in body else None,
            )
        except ValueError as exc:
            self._send_json({"error": str(exc)}, 400)
            return
        self._audit("routing.smart_profile", profile=profile, mode=saved["mode"],
                    tiers=saved["tiers"], intents=saved.get("intents"),
                    default=saved.get("default"), margin_gate=saved.get("margin_gate"),
                    shadow=saved.get("shadow"))
        self._send_json({"ok": True, "profile": profile, "smart": saved})

    def _serve_smart_routing_intent_proposals_api(self):
        """GET /api/routing/smart/intent-proposals?profile=NAME

        Most→least proposed intents for a profile (auto_intent), each with the
        model it is currently routed to — the data behind the \"Recommended
        rules\" panel. ``profile`` comes from the query string.
        """
        from ...api.router import intent_proposals
        from urllib.parse import parse_qs, urlparse
        qs = parse_qs(urlparse(self.path or "").query)
        profile = (qs.get("profile") or [""])[0].strip()
        proposals = intent_proposals(self.config, profile=profile, limit=10) if profile else []
        self._send_json({"profile": profile, "proposals": proposals})

    def _serve_routing_intent_metrics_api(self):
        """GET /api/routing/intent-metrics?hours=24 — Auto Intent v2 JSON snapshot.

        Live in-process counters (classifier calls, cache hits, coalesced calls,
        exclusions, selections, fallbacks, cache occupancy) plus the DB-window
        aggregate over routing_decisions. ?reset=1 drops the in-process counters
        (tests / operator after a config change).
        """
        from urllib.parse import parse_qs, urlparse
        from ...api import intent_metrics as im
        from ...api.classification_cache import get_default_cache
        qs = parse_qs(urlparse(self.path or "").query)
        try:
            hours = max(1, min(168, int((qs.get("hours") or ["24"])[0])))
        except (TypeError, ValueError):
            hours = 24
        if (qs.get("reset") or ["0"])[0] in ("1", "true", "yes"):
            im.reset()
        cache_snap = {}
        try:
            cache_snap = get_default_cache().snapshot()
        except Exception:  # noqa: BLE001
            pass
        snap = im.snapshot(self.engine, hours=hours)
        snap["classification_cache"] = cache_snap
        self._send_json(snap)

    def _serve_routing_rules_api(self):
        """POST /api/routing/rules {rules: [...], profile?} — validate + persist.

        Each rule: {task, profile, action (prefer|block|policy), provider?,
        model?, min_score?, policy?, enabled?}. ``profile`` (optional) scopes
        the rules to that profile's override (``routing_rules:<profile>``).
        Replaces the whole list for that scope.
        """
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        rules = body.get("rules")
        error = validate_routing_rules(rules)
        if error:
            self._send_json({"error": error}, 400)
            return
        from ...api.cost_cache import get_settings
        settings = _ep.resolve_service("settings", fallback=get_settings)
        if settings is None:
            self._send_json({"error": "settings store not initialized"}, 500)
            return
        profile = (body.get("profile") or "").strip() or None
        settings.set_routing_rules(rules, profile=profile)
        self._audit("routing.rules_update", profile=profile, rule_count=len(rules))
        from ...api.router import routing_status
        self._send_json(routing_status(self.config))


    # ── Optional vendor plugins (CUR-368) ──────────────────────────────────
    # The Gemini subscription provider needs a 280 MB binary that a deployment
    # not using it should never pay for, so the vendor is switched on here.

    def _serve_plugin_toggles_api(self):
        """GET /api/settings/plugins — which optional vendors are loaded.

        ``tool`` names the external binary a plugin needs; its status is read
        live so the page can show "installed, v1.5.20" rather than guess.
        """
        from ...api import plugin_toggles
        from ...api import agy_login
        from ...api.tools import agy_cli, codex_cli
        from ...api.cost_cache import get_settings
        settings = _ep.resolve_service("settings", fallback=get_settings)
        # Recent plugin/tool changes straight from the audit log: the operator
        # asked to SEE that install/uninstall happened, in the page, without
        # opening docker logs.
        recent = self._recent_plugin_events()
        self._send_json({
            "plugins": plugin_toggles.describe(settings),
            "tools": {"agy": agy_cli.status().as_dict(),
                      "codex": codex_cli.status().as_dict()},
            "optional": list(plugin_toggles.OPTIONAL_PLUGINS),
            "default_enabled": list(plugin_toggles.DEFAULT_ENABLED),
            "login": agy_login.manager.status(),
            "recent_events": recent,
        })

    _PLUGIN_EVENT_ACTIONS = ("plugin.toggle", "agy.install", "agy.uninstall", "agy.login",
                             "codex.install", "codex.uninstall", "codex.login")

    def _recent_plugin_events(self, limit: int = 8) -> list[dict]:
        """The last plugin/tool audit rows, oldest last, for the card's log strip."""
        try:
            from ...api import audit as audit_mod
            rows = audit_mod.recent_actions(self._PLUGIN_EVENT_ACTIONS, limit=limit)
        except Exception:  # noqa: BLE001 — the log strip must never break the page
            return []
        return rows

    def _serve_plugin_toggle_update_api(self):
        """POST /api/settings/plugins — flip one vendor on or off.

        Body ``{name: "gemini", enabled: true}``. Enabling a plugin that needs a
        binary provisions it; disabling removes the binary and its credential
        state. A failed provision rolls the toggle back: reporting "gemini on"
        while ``agy`` is missing would leave a provider that answers nothing.
        """
        from ...api import plugin_toggles
        from ...api import agy_login
        from ...api.cost_cache import get_settings
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        name = (body.get("name") or "").strip().lower()
        enabled = body.get("enabled")
        if not name or not isinstance(enabled, bool):
            self._send_json({"error": "expected {name: str, enabled: bool}"}, 400)
            return

        settings = _ep.resolve_service("settings", fallback=get_settings)
        tool_report = None
        events: list[dict] = []
        login_report: dict | None = None

        tool_name = plugin_toggles.TOOL_FOR_PLUGIN.get(name)
        if tool_name == "codex":
            from ...api.tools import codex_cli as _tool_cli
            from ...api import codex_login as _tool_login
        else:
            from ...api.tools import agy_cli as _tool_cli
            from ...api import agy_login as _tool_login

        if tool_name and enabled:
            try:
                tool_report = _tool_cli.install().as_dict()
                events.append({"event": f"{tool_name}_install_done", "version": tool_report.get("version")})
                try:
                    self._audit(f"{tool_name}.install", version=tool_report.get("version"),
                                path=tool_report.get("path"))
                except Exception:  # noqa: BLE001 — audit must never fail the toggle
                    pass
            except Exception as exc:  # noqa: BLE001 — install failure ⇒ 502, toggle not set
                self._send_json({"error": str(exc), "name": name, "enabled": False,
                                 "events": [{"event": f"{tool_name}_install_failed",
                                             "detail": str(exc)}]}, 502)
                return

        try:
            plugin_toggles.set_enabled(name, enabled, settings)
        except plugin_toggles.ToggleError as exc:
            self._send_json({"error": str(exc)}, 400)
            return

        if tool_name and not enabled:
            # A pending sign-in is part of the plugin's state: off means it dies
            # WITH the binary, not outliving it as a half-open OAuth flow.
            if tool_name == "codex":
                _tool_login.cancel_all("plugin disabled")
            else:
                killed = _tool_login.manager.cancel("plugin disabled")
                _tool_login.manager.reset()
            un = _tool_cli.uninstall()
            if tool_name == "codex":
                # Credential paths go with the binary: each provider's
                # codex-home was provisioned with the plugin.
                try:
                    from ...api.tools import codex_identity as _codex_ident
                    events.append({"event": "codex_identities_removed",
                                   "providers": _codex_ident.remove_all_identities()})
                except Exception as exc:  # noqa: BLE001
                    events.append({"event": "codex_identity_cleanup_failed", "detail": str(exc)})
            tool_report = {"uninstalled": un}
            events.append({"event": f"{tool_name}_uninstall_done", "removed": un.get("removed")})
            try:
                self._audit(f"{tool_name}.uninstall", removed=un.get("removed"),
                            leftovers=un.get("leftovers"))
            except Exception:  # noqa: BLE001 — audit must never fail the toggle
                pass

        if tool_name == "codex" and enabled:
            # Each ChatGPT provider has its OWN sign-in (per provider NAME), so
            # there is nothing to sign in at plugin-enable time: the provider
            # card starts the device flow once the provider row exists.
            login_report = {"state": "idle", "status": "idle", "url": "", "code": "",
                            "detail": "sign in from the provider card (one sign-in per ChatGPT provider)"}
        elif tool_name == "agy" and enabled:
            # The sign-in starts HERE, at enable, from the toggle itself — not
            # from a separate docker exec. The response carries the authorize
            # URL; the card turns it into a link and a code box.
            try:
                login_report = agy_login.manager.start()
            except agy_login.AgyLoginError as exc:
                login_report = {"state": "failed", "detail": str(exc), "url": ""}
            except Exception as exc:  # noqa: BLE001 — never break the toggle on login
                login_report = {"state": "failed", "detail": str(exc), "url": ""}

        # Reconcile whichever registry this process serves requests from: the
        # runtime's when bound, the module singleton otherwise.
        from ...api.cost_plugins.base import apply_toggles, get_registry
        from ...api.plugin_toggles import enabled_plugins
        registry = _ep.resolve_service("pricing", fallback=get_registry)
        reconciled = apply_toggles(
            registry, getattr(self, "config", None), None,
            enabled_plugins(settings),
        ) if registry is not None else {}
        try:
            self._audit("plugin.toggle", plugin=name, enabled=enabled)
        except Exception:  # noqa: BLE001 — audit must never fail the toggle
            pass
        self._send_json({
            "ok": True,
            "name": name,
            "enabled": enabled,
            "registry": reconciled,
            "tool": tool_report,
            "login": login_report or agy_login.manager.status(),
            "events": events,
            "plugins": plugin_toggles.describe(settings),
        })

    def _serve_plugin_login_api(self):
        """GET /api/settings/plugins/login — the sign-in session's live state."""
        from ...api import agy_login
        self._send_json(agy_login.manager.status())

    def _serve_plugin_login_update_api(self):
        """POST /api/settings/plugins/login — submit the pasted code.

        Body ``{code: "<paste>"}``. The pasted value is the OAuth authorization
        code, or the full URL the browser landed on — the CLI accepts either.
        The code is NEVER audited or logged; only the outcome is.
        """
        from ...api import agy_login
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        code = (body.get("code") or "").strip()
        if not code:
            self._send_json({"error": "expected {code: str}"}, 400)
            return
        try:
            result = agy_login.manager.submit(code)
        except agy_login.AgyLoginError as exc:
            self._send_json({"error": str(exc), "state": "failed"}, 400)
            return
        try:
            # Detail only — never the code itself (audit redacts *_token keys,
            # and a code does not match those, so it must simply not be passed).
            self._audit("agy.login", outcome=result.get("state"))
        except Exception:  # noqa: BLE001 — audit must never fail the toggle
            pass
        status_code = 200 if result.get("state") == "done" else 502
        self._send_json({"ok": result.get("state") == "done", **result}, status_code)

    def _serve_plugin_login_cancel_api(self):
        """POST /api/settings/plugins/login — abandon the pending sign-in."""
        from ...api import agy_login
        result = agy_login.manager.cancel("cancelled by operator")
        self._send_json({"ok": True, **result})
