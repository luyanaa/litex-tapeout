"""The whole DFT chain on a small design, assembled end to end.

Section 18.7 of ``docs/dft_integration.md`` recorded the gap this file closes:
every artefact set that had been assembled came from a run that *skipped*
boundary scan, so the assembler refused it -- correctly -- and nothing had ever
assembled a chain that a boundary-scan pass had touched.

Two layers, deliberately:

* the shape of the chain (below) is checked everywhere, without tools: which
  stage boundary scan is, that the access pins are excluded from it *and* deleted
  from the cutaway, that the boundary stage maps in the same process it inserts
  in.  A regression in the script text is a regression here.
* the run itself needs the DFT shell (``nix develop .#cut``), difetto's pyosys
  interpreter, and the PDK; without them it returns 3 and this file skips rather
  than pretending.  When it does run, the assertions are about what the run
  produced, not about what it printed: the chain has a cell per cut flop, the
  cutaway has no sequential cell left, every artefact the assembler writes
  exists, and the contract that binds them descriptors the netlist it came from.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from litex_tapeout.flow import scan_chain  # noqa: E402
from sim.dft import run_chain  # noqa: E402


# -- the chain's shape, without tools ----------------------------------------

def test_boundary_scan_sits_between_mapping_and_the_scan_pass():
    """A pin needs its register before the cutaway can name it, and the scan
    pass needs the flops the registers turned into."""

    order = [stage.name for stage in scan_chain.STAGES]
    assert order.index("map") < order.index("boundary") < order.index("ports")
    assert order.index("ports") < order.index("scan") < order.index("stitch")
    assert order.index("stitch") < order.index("cut")


def test_the_access_pins_are_excluded_from_boundary_scan_and_deleted_after_cut():
    """Both halves are one decision: a pin the chain does not carry must not get
    a register, and must not be a port of the truth table either."""

    excluded = scan_chain.boundary_excludes("test_mode", "sys_clk")
    assert "-exclude_io sys_clk" in excluded
    assert "-exclude_io test_mode" in excluded
    for pin in scan_chain.ACCESS_PORTS:
        assert f"-exclude_io {pin}" in excluded
        assert f"delete w:{pin}" in scan_chain.access_deletes("test_mode", "sys_clk")


def test_the_boundary_stage_maps_what_it_inserted_in_the_same_process():
    """A Verilog round trip turns `$eq`/`$mux` into instances of a module that
    does not exist, and nothing maps them after that."""

    parts = scan_chain.scripts(["small.v"], "/pdk/cells.lib", "/tmp/m.json",
                               "/tmp/dft", top="small", macros=())
    boundary = parts["boundary"]
    assert "boundary_scan" in boundary
    assert "techmap" in boundary and "abc -liberty /pdk/cells.lib" in boundary
    # mapped, not cleaned: the observation registers' outputs are unconnected by
    # construction, so a cleanup here deletes them
    assert "opt_clean" not in boundary
    # and the registers carry `keep`, which only survives a write that keeps
    # attributes
    assert "setattr -set keep 1" in boundary
    assert "write_verilog -noexpr" in boundary
    assert "2b-bounded.v" in boundary and " 2b-bounded.v" not in boundary.replace(
        "-noattr", "")  # `-noattr` would drop the `keep` the registers carry


def test_the_cut_reads_the_chained_netlist_and_flattens_the_scan_modules():
    """`sdff_cut` creates a `.q`/`.d` port per cut flop; with the scan modules
    still unflattened it leaves them as wires with no port at all."""

    parts = scan_chain.scripts(["small.v"], "/pdk/cells.lib", "/tmp/m.json",
                               "/tmp/dft", top="small", macros=())
    assert scan_chain.ARTIFACTS["chained"] in parts["cut"]
    assert scan_chain.ARTIFACTS["scanned"] not in parts["cut"]
    assert "setattr -mod -unset keep_hierarchy" in parts["cut"]


def test_the_ports_step_only_touches_the_top_module():
    """`add` works on the selection, and a boundary-scanned netlist has
    submodules: without the selection the access ports are added to all of them."""

    programme = scan_chain.port_programme()
    assert "select -module" in programme
    assert programme.index("select -module") < programme.index("add -{direction}")


# -- the run, when the tools are there ---------------------------------------

def _why_not_run():
    """The reason this machine cannot run the chain, or ``None``."""

    missing = run_chain.missing_tools()
    if missing:
        return f"missing tools: {', '.join(missing)}"
    try:
        run_chain.liberty(REPO)
    except SystemExit as error:
        return str(error)
    try:
        run_chain._interpreter()
    except SystemExit as error:
        return str(error)
    return None


@pytest.fixture(scope="module")
def assembled(tmp_path_factory):
    out = tmp_path_factory.mktemp("dft-chain")
    record = run_chain.main(["--out", str(out), "--json", "--root", str(REPO)])
    if record == 3:
        pytest.skip("the DFT shell is not available here")
    assert record == 0
    return json.loads((out / "evidence.json").read_text(encoding="utf-8"))


def test_the_chain_carries_a_register_for_every_pin(assembled):
    chain = assembled["chain"]
    # two functional flops and four boundary-scan registers: one input register
    # for each input pin, one observation register for each output pin
    assert len(chain["cells"]) == 6
    assert len(chain["boundary_cells"]) == 4
    assert {cell.split(".")[1] for cell in chain["boundary_cells"]} == {
        "ibsr", "obsr"}


def test_the_cutaway_is_combinational(assembled):
    assert assembled["cutaway"]["sequential_cells"] == 0
    # the clock and test pins are gone: the chain never carries them
    assert assembled["cutaway"]["ports"] == 16


def test_every_artefact_of_the_assembly_is_there(assembled):
    assert assembled["assembled"] == {"tvs": True, "au": True, "mask": True,
                                      "contract": True}


def test_the_contract_binds_the_netlist_it_came_from(assembled):
    contract = assembled["contract"]
    assert contract["design"] == "small"
    assert contract["chains"][0]["length"] == len(assembled["chain"]["cells"])
    # the digests are the point: the same pattern set against a different netlist
    # has to be refused, not replayed
    for name in ("cut_netlist", "bench", "chain_yml", "raw_tvs", "raw_au"):
        assert contract["inputs"][name]["sha256"], name
    assert contract["pattern_width"] == contract["chains"][0]["length"]


def test_the_patterns_are_no_longer_than_the_chain_they_ride(assembled):
    """A pattern wider than the chain would silently drop its high bits."""

    contract = assembled["contract"]
    width = contract["pattern_width"]
    length = contract["chains"][0]["length"]
    assert length * len(contract["chains"]) >= width
