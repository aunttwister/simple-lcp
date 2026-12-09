# Smart Routing Guide

`simple-lcp` replaces brittle benchmark tables and local embedding models with a transparent **2-mode Smart Routing** system configured per profile.

---

## 1. The Two Modes

Choose a mode per profile on **Profiles → `<profile>` → Chain & Routing**:

| Mode | Extra AI Call? | How it picks the step | Best for |
|---|---|---|---|
| **Static** | None | Follows your ordered chain from step #1 down, failing over on errors/timeouts. | Deterministic workloads, single-model lanes, strict compliance |
| **Auto Tier** | 1 tiny call on Turn 1 | Classifies the prompt's effort level (`trivial` · `standard` · `complex`) via your global classifier model, caches the tier for the conversation, and routes to the model mapped to that tier. | Cost optimization across mixed daily chat, coding, and deep reasoning |

> Every mode respects the **circuit breaker**, **context-window pre-flight checks**, and **automatic chain failover**. Even if a classifier fails or times out, routing fails open to `standard` (or step #1) — never breaking inference.

---

## 2. How `Auto Tier` Works Under the Hood

1. **Structural signals (0 ms):** Before calling any model, LCP inspects the request for structural cues (`vision` images attached, `has_tools`, short follow-ups) and evaluates any explicit deterministic `block` / `prefer` rules.
2. **Turn-1 Conversation Cache:** If the request carries a session ID (`x-opencode-session`) and LCP already classified Turn 1 for `(profile, conversation_id)`, LCP reuses the cached tier with **0 ms overhead** and **0 extra tokens** for the rest of the conversation.
3. **Closed-Set Turn-1 Classification:** On a fresh conversation, LCP builds the **exact closed label set** for that profile before calling the global **Routing classifier** configured in **Settings**:
   - **Mapped tiers only:** If you only mapped 2 tiers (e.g. `trivial` + `complex` for a binary fast-vs-smart split), the prompt and parser *only* allow those 2 labels — never wasting a pick on an unmapped tier.
   - **Zero-call short-circuit:** If a profile maps ≤1 distinct model and has no custom rule labels, LCP skips the classifier HTTP call completely (0 ms, 0 tokens).
   - **Custom rule labels:** If you define explicit `prefer` / `block` rules with custom `task` labels on an `Auto Tier` profile (e.g. `sql`, `docs`), those exact labels are included in the closed set so the classifier can trigger your rules without bringing back taxonomies or embeddings.
   - **Strict validation & fail-open:** The classifier prompt (~40 input tokens, `max_tokens: 10`, `temperature: 0`, strict timeout default `1500 ms`, SSRF-checked) requires a single label from that exact list. Any unrecognized output, timeout, or error fails open cleanly to `standard` (or step #1 of the chain).
4. **Tier → Model → Healthy Provider:** LCP looks up the model you mapped to that tier on the profile's **Chain & Routing** tab, places healthy providers serving that model first (cheapest healthy first), and keeps the rest of the pool behind it as automatic failover.
5. **Auditability:** Every routing decision is persisted to `routing_decisions` and visible in **Traffic → Decisions** (showing mode, tier, classifier latency, cache hit vs live call, and chosen vs default step).

---

## 3. Setting Up `Auto Tier` in 2 Minutes

### Step 1 — Configure the global classifier (`/settings`)
1. Open **Settings → Routing classifier**.
2. Pick a fast, inexpensive `(provider, model)` already registered on your **Providers** page — for example:
   - Local: `ollama / qwen2.5-3b` or `local / glm-flash` (zero marginal cost, ~40–120 ms)
   - Cloud: `deepseek / deepseek-v4-flash`, `openai / gpt-4o-mini`, `google / gemini-2.5-flash-lite`, or `anthropic / claude-haiku`
3. Set the timeout (default `1500 ms`).
4. Click **Save**, then use the built-in **Test classifier** box with sample prompts (e.g. `"hi there"`, `"write a Python script to parse CSV"`, `"design a distributed consensus protocol"`) to verify latency and classification accuracy live.

### Step 2 — Enable `Auto Tier` on a profile (`/profiles/<name>`)
1. Ensure the profile's **Fallback Pool** includes all 3 models you want to route between (e.g. a fast cheap model, a daily workhorse, and a frontier reasoning model).
2. Select **Auto Tier** in the **Routing Mode** selector.
3. Assign each effort slot:
   - **Trivial** → cheap/local fast model (greetings, quick summaries, reformatting)
   - **Standard** → balanced daily driver (feature implementation, debugging, Q&A)
   - **Complex** → top reasoning/frontier model (architecture, multi-file refactors, hard proofs)
4. Click **Save routing**.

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
```

---

## 5. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Every request lands on `standard` | Classifier timed out, returned an error, or wasn't configured yet | Check **Traffic → Decisions** (`note` column shows the exact fallback reason) and run **Test classifier** in **Settings**. |
| Classifier fails with SSRF error | Classifier points at a LAN/localhost model server not in `LCP_SSRF_ALLOWLIST` | Add the server's CIDR (e.g. `192.168.1.0/24`) to `LCP_SSRF_ALLOWLIST` in `.env` and restart. |
| Tier mapped model wasn't selected | The mapped model isn't in the profile's active fallback pool or its provider is tripped/dead | Add the `(provider, model)` step to the profile's **Fallback Pool** or check **Providers → Health & Failovers**. |
| Turn 2 didn't re-classify | Intentional Turn-1 caching for the conversation | Start a new conversation (new session ID) when switching to a completely different task complexity. |
