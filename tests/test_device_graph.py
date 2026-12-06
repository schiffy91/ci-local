"""Tests for device-graph topology, multi-hop resolution, wake hops, and capability matching."""

from __future__ import annotations

from pathlib import Path

import pytest

from ci_local.devices import DeviceGraphError, load_devices_toml
from ci_local.manifest import JobSpec

SAMPLE_DEVICES_TOML = """schema = 1
local_node = "mbp21"

[nodes.mbp21]
kind = "host"
transport = "local"
tier = "owned"
cpus = 10
ram_gib = 64
locks = ["gui:cocoa"]
capabilities = { os = ["macos"], arch = ["arm64"], gpu = ["apple-metal"], isolation = ["bare-metal", "sandbox"] }

[nodes.FRACTAL-NORTH]
kind = "host"
transport = "ssh://agent@192.168.50.67"
tier = "owned"
cpus = 16
ram_gib = 62
online = false
locks = ["gpu:nvidia", "display:wayland"]
capabilities = { os = ["linux"], arch = ["x86_64"], gpu = ["nvidia-cuda"], display = ["wayland"], isolation = ["bare-metal", "sandbox"] }
wake = { wol_mac = "aa:bb:cc:dd:ee:ff", broadcast = "192.168.50.255", initrd_ssh_port = 2222 }

[nodes.podman-linux-x64]
kind = "podman"
parent = "FRACTAL-NORTH"
tier = "owned"
cpus = 16
ram_gib = 48
image = "btrc-devcontainer:latest"
bind_mounts = ["/nix/store:/nix/store:ro"]
extra_args = ["--init", "--security-opt", "seccomp=unconfined"]
capabilities = { os = ["linux"], arch = ["x86_64"], isolation = ["sandbox"] }

[nodes.win11-dev-x64]
kind = "svm"
parent = "FRACTAL-NORTH"
tier = "owned"
cpus = 8
ram_gib = 24
vm_dir = "/var/lib/svm/win11-dev-x64"
vm_image = "windows11-x64-btrc"
checkpoint = "win11-dev-ready"
guest_shell = "pwsh"
shared_caches = ["btrcc", "zig", "msys2"]
capabilities = { os = ["windows"], arch = ["x86_64"], isolation = ["vm-ephemeral"] }

[nodes.hetzner-cax31]
kind = "host"
transport = "ssh://ci@10.0.0.5"
tier = "hetzner"
cpus = 8
ram_gib = 16
capabilities = { os = ["linux"], arch = ["arm64"], isolation = ["sandbox", "bare-metal"] }
"""


def test_multihop_containment_and_wake_hops(tmp_path: Path) -> None:
    devices_file = tmp_path / "devices.toml"
    devices_file.write_text(SAMPLE_DEVICES_TOML, encoding="utf-8")
    graph = load_devices_toml(devices_file)

    assert graph.local_node == "mbp21"
    path = [n.name for n in graph.path_to("win11-dev-x64")]
    assert path == ["mbp21", "FRACTAL-NORTH", "win11-dev-x64"]

    wake_hops = [n.name for n in graph.wake_hops("win11-dev-x64")]
    assert wake_hops == ["FRACTAL-NORTH"]
    assert graph.host_for("win11-dev-x64").name == "FRACTAL-NORTH"
    assert graph.host_for("podman-linux-x64").name == "FRACTAL-NORTH"
    assert graph.host_for("mbp21").name == "mbp21"


def test_three_hop_ssh_jump_chain(tmp_path: Path) -> None:
    devices_file = tmp_path / "devices.toml"
    devices_file.write_text(
        """local_node = "mbp21"

[nodes.mbp21]
kind = "host"
transport = "local"

[nodes.bastion]
kind = "host"
transport = "ssh://ops@bastion.lan"
wake = { power_hook = "true" }

[nodes.FRACTAL-NORTH]
kind = "host"
transport = "ssh://agent@192.168.50.67"
direct = false
wake = { wol_mac = "11:22:33:44:55:66" }

[nodes.win11-dev-x64]
kind = "svm"
parent = "FRACTAL-NORTH"
vm_dir = "/vms/win11"
guest_shell = "pwsh"
capabilities = { os = ["windows"], arch = ["x86_64"], isolation = ["vm-ephemeral"] }

[[edges]]
from = "mbp21"
to = "bastion"
via = "ssh"

[[edges]]
from = "bastion"
to = "FRACTAL-NORTH"
via = "ssh"
""",
        encoding="utf-8",
    )
    graph = load_devices_toml(devices_file)
    assert [n.name for n in graph.path_to("win11-dev-x64")] == [
        "mbp21",
        "bastion",
        "FRACTAL-NORTH",
        "win11-dev-x64",
    ]
    assert [n.name for n in graph.ssh_hops("win11-dev-x64")] == [
        "bastion",
        "FRACTAL-NORTH",
    ]
    assert [n.name for n in graph.wake_hops("win11-dev-x64")] == [
        "bastion",
        "FRACTAL-NORTH",
    ]


def test_capability_matching_trust_tiers_and_target_filters(tmp_path: Path) -> None:
    devices_file = tmp_path / "devices.toml"
    devices_file.write_text(SAMPLE_DEVICES_TOML, encoding="utf-8")
    graph = load_devices_toml(devices_file)

    win_job = JobSpec(
        name="win-native",
        run="pytest",
        requires={"os": "windows", "arch": "x86_64", "isolation": "vm-ephemeral"},
        vm_image="windows11-x64-btrc",
        resources={"cpus": 8, "ram_gib": 16},
    )
    linux_sandbox = JobSpec(
        name="unit-x64",
        run="make test",
        requires={"os": "linux", "arch": "x86_64", "isolation": "sandbox"},
        resources={"cpus": 8, "ram_gib": 16},
    )
    arm_job = JobSpec(
        name="arm64",
        run="make test",
        requires={"os": "linux", "arch": "arm64", "isolation": "sandbox"},
        resources={"cpus": 4, "ram_gib": 8},
    )

    assert graph.select_node(win_job).name == "win11-dev-x64"
    # Sandbox prefers podman over bare host when both are eligible on same tier/offline status
    assert graph.select_node(linux_sandbox).name == "podman-linux-x64"
    assert graph.select_node(arm_job).name == "hetzner-cax31"

    # Untrusted actor never schedules on owned nodes, but can use hetzner
    assert graph.select_node(win_job, actor="stranger", trusted_owner="schiffy91") is None
    assert (
        graph.select_node(arm_job, actor="stranger", trusted_owner="schiffy91").name
        == "hetzner-cax31"
    )

    # Target filter by parent host or platform
    assert graph.select_node(win_job, targets=("FRACTAL-NORTH",)).name == "win11-dev-x64"
    assert graph.select_node(win_job, targets=("mbp21",)) is None


def test_invalid_devices_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text(
        """[nodes.orphan_vm]
kind = "svm"
vm_dir = "/vms/x"
""",
        encoding="utf-8",
    )
    with pytest.raises(DeviceGraphError, match="must specify 'parent'"):
        load_devices_toml(bad)
