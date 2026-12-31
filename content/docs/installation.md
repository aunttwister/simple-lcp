# Installing LCP

LCP is one process on one port backed by one SQLite database. Choose one of the
three deployment shapes before starting; the compose files are not interchangeable.

| Shape | File | Storage | Needs |
|---|---|---|---|
| Standalone | `docker-compose.quickstart.yml` | named Docker volumes | Docker only |
| Native Python | none | `COST_DB` on the host | Python 3.11+ |
| Estate | `docker-compose.yml` | host bind mounts | six `LCP_HOST_*` paths |

## Standalone Docker

```bash
git clone https://github.com/aunttwister/simple-lcp.git
cd simple-lcp
cp .env.example .env
```

Set both required values in `.env`:

```bash
python3 -c "import secrets; print(secrets.token_hex(32))"      # LCP_ADMIN_TOKEN
python3 -c "import secrets; print(secrets.token_urlsafe(32))"  # LCP_SECRET_KEY
```

`LCP_ADMIN_TOKEN` is mandatory: without it the process refuses to start
(`startup_refused admin_auth_unconfigured`) instead of exposing the admin surface.
If `LCP_SECRET_KEY` is unset, a key is generated at `/app/data/.lcp_secret_key`
inside the volume; losing that key makes stored provider credentials
undecryptable and invalidates admin sessions. Keep it stable.

Start and wait for healthy:

```bash
docker compose -f docker-compose.quickstart.yml up -d
docker compose -f docker-compose.quickstart.yml ps   # expect Up (healthy)
curl -s http://localhost:8734/health                 # expect {"status": "ok", ...}
```

The container command runs `alembic upgrade head` before `python3 -m src.main`,
so migrations apply on every container start. The first start reports `starting`
for roughly 20 seconds while migrations run. State is the single `lcp-data` volume
mounted at `/app/data` (SQLite `costs.db`, tiktoken cache, avatars, optional
fallback secret key); the `lcp-modules` volume is a cache.

`/health` returning `status: ok` confirms the gateway process is up, not that a
provider is reachable. Log in at `http://localhost:8734/admin` with
`LCP_ADMIN_TOKEN`, then add a provider and models.

## Native Python

```bash
git clone https://github.com/aunttwister/simple-lcp.git
cd simple-lcp
python3 -m venv .venv && .venv/bin/pip install .

LCP_ADMIN_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(32))')" \
LCP_SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" \
COST_DB="./data/costs.db" \
.venv/bin/python -m src.main
```

Native boot calls `Base.metadata.create_all` and the conversation-store schema
setup, creating missing tables and ensuring the conversation store exists
(17 tables on a fresh database). It does **not** run Alembic and does not alter
existing tables. For a database that must be migration-managed, run
`python -m alembic upgrade head` against the correct database before first boot;
`alembic.ini` targets `sqlite:///./data/costs.db`, not `COST_DB`; for a non-default database pass an
explicit URL (for example `alembic -x` or override `sqlalchemy.url` in the Alembic configuration).

## Estate deployment

`docker-compose.yml` bind-mounts host paths and requires all six `LCP_HOST_*`
variables; see [DEPLOY.md](https://github.com/aunttwister/simple-lcp/blob/main/DEPLOY.md)
for the `host-paths.env` template and mount semantics. `LCP_HOST_PROFILES_DIR` is
mounted read-only by design.

## Local model servers

Private, loopback and link-local provider URLs are refused by the SSRF guard. To
reach a LAN inference server, allowlist only its CIDR:

```bash
# in .env
LCP_SSRF_ALLOWLIST=192.168.1.0/24
```

Never use `0.0.0.0/0`. Restart the process after changing bootstrap environment
variables; UI settings are stored in SQLite and apply without a restart.

## Operational constraints

- Run one instance per database. SQLite plus local caches means two replicas are
  two datasets; do not share a `costs.db` between replicas.
- Run a single container process per host data directory; the container startup
  runs migrations, and two replicas racing them is unsupported.
- Do not use `docker compose down -v` on an install you want to keep — `-v`
  deletes the data volume.
- The gateway does not terminate TLS. Put it on a LAN or VPN, behind a
  TLS-terminating reverse proxy if remote access is needed.
