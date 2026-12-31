"""Jinja2 template renderer for the LCP gateway UI.

Replaces the f-string-based HTML generation in pages.py and dashboard.py
with proper Jinja2 template files — giving syntax highlighting, auto-escaping,
and shared partials for sidebar/JS without any build step.
"""

import json
import os
from datetime import date as _date
from pathlib import Path

from jinja2 import Environment, FileSystemLoader
from sqlalchemy import func

_templates_dir = Path(__file__).parent / "templates" / "jinja"
_env = Environment(loader=FileSystemLoader(str(_templates_dir)), autoescape=True,
                   extensions=["jinja2.ext.do"],
                   # Templates ship inside the image and cannot change at run
                   # time, so the mtime check Jinja performs on every render
                   # (auto_reload) is pure overhead: it stat()s every included
                   # partial on each page build, and the usage page includes a
                   # dozen. Compile once, keep it.
                   auto_reload=False,
                   cache_size=800)

# Cache-buster: max mtime across static assets (CSS + JS) so browsers
# re-fetch after every deploy. The CSS/JS links append ?v=<buster>.
_static_dir = _templates_dir / "static"
_cache_buster = "0"
if _static_dir.is_dir():
    _asset_paths = [_static_dir / "dashboard.css", _static_dir / "theme.css", *_static_dir.glob("js/*.js")]
    _mtimes = [p.stat().st_mtime for p in _asset_paths if p.is_file()]
    if _mtimes:
        _cache_buster = str(int(max(_mtimes)))


def _fmt_num(n) -> str:
    """Format a large number for display: 1.5M, 42.3K, 7."""
    if n is None:
        return "0"
    if n >= 1_000_000:
        return f"{n/1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n/1_000:.1f}K"
    return str(int(n))


def _fmt_cost(c) -> str:
    """Format a cost value as a dollar string."""
    if c is None:
        return "$0.000000"
    return f"${float(c):.6f}"


def _fmt_ts(t) -> str:
    """Format a POSIX timestamp as a compact UTC stamp.

    Used by the Work views, which must show SUBJECT time and COMPUTATION time as
    separate columns -- so this deliberately renders an explicit UTC suffix
    rather than a bare local-looking string that invites the two to be conflated.
    """
    if t is None:
        return "—"
    try:
        from datetime import datetime, timezone
        return datetime.fromtimestamp(float(t), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    except (TypeError, ValueError, OSError):
        return str(t)


def _fmt_iso(t) -> str:
    """Format a stored ISO timestamp as a compact UTC stamp.

    The conversation store keeps microseconds and an explicit offset
    (``2026-10-06T13:59:24.525878+00:00``). Rendered raw it is 32 characters wide
    and wraps mid-token in a table cell, which reads as a corrupted value rather
    than a time. Drop the sub-second part and spell the zone once.
    """
    if not t:
        return "—"
    text = str(t)
    text = text.replace("T", " ")
    if "." in text:
        head, _, tail = text.partition(".")
        # Keep the zone: it sits after the fractional seconds.
        zone = tail[-6:] if tail.endswith("+00:00") or tail.endswith("-00:00") else ""
        text = head + ("" if zone else tail[6:])
        if zone:
            text = head + zone
    if text.endswith("+00:00"):
        text = text[:-6] + " UTC"
    elif text.endswith("Z"):
        text = text[:-1] + " UTC"
    return text


_env.filters["fmt_num"] = _fmt_num
_env.filters["fmt_cost"] = _fmt_cost
_env.filters["fmt_ts"] = _fmt_ts
_env.filters["fmt_iso"] = _fmt_iso


def _compute_monthly(engine) -> dict:
    """Query gateway DB for current-month per-provider totals.

    Returns a dict like ``{"deepseek": {"reqs": 42, "tokens": 12345, "cost": 1.23}}``.
    When ``engine`` is None (e.g. tests), returns an empty dict.
    """
    from ..api.models import get_session, Request as RequestModel

    _first_of_month = _date.today().replace(day=1).isoformat()
    monthly: dict = {}
    if engine is None:
        return monthly
    try:
        with get_session(engine) as s:
            rows = (
                s.query(
                    RequestModel.provider,
                    func.count(RequestModel.id).label("m_reqs"),
                    func.coalesce(
                        func.sum(
                            RequestModel.completion_tokens + RequestModel.prompt_tokens
                        ),
                        0,
                    ).label("m_tokens"),
                    func.coalesce(func.sum(RequestModel.cost), 0).label("m_cost"),
                )
                .filter(
                    RequestModel.timestamp >= _first_of_month,
                    RequestModel.success == 1,
                )
                .group_by(RequestModel.provider)
                .all()
            )
        for r in rows:
            monthly[r.provider] = {
                "reqs": int(r.m_reqs),
                "tokens": int(r.m_tokens),
                "cost": float(r.m_cost),
            }
    except Exception:
        pass
    return monthly


# ── M2/M2b: legacy page names fold into the pages that absorbed them ─────────
# The pre-merge pages (dashboard / logs / providers / keys) were folded into the
# control-plane pages and their templates are gone. A caller that still names one
# — an older test, a stale render helper — resolves to the page with the tab that
# now owns that content, instead of TemplateNotFound.
#
# ``pages/usage.html`` is NOT in this table: M2b gave Usage its own page again, so
# the name maps to a real template and must not be rewritten (an alias here sends
# it to Activity, whose allowed tabs no longer include "usage" — the page then
# silently renders the overview instead of Usage).
# name -> (owning template, tab, any context the section needs to render)
_LEGACY_PAGE_TABS = {
    # CUR-330: the dashboard name IS the homepage now — the overview left
    # Activity, so the alias points at the home page instead.
    "pages/dashboard.html": ("pages/home.html", "overview", {}),
    "pages/logs.html": ("pages/traffic.html", "requests",
                        {"view": {"tab": "requests"}, "params": {}}),
    # CUR-358: Providers is its own page again — the alias points at the real
    # template, not through Models (which no longer has a providers tab).
    "pages/providers.html": ("pages/providers.html", "providers", {"pane": "config"}),
    # M2c: keys are per profile, so the profile directory is what stands in for
    # the old global keys page — not a "keys" tab, which no longer exists at this
    # level and would render an empty page.
    "pages/keys.html": ("pages/profiles.html", "profiles", {}),
}


def render_page(template_name: str, config, engine=None, **kwargs) -> str:
    """Render a standalone page template with common context injected.

    All templates receive:
      * ``config`` — the gateway config object
      * ``monthly`` / ``monthly_json`` / ``configured_providers_json`` — sidebar data
      * ``profiles`` — list of profile names for sidebar nav

    Usage::

        html = render_page("pages/providers.html", config=self.config, engine=self.engine)
    """
    merged = _LEGACY_PAGE_TABS.get(template_name)
    if merged is not None:
        template_name, tab, extra = merged
        kwargs.setdefault("tab", tab)
        for key, value in extra.items():
            kwargs.setdefault(key, value)
    # ``monthly`` is embedded in base.html for legacy JS but nothing reads it;
    # computing the aggregate on every page cost ~35-57 ms per render on prod.
    # Callers that actually need the figures (Overview) pass monthly_json in
    # kwargs and overwrite this default below.
    monthly = {}
    provider_names = sorted(config.providers.keys()) if config is not None and hasattr(config, 'providers') else []
    # Vendor family per provider name. Pages branch their per-provider UI on
    # this instead of the literal name; a config object without the accessor
    # (older mocks, fixtures) degrades to "no types", i.e. name inference in JS.
    provider_types = {}
    provider_type_declared = {}
    if config is not None and hasattr(config, "provider_type"):
        try:
            for _n in provider_names:
                _t = config.provider_type(_n)
                # Only real strings are published: a mock/incomplete config
                # returns something unserialisable, and dropping it degrades to
                # name inference in JS rather than breaking the page.
                if isinstance(_t, str) and _t:
                    provider_types[_n] = _t
        except Exception:
            provider_types = {}
    if config is not None and hasattr(config, "providers"):
        try:
            for _n, _pd in (config.providers or {}).items():
                provider_type_declared[_n] = bool(isinstance(_pd, dict) and _pd.get("type"))
        except Exception:
            provider_type_declared = {}
    # Types live in the hard provider_types table, so a row (not a legacy
    # config-blob 'type') is what makes the type declared rather than inferred.
    if engine is not None and provider_names:
        try:
            from ..api.provider_type_store import get_provider_type_store
            tstore = get_provider_type_store(engine)
            if tstore is not None:
                rows = tstore.get_many(provider_names) if hasattr(tstore, "get_many") else {}
                for _n in rows:
                    provider_type_declared[_n] = True
        except Exception:
            pass
    # Providers whose subscription is cancelled (gateway_config:providers.<n>.plan_status).
    # Published to every page so the Usage tabs and Provider Health can say "not active"
    # instead of rendering live-looking figures for an account that is gone.
    provider_plan = {}
    if config is not None and hasattr(config, "providers"):
        try:
            for _n, _pd in (config.providers or {}).items():
                if isinstance(_pd, dict) and str(_pd.get("plan_status") or "").strip().lower() == "cancelled":
                    provider_plan[_n] = {
                        "plan_status": "cancelled",
                        "cancelled_at": _pd.get("cancelled_at") or "",
                        "cancelled_note": _pd.get("cancelled_note") or "",
                    }
        except Exception:
            provider_plan = {}
    profiles_list = list(config.profiles.keys()) if config is not None and hasattr(config, 'profiles') else []
    # Which providers have a usable credential: stored via the UI (encrypted row)
    # OR supplied by the deployment through the provider's api_key_env. Checking
    # only the store painted a red "missing" badge on providers that resolve at
    # request time from the environment (env is the first precedence step in
    # credential_store) and left the Overview's "add a provider key" banner up
    # on an env-configured install.
    provider_has_keys = {p: False for p in provider_names}
    if engine is not None and provider_names:
        try:
            from ..api.credential_store import get_credential_store
            store = get_credential_store(engine)
            if store is not None:
                stored = (store.has_many(provider_names) if hasattr(store, "has_many")
                          else {p: store.has(p) for p in provider_names})
                provider_has_keys.update(stored)
        except Exception:
            pass
    if config is not None and hasattr(config, "providers"):
        try:
            for _n, _pd in (config.providers or {}).items():
                if not isinstance(_pd, dict):
                    continue
                _api_key_env = str(_pd.get("api_key_env") or "").strip()
                if _api_key_env and os.environ.get(_api_key_env):
                    provider_has_keys[_n] = True
        except Exception:
            pass
    ctx = {
        "config": config,
        "monthly": monthly,
        "monthly_json": json.dumps(monthly),
        "configured_providers_json": json.dumps(provider_names),
        "provider_types_json": json.dumps(provider_types),
        "provider_plan_json": json.dumps(provider_plan),
        "provider_types": provider_types,
        "provider_type_declared": provider_type_declared,
        "providers": config.providers if config is not None and hasattr(config, 'providers') else {},
        "profiles": profiles_list,
        "profiles_dict": config.profiles if config is not None and hasattr(config, 'profiles') else {},
        "provider_has_keys": provider_has_keys,
        "profile_budgets": {},
        "cache_buster": _cache_buster,
        "version": __import__("src").__version__,
    }
    # Let caller-supplied kwargs override defaults (e.g. profile-filtered monthly)
    ctx.update(kwargs)
    return _env.get_template(template_name).render(**ctx)
