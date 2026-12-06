"""Tests for explicit cache selection, invalidation keys, and executor attachments."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ci_local.caches import (
    CacheError,
    parse_cache_selection,
    resolve_job_caches,
)
from ci_local.devices import DeviceNode
from ci_local.git_ops import current_os_arch
from ci_local.manifest import CacheSpec, JobSpec, Manifest
from conftest import git


def _sample_manifest(path: Path) -> Manifest:
    return Manifest(
        schema=2,
        path=path,
        repo="schiffy91/demo",
        caches={
            "nix-store": CacheSpec(
                name="nix-store",
                scope="shared-ro",
                path="/nix/store",
                url="http://FRACTAL-NORTH.local:8080",
                mount="/nix/store",
                env="NIX_EXTRA_SUBSTITUTERS",
                key="flake.lock",
            ),
            "btrcc": CacheSpec(
                name="btrcc",
                scope="shared-rw",
                path="/srv/cache/btrcc",
                mount="/cache/btrcc",
                env="BTRC_TEST_COMPILER_CACHE",
                key="v1",
            ),
            "zig": CacheSpec(
                name="zig",
                scope="ephemeral-overlay",
                path="/srv/cache/zig",
                mount="/cache/zig",
                env="ZIG_GLOBAL_CACHE_DIR",
            ),
        },
        jobs={
            "build": JobSpec(name="build", run="make build"),
        },
    )


def test_parse_cache_selection_variants() -> None:
    assert parse_cache_selection().label == "default"
    assert parse_cache_selection(["default"]).label == "default"
    assert parse_cache_selection(["none"]).label == "none"
    assert parse_cache_selection(no_cache=True).label == "none"
    sel = parse_cache_selection(["btrcc,nix-store", "zig"])
    assert sel.mode == "selected"
    assert sel.names == ("btrcc", "nix-store", "zig")

    with pytest.raises(CacheError):
        parse_cache_selection(["btrcc"], no_cache=True)
    with pytest.raises(CacheError):
        parse_cache_selection(["none", "btrcc"])


def test_cache_mounts_for_podman_svm_and_host(tmp_path: Path) -> None:
    manifest = _sample_manifest(tmp_path / "fleet.toml")
    job = manifest.jobs["build"]
    host = DeviceNode(
        name="FRACTAL-NORTH",
        kind="host",
        transport="ssh://agent@192.168.50.67",
        caches={"btrcc": "/fast/nvme/btrcc"},
    )
    podman = DeviceNode(
        name="podman-x64",
        kind="podman",
        parent="FRACTAL-NORTH",
        image="dev:latest",
    )
    svm = DeviceNode(
        name="win11-x64",
        kind="svm",
        parent="FRACTAL-NORTH",
        vm_dir="/vms/win11",
        guest_shell="pwsh",
        shared_caches=("btrcc", "zig"),
    )

    # Podman default mounts all three with :ro, :rw, :O and host path override
    pod_att = resolve_job_caches(
        manifest, job, host, podman, parse_cache_selection(), tree_map={"flake.lock": "abc123"}
    )
    assert pod_att.cache_mode == "default"
    assert "/fast/nvme/btrcc:/cache/btrcc:rw" in pod_att.podman_mounts
    assert "/nix/store:/nix/store:ro" in pod_att.podman_mounts
    assert "/srv/cache/zig:/cache/zig:O" in pod_att.podman_mounts
    assert pod_att.env["BTRC_TEST_COMPILER_CACHE"] == "/cache/btrcc"
    assert pod_att.env["NIX_EXTRA_SUBSTITUTERS"] == "http://FRACTAL-NORTH.local:8080"
    nix_entry = [c for c in pod_att.caches if c.spec.name == "nix-store"][0]
    assert nix_entry.resolved_key == "blob:abc123"

    # Explicit subset selection unsets unselected cache env vars
    sub_att = resolve_job_caches(manifest, job, host, podman, parse_cache_selection(["btrcc"]))
    assert sub_att.cache_mode == "selected:btrcc"
    assert sub_att.podman_mounts == ("/fast/nvme/btrcc:/cache/btrcc:rw",)
    assert "ZIG_GLOBAL_CACHE_DIR" in sub_att.unset_env
    assert "NIX_EXTRA_SUBSTITUTERS" in sub_att.unset_env

    # SVM default respects shared_caches + URL caches
    svm_att = resolve_job_caches(manifest, job, host, svm, parse_cache_selection())
    assert "btrcc:/fast/nvme/btrcc:rw" in svm_att.svm_shares
    assert "zig:/srv/cache/zig:overlay" in svm_att.svm_shares

    # --no-cache clears mounts and unsets all declared cache envs
    cold_att = resolve_job_caches(manifest, job, host, podman, parse_cache_selection(no_cache=True))
    assert cold_att.cache_mode == "none"
    assert cold_att.podman_mounts == ()
    assert cold_att.svm_shares == ()
    assert cold_att.env == {"CI_LOCAL_CACHE_MODE": "none"}
    assert set(cold_att.unset_env) == {
        "BTRC_TEST_COMPILER_CACHE",
        "NIX_EXTRA_SUBSTITUTERS",
        "ZIG_GLOBAL_CACHE_DIR",
    }

    # Unknown cache name rejected
    with pytest.raises(CacheError, match="unknown cache"):
        resolve_job_caches(manifest, job, host, host, parse_cache_selection(["bogus"]))


def test_no_cache_cold_run_recorded_in_receipt_and_unsets_env(
    git_repo_env: dict[str, Any], run_cli, tmp_path: Path
) -> None:
    work: Path = git_repo_env["work"]
    env = dict(git_repo_env["env"])
    os_name, arch = current_os_arch()
    out_file = tmp_path / "env_dump.txt"

    (work / ".github/ci").mkdir(parents=True)
    (work / ".github/ci/fleet.toml").write_text(
        f"""schema = 2
repo = "owner/project"

[caches.btrcc]
scope = "shared-rw"
path = "{tmp_path / "btrcc-cache"}"
env = "BTRC_TEST_COMPILER_CACHE"

[jobs.inspect]
run = "printf '%s|%s\\n' \\"${{CI_LOCAL_CACHE_MODE:-}}\\" \\"${{BTRC_TEST_COMPILER_CACHE:-UNSET}}\\" > {out_file}"
requires = {{ os = "{os_name}", arch = "{arch}", isolation = "bare-metal" }}
""",
        encoding="utf-8",
    )
    git(work, "add", ".github", env=env)
    git(work, "commit", "-qm", "fleet", env=env)
    tree = git(work, "rev-parse", "HEAD^{tree}", env=env)

    # Ambient env var should be overridden in warm run and UNSET in cold run
    env["BTRC_TEST_COMPILER_CACHE"] = "/ambient/stale/cache"

    run_cli(work, ["run", "--cache", "btrcc", "inspect"], extra_env=env, check=True)
    warm_line = out_file.read_text(encoding="utf-8").strip()
    assert warm_line == f"selected:btrcc|{tmp_path / 'btrcc-cache'}"
    warm_receipt = json.loads(
        (work / ".git/ci-local/trees" / tree / "inspect.json").read_text(encoding="utf-8")
    )
    assert warm_receipt["cache_mode"] == "selected:btrcc"

    # Cold run produces a distinct digest, does not get skipped by warm pass, and unsets ambient cache var
    run_cli(work, ["run", "--no-cache", "inspect"], extra_env=env, check=True)
    cold_line = out_file.read_text(encoding="utf-8").strip()
    assert cold_line == "none|UNSET"
    cold_receipt = json.loads(
        (work / ".git/ci-local/trees" / tree / "inspect.json").read_text(encoding="utf-8")
    )
    assert cold_receipt["cache_mode"] == "none"
    assert cold_receipt["input_hash"] != warm_receipt["input_hash"]
