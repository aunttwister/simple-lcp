# Architecture & Functionality Reference

`simple-lcp` is a self-hosted, single-process LLM control plane written in Python 3.11+ and backed by a single SQLite database. There is no Postgres, no Redis, no build step, and no external control-plane service.

---

## 1. Design Principles

1. **One process, one port, one SQLite file.** All gateway state — configuration, encrypted credentials, virtual API keys, request telemetry, conversation transcripts, budgets, alerts, circuit-breaker health, and audit logs — lives in `/app/data/costs.db` (WAL mode).
2. **The profile is the unit of configuration.** Clients do not configure providers, fallback chains, tool policies, or spending limits. They point an OpenAI-compatible SDK at `POST /<profile>/v1/chat/completions`, and the profile enforces everything centrally.
3. **Fail-closed security, fail-open telemetry.** Missing admin auth refuses to boot; private-IP SSRF destinations are refused by default; read-only estate mounts cannot be mutated. Conversely, telemetry writes, conversation titling, and Smart Routing classifier timeouts fail open so upstream inference is never blocked by auxiliary subsystems.
4. **Zero heavy ML dependencies in the core image.** Smart Routing delegates effort classification to any fast model already configured on your providers (or a local OpenAI-compatible server), keeping the runtime lean (no PyTorch, no ONNX, no DuckDB).

---

## 2. Core Entities

Everything in the UI, HTTP API, and database maps cleanly to six core entities:

| Entity | Purpose | Storage |
|---|---|---|
| **Provider** | An upstream or local LLM endpoint (`api_base`, declared models, vendor `type`, encrypted API key, live circuit-breaker health) | `settings` (`gateway_config:providers`), `provider_credentials`, `provider_types`, `provider_health`, `failover_events` |
| **Profile** | A named routing lane (`/<profile>/v1/...`) owning an ordered `(provider, model)` chain, Smart Routing mode, tool blocklist, budget, and scoped virtual API keys | `settings` (`gateway_config:profiles`, `gateway_config:dynamic_routing`), `api_keys`, `budgets` |
| **Request** | A single proxied completion call with token counts, prompt-cache hit/miss tokens, computed USD cost, latency, error type, blocked tools, and optional agent provenance | `requests` |
| **Conversation** | A multi-turn session identified from a supported session header, or a session key in the JSON body, or a profile-scoped match on stored message history; captured messages plus optional AI-generated titles | `conversations`, `conv_messages`, `conv_anchors` |
| **Spend & Alert** | Budget caps (`log` or hard `block` 429), deduplicated firing/resolved alerts with webhook dispatch, and scraped provider balance/subscription caches | `budgets`, `alerts`, `cost_plugin_cache` |
| **Setting & Audit** | Runtime configuration blobs, global Smart Routing classifier, conversation titling schedule, and redacted control-plane change history | `settings`, `audit_logs`, `routing_decisions` |

---

## 3. Request Lifecycle

```mermaid
flowchart LR
    C["Client POST /profile/v1/chat/completions"] --> A["Virtual API Key Auth"]
    A --> B["Budget Hard-Block Check (429)"]
    B --> T["Tool Policy Stripper"]
    T --> R["3-Mode Smart Router + Circuit Breaker"]
    R --> X["Context Window Pre-Flight"]
    X --> W["Wire Adapter (OpenAI / Anthropic)"]
    W --> U["Upstream Provider (with Chain Failover)"]
    U --> M["Cost Estimator + SQLite Recorder"]
    M --> C
```

1. **Authentication (`src/api/key_manager.py`):** When `auth_required` is enabled on a profile, the bearer key (`lcp-...`) is SHA-256 matched against `api_keys`, checked for expiry/revocation, profile allowlist, and per-key spend limit. Admin session cookies never authorize proxy calls.
2. **Budget enforcement (`src/server/handler.py`):** Active budgets with `action="block"` matching the profile, key, or global scope reject over-cap requests with HTTP `429` before any upstream call is made.
3. **Tool policy enforcement (`src/api/request_pipeline.py`):** Any tool named in the profile's `forbidden_tools` list is stripped from the outbound `tools` array and recorded on the request row (`tools_blocked`).
4. **3-Mode Smart Routing (`src/api/router.py`, `src/api/smart_routing.py`):**
   - `static`: walks the profile's chain in exact configured order.
   - `auto_tier`: classifies request effort (`trivial` / `standard` / `complex`) via the global classifier configured in **Settings**, using a request-scoped classification cache (bounded LRU: 300 s TTL, 8192 entries, single-flight; keyed by classification input — profile, mode, prompt version, text, labels, descriptions, classifier backend/provider/model — never by conversation id), and routes to the model mapped to that tier (with full chain failover behind it).
   - `auto_intent`: same request-scoped call/cache/fail-open path, but the closed label set is the profile's user-defined `{intent: model}` map. The classifier returns a percentage ranking plus a proposed intent; LCP routes to the proposed intent's model, persists the proposal to `routing_decisions.base_intent` (full ranking in `semantic_json`), and the UI recommends one-click `prefer` rules for the most-frequently proposed intents. Governance constraints and the optional margin gate are re-evaluated on every request, cache hit or miss.
5. **Context pre-flight (`src/api/router.py`):** Counts tokens (using cached `tiktoken` vocabularies) and checks against `config.model_limits[model].context_window` minus an 8,192-token output reserve.
6. **Wire translation (`src/api/wire_anthropic.py`):** Automatically translates OpenAI chat-completions bodies and SSE streams to/from the Anthropic Messages API (`/messages`) when targeting Claude models, while streaming OpenAI-compatible providers natively.
7. **Failover & circuit breaker (`src/api/circuit_breaker.py`):** Errors, timeouts, and 5xx/429 responses fail over to the next step in the resolved chain, record `failover_events`, and update persisted `provider_health` state (`healthy` → `degraded` → `dead` with cooldown probing).
8. **Accounting & conversation capture (`src/api/cost_estimator.py`, `src/api/conv_store.py`):** Records exact or estimated input, output, cache-hit, and cache-miss tokens, computes USD cost against `config.pricing`, updates budget spend totals, evaluates alert thresholds, and persists conversation messages.

---

## 4. Runtime Lifecycle, Automatic Plugin Load/Unload & Provider Adaptations

### Declarative Component Runtime (`src/api/runtime.py`, `src/api/component.py`)
All 14 gateway subsystems register as `Component` instances declaring `requires` and `provides`. At boot, `Runtime.start()` topologically orders setup, gracefully degrades optional or failing components (e.g. LanceDB `memory` when absent) to `INACTIVE` without blocking startup, supports live `reload(name)` (dispose → re-setup → notify dependents), and replays every component's returned disposer closure in **LIFO** order on shutdown. See [`component-runtime.md`](component-runtime.md) for the full component graph.

### Automatic Provider Plugin Load & Unload (`src/api/cost_plugins/base.py`)
Vendor cost/usage plugins (`deepseek`, `opencode`, `commandcode`, `anthropic`, `llamacpp`/`local`) follow a **factory-bound live load/unload pattern** owned by `CostPluginsComponent`:

1. **Boot-time auto-wiring (`_wire_typed_providers`):** Every configured provider whose declared or inferred `type` matches a registered vendor factory gets its own isolated plugin instance (`registry.add_bound(name, plugin)`) bound to that provider's credential slot and spend rows — so multiple accounts of the same vendor (e.g. `deepseek` and `deepseek-backup`, or `commandcode` and `commandcode2`) operate independently.
2. **Runtime auto-load (`ensure_provider` / `_wire_provider_plugin`):** Creating a provider or updating its `type` via `/api/providers` immediately instantiates and binds its plugin into the live `PluginRegistry` with **zero restart**, so pricing, balance queries, and scrape refreshes work on the very next request.
3. **Runtime auto-unload (`drop_provider` / `_unwire_provider_plugin`):** Deleting or renaming a provider immediately forgets and unloads its bound plugin instance from the live registry (and re-binds under the new name on rename) so no stale credentials or background scrape jobs remain.
4. **LIFO teardown (`on_shutdown`):** On runtime shutdown, the component disposer invokes `on_shutdown()` on every loaded plugin (for example, `LlamaCppCostPlugin` persists its local daily token accumulator to disk).

### DeepSeek Provider Adaptations (`src/api/reasoning_store.py`, `src/api/cost_plugins/deepseek.py`)
- **Automatic Thinking-Mode Reasoning Capture & Rehydration (`ReasoningStore`):** DeepSeek thinking models require `reasoning_content` to be echoed back on tool-calling assistant turns, whereas many OpenAI-compatible clients strip it when rebuilding multi-turn history. LCP automatically captures `reasoning_content` keyed by `tool_call_id` from both streaming SSE deltas (`capture_reasoning_from_sse`) and non-streaming responses (`capture_reasoning_from_response`), and automatically rehydrates it (or falls back to `reasoning_content: ""`) via `ensure_thinking_reasoning_content()` on subsequent turns — preventing HTTP 400 errors in multi-turn tool loops.
- **Automatic Peak / Off-Peak Billing Windows (`select_rates` / `is_deepseek_peak`):** DeepSeek-backed pricing rows store base off-peak rates alongside 2× `peak_*` rates; `select_rates()` automatically selects the active rate triple at billing time from the request's UTC timestamp (`01:00–04:00` and `06:00–10:00` UTC Mon–Fri; weekends off-peak in full).

---

## 5. Codebase Structure

```text
src/
├── main.py                  # Bootstrap, fail-closed auth checks, SQLite init, Component Runtime
├── api/
│   ├── config.py            # DB-backed Config, SEED_CONFIG, validation, provider-type inference
│   ├── models.py            # SQLAlchemy 2.0 ORM (WAL SQLite) & PROVIDER_TYPES
│   ├── runtime.py           # Declarative topo-sorted Component Runtime
│   ├── request_pipeline.py  # Core proxy execution, streaming, failover, cost recording
│   ├── router.py            # CapabilityRouter facade, context checks, decision log
│   ├── smart_routing.py     # 3-mode Smart Routing engine & global classifier client
│   ├── wire_anthropic.py    # OpenAI <-> Anthropic Messages request/SSE translator
│   ├── circuit_breaker.py   # Persisted provider health state machine
│   ├── health_prober.py     # Active background provider health prober
│   ├── key_manager.py       # Virtual API keys (SHA-256 hashed, profile-scoped)
│   ├── credential_store.py  # Fernet-encrypted upstream provider API keys
│   ├── provider_type_store.py # Generalized DB-backed provider type axis
│   ├── cost_estimator.py    # Token counting & USD pricing calculation
│   ├── cost_cache.py        # SettingsStore, CostPluginCache, background refresher
│   ├── cost_plugins/        # Provider plugins (deepseek, opencode, commandcode, anthropic, llamacpp)
│   ├── reasoning_store.py   # DeepSeek thinking-mode reasoning_content capture & rehydration
│   ├── alert_manager.py     # Deduplicated alerting + webhook dispatch
│   ├── conv_store.py        # Conversation transcript capture, identity & storage modes
│   ├── conv_payloads.py     # Content-addressed zstd payload store + offline maintenance CLI
│   ├── classification_cache.py # Request-scoped classification LRU/TTL cache
│   ├── conv_titler.py       # Scheduled & on-demand conversation titling
│   ├── evidence_export.py   # Ed25519-signed compliance evidence bundle generator
│   ├── admin_auth.py        # Break-glass token login & HMAC session cookies
│   ├── admin_oidc.py        # Optional per-instance OIDC SSO
│   ├── audit.py             # Redacted control-plane audit log
│   └── memory/              # Optional LanceDB per-profile semantic memory (WITH_MEMORY=1)
├── server/
│   ├── server.py            # Threaded HTTPServer creation
│   ├── handler.py           # LCPHandler, route table, admin auth guard
│   ├── router.py            # Lightweight URL matcher
│   ├── endpoints.py         # Compatibility facade re-exporting entity mixins
│   └── api/
│       ├── common.py        # SSRF guard, provider-type normalization, engine probes
│       ├── health.py        # /health, /api/status/bar, /metrics, failovers, /v1/models
│       ├── providers.py     # Provider CRUD, live Test, model Discovery, chain reorder
│       ├── profiles.py      # Profile CRUD, per-profile budgets, API keys
│       ├── spend.py         # Alerts, budgets, cost plugins, usage analytics
│       ├── settings.py      # Runtime settings, relay, titling, /api/routing/smart/*
│       └── pages.py         # Server-rendered HTML pages, traffic/logs, memory, evidence
└── ui/
    ├── render.py            # Jinja2 environment & asset cache-busting
    ├── pages.py             # Page view-models for the 6 primary pages
    ├── dashboard.py         # Overview KPI & chart data aggregation
    ├── tables.py            # Shared paginated, sortable log tables
    └── templates/jinja/     # Server-rendered HTML, Geist fonts, theme.css + dashboard.css
```

---

## 6. Database Schema (17 Tables, Alembic `046`)

All migrations live under `alembic/versions/` and converge to a single head (`046`). On native non-Docker boots, `src/main.py` calls `Base.metadata.create_all` and the conversation-store setup, which create missing tables idempotently; they do not run Alembic or alter existing tables.

| Table | Purpose |
|---|---|
| `requests` | Per-request tokens, cache hits, cost, latency, status, blocked tools, agent provenance |
| `api_keys` | SHA-256 hashed virtual API keys, prefix, allowed profiles, spend cap, status |
| `provider_credentials` | Fernet-encrypted upstream API keys and optional plugin cookies |
| `provider_types` | Generalized provider type slug (`openai`, `anthropic`, `deepseek`, `openrouter`, `ollama`, `vllm`, `local`, etc.) |
| `provider_health` | Persisted circuit-breaker state (`healthy` / `degraded` / `dead`, cooldown timestamps) |
| `failover_events` | Chain failover history (`from_provider` → `to_provider`, reason) |
| `budgets` | Global, profile, or key spend caps (`log` / `block`) |
| `alerts` | Firing/resolved alerts with dedup key, severity, and acknowledgement state |
| `settings` | Key/value store holding DB-backed `gateway_config:*` JSON sections and runtime switches |
| `cost_plugin_cache` | Cached background scrape results for provider balances & subscriptions |
| `routing_decisions` | Auditable log of Smart Routing selections (mode, effort tier, chosen vs original step) |
| `conversations` | Conversation index (profile, title, summary, call/token/cost rollups) |
| `conv_messages` | Captured per-turn user/assistant/tool messages (`content` capped at 64 KiB with `content_len`/`truncated`) |
| `conv_anchors` | Profile-scoped message hashes for headerless conversation matching |
| `conv_payloads` | Content-addressed zstd-compressed `content`/`tool_calls`/`reasoning` payload blobs (SHA-256) |
| `conv_payload_refs` | Per-message occurrence refs to payload digests; reads verify and decode them |
| `audit_logs` | Redacted control-plane mutation log (actor, action, detail, IP) |

---

## 7. Security Model

- **Fail-closed admin startup:** `LCP_ADMIN_TOKEN` must be set (unless explicitly overridden with `LCP_ALLOW_ANONYMOUS_ADMIN=1` for throwaway local dev). Partial OIDC configs refuse to start rather than silently degrading.
- **Credential encryption at rest:** Upstream provider API keys are Fernet-encrypted with `LCP_SECRET_KEY` before reaching SQLite. Plaintext keys are never returned by any HTTP endpoint or audit log.
- **SSRF protection (`src/server/api/common.py`):** Every operator-supplied URL (provider test, model discovery, Smart Routing classifier calls) is DNS-resolved and checked against private/loopback/link-local ranges. Local servers (Ollama, vLLM, llama.cpp) require explicit CIDR allowlisting via `LCP_SSRF_ALLOWLIST` (e.g., `192.168.1.0/24`).
- **Audit redaction (`src/api/audit.py`):** Any key containing `key`, `secret`, `token`, `password`, `credential`, or `authorization` is scrubbed to `[REDACTED]` before writing to `audit_logs`.
- **Read-only estate boundary:** When `LCP_PROFILES_DIR` is mounted in estate mode, it is mounted `:ro` so the control plane can observe agent profiles without ever mutating agent state.
