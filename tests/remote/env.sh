#!/usr/bin/env bash
# (copied to myserver as /tmp/glance-run-env.sh) run a command with glance's test tools (python+websocket-client, bwrap, pasta, chromium, git, ip)
exec nix --extra-experimental-features "nix-command flakes" shell --impure --expr '
  with import (builtins.getFlake "github:NixOS/nixpkgs/nixos-unstable") {};
  buildEnv { name = "glance-test"; paths = [ (python3.withPackages (p: [ p.websocket-client ])) bubblewrap passt chromium git iproute2 ]; }' -c "$@"
