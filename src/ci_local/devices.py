"""Device graph topology, capability matching, and multi-hop reachability."""

from __future__ import annotations

import os
import socket
import tomllib
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ci_local.git_ops import current_os_arch, current_platform
from ci_local.manifest import JobSpec

VALID_NODE_KINDS = frozenset({"host", "podman", "svm"})
COST_TIER_ORDER = {"owned": 0, "hetzner": 1, "cloud-burst": 2}
DEFAULT_DEVICES_PATHS = (
    Path.home() / ".config/ci-local/devices.toml",
    Path("/etc/ci-local/devices.toml"),
)


class DeviceGraphError(ValueError):
    """Raised when `devices.toml` is invalid or unresolvable."""


@dataclass(frozen=True)
class WakeConfig:
    wol_mac: str = ""
    broadcast: str = "255.255.255.255"
    wol_port: int = 9
    ssh_port: int = 22
    initrd_ssh_port: int | None = None
    power_hook: str = ""
    unlock_session_cmd: str = "sudo -n loginctl unlock-sessions"

    @property
    def can_wake(self) -> bool:
        return bool(self.wol_mac or self.power_hook)


@dataclass(frozen=True)
class SshEndpoint:
    user: str
    host: str
    port: int = 22

    @property
    def target(self) -> str:
        return f"{self.user}@{self.host}" if self.user else self.host


def parse_ssh_transport(transport: str) -> SshEndpoint | None:
    if not transport or transport == "local":
        return None
    if transport.startswith("ssh://"):
        parsed = urlparse(transport)
        if not parsed.hostname:
            raise DeviceGraphError(f"invalid SSH transport URI: {transport}")
        return SshEndpoint(
            user=parsed.username or "",
            host=parsed.hostname,
            port=parsed.port or 22,
        )
    raise DeviceGraphError(
        f"unsupported transport '{transport}' (expected 'local' or 'ssh://user@host[:port]')"
    )


@dataclass(frozen=True)
class DeviceNode:
    name: str
    kind: str  # host | podman | svm
    transport: str = "local"
    parent: str = ""
    tier: str = "owned"
    cpus: int = 4
    ram_gib: int = 16
    online: bool = True
    locks: tuple[str, ...] = ()
    capabilities: dict[str, tuple[str, ...]] = field(default_factory=dict)
    wake: WakeConfig = field(default_factory=WakeConfig)
    # Host overrides
    work_root: str = "~/.cache/ci-local/work"
    caches: dict[str, str] = field(default_factory=dict)
    direct: bool = True
    # Podman fields
    image: str = ""
    image_digest: str = ""
    bind_mounts: tuple[str, ...] = ()
    extra_args: tuple[str, ...] = ()
    container_shell: str = "sh"
    # SVM fields
    vm_dir: str = ""
    vm_image: str = ""
    checkpoint: str = ""
    checkpoint_digest: str = ""
    guest_shell: str = "sh"
    shared_caches: tuple[str, ...] = ()

    @property
    def is_local_host(self) -> bool:
        return self.kind == "host" and self.transport == "local"

    @property
    def ssh(self) -> SshEndpoint | None:
        return parse_ssh_transport(self.transport)

    def platform_label(self) -> str:
        oses = self.capabilities.get("os", ())
        arches = self.capabilities.get("arch", ())
        if oses and arches:
            return f"{oses[0]}-{arches[0]}"
        if oses:
            return oses[0]
        return current_platform()

    def supports(
        self,
        job: JobSpec,
        *,
        allow_wakeable: bool = True,
    ) -> bool:
        if not self.online and not (allow_wakeable and self.wake.can_wake):
            return False
        need_cpus = job.resources.get("cpus", 1)
        need_ram = job.resources.get("ram_gib", 1)
        if self.cpus > 0 and self.cpus < need_cpus:
            return False
        if self.ram_gib > 0 and self.ram_gib < need_ram:
            return False
        if job.vm_image and self.kind == "svm" and self.vm_image and self.vm_image != job.vm_image:
            return False
        for key, wanted in job.requires.items():
            actual = self.capabilities.get(key)
            if not actual or wanted not in actual:
                return False
        return True

    def matches_target_filter(self, selector: str, parent_host_name: str = "") -> bool:
        sel = selector.strip().lower()
        if not sel:
            return True
        if self.name.lower() == sel:
            return True
        if parent_host_name and parent_host_name.lower() == sel:
            return True
        if self.platform_label().lower() == sel:
            return True
        if sel in (v.lower() for v in self.capabilities.get("os", ())):
            return True
        if sel == self.kind:
            return True
        return False


@dataclass(frozen=True)
class GraphEdge:
    source: str
    target: str
    via: str = "ssh"


def _normalize_capabilities(raw: dict[str, Any]) -> dict[str, tuple[str, ...]]:
    caps: dict[str, tuple[str, ...]] = {}
    for key, val in raw.items():
        if isinstance(val, list):
            caps[str(key)] = tuple(str(x) for x in val)
        else:
            caps[str(key)] = (str(val),)
    return caps


def _detect_local_ram_gib() -> int:
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
        if pages > 0 and page_size > 0:
            return max(1, int((pages * page_size) // (1024**3)))
    except (AttributeError, OSError, ValueError):
        pass
    return 64


def default_local_graph() -> DeviceGraph:
    """Synthesize a single-node graph representing the current machine."""
    os_name, arch = current_os_arch()
    hostname = socket.gethostname()
    caps: dict[str, tuple[str, ...]] = {
        "os": (os_name,),
        "arch": (arch,),
        "isolation": ("bare-metal", "sandbox"),
    }
    if os_name == "macos" and arch == "arm64":
        caps["gpu"] = ("apple-metal",)
    node = DeviceNode(
        name=hostname,
        kind="host",
        transport="local",
        tier="owned",
        cpus=os.cpu_count() or 4,
        ram_gib=_detect_local_ram_gib(),
        capabilities=caps,
    )
    return DeviceGraph(nodes={hostname: node}, edges=(), local_node=hostname, configured=False)


class DeviceGraph:
    """Containment and reachability graph over physical hosts, Podman, and SVM nodes."""

    def __init__(
        self,
        nodes: dict[str, DeviceNode],
        edges: tuple[GraphEdge, ...] = (),
        local_node: str = "",
        configured: bool = True,
        source_path: Path | None = None,
    ) -> None:
        self.nodes = dict(nodes)
        self.edges = tuple(edges)
        self.configured = configured
        self.source_path = source_path
        self.local_node = self._resolve_local_node(local_node)
        self._validate()
        self._adjacency = self._build_adjacency()

    def _resolve_local_node(self, explicit: str) -> str:
        if explicit:
            if explicit not in self.nodes:
                raise DeviceGraphError(f"local_node '{explicit}' does not exist in [nodes]")
            return explicit
        hostname = socket.gethostname()
        if hostname in self.nodes:
            return hostname
        for name, node in self.nodes.items():
            if node.is_local_host:
                return name
        # Synthesize an implicit coordinator node if all declared nodes are remote.
        coord = hostname or "local"
        os_name, arch = current_os_arch()
        caps: dict[str, tuple[str, ...]] = {
            "os": (os_name,),
            "arch": (arch,),
            "isolation": ("bare-metal", "sandbox"),
        }
        if os_name == "macos" and arch == "arm64":
            caps["gpu"] = ("apple-metal",)
        self.nodes[coord] = DeviceNode(
            name=coord,
            kind="host",
            transport="local",
            tier="owned",
            cpus=os.cpu_count() or 4,
            ram_gib=_detect_local_ram_gib(),
            capabilities=caps,
        )
        return coord

    def _validate(self) -> None:
        for name, node in self.nodes.items():
            if node.kind not in VALID_NODE_KINDS:
                raise DeviceGraphError(f"node '{name}' has invalid kind '{node.kind}'")
            if node.kind in ("podman", "svm") and not node.parent:
                raise DeviceGraphError(f"{node.kind} node '{name}' must specify 'parent'")
            if node.parent and node.parent not in self.nodes:
                raise DeviceGraphError(f"node '{name}' references unknown parent '{node.parent}'")
            if node.kind == "host":
                parse_ssh_transport(node.transport)
            if node.kind == "svm" and node.guest_shell not in ("pwsh", "cmd", "sh"):
                raise DeviceGraphError(
                    f"svm node '{name}' has invalid guest_shell '{node.guest_shell}'"
                )
        for edge in self.edges:
            if edge.source not in self.nodes:
                raise DeviceGraphError(f"edge source '{edge.source}' not found in [nodes]")
            if edge.target not in self.nodes:
                raise DeviceGraphError(f"edge target '{edge.target}' not found in [nodes]")

    def _build_adjacency(self) -> dict[str, list[GraphEdge]]:
        adj: dict[str, list[GraphEdge]] = {name: [] for name in self.nodes}
        incoming_explicit: set[str] = set()

        for edge in self.edges:
            adj[edge.source].append(edge)
            incoming_explicit.add(edge.target)

        for name, node in self.nodes.items():
            if node.parent:
                via = node.kind if node.kind in ("podman", "svm") else "ssh"
                adj[node.parent].append(GraphEdge(node.parent, name, via=via))
                incoming_explicit.add(name)

        # Direct reachability from local_node to top-level SSH hosts without explicit jump parents.
        for name, node in self.nodes.items():
            if (
                name != self.local_node
                and node.kind == "host"
                and node.ssh is not None
                and node.direct
                and name not in incoming_explicit
            ):
                adj[self.local_node].append(GraphEdge(self.local_node, name, via="ssh"))

        return adj

    def path_to(self, target_name: str) -> list[DeviceNode]:
        """Return shortest containment/reachability path from `local_node` to `target_name`."""
        if target_name not in self.nodes:
            raise DeviceGraphError(f"unknown device node '{target_name}'")
        if target_name == self.local_node:
            return [self.nodes[self.local_node]]

        queue: deque[list[str]] = deque([[self.local_node]])
        visited: set[str] = {self.local_node}
        while queue:
            chain = queue.popleft()
            tail = chain[-1]
            for edge in self._adjacency.get(tail, ()):
                nxt = edge.target
                if nxt == target_name:
                    return [self.nodes[n] for n in (*chain, nxt)]
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append([*chain, nxt])
        return []

    def is_reachable(self, target_name: str) -> bool:
        return bool(self.path_to(target_name))

    def host_for(self, target_name: str) -> DeviceNode:
        """Return the physical host owning `target_name` (or `target_name` if it is a host)."""
        node = self.nodes[target_name]
        visited: set[str] = {node.name}
        while node.kind != "host":
            if not node.parent or node.parent in visited:
                raise DeviceGraphError(f"node '{target_name}' does not resolve to a parent host")
            visited.add(node.parent)
            node = self.nodes[node.parent]
        return node

    def wake_hops(self, target_name: str) -> list[DeviceNode]:
        """Return ordered remote host hops that may need waking to reach `target_name`."""
        chain = self.path_to(target_name)
        hops: list[DeviceNode] = []
        for node in chain[1:]:
            if node.kind == "host" and node.ssh is not None:
                if not node.online or node.wake.can_wake:
                    hops.append(node)
        return hops

    def ssh_hops(self, target_name: str) -> list[DeviceNode]:
        """Return ordered remote SSH hosts from local coordinator to the target's physical host."""
        chain = self.path_to(target_name)
        return [n for n in chain[1:] if n.kind == "host" and n.ssh is not None]

    def can_schedule_node(
        self,
        node: DeviceNode,
        *,
        allow_wakeable: bool = True,
    ) -> bool:
        chain = self.path_to(node.name)
        if not chain:
            return False
        for hop in chain[1:]:
            if hop.kind == "host" and not hop.online:
                if not (allow_wakeable and hop.wake.can_wake):
                    return False
        return True

    def select_node(
        self,
        job: JobSpec,
        *,
        actor: str = "",
        trusted_owner: str = "",
        targets: tuple[str, ...] = (),
        allow_wakeable: bool = True,
    ) -> DeviceNode | None:
        """Select the best reachable node matching job capabilities and trust tier."""
        eligible: list[tuple[tuple[int, int, int, int, int, str], DeviceNode]] = []
        for node in self.nodes.values():
            if trusted_owner and actor and actor != trusted_owner and node.tier == "owned":
                continue
            if not self.can_schedule_node(node, allow_wakeable=allow_wakeable):
                continue
            parent_host = self.host_for(node.name)
            if targets and not any(
                node.matches_target_filter(t, parent_host_name=parent_host.name) for t in targets
            ):
                continue
            if not node.supports(job, allow_wakeable=allow_wakeable):
                continue
            chain = self.path_to(node.name)
            hops = max(0, len(chain) - 1)
            offline_hops = sum(1 for h in chain[1:] if h.kind == "host" and not h.online)
            # Prefer specialized kind when job requests vm-ephemeral/vm-vfio/sandbox
            isolation = job.requires.get("isolation", "")
            kind_pref = 0
            if isolation in ("vm-ephemeral", "vm-vfio") and node.kind == "svm":
                kind_pref = -1
            elif isolation == "sandbox" and node.kind == "podman":
                kind_pref = -1
            elif isolation == "bare-metal" and node.kind == "host":
                kind_pref = -1
            rank = (
                COST_TIER_ORDER.get(node.tier, 99),
                offline_hops,
                kind_pref,
                hops,
                -node.cpus,
                node.name,
            )
            eligible.append((rank, node))

        if not eligible:
            return None
        eligible.sort(key=lambda item: item[0])
        return eligible[0][1]


def load_devices_toml(path: Path) -> DeviceGraph:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise DeviceGraphError(f"ci-local: could not read devices file {path}: {exc}") from exc

    raw_nodes = data.get("nodes")
    if not isinstance(raw_nodes, dict) or not raw_nodes:
        raise DeviceGraphError(f"ci-local: {path}: expected non-empty [nodes] table")

    nodes: dict[str, DeviceNode] = {}
    for name, entry in raw_nodes.items():
        if not isinstance(entry, dict):
            raise DeviceGraphError(f"ci-local: {path}: node '{name}' must be a table")
        raw_wake = entry.get("wake", {})
        if not isinstance(raw_wake, dict):
            raise DeviceGraphError(f"ci-local: {path}: node '{name}'.wake must be a table")
        wake = WakeConfig(
            wol_mac=str(raw_wake.get("wol_mac", raw_wake.get("wolMac", ""))),
            broadcast=str(raw_wake.get("broadcast", "255.255.255.255")),
            wol_port=int(raw_wake.get("wol_port", 9)),
            ssh_port=int(raw_wake.get("ssh_port", 22)),
            initrd_ssh_port=(
                int(raw_wake["initrd_ssh_port"])
                if raw_wake.get("initrd_ssh_port") is not None
                else (
                    int(raw_wake["initrdSshPort"])
                    if raw_wake.get("initrdSshPort") is not None
                    else None
                )
            ),
            power_hook=str(raw_wake.get("power_hook", raw_wake.get("powerHook", ""))),
            unlock_session_cmd=str(
                raw_wake.get("unlock_session_cmd", "sudo -n loginctl unlock-sessions")
            ),
        )
        raw_caps = entry.get("capabilities", {})
        if not isinstance(raw_caps, dict):
            raise DeviceGraphError(f"ci-local: {path}: node '{name}'.capabilities must be a table")
        nodes[str(name)] = DeviceNode(
            name=str(name),
            kind=str(entry.get("kind", "host")),
            transport=str(entry.get("transport", "local")),
            parent=str(entry.get("parent", "")),
            tier=str(entry.get("tier", "owned")),
            cpus=int(entry.get("cpus", 4)),
            ram_gib=int(entry.get("ram_gib", 16)),
            online=bool(entry.get("online", True)),
            locks=tuple(str(x) for x in entry.get("locks", ())),
            capabilities=_normalize_capabilities(raw_caps),
            wake=wake,
            work_root=str(entry.get("work_root", "~/.cache/ci-local/work")),
            caches={str(k): str(v) for k, v in entry.get("caches", {}).items()},
            direct=bool(entry.get("direct", True)),
            image=str(entry.get("image", "")),
            image_digest=str(entry.get("image_digest", "")),
            bind_mounts=tuple(str(x) for x in entry.get("bind_mounts", ())),
            extra_args=tuple(str(x) for x in entry.get("extra_args", ())),
            container_shell=str(entry.get("container_shell", "sh")),
            vm_dir=str(entry.get("vm_dir", "")),
            vm_image=str(entry.get("vm_image", "")),
            checkpoint=str(entry.get("checkpoint", "")),
            checkpoint_digest=str(entry.get("checkpoint_digest", "")),
            guest_shell=str(entry.get("guest_shell", "sh")),
            shared_caches=tuple(str(x) for x in entry.get("shared_caches", ())),
        )

    edges: list[GraphEdge] = []
    for raw_edge in data.get("edges", ()):
        if not isinstance(raw_edge, dict):
            raise DeviceGraphError(f"ci-local: {path}: each [[edges]] item must be a table")
        edges.append(
            GraphEdge(
                source=str(raw_edge["from"]),
                target=str(raw_edge["to"]),
                via=str(raw_edge.get("via", "ssh")),
            )
        )

    return DeviceGraph(
        nodes=nodes,
        edges=tuple(edges),
        local_node=str(data.get("local_node", "")),
        configured=True,
        source_path=path,
    )


def discover_devices(explicit: Path | None = None) -> DeviceGraph:
    """Load device topology from `--devices`, `$CI_LOCAL_DEVICES`, or standard paths."""
    if explicit is not None:
        if str(explicit).lower() == "none":
            return default_local_graph()
        if not explicit.is_file():
            raise DeviceGraphError(f"ci-local: devices file {explicit} does not exist")
        return load_devices_toml(explicit)

    env_path = os.environ.get("CI_LOCAL_DEVICES", "").strip()
    if env_path:
        if env_path.lower() == "none":
            return default_local_graph()
        candidate = Path(env_path).expanduser()
        if not candidate.is_file():
            raise DeviceGraphError(f"ci-local: CI_LOCAL_DEVICES={candidate} does not exist")
        return load_devices_toml(candidate)

    for candidate in DEFAULT_DEVICES_PATHS:
        if candidate.is_file():
            return load_devices_toml(candidate)

    return default_local_graph()
