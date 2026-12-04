{
  description = "litex-tapeout: LibreLane with the Difetto DFT plugin in one shell";

  # The reverse of using difetto's own shell: this flake owns the composition.
  # Both dependencies are the pinned submodules, so the shell the flow uses is
  # the one this repository describes, not whatever the two upstream flakes
  # happen to resolve to today.
  #
  # `difetto.inputs.librelane.follows = "librelane"` is the important line: it
  # builds the Yosys plugin and the LibreLane plugin against *our* LibreLane
  # checkout. Without it, difetto would drag in github HEAD and the flow would
  # run two different LibreLane versions.
  # `path:` would copy the submodule directory *including* its `.git` file, and
  # nix then chases that gitfile into the superproject and fails to resolve the
  # flake ("path '/flake.nix' does not exist"). Referring to them as git refs is
  # what the submodules actually are.
  inputs = {
    librelane.url = "git+file:./deps/librelane";
    difetto.url = "git+file:./deps/difetto";
    # build the Yosys and LibreLane plugins against OUR LibreLane, not the
    # github revision difetto's own lock happens to pin
    difetto.inputs.librelane.follows = "librelane";
  };

  outputs = {
    self,
    librelane,
    difetto,
    ...
  }: let
    nix-eda = librelane.inputs.nix-eda;
    nixpkgs = nix-eda.inputs.nixpkgs;
    lib = nixpkgs.lib;

    # difetto's overlay adds the scan-optimisation OpenROAD patch, `yosys-difetto`
    # (the Yosys build that carries `sdff_cut`) and the LibreLane plugin package.
    mkPkgs = system:
      (librelane.legacyPackages.${system}).extend (lib.composeManyExtensions [
        difetto.overlays.default
      ]);

    # `yosys-difetto` is the plugin (`share/yosys/plugins/difetto.so`), not a
    # yosys binary: the plugin has to match the yosys that loads it, and the
    # system yosys does not (undefined symbol: Yosys::Pass::formatted_help()).
    # Joining the two derivations in one prefix is what nixpkgs expects for a
    # yosys plugin, and it needs neither LibreLane nor OpenROAD -- so this is the
    # cheap way to run `sdff_cut` (minutes, not a patched-OpenROAD rebuild).
    # It reuses difetto's whole overlay because the plugin's derivation needs
    # `quaigh` and friends from it; that overlay also patches OpenROAD, but a
    # shell that only names yosys never builds it, so the cheap path stays cheap.
    mkYosys = system: let
      pkgs = mkPkgs system;
    in
      pkgs.symlinkJoin {
        name = "yosys-difetto";
        paths = [pkgs.yosys pkgs.yosys-difetto];
      };

    # The ATPG half of the chain is not in LibreLane's package set: `quaigh`
    # (analytic ATPG) and `nl2bench` (cutaway netlist -> BENCH) live in
    # difetto's own `legacyPackages`, which is also where the pyosys version
    # matching the plugin's yosys (0.62) comes from. Pulling them from there
    # means the cut shell runs exactly the tools difetto's flow runs.
    mkDftTools = system: let
      pkgs' = difetto.legacyPackages.${system};
    in {
      inherit (pkgs') quaigh;
      python = pkgs'.python3.withPackages (ps: [ps.nl2bench ps.pyosys ps.pyyaml]);
    };

    mkShell = system: let
      pkgs = mkPkgs system;
    in
      # LibreLane's shell already carries openroad, yosys, the Python
      # interpreter and LibreLane itself; the overlay above replaces openroad and
      # adds yosys-difetto, and `librelane-plugins` is what makes LibreLane load
      # the DFT steps.
      #
      # `librelane-shell` is `devshell.mkShell`, an old-style derivation with
      # `overrideDerivation` and no `overrideAttrs`, so a shellHook cannot be
      # appended here.  The plugin path travels as an environment entry instead:
      # create-shell.nix forwards `extra-env` to `devshell.mkShell`, which
      # exports each name/value pair.  It points at the plugin derivation rather
      # than `command -v yosys` because env values are expanded when the shell is
      # built, not when it starts.
      pkgs.librelane-shell.override {
        extra-packages = with pkgs; [
          yosys-difetto
          openroad
          python3
        ];
        librelane-plugins = ps: with ps; [librelane-plugin-difetto];
        extra-env = [
          {
            name = "DIFETTO_PLUGIN";
            value = "${pkgs.yosys-difetto}/share/yosys/plugins/difetto.so";
          }
        ];
      };
  in {
    devShells = nix-eda.forAllSystems (system: let
      pkgs = mkPkgs system;
    in {
      default = mkShell system;
      # Everything the DFT chain needs and nothing else: the matching yosys with
      # the difetto passes (`boundary_scan`/`scan_replace`/`sdff_cut`), quaigh,
      # and the python that carries nl2bench + pyosys for the BENCH export.
      # The plugin has to be named explicitly: `plugin -i difetto` looks under
      # the datadir compiled into the yosys binary (its own store path), not the
      # merged prefix, so the pass would appear to be missing.
      cut = pkgs.mkShell {
        packages = [
          (mkYosys system)
          (mkDftTools system).quaigh
          (mkDftTools system).python
        ];
        shellHook = ''
          export DIFETTO_PLUGIN="$(dirname "$(command -v yosys)")/../share/yosys/plugins/difetto.so"
          echo "yosys + difetto: yosys -m \$DIFETTO_PLUGIN -p 'help sdff_cut'"
          echo "ATPG: nl2bench --msb-first cut.v --lib-file <liberty> --output cut.bench && quaigh atpg --output tvs.txt cut.bench"
        '';
      };
    });

    # The two artefacts worth naming individually: the Yosys that has `sdff_cut`
    # and the LibreLane plugin directory, so a caller does not have to enter a
    # shell just to run one command.
    packages = nix-eda.forAllSystems (system: let
      pkgs = mkPkgs system;
    in {
      inherit (pkgs) yosys-difetto;
      # yosys with the plugin in one prefix: what actually runs the pass
      yosys-difetto-bin = mkYosys system;
    });

    formatter = nix-eda.forAllSystems (system:
      (mkPkgs system).alejandra);
  };
}
