# DEPLOY.md — deploying and operating LCP

Every command marked `[VERIFIED]` was executed against a clean copy of this repository and its
output checked. Anything unmarked is expected but unmeasured — treat it as a hypothesis and verify
before relying on it.

If you are an AI agent rather than a person, read `AGENTS.md` (rules for modifying code) and
`docs/AGENT_SETUP_GUIDE.md` (step-by-step playbook for provisioning `simple-lcp` for your owner).

---

## 0. What this software is

LCP is a self-hosted gateway between an AI client and one or more model providers. A client calls
a **profile-scoped** endpoint — `POST /<profile>/v1/chat/completions` — and the gateway decides
which provider and model serve that request, applies the profile's tool permissions and spending
rules, and records what happened. No cloud dependency, no Postgres, no Redis: one container, one
port, one SQLite file.

The unit of configuration is the **profile**, not the user. A profile owns a provider/model pool, a
routing mode, a tool policy and a budget. Clients are pointed at a profile by changing a base URL.

---

## 1. Pick the deployment shape before running anything

Two deployment shapes ship here and they are **not** interchangeable. The first `docker compose up`
fails differently depending on which you pick. (`docker-compose.staging.yml` is a third file — the
maintainers' staging line — and is not a shape for a new install.)

| | `docker-compose.quickstart.yml` | `docker-compose.yml` |
|---|---|---|
| for | one machine, evaluation, single user | an existing on-disk agent estate |
| storage | two named Docker volumes | host bind mounts you must create |
| host paths needed | **none** | six required `LCP_HOST_*` variables |
| failure if you pick wrong | — | `required variable LCP_HOST_DATA_DIR is missing a value` |

**If the task says "deploy LCP" without naming an estate, use `docker-compose.quickstart.yml`.**
It is the only one that works with nothing but Docker installed.

---

## 2. Standalone deployment — the exact sequence

`[VERIFIED]` end to end on a clean copy of this tree.

```bash
git clone https://github.com/aunttwister/simple-lcp.git
cd simple-lcp

cp .env.example .env
```

Set **both** required values in `.env`. Generate them; do not invent them:

```bash
python3 -c "import secrets; print(secrets.token_hex(32))"      # -> LCP_ADMIN_TOKEN
python3 -c "import secrets; print(secrets.token_urlsafe(32))"  # -> LCP_SECRET_KEY
```

Then:

```bash
docker compose -f docker-compose.quickstart.yml up -d
docker compose -f docker-compose.quickstart.yml ps     # expect: Up (healthy)
curl -s http://localhost:8734/health                    # expect: {"status": "ok", ...}
```

`[VERIFIED]` `/health` returns 200 with a body shaped
`{"status": "ok", "profiles": [...], "providers": {}}`. It is deliberately unauthenticated so
healthchecks and load balancers can read it; it discloses profile names and provider health and
nothing else. `/metrics` (Prometheus text) is unauthenticated for the same reason.

Check for the healthy state rather than the running state: the container reports `starting` for
roughly 20 seconds while migrations run, then `healthy`.

### Do not skip the two required values

`[VERIFIED]` With `LCP_ADMIN_TOKEN` unset, the container starts and then restart-loops:

```
startup_refused  reason=admin_auth_unconfigured
LCP_ADMIN_TOKEN is not set. The LCP admin surface would be open to anyone who can
reach the port, so the process refuses to start.
```

This is intentional. Do not work around it with `LCP_ALLOW_ANONYMOUS_ADMIN=1` on anything but a
throwaway local container — that variable publishes the entire admin surface (provider
credentials, spend, every stored key) to anyone who can reach the port.

`[VERIFIED]` With `LCP_SECRET_KEY` unset, a key is generated at `/app/data/.lcp_secret_key` inside
the volume. The container runs. But that key both encrypts the stored provider credentials and
derives the admin session-cookie signing key, so losing it means every stored credential must be
re-entered and every session is invalidated.

### Native Python / `systemd --user` (zero Docker)

`[VERIFIED]` `src/main.py` initializes/ensures the SQLite schema natively on boot (~37 ms
startup; 17 tables on a fresh database, including the conversation payload tables) so you can run
`simple-lcp` directly on a Linux workstation, mini-PC, or Omarchy desktop without Docker. Native
boot does **not** run Alembic and does not alter existing tables; see §7 for migration handling.

```bash
python3 -m venv ~/.local/share/simple-lcp/venv
~/.local/share/simple-lcp/venv/bin/pip install .
mkdir -p ~/.local/share/simple-lcp/data ~/.config/simple-lcp

# Write secrets to ~/.config/simple-lcp/env (chmod 600):
#   COST_DB=/home/<user>/.local/share/simple-lcp/data/costs.db
#   LISTEN_PORT=8734
#   LCP_ADMIN_TOKEN=<64-hex>
#   LCP_SECRET_KEY=<urlsafe-32>
set -a; source ~/.config/simple-lcp/env; set +a
~/.local/share/simple-lcp/venv/bin/python -m src.main
```

See `docs/AGENT_SETUP_GUIDE.md` §2 for a ready-to-use `systemd --user` service unit and §4 for
Quickshell / Waybar polling via `GET /api/status/bar`.

### Log in

`http://localhost:8734/admin`, and enter the `LCP_ADMIN_TOKEN` value. There is no username field
and no default password. `[VERIFIED]` a successful login sets an `lcp_admin` cookie and redirects
to `/`, after which all six primary pages (`/`, `/traffic`, `/spend`, `/profiles`, `/providers`,
`/settings`) return 200.

---

## 3. First request

The gateway is useless until a provider and a profile exist. There is no config file: settings live
in the database (`settings` table) and are seeded on first boot from `SEED_CONFIG` in
`src/api/config.py`.

1. **Add a provider** — Providers → Add: name, `api_base` (the OpenAI-compatible base URL), the
   models it serves, and its API key. The key is encrypted with `LCP_SECRET_KEY` and stored in
   `provider_credentials`; the API never returns it in plaintext.
2. **Test it.** The Test button issues a real request. A 4xx here is provider-side (key, model
   name, base URL), not a gateway fault.
3. **Point a profile at it** — Profiles → the profile → pool: the ordered `(provider, model)`
   steps. The order is the static fallback order.
4. **Issue a key** — Profiles → API keys. `[VERIFIED]` the proxy surface authenticates by API key
   only; an admin cookie does not authorize a completions request.

```bash
curl http://localhost:8734/YOURPROFILE/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer lcp-..." \
  -d '{"model": "YOUR-MODEL", "messages": [{"role":"user","content":"Hello"}], "max_tokens": 50}'
```

### If the provider is a local model server

`[VERIFIED]` A provider `api_base` pointing into a private range is **refused by default**:

```
{"error": "api_base not allowed: destination '192.168.1.10' resolves to non-public address 192.168.1.10"}
```

Provider test and discovery fetch a URL the operator types in, so an unrestricted gateway would be
a request-forgery proxy into the local network. Allow-list the one CIDR the model server lives on:

```
LCP_SSRF_ALLOWLIST=192.168.1.0/24
```

Never `0.0.0.0/0`. Inside a container `localhost` is the container itself — use the host's LAN
address or `host.docker.internal` where that resolves.

### Admin SSO (OIDC)

Configured per **instance**, not per app — a shared `.env` would leak the prod redirect into
staging and bounce logins to the wrong instance. Copy `.env.oidc.example` to the name the compose
file reads and fill in all five values:

```bash
cp .env.oidc.example .env.prod-oidc      # docker-compose.yml
cp .env.oidc.example .env.staging-oidc   # docker-compose.staging.yml
```

Both target files are gitignored and marked `required: false`, so an absent file is a normal,
working state. All five values must be set together: a partial block refuses to start with "OIDC
is partially configured" rather than half-working, because a half-configured identity provider is
how people lock themselves out. The local admin token keeps working as break-glass.

---

## 4. Estate deployment

Only when an existing on-disk estate (task tree, harness profiles, cron spool) should be readable
from the dashboard.

```bash
cat > host-paths.env <<'EOF'
LCP_HOST_DATA_DIR=/srv/lcp/data
LCP_HOST_MODULES_DIR=/srv/lcp/modules
LCP_HOST_WORK_TREE=/srv/agent-estate/tasks
LCP_HOST_PROFILES_DIR=/srv/agent-estate/profiles
LCP_HOST_SHARED_SKILLS=/srv/agent-estate/skills
LCP_HOST_CRON_OPS_DIR=/srv/lcp/cron-ops
EOF
docker compose --env-file host-paths.env up -d --build
```

Why these are required rather than defaulted: `[VERIFIED]` omitting the file produces
`required variable LCP_HOST_DATA_DIR is missing a value`. A default would mount an empty directory
and the pages would render "no data", which is indistinguishable from a genuinely empty estate.

**Which mounts are actually read today — do not assume all six are load-bearing.**

| variable | mount target | readers in `src/` | notes |
|---|---|---|---|
| `LCP_HOST_DATA_DIR` | `/app/data` | 6 | the real state: SQLite, tiktoken cache, avatars, optional fallback secret key |
| `LCP_HOST_MODULES_DIR` | `/opt/lcp-modules` | 5 | optional-module install target |
| `LCP_HOST_PROFILES_DIR` | `/app/profiles` | 2 | read via `LCP_PROFILES_DIR`; the Profiles page |
| `LCP_HOST_WORK_TREE` | `/app/work-tree` | **0** | reserved; the Work surface was cut (CUR-222) |
| `LCP_HOST_SHARED_SKILLS` | `/root/hermes-work/shared-skills` | **0** | reserved; nothing links to it any more |
| `LCP_HOST_CRON_OPS_DIR` | `/app/cron-ops` | **0** | reserved; the Cron tab redirects to `/profiles` |

`[VERIFIED]` by grep over `src/` for each mount target: three of the six have zero readers. They
are harmless to create empty — set them to any directory — but do not build a feature on the
assumption that the work tree or cron spool is consumed. `/work/cron` and `/work/config`
`[VERIFIED]` both 302 to `/profiles`.

**Mount semantics that must not be relaxed:**

- `LCP_HOST_PROFILES_DIR` is mounted **read-only**. The property enforced is structural: a
  dashboard showing what agents did must not be able to change what was recorded. Do not add `:rw`
  to make a feature work; fix the feature.
- The shared-skills mount, when used, must be at the *same absolute path* on host and container,
  because a profile's `skills/` may be a symlink to it. A different path leaves the link dangling.

---

## 5. Terraform / Ansible / Kubernetes

There is no Helm chart and no Terraform module in this repo. If asked to produce one, encode these
facts rather than inventing:

- **One container, one port.** `8734/tcp` inside.
- **No fixed container name.** `docker-compose.quickstart.yml` deliberately omits
  `container_name`, because a fixed name forbids a second instance on the same host. `-p <name>`
  or `COMPOSE_PROJECT_NAME` is how you run more than one.
- **State is one directory:** `/app/data`, holding `costs.db` (SQLite), `tiktoken_cache/`,
  `avatars/`, `tools/`, and possibly `.lcp_secret_key`. Back that up; nothing else is state.
  `/opt/lcp-modules` is a cache — safe to lose, expensive to rebuild.
- **Startup runs migrations (container):** the image command is
  `alembic upgrade head && python3 -m src.main`, so every start applies pending migrations. Do not
  add a separate migration job unless you also stop the app migrating, or two replicas race one
  SQLite file. Native `python -m src.main` creates missing tables with SQLAlchemy/create_all and
  does not run Alembic.
- **`replicas: 1`.** SQLite plus local caches means two replicas are two datasets. More than one
  instance requires separate volumes, separate admin tokens, and no shared spend totals.
- **Probes:** liveness `GET /health` (unauthenticated, expects 200). Readiness: the same, plus the
  container reporting `healthy`.
- **Secrets** come from the environment/secret store: `LCP_ADMIN_TOKEN`, `LCP_SECRET_KEY`,
  `LCP_EVIDENCE_SIGNING_KEY` if evidence export is used. `LCP_SECRET_KEY` must be stable across
  restarts.
- **Optional build args:** `WITH_MEMORY=1` (LanceDB + fastembed for per-profile semantic memory).
  Leave `0` unless needed. Smart Routing uses your configured upstream/local provider model and
  needs no extra image dependencies.

---

## 6. Failure modes in the order you will meet them

| symptom | cause | fix |
|---|---|---|
| `required variable LCP_HOST_DATA_DIR is missing a value` | used `docker-compose.yml` without `host-paths.env` | use the quickstart file, or create the six paths |
| `env file .env.prod-oidc not found` | compose file lacking `required: false` | this tree marks both OIDC files optional; on an older checkout, `touch` the file |
| `env file .env not found` | `.env` not created | `cp .env.example .env` |
| restart loop, `startup_refused admin_auth_unconfigured` | `LCP_ADMIN_TOKEN` unset | set it in `.env`, never in `environment:` |
| dashboard 401s or bounces to login after login succeeded | `LCP_SECRET_KEY` changed (session key is derived from it) | keep the key stable; re-login |
| stored provider credentials stopped working | `LCP_SECRET_KEY` changed or `data/.lcp_secret_key` lost | re-enter the keys; there is no recovery |
| `api_base not allowed: … non-public address` | SSRF guard refuses private ranges | set `LCP_SSRF_ALLOWLIST` to the one CIDR needed |
| `LCP-5030` + `Retry-After` | every provider in the profile is at its own `max_streams` ceiling (admission is per provider, not per profile — the preferred old knob `LCP_MAX_STREAMS_PER_PROFILE` was removed) | raise the ceiling on the capped `max_streams` providers, add a free step to the profile chain, or let the wait budget fall over earlier |
| a request that is too large for every model in the profile silently walks the whole chain, every hop returns `400 context_length_exceeded`, and it surfaces as a misleading `LCP-3001`/`LCP-3002` ("all providers failed"/"unsupported response_format or reasoning_effort") | the context pre-flight only warned (`context_near_limit` + `X-LCP-Context-Warning`) instead of rejecting, so an over-window body was forwarded to every hop, wasted the whole failover chain, and hid the real cause (the request was too big for any model) from the client | the request now fails fast with `LCP-4003` (`413 RequestTooLargeError`) **before** walking the chain — unless the chain holds an *available* trim-capable ACP lane (e.g. a Gemini subscription), which shrinks the body to `AGY_PROMPT_BYTE_LIMIT` and serves it (warn-only). If you see `LCP-4003`, the client must compact/truncate the conversation or use a longer-context profile |
| an agent answers as if earlier turns never happened, with a `200` and no error anywhere | the conversation exceeded the ACP wire's 191,587-byte prompt ceiling, so `fit_prompt` dropped older messages and sent a reduced prompt. Until CUR-408 the fact existed only as an `agy_prompt_trimmed` log line plus a `lcp_agy` key in the response body that **nothing in the gateway read** — a reduced answer was indistinguishable from a complete one | the wire now appends to `warning_sink`, so the client gets **`X-LCP-Context-Warning`** ("provider X trimmed this conversation: N older message(s) dropped …"). If you see it, compact deliberately: the model did not see those turns. Also check `supports_vision` on ACP models — the ACP prompt is a plain string, so image parts are dropped before agy sees them |
| an over-window request still returns `LCP-3001` (`502`) even though `LCP-4003` was supposed to catch it | the fail-fast above only fires when **no** lane can trim. A chain that *does* hold a trim lane falls through to the normal walk — and if that lane is itself drained (e.g. a Gemini subscription at 100 %), every HTTP hop answers `context_length_exceeded` and the request ended as "all providers failed", telling the client to retry a body that can never fit | the end of the chain now makes the same verdict: when every provider that returned a **verdict on the body** refused on size, the answer is `LCP-4003` (`413`), not `502`. Providers that failed for their own reasons (drained funding, auth, breaker open) do not count as verdicts on the body, so they cannot mask it. Diagnose from `chain_summary_size_check` (`attempted` / `rejected` / `size_refusals`) in the logs: if `size_refusals == rejected`, the request really was too big everywhere it was tried |
| `max_output_tokens` looks wrong or absent for a model on the `agy_acp` wire | that wire sends no output-ceiling parameter; agy decides when to stop, so the value is `null` (not a control the caller has). It is display-only and never enforced | nothing to fix — `null` is the measurement. A positive number here would be an invented placeholder (CUR-408) |
| a page renders empty | empty estate, not a bug | check the mount table in §4 |
| write to `/app/work-tree` fails | mounted read-only by design | there is no writable work path; the cron spool was removed |
| `invalid LCP_CONVERSATION_STORAGE mode` | storage mode is not `legacy`, `dual` or `compressed` | set a valid value in `.env` and restart |
| transcript read fails with a payload/corruption error | missing/corrupt compressed payload, orphan ref or inline/ref mismatch | stop writes, restore from backup or run `scripts/conv_payloads.py --db PATH verify`; never delete payload blobs |
| `database is locked` bursts under write load | SQLite write contention | raise `LCP_DB_WRITE_RETRIES` (default 5, max 20) or `LCP_DB_WRITE_BACKOFF_MS` (default 200, capped 5000 ms); request accounting retries bounded with backoff |
| conversation not grouped across requests | client sends no supported session header/body key, or headerless history has no unique anchor | send a supported session header (e.g. `x-session-id`, `x-opencode-session`) or body `session_id`; see `content/docs/conversations.md` |
| conversation turn missing with a normal response | capture is fail-open and skips system messages and ephemeral side-channel turns | check logs for `capture_failed`; the request itself is not failed by capture |

---

## 7. Operating it

- **Config is data, not files.** UI edits persist in the `settings` table and survive restarts.
  There is no `gateway.yaml` and no hot reload; settings are read per request, so a UI edit takes
  effect immediately, but a value pinned into `environment:` at container creation does not.
- **Backup** is a copy of the data directory. Use the SQLite online backup API
  (`sqlite3 costs.db ".backup /tmp/x.db"`, or Python `sqlite3.Connection.backup` when the sqlite3
  CLI is not installed); `cp` of a live SQLite file can miss the WAL and capture a torn write.
  The container does not install the `sqlite3` CLI, so use `python3` inside the container for a
  quickstart volume, e.g.
  `docker compose -f docker-compose.quickstart.yml exec lcp python3 -c "import sqlite3; s=sqlite3.connect('/app/data/costs.db'); d=sqlite3.connect('/app/data/costs.db.pre-upgrade.bak'); s.backup(d); d.close(); s.close()"`.
- **Conversation storage modes:** `LCP_CONVERSATION_STORAGE=legacy|dual|compressed` (default
  `legacy`). `dual` writes inline fields plus compressed refs and verifies they decode equal;
  `compressed` writes zstd payloads into `conv_payloads`/`conv_payload_refs` and leaves inline
  `content`/`tool_calls`/`reasoning` NULL. Reads verify codec, sizes, digest and UTF-8 and raise on
  corruption. Before downgrading from `compressed`, run
  `scripts/conv_payloads.py --db PATH hydrate` (and `verify`), or keep the pre-change backup. The
  payload tables are created idempotently at boot, not by an Alembic migration. Maintenance CLI:
  `scripts/conv_payloads.py --db PATH {backfill|verify|reclaim|hydrate}` (bounded; `--max-batches 0`
  runs to completion, default one batch and prints `next_after`).
- **Do not run `docker compose down -v`** on a deployment you want to keep — `-v` deletes the
  volumes, which is the entire database.
- **Upgrading:** Take an online backup first (see **Backup** above; the quickstart volume has no
  host path until you copy the backup out), then `git pull && docker compose -f … up -d --build`.
  The container command runs `alembic upgrade head` on start; the single current head is `046`.
  Relevant migrations: `042` is one-way (drops 26 retired benchmark/MDM/ratings/user tables and
  generalizes `provider_types`) — keep the pre-upgrade backup for rollback; `043` indexes
  `requests`; `044` adds provider/key budget scope and request key attribution (no backfill);
  `045` materialises key `spend_limit` rows; `046` adds Auto Intent v2 decision columns.
  Profiles that used retired routing modes fall back to `static`. For a native install,
  `python -m src.main` does not run Alembic and create_all does not alter existing tables; run
  Alembic against the actual database (note `alembic.ini` targets `sqlite:///./data/costs.db`, not
  `COST_DB`) or restore/recreate. A fresh DB created by native boot has no `alembic_version`, so do
  not run `alembic upgrade head` blindly on it.
- **Rebuilding does not require `down`.** `up -d --build` recreates in place; on a deployment that
  is also serving your own inference, `down` is the difference between a few seconds and an outage.

### Cutting a commit into production: `cut_prod.py`

`up -d --build` is the mechanism; `cut_prod.py` is the wrapper that decides whether the new container
is actually the thing you meant to ship, and puts the old one back when it is not. It is worth using
when the deployment you are cutting is the one your own agent traffic runs through, because a broken
recreate takes the tooling that would fix it down with it.

```bash
# rehearsal: every gate plus a build, no recreate, no traffic change. This is the default.
./cut_prod.py --target HEAD --marker src/api/refusal.py=is_queueable

# a real cut: add --go
./cut_prod.py --target HEAD \
    --marker src/api/refusal.py=is_queueable \
    --probe ./probe.py --go
```

It asserts, in this order: clean tree → tree at `--target` → a rollback tag that actually resolves to
the running image → the build produced a *new* image → health 200 → the **running** container's image
id matches that build (§14d: compose can recreate from a stale tag) → the required bind mount is the
production directory (§14f: `/health` cannot see a wrong database) → the shipped bytes contain your
`--marker` tokens → `--probe` exits 0 → a real completion comes back through the gateway. Any failure
after the recreate retags the pre-cut image and recreates back, then records the verdict in
`.cut/CUT-RECEIPT.json`.

Three things it deliberately does NOT do, each of which cost a rolled-back deploy once: `docker stop`
or `down` (build first, recreate in place), pass a probe through `python3 -c` (multi-line programs get
mangled — probes are piped on stdin), or trust a rollback tag it did not create itself.

The base commit is read from the **running image**, not from a constant in the script, so a cut aimed
at a tree that has already moved is refused rather than deploying one thing and recording another.
`--record-dir` defaults to `<repo>/.cut/`, which is gitignored: the receipt is a local record, not
something to publish.

---

## 8. Licence

AGPL-3.0 (`LICENSE`). You may run it, modify it and offer it as a service; if you offer a
*modified* version as a network service you must offer its users the corresponding source.
