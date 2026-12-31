"""Dashboard renderer for the LCP gateway.

Builds the view-context for the Overview homepage (CUR-330): the page the LCP
brand link opens. The arithmetic lives here and nowhere else — the Activity
page no longer renders an overview tab, it links here.

Design decisions recorded for the next reader:

* **Period is a server-side filter.** The old "14-day" trend labelled an
  all-time series because ``.limit(14)`` ran against a query that grouped all
  time; the label lied. Now every card, breakdown and series is computed over
  the same date cutoff (?period=7|14|30|90|all, default 14), so the number and
  the chart can never disagree.
* **Cost is split by billing model**, not shown as one "total": DeepSeek is
  genuinely metered (what the DB says is what the invoice says), Command Code /
  OpenCode are subscriptions whose rows are usage *valued* at list price, and
  the local engines carry synthetic near-zero costs. One grand total mixed
  three different kinds of dollars.
* **The old requests card counted every successful request as a "fallback"**
  (success==1 AND provider != 'error' — 139,206 of 139,206 = 99.9%). A real
  fallback is a success served by a provider that is NOT the profile's primary
  chain step; errors are the success==0 rows.
* **Everything is click-through.** Each card and each trend bar opens the
  right-hand detail panel (same page, server-computed ``breakdown`` payload) —
  no profile dropdown, no per-profile mini cards.
"""
import json
from datetime import datetime, timedelta, timezone
from typing import Any, cast
from ..api.models import Request as RequestModel, get_session
from ..api.prompt_cache import get_prompt_cache
from ..api.token_verifier import get_token_verifier
from ..api.router import get_dynamic_router
from ..api.logging_config import get_logger

logger = get_logger("lcp.dashboard")

from .render import render_page

# CUR-330: billing-model families. A provider's family decides which bucket of
# the cost card its spend lands in. Declared `type` (the provider_types store)
# wins; the name heuristics only catch what was never classified.
_METERED_TYPES = {"deepseek", "gemini_api"}
_SUB_TYPES = {"opencode", "commandcode", "chatgpt", "gemini"}
_LOCAL_TYPES = {"local"}
# Providers that never name a real route: error rows and unrouted failures.
_NON_ROUTE_PROVIDERS = {"error", "unknown", ""}

_PERIOD_DAYS = {"7": 7, "14": 14, "30": 30, "90": 90}


def _period_cutoff(period: str) -> str | None:
    """ISO prefix a `timestamp` string must be >= to fall inside the period.

    The stored timestamps carry a 'T' separator, so the cutoff must too — a
    space-separated cutoff (datetime('now', …) style) compares as SMALLER than
    every same-day row and the filter silently matches nothing (see the
    costs.db timestamp-comparison pitfall in the repo skill notes).
    """
    days = _PERIOD_DAYS.get(str(period))
    if days is None:
        return None
    start = (datetime.now(timezone.utc).date() - timedelta(days=days - 1))
    return f"{start.isoformat()}T00:00:00"


def dashboard_context(config, engine, headers, profile_filter=None, period="14"):
    """Build the Overview homepage view-context.

    Returns the kwargs ``render_page`` expects. ``period`` selects the date
    window every card, series and breakdown is computed over.
    """

    from sqlalchemy import func, case

    period = str(period) if str(period) in ("7", "14", "30", "90", "all") else "14"
    cutoff = _period_cutoff(period)
    profile_filter = profile_filter or None

    # Map a raw stored model ID (e.g. "deepseek/deepseek-v4-pro" or
    # "deepseek-v4-pro") to its logical gateway name so the graphs group and
    # label models consistently (same as Models/Benchmarks pages).
    def _logical(model: str) -> str:
        if not model:
            return model or ""
        try:
            from ..api.router import logical_model_name
            return logical_model_name(model)
        except Exception:  # noqa: BLE001 — never break the dashboard on a name
            return model

    def _family_of(provider_name: str) -> str:
        """Billing-model family of a provider: metered | subs | local | unknown."""
        name = (provider_name or "").strip().lower()
        if name in _NON_ROUTE_PROVIDERS:
            return "nonroute"
        declared = None
        try:
            declared = config.provider_type(name)
        except Exception:  # noqa: BLE001 — a mock/incomplete config degrades
            declared = None
        if not isinstance(declared, str):
            declared = None
        declared = (declared or "").strip().lower()
        if declared in _METERED_TYPES:
            return "metered"
        if declared in _SUB_TYPES:
            return "subs"
        if declared in _LOCAL_TYPES:
            return "local"
        # Name heuristics — only for providers the type store never classified.
        if name.startswith("local") or name == "llamacpp":
            return "local"
        if name.startswith("commandcode") or name.startswith("opencode"):
            return "subs"
        if name.startswith("chatgpt") or name.startswith("codex"):
            return "subs"
        if "deepseek" in name:
            return "metered"
        return "unknown"

    # Primary chain provider per profile — the step a request is SUPPOSED to hit.
    # A success served by anything else is a fallback (CUR-330 item 1).
    def _primary_of(profile: str) -> str:
        pcfg = (getattr(config, "profiles", {}) or {}).get(profile) or {}
        chain = pcfg.get("chain") or []
        if chain and isinstance(chain[0], dict):
            return (chain[0].get("provider") or "").strip()
        if chain and not isinstance(chain[0], dict):
            return (getattr(chain[0], "provider", "") or "").strip()
        return ""

    try:
        with get_session(engine) as session:
            base = session.query(RequestModel)
            if cutoff:
                base = base.filter(RequestModel.timestamp >= cutoff)
            if profile_filter:
                base = base.filter(RequestModel.profile == profile_filter)

            # ── ONE grouped scan serves every card, table and series ──
            #
            # This block used to run TEN separate aggregations over the same
            # period: totals, per-provider, per-profile, per-(profile,provider),
            # per-model, per-day, per-(day,provider), per-(day,profile),
            # per-(day,profile,success) and per-(day,model). Every one is a full
            # scan of the window plus a temp B-tree, so a 14-day overview paid
            # the same 33,750-row scan ten times.
            #
            # All ten are marginals of the same cube. Grouping ONCE by
            # (day, provider, profile, model, success) returns 96 rows for that
            # window — those dimensions are genuinely small — and each
            # aggregation becomes a Python sum over those rows. One scan of
            # 41 ms replaces ten; the page's server time dropped accordingly.
            #
            # `avg_lat` is the one value that needs care: the old query used
            # avg(case(success==1, latency_ms)) which averages over SUCCESS rows
            # only, so it is sum(latency)/count over the success groups here.
            scan = base.with_entities(
                func.substr(RequestModel.timestamp, 1, 10).label("date"),
                RequestModel.provider.label("provider"),
                RequestModel.profile.label("profile"),
                RequestModel.model.label("model"),
                RequestModel.success.label("success"),
                func.count(RequestModel.id).label("n"),
                func.coalesce(func.sum(RequestModel.cost), 0.0).label("cost"),
                func.coalesce(func.sum(RequestModel.prompt_tokens), 0).label("ptok"),
                func.coalesce(func.sum(RequestModel.completion_tokens), 0).label("ctok"),
                func.coalesce(func.sum(RequestModel.cache_hit_tokens), 0).label("chit"),
                func.coalesce(func.sum(RequestModel.cache_miss_tokens), 0).label("cmiss"),
                func.coalesce(func.sum(RequestModel.latency_ms), 0).label("lat"),
            ).group_by(
                func.substr(RequestModel.timestamp, 1, 10),
                RequestModel.provider,
                RequestModel.profile,
                RequestModel.model,
                RequestModel.success,
            ).all()

            # Accumulators, one per output shape. Order is fixed below rather
            # than inherited from the group-by: the old queries each had their
            # own implicit order and the tables must not reshuffle.
            tot = {"n": 0, "ok": 0, "err": 0, "cost": 0.0, "ptok": 0,
                   "ctok": 0, "chit": 0, "cmiss": 0}
            days_seen: set[str] = set()
            by_prov: dict[str, dict] = {}
            by_prof: dict[str, dict] = {}
            by_prof_prov_ok: dict[tuple[str, str], int] = {}
            by_model: dict[str, dict] = {}
            by_day: dict[str, dict] = {}
            day_prov: dict[tuple[str, str], dict] = {}
            day_prof: dict[tuple[str, str], dict] = {}
            day_prof_ok: dict[tuple[str, str], dict] = {}
            day_model_ok: dict[tuple[str, str], dict] = {}

            for r in scan:
                n = int(r.n)
                ok = n if r.success == 1 else 0
                err = n if r.success == 0 else 0
                cost = float(r.cost)
                ptok, ctok = int(r.ptok), int(r.ctok)
                chit, cmiss = int(r.chit), int(r.cmiss)
                lat = int(r.lat or 0)
                date = r.date
                days_seen.add(date)

                tot["n"] += n
                tot["ok"] += ok
                tot["err"] += err
                tot["cost"] += cost
                tot["ptok"] += ptok
                tot["ctok"] += ctok
                tot["chit"] += chit
                tot["cmiss"] += cmiss

                pv = by_prov.setdefault(r.provider, {
                    "reqs": 0, "ok": 0, "err": 0, "cost": 0.0,
                    "ptok": 0, "ctok": 0, "chit": 0, "cmiss": 0})
                pv["reqs"] += n
                pv["ok"] += ok
                pv["err"] += err
                pv["cost"] += cost
                pv["ptok"] += ptok
                pv["ctok"] += ctok
                pv["chit"] += chit
                pv["cmiss"] += cmiss

                pf = by_prof.setdefault(r.profile, {
                    "reqs": 0, "ok": 0, "err": 0, "cost": 0.0, "ctok": 0})
                pf["reqs"] += n
                pf["ok"] += ok
                pf["err"] += err
                pf["cost"] += cost
                pf["ctok"] += ctok

                if ok:
                    key = (r.profile, r.provider)
                    by_prof_prov_ok[key] = by_prof_prov_ok.get(key, 0) + ok

                md = by_model.setdefault(r.model, {
                    "reqs": 0, "ptok": 0, "ctok": 0, "chit": 0, "cost": 0.0})
                md["reqs"] += n
                md["ptok"] += ptok
                md["ctok"] += ctok
                md["chit"] += chit
                md["cost"] += cost

                dd = by_day.setdefault(date, {
                    "reqs": 0, "ok": 0, "cost": 0.0, "ptok": 0, "ctok": 0,
                    "lat_sum": 0, "lat_n": 0})
                dd["reqs"] += n
                dd["ok"] += ok
                dd["cost"] += cost
                dd["ptok"] += ptok
                dd["ctok"] += ctok
                if r.success == 1:
                    dd["lat_sum"] += lat
                    dd["lat_n"] += n

                dp = day_prov.setdefault((date, r.provider), {
                    "reqs": 0, "cost": 0.0, "ctok": 0})
                dp["reqs"] += n
                dp["cost"] += cost
                dp["ctok"] += ctok

                dpr = day_prof.setdefault((date, r.profile), {
                    "reqs": 0, "cost": 0.0, "ctok": 0})
                dpr["reqs"] += n
                dpr["cost"] += cost
                dpr["ctok"] += ctok

                if ok:
                    dpo = day_prof_ok.setdefault((date, r.profile), {
                        "cost": 0.0, "ctok": 0})
                    dpo["cost"] += cost
                    dpo["ctok"] += ctok

                    dmo = day_model_ok.setdefault((date, r.model), {
                        "cost": 0.0, "ctok": 0})
                    dmo["cost"] += cost
                    dmo["ctok"] += ctok

            ok_requests = tot["ok"]
            error_count = tot["err"]
            total_cost = tot["cost"]
            prompt_tokens = tot["ptok"]
            completion_tokens = tot["ctok"]
            cache_hit_tokens = tot["chit"]
            cache_miss_tokens = tot["cmiss"]
            active_days = len(days_seen)

            # ── Per-provider period aggregates (cost split + breakdowns) ──
            provider_rows = []
            metered_cost = subs_cost = local_cost = unknown_cost = 0.0
            for prov_name in sorted(by_prov):
                a = by_prov[prov_name]
                family = _family_of(prov_name)
                row = {
                    "provider": prov_name,
                    "family": family,
                    "reqs": a["reqs"], "ok": a["ok"], "err": a["err"],
                    "cost": a["cost"], "prompt": a["ptok"],
                    "completion": a["ctok"], "hit": a["chit"],
                    "miss": a["cmiss"],
                    "cache_ratio": (a["chit"] / (a["chit"] + a["cmiss"]) * 100)
                    if (a["chit"] + a["cmiss"]) > 0 else None,
                }
                provider_rows.append(row)
                if family == "metered":
                    metered_cost += row["cost"]
                elif family == "subs":
                    subs_cost += row["cost"]
                elif family == "local":
                    local_cost += row["cost"]
                elif family != "nonroute":
                    unknown_cost += row["cost"]

            # ── Per-profile period aggregates + real fallback counts ──
            fallback_by_profile: dict[str, int] = {}
            for (prof, prov), cnt in by_prof_prov_ok.items():
                primary = _primary_of(prof)
                if prov not in _NON_ROUTE_PROVIDERS and prov != primary:
                    fallback_by_profile[prof] = fallback_by_profile.get(prof, 0) + cnt

            profile_rows = []
            fallback_count = 0
            for prof_name in sorted(by_prof):
                a = by_prof[prof_name]
                fb = fallback_by_profile.get(prof_name, 0)
                fallback_count += fb
                profile_rows.append({
                    "profile": prof_name,
                    "reqs": a["reqs"], "ok": a["ok"], "err": a["err"],
                    "fallbacks": fb,
                    "cost": a["cost"], "completion": a["ctok"],
                })

            # ── Per-model period aggregates (tokens breakdown) ──
            model_rows_map: dict[str, dict] = {}
            for raw_model in sorted(by_model):
                a = by_model[raw_model]
                logical = _logical(raw_model)
                row = model_rows_map.setdefault(logical, {
                    "model": logical, "reqs": 0, "prompt": 0,
                    "completion": 0, "hit": 0, "cost": 0.0,
                })
                row["reqs"] += a["reqs"]
                row["prompt"] += a["ptok"]
                row["completion"] += a["ctok"]
                row["hit"] += a["chit"]
                row["cost"] += a["cost"]
            model_rows = sorted(model_rows_map.values(),
                                key=lambda m: m["completion"], reverse=True)

            # ── Daily series over the period (cost + tokens + reqs) ──
            day_rows = []
            for date in sorted(by_day):
                d = by_day[date]
                avg_lat = (d["lat_sum"] / d["lat_n"]) if d["lat_n"] else 0.0
                day_rows.append({
                    "date": date, "reqs": d["reqs"], "ok": d["ok"],
                    "cost": d["cost"], "prompt": d["ptok"],
                    "completion": d["ctok"], "avg_lat": avg_lat,
                    "providers": [], "profiles": [],
                })
            day_index = {d["date"]: d for d in day_rows}

            # Per (day, provider) drill-down for the trend-click detail panel.
            for (date, prov_name) in sorted(day_prov):
                d = day_index.get(date)
                if d is None:
                    continue
                a = day_prov[(date, prov_name)]
                d["providers"].append({
                    "provider": prov_name, "family": _family_of(prov_name),
                    "reqs": a["reqs"], "cost": a["cost"],
                    "completion": a["ctok"],
                })
            # Per (day, profile) drill-down too — the day panel shows both cuts.
            for (date, prof_name) in sorted(day_prof):
                d = day_index.get(date)
                if d is None:
                    continue
                a = day_prof[(date, prof_name)]
                d["profiles"].append({
                    "profile": prof_name, "reqs": a["reqs"],
                    "cost": a["cost"], "completion": a["ctok"],
                })

            # ── Trend series for Chart.js (per-day aggregates) ──
            ts_dates = [d["date"] for d in day_rows]
            ts_costs = [round(d["cost"], 4) for d in day_rows]
            ts_ctok = [d["completion"] for d in day_rows]
            ts_ptok = [d["prompt"] for d in day_rows]
            ts_reqs = [d["ok"] for d in day_rows]

            # ── Per-profile trend series (costs + completion tokens) ──
            pp_data = {"dates": ts_dates, "profiles": {}}
            date_to_idx = {d: i for i, d in enumerate(ts_dates)}
            for (date, prof_name) in sorted(day_prof_ok):
                p = pp_data["profiles"].setdefault(
                    prof_name, {"costs": [0.0] * len(ts_dates),
                                "toks": [0] * len(ts_dates)})
                idx = date_to_idx[date]
                p["costs"][idx] = round(float(day_prof_ok[(date, prof_name)]["cost"]), 4)
                p["toks"][idx] = int(day_prof_ok[(date, prof_name)]["ctok"])

            # ── Per-model trend series (costs + completion tokens) ──
            pm_data = {"dates": ts_dates, "models": {}}
            for (date, raw_model) in sorted(day_model_ok):
                idx = date_to_idx[date]
                logical = _logical(raw_model)
                m = pm_data["models"].setdefault(
                    logical, {"costs": [0.0] * len(ts_dates),
                              "toks": [0] * len(ts_dates)})
                acc = day_model_ok[(date, raw_model)]
                # Two raw models can map to one logical model on the same day;
                # the old query grouped by raw model too, so add rather than
                # overwrite to keep the merged series the sum of its parts.
                m["costs"][idx] = round(m["costs"][idx] + float(acc["cost"]), 4)
                m["toks"][idx] += int(acc["ctok"])
    except Exception:
        logger.error("dashboard_query_failed", exc_info=True)
        ok_requests = fallback_count = error_count = 0
        total_cost = metered_cost = subs_cost = local_cost = unknown_cost = 0.0
        prompt_tokens = completion_tokens = 0
        cache_hit_tokens = cache_miss_tokens = 0
        cache_hit_rate = 0.0
        cache_savings = 0.0
        active_days = 0
        provider_rows, profile_rows, model_rows, day_rows = [], [], [], []
        ts_dates, ts_costs, ts_ctok, ts_ptok, ts_reqs = [], [], [], [], []
        pp_data = {"dates": [], "profiles": {}}
        pm_data = {"dates": [], "models": {}}
    else:
        cache_total = cache_hit_tokens + cache_miss_tokens
        cache_hit_rate = (cache_hit_tokens / cache_total * 100) if cache_total > 0 else 0.0

        # ── Cache savings estimate (period) ──
        # cache_hit tokens bill at the provider's cache_hit rate instead of the
        # cache_miss rate; the difference, valued per model, is what prefix
        # caching saved. Same arithmetic the old dashboard used, now scoped to
        # the selected period instead of the top-30 daily table.
        # Build the model -> providers map ONCE: the savings calculation used to
        # scan every provider's model list per model row, then repeat the whole
        # computation for the provider rollup (2x the pricing lookups per model).
        model_to_providers: dict[str, list[str]] = {}
        for p_name, p_cfg in (getattr(config, "providers", {}) or {}).items():
            for m in (p_cfg.get("models") or []):
                model_to_providers.setdefault(m, []).append(p_name)

        def _savings_for_model(model: str, hit_tokens: int) -> float:
            if hit_tokens <= 0:
                return 0.0
            for p_name in model_to_providers.get(model, ()):
                try:
                    pricing = config.get_pricing(p_name, model)
                    return (hit_tokens / 1_000_000) * (
                        pricing["cache_miss"] - pricing["cache_hit"]
                    )
                except Exception:  # noqa: BLE001
                    pass
            return 0.0

        savings_by_model = {
            m["model"]: _savings_for_model(m["model"], m["hit"])
            for m in model_rows
        }
        cache_savings = sum(savings_by_model.values())

        # Provider-level savings rollup for the cache detail panel (reuses the
        # per-model figure instead of pricing every model a second time).
        prov_savings: dict[str, float] = {}
        for m in model_rows:
            saved = savings_by_model.get(m["model"], 0.0)
            if not saved:
                continue
            owners = model_to_providers.get(m["model"]) or []
            for owner in owners or ["unknown"]:
                prov_savings[owner] = prov_savings.get(owner, 0.0) + saved
        for row in provider_rows:
            row["saved"] = round(prov_savings.get(row["provider"], 0.0), 4)

    # ── Helper: format large numbers ──
    def _fmt_num(n):
        if n is None:
            return "0"
        # A B tier was missing, so billions rendered as "6217.8M"; counts under
        # 10K keep full precision with a comma instead of fake "1.5K".
        if n >= 1_000_000_000:
            return f"{n/1_000_000_000:.1f}B"
        if n >= 1_000_000:
            return f"{n/1_000_000:.1f}M"
        if n >= 10_000:
            return f"{n/1_000:.1f}K"
        return f"{int(n):,}"

    def _fmt_cost2(c):
        return f"${float(c):,.2f}"

    # ── Detail-panel payload (CUR-330 item 10): everything a card or a trend
    #    bar can open, precomputed server-side and embedded as JSON. ──
    breakdown = {
        "period": period,
        "cost": {
            "totals": {"metered": round(metered_cost, 4),
                       "subs": round(subs_cost, 4),
                       "local": round(local_cost, 4),
                       "unknown": round(unknown_cost, 4),
                       "total": round(total_cost, 4)},
            "providers": provider_rows,
            "profiles": sorted(profile_rows, key=lambda p: -p["cost"]),
            "active_days": active_days,
        },
        "tokens": {
            "totals": {"completion": completion_tokens, "prompt": prompt_tokens},
            "providers": sorted(provider_rows, key=lambda p: -p["completion"]),
            "models": model_rows[:25],
        },
        "requests": {
            "totals": {"ok": ok_requests, "fallbacks": fallback_count,
                       "errors": error_count,
                       "fb_pct": round(fallback_count / ok_requests * 100, 1)
                       if ok_requests else 0.0},
            "profiles": sorted(profile_rows, key=lambda p: -p["reqs"]),
        },
        "cache": {
            "totals": {"hit": cache_hit_tokens, "miss": cache_miss_tokens,
                       "ratio": round(cache_hit_rate, 1),
                       "saved": round(cache_savings, 4)},
            "providers": sorted(
                [p for p in provider_rows if (p["hit"] + p["miss"]) > 0],
                key=lambda p: -(p["hit"] + p["miss"])),
        },
        "days": day_rows,
    }

    # ── Data for the Jinja2 dashboard template ──
    host = headers.get("Host", "localhost:8734")
    scheme = "https" if (
        headers.get("X-Forwarded-Proto", "").split(",")[0].strip() == "https"
        or headers.get("X-Forwarded-Scheme") == "https"
    ) else "http"
    host_url = f"{scheme}://{host}"

    import src as _src
    version = getattr(_src, "__version__", "?")

    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    period_options = [
        {"value": "7", "label": "7 days"},
        {"value": "14", "label": "14 days"},
        {"value": "30", "label": "30 days"},
        {"value": "90", "label": "90 days"},
        {"value": "all", "label": "All time"},
    ]
    for opt in period_options:
        opt["active"] = opt["value"] == period

    filter_title = f" — {profile_filter.upper()}" if profile_filter else ""

    # ── Budget status cards ──
    # Spend is derived from the ledger through budget_scope.snapshot — the same
    # number the Spend > Budgets page and the gate use. The stored
    # Budget.current_spend column is only a cache and can lag behind (or hold a
    # pre-month value), which made the two pages disagree.
    budget_cards = []
    try:
        from ..api import budget_scope
        from ..api.models import Budget, get_session as _get_sess
        with _get_sess(engine) as b_sess:
            pct_reader = budget_scope.cache_pct_reader(engine)
            active_budgets = b_sess.query(Budget).filter(
                Budget.status.in_(["active", "exceeded"]),
            ).order_by(Budget.name).all()
            for b in active_budgets:
                derived = budget_scope.snapshot(b, b_sess, pct_reader=pct_reader)
                measured = derived["current_spend"]
                parts = []
                if b.provider:
                    parts.append("provider: " + str(b.provider))
                if b.profile:
                    parts.append("profile: " + str(b.profile))
                if b.key_id:
                    parts.append("key: " + str(b.key_id))
                budget_cards.append({
                    "id": b.id,
                    "name": b.name,
                    "profile": b.profile or "global",
                    "scope": " \u00b7 ".join(parts) if parts else "global",
                    "amount": b.amount,
                    "current_spend": measured if measured is not None else 0.0,
                    "measured": measured is not None,
                    "spend_pct": derived["spend_pct"],
                    "period": derived["period"],
                    "action": b.action,
                    "status": b.status,
                    "exceeded": derived["exceeded"],
                })
    except Exception:
        pass

    cache = get_prompt_cache()
    cache_stats = cache.stats

    return {
        "active_page": "home",
        "tab": "overview",
        "profile_filter": profile_filter,
        "filter_title": filter_title,
        "period": period,
        "period_options": period_options,
        "now_utc": now_utc,
        "version": version,
        "host_url": host_url,
        # Cards (period-scoped)
        "ok_requests_fmt": f"{ok_requests:,}",
        "fallback_count_fmt": f"{fallback_count:,}",
        "error_count_fmt": f"{error_count:,}",
        "fb_pct_fmt": f"{fallback_count / ok_requests * 100:.1f}%" if ok_requests else "0.0%",
        "usage_value_fmt": _fmt_cost2(total_cost),
        "metered_cost_fmt": _fmt_cost2(metered_cost),
        "subs_cost_fmt": _fmt_cost2(subs_cost),
        "local_cost_fmt": _fmt_cost2(local_cost),
        "cache_hit_rate_fmt": f"{cache_hit_rate:.1f}%",
        "cache_hit_tokens_fmt": _fmt_num(cache_hit_tokens),
        "cache_miss_tokens_fmt": _fmt_num(cache_miss_tokens),
        "cache_savings_fmt": _fmt_cost2(cache_savings),
        "output_tokens_fmt": _fmt_num(completion_tokens),
        "prompt_tokens_fmt": _fmt_num(prompt_tokens),
        "active_days": active_days,
        # Trend series
        "ts_dates_json": json.dumps(ts_dates),
        "ts_costs_json": json.dumps(ts_costs),
        "ts_ctok_json": json.dumps(ts_ctok),
        "ts_ptok_json": json.dumps(ts_ptok),
        "ts_reqs_json": json.dumps(ts_reqs),
        "pp_data_json": json.dumps(pp_data),
        "pm_data_json": json.dumps(pm_data),
        # Detail-panel payload
        "breakdown_json": json.dumps(breakdown),
        # Retained for the global header widget + sidebar profiles
        "sidebar_profiles": [],
        "budget_cards": budget_cards,
        "budget_cards_json": json.dumps(budget_cards),
        "cache_entries": cache_stats["entries"],
        "cache_max_entries": cache_stats.get("max_entries", "N/A"),
        "token_mismatches": (get_token_verifier().stats or {}).get("mismatches", 0)
        if hasattr(get_token_verifier(), "stats") else 0,
        "routing_threshold": getattr(get_dynamic_router(), "config", {}).get(
            "flash_threshold_tokens", 4096),
        "monthly_json": json.dumps({}),
        "configured_providers_json": json.dumps(
            sorted((getattr(config, "providers", {}) or {}).keys())),
    }


def render_dashboard(config, engine, headers, profile_filter=None, period="14"):
    """Legacy entry point — now renders the Overview homepage (CUR-330)."""
    return render_page("pages/home.html", config, engine,
                       **dashboard_context(config, engine, headers,
                                           profile_filter=profile_filter,
                                           period=period))
