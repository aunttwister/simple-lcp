"""routing_decisions: Auto Intent v2 classification + selection observability (alembic 046)

One row per routing decision already existed; Auto Intent v2 asks it to answer two
questions it could not: WHAT did the classifier understand (proposed label, full
ranking confidence/margin, latency, backend, cost, whether the row came from the
request-scoped cache) and WHAT did governance let it do (why a step was excluded, why
this provider won, whether the provider that served is the one that was selected).

Additive and nullable on purpose: rows written before this migration keep meaning, and
an absent value reads as "not recorded" rather than as a default that would look like a
classification ("classifier" or 0.0 would both be lies about a v1 row).

Kill-switch columns (shadow / selection_reason) are plain text; the reader tolerates
unknown values so a future override reason does not require a migration.

Revision ID: 046
Revises: 045
"""
from alembic import op
import sqlalchemy as sa

revision = "046"
down_revision = "045"
branch_labels = None
depends_on = None

_TABLE = "routing_decisions"

# (column, sqlite type)
_COLUMNS = (
    # ── classification (cached understanding, never a decision) ─────────────
    ("classification_source", "VARCHAR"),   # classifier | cache | coalesced | skipped | error | shadow
    ("confidence", "FLOAT"),                # top-1 fraction from the full ranking
    ("margin", "FLOAT"),                    # top-1 minus top-2, before the gate
    ("classification_latency_ms", "INTEGER"),
    ("classifier_backend", "VARCHAR"),      # chat_completion | embedding | decision_model
    ("classifier_provider", "VARCHAR"),
    ("classifier_model", "VARCHAR"),
    ("classifier_cost_usd", "FLOAT"),
    # ── governance + selection ──────────────────────────────────────────────
    ("selection_reason", "VARCHAR"),        # rule_prefer | intent_map | tier_map | margin_gate | static_head | shadow | ...
    ("excluded_json", "TEXT"),              # [{provider, model, reason, detail}] governance exclusions
    ("agent_role", "VARCHAR"),              # trusted X-LCP-Agent-Role hint (never a permission)
    # ── served side (written by the pipeline once a step answers) ───────────
    ("served_provider", "VARCHAR"),
    ("served_model", "VARCHAR"),
    ("served_after_fallback", "BOOLEAN"),
)


def _raw_sqlite(conn) -> bool:
    try:
        import sqlite3
        return isinstance(conn, sqlite3.Connection)
    except Exception:  # noqa: BLE001
        return False


def _execute(conn, sql, params=()):
    if _raw_sqlite(conn):
        return conn.execute(sql, params)
    return conn.execute(sa.text(sql), params)


def _existing(conn) -> set:
    rows = _execute(conn, f"PRAGMA table_info({_TABLE})").fetchall()
    return {r[1] for r in rows}


def upgrade(conn=None):
    """Add the columns. Idempotent: an upgrade may be retried after a crash."""
    conn = conn or op.get_bind()
    if not _existing(conn):
        # Fresh database: create_all builds the table from the model with all columns.
        return
    have = _existing(conn)
    for col, sqltype in _COLUMNS:
        if col not in have:
            _execute(conn, f"ALTER TABLE {_TABLE} ADD COLUMN {col} {sqltype}")


def downgrade(conn=None):
    conn = conn or op.get_bind()
    have = _existing(conn)
    for col, _ in _COLUMNS:
        if col in have:
            _execute(conn, f"ALTER TABLE {_TABLE} DROP COLUMN {col}")
