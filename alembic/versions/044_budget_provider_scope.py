"""Give a budget a provider axis and the ledger a key axis, so spend is READ not counted.

A budget could bound a profile or an API key. Neither is the thing that spends money
on a paid vendor: a chain spans providers, so Gemini is one step of five, and capping
the profile to bound Gemini silenced DeepSeek too.

``budgets.provider`` adds the axis that matches the expense. NULL keeps every existing
row's meaning exactly as it was.

``requests.api_key_id`` is the second half: key-scoped budgets previously lived on a
counter, which is why they could not honour ``period`` (nothing ever reset it) and why
an exceeded budget blocked for ever. With the key stamped on the request row, every
budget scope — provider, profile, key — is the same question asked of one ledger, and
"monthly" resets by the calendar rather than by a job.

No backfill. Rows written before this migration have NULL ``api_key_id``, so a
key-scoped budget with ``period='total'`` starts counting at the cut. Inventing history
would mean guessing which key carried old traffic, and a wrong number in a spend page
is worse than an honestly empty one.

Revision ID: 044
Revises: 043
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "044"
down_revision: str = "043"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("budgets", sa.Column("provider", sa.String(), nullable=True))
    # Threshold crossings need to know the previous level. Spend itself is never stored
    # any more, so this holds the last OBSERVED percentage only.
    op.add_column("budgets", sa.Column("last_spend_pct", sa.Float(), nullable=True,
                                       server_default="0"))
    # What the cap means: dollars of real spend, or a share of the vendor's own
    # allowance window. Existing rows are all dollar caps.
    op.add_column("budgets", sa.Column("unit", sa.String(), nullable=True,
                                       server_default="usd"))
    op.add_column("budgets", sa.Column("window", sa.String(), nullable=True))
    # Every provider lookup is "budgets for THIS provider", so it leads the index.
    op.create_index("ix_budgets_provider", "budgets", ["provider"], unique=False)

    op.add_column("requests", sa.Column("api_key_id", sa.Integer(), nullable=True))
    # Windowed spend for one key: (api_key_id, timestamp) answers it in one range
    # scan, matching the shape 043 gave the profile and provider axes.
    op.create_index(
        "ix_requests_api_key_id_timestamp", "requests", ["api_key_id", "timestamp"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_requests_api_key_id_timestamp", table_name="requests")
    with op.batch_alter_table("requests") as batch:
        batch.drop_column("api_key_id")
    op.drop_index("ix_budgets_provider", table_name="budgets")
    with op.batch_alter_table("budgets") as batch:
        batch.drop_column("window")
        batch.drop_column("unit")
        batch.drop_column("last_spend_pct")
        batch.drop_column("provider")
