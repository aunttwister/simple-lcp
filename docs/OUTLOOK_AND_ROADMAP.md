# Product Outlook & Roadmap

This document outlines the positioning, open-source distribution plan, Linux desktop integration vision, and technical roadmap for `simple-lcp`.

---

## 1. Positioning: Why `simple-lcp` Exists

The AI gateway market has polarized into two extremes:

- **Enterprise / Cloud Proxies (LiteLLM, Portkey, Helicone):** Heavy multi-service stacks (Postgres + Redis + Prisma + Celery/workers) or hosted SaaS that require sending prompts and keys through a third party.
- **Ad-hoc Client Configs:** Hardcoding API keys, model names, and fallback lists inside every tool (OpenCode, Claude Code, VS Code, Cursor, Hermes, scripts) with zero unified spend visibility or kill switches.

**`simple-lcp` owns the neglected middle:** a **personal and small-team local-first LLM control plane** that feels like a sharp developer tool rather than enterprise middleware.

- **Single SQLite file, zero external databases, ~37 ms boot time.**
- **Profile-first mental model:** configure providers once, compose named lanes (`l2`, `coder`, `fast`, `cheap`) with tool permissions, hard budgets, and 3-mode Smart Routing.
- **Local + Cloud hybrid native:** route seamlessly across OpenAI, Anthropic, DeepSeek, OpenRouter, Google, Ollama, vLLM, and llama.cpp from one console.
- **Privacy and sovereignty by default:** AGPL-3.0, encrypted credentials at rest, fail-closed auth, zero telemetry phoning home.

---

## 2. Target Audience

1. **AI-native power users & Linux desktop developers** running multiple coding agents (OpenCode, Claude Code, Codex, Hermes, VS Code) across cloud subscriptions + local GPUs who want one place to see spend, switch models without editing 6 configs, and enforce hard monthly caps.
2. **Homelab & self-hosted operators** serving family or personal agent estates on a single mini-PC, NAS, or GPU box who refuse to maintain Postgres + Redis just to proxy LLM calls.
3. **Small engineering teams (2–15 engineers)** sharing provider budgets and wanting per-agent virtual API keys, tool restrictions, OIDC SSO, and signed audit/evidence packs on one small VM.

---

## 3. Publishing & Distribution Plan

To make `simple-lcp` effortless to try in under 60 seconds, distribution should move along four concrete tracks:

1. **GitHub + GHCR Container Images (`v0.6.0`):**
   - Publish multi-arch (`linux/amd64`, `linux/arm64`) lean Docker images to `ghcr.io/aunttwister/simple-lcp` automatically on version tags via GitHub Actions.
   - Because `duckdb`, `git`, `torch`, and `fastembed` are no longer in the default image, the runtime container stays small, fast to pull, and fast to boot.
2. **Native Python Package (PyPI / `uvx` / `pipx`):**
   - Zero-Docker single-command launch:
     ```bash
     LCP_ADMIN_TOKEN=... uvx simple-lcp
     ```
   - `src/main.py` already creates/ensures the SQLite schema natively on boot (17 tables on a fresh database) without requiring Docker or manual Alembic commands; existing tables are not altered by `create_all`.
3. **Arch Linux / AUR & `systemd --user` Unit:**
   - Package `simple-lcp` as a lightweight `PKGBUILD` + `simple-lcp.service` user daemon storing state in `~/.local/share/simple-lcp/costs.db` and secrets in `~/.config/simple-lcp/env`.
4. **First-Run Onboarding Flow:**
   - Detect an unconfigured install (no stored provider credentials) and present a focused 3-step setup card: **Add Provider → Test Connection → Copy Profile Base URL**.

---

## 4. Linux Desktop & Omarchy OS Integration Vision

Modern AI-first developer Linux distributions (such as **Omarchy** and Hyprland-based workstations) increasingly ship pre-wired coding agents, terminals, and status bars — yet every agent still asks users to paste raw vendor API keys into scattered dotfiles.

`simple-lcp` is architected to fit cleanly as an **optional local AI gateway component** in a developer OS:

- **System-wide local endpoint:** `http://127.0.0.1:8734/<profile>/v1` becomes the single local AI bus that terminal agents, editors, and CLI tools talk to — so changing your default coding model or switching from cloud to local Ollama happens in one place.
- **Desktop Status Bar Widget (Quickshell / Waybar):** `GET /api/status/bar` is already implemented specifically for lightweight bar polling:
  ```json
  {
    "status": "ok",
    "active_streams": 2,
    "providers": {"healthy": 3, "degraded": 0, "dead": 0, "total": 3},
    "today": {"cost_usd": 0.42, "requests": 38},
    "active_alerts": 0,
    "version": "0.6.0"
  }
  ```
  This powers a minimal top-bar pill showing live active streams, today's spend (`$0.42`), and provider health dot — clicking it opens the web console.
- **Zero container tax:** Running natively as a `systemd --user` daemon with SQLite uses negligible idle CPU and ~60–80 MB RSS.

---

## 5. Roadmap

### Shipped (Phases 1–3 — `v0.6.0`)
- [x] Entity-first 6-page UI overhaul (`Overview`, `Traffic`, `Spend & Alerts`, `Profiles`, `Providers`, `Settings`) with Geist typography and sticky status topbar
- [x] 2-mode Smart Routing (`Static` · `Auto Tier` with request-scoped classification caching and global Settings classifier)
- [x] 3rd mode Auto Intent (`Auto Intent` — user-defined intents ranked by the classifier, with persisted proposals and one-click rule recommendations)
- [x] Retired 22 legacy benchmark/LMArena/MDM modules, dropped `duckdb`, simplified schema to 14 tables at `alembic 042` (current head `046`; 17 tables including conversation payload storage)
- [x] Generalized `provider_types` for OpenAI, Anthropic, DeepSeek, OpenRouter, Google, Ollama, vLLM, and custom slugs
- [x] Entity-owned endpoint modules under `src/server/api/` and `GET /api/status/bar`
- [x] Verified pre-042 → 042 migration & rollback path (latest local run: 3,922 passed, 30 skipped; later migrations `043`–`046` are additive/data-only; `042` remains one-way)

### Next (Phase 4 — Public Launch)
- [ ] Automated GHCR multi-arch container publishing & GitHub Releases workflow
- [ ] PyPI package + `uvx simple-lcp` zero-Docker CLI wrapper (with `--init` wizard to generate `.env` and print login URL)
- [ ] First-run empty-state onboarding card (add first provider → test → copy profile curl/OpenCode snippet)
- [ ] Reference Quickshell + Waybar status bar widget consuming `/api/status/bar`

### Future (Phase 5 — Ecosystem)
- [ ] Arch AUR `PKGBUILD` + `systemd --user` service unit
- [ ] OpenTelemetry trace export option (zero new DB dependency)
- [ ] Per-profile prompt-injection / PII redaction middleware hook
- [ ] Exportable/importable profile presets (JSON) for sharing routing setups across machines
