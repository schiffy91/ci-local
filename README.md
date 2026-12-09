# ci-local

Runs CI jobs across your local host, SSH peers, Podman containers, and ephemeral `svm` VMs, then posts GitHub commit statuses so GitHub Actions skips jobs you already passed.

`ci-local` schedules jobs from `.github/ci/fleet.toml` (schema 2) or legacy `ci/local.json` and `.github/ci/local.json`. It requires only Python 3.11+ standard library modules plus `git`, `gh`, and `ssh`.

## Commands

```sh
ci-local plan [--target ...] [--cache ...] [--json] [JOB...]
ci-local wake <node> [--devices PATH] [--timeout SEC] [--unlock-session]
ci-local run [--parallel] [--wake] [--cache ...] [--no-cache] [--target ...] [--remote NAME] [JOB...]
ci-local status [--json]
ci-local publish [--remote NAME]
ci-local push [--remote NAME] [GIT_PUSH_ARGS...]
```

## How it works

- Executes jobs on clean trees across local hosts, remote SSH peers (streaming a clean `git bundle` into a throwaway worktree), Podman containers, and `svm` ephemeral VMs.
- Wakes sleeping hosts on demand (`wake` or `run --wake`) using an SSH probe, UDP Wake-on-LAN (`wake.wol_mac`), or `wake.power_hook`. If a host pauses at stage-1 initrd LUKS unlock (`wake.initrd_ssh_port`), `ci-local` exits with code 2 and prints the unlock `ssh -p <port>` command.
- Attaches declared `[caches.<name>]` explicitly via `--cache default`, `--cache name1,name2`, or `--no-cache` (`--cache none`), mapping them to environment variables, Podman `-v` mounts, or `svm run-ephemeral --share` flags.
- Deduplicates work across rebases, amends, and concurrent runs using content-addressed input digests, shared receipts (`<git-common-dir>/ci-local/trees/`, `~/.cache/ci-local/receipts/`, `refs/notes/ci-local`, optional `--check-github`), and atomic `fcntl.flock` in-flight log attachment.
- Stays compatible with existing `local.json` tables, `"light": true` groups, failure retraction, and `refs/ci-local/<sha>` holding-ref pushes. Remote resolution checks `--remote`, `github`, the branch's tracking remote, and any `github.com` remote before falling back to `origin`.

## Device graph

Configure reachable nodes in `--devices <path>`, `$CI_LOCAL_DEVICES`, `~/.config/ci-local/devices.toml`, or `/etc/ci-local/devices.toml`. Without a file, `ci-local` synthesizes the local host automatically.

```toml
schema = 1
local_node = "mbp21"

[nodes.mbp21]
kind = "host"
transport = "local"
cpus = 10
ram_gib = 64
capabilities = { os = ["macos"], arch = ["arm64"], gpu = ["apple-metal"], isolation = ["bare-metal", "sandbox"] }

[nodes.FRACTAL-NORTH]
kind = "host"
transport = "ssh://agent@192.168.50.67"
cpus = 16
ram_gib = 62
capabilities = { os = ["linux"], arch = ["x86_64"], gpu = ["nvidia-cuda"], isolation = ["bare-metal", "sandbox"] }
wake = { wol_mac = "aa:bb:cc:dd:ee:ff", broadcast = "192.168.50.255", initrd_ssh_port = 2222 }

[nodes.podman-linux-x64]
kind = "podman"
parent = "FRACTAL-NORTH"
image = "btrc-devcontainer:latest"
capabilities = { os = ["linux"], arch = ["x86_64"], isolation = ["sandbox"] }

[nodes.win11-dev-x64]
kind = "svm"
parent = "FRACTAL-NORTH"
vm_dir = "/var/lib/svm/win11-dev-x64"
checkpoint = "win11-dev-ready"
guest_shell = "pwsh"
capabilities = { os = ["windows"], arch = ["x86_64"], isolation = ["vm-ephemeral"] }
```

## GitHub Actions integration

`.github/workflows/local-passes.yml` reads commit statuses posted by the repository owner and outputs passing `local/*` contexts as JSON:

```yaml
jobs:
  local:
    uses: schiffy91/ci-local/.github/workflows/local-passes.yml@<commit>
    permissions:
      statuses: read

  checks:
    needs: local
    if: ${{ !contains(fromJSON(needs.local.outputs.passed), 'local/linux-x86_64/checks') }}
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v4
      - run: ci/checks.sh
```

## Install, platforms, and testing

The Nix flake builds on `x86_64-linux`, `aarch64-linux`, and `aarch64-darwin` (and can dispatch to Windows guests via `svm`).

```sh
nix run github:schiffy91/ci-local -- plan
make test          # pytest suite (CI_LOCAL_DEVICES=none)
make lint          # ruff check
make format-check  # ruff format --check
./ci/checks.sh     # all flake checks
```
