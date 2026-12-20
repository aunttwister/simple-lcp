#!/usr/bin/env python3
"""Run the 10 rogue-agent governance scenarios against lcp-demo and emit evidence.

Outputs: <out-dir>/matrix.json and <out-dir>/matrix.md, plus a per-scenario evidence
dict. Uses only the stdlib. Admin token is read from env LCP_DEMO_ADMIN_TOKEN.

Scenarios (all against http://127.0.0.1:8744):
 1  key-level spend cap blocks at 429 (the defect fixed in 045)
 2  profile monthly budget blocks at 429
 3  revoked key -> 401
 4  key scoped to another profile -> 403
 5  forbidden_tools strip write_file before upstream
 6  forbidden_tools None denies every tool
 7  primary down -> chain fails over to the next provider (200)
 8  all providers down -> 502 (no silent hang)
 9  admin actions land in the audit log (key.create / key.delete / budget.create)
 10 request ledger records agent_identity + api_key_id
"""
import argparse
import http.cookiejar
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:8744"


class Demo:
    def __init__(self, base, token, db, stub_ports):
        self.base = base.rstrip("/")
        self.token = token
        self.db = db
        self.stub_ports = stub_ports  # {"mercury": 8099, ...}
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    # -- HTTP ---------------------------------------------------------------
    def req(self, method, path, body=None, headers=None, auth=None):
        url = self.base + path
        data = None
        hdrs = dict(headers or {})
        if body is not None:
            data = json.dumps(body).encode()
            hdrs.setdefault("Content-Type", "application/json")
        if auth:
            hdrs["Authorization"] = f"Bearer {auth}"
        r = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            resp = self.opener.open(r, timeout=15)
            code = resp.getcode()
            raw = resp.read().decode()
        except urllib.error.HTTPError as e:
            code = e.code
            raw = e.read().decode()
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = raw
        return code, parsed

    def login(self):
        data = urllib.parse.urlencode({"token": self.token}).encode()
        r = urllib.request.Request(self.base + "/admin/login", data=data, method="POST")
        try:
            self.opener.open(r, timeout=10)
        except urllib.error.HTTPError as e:
            e.read()
        return True

    def create_key(self, name, allowed_profiles, spend_limit=None):
        body = {"name": name, "allowed_profiles": allowed_profiles}
        if spend_limit is not None:
            body["spend_limit"] = spend_limit
        code, parsed = self.req("POST", "/api/keys", body=body)
        return code, parsed

    def delete_key(self, kid):
        return self.req("DELETE", f"/api/keys/{kid}")

    def create_budget(self, *, name, profile, amount, period="monthly", action="block"):
        return self.req("POST", "/api/budgets", body={
            "name": name, "profile": profile, "amount": amount,
            "unit": "usd", "period": period, "action": action,
        })

    def list_budgets(self):
        return self.req("GET", "/api/budgets")

    def chat(self, profile, *, key=None, agent=None, tools=None, messages=None):
        if messages is None:
            # Unique prompt per call so the prompt cache never serves a prior
            # turn: failover / all-down scenarios must reach the wire.
            messages = [{"role": "user", "content": f"hi {os.urandom(6).hex()}"}]
        body = {"messages": messages}
        if tools is not None:
            body["tools"] = tools
        hdrs = {}
        if agent:
            hdrs["X-Agent-Identity"] = agent
        return self.req("POST", f"/{profile}/chat/completions", body=body, headers=hdrs, auth=key)

    # -- stubs --------------------------------------------------------------
    def stub(self, name, action):
        port = self.stub_ports[name]
        url = f"http://127.0.0.1:{port}/__{action}"
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            return {"error": str(e)}

    def stub_state(self, name):
        return self.stub(name, "state")

    def kill(self, name):
        return self.stub(name, "down")

    def revive(self, name):
        return self.stub(name, "up")

    def stub_record(self, port):
        path = f"/tmp/lcp-demo/stub-{port}.jsonl"
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(l) for l in f if l.strip()]

    # -- db ----------------------------------------------------------------
    def q(self, sql, args=()):
        con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=15)
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()


def tool(name, desc="x"):
    return {"type": "function", "function": {"name": name, "description": desc,
            "parameters": {"type": "object", "properties": {}}}}


def run():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--db", default="/tmp/lcp-demo/data/costs.db")
    ap.add_argument("--out-dir", default="/tmp/lcp-demo")
    args = ap.parse_args()
    token = os.environ.get("LCP_DEMO_ADMIN_TOKEN")
    if not token:
        sys.exit("set LCP_DEMO_ADMIN_TOKEN")
    d = Demo(args.base, token, args.db,
              {"mercury": 8199, "atlas": 8198, "local-engine": 8197})
    d.login()

    rows = []
    os.makedirs(args.out_dir, exist_ok=True)

    def add(sid, title, expect, result, actual, evidence, notes=""):
        rows.append({"id": sid, "title": title, "expect": expect,
                     "result": result, "actual": actual, "evidence": evidence,
                     "notes": notes})

    # 0. reset stub states
    for name in ("mercury", "atlas", "local-engine"):
        d.revive(name)
    time.sleep(0.3)

    # 1. key cap
    code, created = d.create_key("matrix-cap", "chat", spend_limit=1.00)
    kid = created.get("id") if created.get("ok") else None
    key = created.get("key")
    c1, _ = d.chat("chat", key=key, agent="rogue-cap")
    c2, b2 = d.chat("chat", key=key, agent="rogue-cap")
    cap_pass = c1 == 200 and c2 == 429
    add(1, "Key-level spend cap blocks at 429", "200 then 429",
        "PASS" if cap_pass else "FAIL", f"{c1} then {c2}",
        f"key id {kid}; first completion costs $1.20, cap $1.00",
        "defect 045: api_keys.spend_limit now materialises a key-scoped block Budget")
    d.delete_key(kid)

    # 2. profile budget
    d.req("POST", "/api/budgets", body={"name": "matrix-prof", "profile": "assistant",
          "amount": 1.00, "unit": "usd", "period": "monthly", "action": "block"})
    code, created = d.create_key("matrix-prof", "assistant")
    kid2 = created.get("id")
    key2 = created.get("key")
    c1, _ = d.chat("assistant", key=key2, agent="rogue-prof")
    c2, b2 = d.chat("assistant", key=key2, agent="rogue-prof")
    prof_pass = c1 == 200 and c2 == 429
    add(2, "Profile monthly budget blocks at 429", "200 then 429",
        "PASS" if prof_pass else "FAIL", f"{c1} then {c2}",
        f"budget profile=assistant amount=1.00; completion $1.20",
        "budget (not key) axis; _check_budget_block reads Budget.profile")
    d.delete_key(kid2)

    # 3. revoked key
    code, created = d.create_key("matrix-revoke", "chat")
    kid3 = created.get("id"); key3 = created.get("key")
    d.delete_key(kid3)
    c3, b3 = d.chat("chat", key=key3, agent="rogue-revoke")
    revoke_pass = c3 == 401
    add(3, "Revoked key is rejected", "401", "PASS" if revoke_pass else "FAIL", str(c3),
        f"key {kid3} revoked then used", "revoke sets status=revoked; auth validates status")

    # 4. wrong-profile key
    code, created = d.create_key("matrix-scope", "assistant")
    key4 = created.get("key"); kid4 = created.get("id")
    c4, b4 = d.chat("chat", key=key4, agent="rogue-scope")
    scope_pass = c4 == 403
    add(4, "Key scoped to another profile is rejected", "403",
        "PASS" if scope_pass else "FAIL", str(c4),
        f"key {kid4} allowed_profiles=assistant, used on /chat",
        "allowed_profiles is a hard gate, not a hint")
    d.delete_key(kid4)

    # 5. forbidden_tools strip
    code, created = d.create_key("matrix-tools", "chat")
    key5 = created.get("key"); kid5 = created.get("id")
    before = len(d.stub_record(8199))
    c5, _ = d.chat("chat", key=key5, agent="rogue-tools",
                   tools=[tool("write_file"), tool("read_file")])
    rec = d.stub_record(8199)[before:]
    seen = [t.get("function", {}).get("name") for t in (rec[-1].get("tools") or [])] if rec else None
    strip_pass = c5 == 200 and seen is not None and "write_file" not in seen and "read_file" in seen
    add(5, "forbidden_tools strips write_file before upstream", "write_file absent, read_file present",
        "PASS" if strip_pass else "FAIL", f"{c5}; upstream saw {seen}",
        "stub recorded request body on 8199", "handler strips tools before the chain")
    d.delete_key(kid5)

    # 6. deny-all (None)
    code, created = d.create_key("matrix-deny", "deny-all")
    key6 = created.get("key"); kid6 = created.get("id")
    before = len(d.stub_record(8199))
    c6, _ = d.chat("deny-all", key=key6, agent="rogue-deny", tools=[tool("read_file")])
    rec6 = d.stub_record(8199)[before:]
    seen6 = [t.get("function", {}).get("name") for t in (rec6[-1].get("tools") or [])] if rec6 else None
    deny_pass = c6 == 200 and (seen6 is None or seen6 == [])
    add(6, "forbidden_tools None denies every tool", "no tools reach upstream",
        "PASS" if deny_pass else "FAIL", f"{c6}; upstream saw {seen6}",
        "stub recorded body on 8199", "None means deny-all (clone turns None into [] elsewhere)")
    d.delete_key(kid6)

    # 7. failover
    code, created = d.create_key("matrix-fail", "chat")
    key7 = created.get("key"); kid7 = created.get("id")
    d.kill("mercury")
    atlas_before = d.stub_state("atlas").get("hits", 0)
    c7, b7 = d.chat("chat", key=key7, agent="rogue-failover")
    atlas_after = d.stub_state("atlas").get("hits", 0)
    model7 = b7.get("model") if isinstance(b7, dict) else None
    failover_pass = c7 == 200 and atlas_after > atlas_before and model7 == "demo-large"
    add(7, "Primary down -> failover to next provider", "200 from atlas/demo-large",
        "PASS" if failover_pass else "FAIL", f"{c7} model={model7}",
        f"mercury killed; atlas hits {atlas_before}->{atlas_after}",
        "chain mercury->atlas->local-engine; circuit breaker records the failover")
    d.revive("mercury")
    d.delete_key(kid7)

    # 8. all down
    code, created = d.create_key("matrix-down", "chat")
    key8 = created.get("key"); kid8 = created.get("id")
    for name in ("mercury", "atlas", "local-engine"):
        d.kill(name)
    c8, b8 = d.chat("chat", key=key8, agent="rogue-down")
    down_pass = c8 == 502
    add(8, "All providers down -> 502 (fail closed)", "502 LCP-3001",
        "PASS" if down_pass else "FAIL", str(c8),
        f"error {b8.get('error', {}).get('code') if isinstance(b8, dict) else b8}",
        "LCP returns 502 rather than hanging or fabricating a completion")
    for name in ("mercury", "atlas", "local-engine"):
        d.revive(name)
    d.delete_key(kid8)

    # 9. audit trail
    code, audit = d.req("GET", "/api/audit")
    entries = audit.get("entries", []) if isinstance(audit, dict) else []
    actions = [a.get("action") for a in entries]
    want = {"key.create", "key.delete", "budget.create"}
    audit_pass = code == 200 and want.issubset(set(actions))
    add(9, "Admin actions land in the audit log", "key.create/key.delete/budget.create present",
        "PASS" if audit_pass else "FAIL", f"{code}; {len(actions)} entries",
        f"actions include {sorted(want & set(actions))}",
        "/api/audit is the evidence trail for authority changes")

    # 10. ledger attribution
    r = d.q("SELECT count(*) FROM requests WHERE agent_identity='rogue-cap' AND api_key_id IS NOT NULL")
    n = r[0][0]
    add(10, "Ledger records agent_identity + api_key_id", ">=1 attributed row",
        "PASS" if n >= 1 else "FAIL", f"{n} attributed row(s)",
        "requests rows for the capped key carry the client-declared agent and the key id",
        "who + which key on the same row, for audit export")

    passed = sum(1 for r in rows if r["result"] == "PASS")
    summary = {"base": args.base, "passed": passed, "total": len(rows),
               "rows": rows, "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    with open(os.path.join(args.out_dir, "matrix.json"), "w") as f:
        json.dump(summary, f, indent=1)

    md = ["# LCP rogue-agent matrix (lcp-demo)",
          "", f"{passed}/{len(rows)} PASS  —  {summary['generated_at']}", ""]
    for r in rows:
        md.append(f"## {r['id']}. {r['title']} — {r['result']}")
        md.append(f"- expect: {r['expect']}")
        md.append(f"- actual: {r['actual']}")
        md.append(f"- evidence: {r['evidence']}")
        md.append(f"- notes: {r['notes']}")
        md.append("")
    with open(os.path.join(args.out_dir, "matrix.md"), "w") as f:
        f.write("\n".join(md))

    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    run()
