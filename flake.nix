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
        # Bend 2 (bend-lang.org): proof checker for LAWS.bend/PROOF.bend; only the linux-x64 release is pinned
        bend = pkgs.stdenv.mkDerivation rec {
          pname = "bend";
          version = "2.0.41";
          src = pkgs.fetchurl {
            url = "https://github.com/bendlang/bend/releases/download/v${version}/bend-${version}-linux-x64.tar.gz";
            sha256 = "dd76436bd4f9fca944ca3a9afe5c4bfeb1d0049ec82186f174da470ffb73e25b";
          };
          nativeBuildInputs = [ pkgs.makeWrapper ];
          dontStrip = true; # a Bun-compiled binary: its embedded program must stay byte-exact
          dontPatchELF = true;
          installPhase = ''
            mkdir -p $out/libexec/bend $out/bin
            cp -r bin bend2 guide $out/libexec/bend/   # bend finds ../bend2/base.bend next to its binary
            patchelf --set-interpreter "$(cat $NIX_CC/nix-support/dynamic-linker)" $out/libexec/bend/bin/bend
            makeWrapper $out/libexec/bend/bin/bend $out/bin/bend --set BEND_NO_TELEMETRY 1
          '';
          meta.platforms = [ "x86_64-linux" ];
        };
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
            ] ++ pkgs.lib.optional (pkgs.stdenv.hostPlatform.system == "x86_64-linux")
              self.packages.${pkgs.stdenv.hostPlatform.system}.bend;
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
