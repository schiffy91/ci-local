"""DAG planner, wake orchestrator, and lock/resource-aware job runner."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from ci_local.caches import (
    CacheAttachments,
    CacheSelection,
    apply_cache_env,
    resolve_job_caches,
)
from ci_local.dedupe import (
    DedupeHit,
    InFlightLease,
    ReceiptStore,
    compute_input_digest,
)
from ci_local.devices import DeviceGraph, DeviceNode
from ci_local.executors import execute_on_node
from ci_local.git_ops import GitRepo, current_platform
from ci_local.github import query_passed_statuses, retract_published
from ci_local.manifest import JobSpec, Manifest
from ci_local.wake import WakeResult, wake_node


class ScheduleError(RuntimeError):
    """Raised when a job selection, dependency graph, or clean-tree rule fails."""


@dataclass
class PlannedJob:
    job: JobSpec
    action: str  # "dispatch" | "skip-cached" | "unmatched"
    node: DeviceNode | None
    host_node: DeviceNode | None
    resolved_platform: str
    path: tuple[str, ...]
    wake_hops: tuple[str, ...]
    input_hash: str
    inputs_mode: str
    attachments: CacheAttachments | None
    dedupe_hit: DedupeHit | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "job": self.job.name,
            "action": self.action,
            "node": self.node.name if self.node else None,
            "kind": self.node.kind if self.node else None,
            "host": self.host_node.name if self.host_node else None,
            "tier": self.node.tier if self.node else None,
            "platform": self.resolved_platform,
            "context": self.job.context_for(self.resolved_platform),
            "path": list(self.path),
            "wake_hops": list(self.wake_hops),
            "locks": list(self.job.locks),
            "depends_on": list(self.job.depends_on),
            "isolation": self.job.requires.get("isolation", "bare-metal"),
            "vm_image": self.job.vm_image or (self.node.vm_image if self.node else ""),
            "checkpoint": (self.job.checkpoint or (self.node.checkpoint if self.node else "")),
            "guest_shell": (self.job.guest_shell or (self.node.guest_shell if self.node else ""))
            if self.node and self.node.kind == "svm"
            else "",
            "container_image": (
                self.node.image if self.node and self.node.kind == "podman" else ""
            ),
            "input_hash": self.input_hash,
            "inputs_mode": self.inputs_mode,
            "cache_mode": (self.attachments.cache_mode if self.attachments else "default"),
            "caches": self.attachments.summary() if self.attachments else [],
            "podman_mounts": (list(self.attachments.podman_mounts) if self.attachments else []),
            "svm_shares": (list(self.attachments.svm_shares) if self.attachments else []),
            "dedupe_source": self.dedupe_hit.source if self.dedupe_hit else None,
            "reason": self.reason,
        }


@dataclass
class ExecutionPlan:
    schema: int
    manifest_path: str
    repo: str
    commit: str
    tree_hash: str
    local_node: str
    cache_mode: str
    items: list[PlannedJob] = field(default_factory=list)

    @property
    def wake_order(self) -> list[str]:
        ordered: list[str] = []
        for item in self.items:
            if item.action != "dispatch":
                continue
            for hop in item.wake_hops:
                if hop not in ordered:
                    ordered.append(hop)
        return ordered

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "manifest": self.manifest_path,
            "repo": self.repo,
            "commit": self.commit,
            "tree_hash": self.tree_hash,
            "local_node": self.local_node,
            "cache_mode": self.cache_mode,
            "wake_order": self.wake_order,
            "plan": [item.to_dict() for item in self.items],
        }

    def format_text(self) -> str:
        lines = [
            f"ci-local plan: {self.commit[:12]} (tree {self.tree_hash[:12]}, "
            f"schema {self.schema}, cache={self.cache_mode})"
        ]
        if self.wake_order:
            lines.append(f"  wake hops: {' -> '.join(self.wake_order)}")
        if not self.items:
            lines.append("  (no jobs selected)")
            return "\n".join(lines)

        for item in self.items:
            if item.action == "skip-cached":
                src = item.dedupe_hit.source if item.dedupe_hit else "cache"
                lines.append(
                    f"  SKIP      {item.job.name}  [{src}]  "
                    f"{item.job.context_for(item.resolved_platform)}  "
                    f"digest={item.input_hash[:12]}"
                )
                continue
            if item.action == "unmatched":
                lines.append(f"  UNMATCHED {item.job.name}  ({item.reason or 'no capable node'})")
                continue
            assert item.node is not None
            route = " -> ".join(item.path)
            details = [f"kind={item.node.kind}", f"route={route}"]
            if item.wake_hops:
                details.append(f"wake={','.join(item.wake_hops)}")
            if item.node.kind == "podman" and item.node.image:
                details.append(f"image={item.node.image}")
            if item.node.kind == "svm":
                cp = item.job.checkpoint or item.node.checkpoint
                sh = item.job.guest_shell or item.node.guest_shell
                details.append(f"svm={item.node.vm_dir or item.node.vm_image}")
                if cp:
                    details.append(f"checkpoint={cp}")
                if sh:
                    details.append(f"shell={sh}")
            if item.job.locks:
                details.append(f"locks={','.join(item.job.locks)}")
            if item.attachments and item.attachments.caches:
                names = ",".join(c.spec.name for c in item.attachments.caches)
                details.append(f"caches={names}")
            elif item.attachments and item.attachments.cache_mode == "none":
                details.append("caches=none")
            lines.append(
                f"  RUN       {item.job.name}  {'  '.join(details)}  digest={item.input_hash[:12]}"
            )
        return "\n".join(lines)


def _toposort_jobs(manifest: Manifest, selected_names: list[str]) -> list[JobSpec]:
    """Expand `depends_on` and return jobs in dependency order (detecting cycles)."""
    visited: set[str] = set()
    visiting: set[str] = set()
    ordered: list[JobSpec] = []

    def visit(name: str) -> None:
        if name in visited:
            return
        if name in visiting:
            raise ScheduleError(f"ci-local: dependency cycle involving job '{name}'")
        if name not in manifest.jobs:
            raise ScheduleError(f"ci-local: unknown dependency '{name}' in {manifest.path}")
        visiting.add(name)
        job = manifest.jobs[name]
        for dep in job.depends_on:
            visit(dep)
        visiting.remove(name)
        visited.add(name)
        ordered.append(job)

    for name in selected_names:
        visit(name)
    return ordered


def build_plan(
    *,
    git_repo: GitRepo,
    manifest: Manifest,
    graph: DeviceGraph,
    store: ReceiptStore,
    cache_selection: CacheSelection,
    job_names: list[str] | tuple[str, ...] = (),
    targets: tuple[str, ...] = (),
    actor: str = "",
    check_github: bool = False,
    preferred_remote: str | None = None,
    env: dict[str, str] | None = None,
) -> ExecutionPlan:
    """Resolve the device-graph DAG, wake hops, cache mounts, and dedupe hits."""
    commit = git_repo.head()
    tree_hash = git_repo.tree(commit)
    here = current_platform()
    rel_manifest = manifest.relative_path(git_repo.root)

    if job_names:
        for name in job_names:
            if name not in manifest.jobs:
                raise ScheduleError(
                    f"ci-local: {rel_manifest} names no job {name}; "
                    f"it names: {', '.join(manifest.jobs)}"
                )
            if manifest.is_legacy and not graph.configured and manifest.jobs[name].platform != here:
                raise ScheduleError(
                    f"ci-local: {name} is a {manifest.jobs[name].platform} job "
                    f"and this is {here}; a pass here would not stand in for it"
                )
        chosen_names = list(job_names)
    elif manifest.is_legacy and not graph.configured:
        chosen_names = [name for name, job in manifest.jobs.items() if job.platform == here]
    else:
        chosen_names = list(manifest.jobs.keys())

    ordered_jobs = _toposort_jobs(manifest, chosen_names)

    # Pre-load file blob map once for cache invalidation keys.
    tree_map = {path: blob for path, _, blob in git_repo.tracked_tree_entries(commit)}

    repo_slug = manifest.repo
    if not repo_slug and check_github:
        try:
            _, repo_slug = git_repo.detect_github_remote(preferred=preferred_remote)
        except Exception:
            repo_slug = ""

    github_cache: dict[str, set[str]] = {}

    def github_query(sha: str) -> set[str]:
        if not check_github or not repo_slug:
            return set()
        if sha not in github_cache:
            github_cache[sha] = query_passed_statuses(
                repo_slug,
                sha,
                owner=manifest.trusted_owner or None,
            )
        return github_cache[sha]

    trusted_owner = manifest.trusted_owner or (
        repo_slug.split("/", 1)[0] if "/" in repo_slug else ""
    )

    items: list[PlannedJob] = []
    for job in ordered_jobs:
        node = graph.select_node(
            job,
            actor=actor,
            trusted_owner=trusted_owner,
            targets=targets,
            allow_wakeable=True,
        )
        if node is None:
            # If user passed --target and did not name specific jobs, filter out non-matching jobs cleanly.
            if targets and not job_names:
                continue
            fallback_node = graph.nodes[graph.local_node]
            attachments = resolve_job_caches(
                manifest,
                job,
                fallback_node,
                fallback_node,
                cache_selection,
                git_repo=git_repo,
                commit=commit,
                tree_map=tree_map,
            )
            digest, inputs_mode = compute_input_digest(
                manifest=manifest,
                job=job,
                node=fallback_node,
                tree_hash=tree_hash,
                attachments=attachments,
                git_repo=git_repo,
                commit=commit,
                env=env,
            )
            items.append(
                PlannedJob(
                    job=job,
                    action="unmatched",
                    node=None,
                    host_node=None,
                    resolved_platform=job.effective_platform(here),
                    path=(),
                    wake_hops=(),
                    input_hash=digest,
                    inputs_mode=inputs_mode,
                    attachments=attachments,
                    reason=(
                        f"no reachable node matches {job.capability_profile()}"
                        + (f" for target {','.join(targets)}" if targets else "")
                    ),
                )
            )
            continue

        host_node = graph.host_for(node.name)
        resolved_platform = job.effective_platform(node.platform_label())
        attachments = resolve_job_caches(
            manifest,
            job,
            host_node,
            node,
            cache_selection,
            git_repo=git_repo,
            commit=commit,
            tree_map=tree_map,
        )
        digest, inputs_mode = compute_input_digest(
            manifest=manifest,
            job=job,
            node=node,
            tree_hash=tree_hash,
            attachments=attachments,
            git_repo=git_repo,
            commit=commit,
            env=env,
        )
        hit = store.lookup_dedupe(
            commit=commit,
            tree_hash=tree_hash,
            job=job,
            resolved_platform=resolved_platform,
            input_hash=digest,
            inputs_mode=inputs_mode,
            cache_mode=attachments.cache_mode,
            github_query_fn=github_query if check_github else None,
        )
        path_nodes = graph.path_to(node.name)
        wake_nodes = graph.wake_hops(node.name)

        items.append(
            PlannedJob(
                job=job,
                action="skip-cached" if hit is not None else "dispatch",
                node=node,
                host_node=host_node,
                resolved_platform=resolved_platform,
                path=tuple(n.name for n in path_nodes),
                wake_hops=tuple(n.name for n in wake_nodes),
                input_hash=digest,
                inputs_mode=inputs_mode,
                attachments=attachments,
                dedupe_hit=hit,
            )
        )

    return ExecutionPlan(
        schema=manifest.schema,
        manifest_path=rel_manifest,
        repo=repo_slug,
        commit=commit,
        tree_hash=tree_hash,
        local_node=graph.local_node,
        cache_mode=cache_selection.label,
        items=items,
    )


def _legacy_light_groups(items: list[PlannedJob]) -> list[list[PlannedJob]]:
    groups: list[list[PlannedJob]] = []
    for item in items:
        if item.job.light and groups and groups[-1][0].job.light:
            groups[-1].append(item)
        else:
            groups.append([item])
    return groups


def _retract_if_published(
    git_repo: GitRepo,
    earlier: dict[str, Any],
    preferred_remote: str | None,
    host_name: str,
) -> None:
    if not earlier.get("published"):
        return
    _, repo_slug = git_repo.detect_github_remote(preferred=preferred_remote)
    retract_published(repo_slug=repo_slug, earlier=earlier, host_name=host_name)


def execute_plan(
    *,
    git_repo: GitRepo,
    manifest: Manifest,
    graph: DeviceGraph,
    store: ReceiptStore,
    plan: ExecutionPlan,
    parallel: bool = False,
    wake: bool = False,
    dedupe_enabled: bool = True,
    sync_notes: bool = False,
    preferred_remote: str | None = None,
    explicit_jobs: bool = False,
    wake_fn: Callable[..., WakeResult] = wake_node,
) -> int:
    """Execute a resolved `ExecutionPlan`, enforcing clean tree, wake, locks, and dedupe."""
    if not git_repo.is_clean():
        raise ScheduleError(
            "ci-local: the tree has changes or untracked files; "
            "a pass is recorded for a commit, so commit or remove them first"
        )

    unmatched = [item for item in plan.items if item.action == "unmatched"]
    if unmatched and (explicit_jobs or len(unmatched) == len(plan.items)):
        names = ", ".join(f"{u.job.name} ({u.reason})" for u in unmatched)
        raise ScheduleError(f"ci-local: unmatched job(s): {names}")
    for item in unmatched:
        print(
            f"ci-local: skipping unmatched job {item.job.name}: {item.reason}",
            file=sys.stderr,
            flush=True,
        )

    runnable = [item for item in plan.items if item.action != "unmatched"]
    if not runnable:
        return 0

    # Determine whether legacy local sequential + light-group mode applies.
    all_local_bare = all(item.node is not None and item.node.is_local_host for item in runnable)
    if manifest.is_legacy and not parallel and all_local_bare and not dedupe_enabled:
        return _execute_legacy_local(
            git_repo=git_repo,
            store=store,
            plan=plan,
            items=runnable,
            sync_notes=sync_notes,
            preferred_remote=preferred_remote,
        )

    # Pre-flight wake for remote host hops needed by dispatched jobs.
    dispatch_items: list[PlannedJob] = []
    for item in runnable:
        if dedupe_enabled and item.action == "skip-cached" and item.dedupe_hit is not None:
            assert item.attachments is not None
            store.materialize_dedupe_hit(
                hit=item.dedupe_hit,
                commit=plan.commit,
                tree_hash=plan.tree_hash,
                job=item.job,
                resolved_platform=item.resolved_platform,
                input_hash=item.input_hash,
                inputs_mode=item.inputs_mode,
                attachments=item.attachments,
            )
            print(
                f"ci-local: {item.job.name}: skipped (dedupe hit via {item.dedupe_hit.source}, "
                f"digest {item.input_hash[:12]})",
                flush=True,
            )
            continue
        dispatch_items.append(item)

    if not dispatch_items:
        return 0

    if wake:
        wake_hosts: list[str] = []
        for item in dispatch_items:
            for hop in item.wake_hops:
                if hop not in wake_hosts:
                    wake_hosts.append(hop)
        for host_name in wake_hosts:
            hop_node = graph.nodes[host_name]
            ssh_chain = graph.ssh_hops(host_name)
            jumps = ssh_chain[:-1] if len(ssh_chain) > 1 else []
            res = wake_fn(hop_node, jump_hosts=jumps)
            print(f"ci-local: wake {host_name}: {res.message}", flush=True)
            if not res.ready:
                return 2 if res.state == "initrd-luks-locked" else 1

    return _execute_dag(
        git_repo=git_repo,
        graph=graph,
        store=store,
        plan=plan,
        items=dispatch_items,
        parallel=parallel,
        sync_notes=sync_notes,
        preferred_remote=preferred_remote,
    )


def _execute_legacy_local(
    *,
    git_repo: GitRepo,
    store: ReceiptStore,
    plan: ExecutionPlan,
    items: list[PlannedJob],
    sync_notes: bool,
    preferred_remote: str | None,
) -> int:
    """Exact legacy single-host local execution semantics (light groups, litter, retraction)."""
    commit = plan.commit
    tree_hash = plan.tree_hash
    failed: list[str] = []
    littered = ""

    for group in _legacy_light_groups(items):
        started = time.time()
        if len(group) == 1:
            item = group[0]
            assert item.attachments is not None
            lease = InFlightLease(
                input_hash=item.input_hash,
                profile=item.job.capability_profile(),
                job_name=item.job.name,
            )
            lease_res = lease.acquire_or_follow()
            if lease_res.attached:
                finished = [(item, int(lease_res.exit_code or 0), int(time.time() - started))]
            else:
                print(f"ci-local: {item.job.name}: {item.job.run}", flush=True)
                run_env = apply_cache_env(dict(os.environ), item.attachments)
                try:
                    code = _run_local_with_lease_log(
                        item.job.run, git_repo.root, run_env, lease_res.log_path
                    )
                finally:
                    lease.finish(code if "code" in locals() else 1)
                finished = [(item, code, int(time.time() - started))]
        else:
            running: list[tuple[PlannedJob, subprocess.Popen[Any]]] = []
            for item in group:
                assert item.attachments is not None
                run_env = apply_cache_env(dict(os.environ), item.attachments)
                print(f"ci-local: {item.job.name}: {item.job.run}", flush=True)
                proc = subprocess.Popen(
                    item.job.run,
                    shell=True,
                    cwd=str(git_repo.root),
                    env=run_env,
                )
                running.append((item, proc))
            finished = [(item, proc.wait(), int(time.time() - started)) for item, proc in running]

        if git_repo.head() != commit:
            names = " and ".join(i.job.name for i in group)
            raise ScheduleError(f"ci-local: HEAD moved during {names}; nothing recorded")

        left = git_repo.status_porcelain()
        if left and not littered:
            names = " or ".join(i.job.name for i in group)
            print(
                f"ci-local: {names} left the tree changed:\n{left}",
                file=sys.stderr,
                flush=True,
            )

        for item, code, seconds in finished:
            assert item.attachments is not None
            if code != 0:
                earlier = store.forget(tree_hash, item.job.name, item.input_hash)
                _retract_if_published(git_repo, earlier, preferred_remote, socket.gethostname())
                print(
                    f"ci-local: {item.job.name} FAILED (exit {code}); nothing recorded",
                    flush=True,
                )
            elif littered:
                print(
                    f"ci-local: {item.job.name} passed, but {littered} had left "
                    "the tree changed before it ran; nothing recorded",
                    flush=True,
                )
            elif left:
                print(
                    f"ci-local: {item.job.name} passed but the tree is changed; nothing recorded",
                    flush=True,
                )
            else:
                entry = store.record_pass(
                    commit=commit,
                    tree_hash=tree_hash,
                    job=item.job,
                    resolved_platform=item.resolved_platform,
                    node_name=item.node.name if item.node else socket.gethostname(),
                    host_name=socket.gethostname(),
                    seconds=seconds,
                    input_hash=item.input_hash,
                    inputs_mode=item.inputs_mode,
                    attachments=item.attachments,
                    write_note=sync_notes,
                )
                first_suffix = (
                    f" (first run: {entry['seconds']} s)" if entry["seconds"] != seconds else ""
                )
                print(
                    f"ci-local: {item.job.name} passed in {seconds} s; "
                    f"recorded for {commit[:12]}{first_suffix}",
                    flush=True,
                )

            if code != 0 or left or littered:
                failed.append(item.job.name)

        if left and not littered:
            littered = " or ".join(i.job.name for i in group)

    return 1 if failed else 0


def _run_local_with_lease_log(
    command: str,
    cwd: Any,
    env: dict[str, str],
    log_path: Any,
) -> int:
    with log_path.open("a", encoding="utf-8") as log_handle:
        proc = subprocess.Popen(
            command,
            shell=True,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            log_handle.write(line)
            log_handle.flush()
        return proc.wait()


def _execute_dag(
    *,
    git_repo: GitRepo,
    graph: DeviceGraph,
    store: ReceiptStore,
    plan: ExecutionPlan,
    items: list[PlannedJob],
    parallel: bool,
    sync_notes: bool,
    preferred_remote: str | None,
) -> int:
    """Resource-, lock-, and dependency-aware scheduler with in-flight lease dedupe."""
    max_workers = max(1, len(items)) if parallel else 1
    commit = plan.commit
    tree_hash = plan.tree_hash

    pending: dict[str, PlannedJob] = {item.job.name: item for item in items}
    completed: dict[str, int] = {}
    failed: list[str] = []

    cond = threading.Condition()
    host_cpus: dict[str, int] = {}
    host_ram: dict[str, int] = {}
    host_active: dict[str, int] = {}
    host_locks: dict[str, set[str]] = {}
    in_flight: dict[Future[int], PlannedJob] = {}

    def can_run(item: PlannedJob) -> bool:
        for dep in item.job.depends_on:
            if dep in pending or any(f_item.job.name == dep for f_item in in_flight.values()):
                return False
            if dep in completed and completed[dep] != 0:
                return False
        assert item.host_node is not None
        hname = item.host_node.name
        held = host_locks.get(hname, set())
        if any(lock in held for lock in item.job.locks):
            return False
        active = host_active.get(hname, 0)
        if active == 0:
            return True
        need_cpus = item.job.resources.get("cpus", 1)
        need_ram = item.job.resources.get("ram_gib", 1)
        return (
            host_cpus.get(hname, 0) + need_cpus <= item.host_node.cpus
            and host_ram.get(hname, 0) + need_ram <= item.host_node.ram_gib
        )

    def deps_failed(item: PlannedJob) -> bool:
        return any(dep in completed and completed[dep] != 0 for dep in item.job.depends_on)

    def acquire_resources(item: PlannedJob) -> None:
        assert item.host_node is not None
        hname = item.host_node.name
        host_active[hname] = host_active.get(hname, 0) + 1
        host_cpus[hname] = host_cpus.get(hname, 0) + item.job.resources.get("cpus", 1)
        host_ram[hname] = host_ram.get(hname, 0) + item.job.resources.get("ram_gib", 1)
        host_locks.setdefault(hname, set()).update(item.job.locks)

    def release_resources(item: PlannedJob) -> None:
        assert item.host_node is not None
        hname = item.host_node.name
        host_active[hname] = max(0, host_active.get(hname, 1) - 1)
        host_cpus[hname] = max(0, host_cpus.get(hname, 0) - item.job.resources.get("cpus", 1))
        host_ram[hname] = max(0, host_ram.get(hname, 0) - item.job.resources.get("ram_gib", 1))
        held = host_locks.get(hname)
        if held is not None:
            for lock in item.job.locks:
                held.discard(lock)

    def run_single(item: PlannedJob) -> int:
        assert item.node is not None
        assert item.host_node is not None
        assert item.attachments is not None

        started = time.time()
        lease = InFlightLease(
            input_hash=item.input_hash,
            profile=item.job.capability_profile(),
            job_name=item.job.name,
        )
        lease_res = lease.acquire_or_follow()
        if lease_res.attached:
            code = int(lease_res.exit_code or 0)
            seconds = int(time.time() - started)
            host_name = item.host_node.name
        else:
            route = " -> ".join(item.path)
            print(
                f"ci-local: {item.job.name} [{route}]: {item.job.run}",
                flush=True,
            )
            code = 1
            host_name = item.host_node.name
            seconds = 0
            try:
                outcome = execute_on_node(
                    git_repo=git_repo,
                    graph=graph,
                    node=item.node,
                    job=item.job,
                    commit=commit,
                    attachments=item.attachments,
                    log_path=lease_res.log_path,
                )
                code = outcome.exit_code
                seconds = outcome.seconds
                host_name = outcome.host_name
            finally:
                lease.finish(code)

        # Clean-tree check for local bare-metal jobs
        local_dirty = False
        if item.node.is_local_host:
            if git_repo.head() != commit:
                print(
                    f"ci-local: HEAD moved during {item.job.name}; nothing recorded",
                    file=sys.stderr,
                    flush=True,
                )
                return 1
            left = git_repo.status_porcelain()
            if left:
                local_dirty = True
                print(
                    f"ci-local: {item.job.name} left the tree changed:\n{left}",
                    file=sys.stderr,
                    flush=True,
                )

        if code != 0:
            earlier = store.forget(tree_hash, item.job.name, item.input_hash)
            _retract_if_published(git_repo, earlier, preferred_remote, host_name)
            print(
                f"ci-local: {item.job.name} FAILED (exit {code}); nothing recorded",
                flush=True,
            )
            return code

        if local_dirty:
            print(
                f"ci-local: {item.job.name} passed but the tree is changed; nothing recorded",
                flush=True,
            )
            return 1

        entry = store.record_pass(
            commit=commit,
            tree_hash=tree_hash,
            job=item.job,
            resolved_platform=item.resolved_platform,
            node_name=item.node.name,
            host_name=host_name,
            seconds=seconds,
            input_hash=item.input_hash,
            inputs_mode=item.inputs_mode,
            attachments=item.attachments,
            write_note=sync_notes,
            dedupe_source="in-flight-lease" if lease_res.attached else "",
        )
        first_suffix = f" (first run: {entry['seconds']} s)" if entry["seconds"] != seconds else ""
        tag = " (attached)" if lease_res.attached else ""
        print(
            f"ci-local: {item.job.name} passed in {seconds} s{tag}; "
            f"recorded for {commit[:12]}{first_suffix}",
            flush=True,
        )
        return 0

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        with cond:
            while pending or in_flight:
                # Fail any pending jobs whose dependencies failed
                for name in list(pending):
                    if deps_failed(pending[name]):
                        dropped = pending.pop(name)
                        completed[name] = 1
                        failed.append(name)
                        print(
                            f"ci-local: {dropped.job.name}: skipped because dependency failed",
                            file=sys.stderr,
                            flush=True,
                        )

                # Launch eligible jobs while respecting worker cap, CPU/RAM, and locks
                launched = False
                for name in list(pending):
                    if len(in_flight) >= max_workers:
                        break
                    item = pending[name]
                    if can_run(item):
                        pending.pop(name)
                        acquire_resources(item)
                        fut = pool.submit(run_single, item)
                        in_flight[fut] = item

                        def _on_done(f: Future[int], finished_item: PlannedJob = item) -> None:
                            rc = 1
                            try:
                                rc = f.result()
                            except Exception as exc:
                                print(
                                    f"ci-local: {finished_item.job.name} error: {exc}",
                                    file=sys.stderr,
                                    flush=True,
                                )
                            with cond:
                                in_flight.pop(f, None)
                                release_resources(finished_item)
                                completed[finished_item.job.name] = rc
                                if rc != 0:
                                    failed.append(finished_item.job.name)
                                cond.notify_all()

                        fut.add_done_callback(_on_done)
                        launched = True

                if pending and not in_flight and not launched:
                    raise ScheduleError(
                        "ci-local: scheduler deadlock; remaining jobs cannot satisfy locks or dependencies: "
                        + ", ".join(pending)
                    )

                if in_flight:
                    cond.wait(timeout=0.5)

    return 1 if failed else 0
