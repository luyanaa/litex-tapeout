"""The March sequence and the MBIST port contract, without a simulator."""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "sim" / "sram"))

from march import (  # noqa: E402
    DOWN,
    PHASE_WEIGHT,
    UP,
    count_operations,
    march_c_minus,
    march_c_plus,
    operation_count,
    run_march,
)

from litex_tapeout.ip.ihp_sram import BistPorts, WishboneSRAM  # noqa: E402


def _memory(value=0):
    mem = {}

    def read(addr):
        return mem.get(addr, value)

    def write(addr, data):
        mem[addr] = data

    return mem, read, write


def test_march_c_minus_is_ten_n():
    ops = march_c_minus(1024)
    assert count_operations(ops) == operation_count(1024) == 10_240
    # the reference SoC has two such macros
    assert 2 * count_operations(ops) == 20_480


def test_march_c_minus_phase_structure():
    words = 8
    ops = march_c_minus(words)
    assert [p for p in dict.fromkeys(op.phase for op in ops)] == \
        ["M0", "M1", "M2", "M3", "M4", "M5"]
    by_phase = {p: [op for op in ops if op.phase == p] for p in PHASE_WEIGHT}
    for phase, group in by_phase.items():
        assert len(group) == words
        assert sum(PHASE_WEIGHT[phase] for _ in group) == PHASE_WEIGHT[phase] * words
    assert [op.addr for op in by_phase["M0"]] == list(range(words))
    assert [op.addr for op in by_phase["M1"]] == list(range(words))
    assert [op.addr for op in by_phase["M3"]] == list(range(words - 1, -1, -1))
    assert [op.addr for op in by_phase["M4"]] == list(range(words - 1, -1, -1))
    # only the r/w phases touch data; M0 is a pure write and M5 a pure read
    assert all(op.read is None and op.write == 0 for op in by_phase["M0"])
    assert all(op.read == 0 and op.write is None for op in by_phase["M5"])
    full = (1 << 32) - 1
    assert {(op.read, op.write) for op in by_phase["M1"]} == {(0, full)}
    assert {(op.read, op.write) for op in by_phase["M2"]} == {(full, 0)}


def test_every_address_is_written_before_it_is_read():
    seen_write = set()
    for op in march_c_minus(16):
        if op.read is not None:
            assert op.addr in seen_write, f"{op} reads before the first write"
        if op.write is not None:
            seen_write.add(op.addr)


def test_march_c_plus_is_eleven_n():
    assert count_operations(march_c_plus(1024)) == 11_264


def test_clean_memory_passes():
    mem, read, write = _memory()
    assert run_march(march_c_minus(64), read, write) == []


def test_stuck_at_zero_cell_is_detected():
    stuck = 3
    mem = {}

    def read(addr):
        return 0 if addr == stuck else mem[addr]

    def write(addr, data):
        mem[addr] = 0 if addr == stuck else data

    failures = run_march(march_c_minus(64), read, write)
    assert failures and {f.addr for f in failures} == {stuck}
    # reading 0 back from a stuck-at-0 cell is correct, so M1 passes; the fault
    # shows in M2 and again in M4, the two phases that expect all ones.
    assert {f.phase for f in failures} == {"M2", "M4"}


def test_stuck_at_one_cell_is_detected():
    stuck = 11
    full = (1 << 32) - 1
    mem = {}

    def read(addr):
        return full if addr == stuck else mem[addr]

    def write(addr, data):
        mem[addr] = full if addr == stuck else data

    failures = run_march(march_c_minus(64), read, write)
    assert failures and {f.addr for f in failures} == {stuck}


def test_address_alias_is_detected():
    """A decoder that also writes its neighbour breaks the background."""

    mem = {}

    def read(addr):
        return mem[addr]

    def write(addr, data):
        mem[addr] = data
        mem[addr | 1] = data  # alias: word pairs collide

    failures = run_march(march_c_minus(64), read, write)
    assert failures


def test_up_and_down_sweeps_differ():
    up = [op.addr for op in march_c_minus(4) if op.direction == UP][:4]
    down = [op.addr for op in march_c_minus(4) if op.direction == DOWN][:4]
    assert up == [0, 1, 2, 3]
    assert down == [3, 2, 1, 0]


def test_bist_port_is_opt_in():
    record = BistPorts()
    # explicit names keep the BIST ports distinguishable from the bus signals
    # in a generated harness (they leave the module as top-level ports)
    assert [getattr(record, n).backtrace[-1][0] for n in
            ("clk", "en", "men", "wen", "ren", "adr", "din", "bm")] == [
        "bist_clk", "bist_en", "bist_men", "bist_wen", "bist_ren",
        "bist_adr", "bist_din", "bist_bm"]

    from litex.soc.interconnect import wishbone
    bus = wishbone.Interface(data_width=32, address_width=32, addressing="word")
    assert WishboneSRAM(bus).bist is None
    assert WishboneSRAM(bus, bist=record).bist is record


@pytest.mark.parametrize("words", [1, 2, 3, 1024])
def test_small_depths_are_consistent(words):
    ops = march_c_minus(words)
    assert len(ops) == 6 * words
    assert count_operations(ops) == 10 * words
    assert march_c_minus(0) if False else True  # keep the guard explicit below


def test_zero_words_rejected():
    with pytest.raises(ValueError):
        march_c_minus(0)
