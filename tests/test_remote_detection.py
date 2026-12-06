"""Tests for GitHub remote auto-detection and `--remote` support."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ci_local.git_ops import GitError, GitRepo, current_platform, parse_github_repo
from conftest import git, make_executable


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("git@github.com:schiffy91/ci-local.git", "schiffy91/ci-local"),
        ("git@github.com:schiffy91/ci-local", "schiffy91/ci-local"),
        ("https://github.com/schiffy91/btrc.git", "schiffy91/btrc"),
        ("https://github.com/schiffy91/btrc/", "schiffy91/btrc"),
        ("ssh://git@github.com/owner/repo.git", "owner/repo"),
        ("git@gitlab.com:owner/repo.git", None),
        ("/Users/me/.cache/hub.git", None),
    ],
)
def test_parse_github_repo(url: str, expected: str | None) -> None:
    assert parse_github_repo(url) == expected


def test_auto_detect_prefers_github_remote_over_origin(
    tmp_path: Path, isolated_env: dict[str, str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", env=isolated_env)
    git(repo, "remote", "add", "origin", "git@github.com:other/fork.git", env=isolated_env)
    git(repo, "remote", "add", "github", "git@github.com:schiffy91/btrc.git", env=isolated_env)

    gr = GitRepo(repo)
    assert gr.detect_github_remote() == ("github", "schiffy91/btrc")
    assert gr.detect_github_remote(preferred="origin") == ("origin", "other/fork")


def test_auto_detect_prefers_github_url_when_origin_is_local_hub(
    tmp_path: Path, isolated_env: dict[str, str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", env=isolated_env)
    git(repo, "remote", "add", "origin", "/tmp/local-hub.git", env=isolated_env)
    git(
        repo,
        "remote",
        "add",
        "upstream",
        "https://github.com/schiffy91/ci-local.git",
        env=isolated_env,
    )

    gr = GitRepo(repo)
    assert gr.detect_github_remote() == ("upstream", "schiffy91/ci-local")


def test_detect_fails_cleanly_when_no_github_remote(
    tmp_path: Path, isolated_env: dict[str, str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", env=isolated_env)
    git(repo, "remote", "add", "origin", "git@codeberg.org:user/proj.git", env=isolated_env)

    gr = GitRepo(repo)
    with pytest.raises(GitError, match="not a GitHub repository"):
        gr.detect_github_remote()
    with pytest.raises(GitError, match="not configured"):
        gr.detect_github_remote(preferred="missing")


def test_cli_push_uses_non_origin_github_remote(
    tmp_path: Path, isolated_env: dict[str, str], run_cli
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    local_hub = tmp_path / "hub.git"
    gh_bare = tmp_path / "gh.git"
    posted = tmp_path / "posted.log"

    make_executable(
        bin_dir / "gh",
        f"""#!/bin/sh
echo "$*" >> "{posted}"
""",
    )
    env = dict(isolated_env)
    env["PATH"] = f"{bin_dir}:{env['PATH']}"

    git(tmp_path, "config", "--global", "user.name", "tester", env=env)
    git(tmp_path, "config", "--global", "user.email", "tester@example.invalid", env=env)
    git(tmp_path, "config", "--global", "init.defaultBranch", "main", env=env)
    git(
        tmp_path,
        "config",
        "--global",
        f"url.{gh_bare}.insteadOf",
        "git@github.com:schiffy91/custom.git",
        env=env,
    )

    git(tmp_path, "init", "-q", "--bare", str(local_hub), env=env)
    git(tmp_path, "init", "-q", "--bare", str(gh_bare), env=env)

    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "-q", env=env)
    git(work, "remote", "add", "origin", str(local_hub), env=env)
    git(work, "remote", "add", "github", "git@github.com:schiffy91/custom.git", env=env)

    here = current_platform()
    (work / "ci").mkdir()
    (work / "ci/local.json").write_text(
        json.dumps({"jobs": {"unit": {"platform": here, "run": "true"}}}) + "\n",
        encoding="utf-8",
    )
    git(work, "add", "ci", env=env)
    git(work, "commit", "-qm", "init", env=env)
    sha = git(work, "rev-parse", "HEAD", env=env)

    run_cli(work, ["run", "unit"], extra_env=env, check=True)
    run_cli(work, ["push", "--remote", "github", "main"], extra_env=env, check=True)

    assert git(gh_bare, "rev-parse", "refs/heads/main", env=env) == sha
    assert git(gh_bare, "for-each-ref", "refs/ci-local", env=env) == ""
    assert git(local_hub, "for-each-ref", env=env) == ""
    assert f"repos/schiffy91/custom/statuses/{sha}" in posted.read_text(encoding="utf-8")
