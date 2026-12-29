# Harness-agnostic conversation capture

LCP records the conversation transcript for every chat request, regardless of which
harness sent it. A conversation is identified in this order:

1. **A session header** from any supported harness.
2. **A session key in the JSON body** (`conversation_id`, `session_id`, `thread_id`,
   including the same keys inside `metadata`).
3. **The message history itself** when the client sends no session identifier:
   LCP hashes the request's messages and matches them against anchors already
   stored for that profile. The first request opens a conversation; later requests
   of the same conversation are attached to it.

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

Header names are matched case-insensitively. Values are stored verbatim, so an
existing conversation continues to resolve under the same id it already had.

## What is stored

Each request appends its non-system messages and the assistant reply to
`conv_messages`. The message body is capped at 64 KiB per row; `content_len`
records the true length and `truncated` flags a capped row. Conversations are
rolled up in `conversations` with message/tool counts, activity timestamps,
profile, model, and measured cost where available.

## Why this matters

Previously only clients sending `x-opencode-session` (Hermes/OpenCode) were
identified, so traffic from other harnesses — including OMP, which sends
`x-session-id` — was not grouped into conversations. Conversation identity now
works across harnesses, and a client that sends no session header at all still
has its transcript grouped by its stored message history.
