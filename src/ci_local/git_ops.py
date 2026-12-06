"""Git repository helpers, GitHub remote auto-detection, bundles, and notes."""

from __future__ import annotations

import fnmatch
import json
import platform
import re
import subprocess
from pathlib import Path
from typing import Any

NOTES_REF = "refs/notes/ci-local"

_GITHUB_URL_RE = re.compile(r"(?:github\.com[:/])([^/\s]+/[^/\s]+?)(?:\.git)?/?$")


class GitError(RuntimeError):
    """Raised when a git command or remote resolution fails."""


def current_platform() -> str:
    system = "macos" if platform.system() == "Darwin" else platform.system().lower()
    machine = platform.machine().lower()
    if machine in ("amd64",):
        machine = "x86_64"
    elif machine in ("aarch64",) and system == "macos":
        machine = "arm64"
    return f"{system}-{machine}"


def current_os_arch() -> tuple[str, str]:
    plat = current_platform()
    os_name, _, arch = plat.partition("-")
    return os_name, arch


def parse_github_repo(url: str) -> str | None:
    """Extract `owner/repo` from a GitHub SSH or HTTPS remote URL."""
    url = url.strip()
    if not url:
        return None
    match = _GITHUB_URL_RE.search(url)
    if not match:
        return None
    return match.group(1)


def _match_glob(path: str, pattern: str) -> bool:
    """Match a POSIX relative path against a glob pattern supporting `**`."""
    norm_path = path.lstrip("./")
    norm_pat = pattern.lstrip("./")
    if "**" not in norm_pat:
        return fnmatch.fnmatchcase(norm_path, norm_pat)
    # Convert glob with `**` to a regex anchored at both ends.
    parts = norm_pat.split("/")
    regex_parts: list[str] = []
    for idx, part in enumerate(parts):
        if part == "**":
            if idx == len(parts) - 1:
                regex_parts.append(".*")
            else:
                regex_parts.append("(?:.*/)?")
        else:
            seg = re.escape(part).replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
            if idx < len(parts) - 1 and parts[idx + 1] != "**":
                regex_parts.append(seg + "/")
            elif idx < len(parts) - 1 and parts[idx + 1] == "**":
                regex_parts.append(seg + "/")
            else:
                regex_parts.append(seg)
    pattern_re = "^" + "".join(regex_parts) + "$"
    return re.match(pattern_re, norm_path) is not None


class GitRepo:
    """Operations against a local Git checkout."""

    def __init__(self, cwd: Path | None = None) -> None:
        self._cwd = Path(cwd) if cwd is not None else Path.cwd()
        self._root: Path | None = None

    def run(
        self,
        *arguments: str,
        check: bool = True,
        cwd: Path | None = None,
        stdin_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["git", *arguments],
            cwd=str(cwd or self._cwd),
            input=stdin_text,
            capture_output=True,
            text=True,
        )
        if check and result.returncode != 0:
            raise GitError(f"ci-local: git {' '.join(arguments)}: {result.stderr.strip()}")
        return result

    def output(self, *arguments: str, check: bool = True) -> str:
        return self.run(*arguments, check=check).stdout.strip()

    @property
    def root(self) -> Path:
        if self._root is None:
            self._root = Path(self.output("rev-parse", "--show-toplevel"))
        return self._root

    def common_dir(self) -> Path:
        return Path(self.output("rev-parse", "--path-format=absolute", "--git-common-dir"))

    def head(self) -> str:
        return self.output("rev-parse", "HEAD")

    def tree(self, commit: str = "HEAD") -> str:
        return self.output("rev-parse", f"{commit}^{{tree}}")

    def status_porcelain(self) -> str:
        return self.run("status", "--porcelain").stdout.strip()

    def is_clean(self) -> bool:
        return self.status_porcelain() == ""

    def remotes(self) -> list[str]:
        raw = self.output("remote", check=False)
        return [line.strip() for line in raw.splitlines() if line.strip()]

    def remote_url(self, remote: str) -> str | None:
        # Read raw configured URL before any `insteadOf` rewrite.
        proc = self.run("config", "--get", f"remote.{remote}.url", check=False)
        if proc.returncode != 0:
            return None
        return proc.stdout.strip() or None

    def current_branch_remote(self) -> str | None:
        branch = self.output("symbolic-ref", "--short", "HEAD", check=False)
        if not branch:
            return None
        proc = self.run("config", "--get", f"branch.{branch}.remote", check=False)
        if proc.returncode != 0:
            return None
        return proc.stdout.strip() or None

    def detect_github_remote(self, preferred: str | None = None) -> tuple[str, str]:
        """Return `(remote_name, owner/repo)` for the GitHub remote.

        Precedence:
        1. Explicit `preferred` (`--remote <name>`).
        2. A remote literally named `github` with a `github.com` URL.
        3. Any remote whose URL matches `github.com` (preferring non-`origin`
           tracking/named GitHub remotes, or current branch's tracking remote,
           before falling back to `origin`).
        """
        if preferred:
            url = self.remote_url(preferred)
            if url is None:
                raise GitError(f"ci-local: remote '{preferred}' is not configured")
            slug = parse_github_repo(url)
            if not slug:
                raise GitError(f"ci-local: {preferred} is not a GitHub repository")
            return preferred, slug

        configured = self.remotes()
        if not configured:
            raise GitError("ci-local: no git remotes are configured")

        github_matches: dict[str, str] = {}
        for name in configured:
            url = self.remote_url(name)
            if url:
                slug = parse_github_repo(url)
                if slug:
                    github_matches[name] = slug

        if "github" in github_matches:
            return "github", github_matches["github"]

        branch_remote = self.current_branch_remote()
        if branch_remote and branch_remote in github_matches:
            return branch_remote, github_matches[branch_remote]

        non_origin = sorted(r for r in github_matches if r != "origin")
        if non_origin:
            chosen = non_origin[0]
            return chosen, github_matches[chosen]

        if "origin" in github_matches:
            return "origin", github_matches["origin"]

        if "origin" in configured:
            raise GitError("ci-local: origin is not a GitHub repository")
        raise GitError(
            "ci-local: no GitHub remote found "
            f"(checked: {', '.join(configured)}); pass --remote <name>"
        )

    def tracked_tree_entries(self, commit: str = "HEAD") -> list[tuple[str, str, str]]:
        """Return sorted `(path, mode, blob_sha)` for every file in `commit`."""
        proc = self.run("ls-tree", "-r", "--full-tree", commit)
        entries: list[tuple[str, str, str]] = []
        for line in proc.stdout.splitlines():
            if not line or "\t" not in line:
                continue
            meta, path = line.split("\t", 1)
            parts = meta.split()
            if len(parts) >= 3:
                entries.append((path, parts[0], parts[2]))
        entries.sort(key=lambda item: item[0])
        return entries

    def scoped_tree_entries(
        self,
        patterns: tuple[str, ...] | list[str],
        commit: str = "HEAD",
        always_include: tuple[str, ...] | list[str] = (),
    ) -> list[tuple[str, str, str]]:
        """Return sorted `(path, mode, blob_sha)` matching any glob in `patterns`."""
        all_entries = self.tracked_tree_entries(commit)
        required = {p.lstrip("./") for p in always_include if p}
        matched: list[tuple[str, str, str]] = []
        for entry in all_entries:
            path = entry[0]
            if path in required or any(_match_glob(path, pat) for pat in patterns):
                matched.append(entry)
        return matched

    def commits_with_tree(self, tree_hash: str) -> list[str]:
        """Return commit SHAs across all local refs that have `tree_hash`."""
        proc = self.run("log", "--all", "--format=%H %T", check=False)
        if proc.returncode != 0:
            return []
        commits: list[str] = []
        seen: set[str] = set()
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1] == tree_hash and parts[0] not in seen:
                seen.add(parts[0])
                commits.append(parts[0])
        return commits

    def create_bundle(self, commit: str, dest: Path) -> Path:
        """Create a self-contained git bundle containing `commit`."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Bundle a temporary ref or HEAD if commit == HEAD so single-commit repos work cleanly.
        ref_spec = "HEAD" if commit == self.head() else commit
        self.run("bundle", "create", str(dest), ref_spec)
        return dest

    def read_notes(self, commit: str, notes_ref: str = NOTES_REF) -> list[dict[str, Any]]:
        """Read receipt records stored in `refs/notes/ci-local` for `commit`."""
        proc = self.run("notes", f"--ref={notes_ref}", "show", commit, check=False)
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        raw = proc.stdout.strip()
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            records: list[dict[str, Any]] = []
            for line in raw.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                    if isinstance(item, dict):
                        records.append(item)
                except json.JSONDecodeError:
                    continue
            return records
        if isinstance(parsed, dict) and isinstance(parsed.get("receipts"), list):
            return [r for r in parsed["receipts"] if isinstance(r, dict)]
        if isinstance(parsed, dict):
            return [parsed]
        if isinstance(parsed, list):
            return [r for r in parsed if isinstance(r, dict)]
        return []

    def upsert_note(
        self,
        commit: str,
        receipt: dict[str, Any],
        notes_ref: str = NOTES_REF,
    ) -> None:
        """Merge a receipt into `refs/notes/ci-local` for `commit`."""
        existing = self.read_notes(commit, notes_ref=notes_ref)
        key = (receipt.get("context"), receipt.get("input_hash"))
        merged: list[dict[str, Any]] = [
            item for item in existing if (item.get("context"), item.get("input_hash")) != key
        ]
        merged.append(receipt)
        merged.sort(key=lambda r: (str(r.get("context", "")), str(r.get("job", ""))))
        payload = json.dumps({"schema": 2, "receipts": merged}, indent=2) + "\n"
        self.run(
            "notes",
            f"--ref={notes_ref}",
            "add",
            "-f",
            "-F",
            "-",
            commit,
            stdin_text=payload,
        )

    def sync_notes(
        self,
        remote: str,
        *,
        push: bool = False,
        notes_ref: str = NOTES_REF,
    ) -> bool:
        """Fetch (and optionally push) `refs/notes/ci-local` with `remote`."""
        fetched = self.run("fetch", "--quiet", remote, f"{notes_ref}:{notes_ref}", check=False)
        if not push:
            return fetched.returncode == 0
        pushed = self.run("push", "--quiet", remote, f"{notes_ref}:{notes_ref}", check=False)
        return pushed.returncode == 0
