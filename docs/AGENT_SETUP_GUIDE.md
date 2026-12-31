# Agent Setup Guide — Provisioning `simple-lcp` for Your Owner

This guide is written **for AI coding and operations agents** (Claude Code, Codex, OpenCode, Cursor, Hermes, Gemini CLI, etc.) tasked with installing, configuring, securing, and handing off `simple-lcp` on behalf of a human owner.

Follow these steps in order. Do not skip the security guardrails in §7.

---

## 1. Preflight — Ask Your Owner 4 Questions First

Before running any commands, confirm these four facts with your owner (infer defaults where obvious, ask when ambiguous):

1. **Deployment shape:**
   - **Docker Quickstart** *(recommended default for most owners)* — self-contained container with named Docker volumes (`docker-compose.quickstart.yml`). Needs only Docker.
   - **Native Python / `systemd --user`** — zero-Docker local daemon on Linux/macOS (great for workstations or Omarchy/Arch setups).
   - **Estate Compose** — only when the owner has an existing on-disk agent estate to bind-mount (`docker-compose.yml` + `host-paths.env`).
2. **Upstream / local providers to connect:**
   - Cloud APIs (OpenAI, Anthropic, DeepSeek, OpenRouter, Google, etc.) — ask the owner to supply API keys directly or via environment variables; **never echo keys into chat logs or commit them to git**.
   - Local inference servers (Ollama, vLLM, llama.cpp) — note the host IP/CIDR (e.g. `192.168.1.50:11434` → `192.168.1.0/24`) because the SSRF guard blocks private ranges unless explicitly allowlisted.
3. **Desired profiles & routing style:**
   - Default suggestion: `main` (daily driver), `coder` (coding + Auto Tier), and `fast` (cheap/local utility lane).
   - Confirm whether the owner wants **Static**, **Auto Tier**, or **Auto Intent** routing and whether any profile needs a **monthly hard budget cap (429)** or **forbidden tools list**.
4. **Access & SSO:**
   - Local break-glass admin token only *(default)*, or per-instance OIDC SSO (requires all 5 OIDC variables in `.env.prod-oidc` / `.env.staging-oidc`).

---

## 2. Generate Secrets Safely & Boot the Gateway

### Option A — Docker Quickstart *(default)*

```bash
git clone https://github.com/aunttwister/simple-lcp.git
cd simple-lcp
cp .env.example .env
```

Generate cryptographically strong values for **both** required secrets and write them into `.env` (file mode `600`). **Never invent weak tokens and never put secrets in Compose `environment:` blocks:**

```bash
python3 -c '
import secrets
print(f"LCP_ADMIN_TOKEN={secrets.token_hex(32)}")
print(f"LCP_SECRET_KEY={secrets.token_urlsafe(32)}")
' >> .env
chmod 600 .env
```

If the owner uses local/LAN model servers (Ollama, vLLM, llama.cpp), add the narrowest required CIDR to `.env`:

```bash
echo "LCP_SSRF_ALLOWLIST=192.168.1.0/24" >> .env
```

*(Never set `LCP_SSRF_ALLOWLIST=0.0.0.0/0`.)*

Start and wait for healthy:

```bash
docker compose -f docker-compose.quickstart.yml up -d --build
docker compose -f docker-compose.quickstart.yml ps   # wait for: Up (healthy)
curl -sf http://127.0.0.1:8734/health
```

### Option B — Native Python / `systemd --user` (Zero-Docker)

```bash
python3 -m venv ~/.local/share/simple-lcp/venv
~/.local/share/simple-lcp/venv/bin/pip install .
mkdir -p ~/.local/share/simple-lcp/data ~/.config/simple-lcp

python3 -c '
import secrets
print("COST_DB=" + __import__("os").path.expanduser("~/.local/share/simple-lcp/data/costs.db"))
print("LISTEN_PORT=8734")
print(f"LCP_ADMIN_TOKEN={secrets.token_hex(32)}")
print(f"LCP_SECRET_KEY={secrets.token_urlsafe(32)}")
' > ~/.config/simple-lcp/env
chmod 600 ~/.config/simple-lcp/env
```

Run once to verify boot (creates/ensures the SQLite schema natively in ~40 ms; 17 tables on a fresh database). Native boot does not run Alembic and does not alter existing tables; for a migration-managed database run Alembic against the actual DB path first (see `../DEPLOY.md` §7):

```bash
set -a; source ~/.config/simple-lcp/env; set +a
~/.local/share/simple-lcp/venv/bin/python -m src.main
```

Optional `~/.config/systemd/user/simple-lcp.service`:

```ini
[Unit]
Description=simple-lcp LLM Control Plane
After=network-online.target

[Service]
Type=simple
WorkingDirectory=%h/simple-lcp
EnvironmentFile=%h/.config/simple-lcp/env
ExecStart=%h/.local/share/simple-lcp/venv/bin/python -m src.main
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now simple-lcp.service
```

---

## 3. Provision Providers, Profiles, Smart Routing, Keys & Budgets via HTTP API

You can configure the entire gateway programmatically using `Authorization: Bearer $LCP_ADMIN_TOKEN` (read from `.env` — never print the token back in logs).

```bash
set -a; source .env; set +a
BASE="http://127.0.0.1:8734"
AUTH="Authorization: Bearer ${LCP_ADMIN_TOKEN}"
```

### 3.1 Register Providers (API keys are Fernet-encrypted at rest)

```bash
# Example: Cloud provider (OpenAI / Anthropic / DeepSeek / OpenRouter)
curl -sf -X POST "$BASE/api/providers" \
  -H "$AUTH" -H "Content-Type: application/json" \
  -d '{
    "name": "deepseek",
    "type": "deepseek",
    "api_base": "https://api.deepseek.com/v1",
    "api_key": "'"$OWNER_DEEPSEEK_KEY"'",
    "models": ["deepseek-chat", "deepseek-reasoner"]
  }'

# Example: Local Ollama server (requires CIDR in LCP_SSRF_ALLOWLIST)
curl -sf -X POST "$BASE/api/providers" \
  -H "$AUTH" -H "Content-Type: application/json" \
  -d '{
    "name": "ollama-local",
    "type": "ollama",
    "api_base": "http://192.168.1.50:11434/v1",
    "models": ["qwen2.5:7b", "qwen2.5-coder:32b"]
  }'
```

### 3.2 Live-Test Each Provider Before Wiring Profiles

```bash
curl -sf -X POST "$BASE/api/providers/test" \
  -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"provider": "deepseek", "model": "deepseek-chat"}'
```

Confirm `"ok": true` (HTTP 200). If a test returns 4xx, check the model ID or API key with the owner before proceeding.

### 3.3 Create or Update Profiles

```bash
curl -sf -X POST "$BASE/api/profiles" \
  -H "$AUTH" -H "Content-Type: application/json" \
  -d '{
    "name": "coder",
    "description": "Primary coding assistant lane",
    "auth_required": true,
    "forbidden_tools": [],
    "chain": [
      {"provider": "deepseek", "model": "deepseek-reasoner"},
      {"provider": "deepseek", "model": "deepseek-chat"},
      {"provider": "ollama-local", "model": "qwen2.5-coder:32b"}
    ]
  }'
```

### 3.4 Configure 3-Mode Smart Routing *(if requested)*

```bash
# Step A: Set global classifier model (fast & cheap)
curl -sf -X POST "$BASE/api/routing/smart/classifier" \
  -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"provider": "deepseek", "model": "deepseek-chat", "timeout_ms": 1500}'

# Step B: Verify classifier works live
curl -sf -X POST "$BASE/api/routing/smart/test" \
  -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"prompt": "Design a zero-downtime SQLite schema migration strategy"}'

# Step C: Enable Auto Tier on the profile
curl -sf -X POST "$BASE/api/routing/smart/profile" \
  -H "$AUTH" -H "Content-Type: application/json" \
  -d '{
    "profile": "coder",
    "mode": "auto_tier",
    "tiers": {
      "trivial": "deepseek-chat",
      "standard": "deepseek-chat",
      "complex": "deepseek-reasoner"
    }
  }'
```

### 3.5 Set Monthly Spending Budget *(recommended safety net)*

```bash
curl -sf -X PUT "$BASE/api/profiles/coder/budget" \
  -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"amount": 25.0, "period": "monthly", "threshold_pct": "50,80,100", "action": "block"}'
```

*(Use `"action": "log"` for soft alerts only, or `"block"` for a hard HTTP 429 cutoff.)*

### 3.6 Mint a Scoped Virtual API Key for Each Client

```bash
curl -sf -X POST "$BASE/api/keys" \
  -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"name": "opencode-workstation", "allowed_profiles": "coder", "spend_limit": 25.0}'
```

Capture the returned `key` (`lcp-...`) — it is shown **once**. Deliver it securely to the owner or write it directly to their client's config file (chmod `600`).

---

## 4. Wire the Owner's Clients

Point each client at the profile's OpenAI-compatible base URL:

- **Base URL:** `http://127.0.0.1:8734/<profile>/v1`
- **API Key:** the scoped virtual key `lcp-...` (never the admin token)
- **Model:** any model name (the profile chain / Smart Router decides the actual upstream model)

### Smoke-test the proxy path end-to-end

```bash
curl -sf http://127.0.0.1:8734/coder/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $VIRTUAL_KEY" \
  -d '{"model": "deepseek-chat", "messages": [{"role": "user", "content": "Reply with OK"}], "max_tokens": 16}'
```

### Client Snippets

- **OpenAI Python / JS SDKs & CLIs:**
  ```bash
  export OPENAI_BASE_URL="http://127.0.0.1:8734/coder/v1"
  export OPENAI_API_KEY="lcp-..."
  ```
- **OpenCode / Hermes / Codex / Aider:** Set provider `base_url` to `http://127.0.0.1:8734/<profile>/v1` and API key to `lcp-...`. Any supported session header (or body `session_id`) enables conversation grouping; requests without one are matched by stored message history. Smart Routing classification is cached by request input, not per conversation.
- **VS Code Copilot LLM Gateway:** Point the gateway URL at `http://127.0.0.1:8734` — `/v1/models` advertises every configured profile and its context window automatically.
- **Desktop Status Bar (Quickshell / Waybar):** Poll `GET http://127.0.0.1:8734/api/status/bar` with `Authorization: Bearer <LCP_ADMIN_TOKEN>` every 10–30 seconds.

---

## 5. Post-Install Verification Checklist

Before declaring setup complete, verify **every** item below:

- [ ] `GET /health` returns HTTP `200` with `"status": "ok"` and lists the owner's profiles.
- [ ] `GET /api/status/bar` with admin bearer token returns HTTP `200` with healthy provider count > 0.
- [ ] All 6 UI pages (`/`, `/traffic`, `/spend`, `/profiles`, `/providers`, `/settings`) return HTTP `200` when authenticated (and redirect to `/admin` when unauthenticated).
- [ ] One real proxy request to `POST /<profile>/v1/chat/completions` succeeds with a virtual `lcp-...` key, and appears in **Traffic → Requests** with non-zero tokens.
- [ ] `.env` (and `host-paths.env` / `.env.*-oidc` if created) are mode `600` and gitignored (`git status` shows none of them untracked).
- [ ] If upgrading an existing installation: an online SQLite backup was taken before upgrading, and `alembic current` reports `046 (head)` (container startup runs `alembic upgrade head`). Note `042` is irreversible (drops retired tables) — keep the pre-upgrade backup for rollback.

---

## 6. Handoff Summary Template for Your Owner

Finish your setup with a concise handoff message containing:

1. **Dashboard URL:** `http://localhost:8734` (log in at `/admin` using `LCP_ADMIN_TOKEN` stored in `<path-to-.env>`).
2. **Configured Providers:** table of provider name, type, models, and live test status.
3. **Configured Profiles:** table of profile name, endpoint URL (`/<profile>/v1`), routing mode (`Static` / `Auto Tier` / `Auto Intent`), budget cap, and client key prefix.
4. **Backup Reminder:** remind the owner that `/app/data` (specifically `costs.db`) plus `LCP_SECRET_KEY` in `.env` are the entire state to back up, and that the safe online copy is the SQLite backup API rather than `cp` of a live file.

---

## 7. Hard Guardrails — What an Agent Must NEVER Do

- **NEVER enable `LCP_ALLOW_ANONYMOUS_ADMIN=1`** in any persistent deployment, compose file, or systemd unit. It exposes credentials, keys, and spend to anyone who can reach the port.
- **NEVER interpolate `LCP_SECRET_KEY` or `LCP_ADMIN_TOKEN` into Compose `environment:`** — `environment:` overrides `env_file:` and turns missing shell variables into empty strings, making stored credentials undecryptable. Keep secrets in `env_file` only.
- **NEVER set `LCP_SSRF_ALLOWLIST=0.0.0.0/0`** — allowlist only the exact LAN subnet or host IP needed (e.g. `192.168.1.0/24`).
- **NEVER change `LCP_HOST_PROFILES_DIR` from `:ro` to `:rw`** in estate deployments.
- **NEVER commit `.env`, `host-paths.env`, `.env.*-oidc`, real host paths, or API keys** to git.
- **NEVER run `docker compose down -v`** on an existing installation — `-v` destroys the database volume.
- **NEVER skip the online SQLite backup** before upgrading an existing production database across Alembic migrations.
- **NEVER drop conversation payload tables or delete `conv_payloads` blobs** while any message references them; before downgrading from `LCP_CONVERSATION_STORAGE=compressed`, hydrate and verify a backup.
