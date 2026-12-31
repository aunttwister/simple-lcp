# AGENTS.md — rules for working in this repository

This file exists because coding agents (Codex, Cursor, Copilot, Gemini CLI, Jules, Amp) auto-read
`AGENTS.md` and nothing else, so the working rules have to live at this exact filename. A human
wants `README.md`; someone deploying or operating LCP wants `DEPLOY.md`.

**Deployment, setup and operations are in `DEPLOY.md`** — command sequences, the two compose
shapes, the mount table, and every failure mode with its fix. Read it before touching a
deployment. **Setting up LCP for an owner?** Follow `docs/AGENT_SETUP_GUIDE.md`. Architecture and
Smart Routing details live in `docs/ARCHITECTURE.md` and `docs/SMART_ROUTING.md`.

What is here: how to change the code without breaking it, and the facts about this system that are
expensive to rediscover.

---

## What this software is

A self-hosted gateway between an AI client and model providers. A client calls
`POST /<profile>/v1/chat/completions`; the gateway picks the provider and model, applies the
profile's tool policy and spending rules, and records the result. One container, one port, one
SQLite file — no Postgres, no Redis, no cloud dependency.

The unit of configuration is the **profile**, not the user. A profile owns a provider/model pool, a
routing mode, a tool policy and a budget.

Do not add a service to the dependency graph without a reason that survives the question "why can
this not be a table in the SQLite file we already have?"

---

## The suite is the contract

`[VERIFIED]` `pytest` runs with skips depending on optional `lancedb`/`node` availability; latest local run: **3,922 passed, 30 skipped, 15 integration deselected**.

```bash
python3 -m pytest -x -q              # the loop you iterate in
python3 -m pytest                    # before proposing anything
python3 -m pytest -m integration     # tests needing a running server
```

- A behaviour change without a test is not done. A test that asserts the old behaviour is a
  contradiction to resolve, not a test to delete.
- Do not pin collection counts or route-table sizes as assertions — the suite has been broken twice
  by tests that pinned a count which a legitimate change then moved. Assert the property, not the
  cardinality.
- `python scripts/config-parity.py --seed` validates seeded config against the same rule a live
  deployment runs. CI runs it. Run it before proposing a config change.
- Migrations are Alembic. Do not reuse a revision id; after adding one, `alembic heads` must print
  exactly one head.

---

## Commits

`type(scope): what changed and why the change is correct`, where the why names the measurement.
`fix: bug` is not a commit message here. If you cannot state the measurement, you have not verified
the fix — say so in the body rather than implying it.

---

## A UI change is not verified by a test

The pages are server-rendered HTML plus inline JS. A passing unit test says the handler returned a
string. Exercise the rendered route as a logged-in admin and confirm 200 with content. There is no
client-side framework to hide behind — if the route 302s, the page does not exist.

`[VERIFIED]` the six primary pages a logged-in admin gets 200 on: `/`, `/traffic`, `/spend`,
`/profiles` (plus `/profiles/<name>`), `/providers`, `/settings`. Legacy URLs (`/activity`,
`/conversations`, `/in-progress`, `/logs`, `/usage`, `/alerts`, `/models`, `/routing-definitions`,
`/work/cron`, `/work/config`) are kept as 302 redirects so old bookmarks land somewhere true. A new
nav link means a new route and a line in the watchdog that checks these.

---

## Facts that are expensive to rediscover

- **`LCP_ADMIN_TOKEN` unset ⇒ the process refuses to start.** Not a warning. The reasoning is in
  `DEPLOY.md` §2 — do not "fix" it by defaulting a token.
- **`environment:` beats `env_file:` in Compose.** Interpolating a secret into `environment:` makes
  it empty rather than passing it through. An empty `LCP_SECRET_KEY` makes every stored provider
  credential undecryptable. Secrets belong in `env_file` only.
- **Provider `api_base` URLs are SSRF-checked; private ranges are refused by default.** Any feature
  that fetches an operator-supplied URL goes through the same guard. Do not add one that skips it.
- **Three of the six `LCP_HOST_*` mounts have zero readers.** The work tree, shared skills and cron
  spool are reserved after the CUR-222 surface cut. See the mount table in `DEPLOY.md` §4 before
  assuming a page has data behind it.
- **`LCP_PROFILES_DIR` is mounted read-only, deliberately.** A dashboard showing what agents did
  must not be able to change what was recorded. If a feature needs to write there, the feature is
  wrong.
- **OIDC is per-instance, not per-app.** One client per instance; a client whose only callback is
  the sibling's bounces the browser to the sibling after the passkey hop, and the app's own logs
  will not show it. `.env` must not carry OIDC values.
- **State is `/app/data` and nothing else.** `costs.db`, `tiktoken_cache/`, `avatars/`, possibly
  `.lcp_secret_key`. `/opt/lcp-modules` is a rebuildable cache. This matters for any backup,
  snapshot or migration feature.
- **A page that renders empty is usually an empty estate, not a bug.** Check the mount before
  opening a ticket.

---

## What not to do

- Do not add a second writer to the SQLite file. One process, one database.
- Do not make the admin surface reachable without auth for convenience. `LCP_ALLOW_ANONYMOUS_ADMIN`
  exists for throwaway containers and must never appear in a compose file that ships.
- Do not remove the `required: false` on the OIDC env files. Without it, `docker compose` aborts
  before reading the compose file, and no README instruction can recover from it.
- Do not commit a real host path, token, or estate layout. `host-paths.env` and `.env.prod-oidc`
  are gitignored for that reason; the tracked compose files take every path from the environment.
