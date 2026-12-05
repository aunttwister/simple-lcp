"""Cost plugin + quick-add preset for the Gemini subscription provider.

The add-provider dropdown is served from the cost-plugin registry, so without a
plugin here a ``gemini`` provider never appears in the UI (same reason
``anthropic.py`` exists). The wire it speaks is the ACP one
(``src/api/wire_agy_acp.py``): LCP is an Agent Client Protocol client and the
official ``agy`` binary owns the sign-in and the network call. ``wire_codeassist.py``
still exists but no preset selects it — reaching Google's endpoint with agy's
OAuth client is the banned pattern.

The plugin only loads when the operator turns ``gemini`` on in Settings, which
also provisions ``agy`` (``src/api/tools/agy_cli.py``).

Interactive only
----------------
Consumer Gemini quota is licensed for a human driving a turn. The pipeline
enforces that with ``wire_agy_acp.assert_interactive``: a caller without
``X-LCP-Interactive: 1`` is refused, not silently served.

Pricing: deliberately NOT declared
----------------------------------
A consumer subscription is flat-rate, so there is no per-token rate to attribute.
The house rule (references/provider-wire-formats-and-plugins.md) is explicit:
leave a callable-but-unpriced model unpriced and report the spend as *not
computable* rather than inventing a number that silently corrupts every cost
report touching it. ``get_pricing()`` therefore returns None and
``calculate_cost()`` returns None; the request path is unaffected. A list-price
"subscription valuation" is a separate, later decision for the operator.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import func

from ..logging_config import get_logger
from .base import CostPlugin, get_registry

logger = get_logger("lcp.cost.gemini_sub")

#: Models the plugin claims for this account family. Two claims are separate:
#: this list says "these ids exist on this surface"; ``get_pricing()`` below
#: says "we know what they cost" — and for a flat subscription we do not.
_SUPPORTED_MODELS: list[str] = [
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
]


class GeminiSubCostPlugin(CostPlugin):
    """Cost tracking + preset for a Google AI Pro/Ultra subscription account.

    Conceptually different from commandcode/opencode/deepseek: there is no HTTP
    API to hold a key for. The provider IS a Google sign-in held by the official
    ``agy`` binary, which LCP drives over stdio ACP. Consequences, all measured:

    - ``api_base`` is empty ON PURPOSE. Every "give it a URL" affordance
      (Test/Discover demanding api_base) was a category error, fixed 2026-12-01
      by making the server go plugin-first for such providers.
    - Model discovery is ``agy models`` run under THIS provider's credential
      identity (``discover_models_local``) — no network request leaves the
      binary, and each subscription sees only its own account's catalog.
    - A "connection test" is: binary installed + token verifies
      (``probe_connection``).
    - Identity is per PROVIDER NAME, so a second subscription is a second
      provider row with its own sign-in, not a shared account.
    """

    @property
    def provider_name(self) -> str:
        return "gemini"

    def embedded_quota_markers(self) -> tuple[str, ...]:
        # Antigravity exposes quota exhaustion as a 200 body whose content
        # carries one of these ("Individual quota reached. Please upgrade your
        # subscription..."), NOT as an HTTP 429/402. The base's shared markers
        # already cover the common wordings; this override documents the
        # Antigravity-specific set in the plugin that understands the provider,
        # so a wording change only touches this file.
        return (
            "individual quota reached",
            "upgrade your subscription",
            "quota reached",
            "quota exceeded",
            "out of quota",
            "insufficient quota",
            "subscription quota",
            "daily quota",
            "monthly quota",
            "quota limit",
        )

    @property
    def preset(self) -> Optional[dict]:
        return {
            # No api_base: nothing is fetched over HTTP by LCP. The binary runs
            # locally and speaks ACP over stdio; the field stays empty on purpose.
            "api_base": "",
            "models": self.get_supported_models(),
            "wire": "agy_acp",
            # The TYPE the form must select. Without it the add-provider form
            # fell back to no type, the row saved untyped, and the Test button
            # then took the HTTP path for a provider that has no HTTP surface.
            "type": "gemini",
            # Consumer quota is interactive-only; the pipeline refuses callers
            # that do not mark themselves human-initiated.
            "interactive_only": True,
        }

    def get_supported_models(self) -> list[str]:
        return list(_SUPPORTED_MODELS)

    def get_pricing(self, model: str) -> Optional[dict]:
        """None: a flat subscription has no sourced per-token rate."""
        return None

    def calculate_cost(self, model: str, usage: dict) -> Optional[float]:
        """None: spend on this provider is not computable from token counts."""
        return None

    # ── Engine binding (for reading the gateway's own requests ledger) ──────

    def __init__(self, engine: Any = None) -> None:
        self._engine = engine

    def set_engine(self, engine: Any) -> None:
        """Bind the gateway SQLAlchemy engine for ledger queries."""
        self._engine = engine

    def _ensure_engine(self) -> Any:
        if self._engine is None:
            raise RuntimeError(
                "GeminiSub plugin has no gateway engine — call set_engine() "
                "or pass engine= to the constructor before querying."
            )
        return self._engine

    def _gw_session(self):
        from ..models import get_session
        return get_session(self._ensure_engine())

    # ── Usage history (from the gateway requests table) ─────────────────────
    # A flat subscription has no vendor usage API (agy exposes no counters), so
    # the only honest source is the gateway's OWN ledger: every routed turn is
    # logged with its provider name and estimated token counts. These are
    # estimates (chars/4 at the ACP boundary), not billed tokens — reported as
    # such, never dressed up as a price.

    def fetch_usage(self,
                    start_date: Optional[str] = None,
                    end_date: Optional[str] = None) -> list[dict]:
        """Daily aggregates for this subscription from the gateway DB."""
        if self._engine is None:
            return []

        from ..models import Request as RequestModel

        try:
            with self._gw_session() as session:
                q = session.query(
                    func.substr(RequestModel.timestamp, 1, 10).label("day"),
                    RequestModel.model,
                    RequestModel.provider,
                    func.coalesce(func.sum(RequestModel.prompt_tokens), 0).label("prompt_tokens"),
                    func.coalesce(func.sum(RequestModel.completion_tokens), 0).label("completion_tokens"),
                    func.coalesce(func.sum(RequestModel.cache_hit_tokens), 0).label("cache_hit_tokens"),
                    func.coalesce(func.sum(RequestModel.cache_miss_tokens), 0).label("cache_miss_tokens"),
                    func.coalesce(func.sum(RequestModel.cost), 0).label("cost"),
                    func.count(RequestModel.id).label("request_count"),
                ).filter(
                    RequestModel.provider == self.provider,
                    RequestModel.success == 1,
                )

                if start_date:
                    q = q.filter(RequestModel.timestamp >= start_date)
                if end_date:
                    q = q.filter(RequestModel.timestamp <= (end_date + "T23:59:59"))

                q = q.group_by("day").order_by("day")
                rows = q.all()

            result: list[dict] = []
            for r in rows:
                result.append({
                    "date": r.day,
                    "model": r.model or "unknown",
                    "provider": r.provider or self.provider,
                    "prompt_tokens": int(r.prompt_tokens),
                    "completion_tokens": int(r.completion_tokens),
                    "cache_hit_tokens": int(r.cache_hit_tokens),
                    "cache_miss_tokens": int(r.cache_miss_tokens),
                    "cost": round(float(r.cost), 8),
                    "request_count": int(r.request_count),
                })

            logger.debug("usage_fetched", provider=self.provider, days=len(result))
            return result
        except Exception as exc:
            logger.warning("usage_query_failed", provider=self.provider, error=str(exc))
            return []

    def fetch_summary(self) -> Optional[dict]:
        """Daily/weekly/monthly tokens + requests from the gateway DB (cost $0)."""
        if self._engine is None:
            return None

        from ..models import Request as RequestModel

        try:
            with self._gw_session() as session:
                now = datetime.now(timezone.utc)
                thresholds: dict[str, str] = {
                    "daily": (now - timedelta(days=1)).strftime("%Y-%m-%d"),
                    "weekly": (now - timedelta(days=7)).strftime("%Y-%m-%d"),
                    "monthly": now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:%S"),
                }

                result: dict[str, dict] = {}
                for period_label, cutoff in thresholds.items():
                    row = session.query(
                        func.coalesce(
                            func.sum(RequestModel.prompt_tokens + RequestModel.completion_tokens),
                            0,
                        ).label("tokens"),
                        func.coalesce(func.sum(RequestModel.cost), 0).label("cost"),
                        func.count(RequestModel.id).label("requests"),
                    ).filter(
                        RequestModel.provider == self.provider,
                        RequestModel.success == 1,
                        RequestModel.timestamp >= cutoff,
                    ).first()

                    if row:
                        result[period_label] = {
                            "tokens": int(row.tokens),
                            "cost": round(float(row.cost), 8),
                            "requests": int(row.requests),
                        }
                    else:
                        result[period_label] = {"tokens": 0, "cost": 0.0, "requests": 0}

            return result
        except Exception as exc:
            logger.warning("summary_query_failed", provider=self.provider, error=str(exc))
            return None

    # ── Subscription snapshot (flat-rate; computed from the ledger) ─────────

    def fetch_subscription(self) -> Optional[dict]:
        """Flat-rate subscription snapshot — ledger + (when available) real quota.

        A consumer Gemini subscription is flat-rate: there is no per-token price
        to attribute, so spend stays ``not computable`` and the ledger (turns and
        estimated tokens per window) is kept as the record. On top of that,
        agy CLI 1.5.22+ exposes ``agy usage`` — the account's real remaining
        quota per model group (5-hour and weekly windows) — so when the binary
        supports it we surface ``five_hour_pct`` / ``weekly_pct`` and their resets,
        exactly the shape commandcode/opencode present. When the binary is older
        or signed out, those fields are ``None`` and the card falls back to the
        ledger-only view rather than inventing a number.
        """
        summary = self.fetch_summary()
        if summary is None:
            return None
        quota = self._quota_snapshot()
        base = {
            "billing": "flat",
            "metered": False,
            "summary": summary,
            "note": (
                "Flat-rate subscription — no per-token price and no allowance "
                "window. Tokens are estimated at the ACP boundary (chars/4) and "
                "spend is reported as not computable rather than a fabricated "
                "number."
            ),
        }
        if not quota:
            return base
        base.update({
            "five_hour_pct": quota.get("five_hour_pct"),
            "weekly_pct": quota.get("weekly_pct"),
            "five_hour_reset_at": quota.get("five_hour_reset_at"),
            "weekly_reset_at": quota.get("weekly_reset_at"),
            "quota_group": quota.get("group"),
            "quota_source": quota.get("source"),
            "quota_groups": quota.get("groups"),
            "quota_fetched_at": quota.get("fetched_at"),
        })
        return base

    def _quota_snapshot(self) -> Optional[dict]:
        """Run ``agy usage`` under THIS provider's identity and return the snapshot.

        Returns None when the provider is the catalogue-level instance (no
        credential identity), the binary predates the ``usage`` subcommand, or
        the call/parse fails — the caller degrades honestly.
        """
        from ..tools import agy_cli, agy_identity
        ident = self._identity()
        if not ident:
            # Catalogue-level 'gemini' owns no credential identity; nothing to read.
            return None
        tdir = agy_identity.tools_dir_for(ident)
        return agy_cli.usage_snapshot(tools_dir=tdir)

    # ── Balance (not available) ─────────────────────────────────────────────

    def supports_balance(self) -> bool:
        """A flat subscription exposes no credit balance to read."""
        return False

    def fetch_balance(self) -> Optional[dict]:
        return None

    # ── the two plugin-backed surfaces the UI needs (no api_base exists) ────

    def _identity(self) -> str:
        """The credential identity this plugin instance is bound to.

        A plugin bound to a provider NAME (gemini-sub, gemini-sub2, ... via
        ``bind_provider``) is scoped to that name's isolated agy HOME; the
        catalogue-level instance (registered as ``gemini``) has no identity and
        reports not-signed-in rather than guessing.
        """
        name = (self.provider or "").strip()
        # The catalogue-level instance serves the vendor name ("gemini"), which
        # is not a configured provider and owns no credential identity.
        return "" if name == self.provider_name else name

    def probe_connection(self) -> dict:
        """'Test connection' for a subscription: binary + token, no HTTP.

        Returns the shape the Test button already renders (``ok``/``model`` or
        ``error``), so the UI needs no special case for this provider type.
        """
        from ..tools import agy_cli, agy_identity
        ident = self._identity()
        st = agy_identity.status_for(ident) if ident else agy_cli.status().as_dict()
        if not st.get("installed"):
            return {"ok": False,
                    "error": "agy is not installed for this provider — switch the gemini plugin on, then complete the Google sign-in"}
        signed = (agy_identity.signed_in_for(ident) if ident
                  else agy_cli.signed_in())
        if not signed:
            return {"ok": False,
                    "error": "not signed in — reopen Settings → Vendor plugins and finish the Google sign-in"}
        return {"ok": True, "model": "agy (subscription, no HTTP probe)",
                "identity": ident or "shared", "version": st.get("version") or ""}

    def discover_models_local(self) -> Optional[list[dict]]:
        """The live catalog `agy models` prints under THIS provider's sign-in.

        None → the caller falls back (and for a subscription there is no
        meaningful fallback: a signed-out provider must NOT be answered from
        the plugin's static list, because that would offer models the account
        may not serve).
        """
        from ..tools import agy_identity
        ident = self._identity()
        if not ident:
            return None
        return agy_identity.models_for(ident)


# ── Auto-register ──────────────────────────────────────────────────────────
_registry = get_registry()
_registry.register(GeminiSubCostPlugin())
