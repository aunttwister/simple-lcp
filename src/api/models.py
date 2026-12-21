"""SQLAlchemy models for the LCP gateway."""

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .logging_config import get_logger

logger = get_logger("lcp.models")


class Base(DeclarativeBase):
    pass


# ── Phase 1-3 tables (already live in production) ──────────────────────────

class Request(Base):
    """Per-request cost tracking."""
    __tablename__ = "requests"

    id = Column(Integer, primary_key=True, autoincrement=True)
    timestamp = Column(String, nullable=False)
    profile = Column(String, nullable=False, default="unknown")
    model = Column(String, nullable=False)
    provider = Column(String, nullable=False)
    prompt_tokens = Column(Integer, default=0)
    completion_tokens = Column(Integer, default=0)
    cache_hit_tokens = Column(Integer, default=0)
    cache_miss_tokens = Column(Integer, default=0)
    cost = Column(Float, default=0.0)
    latency_ms = Column(Integer, default=0)
    success = Column(Integer, default=1)  # 1=success, 0=failure
    error_type = Column(String, nullable=True)
    error_detail = Column(Text, nullable=True)  # full traceback or error message
    tools_blocked = Column(String, nullable=True)  # comma-separated list

    # ── CUR-270 model identity (alembic 026) ────────────────────────────────
    # What actually served this request, as distinct from what we asked for. Stamped
    # best-effort by ``model_identity.stamp`` at write time and NULL when it cannot be
    # determined — never guessed. ``registry_version`` says which registry answered, so a
    # row is reproducible after the registry changes.
    deployment_id = Column(Integer, nullable=True)
    release_id = Column(Integer, nullable=True)
    registry_version = Column(Integer, nullable=True)

    # ── Agent provenance (alembic 027) ──────────────────────────────────────
    # WHO drove the request, as the caller declared it. The profile routes are shared, so
    # without this an agent turn and a person using the same profile are one row shape.
    #   agent_generated: 1 = declared agent, 0 = declared not, NULL = said nothing.
    #   Three states on purpose — "unknown" must not be counted as a person.
    #   agent_identity : the caller's own name for itself, exactly as sent (free text; it
    #   arrives from the wire, so it can never fail the request it describes).
    agent_generated = Column(Integer, nullable=True)
    agent_identity = Column(String, nullable=True)

    # ── API key attribution (alembic 044) ───────────────────────────────────
    # WHICH virtual key carried this request. Added so a key-scoped budget can be
    # measured from the ledger like every other scope; before this, key spend was a
    # counter that could not honour its own period. NULL on rows written before 044
    # and on unauthenticated calls — a key budget's lifetime total therefore starts
    # at the migration, which is stated in the API docs rather than backfilled from
    # a guess.
    api_key_id = Column(Integer, nullable=True)


# ── API Key Management ────────────────────────────────────────────────────

class ApiKey(Base):
    """Virtual API keys for authentication and spend tracking."""
    __tablename__ = "api_keys"

    id = Column(Integer, primary_key=True, autoincrement=True)
    key_hash = Column(String, unique=True, nullable=False)
    key_prefix = Column(String, nullable=False)  # first 8 chars for display
    name = Column(String, nullable=False)
    allowed_profiles = Column(String, nullable=True)  # comma-separated or null=all
    spend_limit = Column(Float, default=0.0)  # 0 = unlimited
    total_spend = Column(Float, default=0.0)
    status = Column(String, default="active")  # active, revoked
    created_at = Column(String, nullable=False, default=lambda: datetime.now(timezone.utc).isoformat())
    last_used_at = Column(String, nullable=True)
    expires_at = Column(String, nullable=True)
    revoked_at = Column(String, nullable=True)
    metadata_tags = Column(String, nullable=True)  # JSON string


class ProviderCredential(Base):
    """Encrypted API key for an upstream provider, managed via the UI.

    The raw key is encrypted with Fernet (see src.api.crypto) using the master
    key from ``LCP_SECRET_KEY`` (or the on-disk fallback). Only ciphertext is
    stored here — the gateway config only ever references the env var name.
    """
    __tablename__ = "provider_credentials"

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String, unique=True, nullable=False, index=True)
    encrypted_key = Column(Text, nullable=False)  # Fernet token (ciphertext)
    created_at = Column(String, nullable=False, default=lambda: datetime.now(timezone.utc).isoformat())
    updated_at = Column(String, nullable=False, default=lambda: datetime.now(timezone.utc).isoformat())


#: Well-known provider types surfaced in the UI and vendor plugins. Any valid
#: lowercase slug (e.g. ``groq``, ``mistral``, ``fireworks``) is also accepted
#: by the store and database.
PROVIDER_TYPES = (
    "openai",
    "anthropic",
    "deepseek",
    "openrouter",
    "google",
    "ollama",
    "vllm",
    "local",
    "opencode",
    "commandcode",
    "custom",
)


class ProviderType(Base):
    """Declared provider type per configured provider (alembic 029, generalized in 042)."""
    __tablename__ = "provider_types"
    __table_args__ = (
        CheckConstraint(
            "length(trim(type)) > 0",
            name="ck_provider_types_type",
        ),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String, unique=True, nullable=False, index=True)
    type = Column(String, nullable=False)
    created_at = Column(String, nullable=False, default=lambda: datetime.now(timezone.utc).isoformat())
    updated_at = Column(String, nullable=False, default=lambda: datetime.now(timezone.utc).isoformat())


class Budget(Base):
    """A spending cap, scoped to a profile, an API key, a provider, or any combination.

    ``provider`` (alembic 044) is the newest axis and the reason the model is
    documented here: a chain spans providers, so a provider-scoped budget is
    enforced per CHAIN STEP (the step is skipped and the chain falls over) rather
    than against the whole request, which would silence the profile. ``profile``
    and ``key_id`` budgets keep their original meaning — they block the request
    before routing.

    ``current_spend`` is NO LONGER READ. Spend is derived from ``requests`` over
    the budget's window (see :mod:`src.api.budget_scope`), because a counter that
    only ever increments could not honour ``period`` and left an exceeded budget
    blocking for ever. The column is retained, and written with the derived value,
    so an old dashboard or a DB reader cannot mistake a stale number for a live
    one.
    """

    __tablename__ = "budgets"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String, nullable=False)
    key_id = Column(Integer, ForeignKey("api_keys.id"), nullable=True)  # null = global/profile budget
    profile = Column(String, nullable=True)  # null = all profiles
    provider = Column(String, nullable=True)  # null = all providers; else per-step gate
    amount = Column(Float, nullable=False)  # budget cap in USD
    current_spend = Column(Float, default=0.0)  # derived cache — never the source of truth
    # Last observed percentage, kept ONLY to detect a threshold CROSSING (alerts fire
    # on the transition, not on every request above the line). It is not spend and is
    # never compared against the cap.
    last_spend_pct = Column(Float, default=0.0)
    # What the cap is expressed in: 'usd' (per-token billing, ledger-measured) or
    # 'pct' (a share of the vendor's own allowance window, vendor-measured).
    unit = Column(String, default="usd")
    # For unit='pct': which allowance window — five_hour, daily, weekly, monthly.
    # Same vocabulary as alert_thresholds.WINDOWS and the plugins' <window>_pct fields.
    window = Column(String, nullable=True)
    period = Column(String, default="monthly")  # 'usd' only: monthly (UTC month), total
    threshold_pct = Column(String, default="80")  # comma-separated alert thresholds
    action = Column(String, default="log")  # log, block (hard stop)
    status = Column(String, default="active")  # active, paused; 'exceeded' is derived
    created_at = Column(String, nullable=False, default=lambda: datetime.now(timezone.utc).isoformat())
    last_alert_at = Column(String, nullable=True)


# ── Alerting ────────────────────────────────────────────────────────────────

class Alert(Base):
    """Persisted alert for webhook notifications and UI history."""
    __tablename__ = "alerts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    timestamp = Column(String, nullable=False, default=lambda: datetime.now(timezone.utc).isoformat())
    dedup_key = Column(String, nullable=False, index=True)
    rule = Column(String, nullable=False)
    severity = Column(String, nullable=False)  # info, warning, critical
    title = Column(String, nullable=False)
    message = Column(Text, nullable=False)
    metadata_json = Column(Text, nullable=True)  # JSON blob
    status = Column(String, default="firing")  # firing, resolved
    acknowledged = Column(Integer, default=0)
    acknowledged_at = Column(String, nullable=True)
    resolved_at = Column(String, nullable=True)


# ── Provider Health / Failover Tracking ────────────────────────────────────

class FailoverEvent(Base):
    """Records a chain fallback: provider A failed → provider B took over."""
    __tablename__ = "failover_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    timestamp = Column(String, nullable=False, default=lambda: datetime.now(timezone.utc).isoformat())
    profile = Column(String, nullable=False)
    from_provider = Column(String, nullable=False)
    to_provider = Column(String, nullable=False)
    reason = Column(String, nullable=False)  # error_type from the failing provider
    error_message = Column(Text, nullable=True)
    request_id = Column(Integer, ForeignKey("requests.id"), nullable=True)


class ProviderHealth(Base):
    """Persisted circuit-breaker health for a (provider, base_url, profile).

    The in-memory circuit breaker writes through to this table on every
    mutation (``record_success`` / ``record_failure`` / ``reset`` /
    ``force_status``) and reloads it at boot via ``attach_engine``, so live
    provider health — status, failure counts, cooldown timers, manual
    overrides — survives a restart/redeploy instead of resetting to healthy.

    ``tripped_until`` is epoch seconds (so a persisted cooldown stays correct
    across restarts); ``updated_at`` is an ISO timestamp for diagnostics.
    """
    __tablename__ = "provider_health"
    __table_args__ = (
        UniqueConstraint("provider", "base_url", "profile", name="uq_provider_health_key"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String, nullable=False, index=True)
    base_url = Column(String, nullable=False)
    profile = Column(String, nullable=False)
    status = Column(String, nullable=False, default="healthy")  # healthy | degraded | dead
    consecutive_failures = Column(Integer, nullable=False, default=0)
    last_failure = Column(String, nullable=True)  # ISO timestamp
    last_failure_reason = Column(Text, nullable=True)
    last_success = Column(String, nullable=True)  # ISO timestamp
    tripped_until = Column(Float, nullable=True)  # epoch seconds; None = not tripped / indefinite
    manual_override = Column(String, nullable=True)  # None | 'degraded' | 'dead'
    updated_at = Column(String, nullable=False, default=lambda: datetime.now(timezone.utc).isoformat())


class Setting(Base):
    """Admin-configurable key/value settings (e.g. cost-cache TTL).

    Values are stored as strings (like the rest of the schema); typed
    accessors live in src.api.cost_cache.SettingsStore.
    """
    __tablename__ = "settings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    key = Column(String, unique=True, nullable=False, index=True)  # e.g. cost_cache_ttl_minutes
    value = Column(Text, nullable=False)
    updated_at = Column(String, nullable=False, default=lambda: datetime.now(timezone.utc).isoformat())


class CostPluginCacheEntry(Base):
    """Cached cost-plugin scrape results (subscriptions, balances).

    The background refresher writes live-scraped data here; the HTTP
    endpoints read ONLY from this table so a frontend request never
    triggers (or blocks on) a live scrape. ``stale_error`` is set when the
    last refresh failed and we are serving the previous payload.
    """
    __tablename__ = "cost_plugin_cache"
    __table_args__ = (
        UniqueConstraint("provider", "kind", name="uq_cost_plugin_cache_provider_kind"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String, nullable=False, index=True)
    kind = Column(String, nullable=False, index=True)  # subscription | balance
    payload_json = Column(Text, nullable=False)
    fetched_at = Column(String, nullable=False, default=lambda: datetime.now(timezone.utc).isoformat())
    stale_error = Column(Text, nullable=True)


class RoutingDecision(Base):
    """Persisted dynamic-routing decision (survives restarts/rebuilds).

    One row per ``select_step`` decision so the Recent-routing-decisions view
    on the Providers → Routing tab is auditable across restarts.
    """
    __tablename__ = "routing_decisions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    ts = Column(String, nullable=False, default=lambda: datetime.now(timezone.utc).isoformat(), index=True)
    profile = Column(String, nullable=False, index=True)
    task = Column(String, nullable=False)
    policy = Column(String, nullable=False)
    action = Column(String, nullable=False)  # prefer | reorder | keep_default | explore | below_min_score
    provider = Column(String, nullable=True)
    model = Column(String, nullable=True)
    score = Column(Float, nullable=True)
    rules_json = Column(Text, nullable=True)   # JSON array of fired rule descriptions
    from_provider = Column(String, nullable=True)
    from_model = Column(String, nullable=True)
    note = Column(Text, nullable=True)

    # ── Classification rationale (routing observability) ────────────────────
    path = Column(String, nullable=True)   # which stage won: keyword:<task> | semantic |
                                           #   agentic_prompt | tool_count | token_count |
                                           #   casual | default
    keyword = Column(String, nullable=True)   # exact TASK_SIGNALS keyword that matched
    intent_text = Column(Text, nullable=True)   # the "newest genuine user instruction" classified
    semantic_json = Column(Text, nullable=True)  # top-5 (task, score) JSON, or None
    min_score = Column(Float, nullable=True)  # semantic gate applied (plugins.router.min_score)
    sem_available = Column(Boolean, nullable=True)  # embedder was up when classified
    # §9 L4 — the one replayable row: {layer, rule_id, intent, margin, scores,
    # balances, from, to, reason}. Replaying it reproduces the winner (M4).
    l4_json = Column(Text, nullable=True)

    # ── CUR-270 model identity (alembic 026) ────────────────────────────────
    # The resolved identity of each side of a reorder, so "the model changed" is a model
    # change and not a spelling variant. `provider`/`model` stay the raw recorded strings.
    from_deployment_id = Column(Integer, nullable=True)
    to_deployment_id = Column(Integer, nullable=True)
    registry_version = Column(Integer, nullable=True)

    # ── Auto Intent v2 observability (alembic 046) ──────────────────────────
    # classification_* describes the cached UNDERSTANDING (what the request meant and
    # what the classifier cost); selection_* / excluded_* describe what governance and
    # selection then did. Kept apart because the first is cacheable and the second is
    # never. served_* is written after a step answers, so "selected deepseek, served
    # local-sparks" is visible as a failover rather than inferred from timestamps.
    classification_source = Column(String, nullable=True)   # classifier|cache|coalesced|skipped|error|shadow
    confidence = Column(Float, nullable=True)               # top-1 fraction
    margin = Column(Float, nullable=True)                   # top-1 minus top-2
    classification_latency_ms = Column(Integer, nullable=True)
    classifier_backend = Column(String, nullable=True)
    classifier_provider = Column(String, nullable=True)
    classifier_model = Column(String, nullable=True)
    classifier_cost_usd = Column(Float, nullable=True)
    selection_reason = Column(String, nullable=True)
    excluded_json = Column(Text, nullable=True)
    agent_role = Column(String, nullable=True)
    served_provider = Column(String, nullable=True)
    served_model = Column(String, nullable=True)
    served_after_fallback = Column(Boolean, nullable=True)

    # ── Label space (alembic 041) ───────────────────────────────────────────
    # Which label space decided this row, and where the request landed in it. Under
    # Arena routing the board IS the intent, and it is not derivable from `task`
    # afterwards: the task taxonomy and the board label space are different
    # vocabularies, and a historical pick has to be explainable by the label space that
    # was in force when it was made.
    base_intent = Column(String, nullable=True)   # assigned label (board under Arena)
    arena_board = Column(String, nullable=True)   # the board walked, when Arena decided

    # ── Dynamic per-user taxonomy (alembic 028) ─────────────────────────────
    # Which taxonomy (label space) produced this decision. Recorded because a decision logged under
    # one label space is otherwise indistinguishable from the same decision under another, so the
    # historical log could not be re-interpreted honestly - and a taxonomy may only be `active` if
    # it carries a grade whose negative control passed.
    taxonomy_id = Column(Text, nullable=True)
    taxonomy_version = Column(Integer, nullable=True)
    # No transcript capture here. `conversation_json` used to hold a trimmed copy of the request
    # messages: 101 MB of a 139 MB DB (73%), all of it duplicating what the harness's own session
    # stores already hold. The text that drove the decision is in `intent_text` above, and the
    # conversation key is `conversation_id`. Stripped in simplify-lcp M7 (alembic 022).


class AuditLog(Base):
    """Control-plane change history (created natively on clean boot as well as via Alembic)."""
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    timestamp = Column(String, nullable=False)
    user_id = Column(Integer, nullable=True)
    team_id = Column(Integer, nullable=True)
    action = Column(String, nullable=False)
    detail = Column(Text, nullable=True)
    ip_address = Column(String, nullable=True)


# ── Engine + session factory ───────────────────────────────────────────────

def get_engine(db_path: str):
    """Create a SQLAlchemy engine with WAL mode for SQLite.

    Besides WAL, four pragmas matter for a DB that is 8 GB with 189k request
    rows and is read by several endpoint threads at once:

    * ``cache_size`` — the default is 2000 pages (2 MB). Every UI query is a
      range scan over a timestamp index; a 2 MB page cache means the index
      pages are evicted between queries. 64 MB keeps them resident.
    * ``mmap_size`` — lets SQLite read pages through a mapping instead of
      read() syscalls, which removes a copy per page.
    * ``temp_store=MEMORY`` — the grouped/ordered aggregates used by the
      provider-health and usage endpoints otherwise spill to a temp file.
    * ``synchronous=NORMAL`` — safe under WAL (a power loss can lose the last
      transaction, not corrupt the DB) and skips an fsync per commit. Cost
      recording commits on every request, so this is on the hot path.
    * ``busy_timeout`` — a concurrent writer retries for 5 s instead of
      raising "database is locked" immediately.
    """
    engine = create_engine(f"sqlite:///{db_path}", echo=False)
    # Enable WAL mode on connect
    from sqlalchemy import event

    @event.listens_for(engine, "connect")
    def set_wal(dbapi_connection, connection_record):
        dbapi_connection.execute("PRAGMA journal_mode=WAL")
        dbapi_connection.execute("PRAGMA synchronous=NORMAL")
        dbapi_connection.execute("PRAGMA cache_size=-65536")      # 64 MB
        dbapi_connection.execute("PRAGMA mmap_size=268435456")    # 256 MB
        dbapi_connection.execute("PRAGMA temp_store=MEMORY")
        dbapi_connection.execute("PRAGMA busy_timeout=5000")

    return engine


def get_session(engine) -> Session:
    """Create a new session."""
    SessionLocal = sessionmaker(bind=engine)
    return SessionLocal()
