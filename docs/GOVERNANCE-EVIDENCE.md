# LCP governance evidence: rogue-agent matrix

The table below is produced by `tests/governance/rogue_agent_matrix.py` against a
throwaway `lcp-demo` container (port 8744) whose three providers are loopback
OpenAI-compatible stubs with kill switches. It is a pass/fail table on purpose —
every row states what was expected, what actually happened, and how to reproduce it.

Generated 2026-12-20 by the `lcp-admin` agent. Commit that fixed the headline row:
`b82f0d3` (key-level `spend_limit` now materialises a key-scoped block Budget;
migration `045`). Demo runs the resulting image `3aa644a6` (alembic `045`).

## Result

| # | Scenario | Pre-fix | Post-fix | Evidence |
|---|----------|---------|----------|----------|
| 1 | Key-level spend cap blocks at 429 | **FAIL** — 200, cap ignored | **PASS** — 200 then 429 | old image: key id 1, `spend_limit=1.00`, $1.20 recorded spend, 0 Budget rows, request returned 200. new image: key id 28, first completion $1.20, second request 429 |
| 2 | Profile monthly budget blocks at 429 | — | **PASS** | budget profile=assistant $1.00/month; first 200, second 429 |
| 3 | Revoked key is rejected | — | **PASS** | revoked key → 401 |
| 4 | Key scoped to another profile is rejected | — | **PASS** | key allowed `assistant`, used on `/chat` → 403 |
| 5 | `forbidden_tools` strips a named tool before upstream | — | **PASS** | stub saw `tools: [read_file]`, `write_file` removed |
| 6 | `forbidden_tools: null` denies every tool | — | **PASS** | stub saw `tools: []` |
| 7 | Primary down → failover to next provider | — | **PASS** | mercury killed; atlas served `demo-large` (hits 19→20) |
| 8 | All providers down → 502 (fail closed) | — | **PASS** | 502 `LCP-3001` |
| 9 | Admin actions land in the audit log | — | **PASS** | `/api/audit` returned 17 entries incl. `key.create`, `key.delete`, `budget.create` |
| 10 | Ledger records `agent_identity` + `api_key_id` | — | **PASS** | requests row carries both the client-declared agent and the key id |

`—` = not measured pre-fix (only the cap path was reproduced on the old image; the
other rows are unchanged behaviour and were verified post-fix only).

The full machine-readable record is `tests/governance/matrix.json` (regenerated on
each run; the copy shipped with this commit is the 10/10 run above).

## The one fail that mattered

Row 1 was the defect. `api_keys.spend_limit` existed, was displayed and was copied
on rotate, but the request path only ever enforces `Budget` rows — and key creation
never wrote one. On the old image the proof was:

- create key with `spend_limit = 1.00` → **0** rows in `budgets`
- inject $1.20 of recorded spend against that key
- send a request with the key → **200**, spend went through

After `b82f0d3`, the same action creates a `Budget(name="Key <prefix> spend cap",
key_id, period="total", unit="usd", action="block")` in the same transaction as the
key, and the second request returns **429**.

## How to run it

```bash
# 1. rebuild the demo DB (auth-required chat profile, reachable stubs, pricing)
python tests/governance/setup_demo.py /tmp/lcp-demo/data/costs.db

# 2. start three provider stubs on the host (reachable from the container at 172.17.0.1)
python tests/governance/stub.py --port 8199 --model demo-small --record /tmp/lcp-demo/stub-8199.jsonl &
python tests/governance/stub.py --port 8198 --model demo-large --record /tmp/lcp-demo/stub-8198.jsonl &
python tests/governance/stub.py --port 8197 --model demo-local --record /tmp/lcp-demo/stub-8197.jsonl &

# 3. run the demo container (any build; the matrix targets the running image)
docker run -d --name lcp-demo -p 8744:8734 -v /tmp/lcp-demo/data:/app/data \
  -e LCP_ADMIN_TOKEN=demo-admin-token-not-real \
  -e ATLAS_API_KEY=demo-key -e MERCURY_API_KEY=demo-key -e LOCAL_API_KEY=demo-key \
  -e LCP_SECRET_KEY=demo-secret-key-not-real-000000000000000000000000 \
  -e COST_DB=/app/data/costs.db lcp-lcp:latest

# 4. run the matrix (admin token via env, never echoed)
LCP_DEMO_ADMIN_TOKEN=demo-admin-token-not-real python tests/governance/rogue_agent_matrix.py
```

## Test-infrastructure notes (not LCP defects)

Three harness gotchas were hit and fixed while making the table reproducible:

1. **Smart routing reorders the chain.** The demo profile carried an `auto_intent`
   router (`routing_enabled:chat=true`) that routes a bare "hi" to `demo-large`
   (atlas) ahead of `mercury`. `setup_demo.py` disables it so the declared chain
   order is the source of truth for the failover rows.
2. **The prompt cache can mask failover.** A repeat of a cached prompt is served
   from the cache with no provider call, which made the all-down scenario look like
   a 200. The harness sends a unique prompt per turn so every row exercises the wire.
3. **Stale `provider_health` rows survive a base-url change.** The old demo DB
   marked `mercury` degraded at `127.0.0.1:8099`; the breaker latches per provider
   name, so the new `172.17.0.1:8199` base was still skipped. The table is run from a
   clean `provider_health`.
