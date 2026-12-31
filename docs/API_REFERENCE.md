# HTTP API Reference

`simple-lcp` exposes two cleanly separated surfaces on port `8734`:

1. **Proxy surface (`/<profile>/v1/...`)** — authenticated by **virtual API keys** (`Authorization: Bearer lcp-...`) when `auth_required` is enabled on the profile. Admin cookies do **not** authorize proxy calls.
2. **Control-plane surface (`/api/...`, HTML pages)** — authenticated by **admin session cookie** (`POST /admin/login`), **OIDC SSO**, or **`Authorization: Bearer <LCP_ADMIN_TOKEN>`** for scripts and desktop widgets.

Unauthenticated health endpoints: `GET /health` and `GET /metrics` (disclose profile names, provider health states, and Prometheus counters — never secrets or prompts).

---

## 1. Proxy Endpoints (OpenAI-Compatible)

| Method | Path | Description |
|---|---|---|
| `POST` | `/<profile>/v1/chat/completions` | Proxy chat completions (streaming SSE and non-streaming) through `<profile>`'s chain, tool policy, budget check, and Smart Routing. Automatically translates to Anthropic `/messages` when targeting Claude models. |
| `GET` | `/<profile>/v1/models` | List models available on `<profile>` with context-window metadata. |
| `GET` | `/v1/models` | List all configured profiles and models (used by VS Code Copilot LLM Gateway). |

Optional client headers:
- Conversation identifier (used for multi-turn conversation grouping in **Traffic**, never for Smart Routing classification caching): `x-lcp-conversation-id` and `x-lcp-session-id` take priority, then `x-opencode-session`, `x-session-id`, `x-conversation-id`, `x-claude-code-session-id`, `x-client-session-id`, `x-codex-session-id`, `x-pi-session-id`, `x-chat-session-id`, `session-id`, `conversation-id`. Names are matched case-insensitively; values are trimmed of surrounding whitespace/quotes and ignored if empty, over 200 characters, or containing control characters. A client may instead send `conversation_id`/`session_id`/`thread_id` (or camelCase forms) in the JSON body, at top level or inside `metadata`/`extra_body`; without either, LCP matches stored message-history anchors scoped to the profile.
- `X-Agent-Generated`: `true` / `false` (tri-state agent provenance marker).
- `X-Agent-Identity`: free-text caller identifier (e.g. `hermes-l2`, `opencode`).

---

## 2. Health, Status Bar & Observability

| Method | Path | Auth | Description |
|---|---|---|---|
| `GET` | `/health` | Public | Liveness/readiness JSON (`status`, `profiles`, per-provider health states). |
| `GET` | `/metrics` | Public | Prometheus text exposition format (requests, tokens, cost, errors, breaker state, alerts). |
| `GET` | `/api/status/bar` | Admin | Compact JSON summary for desktop status bars (Quickshell / Waybar): `status` (`ok`/`degraded`/`alert`), `active_streams`, `providers.{healthy,degraded,dead,total}`, `today.{cost_usd,requests}`, `active_alerts`, `version`. |
| `GET` | `/api/in-progress` | Admin | Currently executing in-flight requests. |
| `GET` | `/api/audit` | Admin | Paginated redacted control-plane change log. |

---

## 3. Providers & Capabilities

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/providers` | List configured providers, declared/inferred types, models, and whether credentials are stored. |
| `POST` | `/api/providers` | Create a provider (`name`, `api_base`, `models`, optional `type`, optional `api_key`). |
| `PUT` | `/api/providers/<name>` | Update a provider's URL, models, type, or stored encrypted API key. |
| `DELETE` | `/api/providers/<name>` | Delete a provider (refuses with `409` if it would empty a profile chain unless `?force=1`; cascades health rows). |
| `POST` | `/api/providers/<name>/rename` | Rename a provider across chains, credentials, types, and health rows. |
| `POST` | `/api/providers/test` | Live-test a provider endpoint + key (SSRF-checked). |
| `POST` | `/api/providers/discover` | Query `<api_base>/models` to auto-discover served models (SSRF-checked). |
| `GET` | `/api/providers/health` | Per-provider/profile uptime, latency, and circuit-breaker state. |
| `POST` | `/api/providers/probe` | Trigger an immediate active health probe cycle. |
| `POST` | `/api/circuit-breaker/reset` | Manually reset a tripped circuit breaker to `healthy`. |
| `GET` / `POST` | `/api/models/limits` | Read or update model capability flags (`supports_vision`, thinking, `context_window`). |
| `POST` | `/api/models/limits/probe` | Probe a model with a fixture image to verify vision support live. |

---

## 4. Profiles & Virtual API Keys

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/profiles` | List all profiles, chains, descriptions, tool policies, and budgets. |
| `POST` | `/api/profiles` | Create a new profile. |
| `PUT` | `/api/profiles/<name>` | Update a profile's chain, `forbidden_tools`, `auth_required`, or description. |
| `DELETE` | `/api/profiles/<name>` | Delete a profile. |
| `PUT` | `/api/profiles/<name>/chain/reorder` | Reorder or toggle chain steps in-place. |
| `GET` / `PUT` | `/api/profiles/<name>/budget` | Read or set a profile's monthly USD budget and action (`log` / `block`). |
| `GET` / `POST` | `/api/keys` | List or mint scoped virtual API keys (raw key returned once at creation). |
| `POST` | `/api/keys/<id>/rotate` | Rotate an API key. |
| `DELETE` | `/api/keys/<id>` | Revoke and remove an API key. |

---

## 5. Smart Routing & Settings

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/routing/smart` | Global classifier config (incl. `backends` and `classification_cache` snapshot), per-profile 3-mode configs, and selectable `(provider, model)` list. |
| `POST` | `/api/routing/smart/classifier` | Save global classifier (`backend`, `provider`, `model`, `timeout_ms`). `backend` ∈ `chat_completion` (default), `embedding`, `decision_model`. |
| `POST` | `/api/routing/smart/test` | Live-test the global classifier on a sample prompt (`{"prompt": "..."}`). |
| `POST` | `/api/routing/smart/profile` | Set a profile's mode (`static` / `auto_tier` / `auto_intent`), tier map, and (auto_intent) intent→model map + default + margin gate. |
| `GET` | `/api/routing/smart/intent-proposals?profile=` | Most→least proposed intents for a profile (auto_intent), for rule recommendations. |
| `POST` | `/api/routing/smart/intent-test` | Live ranked-intent classification: `{profile, message}` → proposed intent + full percentage ranking. Read-only; requires the profile to have intents configured. |
| `GET` | `/api/routing/status` | Routing snapshot including `per_profile` modes and recent `routing_decisions`. |
| `GET` | `/api/routing/intent-metrics?hours=24&reset=1` | Auto Intent v2 observability: live classification/selection/exclusion counters + DB window (source/intent/selection-reason distributions, classifier latency p50/p95, served-mismatch rate). `reset=1` zeroes the live counters. |
| `POST` | `/api/routing/rules` | Save deterministic `prefer` / `block` rules. |
| `GET` / `POST` | `/api/settings` | Read or update gateway runtime settings (cost-cache TTL, stream admission limits). |
| `GET` / `POST` | `/api/settings/conversations` | Read or update automatic conversation titling schedule and model. |
| `POST` | `/api/settings/conversations/title` | Trigger an immediate conversation titling pass. |

---

## 6. Traffic, Spend, Alerts & Evidence

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/conversations` | Paginated conversation list with profile and text filters. |
| `GET` | `/api/conversations/messages` | Transcript messages for a conversation (`?id=...`), decoded from compressed payload refs when present. |
| `GET` | `/api/logs` | Paginated request log (`profile`, `provider`, `status`, `sort`). |
| `GET` | `/api/usage/stats` | Aggregated spend, tokens, cache savings, and series by provider/profile/model. |
| `GET` / `POST` | `/api/budgets` | List or create global/profile/key budgets (`PUT`/`DELETE /api/budgets/<id>`). |
| `GET` | `/api/alerts` | Alert history (`GET /api/alerts/active` for currently firing alerts). |
| `POST` | `/api/alerts/<id>/acknowledge` | Acknowledge an alert. |
| `POST` | `/api/alerts/webhook/test` | Send a test webhook notification. |
| `POST` | `/api/evidence/export` | Generate a signed Ed25519 compliance evidence bundle (`GET /api/evidence/download`, `GET /api/evidence/public-key`). |
