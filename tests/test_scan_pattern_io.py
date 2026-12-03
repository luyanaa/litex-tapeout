"""What a pattern file means once there is more than one chain.

Section 17 of docs/dft_integration.md splits digital DFR three ways and leaves
multi-chain in difetto's hands. Section 17.4 then recorded what was still
single-chain: the cocotb executor, and the pattern contract that binds the files
to a run. This is the test for the part that moved.

The properties under test are not "does it parse". They are the ones that fail
into a plausible report:

* a packed pattern is the chains side by side, with their bits in *position*
  order, while a chain hands bits back in shift order -- reversed;
* a shorter chain pads *first*, so all chains finish on the same edge;
* the padding a contract records belongs to the plan that produced it;
* a contract from a schema that did not know about chains is refused rather than
  guessed at.

The first two are checked against `ScanExecutor`, which is the model of the shift
protocol, so a disagreement between the assembler's packing and the executor's
sampling shows up here rather than as a mismatch count in a VCD.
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

import contract
import scan_arch
from scan_arch import (ArchError, Architecture, Cell, Chain, PatternSplit,
                       ScanExecutor, pin_name)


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


def architecture_of(*lengths):
    return Architecture(chains=tuple(chain(index, length)
                                     for index, length in enumerate(lengths)))


def pattern_for(split, *, flavour=0):
    return {chain_id: [(position + chain_id + flavour) % 2
                       for position in range(split.lengths[chain_id])]
            for chain_id in split.chain_ids}


# -- the packed file ------------------------------------------------------
def test_a_pattern_is_the_chains_side_by_side():
    split = PatternSplit.from_architecture(architecture_of(5, 3, 8))
    vectors = pattern_for(split)
    packed = split.join(vectors)

    assert len(packed) == 5 + 3 + 8
    assert split.width == 16
    # the contract's view: chains one after another, in packed order
    assert split.split(packed) == vectors
    assert packed[:5] == vectors[0]
    assert packed[5:8] == vectors[1]
    assert packed[8:] == vectors[2]


def test_a_pattern_of_the_wrong_width_is_refused():
    split = PatternSplit.from_architecture(architecture_of(5, 3))
    with pytest.raises(ArchError, match="different runs"):
        split.split([0] * 7)
    with pytest.raises(ArchError, match="different runs"):
        split.join({0: [0] * 5, 1: [0] * 2})


def test_a_short_chain_pads_first():
    # padding leads the stream so that every chain's last bit arrives on the same
    # edge; a short chain that pads last finishes early and its first bits are
    # gone by the time the long one is ready
    split = PatternSplit.from_architecture(architecture_of(6, 4))
    stream = split.load_stream(1, [1, 1, 0, 0])

    assert split.paddings[1] == 2
    # two cycles of padding, then the state in reverse: position 0 is nearest
    # scan_in, so its bit is the last one to arrive
    assert stream == [0, 0, 0, 0, 1, 1]
    assert len(stream) == split.shift_cycles == 6
    assert split.load_stream(0, [1, 0, 1, 0, 1, 0]) == [0, 1, 0, 1, 0, 1]


# -- the two directions have to agree with the protocol ------------------
def test_the_bits_come_back_where_they_went():
    # `ScanExecutor` is the model of the shift protocol: load in position order,
    # unload in shift order. If the executor's sampling order and the assembler's
    # packing order disagreed, this is where it shows
    architecture = architecture_of(5, 3, 8)
    split = PatternSplit.from_architecture(architecture)
    executor = ScanExecutor(architecture)
    executor.enter_test_mode()

    vectors = pattern_for(split)
    for chain_id in split.chain_ids:
        stream = split.load_stream(chain_id, vectors[chain_id])
        assert len(stream) == split.shift_cycles
        # what the executor presents, cycle by cycle, is exactly what the model
        # of the chain shifts in: drop the padding the model adds for itself
        executor.load(chain_id, stream[split.paddings[chain_id]:])
        # and it lands where the file says it should, not one bit off
        assert executor.contents[chain_id] == vectors[chain_id]
        samples = executor.unload(chain_id)
        assert split.place_samples(chain_id, samples) == vectors[chain_id]


def test_the_shift_and_the_position_order_are_not_the_same_order():
    # the concrete way this goes wrong: bit 0 of the file is the *last* bit out of
    # a chain, so a reader that kept the sample order would compare the pattern
    # with its own reverse -- which passes only for palindromes
    split = PatternSplit.from_architecture(architecture_of(4))
    bits = [1, 0, 0, 0]

    # into the chain reversed: bit 0 is nearest scan_in, so it arrives last
    assert split.load_stream(0, bits) == [0, 0, 0, 1]
    # and the first bit out is the last position, which is bit 0 again
    assert split.place_samples(0, [0, 0, 0, 1]) == [1, 0, 0, 0]


def test_padding_that_falls_out_after_the_state_is_not_part_of_it():
    split = PatternSplit.from_architecture(architecture_of(6, 4))
    state = [1, 0, 1, 1]

    # a padded chain is sampled for the whole shift schedule; only the first
    # `length` samples carry state, the rest is padding leaving the far end
    assert split.place_samples(1, [1, 1, 0, 1] + [0, 0]) == state
    with pytest.raises(ArchError, match="cut short"):
        split.place_samples(1, [1, 1])


# -- the contract --------------------------------------------------------
def _contract(split, tmp_path, *, chains=None, architecture="parallel"):
    chains = chains if chains is not None else [
        {"id": chain_id, "length": split.lengths[chain_id],
         "padding": split.paddings[chain_id],
         "scan_in": pin_name("scan_in_{}", chain_id),
         "scan_out": pin_name("scan_out_{}", chain_id)}
        for chain_id in split.chain_ids
    ]
    tvs = tmp_path / "d.tvs"
    tvs.write_bytes(b"not really patterns")
    return contract.build(
        design="top",
        chains=chains,
        architecture=architecture,
        pattern_count=3,
        input_width=16,
        output_width=16,
        inputs={"cut_netlist": str(tvs)},
        outputs={"tvs": str(tvs)},
    )


def test_the_contract_carries_what_a_consumer_without_the_cells_needs(tmp_path):
    split = PatternSplit.from_architecture(architecture_of(5, 3))
    built = _contract(split, tmp_path)
    path = tmp_path / "d.pattern-contract.json"
    contract.save(path, built)

    loaded = contract.load(path)
    assert loaded["schema_version"] == contract.SCHEMA_VERSION == 2
    assert loaded["pattern_width"] == 8
    assert loaded["shift_cycles"] == 5
    assert [chain["id"] for chain in loaded["chains"]] == [0, 1]
    assert [chain["padding"] for chain in loaded["chains"]] == [0, 2]
    assert loaded["chains"][1]["edge"] == "rising"

    # the geometry a reader gets back is the one the assembler had
    from_contract = PatternSplit.from_manifest(
        loaded["scan_architecture"], pattern_width=loaded["pattern_width"])
    assert from_contract == split


def test_the_padding_has_to_belong_to_the_chain_it_is_recorded_with(tmp_path):
    # padding = longest - length is what makes the chains finish together; a
    # padding from another run shifts by the wrong number of cycles and compares
    # bits that never met
    split = PatternSplit.from_architecture(architecture_of(5, 3))
    chains = [
        {"id": 0, "length": 5, "padding": 0, "scan_in": "scan_in_0",
         "scan_out": "scan_out_0"},
        {"id": 1, "length": 3, "padding": 0, "scan_in": "scan_in_1",
         "scan_out": "scan_out_1"},
    ]
    with pytest.raises(contract.ContractError, match="another run"):
        _contract(split, tmp_path, chains=chains)

    manifest = {"chains": chains, "shift_cycles": 5, "pattern_width": 8}
    with pytest.raises(ArchError, match="different runs"):
        PatternSplit.from_manifest(manifest, pattern_width=8)


def test_a_chain_that_does_not_say_where_it_is_driven_is_refused(tmp_path):
    incomplete = {"id": 0, "length": 5, "padding": 0, "scan_in": "scan_in_0"}
    with pytest.raises(contract.ContractError, match="missing scan_out"):
        _contract(None, tmp_path, chains=[incomplete])


def test_a_contract_without_chains_is_not_a_multi_chain_contract(tmp_path):
    # schema 1 said `chain_length`, one number for one chain. Reading it as if it
    # were a chain list would silently drop every chain but the first
    old = _contract(PatternSplit.from_architecture(architecture_of(4)), tmp_path)
    old["schema_version"] = 1
    with pytest.raises(contract.ContractError, match="regenerate"):
        contract.check_shape(old)


def test_two_chains_cannot_share_an_id(tmp_path):
    with pytest.raises(contract.ContractError, match="share id"):
        _contract(None, tmp_path, chains=[
            {"id": 0, "length": 4, "padding": 0, "scan_in": "a", "scan_out": "b"},
            {"id": 0, "length": 4, "padding": 0, "scan_in": "c", "scan_out": "d"},
        ])


def test_an_edge_that_is_not_an_edge_is_refused(tmp_path):
    with pytest.raises(contract.ContractError, match="not an edge"):
        _contract(None, tmp_path, chains=[
            {"id": 0, "length": 4, "padding": 0, "scan_in": "a", "scan_out": "b",
             "edge": "both"},
        ])


def test_the_pack_order_in_the_contract_and_the_blocks_agree(tmp_path):
    split = PatternSplit.from_architecture(architecture_of(5, 3))
    built = _contract(split, tmp_path)

    assert built["scan_architecture"]["packed_order"] == [0, 1]
    built["scan_architecture"]["packed_order"] = [1, 0]
    with pytest.raises(contract.ContractError, match="packs the chains"):
        contract.check_shape(built)


# -- the pins the executor has to find -----------------------------------
def test_the_pin_name_fills_the_chain_number_when_the_pattern_has_one():
    assert pin_name("scan_in_{}", 3) == "scan_in_3"
    # a single-chain run writes no braces, and `str.format` on a name that happens
    # to contain them would raise instead of using it
    assert pin_name("scan_in", 0) == "scan_in"
    assert pin_name("user_scan_in", 0) == "user_scan_in"
