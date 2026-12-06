"""CLI interface for ci-local."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from ci_local.caches import CacheError, parse_cache_selection
from ci_local.dedupe import ReceiptStore
from ci_local.devices import DeviceGraphError, discover_devices
from ci_local.git_ops import GitError, GitRepo
from ci_local.github import GitHubError, publish_commit, push_commit
from ci_local.manifest import ManifestError, discover_manifest
from ci_local.scheduler import ScheduleError, build_plan, execute_plan
from ci_local.wake import WakeError, wake_node

USAGE = """ci-local: let local, remote, container, and VM test passes stand in for CI.

  ci-local plan [--target ...] [--cache ...] [--json] [JOB...]
      show resolved device-graph DAG, dedupe hits, wake hops, targets, and cache mounts
  ci-local wake <node> [--devices PATH] [--timeout SEC] [--unlock-session]
      wake a remote host via SSH probe, UDP WoL / power hook, and detect initrd LUKS
  ci-local run [--parallel] [--wake] [--cache ...] [--no-cache] [--target ...] [--remote NAME] [JOB...]
      execute jobs on a clean tree across local, SSH, Podman, and SVM nodes; record passes
  ci-local status [--json]
      show local and cross-device receipts recorded for HEAD, and publication state
  ci-local publish [--remote NAME]
      post recorded passes to GitHub as local/<platform>/<job> commit statuses
  ci-local push [--remote NAME] [GIT_PUSH_ARGS...]
      push holding ref refs/ci-local/<sha>, publish all statuses, then run git push

Manifests: .github/ci/fleet.toml (schema 2), .github/ci/local.json, or ci/local.json.
Devices:   --devices PATH, $CI_LOCAL_DEVICES, ~/.config/ci-local/devices.toml, or /etc/ci-local/devices.toml.
Caches:    --cache default | --cache name1,name2 | --no-cache (or --cache none)."""


def _split_targets(values: list[str] | None) -> tuple[str, ...]:
    result: list[str] = []
    for raw in values or ():
        for part in raw.split(","):
            cleaned = part.strip()
            if cleaned:
                result.append(cleaned)
    return tuple(dict.fromkeys(result))


def _cmd_plan(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="ci-local plan", add_help=True)
    parser.add_argument("--manifest", type=Path, default=None)
    parser.add_argument("--devices", type=Path, default=None)
    parser.add_argument("--target", action="append", default=[])
    parser.add_argument("--cache", action="append", default=[])
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--remote", default=None)
    parser.add_argument("--actor", default="")
    parser.add_argument("--check-github", action="store_true")
    parser.add_argument("--json", dest="as_json", action="store_true")
    parser.add_argument("jobs", nargs="*")
    args = parser.parse_args(argv)

    git_repo = GitRepo()
    os.chdir(git_repo.root)
    manifest = discover_manifest(git_repo.root, explicit=args.manifest, requested_jobs=args.jobs)
    graph = discover_devices(explicit=args.devices)
    store = ReceiptStore(git_repo)
    cache_sel = parse_cache_selection(args.cache, no_cache=args.no_cache)

    plan = build_plan(
        git_repo=git_repo,
        manifest=manifest,
        graph=graph,
        store=store,
        cache_selection=cache_sel,
        job_names=args.jobs,
        targets=_split_targets(args.target),
        actor=args.actor,
        check_github=args.check_github,
        preferred_remote=args.remote,
    )
    if args.as_json:
        print(json.dumps(plan.to_dict(), indent=2))
    else:
        print(plan.format_text())
    return 0


def _cmd_wake(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="ci-local wake", add_help=True)
    parser.add_argument("node", help="Device node name from devices.toml")
    parser.add_argument("--devices", type=Path, default=None)
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--poll", type=float, default=2.0)
    parser.add_argument("--unlock-session", action="store_true")
    parser.add_argument("--json", dest="as_json", action="store_true")
    args = parser.parse_args(argv)

    graph = discover_devices(explicit=args.devices)
    if args.node not in graph.nodes:
        known = ", ".join(sorted(graph.nodes))
        raise DeviceGraphError(f"ci-local: unknown device '{args.node}'; configured nodes: {known}")

    target_node = graph.nodes[args.node]
    # Wake all parent hops along the path in order before the target host.
    host_target = graph.host_for(target_node.name)
    hops = graph.ssh_hops(host_target.name)
    if not hops:
        result = wake_node(host_target, timeout_s=args.timeout, poll_interval_s=args.poll)
        results = [result]
    else:
        results = []
        for idx, hop in enumerate(hops):
            jumps = hops[:idx]
            res = wake_node(
                hop,
                timeout_s=args.timeout,
                poll_interval_s=args.poll,
                unlock_session=args.unlock_session and (hop.name == host_target.name),
                jump_hosts=jumps,
            )
            results.append(res)
            if not res.ready:
                break

    final = results[-1]
    if args.as_json:
        print(
            json.dumps(
                [
                    {
                        "node": r.node,
                        "state": r.state,
                        "elapsed_s": r.elapsed_s,
                        "wol_sent": r.wol_sent,
                        "power_hook_ran": r.power_hook_ran,
                        "initrd_port": r.initrd_port,
                        "session_unlocked": r.session_unlocked,
                        "message": r.message,
                    }
                    for r in results
                ],
                indent=2,
            )
        )
    else:
        for res in results:
            print(f"ci-local: wake {res.node}: {res.message}", flush=True)

    if final.ready:
        return 0
    if final.state == "initrd-luks-locked":
        return 2
    return 1


def _cmd_run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="ci-local run", add_help=True)
    parser.add_argument("--manifest", type=Path, default=None)
    parser.add_argument("--devices", type=Path, default=None)
    parser.add_argument("--parallel", action="store_true")
    parser.add_argument("--wake", action="store_true")
    parser.add_argument("--cache", action="append", default=[])
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--target", action="append", default=[])
    parser.add_argument("--remote", default=None)
    parser.add_argument("--actor", default="")
    parser.add_argument("--sync-notes", action="store_true")
    parser.add_argument("--check-github", action="store_true")
    dedupe_group = parser.add_mutually_exclusive_group()
    dedupe_group.add_argument("--dedupe", dest="dedupe", action="store_true", default=None)
    dedupe_group.add_argument("--no-dedupe", "--force", dest="dedupe", action="store_false")
    parser.add_argument("jobs", nargs="*")
    args = parser.parse_args(argv)

    git_repo = GitRepo()
    os.chdir(git_repo.root)
    manifest = discover_manifest(git_repo.root, explicit=args.manifest, requested_jobs=args.jobs)
    graph = discover_devices(explicit=args.devices)
    store = ReceiptStore(git_repo)
    cache_sel = parse_cache_selection(args.cache, no_cache=args.no_cache)
    targets = _split_targets(args.target)

    if args.sync_notes:
        try:
            remote_name, _ = git_repo.detect_github_remote(preferred=args.remote)
            git_repo.sync_notes(remote_name, push=False)
        except GitError:
            pass

    plan = build_plan(
        git_repo=git_repo,
        manifest=manifest,
        graph=graph,
        store=store,
        cache_selection=cache_sel,
        job_names=args.jobs,
        targets=targets,
        actor=args.actor,
        check_github=args.check_github,
        preferred_remote=args.remote,
    )

    if args.dedupe is not None:
        dedupe_enabled = bool(args.dedupe)
    elif not manifest.is_legacy:
        dedupe_enabled = True
    else:
        # Preserve legacy single-host local.json re-run semantics unless multi-device/target/parallel.
        has_non_local = any(
            item.node is not None and not item.node.is_local_host for item in plan.items
        )
        dedupe_enabled = bool(args.parallel or targets or has_non_local)

    code = execute_plan(
        git_repo=git_repo,
        manifest=manifest,
        graph=graph,
        store=store,
        plan=plan,
        parallel=args.parallel,
        wake=args.wake,
        dedupe_enabled=dedupe_enabled,
        sync_notes=args.sync_notes,
        preferred_remote=args.remote,
        explicit_jobs=bool(args.jobs),
    )

    if args.sync_notes and code == 0:
        try:
            remote_name, _ = git_repo.detect_github_remote(preferred=args.remote)
            git_repo.sync_notes(remote_name, push=True)
        except GitError:
            pass

    return code


def _cmd_status(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="ci-local status", add_help=True)
    parser.add_argument("--remote", default=None)
    parser.add_argument("--sync-notes", action="store_true")
    parser.add_argument("--json", dest="as_json", action="store_true")
    args = parser.parse_args(argv)

    git_repo = GitRepo()
    os.chdir(git_repo.root)
    if args.sync_notes:
        try:
            remote_name, _ = git_repo.detect_github_remote(preferred=args.remote)
            git_repo.sync_notes(remote_name, push=False)
        except GitError:
            pass

    commit = git_repo.head()
    tree_hash = git_repo.tree(commit)
    store = ReceiptStore(git_repo)
    entries = store.list_for_commit(commit, tree_hash, include_notes=True)

    if args.as_json:
        print(
            json.dumps(
                {
                    "commit": commit,
                    "tree": tree_hash,
                    "receipts": entries,
                },
                indent=2,
            )
        )
        return 0

    if not entries:
        print(f"Nothing is recorded for {commit[:12]}.")
        return 0

    for entry in entries:
        published_flag = "published" if commit in entry.get("published", {}) else "not published"
        same_files = (
            ""
            if entry.get("commit") == commit
            else f"  (run on {str(entry.get('commit', ''))[:12]}, the same files)"
        )
        extra = ""
        if entry.get("cache_mode") == "none":
            extra += "  [cold]"
        if entry.get("dedupe_source"):
            extra += f"  [via {entry['dedupe_source']}]"
        print(
            f"{entry['context']}  passed on {entry['host']} in {entry['seconds']} s  "
            f"{published_flag}{same_files}{extra}"
        )
    return 0


def _cmd_publish(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="ci-local publish", add_help=True)
    parser.add_argument("--remote", default=None)
    args = parser.parse_args(argv)

    git_repo = GitRepo()
    os.chdir(git_repo.root)
    commit = git_repo.head()
    tree_hash = git_repo.tree(commit)
    store = ReceiptStore(git_repo)
    _, repo_slug = git_repo.detect_github_remote(preferred=args.remote)
    publish_commit(
        store=store,
        repo_slug=repo_slug,
        commit=commit,
        tree_hash=tree_hash,
    )
    return 0


def _parse_push_args(argv: list[str]) -> tuple[str | None, list[str], bool]:
    preferred_remote: str | None = None
    forwarded: list[str] = []
    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        if tok in ("-h", "--help"):
            return None, [], True
        if tok == "--remote":
            if idx + 1 >= len(argv):
                raise ScheduleError("ci-local: --remote requires a remote name")
            preferred_remote = argv[idx + 1]
            idx += 2
            continue
        if tok.startswith("--remote="):
            preferred_remote = tok.split("=", 1)[1]
            idx += 1
            continue
        forwarded.append(tok)
        idx += 1
    return preferred_remote, forwarded, False


def _cmd_push(argv: list[str]) -> int:
    preferred_remote, forwarded, show_help = _parse_push_args(argv)
    if show_help:
        print(
            "usage: ci-local push [--remote NAME] [GIT_PUSH_ARGS...]\n\n"
            "Push holding ref refs/ci-local/<sha>, publish all recorded statuses,\n"
            "remove the holding ref, then run `git push`."
        )
        return 0

    git_repo = GitRepo()
    os.chdir(git_repo.root)
    store = ReceiptStore(git_repo)
    return push_commit(
        git_repo=git_repo,
        store=store,
        preferred_remote=preferred_remote,
        push_args=forwarded,
    )


def main(arguments: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if arguments is None else arguments)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0 if argv else 1

    command, rest = argv[0], argv[1:]
    try:
        if command == "plan":
            return _cmd_plan(rest)
        if command == "wake":
            return _cmd_wake(rest)
        if command == "run":
            return _cmd_run(rest)
        if command == "status":
            return _cmd_status(rest)
        if command == "publish":
            return _cmd_publish(rest)
        if command == "push":
            return _cmd_push(rest)
    except (
        GitError,
        ManifestError,
        DeviceGraphError,
        CacheError,
        WakeError,
        GitHubError,
        ScheduleError,
    ) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(f"ci-local: unknown command {command}\n\n{USAGE}", file=sys.stderr)
    return 1
