"""Tests for Wake-on-LAN magic packets, power hooks, SSH probes, and port-2222 initrd detection."""

from __future__ import annotations

import socket
import subprocess
import threading
from pathlib import Path

import pytest

from ci_local.devices import DeviceNode, WakeConfig
from ci_local.wake import WakeError, build_magic_packet, send_wol, wake_node


def test_build_magic_packet_bytes_and_validation() -> None:
    pkt = build_magic_packet("aa:bb:cc:dd:ee:ff")
    assert len(pkt) == 102
    assert pkt[:6] == b"\xff" * 6
    assert pkt[6:] == bytes.fromhex("aabbccddeeff") * 16
    assert build_magic_packet("AA-BB-CC-DD-EE-FF") == pkt

    with pytest.raises(WakeError, match="invalid MAC"):
        build_magic_packet("not-a-mac")


def test_send_wol_real_udp_socket() -> None:
    received: list[bytes] = []
    ready = threading.Event()

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        listener.settimeout(3.0)

        def _recv() -> None:
            ready.set()
            data, _ = listener.recvfrom(1024)
            received.append(data)

        thread = threading.Thread(target=_recv, daemon=True)
        thread.start()
        ready.wait(timeout=2.0)

        sent = send_wol("12:34:56:78:9a:bc", broadcast="127.0.0.1", port=port)
        thread.join(timeout=3.0)

    assert len(received) == 1
    assert received[0] == sent
    assert len(received[0]) == 102
    assert received[0][:6] == b"\xff" * 6


def test_wake_already_awake_skips_wol() -> None:
    node = DeviceNode(
        name="FRACTAL-NORTH",
        kind="host",
        transport="ssh://agent@192.168.50.67",
        wake=WakeConfig(wol_mac="aa:bb:cc:dd:ee:ff"),
    )
    wol_calls: list[str] = []
    res = wake_node(
        node,
        ssh_probe_fn=lambda _n: True,
        wol_send_fn=lambda mac, **_kw: (wol_calls.append(mac), b"")[1],
    )
    assert res.state == "already-awake"
    assert res.ready
    assert not wol_calls


def test_wake_sends_wol_and_power_hook_then_polls_ssh() -> None:
    node = DeviceNode(
        name="FRACTAL-NORTH",
        kind="host",
        transport="ssh://agent@192.168.50.67",
        wake=WakeConfig(
            wol_mac="aa:bb:cc:dd:ee:ff",
            broadcast="192.168.50.255",
            power_hook="echo power-on",
            initrd_ssh_port=2222,
        ),
    )
    attempts = {"ssh": 0, "tcp": 0}
    events: list[str] = []

    def fake_ssh(_n: DeviceNode) -> bool:
        attempts["ssh"] += 1
        return attempts["ssh"] >= 2

    def fake_tcp(_host: str, port: int, _timeout: float) -> bool:
        if port == 22:
            attempts["tcp"] += 1
            return attempts["tcp"] >= 2
        return False

    def fake_wol(mac: str, **_kw) -> bytes:
        events.append(f"wol:{mac}")
        return build_magic_packet(mac)

    def fake_hook(n: DeviceNode) -> subprocess.CompletedProcess[str]:
        events.append(f"hook:{n.name}")
        return subprocess.CompletedProcess(["sh"], 0, stdout="ok", stderr="")

    res = wake_node(
        node,
        timeout_s=10.0,
        poll_interval_s=0.01,
        ssh_probe_fn=fake_ssh,
        tcp_probe_fn=fake_tcp,
        wol_send_fn=fake_wol,
        hook_runner_fn=fake_hook,
        sleep_fn=lambda _s: None,
    )
    assert res.state == "woken"
    assert res.ready
    assert res.wol_sent
    assert res.power_hook_ran
    assert events == ["wol:aa:bb:cc:dd:ee:ff", "hook:FRACTAL-NORTH"]


def test_wake_detects_initrd_luks_port_via_real_tcp_socket(
    tmp_path: Path, run_cli, isolated_env: dict[str, str]
) -> None:
    # Bind a real local TCP listener to simulate stage-1 initrd SSH on port 2222,
    # and pick an unused closed port to simulate closed port 22.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as closed_probe:
        closed_probe.bind(("127.0.0.1", 0))
        closed_ssh_port = closed_probe.getsockname()[1]

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as initrd_srv:
        initrd_srv.bind(("127.0.0.1", 0))
        initrd_srv.listen(4)
        initrd_port = initrd_srv.getsockname()[1]

        devices = tmp_path / "devices.toml"
        devices.write_text(
            f"""local_node = "mbp21"

[nodes.mbp21]
kind = "host"
transport = "local"

[nodes.FRACTAL-NORTH]
kind = "host"
transport = "ssh://agent@127.0.0.1:{closed_ssh_port}"
wake = {{ wol_mac = "aa:bb:cc:dd:ee:ff", broadcast = "127.0.0.1", wol_port = 9999, initrd_ssh_port = {initrd_port} }}
""",
            encoding="utf-8",
        )

        # Point CI_LOCAL_SSH_BIN at `false` so SSH probe fails immediately without touching system ssh.
        env = dict(isolated_env)
        env["CI_LOCAL_SSH_BIN"] = "false"
        res = run_cli(
            tmp_path,
            [
                "wake",
                "FRACTAL-NORTH",
                "--devices",
                str(devices),
                "--timeout",
                "5",
                "--poll",
                "0.05",
            ],
            extra_env=env,
        )

    assert res.returncode == 2
    assert "initrd LUKS unlock" in res.stdout
    assert f"ssh -p {initrd_port} root@127.0.0.1" in res.stdout
