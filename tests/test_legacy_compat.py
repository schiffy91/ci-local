"""Backwards-compatibility tests for legacy `local.json` and schema-2 coexistence."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ci_local.git_ops import current_platform
from ci_local.manifest import discover_manifest, load_fleet_toml
from conftest import git


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def test_legacy_full_lifecycle(git_repo_env: dict[str, Any], run_cli, tmp_path: Path) -> None:
    work: Path = git_repo_env["work"]
    origin: Path = git_repo_env["origin"]
    posted: Path = git_repo_env["posted"]
    env: dict[str, str] = git_repo_env["env"]
    here = current_platform()
    flag = tmp_path / "flag"
    once = tmp_path / "once"
    met1 = tmp_path / "met1"
    met2 = tmp_path / "met2"

    _write_json(
        work / "ci/local.json",
        {
            "jobs": {
                "passes": {"platform": here, "run": "true"},
                "fails": {"platform": here, "run": "false"},
                "elsewhere": {"platform": "another-platform", "run": "true"},
                "litters": {"platform": here, "run": "touch stray"},
                "after": {"platform": here, "run": "true"},
                "turns": {"platform": here, "run": f"test ! -e {flag}"},
                "slow": {
                    "platform": here,
                    "run": f"test -e {once} || {{ touch {once}; sleep 2; }}",
                },
                "meets": {
                    "platform": here,
                    "light": True,
                    "run": f"touch {met1}; for i in $(seq 100); do test -e {met2} && exit 0; sleep 0.05; done; exit 1",
                },
                "met": {
                    "platform": here,
                    "light": True,
                    "run": f"touch {met2}; for i in $(seq 100); do test -e {met1} && exit 0; sleep 0.05; done; exit 1",
                },
            }
        },
    )
    git(work, "add", "ci", env=env)
    git(work, "commit", "-qm", "first", env=env)
    first = git(work, "rev-parse", "HEAD", env=env)
    tree = git(work, "rev-parse", "HEAD^{tree}", env=env)
    passes_dir = work / ".git/ci-local/trees" / tree

    # Dirty tree refusal
    (work / "extra").write_text("x", encoding="utf-8")
    res = run_cli(work, ["run", "passes"], extra_env=env)
    assert res.returncode != 0
    assert "commit or remove them first" in res.stderr
    (work / "extra").unlink()

    # Pass, fail, wrong platform
    run_cli(work, ["run", "passes", "turns"], extra_env=env, check=True)
    assert (passes_dir / "passes.json").is_file()
    assert (passes_dir / "turns.json").is_file()

    res = run_cli(work, ["run", "fails"], extra_env=env)
    assert res.returncode != 0
    assert not (passes_dir / "fails.json").exists()

    res = run_cli(work, ["run", "elsewhere"], extra_env=env)
    assert res.returncode != 0
    assert "would not stand in for it" in res.stderr

    # Littering job names stray file and subsequent job still runs unrecorded
    res = run_cli(work, ["run", "litters", "after"], extra_env=env)
    assert res.returncode != 0
    assert "litters left the tree changed" in res.stderr
    assert "?? stray" in res.stderr
    assert "after passed, but litters had left the tree changed before it ran" in res.stdout
    assert not (passes_dir / "litters.json").exists()
    assert not (passes_dir / "after.json").exists()
    (work / "stray").unlink()

    # Timing preserves first run's seconds
    r1 = run_cli(work, ["run", "slow"], extra_env=env, check=True)
    assert "slow passed in " in r1.stdout
    r2 = run_cli(work, ["run", "slow"], extra_env=env, check=True)
    assert "(first run:" in r2.stdout
    slow_doc = json.loads((passes_dir / "slow.json").read_text(encoding="utf-8"))
    assert slow_doc["seconds"] >= 2
    (passes_dir / "slow.json").unlink()

    # Adjacent light jobs run simultaneously
    run_cli(work, ["run", "meets", "met"], extra_env=env, check=True)
    assert (passes_dir / "meets.json").is_file()
    assert (passes_dir / "met.json").is_file()
    (passes_dir / "meets.json").unlink()
    (passes_dir / "met.json").unlink()

    # Status and push with holding ref
    st = run_cli(work, ["status"], extra_env=env, check=True)
    assert f"local/{here}/passes" in st.stdout
    assert "not published" in st.stdout

    run_cli(work, ["push", "-q", "origin", "main"], extra_env=env, check=True)
    assert git(origin, "rev-parse", "refs/heads/main", env=env) == first
    assert git(origin, "for-each-ref", "refs/ci-local", env=env) == ""
    lines = posted.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert any(
        f"repos/owner/project/statuses/{first} -f state=success -f context=local/{here}/passes"
        in line
        and "| held | none" in line
        for line in lines
    )

    # Reworded commit inherits passes
    git(work, "commit", "-q", "--amend", "-m", "first, reworded", env=env)
    reworded = git(work, "rev-parse", "HEAD", env=env)
    assert reworded != first
    st2 = run_cli(work, ["status"], extra_env=env, check=True)
    assert f"(run on {first[:12]}, the same files)" in st2.stdout
    git(work, "checkout", "-q", "-b", "reworded", env=env)
    run_cli(work, ["push", "-q", "origin", "reworded"], extra_env=env, check=True)
    lines = posted.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    git(work, "checkout", "-q", "main", env=env)
    git(work, "reset", "-q", "--hard", first, env=env)
    git(work, "branch", "-q", "-D", "reworded", env=env)

    # Turning job retracts pass on both commits
    flag.write_text("fail", encoding="utf-8")
    res = run_cli(work, ["run", "turns"], extra_env=env)
    assert res.returncode != 0
    assert not (passes_dir / "turns.json").exists()
    posted_text = posted.read_text(encoding="utf-8")
    assert f"statuses/{first} -f state=failure -f context=local/{here}/turns" in posted_text
    assert f"statuses/{reworded} -f state=failure -f context=local/{here}/turns" in posted_text


def test_manifest_precedence_and_fleet_coexistence(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    here = current_platform()

    # Primary .github/ci/local.json beats ci/local.json
    _write_json(
        repo / ".github/ci/local.json", {"jobs": {"primary": {"platform": here, "run": "true"}}}
    )
    _write_json(repo / "ci/local.json", {"jobs": {"fallback": {"platform": here, "run": "true"}}})
    m = discover_manifest(repo)
    assert m.schema == 1
    assert "primary" in m.jobs
    assert "fallback" not in m.jobs

    # Adding .github/ci/fleet.toml selects schema 2 by default, but explicit legacy job names still work
    (repo / ".github/ci/fleet.toml").write_text(
        """schema = 2
repo = "schiffy91/demo"

[jobs.fleet-job]
run = "true"
requires = { os = "linux", arch = "x86_64", isolation = "sandbox" }
resources = { cpus = 4, ram_gib = 8, timeout_min = 10 }
max_ui_waivers = 0
""",
        encoding="utf-8",
    )
    m_fleet = discover_manifest(repo)
    assert m_fleet.schema == 2
    assert m_fleet.jobs["fleet-job"].max_ui_waivers == 0

    m_legacy_route = discover_manifest(repo, requested_jobs=["primary"])
    assert m_legacy_route.schema == 1
    assert "primary" in m_legacy_route.jobs


def test_loads_btrc_schema2_fleet_format(tmp_path: Path) -> None:
    fleet_path = tmp_path / "fleet.toml"
    fleet_path.write_text(
        """schema = 2
repo = "schiffy91/btrc"

[jobs.windows-x64-native]
run = "python -m pytest tests/unit/python/test_windows_filesystem_handles.py"
requires = { os = "windows", arch = "x86_64", isolation = "vm-ephemeral" }
vm_image = "windows11-x64-btrc"
resources = { cpus = 8, ram_gib = 16, timeout_min = 30 }

[jobs.gpu-nvidia-cuda]
run = "make test-gpu-cuda"
requires = { os = "linux", arch = "x86_64", gpu = "nvidia-cuda", isolation = "bare-metal" }
locks = ["gpu:nvidia"]
resources = { cpus = 8, ram_gib = 16, timeout_min = 25 }
""",
        encoding="utf-8",
    )
    manifest = load_fleet_toml(fleet_path)
    assert manifest.schema == 2
    assert manifest.repo == "schiffy91/btrc"
    assert manifest.trusted_owner == "schiffy91"
    assert manifest.jobs["windows-x64-native"].vm_image == "windows11-x64-btrc"
    assert manifest.jobs["gpu-nvidia-cuda"].locks == ("gpu:nvidia",)
    assert (
        manifest.jobs["windows-x64-native"].context_for()
        == "local/windows-x86_64/windows-x64-native"
    )
