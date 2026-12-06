"""GitHub commit status publishing, retraction, querying, and holding-ref push."""

from __future__ import annotations

import json
import subprocess
import time
from typing import Any

from ci_local.dedupe import ReceiptStore
from ci_local.git_ops import GitRepo


class GitHubError(RuntimeError):
    """Raised when `gh api` fails during publish or retract."""


def post_status(
    repo: str,
    commit: str,
    context: str,
    state: str,
    description: str,
) -> None:
    """Post a single commit status via `gh api` using the exact legacy contract."""
    command = [
        "gh",
        "api",
        "--method",
        "POST",
        f"repos/{repo}/statuses/{commit}",
        "-f",
        f"state={state}",
        "-f",
        f"context={context}",
        "-f",
        f"description={description[:140]}",
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise GitHubError(f"ci-local: could not post {context}: {result.stderr.strip()}")


def query_passed_statuses(
    repo: str,
    commit: str,
    *,
    owner: str | None = None,
) -> set[str]:
    """Query GitHub for owner-authored passing `local/*` statuses on `commit`.

    Fails soft (returns empty set) when offline or `gh` is unavailable so local
    planning and execution never block on GitHub API reachability.
    """
    command = [
        "gh",
        "api",
        f"repos/{repo}/commits/{commit}/statuses?per_page=100",
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return set()
    if result.returncode != 0 or not result.stdout.strip():
        return set()
    try:
        statuses = json.loads(result.stdout)
    except json.JSONDecodeError:
        return set()
    if not isinstance(statuses, list):
        return set()

    expected_owner = owner or (repo.split("/", 1)[0] if "/" in repo else "")
    latest_by_context: dict[str, tuple[str, str]] = {}
    for item in statuses:
        if not isinstance(item, dict):
            continue
        context = str(item.get("context", ""))
        if not context.startswith("local/"):
            continue
        creator = item.get("creator")
        login = str(creator.get("login", "")) if isinstance(creator, dict) else ""
        if expected_owner and login and login != expected_owner:
            continue
        created_at = str(item.get("created_at", ""))
        state = str(item.get("state", ""))
        prev = latest_by_context.get(context)
        if prev is None or created_at >= prev[0]:
            latest_by_context[context] = (created_at, state)

    return {ctx for ctx, (_, state) in latest_by_context.items() if state == "success"}


def publish_commit(
    *,
    store: ReceiptStore,
    repo_slug: str,
    commit: str,
    tree_hash: str,
) -> list[dict[str, Any]]:
    """Publish all recorded `local/<platform>/<job>` receipts for `commit`."""
    entries = store.list_for_commit(commit, tree_hash, include_notes=True)
    published_entries: list[dict[str, Any]] = []
    for entry in entries:
        minutes = max(1, round(int(entry.get("seconds", 0)) / 60))
        cold_tag = " (cold)" if entry.get("cache_mode") == "none" else ""
        description = f"passed on {entry['host']} in {minutes} min{cold_tag}"
        post_status(repo_slug, commit, entry["context"], "success", description)
        published = dict(entry.get("published", {}))
        published[commit] = int(time.time())
        updated = dict(entry)
        updated["published"] = published
        store.update_tree_receipt(tree_hash, str(entry["job"]), updated)
        published_entries.append(updated)
        print(f"ci-local: posted {entry['context']}", flush=True)
    return published_entries


def retract_published(
    *,
    repo_slug: str,
    earlier: dict[str, Any],
    host_name: str,
) -> None:
    """Post `failure` on every commit where a now-failing job had been published."""
    for published_commit in earlier.get("published", {}):
        post_status(
            repo_slug,
            published_commit,
            str(earlier["context"]),
            "failure",
            f"failed on {host_name} after an earlier local pass",
        )


def _infer_remote_from_push_args(git_repo: GitRepo, push_args: list[str]) -> str | None:
    remotes = set(git_repo.remotes())
    for arg in push_args:
        if arg.startswith("-"):
            continue
        if arg in remotes:
            return arg
        break
    return None


def push_commit(
    *,
    git_repo: GitRepo,
    store: ReceiptStore,
    preferred_remote: str | None,
    push_args: list[str],
) -> int:
    """Push holding ref `refs/ci-local/<sha>`, publish all statuses, clean up, then `git push`."""
    commit = git_repo.head()
    tree_hash = git_repo.tree(commit)
    entries = store.list_for_commit(commit, tree_hash, include_notes=True)

    arg_remote = _infer_remote_from_push_args(git_repo, push_args)
    remote_hint = preferred_remote or arg_remote

    if not entries:
        print(
            f"ci-local: nothing is recorded for {commit[:12]}; pushing as it is",
            flush=True,
        )
        final_args = list(push_args)
        if preferred_remote and arg_remote is None:
            final_args.insert(0, preferred_remote)
        return subprocess.run(["git", "push", *final_args], cwd=str(git_repo.root)).returncode

    remote_name, repo_slug = git_repo.detect_github_remote(preferred=remote_hint)
    held = f"refs/ci-local/{commit}"
    git_repo.run("push", "--quiet", remote_name, f"{commit}:{held}")
    try:
        publish_commit(
            store=store,
            repo_slug=repo_slug,
            commit=commit,
            tree_hash=tree_hash,
        )
    finally:
        git_repo.run("push", "--quiet", remote_name, f":{held}", check=False)

    final_args = list(push_args)
    if arg_remote is None and (preferred_remote or remote_name != "origin"):
        # Insert resolved remote before positional refspecs while preserving flags.
        flags = [a for a in final_args if a.startswith("-")]
        positionals = [a for a in final_args if not a.startswith("-")]
        final_args = [*flags, remote_name, *positionals]
    return subprocess.run(["git", "push", *final_args], cwd=str(git_repo.root)).returncode
