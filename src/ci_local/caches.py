"""Explicit cache selection, invalidation keys, and executor mount generation."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ci_local.devices import DeviceNode
from ci_local.git_ops import GitRepo
from ci_local.manifest import CacheSpec, JobSpec, Manifest


class CacheError(ValueError):
    """Raised when CLI cache selection is invalid."""


@dataclass(frozen=True)
class CacheSelection:
    mode: str  # "default" | "selected" | "none"
    names: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        if self.mode == "none":
            return "none"
        if self.mode == "selected":
            return "selected:" + ",".join(sorted(self.names))
        return "default"


@dataclass(frozen=True)
class ResolvedCache:
    spec: CacheSpec
    host_path: str
    resolved_key: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.spec.name,
            "scope": self.spec.scope,
            "host_path": self.host_path,
            "mount": self.spec.mount,
            "url": self.spec.url,
            "env": self.spec.env,
            "key": self.resolved_key,
        }


@dataclass(frozen=True)
class CacheAttachments:
    cache_mode: str
    caches: tuple[ResolvedCache, ...]
    env: dict[str, str]
    unset_env: tuple[str, ...]
    podman_mounts: tuple[str, ...]
    svm_shares: tuple[str, ...]

    def summary(self) -> list[dict[str, Any]]:
        return [c.to_dict() for c in self.caches]


def parse_cache_selection(
    cache_args: list[str] | tuple[str, ...] | None = None,
    *,
    no_cache: bool = False,
) -> CacheSelection:
    """Parse `--cache` and `--no-cache` CLI flags into a normalized selection."""
    tokens: list[str] = []
    for raw in cache_args or ():
        for part in raw.split(","):
            cleaned = part.strip()
            if cleaned:
                tokens.append(cleaned)

    if no_cache:
        non_none = [t for t in tokens if t.lower() != "none"]
        if non_none:
            raise CacheError(
                f"ci-local: --no-cache cannot be combined with --cache {','.join(non_none)}"
            )
        return CacheSelection(mode="none")

    if not tokens:
        return CacheSelection(mode="default")

    lowered = [t.lower() for t in tokens]
    if "none" in lowered:
        if len(set(lowered)) > 1:
            raise CacheError("ci-local: --cache none cannot be combined with other cache names")
        return CacheSelection(mode="none")

    if "default" in lowered:
        if len(set(lowered)) > 1:
            raise CacheError(
                "ci-local: --cache default cannot be combined with specific cache names"
            )
        return CacheSelection(mode="default")

    deduped = tuple(dict.fromkeys(tokens))
    return CacheSelection(mode="selected", names=deduped)


def _resolve_invalidation_key(
    spec: CacheSpec,
    git_repo: GitRepo | None,
    commit: str,
    tree_map: dict[str, str] | None = None,
) -> str:
    if not spec.key:
        return ""
    if tree_map is not None and spec.key in tree_map:
        return f"blob:{tree_map[spec.key]}"
    if git_repo is not None:
        proc = git_repo.run("rev-parse", f"{commit}:{spec.key}", check=False)
        if proc.returncode == 0 and proc.stdout.strip():
            return f"blob:{proc.stdout.strip()}"
    return spec.key


def _expand_host_path(raw: str, is_local: bool) -> str:
    if not raw:
        return ""
    if is_local and raw.startswith("~"):
        return str(Path(raw).expanduser())
    return raw


def resolve_job_caches(
    manifest: Manifest,
    job: JobSpec,
    host_node: DeviceNode,
    target_node: DeviceNode,
    selection: CacheSelection,
    *,
    git_repo: GitRepo | None = None,
    commit: str = "HEAD",
    tree_map: dict[str, str] | None = None,
) -> CacheAttachments:
    """Resolve active caches and executor mounts/env vars for a job."""
    declared = manifest.caches

    if selection.mode == "selected":
        unknown = [name for name in selection.names if name not in declared]
        if unknown:
            known = ", ".join(sorted(declared)) or "(none)"
            raise CacheError(
                f"ci-local: unknown cache(s): {', '.join(unknown)}; manifest declares: {known}"
            )

    if selection.mode == "none":
        unset_vars = tuple(sorted({c.env for c in declared.values() if c.env}))
        return CacheAttachments(
            cache_mode="none",
            caches=(),
            env={"CI_LOCAL_CACHE_MODE": "none"},
            unset_env=unset_vars,
            podman_mounts=(),
            svm_shares=(),
        )

    if selection.mode == "selected":
        chosen_names = list(selection.names)
    else:
        if job.caches is not None:
            chosen_names = [name for name in job.caches if name in declared]
        else:
            chosen_names = sorted(declared.keys())
        # Respect SVM node shared_caches allowlist in default mode.
        if target_node.kind == "svm" and target_node.shared_caches:
            allowed = set(target_node.shared_caches)
            chosen_names = [
                name for name in chosen_names if name in allowed or bool(declared[name].url)
            ]

    resolved: list[ResolvedCache] = []
    env: dict[str, str] = {"CI_LOCAL_CACHE_MODE": selection.label}
    podman_mounts: list[str] = []
    svm_shares: list[str] = []

    for name in chosen_names:
        spec = declared[name]
        raw_host_path = host_node.caches.get(name, spec.path)
        host_path = _expand_host_path(raw_host_path, is_local=host_node.is_local_host)
        key = _resolve_invalidation_key(spec, git_repo, commit, tree_map=tree_map)
        entry = ResolvedCache(spec=spec, host_path=host_path, resolved_key=key)
        resolved.append(entry)

        if target_node.kind == "podman":
            mount_target = spec.mount or (host_path if spec.scope != "host" else "")
            if host_path and mount_target and (spec.scope != "host" or spec.mount):
                opt = _podman_mount_opt(spec.scope)
                podman_mounts.append(f"{host_path}:{mount_target}:{opt}")
            if spec.env:
                if spec.url:
                    env[spec.env] = spec.url
                elif mount_target:
                    env[spec.env] = mount_target
        elif target_node.kind == "svm":
            if host_path and spec.scope != "host":
                mode = _svm_share_mode(spec.scope)
                svm_shares.append(f"{name}:{host_path}:{mode}")
            if spec.env:
                if spec.url:
                    env[spec.env] = spec.url
                elif spec.mount:
                    env[spec.env] = spec.mount
                elif host_path:
                    env[spec.env] = f"/mnt/ci-local-caches/{name}"
        else:
            # Bare-metal local or remote host execution
            if spec.env:
                if spec.url:
                    env[spec.env] = spec.url
                elif host_path:
                    env[spec.env] = host_path

    # Unset declared cache env vars that were NOT selected when using explicit `--cache a,b`.
    unset_vars: tuple[str, ...] = ()
    if selection.mode == "selected":
        selected_set = set(chosen_names)
        unset_vars = tuple(
            sorted(
                {
                    c.env
                    for cname, c in declared.items()
                    if cname not in selected_set and c.env and c.env not in env
                }
            )
        )

    return CacheAttachments(
        cache_mode=selection.label,
        caches=tuple(resolved),
        env=env,
        unset_env=unset_vars,
        podman_mounts=tuple(podman_mounts),
        svm_shares=tuple(svm_shares),
    )


def _podman_mount_opt(scope: str) -> str:
    if scope == "shared-ro":
        return "ro"
    if scope == "ephemeral-overlay":
        return "O"
    return "rw"


def _svm_share_mode(scope: str) -> str:
    if scope == "shared-ro":
        return "ro"
    if scope == "ephemeral-overlay":
        return "overlay"
    return "rw"


def apply_cache_env(base_env: dict[str, str], attachments: CacheAttachments) -> dict[str, str]:
    """Return a copy of `base_env` with cache env vars applied/unset."""
    merged = dict(base_env)
    for key in attachments.unset_env:
        merged.pop(key, None)
    for key, val in attachments.env.items():
        merged[key] = val
    return merged


def default_cache_root() -> Path:
    override = os.environ.get("CI_LOCAL_CACHE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".cache" / "ci-local"
