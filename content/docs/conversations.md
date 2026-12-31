# Harness-agnostic conversation capture

LCP records the conversation transcript for every chat request, regardless of which
harness sent it. A conversation is identified in this order:

1. **A session header** from any supported harness. Explicit LCP headers win.
2. **A session key in the JSON body** (`conversation_id`, `session_id`, `thread_id`,
   and their camelCase forms `conversationId`, `sessionId`, `threadId`), at the top
   level or inside `metadata` or `extra_body`.
3. **The message history itself** when the client sends no session identifier:
   LCP hashes the request's messages and matches them against anchors already
   stored for that profile. The first request opens an `auto-...` conversation;
   later requests with a unique matching conversation attach to it. A tie between
   conversations is not treated as continuation evidence and opens a new
   conversation instead.

## Supported headers

`x-lcp-conversation-id` and `x-lcp-session-id` are explicit LCP overrides. They take
priority over harness-native headers:

```
x-opencode-session
x-session-id
x-conversation-id
x-claude-code-session-id
x-client-session-id
x-codex-session-id
x-pi-session-id
x-chat-session-id
session-id
conversation-id
```

Header names are matched case-insensitively. Values are trimmed of surrounding
whitespace and quotes; an empty value, a value longer than 200 characters, or one
containing control characters is ignored. Otherwise the value is kept verbatim, so
an existing conversation continues to resolve under the same id it already had.

## What is captured

Each request appends its non-system messages and the assistant reply (including
recovered tool calls) to the conversation. Capture is fail-open: a storage error
logs `capture_failed` and never fails the request itself.

- Multimodal message content is reduced to its text parts, followed by
  `[N non-text part(s)]` when other parts were present.
- Ephemeral side-channel turns sent on the same session (for example OMP
  `composer-prediction` and `composer-recap` turns) are not stored.
- Ordered history matching skips messages already stored in order — a re-sent
  window, a compacted tail, or a replayed prefix — while preserving legitimate
  repeated turns. A reused `tool_call_id` is treated as a replay of that tool
  call or result, not a new turn.
- Message identity covers role, content, tool name/linkage, tool calls and
  reasoning. The hash uses the full content before the storage cap, so two long
  bodies sharing a prefix stay distinct.

## Storage

Conversations live in the gateway's SQLite database:

| Table | Contents |
|---|---|
| `conversations` | Rollup: profile, model, message/tool counts, activity timestamps, cost where available |
| `conv_messages` | Ordered message rows (`seq`, role, content, tool linkage, tool calls, reasoning, timestamps) |
| `conv_anchors` | Message hashes used to match headerless continuations, scoped by profile |
| `conv_payloads` | Content-addressed zstd-compressed payload blobs keyed by SHA-256 |
| `conv_payload_refs` | Per-message references to the `content`, `tool_calls` and `reasoning` payloads |

Message `content` is capped at 64 KiB per row. `content_len` records the true
length and `truncated` flags a capped row.

### Storage modes

`LCP_CONVERSATION_STORAGE` selects how message payload fields are written. The
default is `legacy`.

| Mode | `conv_messages` inline fields | Payload refs and compressed blobs |
|---|---|---|
| `legacy` | Written as before | Not written by capture |
| `dual` | Written, with decoded refs verified equal | Written; every field must round-trip exactly |
| `compressed` | `content`, `tool_calls`, `reasoning` left NULL | Written; reads decode from `conv_payloads` |

Compressed payloads use zstd level 3 and are deduplicated by SHA-256 of the raw
UTF-8 bytes. SQL NULL and the empty string remain distinct. Reads verify codec,
declared sizes, digest and UTF-8, and an inline/ref mismatch raises a payload
corruption error rather than silently blanking a message. Rows without refs fall
back to their inline fields. Payload refs are written in the same transaction as
the message row, so a capture batch either lands complete or rolls back.

The payload tables are created automatically at startup regardless of mode. The
mode is read from the environment per write and per read path; changing it does not
rewrite existing rows.

### Payload maintenance

The offline maintenance CLI works on one SQLite database and is bounded/resumable
by batch (`--max-batches 0` runs to completion; the default is one batch and prints
`next_after` for resuming):

```bash
python3 scripts/conv_payloads.py --db PATH {backfill|verify|reclaim|hydrate} \
  [--batch-size 500] [--max-batches 1] [--after-id 0] [--json]
```

- `backfill` creates payload blobs and refs for existing legacy rows; it deletes
  nothing and skips rows that already have complete refs.
- `verify` checks every blob and every reference, orphan refs and inline/ref
  mismatches; it fails on corruption.
- `reclaim` clears inline copies only after the complete refs for a row verify.
- `hydrate` restores inline fields from refs and verifies the result. Use it
  before downgrading from compressed reads to `dual` or `legacy`.

Take an online SQLite backup before maintenance. Do not drop the payload tables or
delete payload blobs while any message references them; rollback from `compressed`
requires hydrating the rows and keeping a verified backup.

## Why this matters

Previously only clients sending `x-opencode-session` (Hermes/OpenCode) were
identified, so traffic from other harnesses — including OMP, which sends
`x-session-id` — was not grouped into conversations. Conversation identity now
works across harnesses, and a client that sends no session header at all still
has its transcript grouped by its stored message history.
