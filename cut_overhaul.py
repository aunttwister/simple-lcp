"""Detached, self-rolling-back cut of LCP staging :8735 AND prod :8734 — UI/UX overhaul (2e311eb).

Operator GO 2026-12-01: "go now, there is new commits in the repo". The overhaul
landed on origin/main as 2e311eb ("merge: feat/ui-ux-overhaul into main (6-page UI,
3-mode Smart Routing, alembic 042, publishing docs)"), 254 files, +11292/-52458.

This is a NON-ADDITIVE schema cut: alembic 042_simplify_schema_and_provider_types
(a) rebuilds audit_logs without user/team FKs, (b) DROPS ~26 retired tables
(arena_boards/taxonomy_map/model_ratings/rating_*/intent_taxonomies/MDM mi_*/
model_capabilities/routing_judgments/setup_state/users/teams), (c) rebuilds
provider_types with a generalized CHECK. Its downgrade() is a no-op, so the
rollback for the DATA is a file snapshot taken before the cut; the rollback for
the IMAGE is the pinned tag.

Alembic dance (skill §14b, mirrored):
  - prod + staging DBs are at 043 (the judge-loop line: 042_gemini -> 043).
  - the overhaul line's head is 042_simplify (down_revision 041) and knows NOTHING
    of "043"; booting the new image on a DB stamped 043 crash-loops with
    "Can't locate revision identified by '043'".
  - forward: build first, then stamp 043 -> 041, then recreate. The new image's
    CMD runs `alembic upgrade head` -> 042_simplify -> DB lands at 042.
  - rollback after a forward migration: retag the OLD image onto the compose tag,
    recreate. The OLD image's chain is 041 -> 042(gemini) -> 043, and it sees DB
    at "042", so its own CMD applies 043 (guarded column add) and the old code
    boots. Schema stays at the simplified shape (dropped tables are gone; that is
    what the snapshot is for).

Built from the DETACHED WORKTREE, never the shared checkout: a sibling session was
editing src/api/wire_agy_acp.py + src/api/tools/agy_cli.py in
/your/data/docker-apps/simple-lcp at cut time. The shared checkout is not touched.

Safety per gateway-self-preservation:
  - `up -d` only. No down / stop / rm anywhere in this file.
  - runs detached; the session may die mid-cut (the gateway is its own spine).
  - staging first; prod only after staging verifies.
"""
import json
import shutil
import subprocess
import sys
import time
import urllib.request
import urllib.error

WT = "/your/data/docker-apps/simple-lcp-overhaul-wt"
NEW_SHA_EXPECTED = "2e311eb"
OLD_SHA = "3d3dee1"
PROD_ROLLBACK_TAG = "lcp-lcp:rollback-20261201-overhaul"
STAG_ROLLBACK_TAG = "lcp-staging-lcp-staging:rollback-20261201-overhaul"
RECEIPT = WT + "/.cut-receipt-overhaul.json"
PROBE_FILES = ["src/api/smart_routing.py", "src/main.py",
               "src/ui/templates/jinja/pages/spend.html"]
PROD_BASE = "http://127.0.0.1:8734"
STAG_BASE = "http://127.0.0.1:8735"
COMPLETION_BODY = json.dumps({
    "model": "glm-5.3-flash",
    "messages": [{"role": "user", "content": "reply ok"}],
    "max_tokens": 8,
}).encode()

receipt = {"started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "old_sha": OLD_SHA, "new_sha_expected": NEW_SHA_EXPECTED,
           "rollback_tags": [PROD_ROLLBACK_TAG, STAG_ROLLBACK_TAG], "steps": []}


def step(name, ok, detail):
    receipt["steps"].append({"step": name, "ok": ok, "detail": detail})
    print(("PASS " if ok else "FAIL ") + name + " :: " + str(detail)[:600], flush=True)
    return ok


def sh(cmd, timeout=1800):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True,
                          cwd=WT, timeout=timeout)


def http(base, path, headers=None, data=None):
    req = urllib.request.Request(base + path, headers=headers or {}, data=data)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:  # noqa: BLE001 - any failure is a failure
        return 0, str(e).encode()


def wait_health(base, tries=120):
    code = 0
    for _ in range(tries):
        code, _ = http(base, "/health")
        if code == 200:
            break
        time.sleep(2)
    return code


def db_version(ctr):
    out = sh("docker exec %s python3 -c \"import sqlite3;print(sqlite3.connect("
             "'file:/app/data/costs.db?mode=ro',uri=True).execute("
             "'select version_num from alembic_version').fetchone()[0])\"" % ctr).stdout.strip()
    return out


def snapshot(ctr, label):
    """Consistent sqlite backup into the bind-mounted data dir (host-visible)."""
    dest = "/app/data/costs.db.snapshot-overhaul-20261201"
    r = sh("docker exec %s python3 -c \""
           "import sqlite3;src=sqlite3.connect('/app/data/costs.db');dst=sqlite3.connect('%s');"
           "src.backup(dst);dst.close();src.close();print('snapshot-ok')\"" % (ctr, dest))
    ok = r.returncode == 0 and "snapshot-ok" in r.stdout
    return step("snapshot-%s" % label, ok, (r.stdout + r.stderr).strip()[-300:])


def stamp(ctr, value):
    r = sh("docker exec %s python3 -c \"import sqlite3;con=sqlite3.connect("
           "'/app/data/costs.db');con.execute(\\\"update alembic_version set "
           "version_num='%s'\\\");con.commit();print('stamped')\"" % (ctr, value))
    ok = r.returncode == 0 and "stamped" in r.stdout
    return step("stamp-%s-to-%s" % (ctr, value), ok, (r.stdout + r.stderr).strip()[-300:])


def image_matches_commit(ctr):
    details = []
    ok = True
    for f in PROBE_FILES:
        img = sh("docker exec %s md5sum /app/%s" % (ctr, f)).stdout.split()
        tree = sh("md5sum %s" % f).stdout.split()
        good = bool(img and tree and img[0] == tree[0])
        details.append("%s:%s" % (f.rsplit("/", 1)[-1], "ok" if good else "MISMATCH"))
        ok = ok and good
    return ok, " ".join(details)


def page_ok(base, ctr, path, marker):
    tok = sh("docker exec %s printenv LCP_ADMIN_TOKEN" % ctr).stdout.strip()
    if not tok:
        return False, "no token"
    code, body = http(base, path, headers={"Authorization": "Bearer " + tok})
    return (code == 200 and marker.encode() in body), "code=%s marker=%s" % (
        code, marker.encode() in body)


def cut(env):
    """env = 'stag' | 'prod'."""
    if env == "stag":
        ctr, base, compose = "lcp-staging", STAG_BASE, \
            "docker compose -f docker-compose.staging.yml --env-file host-paths.staging.env -p simple-lcp"
        rb_tag = STAG_ROLLBACK_TAG
    else:
        ctr, base, compose = "lcp", PROD_BASE, \
            "docker compose -f docker-compose.yml --env-file host-paths.env -p lcp"
        rb_tag = PROD_ROLLBACK_TAG

    # 0. tracked tree clean; HEAD is the overhaul merge (or one commit on top:
    #    the date-brittle test fix)
    out = sh("git status --porcelain").stdout.strip()
    dirty = [l for l in out.splitlines() if l.strip() and not l.startswith("??")]
    if not step(env + "-clean-tree", not dirty, repr(dirty)):
        return False
    head = sh("git rev-parse --short HEAD").stdout.strip()
    anc = sh("git merge-base --is-ancestor %s HEAD" % NEW_SHA_EXPECTED)
    if not step(env + "-head-carries-overhaul", anc.returncode == 0, "HEAD=" + head):
        return False
    receipt["new_sha"] = head

    # 1. data snapshot BEFORE the non-additive migration
    if not snapshot(ctr, env):
        return False

    # 2. build while the old container still serves (no recreate yet)
    b = sh(compose + " build")
    if not step(env + "-build", b.returncode == 0, (b.stdout + b.stderr)[-500:]):
        return False

    # 3. the DB is at 043, which the new line does not know -> stamp down to 041
    cur = db_version(ctr)
    if cur != "043":
        return step(env + "-pre-stamp-version-043", False, "unexpected version=" + cur)
    if not stamp(ctr, "041"):
        return rollback(env, ctr, base, compose, rb_tag, "could not stamp 043 -> 041")

    # 4. recreate (fast now, image already built) - the CMD runs upgrade head -> 042
    u = sh(compose + " up -d --no-build")
    if not step(env + "-up", u.returncode == 0, (u.stdout + u.stderr)[-500:]):
        return rollback(env, ctr, base, compose, rb_tag, "up failed")

    code = wait_health(base)
    if not step(env + "-health-200", code == 200, "health=%s" % code):
        return rollback(env, ctr, base, compose, rb_tag, "health did not return 200")

    # 5. the migration actually ran and landed on 042
    ver = db_version(ctr)
    if not step(env + "-alembic-042", ver == "042", "version=" + ver):
        return rollback(env, ctr, base, compose, rb_tag, "DB not at 042 after boot")

    # 6. mount + compose identity (a green /health cannot see a wrong DB)
    want_dir = "/your/data/app/lcp/data" if env == "prod" else "/your/data/app/lcp-staging/data"
    mounts = sh("docker inspect %s --format '{{range .Mounts}}{{.Source}} -> "
                "{{.Destination}}{{\"\\n\"}}{{end}}'" % ctr).stdout
    if not step(env + "-mount-correct", want_dir + " -> /app/data" in mounts,
                mounts.strip()[:300]):
        return rollback(env, ctr, base, compose, rb_tag, "wrong data dir mounted")
    cfg = sh("docker inspect %s --format '{{index .Config.Labels "
             "\"com.docker.compose.project.config_files\"}}'" % ctr).stdout.strip()
    want_cfg = "simple-lcp-overhaul-wt/docker-compose" + (
        ".staging.yml" if env == "stag" else ".yml")
    if not step(env + "-compose-is-worktree", cfg.endswith(want_cfg), cfg):
        return rollback(env, ctr, base, compose, rb_tag, "created from the wrong compose file")

    # 7. the deliverable is SERVED: the new entity pages exist (old build 404s them)
    ok1, d1 = page_ok(base, ctr, "/spend", "spend")
    ok2, d2 = page_ok(base, ctr, "/traffic", "traffic")
    if not step(env + "-new-pages-served", ok1 and ok2, "spend[%s] traffic[%s]" % (d1, d2)):
        return rollback(env, ctr, base, compose, rb_tag, "overhaul pages not served")

    # 8. the image is the commit
    ok, det = image_matches_commit(ctr)
    if not step(env + "-image-matches-commit", ok, det):
        return rollback(env, ctr, base, compose, rb_tag, "image is not the commit")

    return True


def rollback(env, ctr, base, compose, rb_tag, reason):
    print("ROLLBACK %s: %s" % (env, reason), flush=True)
    receipt[env + "_rollback"] = reason
    rb = sh("docker tag %s %s:latest" % (
        rb_tag, "lcp-staging-lcp-staging" if env == "stag" else "lcp-lcp"))
    if not step(env + "-retag-rollback-image", rb.returncode == 0, rb.stderr[-200:]):
        return False
    # after a forward migration the DB sits at 042; the OLD image knows 042
    # (its own gemini 042) and its CMD applies its guarded 043 on boot.
    cur = db_version(ctr)
    step(env + "-pre-rollback-version", True, "version=" + cur)
    u = sh(compose + " up -d --no-build")
    code = wait_health(base)
    rid = sh("docker inspect %s --format '{{.Image}}'" % ctr).stdout.strip()
    want = sh("docker inspect %s --format '{{.Id}}'" % rb_tag).stdout.strip()
    ok = code == 200 and rid == want
    step(env + "-rollback", ok, "up rc=%s health=%s image=%s want=%s post_version=%s" % (
        u.returncode, code, rid[:19], want[:19], db_version(ctr)))
    return False


def prod_completion():
    tok = sh("docker exec lcp printenv LCP_ADMIN_TOKEN").stdout.strip()
    hdr = {"Authorization": "Bearer " + tok, "Content-Type": "application/json"}
    code, resp = http(PROD_BASE, "/l2/chat/completions", headers=hdr, data=COMPLETION_BODY)
    try:
        usage = json.loads(resp).get("usage", {})
    except Exception:  # noqa: BLE001
        usage = {}
    ok = code == 200 and usage.get("total_tokens", 0) > 0
    return step("prod-completion-through-gateway", ok, "code=%s usage=%s" % (code, usage))


def write_receipt():
    receipt["ended"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with open(RECEIPT, "w") as f:
        json.dump(receipt, f, indent=1)


if __name__ == "__main__":
    stag = prod = False
    try:
        stag = cut("stag")
        if stag:
            prod = cut("prod")
            if prod and not prod_completion():
                prod = rollback("prod", "lcp", PROD_BASE,
                                "docker compose -f docker-compose.yml --env-file "
                                "host-paths.env -p lcp", PROD_ROLLBACK_TAG,
                                "gateway did not complete a real request")
        if prod:
            r = sh("docker inspect lcp --format '{{.RestartCount}} {{.State.StartedAt}}'")
            receipt["post"] = {"restarts_and_start": r.stdout.strip()}
            step("prod-done", True, r.stdout.strip())
    except Exception as e:  # noqa: BLE001 - the receipt must survive anything
        receipt["exception"] = repr(e)
        try:
            prod = rollback("prod", "lcp", PROD_BASE,
                            "docker compose -f docker-compose.yml --env-file "
                            "host-paths.env -p lcp", PROD_ROLLBACK_TAG,
                            "unhandled exception: %r" % e)
        except Exception as e2:  # noqa: BLE001
            receipt["rollback_error"] = repr(e2)
    finally:
        write_receipt()
    print("CUT " + ("OK" if (stag and prod) else "PARTIAL/ROLLED BACK"), flush=True)
    sys.exit(0 if (stag and prod) else 1)
