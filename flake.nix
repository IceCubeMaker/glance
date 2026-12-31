{
  description = "glance: an AI agent harness that shows what the agents do as pictures (zoomable map, tasks, action icons)";

  inputs.nixpkgs.url = "github:nixos/nixpkgs/nixos-unstable";

  outputs =
    { self, nixpkgs }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];
      forAll = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      packages = forAll (pkgs: {
        default = self.packages.${pkgs.stdenv.hostPlatform.system}.glance;
        glance =
          let
            pythonEnv = pkgs.python3.withPackages (p: [ p.anthropic ]);
            src = pkgs.runCommand "glance-src" { } ''
              mkdir -p $out
              cp -r ${./glance} $out/glance
              cp -r ${./web} $out/web
              cp -r ${./fixtures} $out/fixtures
              cp ${./providers.json} $out/providers.json
            '';
          in
          pkgs.writeShellApplication {
            name = "glance";
            # agent commands run under bubblewrap + pasta (own network namespace)
            runtimeInputs = [
              pkgs.bubblewrap
              pkgs.socat # Claude Code's own sandbox needs it next to bubblewrap
              pkgs.passt
              pkgs.iproute2
              pkgs.git
              pkgs.ripgrep
              pkgs.python3Packages.vulture
              pkgs.ruff
              pkgs.python3Packages.mypy
              pkgs.deadnix
              pkgs.nodejs
              pkgs.eslint
              pkgs.typescript
            ];
            text = ''
              export GLANCE_PASTA=${pkgs.passt}/bin/pasta
              cd ${src}
              exec ${pythonEnv}/bin/python3 -m glance.server "$@"
            '';
          };
      });

      apps = forAll (pkgs: {
        default = {
          type = "app";
          program = "${self.packages.${pkgs.stdenv.hostPlatform.system}.glance}/bin/glance";
        };
      });
    };
}
