# Auto Intent — intent classification reference

How the `auto_intent` Smart Routing mode classifies a request, the exact wire format of the
classifier call, and what the gateway does with the response. For the user-facing setup see
[SMART_ROUTING.md](SMART_ROUTING.md); endpoint contract is in [API_REFERENCE.md](API_REFERENCE.md).

## How it works (Auto Intent v2)

1. A profile in `auto_intent` mode carries a closed label set: `intents` (label → model),
   `default` (no-match fallback), optional `margin_gate` (0 = off) and `shadow` (classify +
   record, never reorder).
2. **Request-scoped classification.** The gateway classifies the newest genuine user
   instruction (`harness_messages.extract_intent_text`, so tool traffic is skipped) against the
   profile's configured taxonomy. The result (label + full ranking) is cached in a bounded
   process-local LRU: TTL 300 s, max 8192 entries, single-flight (`classification_cache.py`).
   The cache key covers classification INPUT only — profile, mode, prompt version, text,
   labels, descriptions, classifier backend/provider/model. It never includes conversation id,
   timestamps, balances, capacity or provider health. The old Turn-1 conversation-sticky cache
   is gone; `get_cached_intent`/`set_cached_intent` remain as deprecated no-ops.
   Failed classifications are not cached.
3. **Classification is separate from governance.** On every request — cache hit or miss — the
   chain is put through `routing_governance.apply_hard_constraints`: unregistered/disabled
   providers, open circuit breakers (keyed on the RESOLVED provider base URL, fixing the old
   model-id identity defect), provider budgets, vision capability, context window and
   in-flight saturation. Saturated local-sparks is deprioritised to the tail, never silently
   dropped; a local-only chain is never completed with cloud steps.
4. **Selection.** Operator `prefer` rules outrank the classifier. Otherwise the proposed
   intent's model is placed first when it is eligible; if it is excluded the request still
   carries that intent label, and selection degrades to the `default` intent's model
   (`intent_map_unavailable_default`) or the static head (`intent_map_unavailable`). If the top
   two intents are within `margin_gate` the static head stands (`auto_intent_margin_gate`) —
   the gate is re-evaluated from the current ranking on cache hits too.
5. **Backends.** `IntentClassifier` (`intent_classifier.py`) has three selectable backends:
   `chat_completion` (default; DeepSeek Flash via the existing `deepseek` provider),
   `embedding` (label-prototype cosine similarity) and `decision_model` (structured decision
   endpoint). Configure via `POST /api/routing/smart/classifier {backend, provider, model,
   timeout_ms}`; `GET /api/routing/smart` also returns `backends` and `classification_cache`.
6. Failures fail **open** to the `default` intent's model with governance still applied.
   Decision paths: `auto_intent`, `auto_intent_cached`, `auto_intent_fallback`,
   `auto_intent_margin_gate`, `auto_intent_shadow`; `shadow` records
   `selection_reason="shadow"`.
7. **Trusted worker hints.** `X-LCP-Agent-Role`, `X-LCP-Worker-Class`, `X-LCP-Agent-Id` are
   read only when the caller presents an authenticated API key (or loopback/trusted address),
   enter the classifier input as a hint line, and can never grant permissions or exclude
   providers.
8. **Observability.** `routing_decisions` gains classification_* (source, confidence, margin,
   latency, backend/provider/model, cost), selection_reason, excluded_json, agent_role and
   served_* columns (alembic 046) so "selected X, served Y" is a recorded failover. Prometheus
   lines are appended to `/metrics`; `GET /api/routing/intent-metrics?hours=24` returns a JSON
   snapshot (live counters + DB window: source/intent/reason distributions, latency p50/p95,
   served mismatch rate). `?reset=1` zeroes the live counters.
9. **Queue discipline.** A client that disconnects while waiting for a provider slot is
   released immediately (`ClientDisconnectedError`, `provider_capacity_cancelled`) instead of
   burning the wait budget.

## The classification prompt

Built by `_build_intent_prompt()` (`src/api/smart_routing.py`) from the profile's labels and
auto-generated descriptions (`_intent_descriptions()`). Only the `Request:` line changes per call.

```text
Score how well this user request matches EACH intent from this exact list: agentic_multi_step, casual_chat, code_generation, debugging, planning, reasoning_chain, research_deep, unit_tests.
- agentic_multi_step: requests specifically about or requiring agentic multi step
- casual_chat: requests specifically about or requiring casual chat
- code_generation: requests specifically about or requiring code generation
- debugging: requests specifically about or requiring debugging
- planning: requests specifically about or requiring planning
- reasoning_chain: requests specifically about or requiring reasoning chain
- research_deep: requests specifically about or requiring research deep
- unit_tests: requests specifically about or requiring unit tests
Give a whole-number percentage for every intent (they should add up to about 100), one per line as `label: NN%`. Then give one final line `proposed: <label>` naming the single best-matching intent.
Use ONLY labels from [agentic_multi_step, casual_chat, code_generation, debugging, planning, reasoning_chain, research_deep, unit_tests]. Do not explain.

Request: The nightly backup cron failed with exit 137 - help me figure out whether OOM killed it.
```

Note the descriptions are generated from the label text, not curated — sharp sibling separation
(`debugging` vs `agentic_multi_step`) would benefit from per-intent custom descriptions.

## Request envelope

`classify_intent()` → `_post_chat_completions()` sends exactly this:

```json
{
  "model": "deepseek/deepseek-v4-flash",
  "messages": [{"role": "user", "content": "<prompt above>"}],
  "temperature": 0,
  "max_tokens": 730,
  "stream": false,
  "chat_template_kwargs": {"enable_thinking": false}
}
```

- URL: the provider's `api_base` + `/chat/completions` (e.g. `https://api.commandcode.ai/provider/v1/chat/completions`).
- Headers: `Content-Type: application/json`, `User-Agent: simple-lcp/0.7` — **the UA is load-bearing**:
  Cloudflare-fronted providers answer urllib's default `Python-urllib/x.y` with `403 / error 1010`
  before auth is evaluated.
- `max_tokens = min(1000, 250 + 60 × len(labels))`. Reasoning-capable classifiers burn the budget on
  `reasoning_content` first; a small budget yields `content: ""` and a guaranteed fail-open. Measured on
  deepseek-v4-flash with 8 intents: ~280 reasoning tokens average, up to 410; 730 leaves headroom.
- `chat_template_kwargs.enable_thinking` is sent for vLLM-style backends but is **not honored by all
  providers** — commandcode2 returns `reasoning_content` regardless. Do not rely on it; rely on the budget.

## Response shape (real, verbatim from commandcode2)

```json
{
  "id": "chatcmpl-req_azp111_01M9FCPTHC4E76NEKEJCQDDJ71",
  "object": "chat.completion",
  "created": 1796886719,
  "model": "deepseek/deepseek-v4-flash",
  "choices": [{
    "index": 0,
    "message": {
      "role": "assistant",
      "content": "agentic_multi_step: 2%\ncasual_chat: 0%\ncode_generation: 0%\ndebugging: 88%\nplanning: 1%\nreasoning_chain: 7%\nresearch_deep: 2%\nunit_tests: 0%\nproposed: debugging",
      "reasoning_content": "We need answer only labels percentages sum 100..."
    },
    "finish_reason": "stop"
  }],
  "usage": {
    "prompt_tokens": 286,
    "completion_tokens": 337,
    "total_tokens": 623,
    "prompt_tokens_details": {"cached_tokens": 0},
    "completion_tokens_details": {"reasoning_tokens": 274}
  }
}
```

### Parsing contract

- `choices[0].message.content` is parsed line-by-line: `label: NN%` → fraction; the final
  `proposed: <label>` line names the winner. Labels outside the profile's set are dropped.
- `finish_reason: "length"` + empty `content` = the fail-open case (reasoning consumed the budget);
  nothing is parsed, the default intent is used, and the path is `auto_intent_fallback`.
- `usage` is copied onto `IntentResult.usage` and surfaced by `POST /api/routing/smart/intent-test`,
  so per-classification cost is measured from the provider, not estimated.
- `reasoning_content` is discarded.

## Measured cost and accuracy (100-call live study, 2026-12-09, deepseek-v4-flash on commandcode2)

| Metric | Value |
|---|---|
| Calls / classified / fail-open | 100 / 94 / 6 (pre-fix budget) |
| Label accuracy | 92/94 = 97.9% (2 misses → a sibling intent) |
| Latency | p50 3.2 s · p95 5.5 s · max 9 s |
| Tokens per call | ~284 prompt + ~339 completion (~280 reasoning) |
| Cost | **$0.00025 per call** ($0.15/M in, $0.60/M out, zero cache hits) |
| Post-fix validation | 20/20 classified, 0 fail-open |

`deepseek-v4-flash-fast` spends 0 reasoning tokens and is cheaper to run, but had no price entry in
the registry at the time — unusable for costed routing until priced.
