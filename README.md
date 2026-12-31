# simple-lcp

**Governance for agents.** Every agent gets its own key, its own provider chain and
fallback order, its own hard spend cap, its own tool rules — and a full audit trail.
Self-hosted, one container, one port, SQLite: no cloud dependency, no Postgres, no Redis.

[![License](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/)
[![CI](https://github.com/aunttwister/simple-lcp/actions/workflows/ci.yml/badge.svg)](https://github.com/aunttwister/simple-lcp/actions/workflows/ci.yml)

---

## Contents

- [What it is](#what-it-is)
- [Does it stop a runaway agent?](#does-it-stop-a-runaway-agent)
- [The profile is the unit of configuration](#the-profile-is-the-unit-of-configuration)
- [Pages](#pages)
- [UI tour](#ui-tour)
- [How a request is handled](#how-a-request-is-handled)
- [Routing](#routing)
- [Model capabilities](#model-capabilities)
- [Optional modules](#optional-modules)
- [Clients](#clients)
- [Quick start](#quick-start)
- [Configuration](#configuration)
- [Tests](#tests)
- [Documentation](#documentation)
- [License](#license)

---

## What it is

simple-lcp sits between your clients and your LLM providers. A client calls a **profile-scoped**
endpoint — `POST /<profile>/v1/chat/completions`, `GET /<profile>/v1/models` — and the control plane
decides which provider and model serve the request, applies that profile's tool permissions and
spending rules, and records what happened.

Everything in the app is either **that**, or a view over what happened.

## Does it stop a runaway agent?

Yes, and it proves it. `tests/governance/rogue_agent_matrix.py` runs a 10-scenario
pass/fail table against a disposable demo instance with kill-switch provider stubs.
The shipped result (full table, evidence, and how to run it in
[docs/GOVERNANCE-EVIDENCE.md](docs/GOVERNANCE-EVIDENCE.md)):

| threat | the control plane does |
|---|---|
| key blows its spend cap | blocks at **429** once spend crosses the key's cap |
| profile blows its budget | blocks at **429** on the profile budget |
| leaked / revoked key | **401** on every use |
| key used outside its profiles | **403** — `allowed_profiles` is a hard gate |
| agent calls a forbidden tool | tool is **stripped before it reaches the provider** |
| profile set to deny-all | **no tool** reaches the provider |
| provider goes down | request **fails over** to the next chain step |
| every provider down | **502**, fail closed — no hang, no fabricated answer |
| who changed what | every key/budget change lands in the **audit log** |
| who spent it | each request row carries **agent identity + key id** |

The table was 10/10 pass on the fixed build. The one row that was **failing**
before the fix — the key-level spend cap silently ignored — is reproduced in the
evidence doc, because the point of the table is to show the failures too.

## The profile is the unit of configuration

| field | meaning |
|---|---|
| `chain` | the ordered `(provider, model)` steps this profile may use — the order is the static fallback order |
| `routing` | `static` (walk this chain in order) or `dynamic` (let the router score it); absent means inherit the gateway switch. See [Routing](#routing) |
| routing mode | the Smart Routing mode for this profile — `static`, `auto_tier` (request-scoped effort classification), or `auto_intent` (request-scoped ranked user-defined intents). Set on **Chain & Routing** |
| `breaker` | circuit-breaker thresholds applied to this profile's own pool |
| `forbidden_tools` | per-profile tool policy, applied on the request path (a list drops named tools; `null` denies every tool) |
| `budget` / `alerts` | per-profile and global spend caps and webhook alerts |
| `modules` | optional components enabled for this profile |

## Pages

The navigation is six entity-first pages grouped under **Observe** and **Configure**. Every one of them returns 200 for a logged-in admin.

| page | what it shows |
|---|---|
| **Overview** (`/`) | request, cost, token and latency summary across profiles |
| **Traffic** (`/traffic`) | live in-flight streams, conversations, request logs, routing decisions, and evidence export |
| **Spend & Alerts** (`/spend`) | provider spend, balances, scrape cache, budgets, and alerts |
| **Profiles** (`/profiles`) | profile directory and per-profile detail (`Chain & Routing`, `Tools & Budget`, `API Keys`) |
| **Providers** (`/providers`) | upstream endpoints & credentials, live health & failovers, and model capability flags |
| **Settings** (`/settings`) | global Smart Routing classifier, gateway runtime settings, and conversation titling |

Legacy URLs (`/activity`, `/conversations`, `/in-progress`, `/logs`, `/usage`, `/alerts`, `/models`, `/routing-definitions`, `/work/*`) are kept as 302 redirects so old bookmarks land somewhere true. A compact JSON summary is also available at `GET /api/status/bar` for desktop status bars (e.g. Quickshell / Waybar).

## UI tour

Six pages: three under **Observe** (what happened) and three under **Configure** (what will happen).
Every page below is captured from a synthetic demo estate — providers `atlas` / `mercury` /
`local-engine`, profiles `chat` / `batch` / `research`, ~8k requests — so no real account, host, key
or conversation appears in any image.

The pill in the top-right of every page (`2 dead · 0 active`) is the live breaker roll-up and links
straight to **Providers → Health & Failovers**.

### Overview — `/`

The one page you open when you have not opened anything else. It answers "what did this cost, what
did it serve, and is anything on fire" for a chosen **period** (7 / 14 / 30 / 90 days, all time).

![Overview](docs/screenshots/01-overview.png)

- **KPI cards** — *Usage value* split into metered / subscription-valued / local, so a vendor
  invoice and a self-hosted engine never get silently added together; *Requests* with the share
  served off the primary step (how much failover is actually happening) and the error count;
  *Cache hit ratio* in hit/miss tokens; *Generated* vs *prompt* tokens.
- **Providers** — healthy/dead counts for the whole estate.
- **Budgets** — one card per budget with utilisation, spend against cap, and the breach action.
- **Trends** — two charts (usage value, tokens) with an **Aggregate / Per profile / Per model**
  toggle, so the same 14 days can be read three ways.
- **Cost breakdown** (right drawer) — the billing-model table (metered, subscription at list
  price, local at zero), then the same money split by provider and by profile. This is the drawer
  that answers "which of my agents is burning the money".

### Traffic — `/traffic`

Everything that crossed the gateway, in four tabs.

#### Live & Conversations

![Traffic — Live & Conversations](docs/screenshots/02-traffic-conversations.png)

- **In flight** — live stat cards (calls, profiles, providers, longest running) and one row per
  call currently open: elapsed, profile, provider, model, conversation, prompt tokens, tools, mode.
  Streams appear the moment the gateway starts them and leave when the reply finishes; the empty
  state says so rather than showing a spinner.
- **History** — one row per captured conversation: title, profile, model, message count, last
  activity, with a profile filter, free-text search (name, id or model — pressing `/` focuses it) and sort.
  Clicking a row opens the transcript drawer: the messages in order, the conversation's metadata
  (profile, model, live vs ended, messages, tool calls, user/assistant turn split) and filter chips
  for **Chat / All / User / Assistant / Tools**, so tool traffic can be hidden without losing the
  thread. **Pop out** moves it to its own window; **Clear** deletes the captured record.

#### Requests

![Traffic — Requests](docs/screenshots/03-traffic-requests.png)

The raw ledger, one row per gateway call: when, profile, model, provider, tokens, cost, latency,
status, and the conversation it belongs to. Filter by profile; sort by newest, oldest, costliest,
most tokens or slowest — the five questions an operator actually asks of a request log.
Paginated (20/50/100) with the total in the header.

#### Routing log

![Traffic — Routing log](docs/screenshots/04-traffic-routing.png)

One row per *routing decision*, not per request: profile, task, policy, action, provider, model,
score and the note explaining it. `route` / `keep` / `skip` are distinguishable at a glance — the
log shows the reasoning ("step skipped: circuit breaker dead", "kept the existing provider: prompt
cache would be lost on a switch") rather than just the outcome.

#### Audit & Evidence

![Traffic — Audit & Evidence](docs/screenshots/05-traffic-evidence.png)

- **Export** — builds a signed, hash-chained pack of every agent action, routing decision, failover
  and refusal, signed with the estate's Ed25519 key, verifiable offline with
  `tools/verify_evidence_pack.py`. Message content is never included. Download the pack (`.tar.gz`)
  or the public key (`.pem`) for a third party to verify without your database.
- **Change history** — every control-plane mutation, newest first, with credentials redacted by the
  server.

### Spend & Alerts — `/spend`

Three tabs: what you spent, what you allowed, what fired.

#### Usage & Balances

![Spend & Alerts — Usage & Balances](docs/screenshots/06-spend-usage.png)

- **Provider sub-tabs** — the cache-config panel plus one tab per provider, each labelled with the
  vendor family its `type` maps to. Metered vendors show a prepaid balance; subscription vendors are
  valued at list price instead.
- **Range** — 7 / 30 days, this month, last month, or an explicit date range.
- **KPIs** — available balance, total spent via API (topped up vs granted), cache hit rate, and
  cache savings in dollars — the last one being the money the prompt cache actually saved.
- **Daily spend sparkline and bar chart**, then **by model** and **by profile** tables with share
  bars, so a spike can be attributed to a model or an agent without leaving the page.

#### Budgets

![Spend & Alerts — Budgets](docs/screenshots/07-spend-budgets.png)

Create a budget against one profile, provider, key or globally: name, cap in USD, period (monthly
or lifetime), allowance-window unit/window options where applicable, breach action — **Log & Alert**
or **Block (HTTP 429)** — and the alert thresholds as percentages.
Budgets are checked pre-flight, before the call is forwarded, which is why *Block* is a hard stop
and not a warning. The table below shows each budget's utilisation, spend against cap, action and
status. The same cap is editable from the profile's own Tools & Budget tab; it is one number in one
place, shown twice.

#### Alerts & Thresholds

![Spend & Alerts — Alerts & Thresholds](docs/screenshots/08-spend-alerts.png)

- **Credit and allowance thresholds** (collapsible) — the floors the provider watch applies, per
  provider and window.
- **Filters** — severity (info / warning / critical), status (all / active / resolved), and rule type
  (budget / provider / breaker / spike).
- **Table** — time, severity, rule, title, status, acknowledged, with **Ack** per row. Breaker alerts
  are what a dead provider looks like from here.

### Profiles — `/profiles`

The directory, and the place the "one endpoint per agent" idea becomes visible.

![Profiles](docs/screenshots/09-profiles.png)

Each card is one profile: its description, routing mode, model chain in fallback order, a 30-day
spend sparkline with peak/day, the endpoint to copy (`/chat/v1/chat/completions`), and its budget
utilisation. **Configure** opens the profile's three tabs.

#### Chain & Routing

![Profile — Chain & Routing](docs/screenshots/10-profile-routing.png)

- **Routing mode** — three cards, one per mode: **Static** (strict top-to-bottom order, fail on
  error), **Auto Tier** (a request-scoped classifier labels the effort `trivial` / `standard` / `complex`
  and maps it onto the pool), and **Auto Intent** (the classifier ranks the request against the
  profile's own intents and routes to the winning intent's model). Auto Intent exposes the intent
  map, the default intent used when classification fails, the margin gate, and a **Recommended
  rules** panel: fresh classifications aggregate per intent, and one click turns a recurring winner
  into a deterministic prefer-rule. Proposals are never applied on their own.
- **Ordered model pool** — the fallback chain as a table, with move up/down and remove, and an
  add-step form listing the models each provider declares. Order is priority; everything below the
  active step is failover.
- **Deterministic rules** (collapsed, with a count) — explicit prefer/block overrides on top of the
  pool.
- **Recent routing decisions** (collapsed, with a count) — this profile's slice of the routing log,
  so a change can be checked against what actually happened.

#### Tools & Budget

![Profile — Tools & Budget](docs/screenshots/11-profile-policy.png)

- **Profile settings & access** — whether the profile requires a virtual key (`Open (no key)` vs
  key-required), the endpoint path it answers on, and its short description.
- **Monthly budget** — the cap for this profile, the breach action, and the alert thresholds. Same
  numbers as the Spend page; this is the profile's own view of them.
- **Tool firewall** — tools listed here are stripped from every request on the gateway path before
  it reaches any provider, with quick-add buttons for the built-in tool names. This is the per-agent
  permission boundary: a batch job that cannot call `write_file` or `terminal` is enforced here, not
  asked for in a system prompt.

#### API Keys

![Profile — API Keys](docs/screenshots/12-profile-keys.png)

Virtual keys that may call this profile. **Create Key** takes a name, the allowed profiles (none
selected means every profile), a spend limit and an optional expiry; the secret is shown once at
creation. The table shows prefix, allowed profiles, budget, limit, status and date, with rotate and
revoke per row, so a leaked key is one click from dead.

Per-key spend limits are enforced as key-scoped budgets: creating or rotating a key creates a
matching budget row (migration 045 backfills existing keys), and a key over its limit is subject to
the configured **Block (HTTP 429)** action. Key-scoped budgets are visible in the budget table and
can be managed there alongside profile-, provider- and global-scoped budgets.

### Providers — `/providers`

Where the upstreams live, whether they are alive, and what they can actually do.

#### Endpoints

![Providers — Endpoints](docs/screenshots/13-providers-endpoints.png)

- **Add provider** with a **quick-add preset** (deepseek, opencode, llamacpp, commandcode, anthropic,
  gemini, gemini_api) that fills the base URL and vendor family; you supply the key and pick models.
- **Provider form** — name, type (vendor family, which decides which usage/cost panel applies),
  base URL, API key (encrypted at rest; blank keeps the stored one), **max concurrent streams** (a
  real ceiling waits within the relay's bounded wait budget before failing over; when every
  chain step is exhausted the request returns 503), **silence timeout** in seconds (a local
  cold start and a cloud API need different values), and the selected models. **Test connection**
  and **Discover models** read the endpoint's own catalogue; a new provider needs one successful
  test before it can be saved.
- **Table** — name, type (marked *inferred* when it was derived from the name rather than declared),
  base URL, whether a key is stored, and the model count with the first two model ids.

#### Health & Failovers

![Providers — Health & Failovers](docs/screenshots/14-providers-health.png)

- **Summary counters** — healthy / degraded / dead / pairs tracked / never assessed.
- **Health matrix** — rows are profiles, columns are the providers registered right now (read live
  from the API, not a fixed list). Each cell is a `(provider, profile)` pair: healthy, degraded, dead,
  *no data* if it is in the chain but was never assessed, or *not registered* for that profile.
  Clicking a cell opens its actions; this is where a breaker gets reset by hand.
- **Assessment controls** — the probe interval, whether background probing is on, the last cycle, and
  **Check now**. The footnote is the honest part: how many pairs were covered by real traffic (not
  probed — no cost, no new information) and how many were skipped because they were already in a
  breaker cooldown.
- **Failover log** — the latest 20 chain fallbacks: when, which profile, from which provider, to
  which one, the reason and the truncated upstream error. This is the evidence that a chain did its
  job, and it is the first thing to read when someone says "the model was down".

#### Model Capabilities

![Providers — Model Capabilities](docs/screenshots/15-providers-capabilities.png)

One row per model: **vision**, **thinking** and **context window**, plus which provider/profile
pairs use it. These flags are what the gateway checks *before* it lets a chain step take a request —
a model flagged text-only is skipped for images even when it can see, which is how a lane goes
blind while text keeps flowing. **Probe** sends a fixture image to one model and writes the flag
from what actually comes back; **Probe all** does it for every model a lane uses. Toggling a flag
applies to the next request, no restart. A capability that was probed is a measurement; one that was
declared is a guess, and the UI does not pretend otherwise.

### Settings — `/settings`

The gateway-wide defaults, in four sections.

![Settings](docs/screenshots/16-settings.png)

- **Routing classifier** — the one fast, cheap model that serves both dynamic modes: effort
  classification (`trivial` / `standard` / `complex`) for Auto Tier, and ranked intent classification
  for Auto Intent, plus its timeout (default 5000 ms). Classification is cached by its input only
  (profile, mode, prompt version, text, labels/descriptions and classifier backend) in a bounded
  300 s LRU, so identical instructions reuse the result while a different follow-up is re-classified.
  It **fails open** on timeout or error — to `standard` for Auto Tier, to the
  profile's default intent for Auto Intent. The test box below the selector runs a sample prompt
  through the effort classifier and shows the tier, latency and model that produced it; Auto Intent
  classifications can be exercised against a profile with
  `POST /api/routing/smart/intent-test` (see [docs/AUTO_INTENT.md](docs/AUTO_INTENT.md)).
- **Gateway runtime** — the upstream silence timeout (how long the relay waits with no bytes at all
  before abandoning a step; per-provider overrides live under Providers), the usage scrape interval,
  and **Refresh cache now** / **Clear cache** for the provider balance/quota cache.
- **Conversation titling** — the background titler: on/off, which model titles, how often, whether it
  re-titles everything or only untitled conversations, and **Run now**. Never runs on the request
  path.
- **Vendor plugins** — one toggle per vendor integration (commandcode, opencode, deepseek, gemini via
  the Antigravity CLI, gemini_api via an AI Studio key). Toggling a plugin off unloads it, which stops
  it serving cost rows and request usage; toggling the `gemini` plugin on provisions the CLI inside
  the container, off deletes the binary and the stored sign-in. **Recent changes** is the audit trail
  of those toggles.


## How a request is handled

```
auth -> strip tools -> cache check -> smart routing -> provider chain -> calculate cost -> record
```

## Routing

Three modes, chosen per profile on **Profiles → `<name>` → Chain & Routing**.

- **Static** — walk the profile's chain in exact order, falling back on errors or timeouts.
- **Auto Tier** — classify request effort (`trivial` · `standard` · `complex`) with the global **Routing classifier** configured in **Settings**, reuse the classification when the same input was classified within the last 300 s (bounded LRU keyed by classification input, never by conversation id), and route to the model mapped to that tier.
- **Auto Intent** — classify the request against the profile's own intents (each mapped to a model); the top-ranked intent's model takes the turn. The classification is cached by input (300 s TTL, 8192-entry LRU, single-flight), not pinned to a conversation. A full percentage ranking is stored with the decision, the default intent catches classifier failure, and the margin gate keeps the chain head when the top two intents are too close. Repeated winners surface as one-click rule proposals.

Per-mode flow diagrams live in [docs/SMART_ROUTING.md](docs/SMART_ROUTING.md#mode-flow-diagrams); the Auto Intent wire format is in [docs/AUTO_INTENT.md](docs/AUTO_INTENT.md).

Circuit-breaker state and context-window pre-flight checks apply throughout — degraded providers are probed, dead ones are skipped.

## Model capabilities

Model flags (`supports_vision`, thinking, and `context_window`) are managed on **Providers → Model Capabilities** (`config.model_limits`) and can be verified on demand with a live vision probe.

## Optional modules

The default image is lean (zero torch/ONNX/DuckDB).

| module | what it adds |
|---|---|
| `memory` | optional per-profile semantic memory backend (LanceDB), baked via `WITH_MEMORY=1` |

## Clients

- **Agent harnesses** — point the harness's OpenAI-compatible base URL at a profile path; LCP
  controls which tools the agent can use, what it spends and which provider it hits.
- **VS Code / GitHub Copilot Chat** — the
  [GitHub Copilot LLM Gateway](https://marketplace.visualstudio.com/items?itemName=arbs-io.github-copilot-llm-gateway)
  extension fetches `/v1/models` from LCP, so every profile appears in the model picker with its
  context window and capabilities.
- **Scripts and `curl`** — the API is OpenAI-compatible.

## Quick start

Two deployment shapes ship here. Pick by what you have. (A third file, `docker-compose.staging.yml`,
is the maintainers' own staging line — same repo, second port, not a shape you need.)

**Standalone** — nothing but Docker. Uses named volumes, needs no host paths:

```bash
git clone https://github.com/aunttwister/simple-lcp.git
cd simple-lcp
cp .env.example .env

# set both required values in .env
python3 -c "import secrets; print(secrets.token_hex(32))"      # -> LCP_ADMIN_TOKEN
python3 -c "import secrets; print(secrets.token_urlsafe(32))"  # -> LCP_SECRET_KEY

docker compose -f docker-compose.quickstart.yml up -d
# -> http://localhost:8734  ·  log in with your LCP_ADMIN_TOKEN
```

`/health` returning `{"status": "ok", ...}` means the gateway is up. The two required values are
not optional: without `LCP_ADMIN_TOKEN` the process refuses to start rather than serve the
dashboard to anyone who can reach the port.

**Native Python (zero Docker)** — runs directly on Linux/macOS with SQLite and creates/ensures its SQLite schema automatically on first boot (~37 ms startup; 17 tables on a fresh database):

```bash
git clone https://github.com/aunttwister/simple-lcp.git
cd simple-lcp
python3 -m venv .venv && .venv/bin/pip install .

LCP_ADMIN_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(32))')" \
LCP_SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" \
COST_DB="./data/costs.db" \
.venv/bin/python -m src.main
```

Native boot does not run Alembic and does not alter existing tables; for a migration-managed database run `python -m alembic upgrade head` against the right database first (see [DEPLOY.md](DEPLOY.md)).

> **Using an AI coding agent to set this up?** Point your agent at **[docs/AGENT_SETUP_GUIDE.md](docs/AGENT_SETUP_GUIDE.md)** — it contains a deterministic, security-checked installation, provisioning, client-wiring, and verification playbook.

**Estate** — when there is an existing on-disk agent estate (a task tree, harness profiles, a
cron spool) the dashboard should read. `docker-compose.yml` bind-mounts those by absolute host
path, so it needs six variables and will not guess them:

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

Omitting the file fails loudly (`required variable LCP_HOST_DATA_DIR is missing a value`) rather
than mounting an empty directory, because an empty mount renders as "no data" and is
indistinguishable from a genuinely empty estate.

Then add a provider (**Providers → Add**, with its API base URL and key) and send a request to a
profile's own path. `/<profile>/v1/chat/completions` and `/<profile>/chat/completions` are the same
endpoint; `GET /v1/models` at the root lists every profile's models, which is what the model pickers
read:

```bash
curl http://localhost:8734/l2/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer lcp-..." \
  -d '{"model": "your-model-name",
       "messages": [{"role": "user", "content": "Hello!"}],
       "max_tokens": 50}'
```

The proxy surface authenticates with a per-profile API key, never with the admin session cookie.
Issue one from **Profiles → API keys**.

Deploying it, configuring a provider, or operating an estate: **[DEPLOY.md](DEPLOY.md)** carries the
full sequence, the two compose shapes, the mount table and every failure mode with its fix.

Contributing code: **[AGENTS.md](AGENTS.md)** carries the rules an AI coding agent needs — the test
contract, commit format, and how a UI change is actually verified.

## Configuration

Settings are **DB-backed** (`settings` table, `gateway_config:<section>` JSON blobs). There is no
`gateway.yaml` and no hot reload: the DB is seeded on first boot from `SEED_CONFIG`
(`src/api/config.py`), every edit made in the UI is written straight to the DB and persists across
restarts, and `config/gateway.example.yaml` documents the section shape.

Environment variables needed to bootstrap:

| var | default | purpose |
|---|---|---|
| `LCP_ADMIN_TOKEN` | — | **required**; the admin token. Unset ⇒ the process refuses to start (see `LCP_ALLOW_ANONYMOUS_ADMIN` below). |
| `LCP_SECRET_KEY` | — | encrypts stored provider credentials and derives the session-cookie key. If unset a key is generated at `data/.lcp_secret_key` inside the volume. |
| `COST_DB` | `/app/data/costs.db` | SQLite database |
| `LISTEN_PORT` | `8734` | listen port |
| `LCP_MODELS_PATHS` | `/v1/models,/models` | model-listing paths served per profile |
| `LCP_MODULES_DIR` | `/opt/lcp-modules` | where optional modules install |
| `LCP_CONVERSATION_STORAGE` | `legacy` | conversation payload storage mode: `legacy` (inline only), `dual` (inline + compressed refs verified equal), `compressed` (zstd payloads in `conv_payloads`, inline fields NULL) |
| `LCP_DB_WRITE_RETRIES` | `5` | bounded retries for request accounting when SQLite reports a write lock (clamped 1–20) |
| `LCP_DB_WRITE_BACKOFF_MS` | `200` | initial retry backoff for locked request accounting (exponential, capped at 5000 ms) |
| `LCP_ALLOW_ANONYMOUS_ADMIN` | — | **dev only.** Runs the admin surface with no token. Never set it on a reachable host. |
| `LCP_SSRF_ALLOWLIST` | — | comma-separated CIDRs that provider `api_base` URLs may point at, e.g. `192.168.1.0/24` for a LAN inference box. Private ranges are refused by default. |
| `LCP_EVIDENCE_SIGNING_KEY` | generated | key for signing exported evidence packs (`/export`). |
| `LCP_ESTATE` | hostname | name recorded in an exported evidence pack. |

### Admin SSO (OIDC)

Admin SSO (OIDC) is configured per **instance**, not per app — copy `.env.oidc.example` to the
name the compose file reads (`docker-compose.yml` → `.env.prod-oidc`,
`docker-compose.staging.yml` → `.env.staging-oidc`) and fill in all five values. It is deliberately
not in `.env`, which every compose file reads: one instance's client there would send another
instance's logins to the wrong redirect URI.

### Running against a local model server (read this before the first 403)

Provider `api_base` URLs are SSRF-checked, and **private address ranges are refused by default** —
`10/8`, `172.16/12`, `192.168/16`, `127/8`, link-local and the IPv6 equivalents. A gateway
pointed at Ollama, vLLM or llama.cpp on `http://192.168.x.y:...` or `http://host.docker.internal`
fails with a destination-refused error until that range is allow-listed:

```
LCP_SSRF_ALLOWLIST=192.168.1.0/24
```

This is deliberate: the provider test and discovery endpoints fetch a URL the operator types in,
so an unrestricted gateway is a request-forgery proxy into the local network. Allow-list the one
CIDR the model server lives on, not `0.0.0.0/0`. Note that inside a container `localhost` is the
container itself — use `host.docker.internal` (Docker Desktop) or the host's LAN address.

### Relay and stream-admission controls (2026-11-26 retry-storm fixes)

These govern how a client-facing stream relates to the upstream generation. They exist because of
the 2026-11-26 incident: an engine queue saturation turned into a 116-minute retry storm because
abandoned generations were never cancelled and every client reconnect became another queue entry.

| var | default | purpose |
|---|---|---|
| `LCP_UPSTREAM_READ_TIMEOUT` | `900` | upstream socket read timeout in seconds (per read; a streaming socket is re-armed by every chunk). Keep this ≤ the client's own timeout — if LCP holds a corpse stream four times longer than the client would wait, nothing recovers the slot until LCP times out. Was 3600 during the incident; the client gave up at 900. |

Admission is now **per provider, not per profile.** A streaming request is never refused on a
profile-wide stream count; instead the chain skips any provider already at its declared `max_streams`
(after waiting the relay's measured queue budget) and falls over to the next step. Only when **every**
step in the profile is at its own ceiling does the request get `503` + `Retry-After: 5`
(`LCP-5030`, `ProviderAtCapacityError`). Set the ceiling per provider with `max_streams` in the
provider config (see `test_provider_capacity.py`); a provider with no `max_streams` declared is never
gated. Non-streaming calls are bounded by per-step timeouts, not by any stream admission.

Related, not env-tunable: **cancel-on-disconnect is unconditional.** When a streaming client
disconnects (or any write-loop exit path runs), the handler closes the relay generator AND the raw
upstream reader behind it (`close_upstream_stream` in `src/api/request_pipeline.py`), so the engine
aborts the abandoned generation instead of decoding into a dead socket for the rest of its token
budget. There is deliberately no flag to turn this off — it is the difference between one slow
request and a storm.

Tests: `tests/test_stream_lifecycle.py`. Incident record: the task directory
`2026-11-25-lcp-alert-dedup-resolve` (INCIDENT-20261126-glm-retry-storm.md).

### Provider concurrency (`providers.<name>.max_streams`)

Declared per provider, in `gateway_config:providers`:

```json
"local-engine": { "api_base": "http://box:18300/v1", "models": ["m"], "max_streams": 8 }
```

| value | meaning |
|---|---|
| positive int | this provider serves at most N **streaming** requests at once, shared by **every** profile routed to it |
| absent / `0` | no declared ceiling (the default — LCP does not invent a capacity) |

**Why the ceiling belongs to the provider and not to the profile or the gateway.** The provider is
what runs out, and capacity differs by orders of magnitude between providers — one local box with 8
decode slots versus a cloud API that allows hundreds. A single gateway-wide number must be set for
one and is then wrong for the other. A per-profile cap bounds a *caller*, not the resource: measured
2026-11-26, 7 profiles routed to an 8-slot engine admitted up to 28 concurrent streams (12 opened
across 3 profiles → 0 rejected, engine queue 5). Only a per-provider limit composes with chains,
too: each attempt spends the capacity of the provider it lands on, so "the local box is full"
correctly means "try the next step", whereas a global counter would reject a request that had room
on the cloud path.

Enforcement sits beside the circuit-breaker gate, on every attempt about to go to the wire:

* a step whose provider is full is **skipped** (`provider_skipped_at_capacity`) and the chain falls
  over to the next step — the same shape as a tripped breaker, and consistent with the order the
  operator already declared in the chain;
* the request being admitted does **not** count itself: the handler registers a request as
  in-flight before the chain runs, so the gate excludes its own entry (`self_token`). Without that
  a provider capped at N admits only N-1;
* a full provider is **not a failure**: nothing is recorded against its health and it is never
  latched degraded for being busy;
* if **every** step is full, the caller gets `503` + `Retry-After` with code `LCP-5030`
  (`ProviderAtCapacityError`) — "come back shortly", not the `502` that would report a healthy
  gateway as broken;
* non-streaming calls are not gated (they hold no decode slot).

The per-profile cap stays as the separate *fairness* layer — it stops one caller consuming the
provider's whole budget — so the two are independent: fairness versus capacity.

Tests: `tests/test_provider_capacity.py`.

### Client-disconnect watch (`LCP_CLIENT_DISCONNECT_WATCH`)

A streaming request whose upstream is still silent — a cold prefill emits nothing for minutes after
its first chunk — leaves the relay blocked in `resp.read()`. Nothing is written to the client in
that window, so no write error can reveal that the caller has gone, and the decode slot stays held
until the upstream read timeout expires. Measured 2026-11-27 on an isolated harness with a 60 s
timeout: the client left at +5 s, the request ended at 60 s, and the slot was held **55 s after the
caller had left**. At the 900 s relay timeout that is a quarter of an hour of a zombie slot per
abandoned request, per chain attempt.

The relay now `select()`s over **both** descriptors before each read: upstream (bytes arrived) and
client (EOF). A client that vanishes during the prefill frees the slot in milliseconds.

| env | effect |
|---|---|
| unset / any value | watch ON (default) |
| `0` / `false` / `no` / `off` | watch OFF — the exact pre-2026-11-27 blocking behaviour |

Measured on the harness, one profile, black-hole upstream, client killed at +5 s:

| build | ended | slot held after the client left |
|---|---|---|
| fix on | 4.6 s | **0.0 s** |
| same code, watch off | 59.9 s | 54.9 s |
| previous image | 60.0 s | 55.0 s |

Three details worth keeping — each one produced a version that looked correct and did nothing, or
broke a request that was working:

* the selectable handle must be the **response object** (`resp.fileno()`), not `resp.fp.raw._sock`
  — `makefile()` leaves that socket object detached while its fd is live, so `select()` on it
  reports readable at once and the relay walks into a blocking read while looking correctly wired;
* the read must be `read1()`, not `read(8192)`. On a chunked body CPython keeps pulling chunk after
  chunk until it HAS 8192 bytes or hits EOF, so a small first chunk (the engine's 117-byte role
  delta) makes `select()` say "readable" and the read then parks in the socket for the whole
  prefill. Measured: 1 of 5 harness runs noticed the disconnect, the other 4 blocked the full 60 s,
  depending only on whether ≥8 KiB happened to be buffered when the read started. `_read_available()`
  coalesces while the socket is immediately ready, so the handler still gets multi-KiB blocks;
* the watch **fails open**. It is a watcher, and a watcher must never break a request. Production
  caught this on the first live call after the port: `HTTPResponse.fileno()` raises
  `AttributeError: 'NoneType' object has no attribute 'fileno'` once `fp` is gone, that escaped the
  watch, the stream died mid-flight and the chain failed over to a paid provider. Descriptors are
  now resolved once at setup (no fd ⇒ watch off) and every failure inside the wait returns
  "upstream", i.e. the pre-fix blocking read.
* the read timeout keeps its meaning: the silence deadline is enforced by the loop, and a request
  that never yields a *first byte* still fails over as `ProviderFirstByteTimeoutError` rather than
  recording a provider fault.

A disconnect is not a provider error: it raises `ClientDisconnectedError`, which the chain does not
treat as a failure and does not fail over — nobody is waiting for the answer.

Live on prod 2026-11-28 (three concurrent streams, client killed at +3 s): three
`client_disconnected_silent_upstream` events within milliseconds, zero `unhandled_error`, and a
fresh request completed in 1.0 s afterwards — the slots were actually released.

Tests: `tests/test_client_disconnect_watch.py`.

## Tests

```bash
python3 -m pytest                 # unit suite (integration marker excluded by default)
LCP_TEST_URL=http://localhost:8735 python3 -m pytest -m integration  # explicit non-prod target
python3 scripts/config-parity.py --seed
python3 -m alembic heads          # must print a single head (046)
```

Latest local run: 3,922 passed, 30 skipped, 15 integration deselected. Skip counts vary with optional
`lancedb` and `node` availability; CI runs the suite on Python 3.11 and 3.12 — see
`.github/workflows/ci.yml`, which also validates seeded config with `scripts/config-parity.py --seed`.

## Documentation

| Document | Audience | Contents |
|---|---|---|
| **[DEPLOY.md](DEPLOY.md)** | Operators | Docker Quickstart, Native/systemd, Estate bind-mounts, OIDC SSO, SSRF allowlisting, backup/migrations/upgrade/rollback, failure-mode table |
| **[docs/AGENT_SETUP_GUIDE.md](docs/AGENT_SETUP_GUIDE.md)** | AI agents setting up for owners | Preflight discovery, safe secret generation, HTTP API provisioning, client wiring, verification checklist, hard security guardrails |
| **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** | Engineers | Entity model, request lifecycle, wire translation, 17-table SQLite schema, `src/server/api/` module map, security boundaries |
| **[docs/SMART_ROUTING.md](docs/SMART_ROUTING.md)** | Operators | Deep guide to `Static`, `Auto Tier`, and `Auto Intent`, global classifier setup, request-scoped classification caching, and troubleshooting |
| **[docs/AUTO_INTENT.md](docs/AUTO_INTENT.md)** | Developers | Auto Intent wire reference: classification prompt, request/response shapes, parsing contract, fail-open behavior, measured cost |
| **[docs/API_REFERENCE.md](docs/API_REFERENCE.md)** | Integrators | Proxy endpoints (`/<profile>/v1/...`), admin APIs, Smart Routing APIs, and `GET /api/status/bar` for Quickshell/Waybar widgets |
| **[docs/OUTLOOK_AND_ROADMAP.md](docs/OUTLOOK_AND_ROADMAP.md)** | Maintainers & users | Positioning, distribution tracks, Linux/Omarchy desktop integration vision, and roadmap |
| **[docs/component-runtime.md](docs/component-runtime.md)** | Contributors | Declarative topological Component Runtime contract |
| **[AGENTS.md](AGENTS.md)** | Coding agents | Rules for modifying this repository (tests, commits, UI verification, invariants) |
| **[CONTRIBUTING.md](CONTRIBUTING.md)** | Contributors | Dev setup, test workflow, commit style, PR checklist |
| **[SECURITY.md](SECURITY.md)** | Security researchers | Vulnerability reporting and security boundaries |
| **[CHANGELOG.md](CHANGELOG.md)** | Everyone | Release history and migration notes |

## License

AGPL-3.0 — see [LICENSE](LICENSE). `simple-lcp` is a derived work of
[LCP](https://github.com/aunttwister/lcp) by the same author.
