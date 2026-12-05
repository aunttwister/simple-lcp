"""Entity-owned HTTP endpoint mixin(s): Profiles and API keys."""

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


class ProfileEndpoints:
    """Profile CRUD."""

    config: Any
    headers: Any
    _send_json: Any
    _read_body: Any

    def _serve_profiles_list(self):
        """Return all profiles with their gateway URLs.

        Since M2d the list also carries what the profile *is*: the agent profile it
        declares (`agent_profile`), the routing mode, and its intents. The declared
        mapping is authoritative — a lane with no mapping is a lane of its own kind
        (an LCP-only profile), not a lane with something missing. A lane that has
        none yet gets a `suggested_agent_profile` derived from the Hermes side, which
        the UI offers as a one-click confirm rather than applying silently.
        """
        profiles = {}
        host = self.headers.get("Host", "localhost:8735")
        scheme = "https" if (
            self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip() == "https"
            or self.headers.get("X-Forwarded-Scheme") == "https"
        ) else "http"
        base = f"{scheme}://{host}"
        from ...api import profile_data
        from ...api.config import validate_profile_fields
        lanes = list(self.config.profiles.keys())
        agents = profile_data.agent_profiles(lanes)
        suggestions = profile_data.mapping_suggestions(lanes, agents)
        for pname, pcfg in self.config.profiles.items():
            fields = validate_profile_fields(pname, pcfg)
            declared = fields["agent_profile"]
            profiles[pname] = {
                "chain": pcfg.get("chain", []),
                "url": f"{base}/{pname}/chat/completions",
                "forbidden": pcfg.get("forbidden_tools", []),
                "auth_required": pcfg.get("auth_required", True),
                # M2c: the card's description and its picture slot. The list is
                # what the Edit modal reads, so the field has to be here for the
                # modal to round-trip it.
                "description": fields["description"],
                "avatar": bool(profile_data.avatar_for(pname)),
                # M2d: what this profile is, declared.
                "agent_profile": declared,
                "routing": fields["routing"],
                "intents": fields["intents"],
                # M3: L2's margin gate. 0.0 means off, which is what an absent
                # field means — the modal shows the value it would store.
                "intent_margin_gate": fields["intent_margin_gate"],
                # Who else sends traffic here (read from the Hermes side). The
                # declared agent is whose artefacts the profile presents; these are
                # the other callers, which is information, not a defect.
                "routed_by": profile_data.agents_for_lane(pname, agents),
                "suggested_agent_profile": "" if declared else suggestions.get(pname, ""),
            }
        self._send_json({"profiles": profiles})

    def _serve_profile_mapping_seed(self):
        """POST /api/profiles/mapping/seed {"apply": bool}

        Derive the lane -> agent-profile mapping from the Hermes side and, when
        ``apply`` is true, store it. Proposals are what each agent profile's own
        config says (its gateway base URL ends in the lane), which is the only place
        the link is written down today — so this runs once to seed the declared
        field, and is then idempotent: an existing declaration is never overwritten,
        because a hand-set mapping beats a derived one.
        """
        try:
            body = self._read_body()
        except Exception:
            body = {}
        apply_changes = bool(body.get("apply"))
        from ...api import profile_data
        cfg = self.config
        lanes = list(cfg.profiles.keys())
        agents = profile_data.agent_profiles(lanes)
        suggestions = profile_data.mapping_suggestions(lanes, agents)
        applied, kept, derived_blank = {}, {}, []
        for lane in lanes:
            current = (cfg.raw["profiles"].get(lane) or {}).get("agent_profile", "") or ""
            proposal = suggestions.get(lane, "")
            if current:
                kept[lane] = current
                continue
            if not proposal:
                derived_blank.append(lane)
                continue
            applied[lane] = proposal
            if apply_changes:
                cfg.raw["profiles"].setdefault(lane, {})["agent_profile"] = proposal
        if apply_changes and applied:
            cfg.save()
            self._audit("profile.mapping_seed", applied=sorted(applied))
        self._send_json({
            "ok": True,
            "applied": applied,
            "already_declared": kept,
            "no_agent_found": derived_blank,
            "applied_to_disk": bool(apply_changes and applied),
        })

    def _serve_profile_create(self):
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        name = body.get("name", "").strip().lower()
        if not name:
            self._send_json({"error": "missing 'name' field"}, 400)
            return
        cfg = self.config
        if name in cfg.profiles:
            self._send_json({"error": f"profile '{name}' already exists"}, 409)
            return
        # M2d: a profile is created *from* an uncovered Hermes profile — that is
        # what the create flow offers — so `agent_profile` is what the caller
        # picked, and it is validated like any other write (a name that could not
        # be loaded must not be storable).
        from ...api.config import validate_profile_fields, ConfigError
        # The chain starts as a copy of the default profile's. It cannot start empty:
        # the config loader requires every profile to have a non-empty chain, and a
        # stored section that fails validation makes the loader fall back to the
        # seed — which would silently replace every real profile with the defaults.
        default_name = (cfg.raw.get("server") or {}).get("default_profile") or ""
        donor = cfg.raw["profiles"].get(default_name) or {}
        seeded_chain = [dict(step) for step in (donor.get("chain") or [])]
        draft = {
            "chain": seeded_chain,
            "forbidden_tools": list(donor.get("forbidden_tools") or []),
            "agent_profile": body.get("agent_profile", "") or "",
            "routing": body.get("routing", "static") or "static",
            "intents": body.get("intents", []) or [],
            "description": body.get("description", "") or "",
        }
        if not draft["chain"]:
            self._send_json({
                "error": "cannot create a profile: no chain to seed it with "
                         f"(default profile '{default_name or 'unset'}' has none)"
            }, 409)
            return
        try:
            fields = validate_profile_fields(name, draft)
        except ConfigError as exc:
            self._send_json({"error": str(exc)}, 400)
            return
        cfg.raw["profiles"][name] = dict(fields)
        cfg.save()
        self._audit("profile.create", profile=name)
        self._send_json({"ok": True, "profile": name})

    def _serve_profile_update(self, name: str):
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        cfg = self.config
        if name not in cfg.profiles:
            self._send_json({"error": f"profile '{name}' not found"}, 404)
            return
        pcfg = cfg.raw["profiles"][name]
        if "forbidden_tools" in body:
            pcfg["forbidden_tools"] = body["forbidden_tools"]
        if "chain" in body:
            pcfg["chain"] = body["chain"]
        if "auth_required" in body:
            pcfg["auth_required"] = body["auth_required"]
        if "description" in body:
            # Stored as given but bounded: the card clamps to ten words, and the
            # field exists to be read at a glance. 120 chars is the modal's cap.
            desc = body["description"]
            if desc is None:
                desc = ""
            if not isinstance(desc, str):
                self._send_json({"error": "description must be a string"}, 400)
                return
            pcfg["description"] = desc.strip()[:120]
        # M2d/M3 fields: agent_profile / routing / intents / intent_margin_gate.
        # Validated through the same contract the config loader uses, so a stored value
        # is always a loadable one (a value the loader would reject makes the whole
        # profiles section fall back to the seed, which would be silent and severe).
        _FIELDS = ("agent_profile", "routing", "intents", "intent_margin_gate")
        if any(k in body for k in _FIELDS):
            from ...api.config import validate_profile_fields, ConfigError
            candidate = dict(pcfg)
            for key in _FIELDS:
                if key in body:
                    candidate[key] = body[key]
            try:
                fields = validate_profile_fields(name, candidate)
            except ConfigError as exc:
                self._send_json({"error": str(exc)}, 400)
                return
            for key in _FIELDS:
                pcfg[key] = fields[key]
        cfg.save()
        self._audit("profile.update", profile=name,
                    fields=sorted(k for k in body
                                  if k in ("chain", "forbidden_tools",
                                           "auth_required", "description")
                                  or k in _FIELDS))
        self._send_json({"ok": True, "profile": name})

    def _serve_profile_delete(self, name: str):
        cfg = self.config
        if name not in cfg.profiles:
            self._send_json({"error": f"profile '{name}' not found"}, 404)
            return
        del cfg.raw["profiles"][name]
        cfg.save()
        self._audit("profile.delete", profile=name)
        self._send_json({"ok": True, "deleted": name})

    def _serve_profile_budget(self, name: str):
        """GET /api/profiles/{name}/budget — return the profile-level budget."""
        try:
            with _ep.get_session(self.engine) as session:
                budget = session.query(Budget).filter(
                    Budget.profile == name,
                    Budget.key_id.is_(None),
                ).first()
                if budget:
                    # Ledger-derived (alembic 044), same helper as the budgets pages, so
                    # the profile page and the budgets page cannot show different numbers.
                    derived = budget_scope.snapshot(budget, session)
                    self._send_json({
                        "budget": {
                            "id": budget.id,
                            "name": budget.name,
                            "amount": budget.amount,
                            "current_spend": derived["current_spend"],
                            "period": derived["period"],
                            "threshold_pct": budget.threshold_pct,
                            "action": budget.action,
                            "status": budget.status,
                            "spend_pct": derived["spend_pct"],
                            "exceeded": derived["exceeded"],
                            "window_end": derived["window_end"],
                        }
                    })
                else:
                    self._send_json({"budget": None})
        except Exception as e:
            logger.error("profile_budget_get_failed", error=str(e))
            self._send_json({"error": str(e)}, 500)

    def _serve_profile_budget_update(self, name: str):
        """PUT /api/profiles/{name}/budget — create or update profile budget."""
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        try:
            with _ep.get_session(self.engine) as session:
                budget = session.query(Budget).filter(
                    Budget.profile == name,
                    Budget.key_id.is_(None),
                ).first()
                if budget:
                    # Update existing
                    if "amount" in body:
                        budget.amount = float(body["amount"])
                    if "period" in body:
                        budget.period = body["period"]
                    if "threshold_pct" in body:
                        budget.threshold_pct = body["threshold_pct"]
                    if "action" in body:
                        budget.action = body["action"]
                    if "status" in body:
                        budget.status = body["status"]
                    if "name" in body:
                        budget.name = body["name"]
                    session.commit()
                    self._audit("profile.budget_update", profile=name,
                                budget_id=budget.id, updated=True)
                    self._send_json({"ok": True, "updated": budget.id})
                else:
                    # Create new
                    budget = Budget(
                        name=body.get("name", f"{name.upper()} Budget"),
                        key_id=None,
                        profile=name,
                        amount=float(body.get("amount", 0)),
                        period=body.get("period", "monthly"),
                        threshold_pct=body.get("threshold_pct", "80"),
                        action=body.get("action", "log"),
                    )
                    session.add(budget)
                    session.commit()
                    self._audit("profile.budget_create", profile=name,
                                budget_id=budget.id)
                    self._send_json({"ok": True, "created": budget.id})
        except Exception as e:
            logger.error("profile_budget_update_failed", error=str(e))
            self._send_json({"error": str(e)}, 500)


class KeyEndpoints:
    """API key CRUD."""

    _send_json: Any
    _read_body: Any

    def _serve_keys_list(self):
        km = _ep.resolve_service("key_manager", fallback=_ep.get_key_manager)
        keys = km.list_keys() if km else []
        self._send_json({"keys": keys})

    def _serve_key_detail(self, key_id: str):
        km = _ep.resolve_service("key_manager", fallback=_ep.get_key_manager)
        if not km:
            self._send_json({"error": "key manager not initialized"}, 500)
            return
        try:
            kid = int(key_id)
        except ValueError:
            self._send_json({"error": "invalid key id"}, 400)
            return
        key = km.get_key(kid)
        if key:
            self._send_json({"key": key})
        else:
            self._send_json({"error": "key not found"}, 404)

    def _serve_key_create(self):
        try:
            body = self._read_body()
        except Exception:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        km = _ep.resolve_service("key_manager", fallback=_ep.get_key_manager)
        if not km:
            self._send_json({"error": "key manager not initialized"}, 500)
            return
        result = km.create_key(
            name=body.get("name", ""),
            allowed_profiles=body.get("allowed_profiles", ""),
            spend_limit=float(body.get("spend_limit", 0) or 0),
            expires_at=body.get("expires_at", ""),
            metadata_tags=body.get("metadata_tags", ""),
        )
        self._audit("key.create", key_id=result.get("id"),
                    name=body.get("name", ""))
        self._send_json(result)

    def _serve_key_rotate(self, key_id: str):
        km = _ep.resolve_service("key_manager", fallback=_ep.get_key_manager)
        if not km:
            self._send_json({"error": "key manager not initialized"}, 500)
            return
        try:
            kid = int(key_id)
        except ValueError:
            self._send_json({"error": "invalid key id"}, 400)
            return
        result = km.rotate_key(kid)
        if result:
            self._audit("key.rotate", key_id=kid)
            self._send_json(result)
        else:
            self._send_json({"error": "key not found"}, 404)

    def _serve_key_delete(self, key_id: str):
        km = _ep.resolve_service("key_manager", fallback=_ep.get_key_manager)
        if not km:
            self._send_json({"error": "key manager not initialized"}, 500)
            return
        try:
            kid = int(key_id)
        except ValueError:
            self._send_json({"error": "invalid key id"}, 400)
            return
        ok = km.revoke_key(kid)
        if ok:
            self._audit("key.delete", key_id=kid)
            self._send_json({"ok": True, "deleted": kid})
        else:
            self._send_json({"error": "key not found"}, 404)
