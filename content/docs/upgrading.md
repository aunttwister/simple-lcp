# Upgrading and rollback

## Before upgrading

Take an online SQLite backup first. Do not copy a live `costs.db` file without its
WAL; the SQLite backup API produces a consistent snapshot:

```bash
# Docker quickstart (service name: lcp)
docker compose -f docker-compose.quickstart.yml exec lcp python3 -c \
  "import sqlite3; s=sqlite3.connect('/app/data/costs.db'); d=sqlite3.connect('/app/data/costs.db.pre-upgrade.bak'); s.backup(d); d.close(); s.close()"

# Native install (use your COST_DB path)
python3 -c "import sqlite3; s=sqlite3.connect('data/costs.db'); d=sqlite3.connect('data/costs.db.pre-upgrade.bak'); s.backup(d); d.close(); s.close()"
```

Also keep `LCP_SECRET_KEY` and the data directory (SQLite database, `tiktoken_cache/`,
`avatars/`, `tools/` and optional `.lcp_secret_key`). That is the entire state.

## Applying the upgrade

```bash
git pull
docker compose -f docker-compose.quickstart.yml up -d --build
```

`up -d --build` rebuilds and recreates in place; `down` is not required and adds
avoidable downtime. The container command runs `alembic upgrade head` on start
before the gateway boots. The current migrations converge on a single head:
`046` (`routing_decisions` Auto Intent v2 observability).

Migration history relevant to upgrades:

- **042** is one-way: it drops 26 retired benchmark/MDM/ratings/user tables and
  generalizes `provider_types`. There is no downgrade; rollback means restoring
  the pre-upgrade backup. Profiles using retired routing modes fall back to
  `static`.
- **043** adds indexes on `requests`.
- **044** adds provider scope to `budgets`, key attribution on `requests`, and
  budget `unit`/`window`/`last_spend_pct` columns. No backfill: pre-044 requests
  have NULL `api_key_id`, so key-scoped lifetime totals start at the cut.
- **045** is data-only: it materialises existing key `spend_limit` values as
  key-scoped budget rows.
- **046** adds nullable Auto Intent v2 classification/selection columns to
  `routing_decisions`.

Conversation payload tables (`conv_payloads`, `conv_payload_refs`) are created
idempotently by the application at startup; they are not an Alembic migration.

## Native installs

Native `python -m src.main` calls `Base.metadata.create_all` and the conversation
store setup. It creates missing tables but does not run Alembic and does not add
columns to existing tables. For an existing native database that needs schema
changes, run Alembic against the same database file (note `alembic.ini` defaults
to `sqlite:///./data/costs.db`, not `COST_DB`) or recreate/restore the database.
A fresh database first created by native boot has no `alembic_version`; do not run
`alembic upgrade head` blindly against it.

## Rollback from a failed cut

- Restore the pre-upgrade SQLite backup (stop the process, replace the database or
  restore the volume snapshot, keep the matching `LCP_SECRET_KEY`).
- For the container path, `up -d --build` with the previous checkout/image is the
  rollback lever; do not run `docker compose down -v`.
- Migrations 043-046 have downgrade functions, but 042 is irreversible. Always
  retain the pre-upgrade backup rather than relying on `alembic downgrade`.

## Conversation storage modes

`LCP_CONVERSATION_STORAGE` defaults to `legacy`. Switching to `dual` writes both
inline fields and compressed refs; switching to `compressed` stops writing inline
`content`, `tool_calls` and `reasoning` and reads them from compressed payloads.
Before downgrading away from compressed reads, ensure every compressed row has
inline copies restored with `scripts/conv_payloads.py --db PATH hydrate`, verify
with `verify`, and keep a backup. See
[Harness-agnostic conversation capture](docs-conversations.html) for the modes and
maintenance commands.
