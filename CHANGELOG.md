# Changelog

All notable changes to this project are documented in this file.
Format based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.8.0] — Conversation storage, usability, and readiness hardening

### Added
- **Harness-agnostic conversation capture.** Conversation identity is resolved from
  explicit LCP headers, common harness session headers or body keys, and finally
  message-history anchors when a client sends no identifier.
- **Lossless compressed conversation payload storage.** Content-addressed `zstd`
  payloads with byte-verified reads, occurrence-preserving deduplication, and
  `legacy` / `dual` / `compressed` migration modes.
- **Public documentation and website publishing.** Markdown files under `content/docs`
  and `content/blog` are rendered into standalone pages and served through the LCP
  website artifact, including generated documentation hubs and a static GitHub Pages
  publishing path.
- **Reorganized admin navigation and UX.** Consolidated navigation, consistent page
  vocabulary and components, live provider/budget health indicators, responsive
  mobile layout fixes, and removal of duplicate or unreachable controls.
- **Hardened backup and restore tooling.** Isolated restore drills with manifest,
  schema, ledger, payload, digest, and corruption negative-control checks.

### Fixed
- **Compaction replay capture.** Canonical tool-call matching now handles streamed
  and client-echoed argument formatting. Changed assistant text or changed tool
  results that reuse a tool-call ID are preserved; only explicitly bracketed
  compaction placeholders are collapsed. Ephemeral prediction/recap turns and old
  side-channel marker text in normal history no longer pollute or suppress capture.
- **Streaming failover and accounting.** Client disconnects are distinguished from
  empty provider turns; completed empty streams fail over and record an empty-response
  failure, while partial client-cancelled streams remain successful and carry a
  `ClientDisconnectedError` marker instead of silently looking like zero-token success.
- **SQLite accounting under contention.** Locked write transactions retry with bounded
  backoff, reducing missing cost rows during maintenance and concurrent load.
- **Test and documentation portability.** Corrected checkout-dependent test paths,
  explicit integration-test gating, and stale API/setup documentation.

## [0.7.0] — Auto Intent: ranked user intents as a third Smart Routing mode

### Added
- **`auto_intent`, a third per-profile Smart Routing mode** (`static` / `auto_tier` /
  `auto_intent`). The profile supplies its own closed label set as an `intent → model`
  map plus a `default` intent and an optional `margin_gate` (0 = off). On Turn 1 the
  shared classifier call returns a percentage for every intent plus a proposed winner;
  LCP routes to the proposed intent's model and caches the intent per conversation
  (`x-opencode-session`), mirroring auto_tier stickiness. Classifier failure falls back
  to the default intent; a near-tie inside the margin gate keeps the static head.
  Implemented in `dd34d4a`.
- **Proposal persistence and rule recommendations.** The proposed intent is persisted to
  `routing_decisions.base_intent` (full ranking in `semantic_json`); cached turns and
  fallbacks are excluded from counting so one long conversation cannot inflate a
  proposal. `GET /api/routing/smart/intent-proposals?profile=` returns the most→least
  proposed intents for one-click `prefer` rules — recommendations only, never auto-added.
- **`POST /api/routing/smart/intent-test`** — live ranked-intent classification for one
  profile (`{profile, message}` → proposed intent + full percentage ranking + classifier
  latency + provider token usage). Read-only; requires the profile to have intents
  configured. The label set is derived from the profile's own intent map.
- **Provider token usage on classifier results.** `IntentResult` carries the provider's
  `usage` block, so per-classification cost is attributable instead of estimated.
- Chain & Routing tab: third mode card, intent table, default + margin-gate inputs and a
  Recommended rules panel. Docs: SMART_ROUTING/ARCHITECTURE/API_REFERENCE/README/
  AGENT_SETUP_GUIDE/OUTLOOK updated to three modes; refreshed routing screenshot.
- 21 new tests (intent mode, cache/fallback exclusion, endpoint contract); full suite
  3,639 passed.

### Fixed
- **Classifier calls sent no `User-Agent`**, and Cloudflare-fronted providers
  (commandcode*) answer urllib's default `Python-urllib/x.y` with `403 / error 1010`
  before evaluating auth. All classifier calls now send `simple-lcp/0.7`.
- **The intent-classifier completion budget starved reasoning models.** The live study
  against `commandcode2::deepseek/deepseek-v4-flash` measured ~280 reasoning tokens per
  call (up to 410) against a `40+18n` budget — 6/100 endpoint calls and 7/12 real short
  requests returned empty content and failed open. Budget is now `250 + 60n` (cap 1000).

### Changed
- **Retired the `Smart Provider` routing mode** (`d23bf81`). Smart Routing modes are now
  the three above; `smart_provider` (keep step 1's model, pick the cheapest healthy
  provider) duplicated what the ordered pool already does via failover. A stored
  `smart_provider` value from an older build is coerced to `static` on read — no live
  profile used it.

### Live verification (100× `commandcode2::deepseek/deepseek-v4-flash`)
- 8 intents, all mapped to the deepseek-v4-flash intent model on the `l1` profile.
- 94/100 classified; 92/94 (97.9%) matched the intended label; the 2 misses went to
  `agentic_multi_step` (defensible). 6/100 failed open (reasoning truncation, fixed above).
- Latency p50 3.2 s / p95 5.5 s; 284 prompt + 339 completion tokens per call on average;
  **$0.0246 for the full 100 calls ($0.00025 per classification)** at deepseek-v4-flash
  rates ($0.15/M in, $0.60/M out, zero cache hits).

## [0.6.3] — the ACP child's scratch cwd no longer assumes /app

Second half of the same CI breakage: 20 agy tests still failed with
`PermissionError: [Errno 13] Permission denied: '/app'` after 0.6.2.

### Fixed
- **`AgyAcpClient` no longer hardcodes `/app/data/agy-workspace`.** The cwd now
  comes from `$LCP_AGY_WORKSPACE`, else `<$LCP_DATA_DIR>/agy-workspace`
  (`default_workspace()`), and `start()` falls back to a process-private temp
  dir when the directory cannot be created. A missing or uncreatable `/app` on
  a native install or a CI runner used to abort the whole turn with a raw
  `PermissionError`; inside the agy wire that surfaced as a generic
  `ProviderInternalError`, so the documented credits/auth classification never
  ran.
- Regression tests in `tests/test_agy_path_portability.py` for both the env
  precedence and the fallback (9 tests in that file now).

Verified: full suite green as root, as a non-root user, with CI's exact
dependency set in a fresh venv, and with `LCP_DATA_DIR` / `LCP_TOOLS_DIR`
pointed at an uncreatable path — 3,403 passed in every configuration.

---

## [0.6.2] — agy paths work for a non-root uid (CI red on 0.6.1)

Fixes the failure that turned CI red on both Python versions after the `feat/provider-budgets` merge
(58 tests, all in the agy family) while the same suite passed on the machine that wrote them.

### Fixed
- **Building an agy child env no longer creates directories.**
  `agy_identity.child_env_for()` called `tools_dir_for(..., create=True)`, so *reading* an env did a
  `mkdir -p /app/data/tools/<provider>/bin`. Any uid that cannot create `/app` — a CI runner, a native
  install under a normal user — got `PermissionError` from a plain request path, before agy was ever
  touched. The env is now side-effect free; the identity `bin` dir is still put on `PATH` (inert until
  the binary exists).
- **The uninstall leftover probe follows `$HOME` instead of hardcoding `/root`.** `uninstall()` stat'ed
  `/root/.local/bin/agy`; `/root` is `0700`, so for any non-root uid the probe raised
  `PermissionError` and toggling the Gemini plugin off became a 500.
- **Existence probes answer `False` instead of raising.** `version()`, `signed_in()`, `status()`,
  `uninstall()` and the credential purge now go through `_exists()` / `_is_dir()`, which swallow
  `OSError`: a path under an unreadable parent is reported as absent, never as an exception.
- Regression tests: `tests/test_agy_path_portability.py` (7 tests). They fail against 0.6.1 and pass
  here; the CI condition is reproducible locally with `LCP_TOOLS_DIR=/proc/lcp/data/tools/bin pytest`
  (37 failures on 0.6.1, green now) and by running the suite as a non-root user.

---

## [0.6.1] — Provider Budgets, Vendor Plugins & Gemini (the line prod runs)

Merges `feat/provider-budgets` (49 commits) into `main`, bringing the public repo level with the
image production has been running — and with the README's own UI-tour screenshots.

### Added
- **Provider budgets (`alembic 044`)** — a budget cap can be measured in USD or in % of a vendor's
  allowance window (`unit`, `window`, `last_spend_pct`, `provider` scope on `budgets`).
- **Traffic → Conversations pop-out** — open a captured conversation in its own window, with a
  resizable panel.
- **Settings → Vendor plugins** — one toggle per vendor integration (commandcode, opencode, deepseek,
  gemini via the Antigravity CLI, gemini_api via an AI Studio key); toggling `gemini` provisions or
  removes the CLI inside the container.
- **Gemini as a provider family** — `gemini` (subscription via Antigravity CLI, per-provider Google
  sign-in) and `gemini_api` (AI Studio key) cost plugins, quick-add presets, real 5h+weekly quota
  percentages, and fail-over on quota exhaustion embedded in a 200 body.
- **Evidence & API keys** — `requests.api_key_id` (`alembic 044`) ties a request row to the virtual
  key that made it.

### Changed
- **Performance sweep (CUR-381/382):** page JS as cacheable static assets, one request per page for
  credentials/usage stats, indexed requests for windowed reads (`alembic 043`), gzip, SQLite read
  pragmas, keep-alive, polling panels stop while the tab is hidden, transcript panel loads a window.
- **Retry-storm hardening:** block-on-first-event streaming, embedded-quota detection opt-in and
  anchored, deterministic failover on quota exhaustion.
- **Alembic head is now `044`** (`043_index_requests_for_windowed_reads`,
  `044_budget_provider_scope`). Table count unchanged (14).
- **Proxy allowlist:** `POST /{profile}/v1/chat/completions` is admitted on the public allowlist
  (`9e6323d`) — the OpenAI-compatible path every client uses no longer bounces to the admin login.

### Fixed
- One number formatter with a billions tier (2,917.9M tokens reads as 2.9B).
- CI time-bombed monthly fixture in `tests/test_provider_type.py` (fixed on both branches; kept once
  in the merge).

---

## [Unreleased] — 0.6.0 (UI/UX Overhaul, Smart Routing & Backend Simplification)

### Added
- **3-mode Smart Routing (`src/api/smart_routing.py`)** replacing legacy benchmark/LMArena/embedding routing:
  - **Static** — strict ordered fallback chain.
  - **~~Smart Provider~~** *(retired — Smart Routing is now two modes, `static` + `auto_tier`; see [Unreleased])* — kept step #1's model, picked the healthiest & cheapest provider, and applied deterministic prefer/block rules with zero extra AI calls.
  - **Auto Tier** — classifies Turn 1 effort (`trivial` / `standard` / `complex`) using a single global classifier configured in **Settings** (with SSRF check, live Test UI, and bounded Turn-1 per-conversation LRU cache) and routes to the model mapped per tier on the profile.
  - Endpoints: `GET /api/routing/smart`, `POST /api/routing/smart/classifier`, `POST /api/routing/smart/test`, `POST /api/routing/smart/profile`.
- **Entity-first 6-page UI & design system overhaul:**
  - Consolidated navigation into **Observe** (`Overview`, `Traffic`, `Spend & Alerts`) and **Configure** (`Profiles`, `Providers`, `Settings`) with bundled Geist + Geist Mono typography, unified dark token layer (`theme.css`), and a sticky 52px topbar with live gateway health pill.
  - Unified `Traffic` (`/traffic` — Conversations, Requests, Routing Decisions, Evidence) and `Spend & Alerts` (`/spend` — Usage, Budgets, Alerts), plus Linear-style `/settings` and 3-tab Profile Detail (`Chain & Routing`, `Tools & Budget`, `API Keys`).
  - Preserved legacy routes (`/activity`, `/conversations`, `/in-progress`, `/logs`, `/usage`, `/alerts`, `/models`, `/routing-definitions`) as HTTP 302 redirects.
- **Desktop status bar API:** Added `GET /api/status/bar` returning compact health, active stream count, provider summary, today's spend/requests, active alerts, and version for Quickshell / Waybar widgets.
- **Generalized provider types (`alembic 042`):** Relaxed `provider_types` CHECK constraint from 4 hardcoded vendors to any valid lowercase slug (`openai`, `anthropic`, `deepseek`, `openrouter`, `google`, `ollama`, `vllm`, `local`, `opencode`, `commandcode`, `custom`, etc.).
- **Clean native boot:** Added `AuditLog` ORM model and boot-time `work_conversations.ensure_schema()` + `COST_DB` fallback so zero-Docker native execution (`python -m src.main`) creates all 14 tables automatically.
- **Publishing documentation suite:** Added `docs/ARCHITECTURE.md`, `docs/SMART_ROUTING.md`, `docs/AGENT_SETUP_GUIDE.md`, `docs/API_REFERENCE.md`, and `docs/OUTLOOK_AND_ROADMAP.md`.

### Changed
- **Modularized HTTP endpoint layer:** Split the 5,815-line `src/server/endpoints.py` monolith into 7 entity-owned modules under `src/server/api/` (`common`, `health`, `providers`, `profiles`, `spend`, `settings`, `pages`), keeping `src/server/endpoints.py` as an 84-line backward-compatible facade.
- **Simplified `src/api/router.py`** from 2,753 lines to ~567 lines centered on Smart Routing, circuit-breaker checks, context-window pre-flight, deterministic rules, and decision persistence.
- **Removed `duckdb`** from core `pyproject.toml` dependencies and removed `WITH_ROUTER` / `WITH_BENCH` / `git` from `Dockerfile` and Compose files.

### Removed / Breaking (Migration Notes)
- **Alembic `042` (one-way):** Drops 23 obsolete tables (`arena_*`, `model_ratings`, `rating_*`, `taxonomy_map`, `intent_taxonomies`, `mi_*`, `model_capabilities`, `routing_judgments`, `setup_state`, `users`, `teams`) and rebuilds `audit_logs` cleanly without dangling FKs. **Take an online SQLite `.backup` before upgrading from pre-`042`.**
- Deleted 22 retired benchmark/LMArena/LiveBench/MDM/old-classifier Python modules, 24 dead templates, and 16 obsolete scripts.
- Profiles that previously used legacy `arena` or `intent` routing safely default to `static` on cutover until `Auto Tier` is selected in the UI.

---

### Earlier Unreleased (Log Tables)
- **Shared log-table module** — one implementation of "a table of log rows",
  used by all four Logs tabs (conversations, requests, provider decisions, board
  decisions):
  - `src/ui/tables.py` — the server half. Owns the page window and the ORDER BY,
    exposes an **allow-list of named sort keys** (`newest` / `oldest`, plus
    `asked` for the ledger) instead of interpolating `?sort=` into SQL, and
    clamps `?page=` to the real range. The default sort key on every tab is
    `newest`, so logs are newest-first unless asked otherwise.
  - `static/js/logtable.js` — the client half. Fetches the JSON view and renders
    the rows, the sort + page-size + filter controls, the pager and the
    "Showing X–Y of N" line from the server's `filter` payload, keeping state in
    the URL. Conversations expand their timeline on demand (one request per
    expansion) instead of inlining 50 events for every row on the page.

### Fixed
- **Logs: two of four tabs were silently capped at 20 rows.** The requests and
  provider-decisions tabs paginated in the data layer but never rendered a pager,
  so rows 21+ were unreachable — 54,244 requests showed 20. Both now page.
- **Logs: the board-decisions tab dumped the entire ledger** into the page (the
  funnel is still computed over the whole ledger, never over one page).
- **Logs: the Requests tab's conversation link did nothing** — it linked to
  `?qid=<id>`, which no view read. `conversations_view` now honours `qid`.
- Page-size `all` is no longer offered as a button on the log tabs (the API
  still honours it) — it was one click away from a 15 MB page.

## [0.5.0] — 2026-08-22

This release is the first public `main` release — the culmination of the
dynamic-routing program plus the provider-health and cost-visibility work.

### Added
- **Benchmark-driven dynamic routing** (runtime-enabled via a UI toggle):
  - Task classifier (`code_generation`, `debugging`, `unit_tests`, `planning`,
    `reasoning_chain`, `agentic_multi_step`, `research_deep`, `casual_chat`).
  - Capability scoring from LiveBench / manual / gateway-YAML sources, with a
    per-task cost-bias boost, circuit-breaker health bonus, and credit penalty.
  - Routing policies: `eager` (deterministic), `cost_first`, `explore`
    (weighted), plus a `min_score` floor.
  - UI-defined rules (`prefer` / `block` / `policy`), including model-only rules
    (provider `*` wildcard).
  - Providers → Routing tab: enable toggle, policy editor, rules editor,
    per-task recommendations, recent-decisions log.
- **Persistent provider health**: circuit-breaker state (status, failure counts,
  cooldowns, manual overrides) survives restarts via a new `provider_health`
  table (migration 019). Health tab groups providers per profile with
  expandable stacks.
- **OpenCode billing tracking**: scrape available credits from the billing page
  (8-decimal fixed-point balance), shown in the sidebar, Usage page, and the
  global header widget on every page.
- **Cost-cache background refresher** with per-provider TTLs, retry/backoff,
  and stale-serving; Providers → Cache tab.
- **Setup wizard** rework: shared modal for provider installs, reinstall
  support, remove-only UI for installed steps.

### Changed
- Sidebar: collapsible Usage submenu (animated), circular chevron, two-row
  provider details (credits + monthly %).
- Providers page: profile-grouped health, compact override selects, tab hash
  persistence (`#health` / `#config` / `#cache` / `#routing`).
- Logs page: `/api/logs` now returns `error_detail` and shows the reason inline
  (truncated) + hover tooltip.
- Profiles page: Add Profile uses the shared modal (no more `prompt()`); row
  actions spaced and renamed.
- Usage page: fixed overflow of the By Model / By Profile cards.

### Fixed
- OpenCode credits parser: `balance` is 8-decimal fixed point (e.g.
  `949260397` → `$9.49`), not raw dollars.
- Rule engine: `*` / `''` treated as wildcards so model-only rules work.
- Routing toggle and per-task recommendations no longer require a restart.

## [0.4.0] — earlier
- Cost-cache + settings page; per-provider refresh TTLs; cache tab.
- Provider plugins for DeepSeek, OpenCode, Command Code, llama.cpp.
- Benchmark import (LiveBench) + model registry + capability matrix.

[0.5.0]: https://github.com/aunttwister/simple-lcp/releases/tag/v0.5.0
[0.4.0]: https://github.com/aunttwister/simple-lcp/releases/tag/v0.4.0
