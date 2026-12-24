"""Cost plugin + quick-add preset for the ChatGPT subscription provider.

A ChatGPT plan is a SIGN-IN, not an API key. The provider IS the official
``codex`` binary holding the sign-in; LCP spawns ``codex exec --json``
(``src/api/wire_codex_exec.py``) and never sees or copies a token. The plugin:

  * gives the add-provider dropdown a ``chatgpt`` entry (the dropdown is served
    from the cost-plugin registry);
  * declares the preset the form saves: ``type: chatgpt``, ``wire: codex_exec``,
    ``api_base: ""`` (by design — nothing is fetched over HTTP by LCP);
  * answers "Test connection" from the binary + sign-in, not an HTTP probe;
  * prices gpt-6.3-astra at OpenAI API Standard LIST PRICE as a usage
    VALUATION (not billed spend — the plan itself is flat-rate). Models without
    a sourced list-price row stay unpriced instead of inventing a number.

Auth mode
---------
Subscription sign-in is the shipped mode. A provider of type ``chatgpt`` may
instead be an API-key provider (``type: openai`` with a real api_base and key)
— the switch is the provider row itself, not a flag inside the binary.

Loaded only when the operator turns the ``chatgpt`` vendor plugin on in
Settings, which also provisions the codex binary
(``src/api/tools/codex_cli.py``) into the data volume.
"""

from typing import Any, Optional

from sqlalchemy import func

from ..logging_config import get_logger
from .base import CostPlugin, get_registry

logger = get_logger("lcp.cost.chatgpt_sub")

#: Models the preset pre-selects. Discovery is LIVE: ``discover_models_local``
#: asks codex's app-server (``model/list``) for the signed-in account's
#: catalogue, so this is only the snapshot used by the preset/fallback and is
#: refreshed from the live catalogue (observed 2026-12-20: gpt-6.3-astra,
#: gpt-6.2-astra, gpt-6.2-sol, gpt-6.1-terra, gpt-6.1-sol, gpt-6-astra,
#: gpt-6-sol, gpt-6-luna, gpt-5.6-luna).
_SUPPORTED_MODELS: list[str] = [
    "gpt-6.3-astra",
    "gpt-6.2-astra",
    "gpt-6.2-sol",
    "gpt-6.1-terra",
    "gpt-6.1-sol",
    "gpt-6-astra",
    "gpt-6-sol",
    "gpt-6-luna",
    "gpt-5.6-luna",
]

#: OpenAI API Standard list price per 1M tokens, USD, for a LIST-PRICE
#: VALUATION of flat-rate subscription usage (the plan bills a flat fee, not
#: tokens). Source: https://developers.openai.com/api/docs/models/gpt-6.3-astra
#: read 2026-12-24.
#:
#: Standard tier only (not Fast 2x, Batch 0.5x, regional +10%). Above 272,000
#: input tokens the LONG rates apply to the whole request. Cache-write premiums
#: ($10/$20 per 1M) are not separable here because the ledger stores cache
#: reads/misses only — the valuation is reads + uncached input + output.
#: Add a model only with a cited rate: a wrong number silently corrupts every
#: report touching it.
_PRICING: dict[str, dict[str, float]] = {
    "gpt-6.3-astra": {
        "short_cache_hit": 0.40, "short_cache_miss": 8.00, "short_output": 40.00,
        "long_cache_hit": 0.80, "long_cache_miss": 16.00, "long_output": 60.00,
        "long_context_threshold": 272_000,
    },
}


class ChatGptSubCostPlugin(CostPlugin):
    """Cost tracking + preset for a ChatGPT Plus/Pro consumer subscription."""

    @property
    def provider_name(self) -> str:
        return "chatgpt"

    def embedded_quota_markers(self) -> tuple[str, ...]:
        # Codex reports the plan's usage window as vendor prose in a failed
        # turn ("usage limit", "resets in ...") — documented here so a wording
        # change only touches this file.
        return (
            "usage limit",
            "rate limit",
            "rate_limit",
            "resets in",
            "try again in",
            "too many requests",
            "quota exceeded",
            "insufficient quota",
            "out of quota",
        )

    @property
    def preset(self) -> Optional[dict]:
        return {
            # No api_base: the binary runs locally and talks to OpenAI itself.
            "api_base": "",
            "models": self.get_supported_models(),
            "wire": "codex_exec",
            # The hard TYPE the form must select (spelled the same as the
            # gemini preset, which needed it for the same reason: an untyped
            # row took the HTTP Test path for a provider with no HTTP surface).
            "type": "chatgpt",
            # Automation is documented for codex (non-interactive mode), so a
            # chatgpt provider is NOT interactive-only by default.
            "interactive_only": False,
        }

    def get_supported_models(self) -> list[str]:
        return list(_SUPPORTED_MODELS)

    def discover_models_local(self) -> Optional[list[dict]]:
        """The live catalogue ``codex app-server`` reports for this sign-in.

        None → the caller falls back to ``get_supported_models()``; a
        signed-out provider must not be answered from the static list.
        """
        from ..tools import codex_identity
        ident = self._identity()
        if not ident:
            return None
        return codex_identity.models_for(ident)

    def get_pricing(self, model: str) -> Optional[dict]:
        """Short-context Standard list rates, or None when unsourced.

        Callers that need the actual request cost (including the long-context
        tier above 272k input tokens) must use ``calculate_cost``.
        """
        row = _PRICING.get(model)
        if row is None:
            return None
        return {
            "cache_hit": row["short_cache_hit"],
            "cache_miss": row["short_cache_miss"],
            "output": row["short_output"],
        }

    def calculate_cost(self, model: str, usage: dict) -> Optional[float]:
        """List-price VALUATION of a turn; None when the model is unsourced."""
        row = _PRICING.get(model)
        if row is None:
            return None
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        cache_hit = int(usage.get("prompt_cache_hit_tokens") or 0)
        cache_miss = int(usage.get("prompt_cache_miss_tokens")
                         or max(0, prompt_tokens - cache_hit))
        output_tokens = int(usage.get("completion_tokens") or 0)
        if prompt_tokens > row["long_context_threshold"]:
            hit_rate, miss_rate, out_rate = (
                row["long_cache_hit"], row["long_cache_miss"], row["long_output"])
        else:
            hit_rate, miss_rate, out_rate = (
                row["short_cache_hit"], row["short_cache_miss"], row["short_output"])
        return (
            (cache_hit / 1_000_000) * hit_rate
            + (cache_miss / 1_000_000) * miss_rate
            + (output_tokens / 1_000_000) * out_rate
        )

    # ── engine binding (same contract as the gemini plugin) ────────────────

    def __init__(self, engine: Any = None) -> None:
        self._engine = engine

    def set_engine(self, engine: Any) -> None:
        self._engine = engine

    # ── Usage history + summary from the gateway ledger ─────────────────────

    def _ensure_engine(self) -> Any:
        if self._engine is None:
            raise RuntimeError(
                "ChatGptSub plugin has no gateway engine — call set_engine() "
                "or pass engine= to the constructor before querying."
            )
        return self._engine

    def _gw_session(self):
        from ..models import get_session
        return get_session(self._ensure_engine())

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
            logger.warning("usage_query_failed", provider=self.provider,
                           error=str(exc))
            return []

    def fetch_summary(self) -> Optional[dict]:
        """Daily/weekly/monthly tokens + requests from the gateway DB."""
        if self._engine is None:
            return None

        from datetime import datetime, timedelta, timezone
        from ..models import Request as RequestModel

        try:
            with self._gw_session() as session:
                now = datetime.now(timezone.utc)
                thresholds: dict[str, str] = {
                    "daily": (now - timedelta(days=1)).strftime("%Y-%m-%d"),
                    "weekly": (now - timedelta(days=7)).strftime("%Y-%m-%d"),
                    "monthly": now.replace(day=1, hour=0, minute=0, second=0,
                                           microsecond=0).strftime("%Y-%m-%dT%H:%M:%S"),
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
            logger.warning("summary_query_failed", provider=self.provider,
                           error=str(exc))
            return None

    # ── Vendor quota + usage via the signed-in codex binary ─────────────────

    def _account_snapshot(self) -> Optional[dict]:
        """Run codex app-server under THIS provider's identity.

        Reads the plan's own quota windows, purchased-credit balance,
        rate-limit reset credits, and lifetime/daily token usage. Returns None
        when the provider is catalogue-level (no sign-in to read) or the binary
        cannot answer; the caller degrades to the ledger-only view.
        """
        ident = self._identity()
        if not ident:
            return None
        from ..tools import codex_identity
        return codex_identity.account_snapshot(ident)

    @staticmethod
    def _iso_from_epoch(value: Any) -> Optional[str]:
        if value is None:
            return None
        try:
            from datetime import datetime, timezone
            return datetime.fromtimestamp(int(value), timezone.utc).isoformat().replace("+00:00", "Z")
        except (TypeError, ValueError, OSError, OverflowError):
            return None

    def fetch_subscription(self) -> Optional[dict]:
        """Flat-rate snapshot: gateway ledger + live ChatGPT plan quota/usage.

        A ChatGPT subscription has no per-token price, so spend stays ``not
        computable``. The app-server's ``account/rateLimits/read`` supplies the
        real 5-hour and weekly used percentages, reset times, plan type,
        purchased-credit balance and rate-limit reset credits; ``account/usage/
        read`` supplies the vendor's lifetime tokens, peak day and streaks. When
        signed out or unavailable, only the gateway ledger is returned rather
        than inventing numbers.
        """
        summary = self.fetch_summary()
        if summary is None:
            return None
        base: dict[str, Any] = {
            "billing": "flat",
            "metered": False,
            "valuation": "OpenAI API Standard list-price valuation (gpt-6.3-astra; short/long context tier)",
            "summary": summary,
            "note": (
                "Flat-rate ChatGPT subscription — no per-token bill; per-token "
                "dollars are an OpenAI API Standard list-price valuation. Tokens "
                "here are measured at the codex turn boundary. Plan quota and "
                "vendor usage come from the signed-in codex app-server "
                "(account/rateLimits/read, account/usage/read)."
            ),
        }
        snap = self._account_snapshot()
        if not snap:
            return base

        rl_result = snap.get("rate_limits") or {}
        rl = rl_result.get("rateLimits") or {}
        primary = rl.get("primary") or {}
        secondary = rl.get("secondary") or {}
        if rl.get("planType"):
            base["plan_type"] = rl.get("planType")
        if primary.get("usedPercent") is not None:
            base["five_hour_pct"] = float(primary["usedPercent"])
            base["five_hour_reset_at"] = self._iso_from_epoch(primary.get("resetsAt"))
        if secondary.get("usedPercent") is not None:
            base["weekly_pct"] = float(secondary["usedPercent"])
            base["weekly_reset_at"] = self._iso_from_epoch(secondary.get("resetsAt"))

        credits = rl.get("credits") or {}
        if credits:
            base["credits"] = {
                "has_credits": bool(credits.get("hasCredits")),
                "unlimited": bool(credits.get("unlimited")),
                "balance": str(credits.get("balance") or "0"),
            }
        reset = rl_result.get("rateLimitResetCredits") or {}
        if reset:
            base["reset_credits_available"] = int(reset.get("availableCount") or 0)
            titles = []
            for c in (reset.get("credits") or []):
                if isinstance(c, dict) and c.get("status") == "available":
                    titles.append({
                        "title": str(c.get("title") or "Reset credit"),
                        "expires_at": self._iso_from_epoch(c.get("expiresAt")),
                    })
            if titles:
                base["reset_credits"] = titles

        usage = snap.get("usage") or {}
        use_summary = usage.get("summary") or {}
        if use_summary:
            base["vendor_usage"] = {
                "lifetime_tokens": int(use_summary.get("lifetimeTokens") or 0),
                "peak_daily_tokens": int(use_summary.get("peakDailyTokens") or 0),
                "longest_running_turn_sec": int(use_summary.get("longestRunningTurnSec") or 0),
                "current_streak_days": int(use_summary.get("currentStreakDays") or 0),
                "longest_streak_days": int(use_summary.get("longestStreakDays") or 0),
            }
        buckets = usage.get("dailyUsageBuckets") or []
        daily = []
        for b in buckets:
            if not isinstance(b, dict):
                continue
            start = b.get("startDate")
            if not start:
                continue
            try:
                daily.append({"date": str(start),
                              "tokens": int(b.get("tokens") or 0)})
            except (TypeError, ValueError):
                continue
        if daily:
            base["vendor_daily_tokens"] = daily
        base["quota_source"] = "codex app-server account/rateLimits/read + account/usage/read"
        return base

    # ── surfaces the UI needs (no api_base exists) ─────────────────────────

    def supports_balance(self) -> bool:
        """A flat subscription exposes no credit balance to read."""
        return False

    def fetch_balance(self) -> Optional[dict]:
        return None

    def _identity(self) -> str:
        """Provider NAME this instance is bound to ("" = catalogue-level)."""
        name = (self.provider or "").strip()
        if not name:
            return ""
        if name != self.provider_name:
            return name
        # A configured provider may be named exactly like the vendor
        # ("chatgpt"): the registry's vendor-keyed entry then serves it because
        # add_bound cannot take the key. Tell that apart from the bare
        # catalogue entry by the credential home — created when the provider
        # row is saved, absent for a catalogue-only instance.
        try:
            from ..tools import codex_identity
            if codex_identity.home_for(name).exists():
                return name
        except Exception:  # noqa: BLE001 — unreadable home is catalogue-level
            pass
        return ""

    def probe_connection(self) -> dict:
        """'Test connection' for a subscription: binary + sign-in, no HTTP."""
        from ..tools import codex_cli, codex_identity

        ident = self._identity()
        st = codex_cli.status().as_dict()
        if not st.get("installed"):
            return {
                "ok": False,
                "error": ("codex is not installed — switch the chatgpt vendor "
                          "plugin on in Settings, then complete the ChatGPT "
                          "sign-in for this provider"),
            }
        if not ident:
            # Catalogue-level probe (no provider row bound): the download is
            # there, but sign-in is per provider — do not claim a sign-in that
            # was never verified.
            return {
                "ok": False,
                "error": ("sign-in is per provider — save the chatgpt provider "
                          "row, then Test from its card"),
                "installed": True,
                "version": st.get("version") or "",
            }
        st = codex_identity.status_for(ident)
        signed = codex_identity.signed_in(ident, force=True)
        if not signed:
            return {
                "ok": False,
                "error": ("not signed in — start the device sign-in for this "
                          "provider and approve it in a browser"),
            }
        return {
            "ok": True,
            "model": "codex (subscription, no HTTP probe)",
            "identity": ident or "shared",
            "version": st.get("version") or "",
        }


# ── Auto-register ──────────────────────────────────────────────────────────
_registry = get_registry()
_registry.register(ChatGptSubCostPlugin())
