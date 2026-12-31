"""Standalone page-rendering functions (HTML templates).

Each function returns a complete HTML page as a string.
Called from endpoint mixins in src.server.endpoints.
"""


def _tab(params, allowed, default) -> str:
    """Normalise ``?tab=`` (or the legacy ``?view=``) against a merged page's tabs.

    An unknown tab falls back to the page's default rather than 404-ing or
    rendering nothing: a stale bookmark should land somewhere sensible.
    """
    params = params or {}
    tab = str(params.get("tab") or params.get("view") or default).strip().lower()
    return tab if tab in allowed else default


def _crumbs(*parts) -> list:
    """Breadcrumb entries from (label, href) pairs.

    The last entry is the current location and carries no href, so the template
    styles the terminus without needing a second flag. Pages that are only one
    level deep pass a single pair and get a single crumb — a location is still
    worth naming even when there is no trail behind it.
    """
    out = []
    for i, (label, href) in enumerate(parts):
        out.append({"label": label, "href": None if i == len(parts) - 1 else href})
    return out


def _profile_budgets(engine) -> dict:
    """Per-profile budget rows, keyed by profile name. {} when there is no engine.

    Spend comes from the ledger through ``budget_scope.snapshot`` — the same call
    the budget API and the enforcement gate make. Reading the stored
    ``Budget.current_spend`` column showed a number that could disagree with the
    Spend > Budgets page (it is a cache, not the source of truth).
    """
    budgets = {}
    if engine is None:
        return budgets
    try:
        from ..api import budget_scope
        from ..api.models import Budget, get_session as _gs
        pct_reader = budget_scope.cache_pct_reader(engine)
        with _gs(engine) as s:
            for b in s.query(Budget).filter(Budget.key_id.is_(None), Budget.profile.isnot(None)).all():
                derived = budget_scope.snapshot(b, s, pct_reader=pct_reader)
                measured = derived["current_spend"]
                budgets[b.profile] = {
                    "id": b.id, "name": b.name, "amount": b.amount,
                    "current_spend": measured if measured is not None else 0.0,
                    "measured": measured is not None,
                    "period": derived["period"],
                    "threshold_pct": b.threshold_pct, "action": b.action, "status": b.status,
                    "spend_pct": derived["spend_pct"],
                    "exceeded": derived["exceeded"],
                    "unit": derived["unit"],
                }
    except Exception:
        pass
    return budgets


def _profile_card(config, name, pcfg, budgets, agent="", kind="profile",
                  mapping_source="none", routed_by=None, lane="",
                  routing_on=None) -> dict:
    """One card for the profiles grid (M2d).

    One kind of card, one builder, since M2d the grid is grouped by *what a profile
    is* rather than by which side of the lane/agent link a name comes from:

    * a **profile** declares the agent profile behind it (`agent_profile`) — the
      gateway lanes that have an agent, whose name the card carries
      leads to;
    * an **lcp_only** profile is a gateway profile with no agent behind it. That is
      a kind of profile, not an incomplete one: it routes, it holds API keys, it has
      a chain. Nothing about it is missing.

    The description is clamped to ten words *here* rather than in CSS: a clamp that
    only exists in a stylesheet still ships the whole paragraph in the page source.
    """
    from ..api import profile_data
    try:
        pcfg = pcfg or {}
        desc = str(pcfg.get("description") or "").strip()
        if not desc and agent:
            # No description written yet: the agent's own SOUL.md says what it is
            # for, which is exactly what the card is asking.
            desc = profile_data.agent_summary(agent)
        words = desc.split()
        short = " ".join(words[:10]) + ("\u2026" if len(words) > 10 else "")
        chain = pcfg.get("chain", []) or []
        steps = []
        for st in chain:
            if isinstance(st, dict):
                steps.append("%s/%s" % (st.get("provider", ""), st.get("model", "")))
            else:
                steps.append("%s/%s" % (getattr(st, "provider", ""), getattr(st, "model", "")))
        auth_required = pcfg.get("auth_required", True)
        pb = budgets.get(name)
        budget_label = ""
        if pb:
            if pb.get("measured", True):
                budget_label = "$%.2f/$%.0f (%s%%)" % (pb["current_spend"], pb["amount"], pb["spend_pct"])
            else:
                budget_label = "\u2014/$%.0f" % pb["amount"]
        routing = str(pcfg.get("routing") or "")
        intents = list(pcfg.get("intents") or [])
        smart_mode = ""
        try:
            from ..api.smart_routing import get_profile_smart_config
            _sc = get_profile_smart_config(config, name)
            if _sc.get("explicit"):
                smart_mode = _sc.get("mode", "")
        except Exception:
            smart_mode = ""
        if smart_mode == "auto_tier":
            routing_effective = "auto tier"
        elif smart_mode == "static":
            routing_effective = "static"
        elif len(chain) <= 1:
            routing_effective = "static"
        elif routing_on is not None:
            routing_effective = "auto tier" if routing_on else "static"
        elif routing:
            routing_effective = routing
        else:
            routing_effective = "static"
        if kind == "lcp_only":
            kind_label = "profile without an agent"
        else:
            kind_label = "profile"
            if mapping_source == "suggested":
                kind_label += " \u00b7 mapping suggested"
        others = [n for n in (routed_by or []) if n != agent and n != name]
        # The photo belongs to a name; a profile whose artefacts live under an agent
        # profile reads (and writes) that profile's picture rather than showing a
        # broken image at its own URL.
        avatar_name = name
        avatar = profile_data.avatar_for(name)
        if not avatar and agent and agent != name and profile_data.avatar_for(agent):
            avatar_name = agent
        return {
            "name": name,
            "initials": (name[:2] or "?").upper(),
            "href": "/profiles/" + name,
            "kind": kind,
            "kind_label": kind_label,
            # `lane` is the gateway path a request arrives on. An LCP profile IS one
            # (its name is the path segment); an agent profile that owns none has the
            # lane it borrows; an LCP-only profile is a profile in its own right.
            "lane": (lane if kind == "agent" else (name if kind == "profile" else "")),
            "agent": agent,
            "mapping_source": mapping_source,
            "routed_by": others,
            "description": desc,
            "short_description": short,
            "words": len(words),
            "avatar": avatar_name != name or bool(avatar),
            "avatar_name": avatar_name,
            "auth_label": "key required" if auth_required else "public",
            "budget_label": budget_label,
            "chain_label": " \u2192 ".join(steps),
            "chain_steps": len(steps),
            "routing": routing,
            "routing_effective": routing_effective,
            "routing_label": routing_effective,
            "intents": intents,
            "intents_label": ", ".join(intents) if intents else "",
        }
    except profile_data.BadProfileName:
        return None


def _profile_groups(config, budgets, routing_on=None, agents=None) -> dict:
    """The profiles grid, grouped by what a profile is (M2d).

    Three groups, and only the first two are LCP profiles:

    ``declared``    — gateway profiles, each with the agent behind it. The mapping
                      is the declared ``agent_profile`` when there is one; when there
                      is not, the proposal derived from the Hermes side is shown and
                      flagged, so a suggestion is never mistaken for a decision.
    ``lcp_only``    — gateway profiles with no agent at all (they were created in
                      LCP and route for other things). First-class, not incomplete.
    ``uncovered``   — Hermes profiles no profile claims: the candidates the create
                      flow offers. `routes_through` says where that profile's traffic
                      goes today, which is the interesting part — a profile routing
                      through someone else's profile is the one worth its own.

    `effective` (declared, falling back to the proposal) is what decides coverage:
    if a profile's card already presents an agent, that agent is not also "uncovered".
    """
    from ..api import profile_data
    from ..api.config import validate_profile_fields
    profiles = config.profiles if (config is not None and hasattr(config, "profiles")) else {}
    lanes = list(profiles.keys())
    if agents is None:
        agents = profile_data.agent_profiles(lanes)
    proposals = profile_data.mapping_suggestions(lanes, agents)

    declared, lcp_only, effective = [], [], {}
    for lane in lanes:
        pcfg = profiles.get(lane) or {}
        try:
            fields = validate_profile_fields(lane, pcfg)
        except Exception:  # never blank the grid on one bad profile
            fields = {"agent_profile": "", "routing": "", "intents": [],
                      "description": str(pcfg.get("description") or "")}
        agent = fields["agent_profile"]
        source = "declared"
        if not agent:
            agent = proposals.get(lane, "")
            source = "suggested" if agent else "none"
        effective[lane] = agent
        card = _profile_card(config, lane, pcfg, budgets, agent=agent,
                             kind="profile" if agent else "lcp_only",
                             mapping_source=source,
                             routed_by=profile_data.agents_for_lane(lane, agents),
                             routing_on=(routing_on or {}).get(lane))
        if card:
            (declared if agent else lcp_only).append(card)
    uncovered = profile_data.uncovered_agents(lanes, mapping=effective, agents=agents)
    return {"declared": declared, "lcp_only": lcp_only, "uncovered": uncovered}


def _logs_view(params) -> dict:
    """The logs tab's view dict: which realm.

    Every realm is a mount of the shared table module (static/js/logtable.js),
    which fetches its own rows.
    """
    params = params or {}
    # Default is 'requests': the conversations realm is retired (it became the
    # /conversations page), and the board-decisions realm was cut with the work
    # surface — leaving the default pointed at a realm that no longer renders
    # would have opened the Logs tab on an error.
    tab = str(params.get("view") or "requests")
    view = {"tab": tab}
    if tab == "conversations":
        # Retired: the Conversations page now owns both the live set and the
        # history, so this realm has no data of its own to mount.
        view["tab_error"] = ("Conversations moved to the Conversations page.")
    elif tab not in ("requests", "providers"):
        view["tab_error"] = "unknown view %r" % tab
    return view


def render_home_page(config, engine=None, headers=None, profile_filter=None,
                     period="14") -> str:
    """Render the Overview homepage (CUR-330).

    The page the LCP brand link opens: the old Activity > Overview tab, promoted
    to ``/``. Every card, the trend and the detail panel are computed over the
    ``?period=`` window (7|14|30|90|all, default 14) by ``dashboard_context``.
    ``?profile=`` still scopes the whole page — the old dropdown is gone, but the
    URL keeps working.
    """
    from .dashboard import dashboard_context
    from .render import render_page
    ctx = dashboard_context(config, engine, headers or {},
                            profile_filter=profile_filter, period=period)
    # No breadcrumbs: the brand in the sidebar already says where this is, and
    # a lone "Overview" crumb above the dashboard duplicated it (operator,
    # 2026-11-07).
    return render_page("pages/home.html", config, engine, **ctx)


def render_activity_page(config, engine=None, params=None, headers=None) -> str:
    """Legacy Activity renderer — delegates to unified Traffic page."""
    p = dict(params or {})
    tab = p.get("tab") or "requests"
    if tab == "logs":
        view = _logs_view(p)
        tab = "decisions" if view == "providers" else "requests"
    elif tab not in ("conversations", "requests", "decisions", "evidence"):
        tab = "requests"
    p["tab"] = tab
    return render_traffic_page(config, engine, p, headers=headers)


def render_profiles_page(config, engine=None, params=None) -> str:
    """Render the Profiles page — one card per profile (M2c, level 2).

    This page is the directory. In M2b it also carried API Keys, Cron and Config
    as tabs; in M2c every artefact that belongs to a *profile* moved under the
    profile itself (``/profiles/<name>``), because that is where a reader looks
    for it and because keys are per-profile by design (R9).

    Config left on 2026-10-25. It edited the task-tree root, the cron store and the
    op spool — Hermes agent infrastructure, not routing — so it went with the
    skills/memory/cron tabs. The page now has no tabs at all: a strip with one
    entry is not a strip. ``?tab=config`` and every other retired value fall back
    to the directory.
    """
    from .render import render_page
    params = dict(params or {})
    tab = _tab(params, ("profiles",), "profiles")
    budgets = _profile_budgets(engine)
    # One router call for the whole grid: the badge on each card says what the profile
    # does, so it has to come from the router rather than the profile's declared field.
    # Recent RoutingDecision rows are not read here — skip that query.
    _status = _routing_status_safe(config, include_recent=False)
    names_for_status = list(config.profiles.keys()) if (
        config is not None and hasattr(config, "profiles")) else []
    from collections import Counter
    from ..api import profile_data
    agents = profile_data.agent_profiles(names_for_status)
    groups = _profile_groups(config, budgets, agents=agents,
                             routing_on={n: _effective_routing_on(_status, n)
                                         for n in names_for_status})
    agent_choices = sorted(agents)
    cards = groups['declared'] + groups['lcp_only']
    # Group by what a profile is, never by an arbitrary name prefix: the
    # directory shows two kinds (with an agent behind them, or gateway-only),
    # and unclaimed agents stay in their own section below.
    families = {}
    for card in cards:
        label = 'Gateway profiles' if card.get('agent') else 'Gateway-only profiles'
        families.setdefault(label, []).append(card)
    crumbs = _crumbs(("Profiles", None))
    ctx = {"active_page": "profiles", "tab": tab, "params": params,
           "profile_budgets": budgets,
           "profile_cards": cards, "families": families,
           "profile_groups": groups,
           "agent_choices": agent_choices,
           "crumbs": crumbs}
    return render_page("pages/profiles.html", config, engine, **ctx)


def render_keys_page(config, engine, params=None) -> str:
    """Legacy /keys — now the API Keys tab of Profiles (M2)."""
    return render_profiles_page(config, engine, {"tab": "keys"})


def render_usage_page(config, engine=None, params=None) -> str:
    """Legacy Usage renderer — delegates to Spend & Alerts (?tab=usage)."""
    p = dict(params or {})
    p["tab"] = "usage"
    return render_spend_page(config, engine, p)


def render_logs_page(config, engine=None, params=None) -> str:
    """Legacy /logs renderer — delegates to Traffic (?tab=requests|decisions)."""
    p = dict(params or {})
    view = _logs_view(p)
    p["tab"] = "decisions" if view == "providers" else "requests"
    return render_traffic_page(config, engine, p)


def render_alerts_page(config, engine=None) -> str:
    """Legacy Alerts renderer — delegates to Spend & Alerts (?tab=alerts)."""
    return render_spend_page(config, engine, {"tab": "alerts"})


#: The four Providers panels, in the order the page's tab strip lists them. Each is
#: one question an operator asks about an endpoint, and each ships its own script
#: (see ``sections/sec_providers_script.html``) — so the tuple is the page's whole
#: contract: tab id, label, and the sentence the page uses to say what it answers.
PROVIDER_PANES = (
    ("config", "Registry", "registered upstream endpoints, credentials, and declared models"),
    ("health", "Health & Failovers", "live circuit-breaker health matrix and failover log"),
    ("capabilities", "Model Capabilities", "vision, thinking, and context flags per model"),
)
_PROVIDER_PANE_LABEL = {pane: label for pane, label, _ in PROVIDER_PANES}
_PROVIDER_PANE_NOTE = {pane: note for pane, _, note in PROVIDER_PANES}


def _provider_used_by(config) -> dict:
    """Map provider name -> profiles whose chain references it.

    Computed once per render instead of a nested Jinja loop over every
    provider × profile × chain step (480 iterations on a 8×20 estate).
    """
    used: dict[str, list[str]] = {}
    for pname, pcfg in (getattr(config, "profiles", None) or {}).items():
        for step in ((pcfg or {}).get("chain") or []):
            if isinstance(step, dict) and step.get("provider"):
                used.setdefault(step["provider"], set()).add(pname)
    return {k: sorted(v) for k, v in used.items()}


def render_providers_page(config, engine=None, params=None) -> str:
    """Render the Providers page (?tab=config|health|capabilities)."""
    from .render import render_page
    p = dict(params or {})
    pane = _tab(p, tuple(name for name, _, _ in PROVIDER_PANES), "config")
    p["tab"] = pane
    return render_page("pages/providers.html", config, engine,
                       active_page="providers",
                       tab="providers",          # the section partial's own guard
                       pane=pane,
                       provider_used_by=_provider_used_by(config) if pane == "config" else {},
                       pane_label=_PROVIDER_PANE_LABEL[pane],
                       pane_note=_PROVIDER_PANE_NOTE[pane],
                       crumbs=_crumbs(("Providers", "/providers"),
                                      (_PROVIDER_PANE_LABEL[pane], None)),
                       params=p)


def render_models_page(config, engine=None, params=None) -> str:
    """Legacy /models renderer — delegates to Providers (?tab=capabilities)."""
    return render_providers_page(config, engine, {"tab": "capabilities"})


def render_routing_definitions_page(config, engine=None, params=None) -> str:
    """Legacy /routing-definitions renderer — delegates to Profiles."""
    return render_profiles_page(config, engine, params)


def _profile_config_payload(config, name, pcfg) -> dict:
    """The profile's declared configuration, as the page init payload carries it.

    Normalised through the same contract the config loader and the write API use, so
    the payload cannot describe a profile differently from the way it is stored.
    """
    from ..api.config import validate_profile_fields
    try:
        fields = validate_profile_fields(name, pcfg or {})
    except Exception:
        fields = {"agent_profile": "", "routing": "static", "intents": [],
                  "description": ""}
    chain = (pcfg or {}).get("chain", []) or []
    steps = []
    for st in chain:
        if isinstance(st, dict):
            steps.append({"provider": st.get("provider", ""), "model": st.get("model", ""),
                          "base_url": st.get("base_url", ""),
                          # CUR-328: the in-rotation flag must survive the view
                          # round-trip, or the toggle reads disabled links as on.
                          "enabled": st.get("enabled", True)})
    return {
        "name": name,
        "agent_profile": fields["agent_profile"],
        "routing": fields["routing"],
        "intents": fields["intents"],
        "description": fields["description"],
        "auth_required": bool((pcfg or {}).get("auth_required", True)),
        "forbidden_tools": list((pcfg or {}).get("forbidden_tools", []) or []),
        "chain": steps,
        "chain_steps": len(steps),
    }


def _routing_status_safe(config, *, include_recent: bool = True) -> dict:
    """The router's status, or {} when it cannot be asked.

    A control plane that 500s because the router is unhappy is worse than one that
    says it does not know — every caller here already has a "not available" state.
    """
    try:
        from ..api.router import routing_status
        return routing_status(config, include_recent=include_recent) or {}
    except Exception:  # noqa: BLE001
        return {}


def _effective_routing_on(status, name):
    """Is the router on for this profile? None when the router did not say.

    `None` is not `False`: a badge reading "static" because the router could not be
    reached would be a claim about behaviour, where the truth is that we did not ask.
    """
    entry = ((status or {}).get("per_profile") or {}).get(name)
    if isinstance(entry, dict) and "enabled" in entry:
        return bool(entry.get("enabled"))
    return None


def _profile_margin_gate(config, name) -> float:
    """This profile's L2 margin gate, read the way the router reads it.

    The gate is a *profile-config* field, unlike everything else the Routing tab
    shows — the router reads it from the profile's config (`_intent_margin_gate`),
    not from its own settings store, so the tab reads it from the same place and the
    Edit modal writes to the same place. 0.0 is both the off switch and the
    absent-field default.

    It goes through `validate_profile_fields` rather than reading the raw dict
    directly: a page that displayed a value the loader would reject (and therefore
    silently fall back to the seed over) would be lying about what is in effect.
    Tolerant of a duck-typed config, like the router's own reader.
    """
    try:
        from ..api.config import validate_profile_fields
        pcfg = (getattr(config, "profiles", None) or {}).get(name) or {}
        return float(validate_profile_fields(name, pcfg).get("intent_margin_gate") or 0.0)
    except Exception:  # noqa: BLE001 — a bad gate must not break the tab
        return 0.0


def _profile_routing_view(config, name, status=None) -> dict:
    """The Routing tab's view: this profile's effective dynamic-routing settings.

    The router already computes them and already scopes them per profile
    (`routing_enabled:<profile>`, `routing_policy:<profile>`,
    `routing_min_score:<profile>`, `routing_rules:<profile>`), so this reads that
    rather than re-deriving anything. `has_override` is the honest part: it says
    whether what you are looking at is a decision made for this profile or the
    global default inherited by it.
    """
    out = {"available": False, "profile": name, "enabled": None, "policy": "",
           "min_score": None, "rules": [], "has_override": False,
           "tasks": [], "decisions": [], "reason": ""}
    # M3: set before the early returns below, so a profile with a gate but no router
    # entry still shows the gate it actually has rather than a default.
    out["intent_margin_gate"] = _profile_margin_gate(config, name)
    if status is None:
        try:
            status = _routing_status_safe(config)
        except Exception as e:  # noqa: BLE001 — the helper already guards; belt and braces
            status = {}
        if not status:
            out["reason"] = "the router did not return a status"
    if not status:
        return out
    per_profile = (status.get("per_profile") or {}).get(name)
    if per_profile is None:
        out["reason"] = "the router has no entry for this profile"
        return out

    # Every value is coerced to a JSON primitive here because the view is embedded in
    # a <script type="application/json"> block: one non-serialisable value (a router
    # that returned a Decimal, a settings object, anything) would break the page
    # rather than the value. The coercion is cheap; the failure it prevents is not.
    def _str(v):
        return "" if v is None else str(v)

    def _num(v):
        try:
            return round(float(v), 4)
        except (TypeError, ValueError):
            return None

    # `rules` is the list that is *in effect* for this profile — and which list that
    # is depends on the router's precedence: a per-profile list replaces the shared
    # one; otherwise the shared list applies. Both are shown, and `rules_scope` says
    # which it is, because writing back to the wrong scope would either shadow the
    # shared rules or overwrite rules belonging to other profiles.
    rules = []
    rules_other_scoped = 0
    for r in (per_profile.get("rules") or []):
        if not isinstance(r, dict):
            continue
        scope_of_rule = _str(r.get("profile"))
        if scope_of_rule and scope_of_rule not in ("*", name):
            rules_other_scoped += 1
        rules.append({k: (_str(v) if not isinstance(v, (int, float, bool)) else v)
                      for k, v in r.items()})

    route_by, route_by_effective, route_by_note = "static", "static", ""
    tiers: list = []
    try:
        from ..api.smart_routing import get_profile_smart_config
        sc = get_profile_smart_config(config, name)
        route_by = sc.get("mode", "static")
        route_by_effective = route_by
    except Exception:  # noqa: BLE001
        pass

    out.update({
        "available": True,
        "enabled": bool(per_profile.get("enabled")),
        "policy": _str(per_profile.get("policy")),
        "min_score": _num(per_profile.get("min_score")),
        "route_by": route_by,
        "route_by_effective": route_by_effective,
        "route_by_note": route_by_note,
        "tiers": tiers,
        "rules": rules,
        "rules_scope": "profile" if per_profile.get("has_override") else "shared",
        "rules_other_scoped": rules_other_scoped,
        "has_override": bool(per_profile.get("has_override")),
        "tasks": [str(t) for t in sorted(
            set((status.get("per_task") or {}).keys())
            | {str(r.get("task")) for r in rules if r.get("task") and r.get("task") != "None"})],
    })
    decisions = []
    for d in (status.get("recent_decisions") or []):
        if not isinstance(d, dict) or d.get("profile") != name:
            continue
        decisions.append({k: (_str(v) if not isinstance(v, (int, float, bool)) else v)
                          for k, v in d.items()})
    out["decisions"] = decisions[:12]
    out["providers"] = [str(p) for p in sorted(status.get("providers") or [])]
    return out


def _profile_pool_view(config, name, routing_on=None, engine=None) -> dict:
    """The Models tab's view: the chain, and everything it could be picked from.

    The pool *is* the chain — the router scores exactly these `(provider, model)`
    steps — so there is no second list to drift out of sync. What is new is that the
    chain is presented as a selection from the registry: every provider, every model
    it offers, and whether that provider's key is present (a model you cannot call is
    worth seeing, marked, rather than hidden).
    """
    profiles = config.profiles if (config is not None and hasattr(config, "profiles")) else {}
    pcfg = profiles.get(name) or {}
    catalogue = []
    providers = config.providers if (config is not None and hasattr(config, "providers")) else {}
    import os
    stored_keys = {}
    if engine is not None and providers:
        try:
            from ..api.credential_store import get_credential_store
            store = get_credential_store(engine)
            if store is not None:
                names = sorted(providers)
                stored_keys = (store.has_many(names) if hasattr(store, "has_many")
                               else {p: store.has(p) for p in names})
        except Exception:
            stored_keys = {}
    for pname in sorted(providers or {}):
        pdata = providers[pname] or {}
        env_var = pdata.get("api_key_env") or ""
        models = []
        for m in (pdata.get("models") or []):
            models.append(str(m))
        has_key = (bool(os.environ.get(env_var)) if env_var else True) or bool(stored_keys.get(pname))
        catalogue.append({
            "provider": pname,
            "api_base": pdata.get("api_base", ""),
            "models": models,
            "has_key": has_key,
            "key_env": env_var,
        })
    chain = []
    for st in (pcfg.get("chain") or []):
        if isinstance(st, dict):
            chain.append({"provider": st.get("provider", ""), "model": st.get("model", ""),
                          # CUR-328: keep the in-rotation flag in the view, or
                          # the toggle renders disabled links as enabled.
                          "enabled": st.get("enabled", True)})
    return {"chain": chain, "catalogue": catalogue,
            "providers": [c["provider"] for c in catalogue],
            # The effective dynamic-routing switch, from the router — not the profile's
            # declared field. A page that showed the declaration here contradicted the
            # Routing tab next to it, which reads the router.
            "routing_on": routing_on,
            "model_count": sum(len(c["models"]) for c in catalogue)}


def render_profile_detail_page(config, engine=None, name=None, params=None) -> str:
    """Render one profile — level 3 of the profile surface (M2c).

    Three tabs, each a *routing* artefact the profile owns: how it routes (the
    toggle, policy, min-score and the rules that act on its chain), the models it
    may choose from, and the API keys that call it.

    Skills, memory and cron are deliberately absent. They describe a Hermes agent,
    not a route: an agent's skills tree, its MEMORY.md and its cron jobs are
    managed in the Hermes dashboard, which owns them. A read-only copy here made
    this page look like an agent console and was the only part of the UI that read
    another process's filesystem.

    The name arrives from the URL, so it is validated before use: an unknown name
    renders a "no such profile" page rather than a traceback, and a name carrying a
    path separator never reaches the filesystem at all.
    """
    from .render import render_page
    from ..api import profile_data

    params = dict(params or {})
    raw_tab = str(params.get("tab") or params.get("view") or "chain").strip().lower()
    if raw_tab in ("routing", "models"):
        raw_tab = "chain"
    tab = raw_tab if raw_tab in ("chain", "policy", "keys") else "chain"
    wanted = (name or "").strip()
    profiles = config.profiles if (config is not None and hasattr(config, "profiles")) else {}
    try:
        wanted = profile_data.validate_name(wanted)
    except profile_data.BadProfileName:
        wanted = ""

    # Two names can land here, and they mean different things: a gateway lane
    # ("l2"), whose artefacts live under whichever agent profile routes through it,
    # or an agent profile ("homelab-expert-l2"), which owns the artefacts itself.
    agents = profile_data.agent_profiles(list(profiles.keys())) if wanted else {}
    if wanted in profiles:
        lane, agent, kind = wanted, profile_data.primary_agent_for_lane(wanted, agents), "profile"
    elif wanted in agents:
        lane, agent, kind = agents[wanted].get("lane", ""), wanted, "agent"
    else:
        lane = agent = kind = ""

    # Ask the router once, here, and hand the answer to every surface on this page
    # that shows it: the Routing tab, the Models tab's sentence and the hero badge.
    # Each of them asking separately is how the page came to contradict itself.
    routing_status_data = _routing_status_safe(config)
    routing_on = _effective_routing_on(routing_status_data, wanted)

    budgets = _profile_budgets(engine)
    if not kind:
        card = None
    elif kind == "profile":
        # An LCP profile: what the grid shows for it, including whether the mapping
        # to an agent is declared or only derived from the Hermes side.
        pcfg = profiles.get(wanted) or {}
        from ..api.config import validate_profile_fields
        try:
            declared = validate_profile_fields(wanted, pcfg)["agent_profile"]
        except Exception:
            declared = ""
        shown = declared or agent
        card = _profile_card(config, wanted, pcfg, budgets, agent=shown,
                             kind="profile" if shown else "lcp_only",
                             mapping_source="declared" if declared else ("suggested" if shown else "none"),
                             routed_by=profile_data.agents_for_lane(wanted, agents),
                             routing_on=routing_on)
    else:
        # An agent profile directory that is not itself a gateway profile. It has no
        # chain, so the Routing and Models tabs describe that rather than offering
        # controls that would write a chain onto a name that is not a profile.
        card = _profile_card(config, wanted, {}, budgets, agent=wanted, kind="agent",
                             lane=lane)
    exists = card is not None
    if card is None:
        profile = {"name": wanted, "exists": False, "configured": False, "initials": "?",
                   "avatar": False, "avatar_name": wanted, "words": 0, "description": "",
                   "short_description": "", "kind": "", "kind_label": "", "lane": "", "agent": "",
                   "auth_label": "", "budget_label": "", "chain_label": "",
                   "routing_label": "", "intents": [], "chain_steps": 0, "mapping_source": ""}
    else:
        profile = dict(card)
        profile["exists"] = True
        # `configured` means "this is a gateway profile" — not which kind of gateway
        # profile it is. An agent-only directory is the one that is not.
        profile["configured"] = kind in ("profile", "lcp_only")

    labels = (("chain", "Chain & Routing"), ("policy", "Tools & Budget"), ("keys", "API Keys"))
    _cfg = (_profile_config_payload(config, wanted, profiles.get(wanted))
            if wanted in profiles else {})
    _counts = {"chain": _cfg.get("chain_steps") or None,
               "policy": len(_cfg.get("forbidden_tools") or []) or None,
               "keys": None}
    tabs = [{"id": tid, "label": lbl, "count": _counts[tid], "active": tid == tab,
             "href": "/profiles/%s?tab=%s" % (wanted, tid)} for tid, lbl in labels]
    tab_label = dict(labels).get(tab, "Profile")

    ctx = {"active_page": "profiles", "tab": tab if exists else "missing",
           "params": params, "profile": profile, "tabs": tabs, "tab_label": tab_label,
           "key_scope": lane or wanted,
           "profile_config": _cfg,
           "crumbs": (_crumbs(("Profiles", "/profiles"),
                              (wanted, "/profiles/" + wanted), (tab_label, None))
                      if exists else _crumbs(("Profiles", "/profiles"), ("Not found", None)))}
    if not exists:
        return render_page("pages/profile_detail.html", config, engine, **ctx)

    if tab == "chain":
        from ..api import smart_routing as _sr
        ctx["routing"] = (_profile_routing_view(config, wanted, status=routing_status_data)
                          if wanted in profiles
                          else {"available": False, "profile": wanted, "rules": [],
                                "reason": "this is an agent profile, not a gateway profile"})
        ctx["pool"] = (_profile_pool_view(config, wanted, routing_on=routing_on,
                                          engine=engine)
                       if wanted in profiles
                       else {"chain": [], "catalogue": [], "providers": [],
                             "model_count": 0})
        _pool_models = []
        for _s in (ctx["pool"].get("chain") or []):
            _m = _s.get("model")
            if _m and _m not in _pool_models:
                _pool_models.append(_m)
        ctx["smart"] = {
            "profile": _sr.get_profile_smart_config(config, wanted),
            "classifier": _sr.get_classifier_config(config),
            "pool_models": _pool_models,
        }
    return render_page("pages/profile_detail.html", config, engine, **ctx)


def _inflight_conversation_names(ids) -> dict:
    """``conversation_id -> name`` — the conversation's own task label.

    Best-effort: an unreadable conversations table must not blank the page, so
    a failure yields no names rather than an error.
    """
    ids = [i for i in dict.fromkeys(ids) if i]
    if not ids:
        return {}
    try:
        from ..api.work_conversations import _connect
        con = _connect()
        try:
            marks = ",".join("?" * len(ids))
            rows = con.execute(
                "SELECT conversation_id, name FROM conversations "
                "WHERE conversation_id IN (%s)" % marks, ids).fetchall()
            return {r["conversation_id"]: r["name"] for r in rows}
        finally:
            con.close()
    except Exception:  # noqa: BLE001 — a label is not worth failing the view for
        return {}


def in_progress_payload(engine=None) -> dict:
    """What LCP is working on right now, as JSON-serialisable data.

    ``task`` is the joined conversation name — the closest thing the estate has
    to a human-readable answer for *what* a call is for. It is ``None`` when the
    client sent no session header, and the page says "untagged"
    rather than inventing a label.
    """
    from ..api import inflight as in_flight
    try:
        in_flight.sweep()
    except Exception:  # noqa: BLE001
        pass
    items = in_flight.snapshot()
    names = _inflight_conversation_names([i.get("conversation_id") for i in items])
    for it in items:
        it["task"] = names.get(it.get("conversation_id") or "")
    return {
        "count": len(items),
        "profiles": sorted({i["profile"] for i in items}),
        "providers": sorted({i["provider"] for i in items}),
        "items": items,
    }


def render_in_progress_page(config, engine=None, params=None) -> str:
    """Legacy /in-progress renderer — delegates to Traffic (?tab=conversations)."""
    p = dict(params or {})
    p["tab"] = "conversations"
    return render_traffic_page(config, engine, p)


# ── Conversations — what LCP is doing now, and what it has done ───────────────
# Two stores, one page. The live half is the in-process registry (a running call
# has no `requests` row yet); the history half is LCP's own conversation store,
# which it owns outright — migrated from the Hermes session DB and appended to on
# every served request.

def conversations_payload(config=None, engine=None, params=None) -> dict:
    """The Conversations page's data: the live set plus a page of history."""
    from ..api import conv_store

    live = in_progress_payload(engine)
    try:
        history = conv_store.list_conversations(params or {})
    except Exception as exc:  # noqa: BLE001 — the live half must still render
        from ..api.logging_config import get_logger
        get_logger("lcp.pages").warning("conversations_history_failed",
                                        exc_info=True)
        history = {"available": False, "error": str(exc), "conversations": [],
                   "total": 0,
                   "filter": {"per": "20", "page": 1, "pages": 1, "total": 0,
                              "profile": "", "q": "", "profiles": []}}
    return {"live": live, "history": history}


def render_conversations_page(config, engine=None, params=None) -> str:
    """Legacy Conversations renderer — delegates to Traffic (?tab=conversations)."""
    p = dict(params or {})
    p["tab"] = "conversations"
    return render_traffic_page(config, engine, p)


# ── Settings — the gateway switches that are not per-provider ────────────────
# The Providers page owns the per-provider panels (cache TTLs, routing tab);
# what lands here is estate-level behaviour with no provider home. First tenant:
# CUR-329 conversation titling.

def settings_payload(config=None) -> dict:
    """The Settings page's data: the titling switch and its model options.

    ``models`` is the set of models the gateway's own profiles actually chain
    to — the only models a titler can meaningly pick, because the titler sends
    through a chain step (it needs a provider + base_url, not just a name). The
    empty option is "the default profile's chain head", which is what an unset
    ``model`` means at runtime, so the picker never shows a value the titler
    cannot resolve.
    """
    import json as _json
    section = {"enabled": True, "model": None,
               "interval_hours": 24, "scope": "untitled"}
    try:
        raw = getattr(config, "conversation_titling", None)
        if isinstance(raw, dict):
            section = dict(raw)
    except Exception:  # noqa: BLE001 — the page must render, not 500
        pass
    # last run time comes from the live titler module, not config (it is
    # runtime state, not persisted config).
    last_run = ""
    try:
        from ..api import conv_titler
        last_run = conv_titler.last_run_at() or ""
    except Exception:  # noqa: BLE001
        last_run = ""
    models: list[str] = []
    try:
        profiles = getattr(config, "profiles", None) or {}
        for prof in profiles.values():
            for step in (prof.get("chain") or []):
                m = step.get("model")
                if m and m not in models:
                    models.append(m)
        models.sort()
    except Exception:  # noqa: BLE001
        models = []
    def _clamp_int(v, lo, hi, default):
        try:
            iv = int(v)
            return iv if lo <= iv <= hi else default
        except (TypeError, ValueError):
            return default

    from ..api import smart_routing as _sr
    return {
        "titling": {
            "enabled": bool(section.get("enabled", True)),
            "model": section.get("model") or "",
            "interval_hours": _clamp_int(section.get("interval_hours"), 1, 168, 24),
            "scope": str(section.get("scope", "untitled")).strip().lower()
                     if str(section.get("scope", "untitled")).strip().lower()
                     in ("untitled", "all") else "untitled",
            "last_run": last_run,
        },
        "models": models,
        "models_json": _json.dumps(models),
        "smart_classifier": _sr.get_classifier_config(config),
        "classifier_models": _sr.available_classifier_models(config),
    }


def render_traffic_page(config, engine=None, params=None, headers=None) -> str:
    """Unified Traffic page (?tab=conversations|requests|decisions|evidence)."""
    import json as _json
    from .render import render_page
    params = dict(params or {})
    tab = _tab(params, ("conversations", "requests", "decisions", "evidence"), "conversations")
    labels = {
        "conversations": "Live & Conversations",
        "requests": "Requests",
        "decisions": "Routing decisions",
        "evidence": "Audit & Evidence",
    }
    ctx = {
        "active_page": "traffic",
        "tab": tab,
        "tab_label": labels[tab],
        "params": params,
        "conv_base_url": "/traffic",
        "crumbs": _crumbs(("Traffic", "/traffic"), (labels[tab], None)),
    }
    if tab == "conversations":
        payload = conversations_payload(config, engine, params)
        ctx["payload"] = payload
        ctx["payload_json"] = _json.dumps(payload)
    elif tab == "requests":
        ctx["view"] = {"tab": "requests"}
    elif tab == "decisions":
        ctx["view"] = {"tab": "providers"}
    return render_page("pages/traffic.html", config, engine, **ctx)


def render_conversation_standalone(config, engine=None, params=None,
                                   headers=None) -> str:
    """One conversation, full window — the panel's "Pop out" target.

    Deliberately renders the SAME aside + script as the /traffic lane, so the
    two views cannot drift. Only the shell differs: no table, and the aside is
    the flow root (see the template's ``body.conv-standalone`` rules).
    """
    from .render import render_page
    params = dict(params or {})
    cid = str(params.get("cid") or "").strip()
    name = None
    if cid:
        # The title is a nicety; a missing/invalid cid still renders the shell so
        # the window is never a blank page (it shows its own empty state).
        try:
            from ..api import conv_store
            for c in conv_store.list_conversations({"q": cid, "per": 5}).get("conversations", []):
                if c.get("id") == cid:
                    name = c.get("name")
                    break
        except Exception:
            name = None
    return render_page("pages/conversation_standalone.html", config, engine,
                       # `tab` is what gates sections/sec_conversations_script.html.
                       # The pop-out renders that same script (one implementation),
                       # so the context must carry the tab the gate looks for.
                       active_page="traffic", tab="conversations",
                       cid=cid, conv_name=name)


def render_spend_page(config, engine=None, params=None) -> str:
    """Unified Spend & Alerts page (?tab=usage|budgets|alerts)."""
    from .render import render_page
    params = dict(params or {})
    tab = _tab(params, ("usage", "budgets", "alerts"), "usage")
    labels = {
        "usage": "Usage & Balances",
        "budgets": "Budgets",
        "alerts": "Alerts & Thresholds",
    }
    return render_page("pages/spend.html", config, engine,
                       active_page="spend",
                       tab=tab,
                       tab_label=labels[tab],
                       params=params,
                       crumbs=_crumbs(("Spend & Alerts", "/spend"), (labels[tab], None)))


def render_settings_page(config, engine=None, params=None) -> str:
    """Server-rendered Settings page: relay limits, conversation titling, cache TTL."""
    import json as _json
    from .render import render_page
    payload = settings_payload(config)
    return render_page("pages/settings.html", config, engine,
                       active_page="settings",
                       tab="settings",
                       params=params or {},
                       crumbs=_crumbs(("Settings", None)),
                       payload=payload,
                       payload_json=_json.dumps(payload))
