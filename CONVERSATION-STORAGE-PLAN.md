# Conversation storage execution plan

## Safety rules

- Never modify `/your/data/app/lcp/data/costs.db` during development or testing.
- Preserve the original database main file and WAL together. The historical swap script is unsafe: never run it to roll back because it drops the current WAL.
- Take private online backups; verify `integrity_check`, foreign keys, rollups, ordered message fields, tool relationships and accounting before promotion.
- No content, credentials or reasoning text in gate reports.

## Phase 0 — Historical fidelity recovery (offline)

Deliverable: `scripts/recover_conversations.py` and fixtures.

- Input `--restored`: isolated copy of pre-compaction DB with its WAL; input `--current`: private snapshot of post-compaction DB; `--boundary-id`: compact baseline id (prod 329513).
- Require current rows with id <= boundary to belong to restored history and current rows > boundary to be strictly newer post-cutover captures.
- Candidate preserves every restored occurrence in original id order, appends new rows in current id order, and renumbers seq densely per conversation. Identical payloads are never collapsed.
- Preserve all non-message tables and rollup fields verbatim; recompute only message counters.
- Write evidence for ambiguous replay rows and metadata-only variants. Exit nonzero and withhold candidate on mismatch.
- Rollback: inputs read-only; delete private candidate/evidence on failure; production untouched.

## Phase 1 — Capture correctness

Deliverable: fixes in `src/api/conv_store.py` plus tests.

- Replay identity includes full ordered message identity, including tool calls and reasoning when present; preserve repeated legitimate turns and distinguish replayed prefixes from new turns.
- Headerless identity requires unambiguous profile-scoped evidence; avoid merging conversations on a single generic message.
- Keep historical tool-name enrichment compatible with stored hashes without rewriting old rows.
- Capture concurrency and truncation remain fail-open for requests; storage mode errors must be loud in tests.
- Rollback: deploy previous image tag; schema additions backward compatible.

## Phase 2 — Dual-write compressed payloads

Deliverable: payload store module, schema, offline backfill/verify/reclaim CLI, integration in `conv_store.py`.

- Add content-addressed compressed payload table keyed by SHA-256 and occurrence reference columns on `conv_messages`.
- Modes via env: `LCP_CONVERSATION_STORAGE=legacy|dual|compressed`; codec/level/threshold env-configured. Default remains `legacy` until rollout.
- Dual mode writes legacy columns and compressed references atomically; decoded read must exactly equal legacy content. Empty and NULL remain distinct.
- Backfill is bounded/resumable, verifies digest/size/decoded bytes; no source rows deleted.
- Compressed reads fall back to legacy if no reference; corrupt payloads fail explicitly rather than silently blanking.
- Rollback from compressed mode: switch reads to dual/legacy after all compressed rows have legacy columns; hydrate before downgrade. Never drop legacy before observation and verified backup.

## Phase 3 — Verification and benchmarks

- Integrity: `quick_check`, `integrity_check`, `foreign_key_check`.
- Fidelity: ordered occurrence count, multiplicity, decoded fields, tool links, content hashes, rollups, request/routing accounting.
- Rollback: rehearse legacy/dual/compressed transitions on copies, including corrupt payload and missing dependency paths.
- Performance: capture latency, transcript page latency, memory, compression ratio and disk growth vs legacy.
- Stop if any unexplained difference or request-path failure.

## Phase 4 — Production rollout (only after gates)

- Keep existing rollback image tag and preserve current data directory state via online snapshot.
- Build image containing `zstandard`, enable dual writes only (no legacy deletion), recreate through compose without `down`.
- Verify mounts, image id, alembic head, health, authenticated APIs, capture identity and ordered transcript comparison.
- Observe; schedule backfill in small transactions; verify; then consider compressed reads. Record rollback lever (env flip + previous image) before changing.
- Cold archive: only when compressed growth exceeds capacity; checksummed immutable archives + rehydration verification before any eviction.
- Incremental vacuum: only when recurring free pages justify offline rebuild; current free list is zero.
