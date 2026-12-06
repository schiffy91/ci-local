"""Manifest loading for legacy `local.json` and schema-2 `fleet.toml`."""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

LEGACY_TABLE_PATHS = (Path(".github/ci/local.json"), Path("ci/local.json"))
FLEET_MANIFEST_PATHS = (Path(".github/ci/fleet.toml"), Path("ci/fleet.toml"))
ALL_MANIFEST_PATHS = FLEET_MANIFEST_PATHS + LEGACY_TABLE_PATHS

VALID_CACHE_SCOPES = frozenset({"host", "shared-ro", "shared-rw", "ephemeral-overlay"})


class ManifestError(ValueError):
    """Raised when a manifest is missing or malformed."""


@dataclass(frozen=True)
class CacheSpec:
    name: str
    scope: str = "shared-rw"
    path: str = ""
    url: str = ""
    mount: str = ""
    env: str = ""
    key: str = ""

    @property
    def read_only(self) -> bool:
        return self.scope == "shared-ro"


@dataclass(frozen=True)
class JobSpec:
    name: str
    run: str
    platform: str = ""
    requires: dict[str, str] = field(default_factory=dict)
    locks: tuple[str, ...] = ()
    resources: dict[str, int] = field(default_factory=dict)
    light: bool = False
    vm_image: str = ""
    checkpoint: str = ""
    guest_shell: str = ""
    caches: tuple[str, ...] | None = None
    inputs: tuple[str, ...] = ()
    env_allowlist: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    status_context: str = ""
    max_ui_waivers: int | None = None

    def capability_profile(self) -> str:
        if self.requires:
            items = sorted(self.requires.items())
            return "|".join(f"{k}={v}" for k, v in items)
        if self.platform:
            return f"platform={self.platform}"
        return "default"

    def effective_platform(self, fallback_platform: str = "") -> str:
        if self.platform:
            return self.platform
        os_name = self.requires.get("os", "")
        arch = self.requires.get("arch", "")
        if os_name and arch:
            return f"{os_name}-{arch}"
        if os_name:
            return os_name
        return fallback_platform or "unknown"

    def context_for(self, resolved_platform: str = "") -> str:
        if self.status_context:
            return self.status_context
        plat = self.effective_platform(resolved_platform)
        return f"local/{plat}/{self.name}"


@dataclass(frozen=True)
class Manifest:
    schema: int
    path: Path
    repo: str
    jobs: dict[str, JobSpec]
    caches: dict[str, CacheSpec] = field(default_factory=dict)
    trusted_owner: str = ""

    @property
    def is_legacy(self) -> bool:
        return self.schema == 1

    def relative_path(self, repo_root: Path) -> str:
        try:
            return str(self.path.resolve().relative_to(repo_root.resolve()))
        except ValueError:
            return str(self.path)


def _requires_from_platform(platform_name: str) -> dict[str, str]:
    if not platform_name or "-" not in platform_name:
        return {}
    os_name, arch = platform_name.split("-", 1)
    return {"os": os_name, "arch": arch}


def _parse_caches(raw_caches: dict[str, Any], source: Path) -> dict[str, CacheSpec]:
    caches: dict[str, CacheSpec] = {}
    if not isinstance(raw_caches, dict):
        raise ManifestError(f"{source}: [caches] must be a table")
    for name, entry in raw_caches.items():
        if not isinstance(entry, dict):
            raise ManifestError(f"{source}: cache '{name}' must be a table")
        scope = str(entry.get("scope", "shared-rw"))
        if scope not in VALID_CACHE_SCOPES:
            valid = ", ".join(sorted(VALID_CACHE_SCOPES))
            raise ManifestError(
                f"{source}: cache '{name}' has invalid scope '{scope}' (expected one of: {valid})"
            )
        caches[str(name)] = CacheSpec(
            name=str(name),
            scope=scope,
            path=str(entry.get("path", "")),
            url=str(entry.get("url", "")),
            mount=str(entry.get("mount", "")),
            env=str(entry.get("env", "")),
            key=str(entry.get("key", "")),
        )
    return caches


def load_legacy_json(path: Path) -> Manifest:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError(f"ci-local: could not read {path}: {exc}") from exc
    raw_jobs = data.get("jobs")
    if not isinstance(raw_jobs, dict):
        raise ManifestError(f"ci-local: {path} must contain a 'jobs' object")
    caches = _parse_caches(data.get("caches", {}), path) if "caches" in data else {}
    jobs: dict[str, JobSpec] = {}
    for name, entry in raw_jobs.items():
        if not isinstance(entry, dict) or "run" not in entry or "platform" not in entry:
            raise ManifestError(f"ci-local: {path}: job '{name}' must define 'platform' and 'run'")
        plat = str(entry["platform"])
        requires = (
            {str(k): str(v) for k, v in entry["requires"].items()}
            if isinstance(entry.get("requires"), dict)
            else _requires_from_platform(plat)
        )
        raw_caches = entry.get("caches")
        jobs[str(name)] = JobSpec(
            name=str(name),
            run=str(entry["run"]),
            platform=plat,
            requires=requires,
            locks=tuple(str(x) for x in entry.get("locks", ())),
            resources={str(k): int(v) for k, v in entry.get("resources", {}).items()},
            light=bool(entry.get("light", False)),
            vm_image=str(entry.get("vm_image", "")),
            checkpoint=str(entry.get("checkpoint", "")),
            guest_shell=str(entry.get("guest_shell", "")),
            caches=tuple(str(x) for x in raw_caches) if raw_caches is not None else None,
            inputs=tuple(str(x) for x in entry.get("inputs", ())),
            env_allowlist=tuple(str(x) for x in entry.get("env", ())),
            depends_on=tuple(str(x) for x in entry.get("depends_on", ())),
            status_context=str(entry.get("status_context", "")),
        )
    return Manifest(
        schema=1,
        path=path,
        repo=str(data.get("repo", "")),
        jobs=jobs,
        caches=caches,
        trusted_owner=str(data.get("trusted_owner", "")),
    )


def load_fleet_toml(path: Path) -> Manifest:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ManifestError(f"ci-local: could not read {path}: {exc}") from exc
    if data.get("schema") != 2:
        raise ManifestError(f"ci-local: {path}: expected schema = 2")
    raw_jobs = data.get("jobs")
    if not isinstance(raw_jobs, dict) or not raw_jobs:
        raise ManifestError(f"ci-local: {path}: expected non-empty [jobs] table")
    caches = _parse_caches(data.get("caches", {}), path) if "caches" in data else {}
    repo = str(data.get("repo", ""))
    trusted_owner = str(data.get("trusted_owner", ""))
    if not trusted_owner and "/" in repo:
        trusted_owner = repo.split("/", 1)[0]

    jobs: dict[str, JobSpec] = {}
    for name, entry in raw_jobs.items():
        if not isinstance(entry, dict) or "run" not in entry:
            raise ManifestError(f"ci-local: {path}: job '{name}' must define 'run'")
        requires = {str(k): str(v) for k, v in entry.get("requires", {}).items()}
        raw_caches = entry.get("caches")
        jobs[str(name)] = JobSpec(
            name=str(name),
            run=str(entry["run"]),
            platform=str(entry.get("platform", "")),
            requires=requires,
            locks=tuple(str(x) for x in entry.get("locks", ())),
            resources={str(k): int(v) for k, v in entry.get("resources", {}).items()},
            light=bool(entry.get("light", False)),
            vm_image=str(entry.get("vm_image", "")),
            checkpoint=str(entry.get("checkpoint", "")),
            guest_shell=str(entry.get("guest_shell", "")),
            caches=tuple(str(x) for x in raw_caches) if raw_caches is not None else None,
            inputs=tuple(str(x) for x in entry.get("inputs", ())),
            env_allowlist=tuple(str(x) for x in entry.get("env", ())),
            depends_on=tuple(str(x) for x in entry.get("depends_on", ())),
            status_context=str(entry.get("status_context", "")),
            max_ui_waivers=(int(entry["max_ui_waivers"]) if "max_ui_waivers" in entry else None),
        )
    return Manifest(
        schema=2,
        path=path,
        repo=repo,
        jobs=jobs,
        caches=caches,
        trusted_owner=trusted_owner,
    )


def load_manifest_file(path: Path) -> Manifest:
    if path.suffix.lower() == ".toml":
        return load_fleet_toml(path)
    return load_legacy_json(path)


def discover_manifest(
    repo_root: Path,
    explicit: Path | None = None,
    requested_jobs: list[str] | tuple[str, ...] = (),
) -> Manifest:
    """Locate and load the repository manifest.

    Search order:
    1. Explicit `--manifest` path.
    2. `.github/ci/fleet.toml` or `ci/fleet.toml` (schema 2).
    3. `.github/ci/local.json` or `ci/local.json` (legacy schema 1).

    If a schema-2 `fleet.toml` exists alongside a legacy `local.json` and the
    caller explicitly named jobs that all exist in `local.json` (and not in
    `fleet.toml`), seamlessly select `local.json` for backwards compatibility.
    """
    if explicit is not None:
        candidate = explicit if explicit.is_absolute() else (repo_root / explicit)
        if not candidate.is_file():
            raise ManifestError(f"ci-local: manifest {candidate} does not exist")
        return load_manifest_file(candidate)

    fleet_path: Path | None = None
    for rel in FLEET_MANIFEST_PATHS:
        cand = repo_root / rel
        if cand.is_file():
            fleet_path = cand
            break

    legacy_path: Path | None = None
    for rel in LEGACY_TABLE_PATHS:
        cand = repo_root / rel
        if cand.is_file():
            legacy_path = cand
            break

    if fleet_path is not None:
        fleet = load_fleet_toml(fleet_path)
        if (
            requested_jobs
            and legacy_path is not None
            and any(name not in fleet.jobs for name in requested_jobs)
        ):
            legacy = load_legacy_json(legacy_path)
            if all(name in legacy.jobs for name in requested_jobs):
                return legacy
        return fleet

    if legacy_path is not None:
        return load_legacy_json(legacy_path)

    searched = " or ".join(str(repo_root / rel) for rel in LEGACY_TABLE_PATHS)
    raise ManifestError(
        f"ci-local: {searched} (or .github/ci/fleet.toml) does not exist; "
        "it names the jobs a local pass may stand in for"
    )
