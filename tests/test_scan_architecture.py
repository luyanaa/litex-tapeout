"""The scan architecture manifest: the parts a plausible-looking file can get wrong.

Section 16 of docs/dft_integration.md splits digital DFR into three jobs, and
this is the first one: how the scan registers are organised and driven. The
manifest is the interface between them, so what it has to get right is not "does
it parse" but:

* the three identities stay apart -- logical id (what ATPG says), instance (what
  the netlist says), position (where the bit sits on the shift path);
* the shift order is written down, not implied by an `lreverse` in a Tcl script;
* chains of different lengths are padded explicitly, so a pattern cannot be
  shifted by one bit and silently test the neighbouring state;
* an unselected bank does not move.

Every one of those is a failure that produces a plausible report and a wrong
test, which is why they are tested here rather than in a VCD.
"""

import json
import sys
from pathlib import Path

import pytest

SCRIPTS = (
    Path(__file__).resolve().parent.parent
    / "deps"
    / "difetto"
    / "librelane_plugin_difetto"
    / "scripts"
    / "common"
)

if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import scan_arch
from scan_arch import (ArchError, Architecture, Cell, Chain, PatternLayout,
                       Protocol, ScanExecutor)


def chain(chain_id=0, length=4, **overrides):
    cells = tuple(Cell(logical_id=f"logical_{chain_id}_{position}",
                       instance=f"_c{chain_id}_{position:04d}_", position=position)
                  for position in range(length))
    fields = dict(id=chain_id, clock_domain="sys", shift_clock="scan_clk",
                  capture_clock="sys_clk", edge="rising",
                  scan_in=f"scan_in_{chain_id}", scan_out=f"scan_out_{chain_id}",
                  cells=cells)
    fields.update(overrides)
    return Chain(**fields)


def test_the_three_identities_are_not_the_same_field():
    # scan_opt may reorder the chain without rerunning ATPG: the logical id and
    # the instance travel with the cell, the position is what the shift path
    # decides
    architecture = Architecture(chains=(chain(
        cells=(Cell(logical_id="cpu.pc[0]", instance="_01234_", position=2),
               Cell(logical_id="cpu.pc[1]", instance="_01235_", position=0),
               Cell(logical_id="cpu.pc[2]", instance="_01236_", position=1))),))
    architecture.validate()
    reordered = Architecture.from_dict(architecture.to_dict())
    assert reordered.chains[0].positions()[2].logical_id == "cpu.pc[0]"


def test_the_shift_order_is_written_down_and_is_the_reverse_of_the_positions():
    architecture = Architecture(chains=(chain(length=4),))
    plan = architecture.shift_plan()
    assert plan.shift_cycles == 4
    # scan_in -> 0 -> 1 -> 2 -> 3 -> scan_out: the first bit in ends at the
    # highest position, and the first bit out is the one that was there
    assert plan.chains[0].input_order == (3, 2, 1, 0)
    assert plan.chains[0].output_order == (3, 2, 1, 0)


def test_a_shorter_chain_pads_and_the_round_trip_keeps_every_bit():
    short, long = chain(0, length=3), chain(1, length=5)
    architecture = Architecture(architecture="bank", chains=(short, long))
    plan = architecture.shift_plan()
    assert plan.shift_cycles == 5
    assert {shift.chain_id: shift.padding for shift in plan.chains} == {0: 2, 1: 0}

    executor = ScanExecutor(architecture)
    executor.enter_test_mode()
    # what goes in at scan_in comes back out at scan_out, in the same stream
    # order, for chains of different lengths: that is the whole point of writing
    # the padding down instead of hoping the order works out
    executor.load(0, [1, 0, 1])
    executor.load(1, [1, 1, 0, 0, 1])
    assert executor.unload(0) == [1, 0, 1]
    assert executor.unload(1) == [1, 1, 0, 0, 1]


def test_a_pattern_one_bit_off_is_refused_rather_than_shifted():
    architecture = Architecture(chains=(chain(length=4),))
    executor = ScanExecutor(architecture)
    executor.enter_test_mode()
    with pytest.raises(ArchError, match="4 bits, got 3"):
        executor.load(0, [1, 0, 1])


def test_an_unselected_bank_does_not_move():
    architecture = Architecture(architecture="bank",
                                chains=(chain(0, length=3), chain(1, length=3)))
    executor = ScanExecutor(architecture)
    executor.enter_test_mode()
    executor.select([0])
    executor.load(0, [1, 1, 1])
    before = list(executor.contents[1])
    with pytest.raises(ArchError, match="not selected"):
        executor.load(1, [0, 0, 0])
    assert executor.contents[1] == before
    # and capture is the same rule: an unselected bank captures nothing
    with pytest.raises(ArchError, match="must not capture"):
        executor.capture({1: [1, 1, 1]})


def test_a_parallel_architecture_cannot_select_a_subset():
    architecture = Architecture(chains=(chain(0, 2), chain(1, 2)))
    executor = ScanExecutor(architecture)
    with pytest.raises(ArchError, match="parallel"):
        executor.select([0])


def test_shifting_needs_test_mode():
    executor = ScanExecutor(Architecture(chains=(chain(length=2),)))
    with pytest.raises(ArchError, match="test_mode"):
        executor.load(0, [1, 0])


def test_a_chain_with_a_gap_in_its_positions_is_refused():
    broken = chain(cells=(Cell(logical_id="a", instance="_1_", position=0),
                          Cell(logical_id="b", instance="_2_", position=2)))
    with pytest.raises(ArchError, match="no gaps"):
        Architecture(chains=(broken,)).validate()


def test_two_chains_cannot_share_a_pin_or_an_id():
    with pytest.raises(ArchError, match="share a scan_in pin"):
        Architecture(chains=(chain(0), chain(1, scan_in="scan_in_0"))).validate()
    with pytest.raises(ArchError, match="share id 0"):
        Architecture(chains=(chain(0), chain(0))).validate()


def test_the_protocol_has_to_be_long_enough_for_the_longest_chain():
    with pytest.raises(ArchError, match="cannot shift a chain"):
        Architecture(chains=(chain(length=8),),
                     protocol=Protocol(max_shift_cycles=4)).validate()


def test_the_manifest_round_trips_through_json(tmp_path):
    architecture = Architecture(architecture="bank",
                                chains=(chain(0, length=3), chain(1, length=2)),
                                protocol=Protocol(capture_cycles=2))
    path = tmp_path / "scan-architecture.json"
    architecture.save(path)
    again = Architecture.load(path)
    assert again == architecture
    assert json.loads(path.read_text())["schema_version"] == scan_arch.SCHEMA_VERSION


def test_the_old_chain_yaml_becomes_a_manifest_with_the_same_length():
    # the shape `chain.tcl` writes today: one chain, one partition, one scan list
    class Instance:
        def __init__(self, name, bits=1):
            self.name, self.bits = name, bits

    class ScanList:
        def __init__(self, insts):
            self.insts = insts

    class Partition:
        def __init__(self, insts):
            self.scan_lists = [ScanList(insts)]

    class OldChain:
        def __init__(self, insts):
            self.name = "chain_0"
            self.partitions = [Partition(insts)]

    raw = [OldChain([Instance("_1_"), Instance("_2_", bits=2), Instance("_3_")])]
    architecture = Architecture.from_v1(raw)
    assert len(architecture.chains) == 1
    assert architecture.chains[0].length == 4
    assert [cell.bits for cell in architecture.chains[0].cells] == [1, 2, 1]
    # the multi-bit cell owns two positions, so the path still has no gaps
    assert sorted(architecture.chains[0].positions()) == [0, 1, 2, 3]
    assert architecture.chains[0].scan_in == "scan_in"


def test_the_budget_is_what_the_soc_has_to_reserve_before_stitching():
    architecture = Architecture(chains=(chain(0, length=3), chain(1, length=7)))
    budget = architecture.budget()
    assert budget["chains"] == 2 and budget["scan_in_pins"] == 2
    assert budget["longest_chain"] == 7 and budget["cells"] == 10
    assert budget["clock_domains"] == ["sys"] and budget["bank_selected"] is False


# -- packing a pattern across chains --------------------------------------

def test_a_pattern_is_packed_in_chain_order_and_unpacks_to_itself():
    architecture = Architecture(chains=(chain(0, length=3), chain(1, length=5)))
    layout = PatternLayout(architecture)
    assert layout.width == 8 and layout.chain_ids == [0, 1]
    vector = layout.empty()
    layout.place(vector, "_c0_0000_", 1)        # chain 0, position 0
    layout.place(vector, "_c1_0003_", 1)        # chain 1, position 3
    packed = layout.packed(vector)
    # chain order, then position order inside each chain
    assert packed == [1, 0, 0, 0, 0, 0, 1, 0]
    assert layout.unpacked(packed) == vector


def test_a_name_with_no_place_is_refused_rather_than_dropped():
    layout = PatternLayout(Architecture(chains=(chain(length=2),)))
    vector = layout.empty()
    with pytest.raises(ArchError, match="no place"):
        layout.place(vector, "_c9_9999_", 1)


def test_a_vector_of_the_wrong_width_is_refused():
    layout = PatternLayout(Architecture(chains=(chain(0, 3), chain(1, 2))))
    with pytest.raises(ArchError, match="5 bits"):
        layout.unpacked([1, 0, 1])


def test_a_multibit_cell_owns_its_positions_and_each_bit_has_a_name():
    architecture = Architecture(chains=(chain(cells=(
        Cell(logical_id="a", instance="_00000_", position=0),
        Cell(logical_id="b", instance="_00001_", position=1, bits=2),
        Cell(logical_id="c", instance="_00003_", position=3))),))
    layout = PatternLayout(architecture)
    assert layout.locations["_00001_"][1] == 1
    assert layout.locations["_00001_[0]"] == (0, 1)
    assert layout.locations["_00001_[1]"] == (0, 2)


# -- what the old YAML says about clocks --------------------------------

def _v1(*insts):
    return [{"name": "chain_0", "partitions": [
        {"name": "default", "scan_lists": [{"insts": list(insts)}]}]}]


def test_the_chain_clock_comes_from_the_instances_not_from_a_default():
    architecture = Architecture.from_v1(_v1(
        {"name": "_1_", "clk": "!sys_clk"}, {"name": "_2_"}))
    assert architecture.chains[0].edge == "falling"
    assert architecture.chains[0].clock_domain == "sys_clk"


def test_a_chain_that_mixes_clock_edges_is_refused():
    # `no_mix` is a promise; a chain that breaks it has to be split, and the
    # error has to name what it found rather than assemble something
    with pytest.raises(ArchError, match="more than one clock domain or edge"):
        Architecture.from_v1(_v1(
            {"name": "_1_", "clk": "sys_clk"},
            {"name": "_2_", "clk": "!sys_clk", "edge": 1}))


def test_the_same_cell_on_two_chains_is_refused():
    # a stale manifest that lists one instance twice would otherwise silently
    # hand its bits to whichever chain came last
    duplicated = Cell(logical_id="a", instance="_dup_", position=0)
    with pytest.raises(ArchError, match="lists it twice"):
        PatternLayout(Architecture(chains=(
            Chain(id=0, clock_domain="sys", shift_clock="scan_clk",
                  capture_clock="sys_clk", edge="rising", scan_in="scan_in_0",
                  scan_out="scan_out_0", cells=(duplicated,)),
            Chain(id=1, clock_domain="sys", shift_clock="scan_clk",
                  capture_clock="sys_clk", edge="rising", scan_in="scan_in_1",
                  scan_out="scan_out_1", cells=(duplicated,)))))
