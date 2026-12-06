"""End-to-end CLI tests for plan, parallel hardware locks, wake-before-run, and multi-platform push."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ci_local.git_ops import current_os_arch
from conftest import git, make_executable


def test_plan_parallel_locks_and_multiplatform_push(
    git_repo_env: dict[str, Any], run_cli, tmp_path: Path
) -> None:
    work: Path = git_repo_env["work"]
    posted: Path = git_repo_env["posted"]
    bin_dir: Path = git_repo_env["bin_dir"]
    env = dict(git_repo_env["env"])
    os_name, arch = current_os_arch()

    # Fake SSH that executes remote command inside an isolated remote HOME and checks a wake flag
    remote_home = tmp_path / "remote-fn"
    remote_home.mkdir()
    wake_flag = tmp_path / "fn-awake.flag"
    lock_trace = tmp_path / "gpu-lock-trace.log"

    fake_ssh = make_executable(
        bin_dir / "fake-ssh",
        f"""#!/usr/bin/env python3
import os, subprocess, sys
args = sys.argv[1:]
remote_cmd = args[-1]
if remote_cmd == "true":
    sys.exit(0 if os.path.exists({str(wake_flag)!r}) else 255)
env = dict(os.environ)
env["HOME"] = {str(remote_home)!r}
proc = subprocess.run(remote_cmd, shell=True, stdin=sys.stdin, env=env)
sys.exit(proc.returncode)
""",
    )
    fake_svm = make_executable(
        bin_dir / "fake-svm",
        """#!/usr/bin/env python3
import subprocess, sys
# Run the guest command after `--` locally for test verification
idx = sys.argv.index("--")
cmd = sys.argv[idx + 1]
sys.exit(subprocess.run(cmd, shell=True).returncode)
""",
    )

    # Power hook wakes FRACTAL-NORTH by creating `wake_flag`
    power_hook = f"touch {wake_flag}"

    # Two GPU jobs sharing `gpu:nvidia` on FRACTAL-NORTH must NEVER overlap!
    gpu_script = (
        f"echo start-$JOB_TAG >> {lock_trace}; sleep 0.25; echo end-$JOB_TAG >> {lock_trace}"
    )

    (work / ".github/ci").mkdir(parents=True)
    (work / ".github/ci/fleet.toml").write_text(
        f"""schema = 2
repo = "owner/project"

[caches.btrcc]
scope = "shared-rw"
path = "{tmp_path / "btrcc-cache"}"
mount = "/cache/btrcc"
env = "BTRC_TEST_COMPILER_CACHE"

[jobs.local-unit]
run = "true"
requires = {{ os = "{os_name}", arch = "{arch}", isolation = "bare-metal" }}
resources = {{ cpus = 2, ram_gib = 2 }}

[jobs.gpu-linux]
run = "JOB_TAG=linux; {gpu_script}"
requires = {{ os = "linux", arch = "x86_64", gpu = "nvidia-cuda", isolation = "bare-metal" }}
locks = ["gpu:nvidia"]
resources = {{ cpus = 4, ram_gib = 8 }}

[jobs.win-gpu]
run = "JOB_TAG=win; {gpu_script}"
requires = {{ os = "windows", arch = "x86_64", gpu = "d3d12", isolation = "vm-vfio" }}
locks = ["gpu:nvidia"]
resources = {{ cpus = 4, ram_gib = 8 }}
""",
        encoding="utf-8",
    )
    git(work, "add", ".github", env=env)
    git(work, "commit", "-qm", "multiplatform graph", env=env)
    sha = git(work, "rev-parse", "HEAD", env=env)

    devices = tmp_path / "devices.toml"
    devices.write_text(
        f"""local_node = "mbp21"

[nodes.mbp21]
kind = "host"
transport = "local"
cpus = 10
ram_gib = 64
capabilities = {{ os = ["{os_name}"], arch = ["{arch}"], isolation = ["bare-metal"] }}

[nodes.FRACTAL-NORTH]
kind = "host"
transport = "ssh://agent@127.0.0.1"
online = false
cpus = 16
ram_gib = 62
locks = ["gpu:nvidia"]
work_root = "{remote_home / "work"}"
capabilities = {{ os = ["linux"], arch = ["x86_64"], gpu = ["nvidia-cuda"], isolation = ["bare-metal"] }}
wake = {{ power_hook = "{power_hook}" }}

[nodes.win11-vfio]
kind = "svm"
parent = "FRACTAL-NORTH"
cpus = 8
ram_gib = 24
vm_dir = "/vms/win11"
checkpoint = "win11-dev-d3d12"
guest_shell = "pwsh"
shared_caches = ["btrcc"]
capabilities = {{ os = ["windows"], arch = ["x86_64"], gpu = ["d3d12"], isolation = ["vm-vfio"] }}
""",
        encoding="utf-8",
    )

    run_env = dict(env)
    run_env["CI_LOCAL_DEVICES"] = str(devices)
    run_env["CI_LOCAL_SSH_BIN"] = str(fake_ssh)
    run_env["CI_LOCAL_SVM_BIN"] = str(fake_svm)

    # 1. Inspect `ci-local plan --json`
    plan_res = run_cli(work, ["plan", "--json"], extra_env=run_env, check=True)
    plan_doc = json.loads(plan_res.stdout)
    assert plan_doc["wake_order"] == ["FRACTAL-NORTH"]
    by_job = {row["job"]: row for row in plan_doc["plan"]}
    assert by_job["win-gpu"]["path"] == ["mbp21", "FRACTAL-NORTH", "win11-vfio"]
    assert by_job["win-gpu"]["wake_hops"] == ["FRACTAL-NORTH"]
    assert by_job["win-gpu"]["checkpoint"] == "win11-dev-d3d12"
    assert by_job["win-gpu"]["guest_shell"] == "pwsh"
    assert any(s.startswith("btrcc:") for s in by_job["win-gpu"]["svm_shares"])

    # 2. Run in parallel with `--wake`: wakes FRACTAL-NORTH via power_hook, runs all 3 platforms,
    #    and serializes `gpu-linux` & `win-gpu` via host-scoped `gpu:nvidia` lock!
    #    Note: for fake-ssh's probe to succeed without TCP port 22 on 127.0.0.1, wake_node checks
    #    probe_tcp(127.0.0.1, 22). Instead of relying on host port 22, bind a real loopback TCP listener!
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as fake_sshd_port:
        fake_sshd_port.bind(("127.0.0.1", 0))
        fake_sshd_port.listen(8)
        ssh_port = fake_sshd_port.getsockname()[1]

        devices.write_text(
            devices.read_text(encoding="utf-8").replace(
                "ssh://agent@127.0.0.1", f"ssh://agent@127.0.0.1:{ssh_port}"
            ),
            encoding="utf-8",
        )

        run_res = run_cli(
            work,
            ["run", "--parallel", "--wake", "--cache", "btrcc"],
            extra_env=run_env,
            check=True,
        )
    assert "wake FRACTAL-NORTH:" in run_res.stdout
    assert wake_flag.exists()

    # Verify gpu:nvidia lock prevented overlap: trace must be [start-A, end-A, start-B, end-B]
    trace = lock_trace.read_text(encoding="utf-8").splitlines()
    assert len(trace) == 4, f"unexpected lock trace: {trace}"
    first_tag = trace[0].split("-", 1)[1]
    assert trace[1] == f"end-{first_tag}", f"gpu:nvidia jobs overlapped: {trace}"

    # 3. `ci-local status` shows all 3 platforms
    status_res = run_cli(work, ["status"], extra_env=run_env, check=True)
    assert f"local/{os_name}-{arch}/local-unit" in status_res.stdout
    assert "local/linux-x86_64/gpu-linux" in status_res.stdout
    assert "local/windows-x86_64/win-gpu" in status_res.stdout

    # 4. `ci-local push` publishes ALL THREE platform statuses!
    run_cli(work, ["push", "-q", "origin", "main"], extra_env=run_env, check=True)
    posted_text = posted.read_text(encoding="utf-8")
    assert (
        f"statuses/{sha} -f state=success -f context=local/{os_name}-{arch}/local-unit"
        in posted_text
    )
    assert f"statuses/{sha} -f state=success -f context=local/linux-x86_64/gpu-linux" in posted_text
    assert f"statuses/{sha} -f state=success -f context=local/windows-x86_64/win-gpu" in posted_text
