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

    mkShell = system: let
      pkgs = mkPkgs system;
    in
      # LibreLane's shell already carries openroad, yosys, the Python
      # interpreter and LibreLane itself; the overlay above replaces openroad and
      # adds yosys-difetto, and `librelane-plugins` is what makes LibreLane load
      # the DFT steps.
      pkgs.librelane-shell.override {
        extra-packages = with pkgs; [
          yosys-difetto
          openroad
          python3
        ];
        librelane-plugins = ps: with ps; [librelane-plugin-difetto];
      };
  in {
    devShells = nix-eda.forAllSystems (system: {
      default = mkShell system;
    });

    # The two artefacts worth naming individually: the Yosys that has `sdff_cut`
    # and the LibreLane plugin directory, so a caller does not have to enter a
    # shell just to run one command.
    packages = nix-eda.forAllSystems (system: let
      pkgs = mkPkgs system;
    in {
      inherit (pkgs) yosys-difetto;
    });

    formatter = nix-eda.forAllSystems (system:
      (mkPkgs system).alejandra);
  };
}
