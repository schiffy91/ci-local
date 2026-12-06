"""Job executors for local, SSH (ephemeral worktree from git bundle), Podman, and SVM."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from ci_local.caches import CacheAttachments, apply_cache_env
from ci_local.devices import DeviceGraph, DeviceNode
from ci_local.git_ops import GitRepo
from ci_local.manifest import JobSpec
from ci_local.wake import ssh_command_prefix


@dataclass(frozen=True)
class ExecutionOutcome:
    exit_code: int
    seconds: int
    host_name: str
    node_name: str


def _stream_subprocess(
    command: list[str] | str,
    *,
    shell: bool = False,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    stdin_path: Path | None = None,
    log_path: Path | None = None,
    timeout: float | None = None,
) -> int:
    """Run a subprocess, streaming combined output live and teeing to `log_path`."""
    stdin_handle = stdin_path.open("rb") if stdin_path is not None else None
    try:
        if log_path is None:
            proc = subprocess.run(
                command,
                shell=shell,
                cwd=str(cwd) if cwd is not None else None,
                env=env,
                stdin=stdin_handle,
                timeout=timeout,
            )
            return proc.returncode

        with log_path.open("a", encoding="utf-8") as log_handle:
            proc_p = subprocess.Popen(
                command,
                shell=shell,
                cwd=str(cwd) if cwd is not None else None,
                env=env,
                stdin=stdin_handle,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            assert proc_p.stdout is not None
            try:
                for line in proc_p.stdout:
                    sys.stdout.write(line)
                    sys.stdout.flush()
                    log_handle.write(line)
                    log_handle.flush()
                return proc_p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc_p.kill()
                proc_p.wait()
                msg = "ci-local: job timed out\n"
                sys.stderr.write(msg)
                log_handle.write(msg)
                log_handle.flush()
                return 124
    finally:
        if stdin_handle is not None:
            stdin_handle.close()


def _job_timeout_s(job: JobSpec) -> float | None:
    minutes = job.resources.get("timeout_min")
    if minutes and minutes > 0:
        return float(minutes * 60)
    return None


def build_podman_argv(
    *,
    node: DeviceNode,
    job: JobSpec,
    workdir: str,
    attachments: CacheAttachments,
    env: dict[str, str],
    podman_bin: str | None = None,
) -> list[str]:
    """Build `podman run --rm ...` argv with workspace, node bind mounts, and selected caches."""
    binary = (
        podman_bin
        or env.get("CI_LOCAL_PODMAN_BIN")
        or os.environ.get("CI_LOCAL_PODMAN_BIN", "podman")
    )
    argv = [binary, "run", "--rm"]
    argv.extend(node.extra_args)
    argv.extend(["-v", f"{workdir}:/workspace", "-w", "/workspace"])
    for mount in node.bind_mounts:
        argv.extend(["-v", mount])
    for cache_mount in attachments.podman_mounts:
        argv.extend(["-v", cache_mount])
    for key, val in sorted(attachments.env.items()):
        argv.extend(["-e", f"{key}={val}"])
    for key in sorted(job.env_allowlist):
        if key in env and key not in attachments.env:
            argv.extend(["-e", f"{key}={env[key]}"])
    argv.append(node.image)
    argv.extend([node.container_shell or "sh", "-c", job.run])
    return argv


def build_svm_argv(
    *,
    node: DeviceNode,
    job: JobSpec,
    workdir: str,
    attachments: CacheAttachments,
    env: dict[str, str],
    svm_bin: str | None = None,
) -> list[str]:
    """Build `svm run-ephemeral` argv with checkpoint, guest shell, and cache shares."""
    binary = svm_bin or env.get("CI_LOCAL_SVM_BIN") or os.environ.get("CI_LOCAL_SVM_BIN", "svm")
    checkpoint = job.checkpoint or node.checkpoint
    guest_shell = job.guest_shell or node.guest_shell or "sh"
    timeout_s = int(_job_timeout_s(job) or 1800)

    argv = [binary, "run-ephemeral", node.vm_dir]
    if checkpoint:
        argv.extend(["--checkpoint", checkpoint])
    argv.extend(["--guest-shell", guest_shell])
    argv.extend(["--timeout", str(timeout_s)])
    argv.extend(["--share", f"workspace:{workdir}:rw"])
    for share in attachments.svm_shares:
        argv.extend(["--share", share])
    for key, val in sorted(attachments.env.items()):
        argv.extend(["--env", f"{key}={val}"])
    for key in sorted(job.env_allowlist):
        if key in env and key not in attachments.env:
            argv.extend(["--env", f"{key}={env[key]}"])
    argv.extend(["--", job.run])
    return argv


def _build_remote_script(
    *,
    work_root: str,
    run_id: str,
    inner_command: str,
    attachments: CacheAttachments,
    allowlisted_env: dict[str, str],
) -> str:
    """Build a POSIX shell script that unpacks a streamed git bundle into an ephemeral worktree."""
    unset_lines = "\n".join(f"unset {shlex.quote(var)}" for var in attachments.unset_env)
    export_env = dict(allowlisted_env)
    export_env.update(attachments.env)
    export_lines = "\n".join(
        f"export {key}={shlex.quote(val)}" for key, val in sorted(export_env.items())
    )
    # Expand leading `~/` on the remote host safely.
    if work_root.startswith("~/"):
        work_root_expr = f'"$HOME/{work_root[2:]}"'
    else:
        work_root_expr = shlex.quote(work_root)

    return "\n".join(
        [
            "set -eu",
            f"WORK_ROOT={work_root_expr}",
            'mkdir -p "$WORK_ROOT"',
            f'RUN_DIR="$WORK_ROOT/run-{run_id}"',
            'BUNDLE="$RUN_DIR.bundle"',
            'cleanup() { rm -rf "$RUN_DIR" "$BUNDLE"; }',
            "trap cleanup EXIT INT TERM",
            'cat > "$BUNDLE"',
            'mkdir -p "$RUN_DIR"',
            'git init -q "$RUN_DIR"',
            'git -C "$RUN_DIR" fetch -q "$BUNDLE" HEAD',
            'git -C "$RUN_DIR" checkout -q FETCH_HEAD',
            'cd "$RUN_DIR"',
            unset_lines,
            export_lines,
            "rc=0",
            f"{inner_command} || rc=$?",
            'exit "$rc"',
        ]
    )


def execute_on_node(
    *,
    git_repo: GitRepo,
    graph: DeviceGraph,
    node: DeviceNode,
    job: JobSpec,
    commit: str,
    attachments: CacheAttachments,
    log_path: Path | None = None,
    base_env: dict[str, str] | None = None,
) -> ExecutionOutcome:
    """Execute `job` on `node` (local, remote SSH, Podman, or SVM)."""
    started = time.time()
    host_node = graph.host_for(node.name)
    env_source = dict(os.environ if base_env is None else base_env)
    timeout = _job_timeout_s(job)

    if host_node.is_local_host:
        exit_code = _execute_locally(
            repo_root=git_repo.root,
            node=node,
            job=job,
            attachments=attachments,
            env_source=env_source,
            log_path=log_path,
            timeout=timeout,
        )
        return ExecutionOutcome(
            exit_code=exit_code,
            seconds=int(time.time() - started),
            host_name=host_node.name,
            node_name=node.name,
        )

    # Remote execution over SSH: stream clean git bundle into ephemeral worktree on `host_node`.
    ssh_hops = graph.ssh_hops(node.name)
    jump_hosts = ssh_hops[:-1] if len(ssh_hops) > 1 else []
    allowlisted = {key: env_source[key] for key in sorted(job.env_allowlist) if key in env_source}

    if node.kind == "podman":
        argv = build_podman_argv(
            node=node,
            job=job,
            workdir="__CI_LOCAL_WORKDIR__",
            attachments=attachments,
            env=env_source,
        )
        inner_cmd = " ".join(
            '"$RUN_DIR:/workspace"'
            if part == "__CI_LOCAL_WORKDIR__:/workspace"
            else shlex.quote(part)
            for part in argv
        )
    elif node.kind == "svm":
        argv = build_svm_argv(
            node=node,
            job=job,
            workdir="__CI_LOCAL_WORKDIR__",
            attachments=attachments,
            env=env_source,
        )
        inner_cmd = " ".join(
            '"workspace:$RUN_DIR:rw"'
            if part == "workspace:__CI_LOCAL_WORKDIR__:rw"
            else shlex.quote(part)
            for part in argv
        )
    else:
        inner_cmd = job.run

    run_id = f"{commit[:12]}-{uuid.uuid4().hex[:8]}"
    remote_script = _build_remote_script(
        work_root=host_node.work_root,
        run_id=run_id,
        inner_command=inner_cmd,
        attachments=attachments,
        allowlisted_env=allowlisted,
    )

    with tempfile.TemporaryDirectory(prefix="ci-local-bundle-") as tmpdir:
        bundle_path = Path(tmpdir) / f"{commit[:12]}.bundle"
        git_repo.create_bundle(commit, bundle_path)
        ssh_argv = ssh_command_prefix(
            host_node,
            jump_hosts=jump_hosts,
            ssh_bin=env_source.get("CI_LOCAL_SSH_BIN"),
        )
        ssh_argv.append(f"sh -c {shlex.quote(remote_script)}")
        exit_code = _stream_subprocess(
            ssh_argv,
            shell=False,
            cwd=git_repo.root,
            env=env_source,
            stdin_path=bundle_path,
            log_path=log_path,
            timeout=timeout,
        )

    return ExecutionOutcome(
        exit_code=exit_code,
        seconds=int(time.time() - started),
        host_name=host_node.name,
        node_name=node.name,
    )


def _execute_locally(
    *,
    repo_root: Path,
    node: DeviceNode,
    job: JobSpec,
    attachments: CacheAttachments,
    env_source: dict[str, str],
    log_path: Path | None,
    timeout: float | None,
) -> int:
    run_env = apply_cache_env(env_source, attachments)
    if node.kind == "podman":
        argv = build_podman_argv(
            node=node,
            job=job,
            workdir=str(repo_root),
            attachments=attachments,
            env=env_source,
        )
        return _stream_subprocess(
            argv,
            shell=False,
            cwd=repo_root,
            env=run_env,
            log_path=log_path,
            timeout=timeout,
        )
    if node.kind == "svm":
        argv = build_svm_argv(
            node=node,
            job=job,
            workdir=str(repo_root),
            attachments=attachments,
            env=env_source,
        )
        return _stream_subprocess(
            argv,
            shell=False,
            cwd=repo_root,
            env=run_env,
            log_path=log_path,
            timeout=timeout,
        )
    return _stream_subprocess(
        job.run,
        shell=True,
        cwd=repo_root,
        env=run_env,
        log_path=log_path,
        timeout=timeout,
    )
