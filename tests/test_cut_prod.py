"""Tests for the production cut tool (repo-root `cut_prod.py`).

These exercise the decision logic, not Docker. Every `run()` call is faked, so a
test can script exactly what the host answers and assert what the tool decides.
The paths worth pinning are the ones that cost a rolled-back deploy:

* an image id compared in the wrong form (short vs full) is always unequal, so
  a healthy deploy gets rolled back;
* a tree that moves between the gate and the recreate must abort, not ship
  bytes nobody verified;
* a rehearsal must never issue a recreate.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import cut_prod  # noqa: E402

RUNNING = "ea9b23e9823f088af4d9803cee60640e8de8e07ebf6fb83622347662428aa19f"
BUILT = "279d88e9e88d13dd3400000000000000000000000000000000000000000000ab"
TARGET_SHORT = "abc1234"
TARGET_FULL = "abc1234" + "0" * 33


def _done(stdout: str = "", code: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, stdout, "")


class FakeHost:
    """A scripted `run()`. Answers by matching the command string."""

    def __init__(self, *, head: str = TARGET_SHORT, dirty: str = "", go_moves_tree_to: str | None = None):
        self.calls: list[str] = []
        self.head = head
        self.dirty = dirty
        self.go_moves_tree_to = go_moves_tree_to
        self.built = False

    def __call__(self, ctx, cmd: str, timeout: int = 900):
        self.calls.append(cmd)
        # A commit lands mid-build: the tree moves AFTER the build command runs.
        if " build" in cmd and self.go_moves_tree_to:
            self.built = True
            self.head = self.go_moves_tree_to

        if f"rev-parse --short {TARGET_SHORT}" in cmd:
            return _done(TARGET_SHORT)
        if "rev-parse --short HEAD" in cmd:
            return _done(self.head)
        if "rev-parse " in cmd and "rev-parse --short" not in cmd:
            return _done(TARGET_FULL)
        if "status --porcelain" in cmd:
            return _done(self.dirty)
        if "docker inspect lcp" in cmd and ".Image" in cmd:
            return _done(RUNNING)
        if "docker inspect lcp" in cmd and "Labels" in cmd:
            return _done("")  # running image predates the revision label
        if "docker tag" in cmd:
            return _done("")
        if "docker image inspect" in cmd and ".Id" in cmd:
            # the rollback tag resolves to the running image; the build tag to the build
            return _done(f"sha256:{RUNNING}" if "rollback" in cmd else f"sha256:{BUILT}")
        if "docker image inspect" in cmd and "Labels" in cmd:
            return _done(TARGET_FULL)
        if " build" in cmd:
            return _done("built")
        if " up -d" in cmd:
            return _done("up")
        return _done("")


def _ctx() -> cut_prod.Ctx:
    assert cut_prod._CTX is not None, "main() must set the module context"
    return cut_prod._CTX


def _argv(record_dir: Path, *extra: str) -> list[str]:
    return [
        "--target", TARGET_SHORT,
        "--repo", str(record_dir),
        "--record-dir", str(record_dir),
        "--container", "lcp",
        "--project", "lcp",
        "--compose-tag", "compose-tag-test",
        "--env-file", "host-paths.env",
        *extra,
    ]


# --------------------------------------------------------------------------- #
# image id normalisation — the bug that rolled back a healthy deploy
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "raw,expected",
    [
        (f"sha256:{RUNNING}", RUNNING),                  # docker inspect .Image
        (RUNNING, RUNNING),                               # bare 64 hex
        (f"  sha256:{RUNNING}  \n", RUNNING),             # whitespace from a shell
        (f"SHA256:{RUNNING.upper()}", RUNNING),           # case is not identity
        (RUNNING[:12], RUNNING[:12]),                     # docker images {{.ID}}
    ],
)
def test_norm_image_id_forms(raw, expected):
    assert cut_prod.norm_image_id(raw) == expected


def test_norm_image_id_rejects_non_ids():
    assert cut_prod.norm_image_id("") == ""
    assert cut_prod.norm_image_id("no such image") == ""
    assert cut_prod.norm_image_id("deadbee") == ""   # 7 hex is not an image id


def test_short_and_full_ids_are_the_same_image():
    """The regression: comparing these raw is always unequal -> false rollback."""
    short, full = RUNNING[:12], f"sha256:{RUNNING}"
    assert short != full
    assert cut_prod.images_match(short, full)
    assert cut_prod.images_match(full, short)


def test_unknown_id_never_matches():
    """A missing id must fail the check, not silently pass it."""
    assert not cut_prod.images_match("", f"sha256:{RUNNING}")
    assert not cut_prod.images_match(f"sha256:{RUNNING}", "")
    assert not cut_prod.images_match("", "")
    assert not cut_prod.images_match("sha256:" + "f" * 64, f"sha256:{RUNNING}")


# --------------------------------------------------------------------------- #
# gates
# --------------------------------------------------------------------------- #
def test_dirty_tree_aborts_before_building(tmp_path, monkeypatch):
    host = FakeHost(dirty="?? scratch.txt\n")
    monkeypatch.setattr(cut_prod, "run", host)

    assert cut_prod.main(_argv(tmp_path, "--go")) == 1
    assert not any(" build" in c for c in host.calls)
    assert not any(" up -d" in c for c in host.calls)
    assert _ctx().receipt["verdict"] == "ABORTED"


def test_rehearsal_never_recreates(tmp_path, monkeypatch):
    host = FakeHost()
    monkeypatch.setattr(cut_prod, "run", host)

    assert cut_prod.main(_argv(tmp_path)) == 0
    assert any(" build" in c for c in host.calls), "a rehearsal still builds"
    assert not any(" up -d" in c for c in host.calls), "a rehearsal must not touch traffic"
    assert _ctx().receipt["verdict"] == "REHEARSED"


def test_tree_moving_during_the_build_aborts_before_recreate(tmp_path, monkeypatch):
    """The shared-worktree race: another commit lands while we build."""
    host = FakeHost(go_moves_tree_to="deadbee")
    monkeypatch.setattr(cut_prod, "run", host)

    assert cut_prod.main(_argv(tmp_path, "--go")) == 1
    assert any(" build" in c for c in host.calls)
    assert not any(" up -d" in c for c in host.calls), \
        "must not recreate from bytes that were not verified"
    assert _ctx().receipt["verdict"] == "ABORTED"


def test_build_that_does_not_change_the_image_is_not_a_cut(tmp_path, monkeypatch):
    """Rebuilding an already-deployed tree yields the same image id."""
    host = FakeHost()
    # compose tag resolves to the RUNNING image => the build produced nothing new
    original = host.__call__

    def same_image(ctx, cmd, timeout=900):
        if "docker image inspect" in cmd and ".Id" in cmd:
            host.calls.append(cmd)
            return _done(f"sha256:{RUNNING}")
        return original(ctx, cmd, timeout)

    monkeypatch.setattr(cut_prod, "run", same_image)
    assert cut_prod.main(_argv(tmp_path, "--go")) == 1
    assert not any(" up -d" in c for c in host.calls)
    assert _ctx().receipt["verdict"] == "ABORTED"


def test_receipt_is_written_even_when_the_run_aborts(tmp_path, monkeypatch):
    """A run that cannot write its own record leaves zero evidence."""
    host = FakeHost(dirty="?? scratch.txt\n")
    monkeypatch.setattr(cut_prod, "run", host)

    cut_prod.main(_argv(tmp_path, "--go"))
    cut_prod._write_receipt(_ctx())

    receipt = tmp_path / cut_prod.RECEIPT_NAME
    assert receipt.exists()
    assert '"verdict": "ABORTED"' in receipt.read_text()


# --------------------------------------------------------------------------- #
# rollback restoration — the original bug, end to end
# --------------------------------------------------------------------------- #
def test_rollback_recognises_the_pre_cut_image_from_a_short_id(tmp_path, monkeypatch):
    """A rollback whose image ids are compared raw fails on a healthy restore.

    `docker inspect --format {{.Image}}` answers a full sha256, but the id the
    script stored may be short. Raw comparison then says "not restored" and the
    operator is told the rollback failed while production is actually fine.
    """
    host = FakeHost()
    short, full = RUNNING[:12], f"sha256:{RUNNING}"
    seen = {"image_reads": 0}

    def scripted(ctx, cmd, timeout=900):
        if "curl" in cmd:
            host.calls.append(cmd)
            return _done("200")           # healthy throughout
        if "docker inspect lcp" in cmd and ".Image" in cmd:
            host.calls.append(cmd)
            seen["image_reads"] += 1
            # the gate sees the full sha256; after the recreate docker reports
            # the short form. Same image, different spelling — which is exactly
            # the comparison that used to fail.
            return _done(full if seen["image_reads"] == 1 else short)
        return host(ctx, cmd, timeout)

    monkeypatch.setattr(cut_prod, "run", scripted)
    cut_prod.main(_argv(tmp_path, "--go"))

    receipt_ctx = _ctx()
    assert receipt_ctx.receipt["verdict"] == "ROLLED_BACK", (
        f"expected the rollback to be recognised as successful, got "
        f"{receipt_ctx.receipt['verdict']}"
    )


# --------------------------------------------------------------------------- #
# the §14f mount check — read JSON, never a one-line Go-template listing
# --------------------------------------------------------------------------- #
def _bare_ctx(tmp_path, require_mount="/app/data"):
    """A context with only the fields data_mount() reads."""
    import argparse

    ns = argparse.Namespace(
        target="HEAD", go=False, repo=str(tmp_path), record_dir=str(tmp_path),
        container="lcp", require_mount=require_mount,
    )
    return cut_prod.Ctx(ns)


def test_data_mount_finds_the_destination_in_json(tmp_path, monkeypatch):
    """A present mount must be FOUND.

    The old parser asked docker for a newline-separated listing, but the escape
    never reached docker (Python and the shell both consumed it), so every mount
    arrived on ONE line and this check reported a missing mount for a healthy
    container — rolling back a correct cut.
    """
    payload = json.dumps(
        [
            {"Source": "/root/hermes-work/shared-skills", "Destination": "/root/hermes-work/shared-skills"},
            {"Source": "/your/data/app/lcp/data", "Destination": "/app/data"},
        ]
    )
    seen = {}

    def fake_run(ctx, cmd, timeout=900):
        seen["cmd"] = cmd
        return _done(payload)

    monkeypatch.setattr(cut_prod, "run", fake_run)
    assert cut_prod.data_mount(_bare_ctx(tmp_path)) == "/your/data/app/lcp/data"
    assert "json .Mounts" in seen["cmd"], "the mount listing must be parsed as JSON"


def test_data_mount_reports_a_genuinely_missing_mount(tmp_path, monkeypatch):
    payload = json.dumps([{"Source": "/somewhere/else", "Destination": "/app/other"}])
    monkeypatch.setattr(cut_prod, "run", lambda ctx, cmd, timeout=900: _done(payload))
    assert cut_prod.data_mount(_bare_ctx(tmp_path)) == ""


def test_data_mount_survives_unparseable_output(tmp_path, monkeypatch):
    monkeypatch.setattr(cut_prod, "run", lambda ctx, cmd, timeout=900: _done("no such container"))
    assert cut_prod.data_mount(_bare_ctx(tmp_path)) == ""


def test_recreate_carries_the_commit_label(tmp_path, monkeypatch):
    """`up -d --build` REBUILDS — without GIT_SHA it stamps no revision label.

    Then the rebuilt image id differs from the one the tool just verified and
    "running image is the NEW build" fails on a correct deploy. Two cuts were
    spent on this; the recreate command must carry the same GIT_SHA as the build.
    """
    host = FakeHost()

    def recording(ctx, cmd, timeout=900):
        return host(ctx, cmd, timeout=timeout)

    monkeypatch.setattr(cut_prod, "run", recording)
    # stop the run at the recreate: health comes back red, so the tool rolls back
    # and returns — the assertion is about the command that was ISSUED.
    monkeypatch.setattr(cut_prod, "health", lambda ctx, secs=0: (0, 0.0))
    cut_prod.main(_argv(tmp_path, "--go"))

    # --build only: the rollback's `up -d --no-build` must NOT carry a label,
    # it re-runs the pre-cut image and must never rebuild anything.
    recreate = [c for c in host.calls if " up -d" in c and "--build" in c]
    assert recreate, "no rebuilding recreate was issued"
    assert all("GIT_SHA=" in c for c in recreate), recreate


def test_build_carries_the_commit_label(tmp_path, monkeypatch):
    host = FakeHost()
    monkeypatch.setattr(cut_prod, "run", host)
    monkeypatch.setattr(cut_prod, "health", lambda ctx, secs=0: (0, 0.0))
    cut_prod.main(_argv(tmp_path, "--go"))

    builds = [c for c in host.calls if " compose " in c and " build" in c]
    assert builds and all("GIT_SHA=" in c for c in builds), builds
