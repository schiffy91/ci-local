"""Three-layer deduplication: content-addressed digest, shared receipts, and in-flight leases."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import socket
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ci_local.caches import CacheAttachments, default_cache_root
from ci_local.devices import DeviceNode
from ci_local.git_ops import NOTES_REF, GitRepo
from ci_local.manifest import JobSpec, Manifest


def sanitize_job_filename(job_name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", job_name) + ".json"


def compute_input_digest(
    *,
    manifest: Manifest,
    job: JobSpec,
    node: DeviceNode,
    tree_hash: str,
    attachments: CacheAttachments,
    git_repo: GitRepo | None = None,
    commit: str = "HEAD",
    env: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Return `(sha256_hex, inputs_mode)` for a job execution."""
    active_env = os.environ if env is None else env
    allowlisted_env = {key: str(active_env.get(key, "")) for key in sorted(job.env_allowlist)}

    if job.inputs and git_repo is not None:
        manifest_rel = manifest.relative_path(git_repo.root)
        scoped = git_repo.scoped_tree_entries(
            job.inputs,
            commit=commit,
            always_include=(manifest_rel,),
        )
        source_payload: dict[str, Any] = {
            "mode": "scoped",
            "patterns": list(job.inputs),
            "files": [[path, mode, sha] for path, mode, sha in scoped],
        }
        inputs_mode = "scoped"
    else:
        source_payload = {
            "mode": "full-tree",
            "tree": tree_hash,
        }
        inputs_mode = "full-tree"

    vm_checkpoint_digest = ""
    if node.kind == "svm":
        vm_checkpoint_digest = node.checkpoint_digest or job.checkpoint or node.checkpoint

    container_image_digest = ""
    if node.kind == "podman":
        container_image_digest = node.image_digest or node.image

    payload = {
        "source": source_payload,
        "job": job.name,
        "run": job.run,
        "env": allowlisted_env,
        "profile": job.capability_profile(),
        "platform": job.effective_platform(node.platform_label()),
        "vm_image": job.vm_image or node.vm_image,
        "vm_checkpoint_digest": vm_checkpoint_digest,
        "container_image_digest": container_image_digest,
        "cache_mode": attachments.cache_mode,
        "caches": [
            [c.spec.name, c.spec.scope, c.resolved_key, c.spec.url] for c in attachments.caches
        ],
        "max_ui_waivers": job.max_ui_waivers,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest(), inputs_mode


@dataclass(frozen=True)
class DedupeHit:
    source: str  # "repo-tree" | "shared-index" | "git-notes" | "github-status"
    receipt: dict[str, Any]


class ReceiptStore:
    """Reads and writes pass receipts across repo tree dir, shared index, git notes, and GitHub."""

    def __init__(
        self,
        git_repo: GitRepo,
        *,
        shared_root: Path | None = None,
    ) -> None:
        self.git_repo = git_repo
        if shared_root is not None:
            self.shared_root = shared_root
        else:
            env_dir = os.environ.get("CI_LOCAL_RECEIPTS_DIR", "").strip()
            self.shared_root = (
                Path(env_dir).expanduser() if env_dir else (default_cache_root() / "receipts")
            )

    def tree_dir(self, tree_hash: str) -> Path:
        return self.git_repo.common_dir() / "ci-local" / "trees" / tree_hash

    def tree_receipt_path(self, tree_hash: str, job_name: str) -> Path:
        return self.tree_dir(tree_hash) / sanitize_job_filename(job_name)

    def shared_receipt_path(self, input_hash: str) -> Path:
        return self.shared_root / f"{input_hash}.json"

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    @staticmethod
    def _write_json_atomic(path: Path, doc: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)

    def read_tree_receipts(self, tree_hash: str) -> list[dict[str, Any]]:
        folder = self.tree_dir(tree_hash)
        if not folder.is_dir():
            return []
        entries: list[dict[str, Any]] = []
        for path in sorted(folder.glob("*.json")):
            doc = self._read_json(path)
            if doc is not None:
                entries.append(doc)
        return entries

    def read_notes_receipts(
        self, commit: str, tree_hash: str, notes_ref: str = NOTES_REF
    ) -> list[dict[str, Any]]:
        commits = [commit]
        for other in self.git_repo.commits_with_tree(tree_hash):
            if other not in commits:
                commits.append(other)
        found: list[dict[str, Any]] = []
        seen: set[tuple[Any, Any]] = set()
        for sha in commits:
            for item in self.git_repo.read_notes(sha, notes_ref=notes_ref):
                key = (item.get("context"), item.get("input_hash"))
                if key not in seen:
                    seen.add(key)
                    found.append(item)
        return found

    def list_for_commit(
        self,
        commit: str,
        tree_hash: str,
        *,
        include_notes: bool = True,
    ) -> list[dict[str, Any]]:
        """List receipts recorded for `tree_hash`, merging cross-device git notes."""
        by_context: dict[str, dict[str, Any]] = {}
        for entry in self.read_tree_receipts(tree_hash):
            ctx = str(entry.get("context", entry.get("job", "")))
            by_context[ctx] = entry
        if include_notes:
            for entry in self.read_notes_receipts(commit, tree_hash):
                if entry.get("status", "passed") != "passed":
                    continue
                ctx = str(entry.get("context", entry.get("job", "")))
                if ctx and ctx not in by_context:
                    normalized = dict(entry)
                    normalized.setdefault("published", {})
                    by_context[ctx] = normalized
        return [by_context[k] for k in sorted(by_context)]

    def lookup_dedupe(
        self,
        *,
        commit: str,
        tree_hash: str,
        job: JobSpec,
        resolved_platform: str,
        input_hash: str,
        inputs_mode: str,
        cache_mode: str,
        github_query_fn: Callable[[str], set[str]] | None = None,
    ) -> DedupeHit | None:
        """Check repo tree, shared index, git notes, and optional GitHub statuses."""
        profile = job.capability_profile()
        context = job.context_for(resolved_platform)

        # 1. Repo-local tree receipt
        local_doc = self._read_json(self.tree_receipt_path(tree_hash, job.name))
        if local_doc and self._receipt_matches(
            local_doc,
            input_hash=input_hash,
            profile=profile,
            tree_hash=tree_hash,
            run=job.run,
            context=context,
            inputs_mode=inputs_mode,
            cache_mode=cache_mode,
        ):
            return DedupeHit(source="repo-tree", receipt=local_doc)

        # 2. Shared content-addressed receipt index (`~/.cache/ci-local/receipts/`)
        shared_doc = self._read_json(self.shared_receipt_path(input_hash))
        if shared_doc and (
            shared_doc.get("status", "passed") == "passed"
            and shared_doc.get("input_hash") == input_hash
            and shared_doc.get("profile") == profile
        ):
            return DedupeHit(source="shared-index", receipt=shared_doc)

        # 3. Git notes (`refs/notes/ci-local`) on HEAD or same-tree commits
        for note in self.read_notes_receipts(commit, tree_hash):
            if self._receipt_matches(
                note,
                input_hash=input_hash,
                profile=profile,
                tree_hash=tree_hash,
                run=job.run,
                context=context,
                inputs_mode=inputs_mode,
                cache_mode=cache_mode,
            ):
                return DedupeHit(source="git-notes", receipt=note)

        # 4. GitHub commit statuses on matching tree hash (full-tree strict only)
        if github_query_fn is not None and inputs_mode == "full-tree":
            commits = [commit]
            for other in self.git_repo.commits_with_tree(tree_hash):
                if other not in commits:
                    commits.append(other)
            for sha in commits:
                passed_contexts = github_query_fn(sha)
                if context in passed_contexts:
                    synthetic = {
                        "status": "passed",
                        "commit": sha,
                        "tree": tree_hash,
                        "job": job.name,
                        "platform": resolved_platform,
                        "context": context,
                        "host": "github",
                        "run": job.run,
                        "finished": int(time.time()),
                        "seconds": 0,
                        "published": {sha: int(time.time())},
                        "input_hash": input_hash,
                        "inputs_mode": inputs_mode,
                        "profile": profile,
                        "cache_mode": cache_mode,
                        "dedupe_source": "github-status",
                    }
                    return DedupeHit(source="github-status", receipt=synthetic)

        return None

    @staticmethod
    def _receipt_matches(
        doc: dict[str, Any],
        *,
        input_hash: str,
        profile: str,
        tree_hash: str,
        run: str,
        context: str,
        inputs_mode: str,
        cache_mode: str,
    ) -> bool:
        if doc.get("status", "passed") != "passed":
            return False
        if "input_hash" in doc:
            return doc.get("input_hash") == input_hash and doc.get("profile", profile) == profile
        # Legacy receipt created without `input_hash`
        return (
            inputs_mode == "full-tree"
            and cache_mode == "default"
            and doc.get("tree") == tree_hash
            and doc.get("run") == run
            and doc.get("context") == context
        )

    def record_pass(
        self,
        *,
        commit: str,
        tree_hash: str,
        job: JobSpec,
        resolved_platform: str,
        node_name: str,
        host_name: str,
        seconds: int,
        input_hash: str,
        inputs_mode: str,
        attachments: CacheAttachments,
        write_note: bool = False,
        dedupe_source: str = "",
        original_commit: str = "",
    ) -> dict[str, Any]:
        """Record a pass receipt in repo tree dir, shared index, and optionally git notes."""
        tree_path = self.tree_receipt_path(tree_hash, job.name)
        earlier = self._read_json(tree_path) or {}
        entry: dict[str, Any] = {
            "status": "passed",
            "commit": original_commit or commit,
            "tree": tree_hash,
            "job": job.name,
            "platform": resolved_platform,
            "context": job.context_for(resolved_platform),
            "host": host_name,
            "node": node_name,
            "run": job.run,
            "finished": int(time.time()),
            "seconds": earlier.get("seconds", seconds),
            "published": earlier.get("published", {}),
            "input_hash": input_hash,
            "inputs_mode": inputs_mode,
            "profile": job.capability_profile(),
            "cache_mode": attachments.cache_mode,
            "caches": [c.spec.name for c in attachments.caches],
        }
        if dedupe_source:
            entry["dedupe_source"] = dedupe_source

        self._write_json_atomic(tree_path, entry)
        self._write_json_atomic(self.shared_receipt_path(input_hash), entry)

        if write_note:
            self.git_repo.upsert_note(commit, entry)
        return entry

    def materialize_dedupe_hit(
        self,
        *,
        hit: DedupeHit,
        commit: str,
        tree_hash: str,
        job: JobSpec,
        resolved_platform: str,
        input_hash: str,
        inputs_mode: str,
        attachments: CacheAttachments,
    ) -> dict[str, Any]:
        """Copy a cross-host/shared dedupe hit into this repo's tree receipts for `status`/`push`."""
        src = hit.receipt
        tree_path = self.tree_receipt_path(tree_hash, job.name)
        earlier = self._read_json(tree_path) or {}
        published = dict(src.get("published", {}))
        published.update(earlier.get("published", {}))
        entry = {
            "status": "passed",
            "commit": str(src.get("commit", commit)),
            "tree": tree_hash,
            "job": job.name,
            "platform": str(src.get("platform", resolved_platform)),
            "context": job.context_for(resolved_platform),
            "host": str(src.get("host", socket.gethostname())),
            "node": str(src.get("node", src.get("host", socket.gethostname()))),
            "run": job.run,
            "finished": int(src.get("finished", int(time.time()))),
            "seconds": int(earlier.get("seconds", src.get("seconds", 0))),
            "published": published,
            "input_hash": input_hash,
            "inputs_mode": inputs_mode,
            "profile": job.capability_profile(),
            "cache_mode": attachments.cache_mode,
            "caches": [c.spec.name for c in attachments.caches],
            "dedupe_source": hit.source,
        }
        self._write_json_atomic(tree_path, entry)
        return entry

    def update_tree_receipt(self, tree_hash: str, job_name: str, entry: dict[str, Any]) -> None:
        self._write_json_atomic(self.tree_receipt_path(tree_hash, job_name), entry)

    def forget(
        self,
        tree_hash: str,
        job_name: str,
        input_hash: str = "",
    ) -> dict[str, Any]:
        """Remove a receipt after failure and return any prior entry for status retraction."""
        tree_path = self.tree_receipt_path(tree_hash, job_name)
        earlier = self._read_json(tree_path) or {}
        tree_path.unlink(missing_ok=True)
        digest = input_hash or str(earlier.get("input_hash", ""))
        if digest:
            self.shared_receipt_path(digest).unlink(missing_ok=True)
        return earlier


@dataclass
class LeaseResult:
    attached: bool
    exit_code: int | None
    log_path: Path
    owner_pid: int | None = None


class InFlightLease:
    """Cross-process atomic lockfile lease per `(input_hash, profile)`.

    A second concurrent invocation for the same digest attaches to the primary
    run's live log stream and awaits its exit code instead of duplicating work.
    """

    def __init__(
        self,
        *,
        input_hash: str,
        profile: str,
        job_name: str,
        leases_dir: Path | None = None,
    ) -> None:
        if leases_dir is not None:
            self.leases_dir = leases_dir
        else:
            env_dir = os.environ.get("CI_LOCAL_LEASES_DIR", "").strip()
            self.leases_dir = (
                Path(env_dir).expanduser() if env_dir else (default_cache_root() / "leases")
            )
        self.input_hash = input_hash
        self.profile = profile
        self.job_name = job_name
        self.key = hashlib.sha256(f"{input_hash}|{profile}".encode()).hexdigest()[:24]
        self.lock_path = self.leases_dir / f"{self.key}.lock"
        self.meta_path = self.leases_dir / f"{self.key}.meta.json"
        self.log_path = self.leases_dir / f"{self.key}.log"
        self._fd: int | None = None

    def _write_meta(self, doc: dict[str, Any]) -> None:
        self.leases_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.meta_path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.meta_path)

    def _read_meta(self) -> dict[str, Any] | None:
        if not self.meta_path.is_file():
            return None
        try:
            data = json.loads(self.meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _try_lock(self, fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    def acquire_or_follow(
        self,
        *,
        on_output: Callable[[str], None] | None = None,
        poll_interval_s: float = 0.05,
    ) -> LeaseResult:
        """Acquire ownership or attach to an existing in-flight holder.

        Returns `LeaseResult(attached=False, exit_code=None, ...)` when this
        process owns the lease and must execute the job (then call `finish`).
        Returns `LeaseResult(attached=True, exit_code=code, ...)` when another
        process completed the job while we streamed its live log.
        """
        self.leases_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o644)

        if self._try_lock(fd):
            self._fd = fd
            self._initialize_owner_files()
            return LeaseResult(
                attached=False,
                exit_code=None,
                log_path=self.log_path,
                owner_pid=os.getpid(),
            )

        # Another process holds the lease: wait briefly for meta, then tail log live.
        writer = on_output or (lambda text: (sys.stdout.write(text), sys.stdout.flush()))
        meta: dict[str, Any] | None = None
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            meta = self._read_meta()
            if meta is not None and meta.get("status") in ("running", "done"):
                break
            time.sleep(0.02)

        owner_pid = int(meta["pid"]) if meta and "pid" in meta else None
        log_path = Path(meta["log_path"]) if meta and "log_path" in meta else self.log_path
        writer(
            f"ci-local: {self.job_name}: attaching to in-flight run "
            f"(pid {owner_pid}, log {log_path})\n"
        )

        offset = 0
        while True:
            offset = self._drain_log(log_path, offset, writer)
            if self._try_lock(fd):
                # Lock acquired: previous holder finished or crashed.
                offset = self._drain_log(log_path, offset, writer)
                final_meta = self._read_meta() or {}
                if final_meta.get("status") == "done" and "exit_code" in final_meta:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
                    return LeaseResult(
                        attached=True,
                        exit_code=int(final_meta["exit_code"]),
                        log_path=log_path,
                        owner_pid=owner_pid,
                    )
                # Previous holder crashed before recording completion: take ownership!
                self._fd = fd
                self._initialize_owner_files()
                return LeaseResult(
                    attached=False,
                    exit_code=None,
                    log_path=self.log_path,
                    owner_pid=os.getpid(),
                )
            time.sleep(poll_interval_s)

    def _initialize_owner_files(self) -> None:
        self.log_path.write_text("", encoding="utf-8")
        self._write_meta(
            {
                "status": "running",
                "pid": os.getpid(),
                "host": socket.gethostname(),
                "job": self.job_name,
                "input_hash": self.input_hash,
                "profile": self.profile,
                "log_path": str(self.log_path),
                "started": int(time.time()),
            }
        )

    @staticmethod
    def _drain_log(log_path: Path, offset: int, writer: Callable[[str], None]) -> int:
        if not log_path.is_file():
            return offset
        try:
            with log_path.open("r", encoding="utf-8", errors="replace") as handle:
                handle.seek(offset)
                chunk = handle.read()
                if chunk:
                    writer(chunk)
                    return handle.tell()
        except OSError:
            pass
        return offset

    def finish(self, exit_code: int) -> None:
        """Mark completion and release the exclusive lock."""
        if self._fd is None:
            return
        try:
            self._write_meta(
                {
                    "status": "done",
                    "exit_code": int(exit_code),
                    "pid": os.getpid(),
                    "host": socket.gethostname(),
                    "job": self.job_name,
                    "input_hash": self.input_hash,
                    "profile": self.profile,
                    "log_path": str(self.log_path),
                    "finished": int(time.time()),
                }
            )
        finally:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None
