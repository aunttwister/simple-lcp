"""Entity-owned HTTP endpoint mixin(s): Providers CRUD, testing, discovery, and engine introspection."""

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

_PLAN_STATUS_VALUES = ("active", "cancelled")


def _apply_plan_status(pdata: dict, body: dict) -> str:
    """Write the provider's subscription state from the request body.

    ``plan_status`` is the only field that turns the switch; ``cancelled_at``
    (ISO timestamp) and ``cancelled_note`` ride along with it. "cancelled" is a
    fact about the ACCOUNT (the subscription is gone), not a kill switch: the
    router records the step as excluded with reason ``plan_cancelled``, the
    wire-time gate never attempts it (no retry, no breaker failure), and the
    health prober stops probing it. Clearing (""/"active"/null) is the way back
    after a renewal. An absent key means "unchanged".

    Returns an error string, or "" on success.
    """
    if "plan_status" not in body:
        return ""
    raw = body.get("plan_status")
    val = str(raw).strip().lower() if raw is not None else ""
    if val in ("", "active"):
        pdata.pop("plan_status", None)
        pdata.pop("cancelled_at", None)
        pdata.pop("cancelled_note", None)
        return ""
    if val != "cancelled":
        return "plan_status must be 'active' or 'cancelled'"
    at = body.get("cancelled_at")
    note = body.get("cancelled_note")
    pdata["plan_status"] = "cancelled"
    pdata["cancelled_at"] = (
        str(at).strip()[:40] if at
        else (str(pdata.get("cancelled_at") or "") or
              _ep.datetime.now(timezone.utc).isoformat(timespec="seconds"))
    )
    if note is not None and str(note).strip():
        pdata["cancelled_note"] = str(note).strip()[:160]
    elif "cancelled_note" in body:
        pdata.pop("cancelled_note", None)
    return ""


class ProviderEndpoints:
    """Provider CRUD, testing, chain reorder."""

    config: Any
    _send_json: Any
    _read_body: Any
    #: Declared here so the type checker knows the mixin gets one (the concrete
    #: handler always provides it; several endpoints already call it).
    _audit: Any

    def _serve_providers_list(self):
        cfg = self.config
        providers = {}
        store = _ep.resolve_service("credential_store", fallback=_ep.get_credential_store)
        tstore = _ep._provider_type_store_for(self)
        # Every profile whose chain names each provider. "used_by" is what tells
        # the operator an endpoint is registered but called by nothing.
        used_by: dict[str, list[str]] = {}
        for pname, pcfg in (cfg.profiles or {}).items():
            for step in ((pcfg or {}).get("chain") or []):
                if isinstance(step, dict) and step.get("provider"):
                    used_by.setdefault(step["provider"], []).append(pname)
        for name, pdata in cfg.providers.items():
            providers[name] = {
                "api_base": pdata.get("api_base", ""),
                "models": pdata.get("models", []),
                # The vendor family this entry belongs to, resolved (hard row →
                # declared → inferred). Every UI panel and every vendor-plugin
                # lookup keys on this instead of the literal name, which is what
                # makes a second account of a vendor a first-class provider.
                "type": _ep._resolved_provider_type(cfg, name),
                # A type is DECLARED when the hard provider_types row exists;
                # an inferred/boot-backfilled answer is a name-derived shim.
                "type_declared": bool(tstore and tstore.get(name)),
                "has_api_key": bool(store and store.has(name)),
                # Relay limits as DECLARED (null = not declared, inherit the
                # global default). These MUST be in the payload: the edit form
                # always sends the fields back, so a form that cannot see a
                # stored ceiling would clear it on the next save — silently
                # removing the engine's concurrency cap.
                "max_streams": pdata.get("max_streams"),
                "read_timeout_s": pdata.get("read_timeout_s"),
                # Explicit wait budget at the max_streams ceiling: 0 = spill to
                # the next chain step at once, null = derive from the relay.
                "capacity_wait_s": pdata.get("capacity_wait_s"),
                # Subscription state. "cancelled" means the plan no longer exists:
                # routing skips the provider (reason plan_cancelled), nothing is
                # attempted and it is not probed. Mirrored here so the UI/API can
                # show it without reading the raw config blob.
                "plan_status": ("cancelled"
                                if str(pdata.get("plan_status") or "").strip().lower()
                                == "cancelled" else "active"),
                "cancelled_at": pdata.get("cancelled_at"),
                "cancelled_note": pdata.get("cancelled_note"),
                # Wire family and the interactive-only gate travel with the row
                # so the UI can say "sign-in" for subscription wires instead of
                # guessing credentials from a key badge.
                "wire": pdata.get("wire"),
                "interactive_only": bool(pdata.get("interactive_only")),
                "used_by": sorted(set(used_by.get(name, []))),
            }
        profile_chains = {}
        for pname, pcfg in cfg.profiles.items():
            profile_chains[pname] = pcfg.get("chain", [])
        self._send_json({"providers": providers, "profile_chains": profile_chains})

    def _serve_provider_engine(self, name: str):
        """GET /api/providers/{name}/engine — the inference box's own view.

        A cloud provider's usage card reads the vendor's billing API. A
        self-hosted engine has no billing API, so the numbers that mean
        something live on the box: what is loaded, what is in flight, what is
        queued, how full the KV pool is, and how fast it decodes. This proxies
        ``/health`` and ``/metrics`` from the provider's own ``api_base`` (the
        ``/v1`` suffix stripped) — server-side, because the browser cannot
        reach the LAN address from the gateway's origin.

        Read-only and best-effort: an unreachable box answers **200** with
        ``reachable: false`` and the reason, never a 5xx, so the page still
        renders its gateway-side numbers. The destination is held to the same
        SSRF guard as provider test/discover.
        """
        cfg = self.config
        pdata = cfg.providers.get(name)
        if pdata is None:
            self._send_json({"error": f"provider '{name}' not found"}, 404)
            return
        api_base = str(pdata.get("api_base") or "").rstrip("/")
        root = api_base[:-3].rstrip("/") if api_base.endswith("/v1") else api_base
        raw_models = pdata.get("models")
        declared = ([m for m in raw_models if isinstance(m, str)]
                    if isinstance(raw_models, (list, tuple)) else [])
        out = {
            "provider": name,
            "type": _ep._resolved_provider_type(cfg, name),
            "api_base": api_base,
            "engine": root,
            "reachable": False,
            "declared_models": declared,
            "derived": {},
            "fetched_at": _ep.datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        reason = _ep._validate_api_base_destination(root) if root else "no api_base declared"
        if reason:
            out["error"] = reason
            logger.warning("provider_engine_blocked", provider=name, reason=reason)
            self._send_json(out)
            return
        health, err = _ep._engine_get_json(f"{root}/health")
        if health is None or not isinstance(health, dict):
            out["error"] = err or "engine returned no JSON health payload"
            self._send_json(out)
            return
        counters = _ep._engine_get_counters(f"{root}/metrics", _ENGINE_COUNTER_NAMES)
        out["reachable"] = True
        out["health"] = health
        out["derived"] = _derive_engine_metrics(health, counters)
        self._send_json(out)


    def _serve_provider_presets(self):
        presets = _ep.resolve_service("pricing", fallback=_ep.get_registry).presets
        self._send_json({"presets": presets})

    def _serve_provider_create(self):
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        name = body.get("name")
        if not name:
            self._send_json({"error": "missing 'name' field"}, 400)
            return
        cfg = self.config
        ok, ptype, type_err = _normalise_provider_type(body.get("type"))
        if not ok:
            self._send_json({"error": type_err}, 400)
            return
        provider_data = {
            "api_base": body.get("api_base", ""),
            "models": body.get("models", []),
        }
        # Wire + interactive gate are per-provider facts the UI preset supplies
        # (cost_plugins/gemini_sub.py). Without persisting them the preset's
        # "wire": "agy_acp" was decoration: _select_wire_format then fell back to
        # the OpenAI wire and POSTed to the provider's deliberately-empty
        # api_base, so a Gemini provider could never answer a turn.
        if isinstance(body.get("wire"), str) and body["wire"].strip():
            provider_data["wire"] = body["wire"].strip().lower()
        elif str(body.get("type") or "").strip().lower() == "gemini":
            # The form sends the TYPE, not the wire. A subscription is ACP over
            # stdio by nature, so saving one as type=gemini must also persist its
            # wire — otherwise _select_wire_format falls back to the OpenAI wire
            # and POSTs to an api_base that is empty on purpose.
            provider_data["wire"] = "agy_acp"
        elif str(body.get("type") or "").strip().lower() == "chatgpt":
            # Same fact for a ChatGPT subscription: the wire spawns codex.
            provider_data["wire"] = "codex_exec"
        if isinstance(body.get("interactive_only"), bool):
            provider_data["interactive_only"] = body["interactive_only"]
        elif provider_data.get("wire") == "agy_acp":
            # A subscription row saved from the FORM sends no interactive_only
            # flag (it was only ever carried by the preset), so the consumer-quota
            # gate silently applied to nothing and the pipeline would serve an
            # automated caller a subscription it is not allowed to burn. The wire
            # IS the fact: agy_acp means interactive-only.
            provider_data["interactive_only"] = True
        elif provider_data.get("wire") in ("codex_exec", "codex-exec", "codex"):
            # Codex documents non-interactive automation, so a chatgpt provider
            # is NOT interactive-only by default — but the flag is persisted
            # explicitly so the row's behaviour never depends on a default.
            provider_data["interactive_only"] = False

        if body.get("max_streams"):
            try:
                _ms = int(body["max_streams"])
            except (TypeError, ValueError):
                self._send_json(
                    {"error": "max_streams must be a positive integer (or null to clear)"}, 400)
                return
            if _ms > 0:
                provider_data["max_streams"] = _ms
        # Per-provider relay ceiling. Blank/absent on create means "inherit the
        # global default from Settings", which is a different thing from an
        # explicit 0 (unlimited) — so nothing is written for a blank field.
        if body.get("read_timeout_s"):
            try:
                _rt = float(body["read_timeout_s"])
            except (TypeError, ValueError):
                self._send_json(
                    {"error": "read_timeout_s must be a number of seconds >= 30 (or null to clear)"},
                    400)
                return
            if _rt > 0:
                provider_data["read_timeout_s"] = max(_rt, 30.0)
        # Per-provider wait budget at the max_streams ceiling. 0 = never wait
        # (spill the overflow to the next chain step immediately); blank/absent
        # keeps the measurement-derived budget from the relay.
        if "capacity_wait_s" in body and body["capacity_wait_s"] not in (None, ""):
            try:
                _cw = float(body["capacity_wait_s"])
            except (TypeError, ValueError):
                self._send_json(
                    {"error": "capacity_wait_s must be a number of seconds >= 0 (or null to clear)"},
                    400)
                return
            if _cw < 0:
                self._send_json(
                    {"error": "capacity_wait_s must be a number of seconds >= 0 (or null to clear)"},
                    400)
                return
            provider_data["capacity_wait_s"] = _cw
        _ps_err = _apply_plan_status(provider_data, body)
        if _ps_err:
            self._send_json({"error": _ps_err}, 400)
            return
        cfg.raw.setdefault("providers", {})[name] = provider_data
        cfg.save()
        # The type is a HARD value in the provider_types table (alembic 029),
        # not a free-text string in the config blob. Write the row here so the
        # provider is on the type axis from creation; an absent/empty type means
        # it is inferred from the name.
        tstore = _ep._provider_type_store_for(self)
        if tstore is not None:
            try:
                tstore.set(name, ptype or "")
            except Exception as exc:  # noqa: BLE001
                logger.warning("provider_type_write_failed", provider=name,
                               error=str(exc))
        # Best-effort: learn each model's real served context window so the
        # context-aware router + /v1/models know the true capacity.
        _ep._auto_learn_model_contexts(cfg, name, provider_data.get("api_base", ""))
        # Store the API key (if provided) encrypted in the credential store —
        # never in the git-tracked config.
        if body.get("api_key"):
            store = _ep._credential_store_for(self)
            if store is not None:
                store.set(name, body["api_key"])
            else:
                self._send_json({"error": "credential store not initialized"}, 500)
                return
        # A newly added/updated provider should get its cache entry (if its
        # cost plugin exposes usage/balance/credits) populated on the next
        # background pass rather than waiting for the TTL.
        from ...api.cost_cache import get_refresher
        refresher = _ep.resolve_service("refresher", fallback=get_refresher)
        if refresher is not None:
            refresher.request_refresh(provider=name)
        _ep._wire_provider_plugin(name)
        # A subscription provider needs its own binary + credential HOME BEFORE
        # anyone can sign in to it: that is what makes "add another gemini sub"
        # a per-provider act rather than a shared-account accident.
        identity = _ep._provision_identity_for(self, name)
        self._audit("provider.create", provider=name)
        self._send_json({"ok": True, "provider": name, "identity": identity})

    def _serve_provider_update(self, name: str):
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        cfg = self.config
        if name not in cfg.providers:
            self._send_json({"error": f"provider '{name}' not found"}, 404)
            return
        pdata = cfg.raw["providers"][name]
        if "api_key" in body:
            store = _ep._credential_store_for(self)
            if store is not None:
                store.set(name, body.get("api_key") or "")
            else:
                self._send_json({"error": "credential store not initialized"}, 500)
                return
        if "type" in body:
            ok, ptype, type_err = _normalise_provider_type(body.get("type"))
            if not ok:
                self._send_json({"error": type_err}, 400)
                return
            # The type is stored in the HARD provider_types table, never in the
            # config blob. An explicit empty value clears the row, returning the
            # entry to name inference — the way back from a wrong type.
            tstore = _ep._provider_type_store_for(self)
            if tstore is not None:
                try:
                    tstore.set(name, ptype or "")
                except Exception as exc:  # noqa: BLE001
                    logger.warning("provider_type_write_failed", provider=name,
                                   error=str(exc))
            pdata.pop("type", None)
        if "api_base" in body:
            pdata["api_base"] = body["api_base"]
        if "models" in body:
            pdata["models"] = body["models"]
        if isinstance(body.get("wire"), str) and body["wire"].strip():
            pdata["wire"] = body["wire"].strip().lower()
        elif str(body.get("type") or "").strip().lower() == "gemini":
            pdata["wire"] = "agy_acp"
        elif str(body.get("type") or "").strip().lower() == "chatgpt":
            pdata["wire"] = "codex_exec"
        if isinstance(body.get("interactive_only"), bool):
            pdata["interactive_only"] = body["interactive_only"]
        elif pdata.get("wire") == "agy_acp":
            pdata["interactive_only"] = True
        elif pdata.get("wire") in ("codex_exec", "codex-exec", "codex"):
            pdata["interactive_only"] = False
        if "max_streams" in body:
            # Declared concurrency ceiling for this provider, shared by every profile
            # routed to it. Absent/null/0/negative CLEARS the ceiling (unlimited) —
            # LCP never invents a capacity the deployment did not declare.
            raw = body["max_streams"]
            if raw in (None, "", 0, "0"):
                pdata.pop("max_streams", None)
            else:
                try:
                    val = int(raw)
                except (TypeError, ValueError):
                    self._send_json(
                        {"error": "max_streams must be a positive integer (or null to clear)"},
                        400)
                    return
                if val < 1:
                    pdata.pop("max_streams", None)
                else:
                    pdata["max_streams"] = val
        if "read_timeout_s" in body:
            # Per-provider silence ceiling for the relay. null/""/0 CLEARS the
            # override so the provider falls back to the global default in the
            # Settings page — never to "unbounded", because an unbounded step can
            # hold a decode slot for as long as the TCP stack allows.
            raw_rt = body["read_timeout_s"]
            if raw_rt in (None, "", 0, "0"):
                pdata.pop("read_timeout_s", None)
            else:
                try:
                    val_rt = float(raw_rt)
                except (TypeError, ValueError):
                    self._send_json(
                        {"error": "read_timeout_s must be a number of seconds >= 30 (or null to clear)"},
                        400)
                    return
                if val_rt <= 0:
                    pdata.pop("read_timeout_s", None)
                else:
                    pdata["read_timeout_s"] = max(val_rt, 30.0)
        if "capacity_wait_s" in body:
            # Per-provider wait budget at the max_streams ceiling. null/"" clears
            # it (back to the relay-measured derivation); 0 = skip at once so the
            # chain falls over to the next step without parking the caller.
            raw_cw = body["capacity_wait_s"]
            if raw_cw in (None, ""):
                pdata.pop("capacity_wait_s", None)
            else:
                try:
                    val_cw = float(raw_cw)
                except (TypeError, ValueError):
                    self._send_json(
                        {"error": "capacity_wait_s must be a number of seconds >= 0 (or null to clear)"},
                        400)
                    return
                if val_cw < 0:
                    self._send_json(
                        {"error": "capacity_wait_s must be a number of seconds >= 0 (or null to clear)"},
                        400)
                    return
                pdata["capacity_wait_s"] = val_cw
        _ps_err = _apply_plan_status(pdata, body)
        if _ps_err:
            self._send_json({"error": _ps_err}, 400)
            return
        cfg.save()
        # Best-effort: refresh the models' served context windows.
        _ep._auto_learn_model_contexts(cfg, name, pdata.get("api_base", ""))
        # See create: request a background cache refresh for this provider.
        from ...api.cost_cache import get_refresher
        refresher = _ep.resolve_service("refresher", fallback=get_refresher)
        if refresher is not None:
            refresher.request_refresh(provider=name)
        _ep._wire_provider_plugin(name)
        # Editing may have just turned this row INTO a subscription (type=gemini):
        # give it an identity now so the sign-in button in the form works without
        # a second save.
        identity = _ep._provision_identity_for(self, name)
        self._audit("provider.update", provider=name,
                    fields=sorted(k for k in body if k != "api_key"))
        self._send_json({"ok": True, "provider": name, "identity": identity})

    def _serve_provider_delete(self, name: str):
        cfg = self.config
        if name not in cfg.providers:
            self._send_json({"error": f"provider '{name}' not found"}, 404)
            return
        # ── Dependency check: which profiles would be left with NOTHING to try? ──
        # Removing a provider from a chain is safe while another step remains.
        # Emptying a chain is not: the config loader refuses an empty chain, and a
        # request for that profile has no route at all. Refuse by default so a human
        # can re-point the profile first; `?force=1` proceeds into the invalidated
        # state, which is recorded and surfaced rather than silently wiped.
        force = "force=1" in (self.path or "") or "force=true" in (self.path or "")
        emptied = [
            pname for pname, pcfg in (cfg.raw.get("profiles") or {}).items()
            if (pcfg.get("chain") or [])
            and all((step or {}).get("provider") == name for step in pcfg["chain"])
        ]
        if emptied and not force:
            self._send_json({
                "error": (f"provider '{name}' is the only route for profile(s) "
                          f"{', '.join(sorted(emptied))}; deleting it would leave them "
                          f"with no chain. Re-point the profile first, or retry with "
                          f"?force=1 to delete and mark them invalid."),
                "code": "provider_in_use",
                "profiles_emptied": sorted(emptied),
            }, 409)
            return
        del cfg.raw["providers"][name]
        for pname, pcfg in cfg.raw["profiles"].items():
            pcfg["chain"] = [c for c in pcfg.get("chain", []) if c.get("provider") != name]
        cfg.save()
        # Clear any stored credential for the deleted provider
        store = _ep._credential_store_for(self)
        if store is not None:
            store.set(name, "")
        # A subscription provider's Google sign-in is a credential too: delete its
        # credential HOME and binary with the provider. Leaving it would strand a
        # live Google account inside the container that no row points at — and a
        # later provider created under the same name would silently inherit it.
        identity_removed = None
        try:
            from ...api import agy_login
            from ...api.tools import agy_identity
            agy_login.drop_manager(name)
            identity_removed = agy_identity.remove_identity(name).get("removed")
            if identity_removed:
                self._audit("agy.identity.removed", provider=name,
                            removed=identity_removed)
        except Exception as exc:  # noqa: BLE001 — never fail a delete on identity cleanup
            logger.warning("provider_identity_remove_failed", provider=name,
                           error=str(exc))
        # A ChatGPT subscription's sign-in home is a credential directory too.
        try:
            from ...api import codex_login
            from ...api.tools import codex_identity
            codex_login.drop_manager(name)
            codex_removed = codex_identity.remove(name).get("removed")
            if codex_removed:
                self._audit("codex.identity.removed", provider=name,
                            removed=codex_removed)
        except Exception as exc:  # noqa: BLE001
            logger.warning("provider_codex_identity_remove_failed", provider=name,
                           error=str(exc))
        # Drop the hard provider-type row for the deleted provider.
        tstore = _ep._provider_type_store_for(self)
        if tstore is not None:
            try:
                tstore.drop(name)
            except Exception as exc:  # noqa: BLE001
                logger.warning("provider_type_drop_failed", provider=name,
                               error=str(exc))
        # Cascade: a provider's persisted circuit-breaker health is otherwise
        # immortal — attach_engine() materializes EVERY provider_health row at
        # boot, so /health and /api/providers/health kept listing the deleted
        # provider across restarts. Drop its rows here so the delete is complete.
        health_rows_removed = 0
        try:
            cb = _ep.resolve_service("circuit_breaker", fallback=_ep.get_circuit_breaker)
            health_rows_removed = cb.forget_provider(name)
        except Exception as exc:  # noqa: BLE001 — never fail a delete on health bookkeeping
            logger.warning("provider_delete_health_cascade_failed",
                           provider=name, error=str(exc))
        # Cascade: the model registry names this provider inside every logical
        # model's provider_mappings. Left behind, the UI keeps advertising the
        # deleted provider as serving those models and routing can resolve a
        # mapping to a provider that no longer exists.
        mappings_updated, models_unserved = _strip_provider_from_registry(self.engine, name)
        if emptied:
            logger.warning("provider_delete_invalidated_profiles",
                           provider=name, profiles=sorted(emptied))
            _fire_alert("profile_invalid", "critical",
                        f"Profile(s) {', '.join(sorted(emptied))} left without a route",
                        (f"Deleting provider '{name}' emptied the chain of "
                         f"{', '.join(sorted(emptied))}. Those profiles now return "
                         f"503 profile_invalid until a step is added."),
                        dedup_key=f"profile_invalid:{name}")
        plugin_dropped = _unwire_provider_plugin(name)
        self._audit("provider.delete", provider=name,
                    health_rows_removed=health_rows_removed,
                    registry_mappings_updated=mappings_updated,
                    models_unserved=models_unserved,
                    plugin_dropped=plugin_dropped,
                    profiles_emptied=sorted(emptied))
        self._send_json({"ok": True, "deleted": name,
                         "health_rows_removed": health_rows_removed,
                         "registry_mappings_updated": mappings_updated,
                         "models_unserved": models_unserved,
                         "plugin_dropped": plugin_dropped,
                         "profiles_emptied": sorted(emptied)})

    def _serve_provider_rename(self, name: str):
        """POST /api/providers/{name}/rename  {new_name: "..."} — rename a provider.

        Renaming is NOT create-then-delete: the provider's config entry, every
        profile chain step that references it, and its stored credential are
        moved to the new name atomically. Rejects missing/empty/duplicate names
        and no-op renames.
        """
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        new_name = (body.get("new_name") or "").strip()
        if not new_name:
            self._send_json({"error": "missing 'new_name' field"}, 400)
            return
        cfg = self.config
        if name not in cfg.providers:
            self._send_json({"error": f"provider '{name}' not found"}, 404)
            return
        if new_name == name:
            self._send_json({"ok": True, "provider": name, "renamed": False})
            return
        if new_name in cfg.providers:
            self._send_json({"error": f"provider '{new_name}' already exists"}, 409)
            return

        # Move the config entry.
        cfg.raw["providers"][new_name] = cfg.raw["providers"].pop(name)
        # Re-point every chain step that referenced the old provider.
        steps_updated = 0
        for pname, pcfg in cfg.raw.get("profiles", {}).items():
            for step in pcfg.get("chain", []):
                if step.get("provider") == name:
                    step["provider"] = new_name
                    steps_updated += 1
        cfg.save()

        # Move stored credentials (api key / cookie / workspace id).
        store = _ep._credential_store_for(self)
        if store is not None:
            try:
                if store.has(name):
                    store.set(new_name, store.get(name) or "")
                    store.set(name, "")
                if store.has_cookie(name):
                    store.set_cookie(new_name, store.get_cookie(name) or "")
                    store.set_cookie(name, "")
                if store.has_workspace_id(name):
                    store.set_workspace_id(new_name, store.get_workspace_id(name) or "")
                    store.set_workspace_id(name, "")
            except Exception as exc:  # noqa: BLE001 — rename must not fail wholesale
                logger.warning("provider_rename_credential_move_failed",
                               provider=name, new_name=new_name, error=str(exc))

        # Move the hard provider-type row to the new name (delete + rewrite):
        # the row keys on the provider name, so it must follow the rename.
        tstore = _ep._provider_type_store_for(self)
        if tstore is not None:
            try:
                old_type = tstore.get(name) or ""
                tstore.drop(name)
                tstore.set(new_name, old_type)
            except Exception as exc:  # noqa: BLE001 — rename must not fail wholesale
                logger.warning("provider_type_rename_failed", provider=name,
                               new_name=new_name, error=str(exc))

        # Drop the live plugin under the old identity and bind it under the new.
        _unwire_provider_plugin(name)
        _ep._wire_provider_plugin(new_name)

        # Fresh cache entry for the new name on the next background pass.
        from ...api.cost_cache import get_refresher
        refresher = _ep.resolve_service("refresher", fallback=get_refresher)
        if refresher is not None:
            refresher.request_refresh(provider=new_name)

        # Cascade the rename through the tables that key on the provider NAME:
        # registry mappings and persisted circuit-breaker health. Without this the
        # old name survives as a ghost provider in /health and keeps being listed
        # as serving models that the new provider actually serves.
        registry_rows = _rekey_provider_in_registry(self.engine, name, new_name)

        logger.info("provider_renamed", provider=name, new_name=new_name,
                    chain_steps_updated=steps_updated,
                    registry_rows=registry_rows)
        self._audit("provider.rename", provider=name, new_name=new_name,
                    chain_steps_updated=steps_updated,
                    registry_rows=registry_rows)
        self._send_json({"ok": True, "provider": new_name, "renamed": True,
                         "chain_steps_updated": steps_updated,
                         "registry_rows": registry_rows})

    # ── Test-connection model resolution ─────────────────────────────────────

    def _provider_models(self, provider: str) -> list:
        """Models this provider is REGISTERED to serve, in declared order.

        Read from the provider row first (``config.providers[name]["models"]``),
        then union any models the profile chains name — a model served only via a
        chain step is still a model this endpoint can be asked for, and probing
        with it is meaningful. Never invents an id: an empty list means the
        provider genuinely has no model to test with.
        """
        if not provider:
            return []
        cfg = self.config
        out, seen = [], set()

        def add(m):
            m = m.strip() if isinstance(m, str) else ""
            if m and m not in seen:
                seen.add(m)
                out.append(m)

        row = {}
        providers = getattr(cfg, "providers", None) or {}
        if isinstance(providers, dict):
            row = providers.get(provider) or {}
        if isinstance(row, dict):
            for m in (row.get("models") or []):
                add(m)
        for pcfg in ((getattr(cfg, "profiles", None) or {}) or {}).values():
            for step in ((pcfg or {}).get("chain") or []):
                if (step or {}).get("provider") == provider:
                    add(step.get("model"))
        return out

    def _resolve_test_model(self, provider: str, requested: str = "",
                            profile: str = "") -> tuple:
        """(model, source) to probe with — never a hardcoded model id.

        Priority: an explicit ``requested`` model (source ``request``) → the model
        the named ``profile``'s chain uses for this provider (source ``chain``) →
        the provider's first registered model (source ``provider_models``).
        Returns ``("", "none")`` when there is nothing to probe, so the endpoint
        refuses instead of inventing a model the endpoint does not serve.

        The old ``"gpt-3.5-turbo"`` default answered ``400 unsupported_model`` on
        every provider whose catalogue is namespaced (commandcode):
        ``Model "gpt-3.5-turbo" is not supported on this endpoint`` — which read
        as a broken provider rather than a broken probe, and buried the real
        verdict (the pair's actual model answering 429 insufficient_quota).
        """
        if isinstance(requested, str) and requested.strip():
            return requested.strip(), "request"

        models = self._provider_models(provider)
        if not models:
            return "", "none"

        # The dead pair is identified by (profile, provider) on the health page:
        # probe the model THAT chain step names, because that is the link the
        # operator is asking about.
        if profile:
            pcfg = (getattr(self.config, "profiles", None) or {}).get(profile) or {}
            for step in (pcfg.get("chain") or []):
                if (step or {}).get("provider") == provider and (step.get("model") or "").strip():
                    m = step["model"].strip()
                    if m in models:
                        return m, "chain"
                    # A chain step naming a model the row no longer lists is still
                    # the model being routed to — probe it, and say so.
                    return m, "chain_unregistered"

        # Any profile's chain, then the provider's own first entry.
        chain_models = []
        for pcfg in ((getattr(self.config, "profiles", None) or {}) or {}).values():
            for step in ((pcfg or {}).get("chain") or []):
                if (step or {}).get("provider") == provider and step.get("model"):
                    chain_models.append(step["model"])
        for m in chain_models:
            if m in models:
                return m, "chain"
        return models[0], "provider_models"

    def _test_wire_is_anthropic(self, provider: str, model: str) -> bool:
        """True when the proxy would address *model* over the Anthropic Messages API.

        Delegates to the pipeline's own selector so the Test button cannot
        disagree with the request path: an explicit ``wire`` on the provider row
        (e.g. ``anthropic`` on commandcode) makes EVERY model Anthropic-wired and
        an id-only guess would probe the wrong endpoint.
        """
        try:
            from ...api.request_pipeline import (
                ANTHROPIC_WIRE, _provider_row, _select_wire_format,
            )
            row = _provider_row({"provider": provider, "model": model}, self.config)
            return _select_wire_format({"provider": provider, "model": model,
                                        **row}, {"model": model}, self.config) == ANTHROPIC_WIRE
        except Exception as exc:  # noqa: BLE001 — never let wire detection break a probe
            logger.warning("provider_test_wire_detect_failed", provider=provider,
                           model=model, error=str(exc))
            return is_anthropic_model(model)
    # ══ per-provider agy identity (Gemini subscriptions) ══════════════════
    # A Gemini subscription is not an API key: it is a Google sign-in held by
    # the agy binary. One sign-in per provider means N subscriptions need N
    # credential HOMEs, so these four endpoints make the sign-in a property of
    # the PROVIDER rather than of the deployment.

    def _identity_of(self, name: str):
        """(provider_cfg, plugin_identity) or (None, error) for a gemini provider.

        Returns ``(cfg, None)`` when the named provider is not a subscription
        type: the caller then answers "not applicable" instead of pretending a
        sign-in exists.
        """
        cfg = self.config
        if name not in cfg.providers:
            return None, f"provider '{name}' not found"
        from ...api.provider_type import type_of
        try:
            ptype = type_of(cfg, name)
        except Exception:  # noqa: BLE001 — an unreadable type is not a subscription
            ptype = ""
        if ptype not in ("gemini", "chatgpt"):
            return None, f"provider '{name}' is type '{ptype}', not a gemini subscription"
        return cfg.providers[name], None

    def _is_chatgpt(self, name: str) -> bool:
        """True when this provider is a ChatGPT subscription (codex) identity."""
        try:
            from ...api.provider_type import type_of
            return type_of(self.config, name) == "chatgpt"
        except Exception:  # noqa: BLE001
            return False

    def _serve_provider_identity(self, name: str):
        """GET /api/providers/{name}/identity — install state + sign-in state.

        A provider that existed BEFORE identities became per-provider has no
        directory yet: it is provisioned here on first read (country: the binary is
        copied, the shared sign-in is adopted once). Without this the operator's
        already-signed-in subscription would report "not signed in" after the cut
        until they happened to press Save, which is exactly the kind of silent
        regression this route exists to prevent.
        """
        from ...api import agy_login
        from ...api.tools import agy_identity
        _cfg, err = self._identity_of(name)
        if err:
            self._send_json({"error": err}, 404 if "not found" in err else 400)
            return
        if self._is_chatgpt(name):
            from ...api import codex_login
            from ...api.tools import codex_identity
            adoption = None
            if not codex_identity.home_for(name).exists():
                try:
                    adoption = codex_identity.ensure_binary(name)
                except Exception as exc:  # noqa: BLE001 — report, don't pretend
                    adoption = {"error": str(exc)}
            st = codex_identity.status_for(name)
            self._send_json({
                "provider": name,
                "tools": st,
                "signed_in": bool(st.get("signed_in")),
                "home": str(codex_identity.home_for(name)),
                "login": codex_login.manager_for(name).status(),
                **({"provisioned": adoption} if adoption else {}),
            })
            return
        adoption = None
        if not agy_identity.tools_dir_for(name).joinpath("agy").exists():
            adoption = _ep._provision_identity_for(self, name)
        st = agy_identity.status_for(name)
        self._send_json({
            "provider": name,
            "tools": st,
            "signed_in": agy_identity.signed_in_for(name) if st.get("installed") else False,
            "home": str(agy_identity.home_for(name)),
            "login": agy_login.manager_for(name).status(),
            **({"provisioned": adoption} if adoption else {}),
        })

    def _serve_provider_identity_signout(self, name: str):
        """POST /api/providers/{name}/identity/signout — sign THIS provider out.

        Removes only this provider's Google token: the binary stays (so signing
        in again is one round-trip, not a 280 MB re-provision) and no other
        subscription's credential directory is touched.
        """
        from ...api.tools import agy_identity
        _cfg, err = self._identity_of(name)
        if err:
            self._send_json({"error": err}, 404 if "not found" in err else 400)
            return
        if self._is_chatgpt(name):
            from ...api import codex_login
            from ...api.tools import codex_identity
            result = codex_identity.sign_out(name)
            codex_login.manager_for(name).reset()
            try:
                self._audit("codex.identity.signed_out", provider=name,
                            token_removed=bool(result.get("removed")))
            except Exception:  # noqa: BLE001 — audit must never fail the sign-out
                pass
            st = codex_identity.status_for(name)
            self._send_json({
                "ok": True,
                "provider": name,
                "token_removed": bool(result.get("removed")),
                "signed_in": False,
                "tools": st,
                "home": str(codex_identity.home_for(name)),
            })
            return
        result = agy_identity.sign_out(name)
        try:
            self._audit("agy.identity.signed_out", provider=name,
                        token_removed=bool(result.get("token_removed")))
        except Exception:  # noqa: BLE001 — audit must never fail the sign-out
            pass
        if not result.get("ok"):
            self._send_json(result, 400)
            return
        st = agy_identity.status_for(name)
        self._send_json({
            "ok": True,
            "provider": name,
            "token_removed": result.get("token_removed"),
            "signed_in": False,
            "tools": st,
            "home": str(agy_identity.home_for(name)),
        })

    def _serve_provider_identity_login_start(self, name: str):
        """POST /api/providers/{name}/identity/login — provision + start sign-in.

        Provisioning is per provider: the binary is copied (not re-downloaded)
        and the credential HOME is created empty, so the URL the operator opens
        signs into THIS provider's account and no other.
        """
        from ...api import agy_login
        from ...api.tools import agy_identity, agy_cli
        _cfg, err = self._identity_of(name)
        if err:
            self._send_json({"error": err}, 404 if "not found" in err else 400)
            return
        if self._is_chatgpt(name):
            from ...api import codex_login
            from ...api.tools import codex_identity
            try:
                tool = codex_identity.ensure_binary(name)
            except Exception as exc:  # noqa: BLE001 — install failure ⇒ 502
                self._send_json({"error": str(exc), "provider": name}, 502)
                return
            try:
                report = codex_login.manager_for(name).start(force=True)
            except codex_login.CodexLoginError as exc:
                self._send_json({"error": str(exc), "provider": name,
                                 "tools": tool, "state": "failed"}, 502)
                return
            try:
                self._audit("codex.login.started", provider=name)
            except Exception:  # noqa: BLE001 — audit must never fail the login
                pass
            self._send_json({"ok": True, "provider": name, "tools": tool, **report})
            return
        try:
            tool = agy_identity.ensure_binary(name)
        except agy_cli.AgyToolError as exc:
            self._send_json({"error": str(exc), "provider": name}, 502)
            return
        try:
            report = agy_login.manager_for(name).start(force=True)
        except agy_login.AgyLoginError as exc:
            self._send_json({"error": str(exc), "provider": name,
                             "tools": tool, "state": "failed"}, 502)
            return
        try:
            self._audit("agy.login.started", provider=name)
        except Exception:  # noqa: BLE001 — audit must never fail the login
            pass
        self._send_json({"ok": True, "provider": name, "tools": tool, **report})

    def _serve_provider_identity_login_code(self, name: str):
        """POST /api/providers/{name}/identity/code — submit the pasted code."""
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
        if self._is_chatgpt(name):
            # The device flow polls OpenAI by itself: "done" arrives when the
            # CLI exits 0, so a submit only acknowledges and the card re-polls.
            from ...api import codex_login
            try:
                result = codex_login.manager_for(name).submit(code)
            except codex_login.CodexLoginError as exc:
                self._send_json({"error": str(exc), "state": "failed", "provider": name}, 400)
                return
            self._send_json({"ok": True, "provider": name, **result})
            return
        try:
            result = agy_login.manager_for(name).submit(code)
        except agy_login.AgyLoginError as exc:
            self._send_json({"error": str(exc), "state": "failed", "provider": name}, 400)
            return
        try:
            # Outcome only — the authorization code itself is never audited.
            self._audit("agy.login", provider=name, outcome=result.get("state"))
        except Exception:  # noqa: BLE001
            pass
        ok = result.get("state") == "done"
        self._send_json({"ok": ok, "provider": name, **result}, 200 if ok else 502)

    def _serve_provider_identity_login_cancel(self, name: str):
        """POST /api/providers/{name}/identity/cancel — abandon this sign-in."""
        if self._is_chatgpt(name):
            from ...api import codex_login
            result = codex_login.manager_for(name).cancel("cancelled by operator")
            self._send_json({"ok": True, "provider": name, **result})
            return
        from ...api import agy_login
        result = agy_login.manager_for(name).cancel("cancelled by operator")
        self._send_json({"ok": True, "provider": name, **result})

    #: Wires that talk to a process, not a URL. A provider on one of these has
    #: no HTTP surface to test, so an api_base in the form is meaningless.
    STDIO_WIRES = frozenset({"agy", "agy_acp", "agy-acp", "acp", "antigravity",
                             "codex", "codex_exec", "codex-exec"})

    def _wire_is_stdio(self, provider: str) -> bool:
        """True when this provider is driven over stdio rather than HTTP.

        Reads the provider ROW's ``wire`` the same way the request pipeline does
        (``_select_wire_format`` accepts the preset's ``agy_acp``), so the Test
        button cannot disagree with the path a real request takes.
        """
        if not provider:
            return False
        # ``getattr`` on self: this helper is reached from tests that build the
        # endpoint mixin without a handler config, and an unknown provider is
        # simply "not stdio" rather than an exception.
        config = getattr(self, "config", None)
        if config is None:
            return False
        providers = getattr(config, "providers", None) or {}
        row = providers.get(provider) or {}
        if not isinstance(row, dict):
            return False
        wire = str(row.get("wire") or "").strip().lower()
        if wire in self.STDIO_WIRES:
            return True
        if wire:
            return False
        # No explicit wire: fall back to the type, because a gemini subscription
        # is stdio by nature and its preset is what sets the wire in the first
        # place (a row saved before the preset carried `wire` has none).
        try:
            from ...api.provider_type import type_of
            return type_of(config, provider) in ("gemini", "chatgpt")
        except Exception:  # noqa: BLE001 — an unreadable type is not stdio
            return False

    def _serve_provider_test(self):
        import urllib.request
        import urllib.error
        import ssl
        import time

        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        api_base = body.get("api_base", "").rstrip("/")
        api_key = body.get("api_key", "")
        model = body.get("model", "")
        provider = body.get("provider", "")
        profile = (body.get("profile") or "").strip()
        # Resolve API key from credential store if not provided inline
        key_source = "inline"
        if not api_key and provider:
            store = _ep._credential_store_for(self)
            if store is not None:
                api_key = store.get(provider) or ""
                if api_key:
                    key_source = "credential_store"
        # API key is optional — providers like llama.cpp (local) need none.
        # api_base is optional for PLUGIN-backed providers whose data source is
        # not HTTP at all: a Gemini subscription speaks ACP over stdio through
        # the agy binary (preset api_base="" ON PURPOSE), so demanding a URL
        # here made "Test connection" structurally impossible for it. The
        # plugin check must come BEFORE the api_base requirement, not after.
        #
        # The check keys on the PROVIDER's wire, not on whether the field happens
        # to be empty. The operator's report was "I cannot test connection
        # either" with https://api.openai.com/v1 still sitting in the box: a
        # non-empty URL then fell through to a real HTTP probe, which can only
        # ever answer 401 for an account that has a Google sign-in and no key.
        # A provider that cannot speak HTTP must never be probed over HTTP,
        # whatever the form contains.
        if not api_base or self._wire_is_stdio(provider):
            plugin_probe = None
            if provider:
                registry = _ep.resolve_service("pricing", fallback=_ep.get_registry)
                plugin_probe = registry.for_provider(provider) if registry else None
            if plugin_probe is None or not hasattr(plugin_probe, "probe_connection"):
                # A stdio provider with no plugin cannot be tested at all — say
                # that, not "missing 'api_base'", which would send the operator
                # to fill in a URL that cannot fix it.
                if api_base:
                    self._send_json({"ok": False, "via": "plugin",
                                     "error": ("this provider is driven over stdio, not HTTP — "
                                               "there is nothing at its api_base to probe")}, 400)
                else:
                    self._send_json({"error": "missing 'api_base'"}, 400)
                return
            result = plugin_probe.probe_connection()
            result.setdefault("provider", provider)
            result["via"] = "plugin"
            self._send_json(result)
            return

        ssrf_reason = _ep._validate_api_base_destination(api_base)
        if ssrf_reason:
            logger.warning("provider_test_blocked_ssrf", api_base=api_base, reason=ssrf_reason)
            self._send_json({"error": f"api_base not allowed: {ssrf_reason}"}, 400)
            return

        test_model, model_source = self._resolve_test_model(provider, model, profile)
        if not test_model:
            logger.warning("provider_test_no_model", provider=provider or "",
                           api_base=api_base)
            self._send_json({
                "ok": False,
                "code": "test_model_required",
                "error": ("No model to test with: this provider has no registered models "
                          "and no profile chain names one. Add a model on the "
                          "Configuration tab, or pass one explicitly."),
            }, 400)
            return
        # Claude models on providers such as commandcode answer 403 on
        # /chat/completions and only speak the Anthropic Messages API. The Test
        # button therefore has to select the same wire format the proxy path
        # does, or a perfectly working Claude route reports as broken here.
        test_anthropic = self._test_wire_is_anthropic(provider, test_model)

        if test_anthropic:
            url = f"{api_base}{ANTHROPIC_MESSAGES_PATH}"
            # 64, not 5: Claude 5 emits a `thinking` block ahead of the answer and
            # a tiny budget is consumed entirely by it — measured, and it still
            # returns 200 with no visible text, so a 5-token probe proves nothing.
            test_body = json.dumps(to_anthropic({
                "model": test_model,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 64,
            }, test_model)).encode()
        else:
            url = f"{api_base}/chat/completions"
            test_body = json.dumps({
                "model": test_model,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 5,
            }).encode()

        logger.info(
            "provider_test_start",
            provider=provider or "",
            api_base=api_base,
            model=test_model,
            key_source=key_source,
        )

        start_ts = time.monotonic()
        headers = _browser_headers(api_base)
        # OpenCode's Go inference route rejects a request that carries no
        # ``x-opencode-session`` (400 MissingSessionID) while the chat path has
        # sent it since CUR-350. The Test button therefore probed a route the
        # proxy can use and reported it broken — the header is the vendor's
        # requirement, so the probe sends what the proxy sends. Keyed on the
        # destination, using the same helper the request path uses, so no other
        # provider's headers change.
        from ...api.request_pipeline import _needs_session_header
        if _needs_session_header(provider, api_base):
            headers["x-opencode-session"] = "lcp-probe-" + base64.b16encode(
                os.urandom(8)).decode()
        if api_key:
            if test_anthropic:
                headers["x-api-key"] = api_key
                headers["anthropic-version"] = ANTHROPIC_API_VERSION
            else:
                headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(url, data=test_body, headers=headers)
        try:
            ctx = ssl.create_default_context()
            with urllib.request.urlopen(req, timeout=10, context=ctx) as resp:
                result = json.loads(resp.read().decode())
                model_used = result.get("model", "unknown")
                duration_ms = round((time.monotonic() - start_ts) * 1000)
                logger.info(
                    "provider_test_ok",
                    provider=provider or "",
                    api_base=api_base,
                    model_returned=model_used,
                    status=resp.status,
                    duration_ms=duration_ms,
                )
                self._send_json({"ok": True, "model": model_used, "status": resp.status,
                                 "tested_model": test_model,
                                 "model_source": model_source})
        except urllib.error.HTTPError as e:
            duration_ms = round((time.monotonic() - start_ts) * 1000)
            err_body = ""
            if e.fp:
                try:
                    err_body = e.read().decode("utf-8", errors="replace")
                except Exception:
                    err_body = ""

            # Detect Cloudflare-specific signatures. Real-world bodies vary:
            #   - "error code: 1010\n"           (minimal — what commandcode returns)
            #   - full HTML challenge page with "Ray ID: ..." and "cloudflare"
            #   - JSON-ish or plain "error 1010"
            body_lower = err_body.lower()
            is_cloudflare = (
                "cloudflare" in body_lower
                or "error 1010" in body_lower
                or "error code: 1010" in body_lower
                or "error code 1010" in body_lower
                or "error code=1010" in body_lower
                or "ray id:" in body_lower
            )
            ray_id = ""
            if "cf-ray" in body_lower:
                import re
                m = re.search(r"cf-ray[:\s]+([a-z0-9-]+)", body_lower)
                if m:
                    ray_id = m.group(1)
            if not ray_id and "ray id:" in body_lower:
                import re
                m = re.search(r"ray\s*id[:\s]+([a-z0-9-]+)", body_lower)
                if m:
                    ray_id = m.group(1)
            # Also check response headers for cf-ray
            cf_ray_header = ""
            if hasattr(e, "headers"):
                hdrs = dict(e.headers) if isinstance(e.headers, dict) else {}
                cf_ray_header = hdrs.get("cf-ray") or hdrs.get("Cf-Ray") or ""
                if cf_ray_header and not ray_id:
                    ray_id = cf_ray_header
                if cf_ray_header:
                    is_cloudflare = True

            logger.warning(
                "provider_test_http_error",
                provider=provider or "",
                api_base=api_base,
                status=e.code,
                duration_ms=duration_ms,
                cloudflare_block=is_cloudflare,
                cf_ray=ray_id,
                error_preview=err_body[:500],
            )

            response = {"ok": False, "status": e.code,
                        "tested_model": test_model,
                        "model_source": model_source}
            if is_cloudflare:
                response["error"] = (
                    "Cloudflare block (error 1010) — the request was rejected at the "
                    "TLS layer because it does not appear to come from a real browser."
                )
                if ray_id:
                    response["cf_ray"] = ray_id
            else:
                msg, code, etype = _friendly_provider_error(provider, e.code, err_body)
                response["error"] = msg
                if code:
                    response["code"] = code
                if etype:
                    response["type"] = etype
            self._send_json(response)
        except Exception as e:
            duration_ms = round((time.monotonic() - start_ts) * 1000)
            logger.warning(
                "provider_test_error",
                provider=provider or "",
                api_base=api_base,
                error_type=type(e).__name__,
                error_message=str(e)[:500],
                duration_ms=duration_ms,
            )
            self._send_json({"ok": False, "error": str(e),
                             "tested_model": test_model,
                             "model_source": model_source})

    def _serve_provider_discover(self):
        """Proxy a /models call via the provider's plugin, or generic HTTP fallback."""
        import urllib.request, urllib.error, ssl

        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        api_base = body.get("api_base", "").rstrip("/")
        provider = body.get("provider", "")
        # api_base is optional for PLUGIN-backed providers with no HTTP surface
        # (Gemini subscription: `agy models` IS the catalog, read under that
        # provider's own credential identity). Plugin first, api_base check after.
        # Same reasoning as Test: a stdio-wired provider has no HTTP catalogue,
        # so a leftover URL in the form must not send us to one.
        if not api_base or self._wire_is_stdio(provider):
            plugin_disc = None
            if provider:
                registry = _ep.resolve_service("pricing", fallback=_ep.get_registry)
                plugin_disc = registry.for_provider(provider) if registry else None
            if plugin_disc is not None and hasattr(plugin_disc, "discover_models_local"):
                models = plugin_disc.discover_models_local()
                if models is not None:
                    self._send_json({"ok": True, "models": models,
                                     "has_metadata": any(len(m) > 1 for m in models),
                                     "count": len(models), "via": "plugin"})
                    return
                # The provider IS plugin-backed but gave no catalogue: for a
                # subscription that means it is not signed in (the binary lists
                # models only for a live token). Saying "missing api_base" here
                # would send the operator to add a URL that cannot exist.
                probe = (plugin_disc.probe_connection()
                         if hasattr(plugin_disc, "probe_connection") else {})
                if probe.get("ok") and hasattr(plugin_disc, "get_supported_models"):
                    # A signed-in stdio vendor with no catalogue command still
                    # documents its model family (codex: gpt-5.1-codex ...).
                    # Return that list instead of claiming there is nothing to
                    # read — the operator picks models from it in the form.
                    supported = plugin_disc.get_supported_models() or []
                    # The Discover UI reads every entry as {"id": ...} and calls
                    # m.id.toLowerCase() on it; returning bare strings rendered
                    # the "Filter 3 of 3" box with an empty list (undefined.replace).
                    models = []
                    for m in supported:
                        if isinstance(m, dict):
                            if m.get("id"):
                                models.append(m)
                        elif m:
                            models.append({"id": str(m)})
                    if models:
                        self._send_json({"ok": True, "models": models,
                                         "has_metadata": False,
                                         "count": len(models), "via": "plugin"})
                        return
                self._send_json({
                    "ok": False,
                    "error": probe.get("error") or
                             "this provider has no catalogue to read — sign in first",
                    "via": "plugin",
                }, 502)
                return
            self._send_json({"error": "missing 'api_base'"}, 400)
            return

        ssrf_reason = _ep._validate_api_base_destination(api_base)
        if ssrf_reason:
            logger.warning("provider_discover_blocked_ssrf", api_base=api_base, reason=ssrf_reason)
            self._send_json({"error": f"api_base not allowed: {ssrf_reason}"}, 400)
            return

        # Try plugin first for provider-specific parser
        registry = _ep.resolve_service("pricing", fallback=_ep.get_registry)
        if provider:
            plugin = registry.for_provider(provider)
            if plugin and hasattr(plugin, 'discover_models'):
                models = plugin.discover_models(api_base)
                if models is not None:
                    has_meta = any(len(m) > 1 for m in models)
                    self._send_json({"ok": True, "models": models, "has_metadata": has_meta, "count": len(models)})
                    return

        # Generic HTTP fallback
        api_key = body.get("api_key", "")
        headers = _browser_headers(api_base)
        if provider and not api_key:
            store = _ep._credential_store_for(self)
            if store is not None:
                api_key = store.get(provider) or ""
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        # UI-managed cookie from the credential store
        store = _ep._credential_store_for(self)
        cookie = ""
        if store is not None:
            cookie = store.get_cookie("opencode") or ""
        if cookie:
            headers["Cookie"] = cookie
            headers["Origin"] = "https://opencode.ai"
            headers["Referer"] = "https://opencode.ai/"
        ws = ""
        if store is not None:
            ws = store.get_workspace_id("opencode") or ""
        if ws:
            headers["X-Workspace-Id"] = ws

        urls_to_try = [f"{api_base}/models"]
        if "/v1" not in api_base.lower():
            urls_to_try.append(f"{api_base}/v1/models")
        result, last_error = None, None
        for url in urls_to_try:
            try:
                req = urllib.request.Request(url, headers=headers)
                ctx = ssl.create_default_context()
                with urllib.request.urlopen(req, timeout=10, context=ctx) as resp:
                    result = json.loads(resp.read().decode())
                    break
            except urllib.error.HTTPError as e:
                last_error = f"HTTP {e.code}"
            except Exception as e:
                last_error = str(e)
        if result is None:
            self._send_json({"ok": False, "error": last_error or "no models endpoint found"})
            return

        if isinstance(result, list):
            models_raw = result
        else:
            models_raw = result.get("data") or result.get("models")
            if models_raw is None:
                models_raw = []
            elif not isinstance(models_raw, list):
                models_raw = []

        models = []
        for m in models_raw:
            if not isinstance(m, dict):
                models.append({"id": str(m)})
                continue
            entry = {"id": m.get("id") or m.get("name") or str(m)}
            for field in ("created", "owned_by", "object"):
                if m.get(field) is not None:
                    entry[field] = m[field]
            for field in ("context_length", "max_model_len"):
                if m.get(field):
                    entry[field] = m[field]
            meta = m.get("meta", {})
            if isinstance(meta, dict):
                if meta.get("n_ctx"):
                    entry["context_length"] = meta["n_ctx"]
                if meta.get("n_ctx_train"):
                    entry["context_train"] = meta["n_ctx_train"]
                if meta.get("n_params"):
                    entry["parameters"] = _fmt_params(meta["n_params"])
                if meta.get("ftype"):
                    entry["quantization"] = meta["ftype"]
                if meta.get("size"):
                    entry["size_bytes"] = meta["size"]
            details = m.get("details", {})
            if isinstance(details, dict):
                if details.get("parameter_size"):
                    entry["parameters"] = details["parameter_size"]
                if details.get("quantization_level"):
                    entry["quantization"] = details["quantization_level"]
            if "pricing" in m and isinstance(m["pricing"], dict):
                entry["pricing"] = m["pricing"]
            models.append(entry)
        has_meta = any(len(m) > 1 for m in models)

        payload = {"ok": True, "models": models, "has_metadata": has_meta, "count": len(models)}
        # Enrich Command Code discover with the current plan from the billing API
        # (best-effort — Command Code does not expose per-plan model availability).
        if provider == "commandcode":
            try:
                plugin = _ep.resolve_service("pricing", fallback=_ep.get_registry).for_provider("commandcode")
                if plugin is not None:
                    sub = plugin.fetch_subscription() or {}
                    if sub.get("plan_id"):
                        payload["plan_id"] = sub["plan_id"]
                        payload["plan_status"] = sub.get("plan_status") or ""
                    if sub.get("_error"):
                        payload["plan_error"] = (
                            sub.get("detail") or sub.get("_error")
                        )
            except Exception:
                pass
        self._send_json(payload)

    def _serve_chain_reorder(self, profile: str):
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        cfg = self.config
        if profile not in cfg.profiles:
            self._send_json({"error": f"profile '{profile}' not found"}, 404)
            return
        new_chain = body.get("chain")
        if not isinstance(new_chain, list):
            self._send_json({"error": "missing 'chain' list"}, 400)
            return
        # A profile cannot end up with no models. The config loader requires every
        # profile to keep a non-empty chain, and a stored section that fails
        # validation makes the loader fall back to the seed — which would silently
        # replace every real profile with the defaults. Refusing the write here keeps
        # that state unreachable, instead of discovering it at the next restart.
        if not new_chain:
            self._send_json({
                "error": "a profile needs at least one model in its chain; "
                         "add a step instead of removing the last one"
            }, 400)
            return
        # Preserve base_url from existing chain entries
        old_chain = cfg.raw["profiles"][profile].get("chain", [])
        old_by_prov = {}
        for s in old_chain:
            old_by_prov[(s.get("provider"), s.get("model"))] = s.get("base_url", "")
        merged = []
        for s in new_chain:
            entry = {"provider": s.get("provider"), "model": s.get("model")}
            if s.get("base_url"):
                entry["base_url"] = s["base_url"]
            else:
                key = (entry["provider"], entry["model"])
                if key in old_by_prov and old_by_prov[key]:
                    entry["base_url"] = old_by_prov[key]
            # CUR-328: preserve the enabled flag. A missing key means enabled
            # (old configs never carried one); only an explicit false persists.
            if s.get("enabled") is False:
                entry["enabled"] = False
            merged.append(entry)
        cfg.raw["profiles"][profile]["chain"] = merged
        cfg.save()
        self._audit("chain.reorder", profile=profile, steps=len(merged))
        self._send_json({"ok": True, "profile": profile, "chain": merged})
