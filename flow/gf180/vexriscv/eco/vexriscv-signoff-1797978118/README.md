# net12 antenna ECO (vexriscv-signoff-1797978118)

One-off ECO artifacts for the gf180 vexriscv M1 signoff.  `patch_net12.py`
inserts `ANTENNA_33` under the long M2 trunk of net12 plus a single `Via1_VV`
so the diode diffusion enters the M2 antenna node (side-area ratio
603.68 -> ~36.5).  Root cause and rationale: `docs/gf180_migration.md` §3
"net12 天线违例的根因与 ECO 处置".

Regenerate the working inputs (the gitignored `45-openroad-detailedrouting/`
directory) with:

```sh
RUN=flow/gf180/vexriscv/runs/vexriscv-signoff-1797978118
D=flow/gf180/vexriscv/eco/vexriscv-signoff-1797978118/45-openroad-detailedrouting
mkdir -p $D && cp $RUN/45-openroad-detailedrouting/{vexriscv.odb,vexriscv.def,vexriscv.nl.v,vexriscv.pnl.v,vexriscv.sdc,state_out.json} $D/
nix-shell deps/librelane --run "openroad -python -no_splash -exit flow/gf180/vexriscv/eco/vexriscv-signoff-1797978118/patch_net12.py"
nix-shell deps/librelane --run "openroad -no_splash -exit flow/gf180/vexriscv/eco/vexriscv-signoff-1797978118/write_views_eco.tcl"
# then repoint the state json at the regenerated files and resume librelane
# --from Odb.RemoveRoutingObstructions (see docs/gf180_migration.md §3)
```
