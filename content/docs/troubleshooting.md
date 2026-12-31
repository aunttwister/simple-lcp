# Troubleshooting

Start with the process clues: container logs, `GET /health`, and the in-app
**Traffic → Requests** and **Providers → Health & Failovers** views. `/health`
returning `{"status": "ok", ...}` only proves the gateway process is up; it does
not prove any provider is reachable.

## Startup and login

| Symptom | Cause | Fix |
|---|---|---|
| restart loop, `startup_refused admin_auth_unconfigured` | `LCP_ADMIN_TOKEN` unset or blank | set it in `.env`; never in a compose `environment:` block |
| `startup_refused oidc_partial_config` | only some OIDC variables are set | fill all required OIDC values or unset them all |
| `env file .env not found` | `.env` not created | `cp .env.example .env` and set the two required values |
| dashboard bounces to login after a successful login | `LCP_SECRET_KEY` changed; the session-cookie key is derived from it | keep the key stable and log in again |
| stored provider credentials stopped working | `LCP_SECRET_KEY` changed or `data/.lcp_secret_key` lost | re-enter provider keys; there is no recovery from a lost key |
| keep seeing 401/redirects on `/api/...` | using a proxy key or no admin session/bearer | send `Authorization: Bearer <LCP_ADMIN_TOKEN>`, an OIDC session, or the admin cookie |

## Requests

| Symptom | Cause | Fix |
|---|---|---|
| `api_base not allowed: … non-public address` | SSRF guard refuses private/loopback/link-local URLs | allowlist only the needed CIDR with `LCP_SSRF_ALLOWLIST` and restart |
| `LCP-4003` / HTTP `413 RequestTooLargeError` | request exceeds every model's context window and no available trim-capable lane exists | shorten or compact the conversation, or raise the model's context window capability |
| `LCP-3001` / `502` all providers failed | every hop failed, timed out, was open-circuit, or refused the body | inspect **Traffic → Requests** error details and **Providers → Health & Failovers**; if the error is `context_length_exceeded` the body is too large |
| `LCP-5030` + `Retry-After` | every provider in the profile is at its `max_streams` admission ceiling | raise `max_streams` on the capped providers or add another chain step |
| HTTP `429` before any provider is contacted | a `block` budget is over cap | raise or disable the matching budget; check key, profile, provider and global scopes |
| budget breach recorded but request still proxied | the budget action is `log`, not `block` | change the budget action if hard enforcement is intended |
| `X-LCP-Context-Warning` on a response | a trim-capable wire (ACP) dropped older messages to fit its prompt ceiling | compact deliberately; the model did not see those turns |

## Conversations and storage

| Symptom | Cause | Fix |
|---|---|---|
| a conversation does not appear or splits | no session header/body key, or headerless matching found no unique stored-history anchor | send a supported session header (for example `x-session-id` or `x-opencode-session`) or a body `session_id`; check the profile |
| a turn was not captured | capture is fail-open and skips system messages and ephemeral side-channel turns (`composer-prediction`, `composer-recap`) | check logs for `capture_failed`; capture errors do not fail requests |
| `invalid LCP_CONVERSATION_STORAGE mode` | value is not `legacy`, `dual` or `compressed` | correct the environment variable and restart |
| transcript read fails with a payload/corruption error | compressed payload or ref is missing, corrupt, or mismatches inline fields | stop writes, restore from backup, or run `scripts/conv_payloads.py --db PATH verify`; do not delete payload blobs |
| `database is locked` bursts under write load | SQLite write contention | raise `LCP_DB_WRITE_RETRIES` (default 5, max 20) or `LCP_DB_WRITE_BACKOFF_MS` (default 200, capped at 5000 ms), or reduce concurrent writers; request accounting retries bounded with backoff |

## Backups and databases

- Use the SQLite online backup API (`.backup` or Python `sqlite3.Connection.backup`),
  not `cp` of a live `costs.db`; a bare file copy can miss the WAL and capture a
  torn write.
- Never run `docker compose down -v` on an install you want to keep.
- The database runs in WAL mode; keep the database file and its WAL together if
  you must stop the process and copy files.
- If the database was created by native boot, it has no Alembic revision history
  and existing tables are not altered by `create_all`; see the upgrading guide
  before running migrations against it.
