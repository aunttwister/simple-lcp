# Smart Routing Guide

`simple-lcp` replaces brittle benchmark tables and local embedding models with a transparent **3-mode Smart Routing** system configured per profile.

---

## 1. The Three Modes

Choose a mode per profile on **Profiles → `<profile>` → Chain & Routing**:

| Mode | Extra AI Call? | How it picks the step | Best for |
|---|---|---|---|
| **Static** | None | Follows your ordered chain from step #1 down, failing over on errors/timeouts. | Deterministic workloads, single-model lanes, strict compliance |
| **Auto Tier** | 1 tiny call per distinct classification input | Classifies the prompt's effort level (`trivial` · `standard` · `complex`) via your global classifier model, caches the classification by input (300 s TTL, bounded LRU), and routes to the model mapped to that tier. | Cost optimization across mixed daily chat, coding, and deep reasoning |
| **Auto Intent** | 1 ranked call per distinct classification input | Sends **your own intents** to the classifier, which returns a percentage ranking plus a *proposed* intent; routes to the model mapped to the proposed intent, caches the classification by input, and recommends rules for the intents proposed most often. | Profiles whose work splits into a few well-defined task types you want to route by name |

> Every mode respects the **circuit breaker**, **context-window pre-flight checks**, and **automatic chain failover**. Even if a classifier fails or times out, routing fails open to `standard` (or step #1) — never breaking inference.

---

## 2. How `Auto Tier` Works Under the Hood

1. **Structural signals (0 ms):** Before calling any model, LCP inspects the request for structural cues (`vision` images attached, `has_tools`, short follow-ups) and evaluates any explicit deterministic `block` / `prefer` rules.
2. **Request-Scoped Classification Cache:** The classification result is cached in a bounded process-local LRU (default 300 s TTL, 8192 entries, single-flight) keyed by classification **input only** — profile, mode, prompt version, extracted text, allowed labels, label descriptions and classifier backend/provider/model. It never includes conversation id, timestamps, balances, capacity or provider health, so a follow-up instruction in the same conversation is re-classified while a repeated identical instruction reuses the cached result without another classifier call.
3. **Closed-Set Classification:** On a cache miss, LCP builds the **exact closed label set** for that profile before calling the global **Routing classifier** configured in **Settings**:
   - **Mapped tiers only:** If you only mapped 2 tiers (e.g. `trivial` + `complex` for a binary fast-vs-smart split), the prompt and parser *only* allow those 2 labels — never wasting a pick on an unmapped tier.
   - **Zero-call short-circuit:** If a profile maps ≤1 distinct model and has no custom rule labels, LCP skips the classifier HTTP call completely (0 ms, 0 tokens).
   - **Custom rule labels:** If you define explicit `prefer` / `block` rules with custom `task` labels on an `Auto Tier` profile (e.g. `sql`, `docs`), those exact labels are included in the closed set so the classifier can trigger your rules without bringing back taxonomies or embeddings.
   - **Strict validation & fail-open:** The classifier prompt (~40 input tokens, `temperature: 0`, completion budget 900 tokens to accommodate reasoning-capable classifiers, timeout default `5000 ms`, SSRF-checked) requires a single label from that exact list. Any unrecognized output, timeout, or error fails open cleanly to `standard` (or step #1 of the chain).
4. **Tier → Model → Healthy Provider:** LCP looks up the model you mapped to that tier on the profile's **Chain & Routing** tab, places healthy providers serving that model first (cheapest healthy first), and keeps the rest of the pool behind it as automatic failover.
5. **Auditability:** Every routing decision is persisted to `routing_decisions` and visible in **Traffic → Decisions** (showing mode, tier, classifier latency, cache hit vs live call, and chosen vs default step).

### How `Auto Intent` differs

`Auto Intent` reuses the same request-scoped classifier call, cache, SSRF guard, and fail-open path as `Auto Tier`. Three things change:

1. **The label set is yours.** Instead of the fixed `trivial · standard · complex` vocabulary, the closed set is the `{intent: model}` map you define on the profile. Each intent routes to the model you pick for it.
2. **The reply is a ranking, not one word.** The classifier returns a percentage for *every* intent (e.g. `code: 60`, `qa: 30`, `docs: 10`) plus a `proposed:` line. LCP acts on the argmax (`proposed`) and persists both the proposed intent (`routing_decisions.base_intent`) and the full ranking (`semantic_json`).
3. **It recommends rules.** The **Recommended rules** panel aggregates the proposed intents most → least and offers a one-click `prefer` rule for each. A rule makes that intent route deterministically *before* the classifier runs — so a recurring misclassification becomes a hard rule instead of a per-request guess. Rules are only ever added when you click.

Two safety valves:
- **Default intent:** if the classifier errors or returns nothing usable, routing falls back to this intent's model (then the static chain head).
- **Margin gate** (`0` = off): if the top two intents are within this fraction (e.g. `0.15`), the request is treated as a coin flip and the **static chain head stands** rather than reordering. This is the honest guard against a low-confidence ranked pick.

---

## 2b. Mode flow diagrams

### Static — deterministic chain walk

```mermaid
flowchart TD
    A[Request arrives] --> B{Deterministic rules?<br/>block / prefer}
    B -- prefer matches --> C[Rule model placed first]
    B -- no match --> D[Ordered chain<br/>step 1, 2, 3 ...]
    C --> D
    D --> E{Step healthy?<br/>circuit breaker + context pre-flight}
    E -- yes --> F[Serve from this step]
    E -- no / timeout / 5xx --> G[Fail over to next step]
    G --> E
    G -. exhausted .-> H[Request fails upstream-clean]
```

No classifier, no cache, no extra AI call: the same request always walks the same chain. `routing_decisions.path` = `static`.

### Auto Tier — request-scoped effort classification

```mermaid
flowchart TD
    A[Request arrives] --> B{Structural signals<br/>vision / tools / short follow-up}
    B --> C{Classification input cached?<br/>300 s TTL}
    C -- hit --> D[Reuse cached classification<br/>0 ms, 0 tokens]
    C -- miss --> E[Build closed label set<br/>mapped tiers + custom rule labels]
    E --> F[Global classifier call<br/>~40 tok in · max_tokens 900 · temp 0 · 5000 ms]
    F --> G{Single valid label?}
    G -- yes --> H[Tier: trivial / standard / complex]
    G -- timeout / error / unknown --> I[Fail open to standard<br/>or chain step 1]
    H --> J[Place tier's model first<br/>cheapest healthy provider]
    D --> J
    I --> J
    J --> K[Serve + record path:<br/>auto_tier / auto_tier_cached / auto_tier_fallback]
```

One tiny call per distinct classification input; repeat inputs within the 300 s TTL cost nothing, while a different instruction is classified again.

### Auto Intent — request-scoped ranked intents

```mermaid
flowchart TD
    A[Request arrives] --> B{Classification input cached?<br/>300 s TTL}
    B -- hit --> C[Reuse cached ranking + proposed intent<br/>0 ms, 0 tokens]
    B -- miss --> D[Build prompt:<br/>profile's intents + % ranking + proposed line]
    D --> E[Global classifier call<br/>max_tokens max(900, min(2000, 250+200xlabels)) · temp 0]
    E --> F{finish_reason stop<br/>and parseable content?}
    F -- no: reasoning ate the budget --> G[Fail open to DEFAULT intent<br/>path auto_intent_fallback]
    F -- yes --> H[Parse ranking + proposed winner]
    H --> I{Top two within margin_gate?}
    I -- yes, gate > 0 --> J[Static chain head stands]
    I -- no --> K[Route to proposed intent's model<br/>path auto_intent]
    C --> K
    J --> K
    K --> L[Persist proposal:<br/>base_intent + semantic_json ranking<br/>cached + fallback turns excluded]
    L --> M[Recommended rules panel<br/>one-click prefer rule - never auto-added]
```

The full wire reference — exact prompt, request envelope, verbatim response — is in [AUTO_INTENT.md](AUTO_INTENT.md).

---

## 3. Setting Up `Auto Tier` in 2 Minutes

### Step 1 — Configure the global classifier (`/settings`)
1. Open **Settings → Routing classifier**.
2. Pick a fast, inexpensive `(provider, model)` already registered on your **Providers** page — for example:
   - Local: `ollama / qwen2.5-3b` or `local / glm-flash` (zero marginal cost, ~40–120 ms)
   - Cloud: `deepseek / deepseek-v4-flash`, `openai / gpt-4o-mini`, `google / gemini-2.5-flash-lite`, or `anthropic / claude-haiku`
3. Set the timeout (default `5000 ms`).
4. Click **Save**, then use the built-in **Test classifier** box with sample prompts (e.g. `"hi there"`, `"write a Python script to parse CSV"`, `"design a distributed consensus protocol"`) to verify latency and classification accuracy live.

### Step 2 — Enable `Auto Tier` on a profile (`/profiles/<name>`)
1. Ensure the profile's **Fallback Pool** includes all 3 models you want to route between (e.g. a fast cheap model, a daily workhorse, and a frontier reasoning model).
2. Select **Auto Tier** in the **Routing Mode** selector.
3. Assign each effort slot:
   - **Trivial** → cheap/local fast model (greetings, quick summaries, reformatting)
   - **Standard** → balanced daily driver (feature implementation, debugging, Q&A)
   - **Complex** → top reasoning/frontier model (architecture, multi-file refactors, hard proofs)
4. Click **Save routing**.

### Auto Intent setup (same 2 minutes)

Prerequisite: configure the global classifier in **Settings** exactly as above — Auto Intent uses the same one.

1. Select **Auto Intent** in the **Routing Mode** selector.
2. Add one row per intent: a lowercase label (`code`, `qa`, `docs`, …) and the model it routes to. Only models already in the profile's **Fallback Pool** are selectable.
3. Pick a **Default intent** (the no-match fallback) and, optionally, a **Margin gate** (`0.15` is a reasonable start; `0` disables it).
4. Click **Save routing mode**. After a few real requests, open **Recommended rules** and click **+ Add rule** on any intent the classifier keeps proposing — that converts it into a deterministic rule.

---

## 4. Configuring via HTTP API

```bash
# 1. Inspect current Smart Routing config & available models
curl -s http://localhost:8734/api/routing/smart \
  -H "Authorization: Bearer $LCP_ADMIN_TOKEN"

# 2. Set the global classifier
curl -s -X POST http://localhost:8734/api/routing/smart/classifier \
  -H "Authorization: Bearer $LCP_ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"provider": "deepseek", "model": "deepseek-v4-flash", "timeout_ms": 1500}'

# 3. Live-test the classifier
curl -s -X POST http://localhost:8734/api/routing/smart/test \
  -H "Authorization: Bearer $LCP_ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "Refactor this lock-free ring buffer to fix ABA hazards"}'

# 4. Configure a profile for Auto Tier
curl -s -X POST http://localhost:8734/api/routing/smart/profile \
  -H "Authorization: Bearer $LCP_ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "profile": "coder",
    "mode": "auto_tier",
    "tiers": {
      "trivial": "deepseek-v4-flash",
      "standard": "deepseek-v4-pro",
      "complex": "claude-sonnet-5"
    }
  }'

# 5. Configure a profile for Auto Intent (intent -> model, default, margin gate)
curl -s -X POST http://localhost:8734/api/routing/smart/profile \
  -H "Authorization: Bearer $LCP_ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "profile": "coder",
    "mode": "auto_intent",
    "intents": {"code": "deepseek-v4-pro", "qa": "deepseek-v4-flash", "docs": "deepseek-v4-flash"},
    "default": "code",
    "margin_gate": 0.15
  }'

# 6. Most->least proposed intents (feeds the Recommended rules panel)
curl -s "http://localhost:8734/api/routing/smart/intent-proposals?profile=coder" \
  -H "Authorization: Bearer $LCP_ADMIN_TOKEN"
```

---

## 5. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Every request lands on `standard` | Classifier timed out, returned an error, or wasn't configured yet | Check **Traffic → Decisions** (`note` column shows the exact fallback reason) and run **Test classifier** in **Settings**. |
| Classifier fails with SSRF error | Classifier points at a LAN/localhost model server not in `LCP_SSRF_ALLOWLIST` | Add the server's CIDR (e.g. `192.168.1.0/24`) to `LCP_SSRF_ALLOWLIST` in `.env` and restart. |
| Tier mapped model wasn't selected | The mapped model isn't in the profile's active fallback pool or its provider is tripped/dead | Add the `(provider, model)` step to the profile's **Fallback Pool** or check **Providers → Health & Failovers**. |
| A repeated instruction didn't call the classifier | Intentional request-scoped cache hit within the 300 s TTL (classification input matches) | Wait for the TTL, or change the instruction/labels; the cached classification is shown as `cached` in **Traffic → Decisions** and `classification_source` |
| A follow-up was routed as the first turn expected | Classification is keyed by request input, not conversation; check that the newest genuine user instruction was extracted and the classifier did not fail open | Inspect the decision row's path (`auto_tier` / `auto_tier_cached` / `auto_intent_cached` / fallback) and `semantic_json`; test the classifier in **Settings** |
| Auto Intent always takes the static head | Margin gate is suppressing, no intent maps to a pool model, or the classifier errored | Check the `note` in **Traffic → Decisions** (`auto_intent_margin_gate` / `auto_intent_skipped` / `auto_intent_fallback`); lower the gate, confirm each intent maps to a model in the pool, and run **Test classifier**. |
| Recommended rules is empty | No requests routed through Auto Intent yet, or the DB was cleared | Send a few real requests in Auto Intent mode; proposals are read from `routing_decisions.base_intent`. |
