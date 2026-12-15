{
  description = "media-vote: Jellyfin users rate what they watched; the owner approves deletions one title at a time";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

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
        default = pkgs.callPackage ./nix/package.nix { };
      });

      nixosModules.default = import ./nix/module.nix self;

      checks = forAll (pkgs: {
        # The package build runs the whole test suite (pytestCheckHook).
        tests = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
        # The module evaluates with its defaults plus the required options.
        module =
          let
            sys = nixpkgs.lib.nixosSystem {
              inherit (pkgs.stdenv.hostPlatform) system;
              modules = [
                self.nixosModules.default
                {
                  services.media-vote = {
                    enable = true;
                    domain = "vote.example.org";
                    libraryRoot = "/srv/media";
                    pathMap."/data" = "/srv/media";
                    notifyCommand = "/run/current-system/sw/bin/true";
                  };
                  boot.loader.grub.enable = false;
                  fileSystems."/" = {
                    device = "none";
                    fsType = "tmpfs";
                  };
                  system.stateVersion = "26.05";
                }
              ];
            };
            units = sys.config.environment.etc."systemd/system".source;
          in
          # The layout and privilege rules the README promises, checked on the generated units.
          pkgs.runCommand "media-vote-module-eval" { } ''
            set -eu
            absent() { if grep -q "$@"; then echo "unexpected: $*" >&2; exit 1; fi; }
            web=${units}/media-vote-web.service
            notify=${units}/media-vote-notify.service
            setup=${units}/media-vote-setup.service
            grep -q '^ReadWritePaths=/var/lib/media-vote/db$' $web
            absent '^ReadWritePaths=.*/var/lib/media-vote\( \|$\)' $web
            grep -q '^User=media-vote-web$' $web
            grep -q -- '--owner media-vote$' $notify
            absent 'media-vote-web' $notify
            grep -q '^CapabilityBoundingSet=$' $notify
            grep -q '^ReadWritePaths=/var/lib/media-vote$' $notify
            grep -q -- '--state-dir /var/lib/media-vote setup-state --user media-vote --group media-vote --notify-group media-vote-notify$' $setup
            absent 'chmod\|chgrp\|chown\|install ' $setup
            cat $web $notify $setup > $out
          '';
      });

      devShells = forAll (pkgs: {
        default = pkgs.mkShell {
          packages = [
            (pkgs.python3.withPackages (ps: [
              ps.flask
              ps.waitress
              ps.cryptography
              ps.pytest
            ]))
          ];
        };
      });
    };
}
