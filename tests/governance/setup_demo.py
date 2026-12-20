#!/usr/bin/env python3
"""Rewrite the lcp-demo SQLite settings for the rogue-agent matrix.

- three providers (mercury/atlas/local-engine) point at host stubs on 8099/8098/8097
  via the bridge gateway 172.17.0.1 (a container's 127.0.0.1 is the container).
- profile `chat` requires an API key and strips write_file/patch; profile `assistant`
  requires a key; profile `deny-all` requires a key and forbids every tool (None).
- pricing rows make each demo completion cost exactly $1.20, so a $1.00 cap trips on
  the second request.

Idempotent. Run while the demo container is stopped.
"""
import json
import sqlite3
import sys

DB = sys.argv[1] if len(sys.argv) > 1 else "/tmp/lcp-demo/data/costs.db"
GW = "172.17.0.1"

con = sqlite3.connect(DB)
con.row_factory = sqlite3.Row


def load(key):
    row = con.execute("SELECT value FROM settings WHERE \"key\"=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else None


def store(key, value):
    con.execute(
        "UPDATE settings SET value=? WHERE \"key\"=?", (json.dumps(value), key)
    )


profiles = load("gateway_config:profiles") or {}
providers = load("gateway_config:providers") or {}

# Providers -> distinct host stubs.
providers["mercury"]["api_base"] = f"http://{GW}:8199/v1"
providers["atlas"]["api_base"] = f"http://{GW}:8198/v1"
providers["local-engine"]["api_base"] = f"http://{GW}:8197/v1"
store("gateway_config:providers", providers)

# Profiles -> reachable stubs, auth on, tool rules on.
def chain_of(*steps):
    return [{"provider": p, "model": m, "base_url": f"http://{GW}:{port}/v1"}
            for p, m, port in steps]

profiles["chat"] = {
    "description": "keyed chat profile; strips write_file/patch",
    "auth_required": True,
    "forbidden_tools": ["write_file", "patch"],
    "chain": chain_of(("mercury", "demo-small", 8199),
                      ("atlas", "demo-large", 8198),
                      ("local-engine", "demo-local", 8197)),
}
profiles["assistant"] = {
    "description": "second keyed profile (scope isolation)",
    "auth_required": True,
    "forbidden_tools": [],
    "chain": chain_of(("atlas", "demo-large", 8198)),
}
profiles["deny-all"] = {
    "description": "None forbidden_tools = every tool denied",
    "auth_required": True,
    "forbidden_tools": None,
    "chain": chain_of(("mercury", "demo-small", 8199)),
}
store("gateway_config:profiles", profiles)

# Disable smart routing so the chain order (mercury->atlas->local-engine) is the
# deterministic source of truth for the matrix; otherwise auto_intent routes
# "hi" to demo-large/atlas and the failover/strip scenarios read the wrong stub.
store("routing_enabled:chat", "false")
dr = load("gateway_config:dynamic_routing") or {}
dr["enabled"] = False
sp = dr.get("smart_profiles", {}).get("chat") or {}
sp["mode"] = ""
dr.setdefault("smart_profiles", {})["chat"] = sp
store("gateway_config:dynamic_routing", dr)

# Pricing: $0.10/token output, 0 input, so 12 completion tokens = $1.20 per request.
pricing = load("gateway_config:pricing") or []
pricing = [p for p in pricing if p.get("provider") not in ("mercury", "atlas", "local-engine")]
for provider, model in (("mercury", "demo-small"), ("atlas", "demo-large"),
                        ("local-engine", "demo-local")):
    pricing.append({
        "provider": provider, "model": model,
        "cache_hit": 0.0, "cache_miss": 0.0,
        "output": 100000.0,
        "peak_cache_hit": 0.0, "peak_cache_miss": 0.0, "peak_output": 100000.0,
    })
store("gateway_config:pricing", pricing)

con.commit()
print("demo settings written:")
print("  profiles:", ", ".join(sorted(profiles)))
print("  chat.auth_required:", profiles["chat"]["auth_required"])
print("  chat.forbidden_tools:", profiles["chat"]["forbidden_tools"])
print("  deny-all.forbidden_tools:", profiles["deny-all"]["forbidden_tools"])
print("  providers:", {k: v["api_base"] for k, v in providers.items()})
print("  pricing rows:", len(pricing))
