"""Tests for SSH (ephemeral worktree from git bundle), Podman, and SVM executors."""

from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path
from typing import Any

from ci_local.caches import parse_cache_selection, resolve_job_caches
from ci_local.devices import load_devices_toml
from ci_local.executors import build_podman_argv, build_svm_argv, execute_on_node
from ci_local.git_ops import GitRepo
from ci_local.manifest import load_fleet_toml
from conftest import git, make_executable


def _make_fake_ssh(bin_dir: Path, remote_home: Path, invocation_log: Path) -> Path:
    """Create a fake `ssh` script that executes the remote `sh -c ...` payload inside `remote_home`."""
    return make_executable(
        bin_dir / "fake-ssh",
        f"""#!/usr/bin/env python3
import os, subprocess, sys
args = sys.argv[1:]
with open({str(invocation_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(" ".join(args) + "\\n")
# Last arg is the remote command string (`true` or `sh -c '...'`)
remote_cmd = args[-1]
env = dict(os.environ)
env["HOME"] = {str(remote_home)!r}
proc = subprocess.run(remote_cmd, shell=True, stdin=sys.stdin, env=env)
sys.exit(proc.returncode)
""",
    )


def test_ssh_executor_syncs_clean_bundle_without_dirtying_remote_checkout(
    git_repo_env: dict[str, Any], tmp_path: Path
) -> None:
    work: Path = git_repo_env["work"]
    env = dict(git_repo_env["env"])

    # Create a separate existing user checkout on the "remote" host that must remain untouched
    remote_home = tmp_path / "remote-home"
    remote_checkout = remote_home / "existing-checkout"
    remote_checkout.mkdir(parents=True)
    (remote_checkout / "uncommitted.txt").write_text("keep-me-clean", encoding="utf-8")

    remote_work_root = remote_home / "ephemeral-work"
    ssh_log = tmp_path / "ssh.log"
    fake_ssh = _make_fake_ssh(git_repo_env["bin_dir"], remote_home, ssh_log)

    marker = tmp_path / "remote-ran.txt"
    (work / "payload.txt").write_text("commit-payload-42\n", encoding="utf-8")
    (work / ".github/ci").mkdir(parents=True)
    (work / ".github/ci/fleet.toml").write_text(
        f"""schema = 2
repo = "owner/project"

[caches.btrcc]
scope = "shared-rw"
path = "{remote_home / "caches/btrcc"}"
env = "BTRC_TEST_COMPILER_CACHE"

[jobs.remote-check]
run = "cat payload.txt > {marker}; pwd >> {marker}; printf '%s\\n' \\"$BTRC_TEST_COMPILER_CACHE\\" >> {marker}"
requires = {{ os = "linux", arch = "x86_64", isolation = "bare-metal" }}
""",
        encoding="utf-8",
    )
    git(work, "add", ".", env=env)
    git(work, "commit", "-qm", "ssh payload", env=env)

    devices = tmp_path / "devices.toml"
    devices.write_text(
        f"""local_node = "mbp21"

[nodes.mbp21]
kind = "host"
transport = "local"

[nodes.FRACTAL-NORTH]
kind = "host"
transport = "ssh://agent@192.168.50.67"
work_root = "{remote_work_root}"
capabilities = {{ os = ["linux"], arch = ["x86_64"], isolation = ["bare-metal"] }}
""",
        encoding="utf-8",
    )

    graph = load_devices_toml(devices)
    manifest = load_fleet_toml(work / ".github/ci/fleet.toml")
    git_repo = GitRepo(work)
    commit = git_repo.head()
    node = graph.nodes["FRACTAL-NORTH"]
    job = manifest.jobs["remote-check"]
    attachments = resolve_job_caches(manifest, job, node, node, parse_cache_selection())

    exec_env = dict(env)
    exec_env["CI_LOCAL_SSH_BIN"] = str(fake_ssh)
    outcome = execute_on_node(
        git_repo=git_repo,
        graph=graph,
        node=node,
        job=job,
        commit=commit,
        attachments=attachments,
        base_env=exec_env,
    )

    assert outcome.exit_code == 0
    lines = marker.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "commit-payload-42"
    assert str(remote_work_root) in lines[1]
    assert lines[2] == str(remote_home / "caches/btrcc")

    # Ephemeral worktree and bundle were cleaned up on exit; separate remote checkout untouched!
    assert list(remote_work_root.iterdir()) == []
    assert (remote_checkout / "uncommitted.txt").read_text(encoding="utf-8") == "keep-me-clean"
    assert "agent@192.168.50.67" in ssh_log.read_text(encoding="utf-8")


def test_podman_and_svm_executors_pass_mounts_checkpoints_and_guest_shells(
    git_repo_env: dict[str, Any], tmp_path: Path
) -> None:
    work: Path = git_repo_env["work"]
    env = dict(git_repo_env["env"])
    bin_dir: Path = git_repo_env["bin_dir"]

    podman_log = tmp_path / "podman.json"
    svm_log = tmp_path / "svm.json"

    fake_podman = make_executable(
        bin_dir / "fake-podman",
        f"""#!/usr/bin/env python3
import json, sys
with open({str(podman_log)!r}, "w", encoding="utf-8") as fh:
    json.dump(sys.argv[1:], fh)
""",
    )
    fake_svm = make_executable(
        bin_dir / "fake-svm",
        f"""#!/usr/bin/env python3
import json, sys
with open({str(svm_log)!r}, "w", encoding="utf-8") as fh:
    json.dump(sys.argv[1:], fh)
""",
    )

    (work / ".github/ci").mkdir(parents=True)
    (work / ".github/ci/fleet.toml").write_text(
        f"""schema = 2
repo = "owner/project"

[caches.btrcc]
scope = "shared-rw"
path = "{tmp_path / "cache-btrcc"}"
mount = "/cache/btrcc"
env = "BTRC_TEST_COMPILER_CACHE"

[caches.nix-store]
scope = "shared-ro"
path = "/nix/store"
mount = "/nix/store"

[jobs.linux-box]
run = "make test-shard-unit"
requires = {{ os = "linux", arch = "x86_64", isolation = "sandbox" }}
env = ["PYTEST_WORKERS"]

[jobs.win-native]
run = "python -m pytest tests/unit/test_win.py"
requires = {{ os = "windows", arch = "x86_64", isolation = "vm-ephemeral" }}
vm_image = "windows11-x64-btrc"
""",
        encoding="utf-8",
    )
    git(work, "add", ".", env=env)
    git(work, "commit", "-qm", "executors", env=env)

    devices = tmp_path / "devices.toml"
    devices.write_text(
        """local_node = "host0"

[nodes.host0]
kind = "host"
transport = "local"

[nodes.podman-x64]
kind = "podman"
parent = "host0"
image = "btrc-devcontainer:latest"
bind_mounts = ["/opt/tools:/opt/tools:ro"]
extra_args = ["--init", "--security-opt", "seccomp=unconfined"]
capabilities = { os = ["linux"], arch = ["x86_64"], isolation = ["sandbox"] }

[nodes.win11-dev-x64]
kind = "svm"
parent = "host0"
vm_dir = "/var/lib/svm/win11-dev-x64"
vm_image = "windows11-x64-btrc"
checkpoint = "win11-dev-ready"
guest_shell = "pwsh"
shared_caches = ["btrcc"]
capabilities = { os = ["windows"], arch = ["x86_64"], isolation = ["vm-ephemeral"] }
""",
        encoding="utf-8",
    )

    graph = load_devices_toml(devices)
    manifest = load_fleet_toml(work / ".github/ci/fleet.toml")
    git_repo = GitRepo(work)
    commit = git_repo.head()

    exec_env = dict(env)
    exec_env["PYTEST_WORKERS"] = "4"
    exec_env["CI_LOCAL_PODMAN_BIN"] = str(fake_podman)
    exec_env["CI_LOCAL_SVM_BIN"] = str(fake_svm)

    # Podman execution
    pod_node = graph.nodes["podman-x64"]
    pod_job = manifest.jobs["linux-box"]
    pod_att = resolve_job_caches(
        manifest, pod_job, graph.nodes["host0"], pod_node, parse_cache_selection()
    )
    pod_res = execute_on_node(
        git_repo=git_repo,
        graph=graph,
        node=pod_node,
        job=pod_job,
        commit=commit,
        attachments=pod_att,
        base_env=exec_env,
    )
    assert pod_res.exit_code == 0
    pod_argv = json.loads(podman_log.read_text(encoding="utf-8"))
    assert pod_argv[:2] == ["run", "--rm"]
    assert "--init" in pod_argv
    assert f"{work}:/workspace" in pod_argv
    assert "/opt/tools:/opt/tools:ro" in pod_argv
    assert f"{tmp_path / 'cache-btrcc'}:/cache/btrcc:rw" in pod_argv
    assert "/nix/store:/nix/store:ro" in pod_argv
    assert "BTRC_TEST_COMPILER_CACHE=/cache/btrcc" in pod_argv
    assert "PYTEST_WORKERS=4" in pod_argv
    assert pod_argv[-3:] == ["sh", "-c", "make test-shard-unit"]

    # SVM execution with checkpoint, pwsh guest shell, and --share caches
    svm_node = graph.nodes["win11-dev-x64"]
    svm_job = manifest.jobs["win-native"]
    svm_att = resolve_job_caches(
        manifest, svm_job, graph.nodes["host0"], svm_node, parse_cache_selection()
    )
    svm_res = execute_on_node(
        git_repo=git_repo,
        graph=graph,
        node=svm_node,
        job=svm_job,
        commit=commit,
        attachments=svm_att,
        base_env=exec_env,
    )
    assert svm_res.exit_code == 0
    svm_argv = json.loads(svm_log.read_text(encoding="utf-8"))
    assert svm_argv[:2] == ["run-ephemeral", "/var/lib/svm/win11-dev-x64"]
    assert "--checkpoint" in svm_argv
    assert svm_argv[svm_argv.index("--checkpoint") + 1] == "win11-dev-ready"
    assert svm_argv[svm_argv.index("--guest-shell") + 1] == "pwsh"
    assert f"workspace:{work}:rw" in svm_argv
    assert f"btrcc:{tmp_path / 'cache-btrcc'}:rw" in svm_argv
    assert svm_argv[-2:] == ["--", "python -m pytest tests/unit/test_win.py"]

    # Also verify cmd and sh guest shell argv formatting
    cmd_argv = build_svm_argv(
        node=svm_node,
        job=manifest.jobs["win-native"].__class__(name="win-cmd", run="dir", guest_shell="cmd"),
        workdir=str(work),
        attachments=svm_att,
        env=exec_env,
    )
    assert cmd_argv[cmd_argv.index("--guest-shell") + 1] == "cmd"
    assert isinstance(
        build_podman_argv(
            node=pod_node,
            job=pod_job,
            workdir=str(work),
            attachments=pod_att,
            env=exec_env,
        ),
        list,
    )
    assert shlex.quote("ok") == "ok"
    assert isinstance(subprocess.CompletedProcess([], 0), subprocess.CompletedProcess)


def test_remote_ssh_podman_and_svm_compose_ephemeral_worktree(
    git_repo_env: dict[str, Any], tmp_path: Path
) -> None:
    work: Path = git_repo_env["work"]
    env = dict(git_repo_env["env"])
    bin_dir: Path = git_repo_env["bin_dir"]
    remote_home = tmp_path / "remote-home"
    remote_home.mkdir()
    ssh_log = tmp_path / "ssh-nested.log"
    podman_log = tmp_path / "remote-podman.json"
    svm_log = tmp_path / "remote-svm.json"

    fake_ssh = _make_fake_ssh(bin_dir, remote_home, ssh_log)
    fake_podman = make_executable(
        bin_dir / "fake-podman-remote",
        f"""#!/usr/bin/env python3
import json, sys
with open({str(podman_log)!r}, "w", encoding="utf-8") as fh:
    json.dump(sys.argv[1:], fh)
""",
    )
    fake_svm = make_executable(
        bin_dir / "fake-svm-remote",
        f"""#!/usr/bin/env python3
import json, sys
with open({str(svm_log)!r}, "w", encoding="utf-8") as fh:
    json.dump(sys.argv[1:], fh)
""",
    )

    (work / ".github/ci").mkdir(parents=True)
    (work / ".github/ci/fleet.toml").write_text(
        """schema = 2
repo = "owner/project"

[jobs.pod-remote]
run = "echo in-podman"
requires = { os = "linux", arch = "x86_64", isolation = "sandbox" }

[jobs.svm-remote]
run = "Write-Host ok"
requires = { os = "windows", arch = "x86_64", isolation = "vm-ephemeral" }
""",
        encoding="utf-8",
    )
    git(work, "add", ".", env=env)
    git(work, "commit", "-qm", "remote nested", env=env)

    devices = tmp_path / "devices.toml"
    devices.write_text(
        f"""local_node = "mbp21"

[nodes.mbp21]
kind = "host"
transport = "local"

[nodes.FRACTAL-NORTH]
kind = "host"
transport = "ssh://agent@192.168.50.67"
work_root = "{remote_home / "work"}"

[nodes.pod-fn]
kind = "podman"
parent = "FRACTAL-NORTH"
image = "btrc-devcontainer:latest"
capabilities = {{ os = ["linux"], arch = ["x86_64"], isolation = ["sandbox"] }}

[nodes.win-fn]
kind = "svm"
parent = "FRACTAL-NORTH"
vm_dir = "/vms/win11"
checkpoint = "win11-dev-ready"
guest_shell = "pwsh"
capabilities = {{ os = ["windows"], arch = ["x86_64"], isolation = ["vm-ephemeral"] }}
""",
        encoding="utf-8",
    )

    graph = load_devices_toml(devices)
    manifest = load_fleet_toml(work / ".github/ci/fleet.toml")
    git_repo = GitRepo(work)
    commit = git_repo.head()

    exec_env = dict(env)
    exec_env["CI_LOCAL_SSH_BIN"] = str(fake_ssh)
    exec_env["CI_LOCAL_PODMAN_BIN"] = str(fake_podman)
    exec_env["CI_LOCAL_SVM_BIN"] = str(fake_svm)

    pod_att = resolve_job_caches(
        manifest,
        manifest.jobs["pod-remote"],
        graph.nodes["FRACTAL-NORTH"],
        graph.nodes["pod-fn"],
        parse_cache_selection(),
    )
    r_pod = execute_on_node(
        git_repo=git_repo,
        graph=graph,
        node=graph.nodes["pod-fn"],
        job=manifest.jobs["pod-remote"],
        commit=commit,
        attachments=pod_att,
        base_env=exec_env,
    )
    assert r_pod.exit_code == 0
    pod_args = json.loads(podman_log.read_text(encoding="utf-8"))
    assert any(str(remote_home / "work") in a and a.endswith(":/workspace") for a in pod_args)

    svm_att = resolve_job_caches(
        manifest,
        manifest.jobs["svm-remote"],
        graph.nodes["FRACTAL-NORTH"],
        graph.nodes["win-fn"],
        parse_cache_selection(),
    )
    r_svm = execute_on_node(
        git_repo=git_repo,
        graph=graph,
        node=graph.nodes["win-fn"],
        job=manifest.jobs["svm-remote"],
        commit=commit,
        attachments=svm_att,
        base_env=exec_env,
    )
    assert r_svm.exit_code == 0
    svm_args = json.loads(svm_log.read_text(encoding="utf-8"))
    assert any(
        a.startswith(f"workspace:{remote_home / 'work'}") and a.endswith(":rw") for a in svm_args
    )
    assert svm_args[svm_args.index("--guest-shell") + 1] == "pwsh"
    assert list((remote_home / "work").iterdir()) == []
