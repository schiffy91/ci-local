# ci-local

A job your own machines have already passed for a commit is not run again by GitHub.

`ci-local` runs jobs across local hosts, remote SSH peers, Podman containers, and ephemeral `svm` VMs using either a repository's schema-2 `.github/ci/fleet.toml` or a legacy `.github/ci/local.json` (or `ci/local.json`). It wakes sleeping hosts on demand, mounts explicitly selected caches, deduplicates work across commits and concurrent invocations, records receipts per content-addressed input digest, and posts `local/<platform>/<job>` GitHub commit statuses before the branch moves.

```bash
ci-local plan [--target ...] [--cache ...] [--json]
ci-local wake <node>
ci-local run [--parallel] [--wake] [--cache ...] [--no-cache] [--target ...] [--remote NAME] [JOB...]
ci-local status [--json]
ci-local publish [--remote NAME]
ci-local push [--remote NAME] [GIT_PUSH_ARGS...]
```

## Backwards compatibility

Existing `ci/local.json` and `.github/ci/local.json` job tables, `"light": true` groups, clean-tree enforcement, `local/<platform>/<job>` commit statuses, failure retraction, and `refs/ci-local/<sha>` holding-ref pushes behave as before.

Remote detection never hardcodes `origin`. Pass `--remote <name>`, or let `ci-local` pick the remote named `github`, the branch's GitHub tracking remote, or a `github.com` remote URL before falling back to `origin`.

## Device graph

Configure reachable hosts, containers, and VMs in `~/.config/ci-local/devices.toml`, `/etc/ci-local/devices.toml`, `$CI_LOCAL_DEVICES`, or `--devices <path>`. Without a devices file, `ci-local` synthesizes the local host automatically.

```toml
schema = 1
local_node = "mbp21"

[nodes.mbp21]
kind = "host"
transport = "local"
cpus = 10
ram_gib = 64
locks = ["gui:cocoa"]
capabilities = { os = ["macos"], arch = ["arm64"], gpu = ["apple-metal"], isolation = ["bare-metal", "sandbox"] }

[nodes.FRACTAL-NORTH]
kind = "host"
transport = "ssh://agent@192.168.50.67"
cpus = 16
ram_gib = 62
locks = ["gpu:nvidia", "display:wayland"]
capabilities = { os = ["linux"], arch = ["x86_64"], gpu = ["nvidia-cuda"], display = ["wayland"], isolation = ["bare-metal", "sandbox"] }
wake = { wol_mac = "aa:bb:cc:dd:ee:ff", broadcast = "192.168.50.255", initrd_ssh_port = 2222 }

[nodes.podman-linux-x64]
kind = "podman"
parent = "FRACTAL-NORTH"
cpus = 16
ram_gib = 48
image = "btrc-devcontainer:latest"
bind_mounts = ["/nix/store:/nix/store:ro"]
extra_args = ["--init", "--security-opt", "seccomp=unconfined"]
capabilities = { os = ["linux"], arch = ["x86_64"], isolation = ["sandbox"] }

[nodes.win11-dev-x64]
kind = "svm"
parent = "FRACTAL-NORTH"
cpus = 8
ram_gib = 24
vm_dir = "/var/lib/svm/win11-dev-x64"
vm_image = "windows11-x64-btrc"
checkpoint = "win11-dev-ready"
guest_shell = "pwsh"
shared_caches = ["btrcc", "zig", "msys2", "pip"]
capabilities = { os = ["windows"], arch = ["x86_64"], isolation = ["vm-ephemeral"] }
```

`parent` expresses containment (`mbp21 -> FRACTAL-NORTH -> win11-dev-x64`), and optional `[[edges]]` entries add multi-hop SSH jump routes. Remote SSH runs stream a clean `git bundle` into a throwaway worktree on the remote host and delete it on exit so remote checkouts stay clean.

## Wake and LUKS detection

`ci-local wake <node>` (and `ci-local run --wake`) runs:

1. Fast non-interactive SSH probe.
2. Native Python UDP Wake-on-LAN magic packet (`wake.wol_mac`) and/or `wake.power_hook`.
3. Polling of SSH port 22 while checking `wake.initrd_ssh_port` (such as 2222). If the host stops at stage-1 LUKS unlock, `ci-local` exits with code 2 and prints the `ssh -p <port>` unlock command.

## Explicit cache selection

Declare named caches in `[caches.<name>]` inside `fleet.toml` with `scope` (`host`, `shared-ro`, `shared-rw`, or `ephemeral-overlay`), `path` or `url`, `mount`, `env`, and invalidation `key`.

- `--cache default`: attach all declared caches for each job.
- `--cache btrcc,nix-store`: attach only the named caches.
- `--no-cache` or `--cache none`: strict cold run; cache env vars are unset and `cache_mode = "none"` is recorded in the receipt.

Selected caches are exported as environment variables on bare-metal/SSH runs, passed as `-v` mounts to Podman, and passed as `--share` arguments to `svm run-ephemeral`.

## Three-layer deduplication

1. Content-addressed input digest: hashes the full git tree (or optional per-job `inputs = [...]` globs), job command, allowlisted environment variables, capability profile, VM checkpoint digest, container image digest, and cache mode. Rebased, amended, or cherry-picked commits with matching inputs reuse existing passes.
2. Shared receipt index: reads and writes repo receipts in `<git-common-dir>/ci-local/trees/<tree>/`, shared digests in `~/.cache/ci-local/receipts/`, git notes in `refs/notes/ci-local`, and (with `--check-github`) GitHub commit statuses on commits sharing the same tree hash.
3. In-flight lease dedupe: holds an atomic `fcntl.flock` lockfile per `(input_hash, profile)` with live PID and log path metadata. A second concurrent `ci-local run` for the same digest attaches to the live log stream and awaits the first run's exit code instead of duplicating the job.

## Reusable workflow

`.github/workflows/local-passes.yml` reads a commit's statuses (for a pull request, its head commit), trusts only statuses posted by the repository's owner, and outputs the passing `local/*` contexts as JSON:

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
      - name: run every check
        if: ${{ !contains(fromJSON(needs.local.outputs.passed), 'local/linux-x86_64/checks') }}
        run: ci/checks.sh
```

## Installing and testing

`ci-local` uses only the Python 3.11+ standard library at runtime, plus `git`, `gh`, and `ssh`.

```bash
make test
make lint
./ci/checks.sh
```
