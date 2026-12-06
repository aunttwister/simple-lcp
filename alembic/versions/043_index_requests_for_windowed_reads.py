"""Index ``requests`` for the windowed reads the UI makes on every page load.

``requests`` had NO index other than its primary key, at 189k rows on the live
box. Every provider-health, usage-stats, spend and traffic query filters on a
timestamp window and/or a provider+profile pair, so each one full-scanned the
table:

* ``/api/providers/health`` ran ~7 such scans per provider/profile pair
  (~140 statements) and measured 2.64 s.
* ``/api/usage/stats`` scans once per provider per range change.

Three composite indexes cover the shapes actually issued:

* ``(provider, profile, timestamp)`` — health uptime/failure breakdown, usage
  stats per provider, failure drill-downs.
* ``(profile, timestamp)`` — profile-level spend/series (the leading column is
  ``profile`` when the provider is not constrained).
* ``(timestamp)`` — global windows: daily summary rebuilds, alert windows,
  "everything since T" exports.

Revision ID: 043
Revises: 042
"""
from __future__ import annotations

from alembic import op

revision: str = "043"
down_revision: str = "042"
branch_labels = None
depends_on = None

_INDEXES = (
    ("ix_requests_provider_profile_ts", "requests", ["provider", "profile", "timestamp"]),
    ("ix_requests_provider_ts", "requests", ["provider", "timestamp"]),
    ("ix_requests_profile_ts", "requests", ["profile", "timestamp"]),
    ("ix_requests_ts", "requests", ["timestamp"]),
)


def upgrade() -> None:
    for name, table, cols in _INDEXES:
        op.create_index(name, table, cols, unique=False)


def downgrade() -> None:
    for name, table, _cols in _INDEXES:
        op.drop_index(name, table_name=table)
