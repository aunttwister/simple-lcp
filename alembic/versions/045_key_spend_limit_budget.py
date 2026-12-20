"""Materialise key-level spend_limit as a key-scoped Budget row (data-only backfill).

``api_keys.spend_limit`` was a promise with no enforcement behind it: the request path
only evaluates ``budgets`` rows, and key creation never wrote one. New keys now get the
row in the same transaction (key_manager.create_key); this migration backfills keys
created before the fix.

No schema change. Only rows where ``spend_limit > 0`` and no budget already points at
the key are inserted, so a re-run or a hand-made budget is left alone.

Revision ID: 045
Revises: 044
"""
from __future__ import annotations

from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

revision: str = "045"
down_revision: str = "044"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    now = datetime.now(timezone.utc).isoformat()
    rows = bind.execute(sa.text(
        "SELECT id, key_prefix, spend_limit FROM api_keys WHERE spend_limit IS NOT NULL AND spend_limit > 0"
    )).fetchall()
    for key_id, key_prefix, limit in rows:
        existing = bind.execute(sa.text(
            "SELECT 1 FROM budgets WHERE key_id = :k LIMIT 1"
        ), {"k": key_id}).first()
        if existing:
            continue
        bind.execute(sa.text(
            "INSERT INTO budgets (name, key_id, profile, provider, amount, current_spend, "
            "last_spend_pct, unit, window, period, threshold_pct, action, status, created_at) "
            "VALUES (:name, :k, NULL, NULL, :amt, 0, 0, 'usd', NULL, 'total', '80', 'block', 'active', :now)"
        ), {
            "name": f"Key {key_prefix} spend cap",
            "k": key_id,
            "amt": float(limit),
            "now": now,
        })


def downgrade() -> None:
    # Only rows matching the shape this migration inserts; operator-made budgets for a
    # key (arbitrary name) are left in place.
    op.get_bind().execute(sa.text(
        "DELETE FROM budgets WHERE key_id IS NOT NULL AND name LIKE 'Key % spend cap' "
        "AND period = 'total' AND unit = 'usd' AND action = 'block'"
    ))
