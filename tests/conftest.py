"""Shared pytest fixtures for ci-local tests."""

from __future__ import annotations

import os
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_ENTRYPOINT = REPO_ROOT / "ci-local.py"


def make_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def make_python_executable(path: Path, body: str) -> Path:
    """Create an executable Python stub that does not depend on `/usr/bin/env`."""
    script = path.with_name(f".{path.name}.py")
    script.write_text(body, encoding="utf-8")
    return make_executable(
        path,
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n',
    )


def git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    merged_env = dict(os.environ)
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=merged_env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


@pytest.fixture
def isolated_env(tmp_path: Path) -> dict[str, str]:
    """Environment isolated from host ~/.cache, ~/.config, and /etc/ci-local."""
    home = tmp_path / "home"
    cache_dir = tmp_path / "ci-local-cache"
    home.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["CI_LOCAL_CACHE_DIR"] = str(cache_dir)
    env["CI_LOCAL_DEVICES"] = "none"
    env.pop("CI_LOCAL_RECEIPTS_DIR", None)
    env.pop("CI_LOCAL_LEASES_DIR", None)
    env["GIT_CONFIG_GLOBAL"] = str(home / ".gitconfig")
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


@pytest.fixture
def run_cli(isolated_env: dict[str, str]):
    def _run(
        cwd: Path,
        args: list[str],
        *,
        extra_env: dict[str, str] | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(isolated_env)
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(
            [sys.executable, "-P", str(CLI_ENTRYPOINT), *args],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
        )
        if check and proc.returncode != 0:
            raise AssertionError(
                f"ci-local {' '.join(args)} failed (exit {proc.returncode})\n"
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )
        return proc

    return _run


@pytest.fixture
def git_repo_env(tmp_path: Path, isolated_env: dict[str, str]) -> dict[str, Any]:
    """Create a fresh git repository with a bare remote and a fake `gh` CLI."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    origin = tmp_path / "origin.git"
    posted = tmp_path / "posted.log"
    gh_responses = tmp_path / "gh_statuses.json"
    gh_responses.write_text("[]\n", encoding="utf-8")

    make_executable(
        bin_dir / "gh",
        f"""#!/bin/sh
if [ "$1" = "api" ] && [ "$2" = "--method" ] && [ "$3" = "POST" ]; then
  commit=$(echo "$4" | sed 's|.*/||')
  git --git-dir "{origin}" rev-parse -q --verify "refs/ci-local/$commit" >/dev/null 2>&1 && held=held || held=absent
  git --git-dir "{origin}" rev-parse -q --verify refs/heads/main >/dev/null 2>&1 && branch=$(git --git-dir "{origin}" rev-parse refs/heads/main) || branch=none
  echo "$* | $held | $branch" >> "{posted}"
  exit 0
fi
if [ "$1" = "api" ]; then
  cat "{gh_responses}"
  exit 0
fi
exit 1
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
        f"url.{origin}.insteadOf",
        "git@github.com:owner/project.git",
        env=env,
    )

    git(tmp_path, "init", "-q", "--bare", str(origin), env=env)
    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "-q", env=env)
    git(work, "remote", "add", "origin", "git@github.com:owner/project.git", env=env)

    return {
        "work": work,
        "origin": origin,
        "posted": posted,
        "gh_responses": gh_responses,
        "bin_dir": bin_dir,
        "env": env,
    }
