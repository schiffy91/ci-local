{ pkgs }:
let
  src = pkgs.lib.fileset.toSource {
    root = ./.;
    fileset = pkgs.lib.fileset.unions [
      ./ci-local.py
      ./src
    ];
  };
in
pkgs.writeShellApplication {
  name = "ci-local";
  runtimeInputs = [ pkgs.git pkgs.gh pkgs.python3 pkgs.openssh ];
  text = ''exec python3 -P ${src}/ci-local.py "$@"'';
}
