"""Host wake orchestration: SSH probe, native UDP WoL, power hooks, and initrd LUKS detection."""

from __future__ import annotations

import os
import re
import socket
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass

from ci_local.devices import DeviceNode

_MAC_RE = re.compile(r"^[0-9a-fA-F]{12}$")


class WakeError(RuntimeError):
    """Raised when wake configuration is invalid."""


@dataclass(frozen=True)
class WakeResult:
    node: str
    state: (
        str  # "already-awake" | "woken" | "initrd-luks-locked" | "timeout" | "unwakeable" | "error"
    )
    elapsed_s: float
    message: str
    wol_sent: bool = False
    power_hook_ran: bool = False
    initrd_port: int | None = None
    session_unlocked: bool = False

    @property
    def ready(self) -> bool:
        return self.state in ("already-awake", "woken")


def build_magic_packet(mac: str) -> bytes:
    """Build a 102-byte Wake-on-LAN magic packet (6x 0xFF + 16x MAC)."""
    cleaned = mac.strip().replace(":", "").replace("-", "").replace(".", "")
    if not _MAC_RE.match(cleaned):
        raise WakeError(f"ci-local: invalid MAC address '{mac}'")
    mac_bytes = bytes.fromhex(cleaned)
    return b"\xff" * 6 + mac_bytes * 16


def send_wol(
    mac: str,
    *,
    broadcast: str = "255.255.255.255",
    port: int = 9,
    unicast_host: str | None = None,
) -> bytes:
    """Send a native UDP Wake-on-LAN magic packet."""
    packet = build_magic_packet(mac)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, (broadcast, port))
        if unicast_host and unicast_host != broadcast:
            try:
                sock.sendto(packet, (unicast_host, port))
            except OSError:
                pass
    return packet


def probe_tcp(host: str, port: int, timeout: float = 1.5) -> bool:
    """Return True if a TCP connection to `(host, port)` succeeds."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def ssh_command_prefix(
    node: DeviceNode,
    *,
    jump_hosts: tuple[DeviceNode, ...] | list[DeviceNode] = (),
    timeout_s: int = 5,
    ssh_bin: str | None = None,
) -> list[str]:
    endpoint = node.ssh
    if endpoint is None:
        raise WakeError(f"ci-local: node '{node.name}' has no SSH transport")
    binary = ssh_bin or os.environ.get("CI_LOCAL_SSH_BIN", "ssh")
    cmd = [
        binary,
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={timeout_s}",
        "-o",
        "StrictHostKeyChecking=accept-new",
    ]
    if endpoint.port != 22:
        cmd.extend(["-p", str(endpoint.port)])
    jumps = [h.ssh.target for h in jump_hosts if h.ssh is not None]
    if jumps:
        cmd.extend(["-J", ",".join(jumps)])
    cmd.append(endpoint.target)
    return cmd


def probe_ssh(
    node: DeviceNode,
    *,
    timeout: float = 3.0,
    jump_hosts: tuple[DeviceNode, ...] | list[DeviceNode] = (),
    ssh_bin: str | None = None,
) -> bool:
    """Fast non-interactive SSH liveness probe."""
    if node.is_local_host:
        return True
    cmd = ssh_command_prefix(
        node,
        jump_hosts=jump_hosts,
        timeout_s=max(1, int(timeout)),
        ssh_bin=ssh_bin,
    )
    cmd.append("true")
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout + 2.0,
        )
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def run_power_hook(node: DeviceNode) -> subprocess.CompletedProcess[str]:
    endpoint = node.ssh
    env = dict(os.environ)
    env["CI_LOCAL_WAKE_NODE"] = node.name
    if endpoint is not None:
        env["CI_LOCAL_WAKE_HOST"] = endpoint.host
        env["CI_LOCAL_WAKE_USER"] = endpoint.user
    return subprocess.run(
        node.wake.power_hook,
        shell=True,
        env=env,
        capture_output=True,
        text=True,
    )


def wake_node(
    node: DeviceNode,
    *,
    timeout_s: float = 90.0,
    poll_interval_s: float = 2.0,
    unlock_session: bool = False,
    jump_hosts: tuple[DeviceNode, ...] | list[DeviceNode] = (),
    ssh_probe_fn: Callable[[DeviceNode], bool] | None = None,
    tcp_probe_fn: Callable[[str, int, float], bool] | None = None,
    wol_send_fn: Callable[..., bytes] | None = None,
    hook_runner_fn: Callable[[DeviceNode], subprocess.CompletedProcess[str]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> WakeResult:
    """Ensure a host node is awake, sending WoL/power hook and detecting initrd LUKS."""
    started = time.monotonic()
    if node.is_local_host:
        return WakeResult(
            node=node.name,
            state="already-awake",
            elapsed_s=0.0,
            message=f"{node.name} is the local host",
        )

    endpoint = node.ssh
    if endpoint is None:
        return WakeResult(
            node=node.name,
            state="error",
            elapsed_s=0.0,
            message=f"{node.name} has no SSH endpoint to wake",
        )

    probe_ssh_call = ssh_probe_fn or (lambda n: probe_ssh(n, jump_hosts=jump_hosts))
    probe_tcp_call = tcp_probe_fn or probe_tcp
    send_wol_call = wol_send_fn or send_wol
    run_hook_call = hook_runner_fn or run_power_hook

    # 1. Fast SSH probe
    if probe_ssh_call(node):
        unlocked = _maybe_unlock_session(node, unlock_session, jump_hosts)
        return WakeResult(
            node=node.name,
            state="already-awake",
            elapsed_s=round(time.monotonic() - started, 3),
            message=f"{node.name} ({endpoint.host}) is already awake",
            session_unlocked=unlocked,
        )

    # Check if already sitting at initrd LUKS prompt before sending packets
    initrd_port = node.wake.initrd_ssh_port
    if initrd_port and not probe_tcp_call(endpoint.host, endpoint.port, 1.0):
        if probe_tcp_call(endpoint.host, initrd_port, 1.0):
            return WakeResult(
                node=node.name,
                state="initrd-luks-locked",
                elapsed_s=round(time.monotonic() - started, 3),
                initrd_port=initrd_port,
                message=(
                    f"{node.name} is waiting at initrd LUKS unlock on "
                    f"{endpoint.host}:{initrd_port}; run "
                    f"`ssh -p {initrd_port} root@{endpoint.host}` to unlock"
                ),
            )

    if not node.wake.can_wake:
        return WakeResult(
            node=node.name,
            state="unwakeable",
            elapsed_s=round(time.monotonic() - started, 3),
            message=(
                f"{node.name} ({endpoint.host}) did not answer SSH and has no "
                "wake.wol_mac or wake.power_hook configured"
            ),
        )

    # 2. Send WoL magic packet and/or run power_hook
    wol_sent = False
    hook_ran = False
    if node.wake.wol_mac:
        send_wol_call(
            node.wake.wol_mac,
            broadcast=node.wake.broadcast,
            port=node.wake.wol_port,
            unicast_host=endpoint.host,
        )
        wol_sent = True

    if node.wake.power_hook:
        proc = run_hook_call(node)
        hook_ran = True
        if proc.returncode != 0:
            return WakeResult(
                node=node.name,
                state="error",
                elapsed_s=round(time.monotonic() - started, 3),
                wol_sent=wol_sent,
                power_hook_ran=True,
                message=(
                    f"{node.name} power_hook failed (exit {proc.returncode}): "
                    f"{proc.stderr.strip() or proc.stdout.strip()}"
                ),
            )

    # 3. Poll SSH port and detect initrd LUKS port
    deadline = started + timeout_s
    ssh_port = endpoint.port or node.wake.ssh_port
    while True:
        if probe_tcp_call(endpoint.host, ssh_port, 1.5) and probe_ssh_call(node):
            unlocked = _maybe_unlock_session(node, unlock_session, jump_hosts)
            elapsed = round(time.monotonic() - started, 3)
            return WakeResult(
                node=node.name,
                state="woken",
                elapsed_s=elapsed,
                wol_sent=wol_sent,
                power_hook_ran=hook_ran,
                session_unlocked=unlocked,
                message=f"{node.name} ({endpoint.host}) is up in {elapsed:.1f} s",
            )

        if initrd_port and probe_tcp_call(endpoint.host, initrd_port, 1.0):
            elapsed = round(time.monotonic() - started, 3)
            return WakeResult(
                node=node.name,
                state="initrd-luks-locked",
                elapsed_s=elapsed,
                wol_sent=wol_sent,
                power_hook_ran=hook_ran,
                initrd_port=initrd_port,
                message=(
                    f"{node.name} booted to initrd LUKS unlock on "
                    f"{endpoint.host}:{initrd_port}; run "
                    f"`ssh -p {initrd_port} root@{endpoint.host}` to unlock"
                ),
            )

        if time.monotonic() >= deadline:
            elapsed = round(time.monotonic() - started, 3)
            return WakeResult(
                node=node.name,
                state="timeout",
                elapsed_s=elapsed,
                wol_sent=wol_sent,
                power_hook_ran=hook_ran,
                message=(
                    f"{node.name} ({endpoint.host}:{ssh_port}) did not answer SSH "
                    f"within {int(timeout_s)} s"
                ),
            )
        sleep_fn(poll_interval_s)


def _maybe_unlock_session(
    node: DeviceNode,
    unlock_session: bool,
    jump_hosts: tuple[DeviceNode, ...] | list[DeviceNode],
) -> bool:
    if not unlock_session or not node.wake.unlock_session_cmd:
        return False
    cmd = ssh_command_prefix(node, jump_hosts=jump_hosts)
    cmd.append(node.wake.unlock_session_cmd)
    proc = subprocess.run(cmd, capture_output=True, text=True)
    return proc.returncode == 0
