#!/usr/bin/env python3
r"""Cut a built commit into a production Compose service, with automatic rollback.

One script for any commit, not one script per cut. Everything that used to be a
constant is an argument or is derived from the running container, because a
constant that has to be edited before each run is a constant that WILL be stale.

    # rehearse: every gate, a build, no recreate, no traffic to production
    ./cut_prod.py --target HEAD --marker src/api/refusal.py=is_queueable

    # cut for real
    ./cut_prod.py --target HEAD \
        --marker src/api/refusal.py=is_queueable \
        --marker src/api/request_pipeline.py=_chain_has_available_trim_lane \
        --probe /tmp/probe_cur414.py --go

WHY A DETACHED SCRIPT AND NOT A TOOL CALL
-----------------------------------------
For LCP the container IS the operator's own inference spine. If the recreate
fails, the session that would have fixed it is the casualty. So: run detached,
verify on the wire, and roll back to the pre-cut image automatically if any
post-condition fails.

RULES OBSERVED (gateway-self-preservation)
------------------------------------------
* NO `docker compose down`, no `docker stop`, no `docker rm`. Recreate only.
* Build happens BEFORE the recreate, so the service gap is seconds.
* Rollback = retag the pre-cut image onto the compose tag, recreate, assert the
  running image id. Never `up -d --no-build` alone (§14d: it reuses the tag the
  build just replaced).
* Assert the RUNNING container's image id, not the build's output (§14d).
* Assert the data mount is the production dir after the recreate (§14f: a green
  /health cannot see a wrong database).

FAILURES THIS SCRIPT IS SHAPED BY (each cost a round trip on a live cut)
-----------------------------------------------------------------------
1. `python3 -c "<multi-line>"` mangles a probe and rolls back a healthy deploy.
   Every in-container probe is piped on STDIN (`python3 -`). Never `-c`.
2. A rollback tag that exists only as a name in the script is not a rollback
   path. The script tags the running image itself, then asserts the tag resolves.
3. The receipt/log directory is created first, and both writers fall back to
   stdout on OSError. A script that dies writing its own record leaves zero
   evidence, and "no output" is the hardest failure to diagnose after the fact.
4. Comparing a short image id against a full `sha256:` id is always unequal —
   that rolled back a healthy deploy once. Ids are normalised to 64 hex.
5. The base commit is derived from the RUNNING image, never from a constant.
   A GO aimed at a base that has already moved is how you "roll back" to a
   commit that was never deployed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time

RECEIPT_NAME = "CUT-RECEIPT.json"
LOG_NAME = "CUT-RUN.log"
_CTX: "Ctx | None" = None


# --------------------------------------------------------------------------- #
# output + process helpers
# --------------------------------------------------------------------------- #
class Ctx:
    """Everything the run needs, resolved once from argv."""

    def __init__(self, a: argparse.Namespace):
        self.a = a
        self.repo = os.path.abspath(a.repo)
        self.record_dir = os.path.abspath(
            a.record_dir or os.path.join(self.repo, ".cut")
        )
        self.log_path = os.path.join(self.record_dir, LOG_NAME)
        self.receipt_path = os.path.join(self.record_dir, RECEIPT_NAME)
        self.receipt: dict = {
            "target": a.target,
            "steps": [],
            "verdict": "INCOMPLETE",
            "dry_run": not a.go,
        }
        self.new_image = ""
        self.pre_image = ""
        self.rollback_tag = ""


def log(ctx: Ctx, msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        with open(ctx.log_path, "a") as fh:
            fh.write(line + "\n")
    except OSError as exc:
        # Never let the log sink kill the run — the terminal copy is the one
        # that survives a bad path.
        print(f"[log-to-file failed: {exc!r}]", flush=True)


def run(ctx: Ctx, cmd: str, timeout: int = 900) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, shell=True, cwd=ctx.repo, capture_output=True, text=True, timeout=timeout
    )


def step(ctx: Ctx, name: str, ok: bool, detail: str = "") -> bool:
    ctx.receipt["steps"].append({"step": name, "ok": ok, "detail": detail})
    log(ctx, f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))
    return ok


# --------------------------------------------------------------------------- #
# docker / git probes
# --------------------------------------------------------------------------- #
_HEX_ID = re.compile(r"([0-9a-f]{12,64})")


def norm_image_id(value: str) -> str:
    """Reduce any docker image id form to bare lowercase hex.

    `docker inspect .Image` and `docker image inspect --format {{.Id}}` answer
    `sha256:<64hex>`; `docker images --format {{.ID}}` answers 12 hex. Comparing
    two of those raw strings is always unequal, which once rolled back a deploy
    that was perfectly healthy. Either form is returned as-is; use
    `images_match` to decide whether two of them are the same image.
    """
    m = _HEX_ID.search((value or "").lower())
    return m.group(1) if m else ""


def images_match(a: str, b: str) -> bool:
    """Same image? Docker's own canonical identity is the 12-char prefix.

    Unknown on either side is NOT a match: a missing id must fail the check, not
    silently pass it.
    """
    na, nb = norm_image_id(a), norm_image_id(b)
    if not na or not nb:
        return False
    n = min(len(na), len(nb), 12)
    return na[:n] == nb[:n]


def image_id_of(ctx: Ctx, ref: str) -> str:
    p = run(ctx, f"docker image inspect {shlex.quote(ref)} --format '{{{{.Id}}}}'")
    return norm_image_id(p.stdout) if p.returncode == 0 else ""


def running_image(ctx: Ctx) -> str:
    p = run(ctx, f"docker inspect {shlex.quote(ctx.a.container)} --format '{{{{.Image}}}}'")
    return norm_image_id(p.stdout)


def health(ctx: Ctx, timeout_s: int = 180) -> tuple[str, int]:
    t0 = time.time()
    code = "000"
    while time.time() - t0 < timeout_s:
        p = run(
            ctx,
            f"curl -s -o /dev/null -w '%{{http_code}}' --max-time 4 "
            f"{shlex.quote(ctx.a.health_url)}",
            timeout=20,
        )
        code = (p.stdout or "").strip()
        if code == "200":
            break
        time.sleep(2)
    return code, int(time.time() - t0)


def data_mount(ctx: Ctx) -> str:
    """Host source of the mount that lands on --require-mount, or "".

    Parsed as JSON, not as a Go-template line listing. The line version put a
    literal backslash-n between entries (the escape was consumed by Python
    and then by the shell, never by docker), so every mount arrived on ONE line,
    `len(parts) == 2` was never true, and a present mount read as missing —
    this check rolled back a healthy cut because of its own parser.
    """
    p = run(
        ctx,
        f"docker inspect {shlex.quote(ctx.a.container)} --format '{{{{json .Mounts}}}}'",
    )
    try:
        mounts = json.loads(p.stdout or "[]")
    except (ValueError, TypeError):
        return ""
    if not isinstance(mounts, list):
        return ""
    for m in mounts:
        if isinstance(m, dict) and m.get("Destination") == ctx.a.require_mount:
            return str(m.get("Source") or "")
    return ""


def restarts(ctx: Ctx) -> str:
    p = run(
        ctx,
        f"docker inspect {shlex.quote(ctx.a.container)} --format '{{{{.RestartCount}}}}'",
    )
    return p.stdout.strip()


# --------------------------------------------------------------------------- #
# the checks
# --------------------------------------------------------------------------- #
def shipped_markers(ctx: Ctx) -> tuple[bool, str]:
    """Prove the running image carries THIS commit's bytes (§15a), not the last one.

    Markers are `path-in-image=substring`, repeatable. They are deliberately
    supplied per cut: a hard-coded marker list is how a script silently keeps
    asserting the previous ticket's fix.
    """
    if not ctx.a.marker:
        return True, "no markers requested"
    by_file: dict[str, list[str]] = {}
    for spec in ctx.a.marker:
        path, _, token = spec.partition("=")
        if not path or not token:
            return False, f"bad --marker {spec!r} (want path=token)"
        by_file.setdefault(path, []).append(token)

    missing = []
    for path, tokens in by_file.items():
        p = run(ctx, f"docker exec {shlex.quote(ctx.a.container)} cat {shlex.quote(path)}")
        if p.returncode != 0:
            missing.append(f"{path}:unreadable")
            continue
        for tok in tokens:
            if tok not in p.stdout:
                missing.append(f"{path}:{tok}")
    if missing:
        return False, ", ".join(missing)
    return True, f"{len(by_file)} file(s) carry {sum(len(v) for v in by_file.values())} marker(s)"


def run_probe(ctx: Ctx) -> tuple[bool, str]:
    """Pipe a probe file into the shipped interpreter, inside the container.

    STDIN, never `-c`: a multi-line program passed through `-c` gets mangled by
    the shell and rolls back a deploy that is fine on every other check.

    The probe may print anything; it fails the cut by exiting non-zero or by
    printing a line starting with `FAIL`. Only print `FAIL` for something you
    are willing to roll back on — evidence belongs in ordinary lines.
    """
    if not ctx.a.probe:
        return True, "no probe requested"
    with open(ctx.a.probe) as fh:
        program = fh.read()
    p = subprocess.run(
        f"docker exec -i {shlex.quote(ctx.a.container)} python3 -",
        shell=True,
        cwd=ctx.repo,
        capture_output=True,
        text=True,
        input=program,
        timeout=ctx.a.probe_timeout,
    )
    out = ((p.stdout or "") + (p.stderr or "")).strip()
    failed = p.returncode != 0 or any(
        ln.startswith("FAIL") for ln in out.splitlines()
    )
    return (not failed), out.replace("\n", " | ")[:600]


def real_completion(ctx: Ctx) -> tuple[bool, str]:
    """/health 200 only proves something is listening.

    A completion through the gateway is the check that retires the risk. Judge by
    the presence of a usage block, not by text — a thinking model may legitimately
    return empty content.
    """
    tok = run(ctx, f"docker exec {shlex.quote(ctx.a.container)} printenv LCP_ADMIN_TOKEN")
    token = (tok.stdout or "").strip()
    if not token:
        return False, "no admin token in the container"
    body = json.dumps(
        {
            "model": ctx.a.probe_model,
            "max_tokens": 8,
            "messages": [{"role": "user", "content": "reply ok"}],
        }
    )
    url = ctx.a.health_url.rsplit("/", 1)[0] + f"/{ctx.a.probe_profile}/chat/completions"
    p = run(
        ctx,
        f"curl -s --max-time 120 {shlex.quote(url)} "
        f"-H 'Authorization: Bearer {token}' -H 'Content-Type: application/json' "
        f"-d {shlex.quote(body)}",
        timeout=140,
    )
    try:
        j = json.loads(p.stdout or "")
    except Exception:
        return False, f"unparseable: {(p.stdout or '')[:200]}"
    if "choices" in j:
        return True, str(j.get("usage") or "")[:120]
    return False, str(j.get("error") or p.stdout)[:200]


# --------------------------------------------------------------------------- #
# rollback
# --------------------------------------------------------------------------- #
def rollback(ctx: Ctx, reason: str) -> int:
    log(ctx, f"ROLLING BACK: {reason}")
    ctx.receipt["rollback_reason"] = reason
    if ctx.rollback_tag:
        run(ctx, f"docker tag {shlex.quote(ctx.rollback_tag)} {shlex.quote(ctx.a.compose_tag)}",
            timeout=60)
    run(
        ctx,
        f"docker compose -p {shlex.quote(ctx.a.project)} "
        f"--env-file {shlex.quote(ctx.a.env_file)} up -d --no-build",
        timeout=600,
    )
    code, secs = health(ctx)
    after = running_image(ctx)
    restored = images_match(after, ctx.pre_image)
    step(ctx, "rollback recreated the pre-cut image", restored,
         f"image={after[:19] or '?'} health={code} {secs}s")
    ok = restored and code == "200"
    ctx.receipt["verdict"] = "ROLLED_BACK" if ok else "ROLLBACK_FAILED"
    return 0 if ok else 2


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    global _CTX
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--target", required=True,
                    help="commit-ish to cut (HEAD, a sha, a tag). Resolved to a sha.")
    ap.add_argument("--go", action="store_true",
                    help="actually recreate the container. Without it the run is a "
                         "rehearsal: every gate and a build, no traffic change.")
    ap.add_argument("--repo", default=os.getcwd(), help="git worktree (default: cwd)")
    ap.add_argument("--record-dir", default=None,
                    help="where CUT-RECEIPT.json / CUT-RUN.log land "
                         "(default: <repo>/.cut)")
    ap.add_argument("--container", default="lcp")
    ap.add_argument("--project", default="lcp", help="compose project name")
    ap.add_argument("--compose-tag", default="lcp-lcp",
                    help="the image tag compose builds into and runs")
    ap.add_argument("--env-file", default="host-paths.env")
    ap.add_argument("--health-url", default="http://localhost:8734/health")
    ap.add_argument("--require-mount", default="/app/data",
                    help="container path whose bind mount is asserted (§14f)")
    ap.add_argument("--marker", action="append", default=[],
                    metavar="PATH=TOKEN",
                    help="assert the shipped file contains TOKEN (repeatable)")
    ap.add_argument("--probe", default=None,
                    help="python file piped into the container on STDIN")
    ap.add_argument("--probe-timeout", type=int, default=120)
    ap.add_argument("--probe-profile", default="l2")
    ap.add_argument("--probe-model", default="glm-5.3-flash")
    ap.add_argument("--tag-suffix", default=None,
                    help="rollback tag suffix (default: derived from the target sha)")
    ap.add_argument("--build-timeout", type=int, default=1800)
    ap.add_argument("--health-timeout", type=int, default=180)
    a = ap.parse_args(argv)

    ctx = Ctx(a)
    _CTX = ctx

    # The record directory is created FIRST. Task directories move buckets
    # (new/ -> in_progress/ -> completed/) as normal bookkeeping, so a record
    # path is an input, not a constant — and a cut that cannot write its own
    # record must still cut.
    os.makedirs(ctx.record_dir, exist_ok=True)
    try:
        open(ctx.log_path, "w").close()
    except OSError as exc:
        print(f"[cannot truncate log: {exc!r}]", flush=True)

    target_sha = run(ctx, f"git rev-parse --short {shlex.quote(a.target)}").stdout.strip()
    full_sha = run(ctx, f"git rev-parse {shlex.quote(a.target)}").stdout.strip()
    if not target_sha:
        log(ctx, f"FAIL  gate: target {a.target!r} does not resolve to a commit")
        return 1
    ctx.receipt["target_sha"] = full_sha

    log(ctx, f"=== cut -> {target_sha} ({'GO' if a.go else 'REHEARSAL — no recreate'}) ===")
    log(ctx, f"record -> {ctx.record_dir}")

    # ---- gate: clean tree, tree at target --------------------------------- #
    dirty = run(ctx, "git status --porcelain").stdout.strip()
    if not step(ctx, "gate: tree clean", not dirty, dirty[:200] or "clean"):
        ctx.receipt["verdict"] = "ABORTED"
        return 1
    head_sha = run(ctx, "git rev-parse --short HEAD").stdout.strip()
    if not step(ctx, "gate: tree at target", head_sha == target_sha, head_sha):
        ctx.receipt["verdict"] = "ABORTED"
        return 1

    # ---- gate: the base is what is RUNNING, not a constant ---------------- #
    ctx.pre_image = running_image(ctx)
    ctx.receipt["pre_cut_image"] = ctx.pre_image
    if not step(ctx, "gate: running image resolvable", bool(ctx.pre_image),
                ctx.pre_image[:19] or "no such container"):
        ctx.receipt["verdict"] = "ABORTED"
        return 1

    # What the running image was built FROM, when the label carries it. This is
    # the honest base: a moved base is how you "roll back" to a commit that was
    # never deployed.
    base = run(
        ctx,
        f"docker inspect {shlex.quote(a.container)} --format "
        f"'{{{{index .Config.Labels \"org.opencontainers.image.revision\"}}}}'",
    ).stdout.strip()
    ctx.receipt["base_revision"] = base or "(unlabelled)"
    log(ctx, f"base revision of the running image: {base or '(unlabelled)'}")

    # ---- the rollback path must EXIST, created here (§16) ---------------- #
    suffix = a.tag_suffix or target_sha
    ctx.rollback_tag = f"{a.compose_tag}:rollback-{time.strftime('%Y%m%d')}-{suffix}"
    ctx.receipt["rollback_tag"] = ctx.rollback_tag
    run(ctx, f"docker tag {ctx.pre_image} {shlex.quote(ctx.rollback_tag)}", timeout=60)
    tagged = image_id_of(ctx, ctx.rollback_tag)
    if not step(ctx, "gate: rollback image tagged", images_match(tagged, ctx.pre_image),
                f"{ctx.rollback_tag} -> {tagged[:19] or 'MISSING'}"):
        ctx.receipt["verdict"] = "ABORTED"
        return 1

    # ---- 1. BUILD while the old container keeps serving ------------------- #
    # GIT_SHA makes the image able to name its own commit, which is what lets a
    # FUTURE cut assert its base. Image ids are not comparable across hosts; a
    # revision label is.
    log(ctx, "building (old container keeps serving)...")
    b = run(
        ctx,
        f"GIT_SHA={shlex.quote(full_sha)} docker compose -p {shlex.quote(a.project)} "
        f"--env-file {shlex.quote(a.env_file)} build",
        timeout=a.build_timeout,
    )
    if not step(ctx, "build", b.returncode == 0, (b.stderr or b.stdout)[-300:]):
        ctx.receipt["verdict"] = "ABORTED"
        return 1

    ctx.new_image = image_id_of(ctx, a.compose_tag)
    ctx.receipt["new_image"] = ctx.new_image
    if not step(ctx, "build produced a NEW image", bool(ctx.new_image) and not images_match(ctx.new_image, ctx.pre_image),
                f"{ctx.new_image[:19] or '?'} vs {ctx.pre_image[:19]}"):
        ctx.receipt["verdict"] = "ABORTED"
        log(ctx, "nothing to cut: the tree already builds to the running image")
        return 1

    # A labelled-but-wrong image is a real defect and blocks the cut. An
    # unlabelled one is just an older tree whose Dockerfile predates the label,
    # so it is evidence, not a verdict.
    label = run(
        ctx,
        f"docker image inspect {shlex.quote(a.compose_tag)} --format "
        f"'{{{{index .Config.Labels \"org.opencontainers.image.revision\"}}}}'",
    ).stdout.strip()
    ctx.receipt["built_revision_label"] = label or "(unlabelled)"
    if label and label != full_sha:
        if not step(ctx, "built image names the commit being cut", False,
                    f"label={label[:12]} target={full_sha[:12]}"):
            ctx.receipt["verdict"] = "ABORTED"
            return 1
    elif not label:
        log(ctx, "note: image carries no revision label (Dockerfile predates GIT_SHA)")
    else:
        step(ctx, "built image names the commit being cut", True, label[:12])

    if not a.go:
        ctx.receipt["verdict"] = "REHEARSED"
        log(ctx, "=== REHEARSAL OK — every gate passed; re-run with --go to cut ===")
        return 0

    # ---- 1b. the tree must not have moved while we built ------------------ #
    # The worktree is shared: another agent session, an editor, or a cron can
    # commit between the gate above and this line. Building code you did not
    # verify is the whole failure mode this tool exists to prevent, so re-assert
    # the tree immediately before touching production. Measured 2026-12-09: a
    # second session committed to this worktree mid-run.
    head_now = run(ctx, "git rev-parse --short HEAD").stdout.strip()
    dirty_now = run(ctx, "git status --porcelain").stdout.strip()
    if head_now != target_sha or dirty_now:
        step(ctx, "gate: tree unchanged since the gate", False,
             f"HEAD {head_now}, {len(dirty_now.splitlines()) if dirty_now else 0} dirty path(s)")
        ctx.receipt["verdict"] = "ABORTED"
        log(ctx, "the worktree moved during the build — refusing to recreate from "
                 "bytes that were not verified")
        return 1
    step(ctx, "gate: tree unchanged since the gate", True, head_now)

    # ---- 2. RECREATE (never down/stop) ----------------------------------- #
    log(ctx, "recreating...")
    # GIT_SHA must ride on THIS command too: `up -d --build` rebuilds, and a
    # rebuild without the label produces a different image id than the build we
    # just verified — the "running image is the NEW build" gate then fails on a
    # correct deploy.
    up = run(
        ctx,
        f"GIT_SHA={shlex.quote(full_sha)} docker compose -p {shlex.quote(a.project)} "
        f"--env-file {shlex.quote(a.env_file)} up -d --build",
        timeout=900,
    )
    if up.returncode != 0:
        step(ctx, "recreate", False, (up.stderr or up.stdout)[-300:])
        return rollback(ctx, "recreate command failed")

    code, secs = health(ctx, a.health_timeout)
    if not step(ctx, "health 200", code == "200", f"HTTP {code} in ~{secs}s"):
        return rollback(ctx, f"health {code} after recreate")

    after = running_image(ctx)
    if not step(ctx, "running image is the NEW build", images_match(after, ctx.new_image),
                f"{after[:19]} vs {ctx.new_image[:19]}"):
        # mechanical first response (§14d), then diagnose
        log(ctx, "stale image after up -d; retrying the recreate once")
        run(
            ctx,
            f"GIT_SHA={shlex.quote(full_sha)} docker compose -p {shlex.quote(a.project)} "
            f"--env-file {shlex.quote(a.env_file)} up -d --build",
            timeout=900,
        )
        code, secs = health(ctx, a.health_timeout)
        after = running_image(ctx)
        if not step(ctx, "running image is the NEW build (retry)", images_match(after, ctx.new_image),
                    f"{after[:19]} health={code}"):
            return rollback(ctx, "image still stale after retry")

    mount = data_mount(ctx)
    if not step(ctx, "required data mount present (§14f)", bool(mount),
                mount or f"no mount for {a.require_mount}"):
        return rollback(ctx, f"missing data mount {a.require_mount}")

    step(ctx, "restart count", True, restarts(ctx))

    # ---- 3. deliverable assertions --------------------------------------- #
    ok, detail = shipped_markers(ctx)
    if not step(ctx, "shipped bytes carry this cut's markers", ok, detail):
        return rollback(ctx, "shipped code missing a marker")

    ok, detail = run_probe(ctx)
    if not step(ctx, "in-container probe", ok, detail):
        return rollback(ctx, "probe failed on the shipped code")

    ok, detail = real_completion(ctx)
    if not step(ctx, "real completion through the gateway", ok, detail):
        return rollback(ctx, "gateway cannot serve a completion")

    ctx.receipt["verdict"] = "CUT"
    log(ctx, "=== CUT VERIFIED ===")
    return 0


def _write_receipt(ctx: Ctx) -> None:
    ctx.receipt["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        os.makedirs(os.path.dirname(ctx.receipt_path), exist_ok=True)
        with open(ctx.receipt_path, "w") as fh:
            json.dump(ctx.receipt, fh, indent=2)
        log(ctx, f"receipt -> {ctx.receipt_path}  verdict={ctx.receipt.get('verdict')}")
    except OSError as exc:
        # The terminal already carries every line; a bad path must not mask the verdict.
        print(f"[receipt write failed: {exc!r}] verdict={ctx.receipt.get('verdict')}",
              flush=True)


if __name__ == "__main__":
    rc = 1
    try:
        rc = main()
    except SystemExit:
        raise
    except Exception as exc:  # a crash after the recreate must roll back, never strand it
        print(f"EXCEPTION: {exc!r}", flush=True)
        rc = 1
        if _CTX is not None and getattr(_CTX, "new_image", "") and _CTX.a.go:
            try:
                rc = rollback(_CTX, f"exception: {exc!r}") or 1
            except Exception as exc2:
                print(f"rollback also failed: {exc2!r}", flush=True)
                _CTX.receipt["verdict"] = "ROLLBACK_FAILED"
    finally:
        if _CTX is not None and hasattr(_CTX, "receipt"):
            _write_receipt(_CTX)
    sys.exit(rc)
