"""Tests for all three deduplication layers: digest, shared receipts/notes/GitHub, and in-flight lease."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ci_local.dedupe import InFlightLease
from ci_local.git_ops import current_os_arch, current_platform
from conftest import CLI_ENTRYPOINT, git


def _init_fleet_repo(
    git_repo_env: dict[str, Any],
    *,
    extra_toml: str = "",
) -> tuple[Path, dict[str, str], str, str]:
    work: Path = git_repo_env["work"]
    env = dict(git_repo_env["env"])
    os_name, arch = current_os_arch()
    (work / "src").mkdir(exist_ok=True)
    (work / "docs").mkdir(exist_ok=True)
    (work / "src/app.py").write_text("print('v1')\n", encoding="utf-8")
    (work / "docs/notes.md").write_text("hello\n", encoding="utf-8")
    (work / ".github/ci").mkdir(parents=True, exist_ok=True)
    (work / ".github/ci/fleet.toml").write_text(
        f"""schema = 2
repo = "owner/project"

[jobs.full]
run = "true"
requires = {{ os = "{os_name}", arch = "{arch}", isolation = "bare-metal" }}
env = ["BUILD_FLAVOR"]

[jobs.scoped]
run = "true"
requires = {{ os = "{os_name}", arch = "{arch}", isolation = "bare-metal" }}
inputs = ["src/**"]
{extra_toml}
""",
        encoding="utf-8",
    )
    git(work, "add", ".", env=env)
    git(work, "commit", "-qm", "initial", env=env)
    return work, env, os_name, arch


def test_dedupe_across_amend_rebase_cherrypick_and_scoped_inputs(
    git_repo_env: dict[str, Any], run_cli
) -> None:
    work, env, _, _ = _init_fleet_repo(git_repo_env)

    # First run executes both jobs
    r1 = run_cli(work, ["run"], extra_env=env, check=True)
    assert "full passed" in r1.stdout
    assert "scoped passed" in r1.stdout

    # Amend commit message only (identical tree): both jobs skip via dedupe
    git(work, "commit", "-q", "--amend", "-m", "amended message", env=env)
    p1 = run_cli(work, ["plan", "--json"], extra_env=env, check=True)
    plan_doc = json.loads(p1.stdout)
    actions = {row["job"]: row["action"] for row in plan_doc["plan"]}
    assert actions == {"full": "skip-cached", "scoped": "skip-cached"}

    # Changing an allowlisted env var invalidates `full` only
    env_changed = dict(env, BUILD_FLAVOR="asan")
    p_env = run_cli(work, ["plan", "--json"], extra_env=env_changed, check=True)
    actions_env = {row["job"]: row["action"] for row in json.loads(p_env.stdout)["plan"]}
    assert actions_env["full"] == "dispatch"
    assert actions_env["scoped"] == "skip-cached"

    # Changing unrelated docs/notes.md invalidates full-tree job, keeps scoped `src/**` job cached!
    (work / "docs/notes.md").write_text("updated docs\n", encoding="utf-8")
    git(work, "add", "docs/notes.md", env=env)
    git(work, "commit", "-qm", "docs only", env=env)
    p_docs = run_cli(work, ["plan", "--json"], extra_env=env, check=True)
    actions_docs = {row["job"]: row["action"] for row in json.loads(p_docs.stdout)["plan"]}
    assert actions_docs["full"] == "dispatch"
    assert actions_docs["scoped"] == "skip-cached"

    # Changing src/app.py invalidates scoped job too
    (work / "src/app.py").write_text("print('v2')\n", encoding="utf-8")
    git(work, "add", "src/app.py", env=env)
    git(work, "commit", "-qm", "code change", env=env)
    p_code = run_cli(work, ["plan", "--json"], extra_env=env, check=True)
    actions_code = {row["job"]: row["action"] for row in json.loads(p_code.stdout)["plan"]}
    assert actions_code == {"full": "dispatch", "scoped": "dispatch"}


def test_shared_index_and_git_notes_dedupe_across_clones(
    git_repo_env: dict[str, Any], run_cli, tmp_path: Path
) -> None:
    work, env, _, _ = _init_fleet_repo(git_repo_env)
    origin = git_repo_env["origin"]

    # Run with --sync-notes on clone 1
    run_cli(work, ["run", "--sync-notes", "full"], extra_env=env, check=True)
    git(work, "push", "-q", "origin", "main", env=env)
    git(work, "push", "-q", "origin", "refs/notes/ci-local:refs/notes/ci-local", env=env)

    # Clone 2 uses an EMPTY shared cache dir, fetches git notes, and still gets a git-notes dedupe hit!
    clone2 = tmp_path / "clone2"
    git(tmp_path, "clone", "-q", str(origin), str(clone2), env=env)
    git(clone2, "fetch", "-q", "origin", "refs/notes/ci-local:refs/notes/ci-local", env=env)

    env_clone2 = dict(env)
    env_clone2["CI_LOCAL_CACHE_DIR"] = str(tmp_path / "fresh-cache-2")
    p2 = run_cli(clone2, ["plan", "--json", "full"], extra_env=env_clone2, check=True)
    row = json.loads(p2.stdout)["plan"][0]
    assert row["action"] == "skip-cached"
    assert row["dedupe_source"] == "git-notes"

    # Status on clone 2 displays the cross-device git-notes receipt immediately
    st = run_cli(clone2, ["status"], extra_env=env_clone2, check=True)
    assert f"local/{current_platform()}/full" in st.stdout


def test_github_commit_status_dedupe_checks_owner(git_repo_env: dict[str, Any], run_cli) -> None:
    work, env, _, _ = _init_fleet_repo(git_repo_env)
    gh_responses: Path = git_repo_env["gh_responses"]
    plat = current_platform()

    # Untrusted creator status must be ignored
    gh_responses.write_text(
        json.dumps(
            [
                {
                    "context": f"local/{plat}/full",
                    "state": "success",
                    "created_at": "2026-12-06T00:00:00Z",
                    "creator": {"login": "untrusted-fork"},
                }
            ]
        ),
        encoding="utf-8",
    )
    p_untrusted = run_cli(
        work, ["plan", "--check-github", "--json", "full"], extra_env=env, check=True
    )
    assert json.loads(p_untrusted.stdout)["plan"][0]["action"] == "dispatch"

    # Owner-authored success status triggers dedupe hit!
    gh_responses.write_text(
        json.dumps(
            [
                {
                    "context": f"local/{plat}/full",
                    "state": "success",
                    "created_at": "2026-12-06T00:01:00Z",
                    "creator": {"login": "owner"},
                }
            ]
        ),
        encoding="utf-8",
    )
    p_owner = run_cli(work, ["plan", "--check-github", "--json", "full"], extra_env=env, check=True)
    row = json.loads(p_owner.stdout)["plan"][0]
    assert row["action"] == "skip-cached"
    assert row["dedupe_source"] == "github-status"


def test_inflight_lease_dedupe_concurrent_subprocesses(
    git_repo_env: dict[str, Any], tmp_path: Path
) -> None:
    """Two concurrent `ci-local run` processes run the job ONCE and the second streams live logs."""
    work: Path = git_repo_env["work"]
    env = dict(git_repo_env["env"])
    os_name, arch = current_os_arch()
    counter = tmp_path / "run_count.log"
    started_flag = tmp_path / "started.flag"

    script = (
        f"echo run >> {counter}; "
        f"touch {started_flag}; "
        "for i in 1 2 3 4; do echo stream-line-$i; sleep 0.2; done"
    )
    (work / ".github/ci").mkdir(parents=True)
    (work / ".github/ci/fleet.toml").write_text(
        f"""schema = 2
repo = "owner/project"

[jobs.longjob]
run = "{script}"
requires = {{ os = "{os_name}", arch = "{arch}", isolation = "bare-metal" }}
""",
        encoding="utf-8",
    )
    git(work, "add", ".github", env=env)
    git(work, "commit", "-qm", "lease test", env=env)

    cmd = [sys.executable, "-P", str(CLI_ENTRYPOINT), "run", "longjob"]
    p1 = subprocess.Popen(
        cmd, cwd=str(work), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )

    # Wait until process 1 has acquired the lease and started executing the job
    deadline = time.monotonic() + 5.0
    while not started_flag.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert started_flag.exists(), "primary process did not start job in time"

    p2 = subprocess.Popen(
        cmd, cwd=str(work), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )

    out1, err1 = p1.communicate(timeout=15)
    out2, err2 = p2.communicate(timeout=15)

    assert p1.returncode == 0, f"p1 failed:\n{out1}\n{err1}"
    assert p2.returncode == 0, f"p2 failed:\n{out2}\n{err2}"

    # Job executed EXACTLY ONCE!
    executions = counter.read_text(encoding="utf-8").splitlines()
    assert len(executions) == 1, f"expected 1 execution, got {len(executions)}"

    # Second process attached to live log stream and saw the streamed output
    assert "attaching to in-flight run" in out2
    assert "stream-line-4" in out2


def test_inflight_lease_recovers_after_owner_crash(tmp_path: Path) -> None:
    leases_dir = tmp_path / "leases"
    lease = InFlightLease(
        input_hash="deadbeef" * 8,
        profile="os=linux",
        job_name="crashy",
        leases_dir=leases_dir,
    )
    # Simulate a crashed owner that left meta.json in status=running after OS released flock
    leases_dir.mkdir(parents=True)
    lease.meta_path.write_text(
        json.dumps({"status": "running", "pid": 999999, "log_path": str(lease.log_path)}),
        encoding="utf-8",
    )
    res = lease.acquire_or_follow()
    assert not res.attached
    assert res.owner_pid == os.getpid()
    lease.finish(0)


def test_digest_invalidates_on_checkpoint_and_container_image_digest(tmp_path: Path) -> None:
    from ci_local.caches import CacheAttachments
    from ci_local.dedupe import compute_input_digest
    from ci_local.devices import DeviceNode
    from ci_local.manifest import JobSpec, Manifest

    manifest = Manifest(schema=2, path=tmp_path / "fleet.toml", repo="owner/repo", jobs={})
    empty_att = CacheAttachments(
        cache_mode="default",
        caches=(),
        env={},
        unset_env=(),
        podman_mounts=(),
        svm_shares=(),
    )
    svm_job = JobSpec(name="win", run="pytest", requires={"os": "windows", "arch": "x86_64"})
    svm_v1 = DeviceNode(
        name="vm",
        kind="svm",
        parent="fn",
        vm_dir="/vms/w",
        checkpoint="ready",
        checkpoint_digest="sha256:aaa",
    )
    svm_v2 = DeviceNode(
        name="vm",
        kind="svm",
        parent="fn",
        vm_dir="/vms/w",
        checkpoint="ready",
        checkpoint_digest="sha256:bbb",
    )
    d1, _ = compute_input_digest(
        manifest=manifest, job=svm_job, node=svm_v1, tree_hash="t1", attachments=empty_att
    )
    d2, _ = compute_input_digest(
        manifest=manifest, job=svm_job, node=svm_v2, tree_hash="t1", attachments=empty_att
    )
    assert d1 != d2

    pod_job = JobSpec(name="lin", run="pytest", requires={"os": "linux", "arch": "x86_64"})
    pod_v1 = DeviceNode(
        name="pod", kind="podman", parent="fn", image="dev:latest", image_digest="sha256:111"
    )
    pod_v2 = DeviceNode(
        name="pod", kind="podman", parent="fn", image="dev:latest", image_digest="sha256:222"
    )
    p1, _ = compute_input_digest(
        manifest=manifest, job=pod_job, node=pod_v1, tree_hash="t1", attachments=empty_att
    )
    p2, _ = compute_input_digest(
        manifest=manifest, job=pod_job, node=pod_v2, tree_hash="t1", attachments=empty_att
    )
    assert p1 != p2


def test_shared_receipt_index_hits_across_separate_clones_without_notes(
    git_repo_env: dict[str, Any], run_cli, tmp_path: Path
) -> None:
    work, env, _, _ = _init_fleet_repo(git_repo_env)
    origin = git_repo_env["origin"]

    run_cli(work, ["run", "full"], extra_env=env, check=True)
    git(work, "push", "-q", "origin", "main", env=env)

    # Separate clone sharing the same CI_LOCAL_CACHE_DIR hits `shared-index` even without git notes!
    clone2 = tmp_path / "clone-shared"
    git(tmp_path, "clone", "-q", str(origin), str(clone2), env=env)
    p2 = run_cli(clone2, ["plan", "--json", "full"], extra_env=env, check=True)
    row = json.loads(p2.stdout)["plan"][0]
    assert row["action"] == "skip-cached"
    assert row["dedupe_source"] == "shared-index"
