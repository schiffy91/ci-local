{
  description = "ci-local: device-graph local, remote, container, and VM CI orchestrator";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" "aarch64-darwin" ];
      each = body: nixpkgs.lib.genAttrs systems (system: body nixpkgs.legacyPackages.${system});
      pySrc = pkgs: pkgs.lib.fileset.toSource {
        root = ./.;
        fileset = pkgs.lib.fileset.unions [
          ./ci-local.py
          ./pyproject.toml
          ./src
          ./tests
        ];
      };
    in {
      packages = each (pkgs: rec {
        ci-local = import ./package.nix { inherit pkgs; };
        default = ci-local;
      });

      devShells = each (pkgs: {
        default = pkgs.mkShell {
          packages = [
            (pkgs.python3.withPackages (ps: [ ps.pytest ]))
            pkgs.ruff
            pkgs.git
            pkgs.gh
            pkgs.openssh
          ];
        };
      });

      # The tool against a repository of its own, plus unit/integration pytest and ruff checks.
      # A repository that uses the tool builds the same check against its table and workflow:
      #   import "${inputs.ci-local}/tests/ci_local.nix" { inherit pkgs; table = ./.github/ci/local.json; workflow = ./.github/workflows/checks.yml; jobs = [ "lint" "checks" ]; }
      checks = each (pkgs: {
        ci-local = import ./tests/ci_local.nix { inherit pkgs; };
        pytest = pkgs.runCommand "ci-local-pytest" {
          nativeBuildInputs = [
            (pkgs.python3.withPackages (ps: [ ps.pytest ]))
            pkgs.git
          ];
        } ''
          export HOME=$TMPDIR/home
          export CI_LOCAL_DEVICES=none
          mkdir -p "$HOME"
          cp -r ${pySrc pkgs} "$TMPDIR/src"
          chmod -R u+w "$TMPDIR/src"
          cd "$TMPDIR/src"
          pytest -q
          touch "$out"
        '';
        ruff = pkgs.runCommand "ci-local-ruff" {
          nativeBuildInputs = [ pkgs.ruff ];
        } ''
          cd ${pySrc pkgs}
          ruff check --no-cache src tests ci-local.py
          ruff format --check --no-cache src tests ci-local.py
          touch "$out"
        '';
      });
    };
}
