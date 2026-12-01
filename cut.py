#!/usr/bin/env python3
"""Cut the Antigravity ACP port into the live gateway (:8734), detached and self-rolling-back.

Written for the gateway-self-preservation rules (§14a-§14f):
  * runs detached, so this session dying mid-cut cannot strand the container;
  * the rollback image is TAGGED before anything is built;
  * `build` happens while the old container still serves, so the recreate is seconds;
  * no `down`, no `stop`, no `rm` — only `up -d --build`;
  * the rollback retags the OLD image onto the compose tag FIRST (an `up --no-build`
    alone reuses the tag the build just replaced) and then asserts the image id;
  * post-conditions are measured on the running container, not inferred from exit codes:
    image id, the DATA mount (the 2026-11-28 wrong-database incident), the alembic
    stamp, the request count, the new surface, and a REAL completion through :8734.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone

WORKDIR = "/tmp/agy-prod"
CTR = "lcp"
PROJECT = "lcp"
COMPOSE = ["docker", "compose", "--env-file", "host-paths.env", "-p", PROJECT]
ROLLBACK_TAG = "lcp-lcp:rollback-20261201-pre-agy"
PROD_DATA = "/your/data/app/lcp/data"
RECEIPT = "/tmp/agy-prod/cut-receipt.json"
LOG = []


def log(step: str, **kw):
    entry = {"t": datetime.now(timezone.utc).isoformat(timespec="seconds"), "step": step, **kw}
    LOG.append(entry)
    print(json.dumps(entry), flush=True)


def sh(cmd, timeout=1800):
    p = subprocess.run(cmd, cwd=WORKDIR, shell=isinstance(cmd, str),
                       capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def _norm(image: str) -> str:
    """Reduce an image reference to bare 12-char hex.

    `docker inspect` answers `sha256:<64 hex>` while `docker images --format {{.ID}}`
    answers `<12 hex>` — comparing the two raw strings is always unequal, which is
    how the first attempt at this cut rolled itself back on a HEALTHY deploy.
    """
    return (image or "").strip().split(":", 1)[-1][:12]


def image_id(ref=CTR):
    rc, out = sh(["docker", "inspect", CTR if ref == CTR else ref,
                  "--format", "{{.Image}}"])
    return out.strip() if rc == 0 else ""


def health(timeout=240):
    deadline = time.time() + timeout
    code = "000"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen("http://127.0.0.1:8734/health", timeout=4) as r:
                code = str(r.status)
                if code == "200":
                    return code
        except Exception:
            pass
        time.sleep(2)
    return code


def db_scalar(sql):
    rc, out = sh(["docker", "exec", CTR, "python3", "-c",
                  "import sqlite3;c=sqlite3.connect('file:/app/data/costs.db?mode=ro',uri=True);"
                  f"print(c.execute(\"{sql}\").fetchone()[0])"])
    return out.strip() if rc == 0 else f"ERR:{out.strip()[:200]}"


def write_receipt(status, **kw):
    payload = {"status": status, "rollback_tag": ROLLBACK_TAG, "log": LOG, **kw}
    with open(RECEIPT, "w") as fh:
        json.dump(payload, fh, indent=2)
    log("receipt", path=RECEIPT, status=status)


def rollback(reason):
    log("ROLLBACK", reason=reason)
    rc, out = sh(["docker", "tag", ROLLBACK_TAG, "lcp-lcp:latest"])
    log("retag_compose_tag", rc=rc, out=out.strip()[:200])
    rc, out = sh(COMPOSE + ["up", "-d", "--no-build"])
    log("up_no_build", rc=rc, out=out.strip().splitlines()[-3:])
    code = health()
    back = image_id()
    ok = bool(back) and _norm(back) == _norm(ROLLBACK_IMAGE) and code == "200"
    log("rollback_verified", health=code, image=back,
        matches_rollback_image=_norm(back) == _norm(ROLLBACK_IMAGE))
    write_receipt("rolled-back" if ok else "ROLLBACK-FAILED",
                  reason=reason, health=code, image=back,
                  rollback_image=ROLLBACK_IMAGE)
    sys.exit(0 if ok else 2)


OIDC_PREFIX = "LCP_OIDC_"
OIDC_FILE = ".env.prod-oidc"


def oidc_file_keys():
    """Which OIDC var NAMES the worktree's env file declares (never read values into logs)."""
    import os
    if not os.path.exists(OIDC_FILE):
        return []
    keys = []
    with open(OIDC_FILE) as fh:
        for line in fh:
            line = line.strip()
            if line.startswith(OIDC_PREFIX) and "=" in line:
                keys.append(line.split("=", 1)[0])
    return sorted(keys)



def env_map():
    """The running container's env, as the process sees it (names -> values)."""
    rc, out = sh(["docker", "inspect", CTR, "--format",
                  "{{range .Config.Env}}{{println .}}{{end}}"])
    env = {}
    for line in out.splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        k, _, v = line.partition("=")
        env[k] = v
    return env


def oidc_fingerprint(env):
    """(name, sha256[:12]) for every OIDC var — never the value itself.

    2026-12-01: a cut recreated the production container from a worktree that did not
    carry ``.env.prod-oidc``. Compose declares that file ``required: false``, so it
    silently started WITHOUT SSO: ``/admin/oidc/start`` answered 503 and the login page
    had no SSO button, while every other post-condition passed. Container env is the only
    place that difference is visible, so the cut now compares it across the recreate.
    """
    import hashlib
    return sorted(
        (k, hashlib.sha256(v.encode()).hexdigest()[:12])
        for k, v in env.items() if k.startswith(OIDC_PREFIX)
    )


def main():
    global ROLLBACK_IMAGE

    log("preflight")
    ROLLBACK_IMAGE = image_id()
    if not ROLLBACK_IMAGE:
        log("abort", why="no running container to roll back to")
        write_receipt("aborted", why="no running container")
        return 2
    rc, out = sh(["docker", "tag", ROLLBACK_IMAGE, ROLLBACK_TAG])
    log("tagged_rollback", image=ROLLBACK_IMAGE, tag=ROLLBACK_TAG, rc=rc)

    pre_requests = db_scalar("select count(*) from requests")
    pre_stamp = db_scalar("select version_num from alembic_version")
    pre_health = health(timeout=10)
    pre_oidc = oidc_fingerprint(env_map())
    log("pre_state", health=pre_health, requests=pre_requests, alembic=pre_stamp,
        image=ROLLBACK_IMAGE, oidc_vars=[k for k, _ in pre_oidc])
    if pre_health != "200":
        log("abort", why="gateway is not healthy BEFORE the cut — refusing to make it worse")
        write_receipt("aborted", why="pre-cut health was not 200")
        return 2

    # --- build while the old container keeps serving ---
    log("build")
    rc, out = sh(COMPOSE + ["build"], timeout=2400)
    if rc != 0:
        log("build_failed", rc=rc, tail=out.strip().splitlines()[-15:])
        write_receipt("aborted", why="build failed", rc=rc)
        return 2
    rc, out = sh(["docker", "images", "--format", "{{.ID}}", "lcp-lcp:latest"])
    new_image = out.strip().splitlines()[0] if out.strip() else ""
    new_image = "sha256:" + new_image if new_image and ":" not in new_image else new_image
    log("built", image=new_image)
    if not new_image or _norm(new_image) == _norm(ROLLBACK_IMAGE):
        log("abort", why="build did not produce a new image id")
        write_receipt("aborted", why="no new image")
        return 2

    # --- recreate (no down/stop/rm) ---
    log("recreate")
    rc, out = sh(COMPOSE + ["up", "-d", "--build"], timeout=1800)
    log("recreate_rc", rc=rc, tail=out.strip().splitlines()[-6:])

    code = health()
    log("health", code=code)
    if code != "200":
        return rollback(f"health after recreate was HTTP {code}")

    # --- post-conditions on the RUNNING container ---
    post_image = image_id()
    if _norm(post_image) != _norm(new_image):
        return rollback(f"running image {post_image} is not the built image {new_image}")

    rc, mounts = sh(["docker", "inspect", CTR, "--format",
                     "{{range .Mounts}}{{.Source}} -> {{.Destination}}{{println}}{{end}}"])
    if f"{PROD_DATA} -> /app/data" not in mounts:
        return rollback(f"the data mount is not the PROD path ({PROD_DATA})")
    # SSO must survive the recreate: compose would rather drop it than fail.
    post_oidc = oidc_fingerprint(env_map())
    pre_h, post_h = dict(pre_oidc), dict(post_oidc)
    # Losing or altering a var that was serving before is always a regression.
    lost = sorted(set(pre_h) - set(post_h))
    changed = sorted(k for k in set(pre_h) & set(post_h) if pre_h[k] != post_h[k])
    if lost or changed:
        detail = []
        if lost:
            detail.append(f"lost {lost}")
        if changed:
            detail.append(f"changed {changed}")
        return rollback("the OIDC env block did not survive the recreate: "
                        + "; ".join(detail))
    # Whatever the worktree's OIDC file declares must be IN the container. Compose
    # declares it `required: false`, so an absent file silently means "no SSO" —
    # which is how the 2026-12-01 cut shipped a prod gateway with SSO off.
    expected = oidc_file_keys()
    missing = sorted(k for k in expected if not post_h.get(k))
    if missing:
        return rollback(f"the worktree declares OIDC vars the container did not get: "
                        f"{missing} — is the env file in the compose context?")
    if expected:
        log("oidc_restored", vars=[k for k in expected], from_file=OIDC_FILE)
    log("oidc_env", vars=sorted(post_h), unchanged=not expected,
        added_if_not_previously_present=sorted(set(post_h) - set(pre_h)))
    if post_oidc:
        rc, out = sh(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
                      "http://127.0.0.1:8734/admin/oidc/start"])
        code = out.strip()
        log("oidc_route", code=code)
        if code == "503":
            return rollback("OIDC env is present but /admin/oidc/start answers 503")

    post_stamp = db_scalar("select version_num from alembic_version")
    post_requests = db_scalar("select count(*) from requests")
    log("post_state", image=post_image, mounts_ok=True, alembic=post_stamp,
        requests=post_requests, pre_requests=pre_requests)
    if post_stamp != pre_stamp:
        return rollback(f"alembic stamp moved {pre_stamp} -> {post_stamp} on a code-only cut")
    try:
        if int(post_requests) < int(pre_requests):
            return rollback(f"request rows DROPPED {pre_requests} -> {post_requests}")
    except ValueError:
        return rollback(f"could not read the request count: {post_requests}")

    # the deliverable: the executor is really in the serving image
    rc, out = sh(["docker", "exec", CTR, "python3", "-c",
                  "import sys;sys.path.insert(0,'/app/src');"
                  "import api.wire_agy_acp as w;"
                  "print('executor',hasattr(w,'forward_agy_acp'));"
                  "print('gate',hasattr(w,'assert_interactive'))"])
    log("surface", out=out.strip().replace("\n", " | "))
    if "executor True" not in out:
        return rollback("wire_agy_acp.forward_agy_acp is not importable in the serving image")
    rc, out = sh(["docker", "exec", CTR, "sh", "-c",
                  "command -v curl || echo NO-CURL"])
    log("curl_present", out=out.strip())

    # --- a REAL completion through the gateway ---
    rc, out = sh(["python3", "-c",
                  "import yaml,json,urllib.request;"
                  "c=yaml.safe_load(open('/root/.hermes/profiles/homelab-expert-l2/config.yaml'));"
                  "k=c['model']['api_key'];"
                  "b=json.dumps({'model':'glm-5.3-flash','messages':[{'role':'user','content':'reply ok'}],'max_tokens':8}).encode();"
                  "r=urllib.request.Request('http://127.0.0.1:8734/l2/chat/completions',data=b,"
                  "headers={'Authorization':'Bearer '+k,'Content-Type':'application/json'});"
                  "res=urllib.request.urlopen(r,timeout=180);"
                  "d=json.loads(res.read());"
                  "print('status',res.status,'usage',bool(d.get('usage')),'provider',d.get('provider'))"])
    log("completion", out=out.strip()[:300])
    if "status 200" not in out or "usage True" not in out:
        return rollback(f"the spine does not serve a completion: {out.strip()[:200]}")

    write_receipt("pass", image=new_image, rollback_image=ROLLBACK_IMAGE,
                  requests=post_requests, alembic=post_stamp, health=code)
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
