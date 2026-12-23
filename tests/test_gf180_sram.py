"""Pure-Python Migen simulation tests for the gf180mcu SRAM Wishbone adapter.

The gf180mcu single-port 8-bit macro is replaced by a small behavioral model
attached to the adapter's exposed macro-lane port signals
(``dut.banks[i].lanes[k]``); no Verilog simulator or real macro model is
needed.  The model mirrors the macro's contract: inputs are sampled at a
rising edge, writes update only the bits whose active-low ``WEN`` bit is low,
reads return the addressed byte for the following cycle, and ``Q`` is
invalidated (unknown) when the macro is not selected or is writing.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from migen.sim import run_simulation  # noqa: E402

from litex_tapeout.ip import gf180_sram  # noqa: E402
from litex_tapeout.ip.gf180_sram import (  # noqa: E402
    DEFAULT_MACRO, MACROS, Gf180WishboneSRAM, blackbox_verilog,
)


UNKNOWN = 0xDEADBEEF
MACRO_64 = "gf180mcu_fd_ip_sram__sram64x8m8wm1"
MACRO_128 = "gf180mcu_fd_ip_sram__sram128x8m8wm1"
MACRO_256 = "gf180mcu_fd_ip_sram__sram256x8m8wm1"
MACRO_512 = "gf180mcu_fd_ip_sram__sram512x8m8wm1"


def _install_no_instance(monkeypatch):
    """Drop the yosys Instance special; simulation drives the port signals."""
    monkeypatch.setattr(Gf180WishboneSRAM, "_add_macro",
                        lambda self, lane: None)


def _make(monkeypatch, *, instance="u_ram", size, macro=DEFAULT_MACRO,
          read_only=False, rst=None):
    _install_no_instance(monkeypatch)
    return Gf180WishboneSRAM(instance=instance, size=size, macro=macro,
                             read_only=read_only, rst=rst)


def _lane_model(lane, depth, memory):
    """Behavioral stand-in for one 8-bit gf180 single-port macro."""
    yield "passive"
    while True:
        cen = yield lane.cen
        gwen = yield lane.gwen
        wen = yield lane.wen
        addr = (yield lane.addr) % depth
        din = yield lane.din
        new_dout = UNKNOWN
        if cen == 0:
            if gwen == 0:
                # WEN is active low per bit: a 0 bit writes the D bit.
                for bit in range(8):
                    if not ((wen >> bit) & 1):
                        mask = 1 << bit
                        memory[addr] = (memory[addr] & ~mask) | (din & mask)
            else:
                new_dout = memory[addr]
        yield lane.dout.eq(new_dout)
        yield


def _model_generators(dut, memories):
    depth = dut.macro_memory["depth"]
    return [
        _lane_model(lane, depth, memories[lane.name])
        for bank in dut.banks for lane in bank.lanes
    ]


def _bus_idle(bus):
    yield bus.cyc.eq(0)
    yield bus.stb.eq(0)
    yield bus.we.eq(0)
    yield bus.adr.eq(0)
    yield bus.dat_w.eq(0)
    yield bus.sel.eq(0)


def _present(bus, addr, we, data=0, sel=0xF):
    yield bus.adr.eq(addr)
    yield bus.we.eq(we)
    yield bus.dat_w.eq(data)
    yield bus.sel.eq(sel)
    yield bus.cyc.eq(1)
    yield bus.stb.eq(1)


def _transaction(bus, addr, we, data=0, sel=0xF, abort=False):
    """One Wishbone classic transaction holding CYC/STB until response.

    Returns ``(ack, err, dat_r, edges)`` where ``edges`` is the number of
    rising edges from presenting the request until the master samples the
    response: 3 yields in this simulator = request edge, ACK-register edge,
    master-sample edge, i.e. the same 2-edge response latency as the IHP and
    sky130 adapters (request sampled at E, ACK sampled by the master at E+2).
    """
    yield from _present(bus, addr, we, data, sel)
    edges = 0
    while True:
        yield
        edges += 1
        ack = yield bus.ack
        err = yield bus.err
        if abort and edges == 1:
            yield bus.cyc.eq(0)
            yield bus.stb.eq(0)
        if ack or err:
            data_r = yield bus.dat_r
            if abort:
                raise AssertionError("aborted transaction produced a response")
            break
        if abort and edges >= 5:
            ack = err = 0
            data_r = (yield bus.dat_r)
            break
        if edges > 10:
            raise AssertionError("transaction timed out")
    yield bus.cyc.eq(0)
    yield bus.stb.eq(0)
    yield bus.we.eq(0)
    yield
    return ack, err, data_r, edges


def _read_burst(bus, addresses):
    """Back-to-back reads: CYC/STB stay high, ADR changes after each ACK.

    Returns the list of data words, one per address.  A bank-select mux not
    delayed to match the macro read latency would return the wrong bank's word.
    """
    results = []
    index = 0
    yield bus.adr.eq(addresses[0])
    yield bus.we.eq(0)
    yield bus.sel.eq(0xF)
    yield bus.cyc.eq(1)
    yield bus.stb.eq(1)
    while index < len(addresses):
        yield
        ack = yield bus.ack
        err = yield bus.err
        if ack or err:
            assert ack and not err
            results.append((yield bus.dat_r))
            index += 1
            if index < len(addresses):
                yield bus.adr.eq(addresses[index])
    yield bus.cyc.eq(0)
    yield bus.stb.eq(0)
    yield
    return results


# ---------------------------------------------------------------------------
# macro table and constructor validation


def test_macro_table_and_constructor_validation(monkeypatch):
    assert MACROS[MACRO_64] == (64, 8, 6)
    assert MACROS[MACRO_128] == (128, 8, 7)
    assert MACROS[MACRO_256] == (256, 8, 8)
    assert MACROS[MACRO_512] == (512, 8, 9)
    assert DEFAULT_MACRO == MACRO_512

    _install_no_instance(monkeypatch)
    with pytest.raises(ValueError):
        Gf180WishboneSRAM(instance="u_ram", size=0)
    with pytest.raises(ValueError):
        Gf180WishboneSRAM(instance="u_ram", size=-4)
    with pytest.raises(ValueError):
        Gf180WishboneSRAM(instance="u_ram", size=True)
    with pytest.raises(ValueError):
        Gf180WishboneSRAM(instance="", size=1024)
    # 1024 bytes is not a multiple of a 256-word bank (1024 bytes) plus one:
    with pytest.raises(ValueError):
        Gf180WishboneSRAM(instance="u_ram", size=1000, macro=MACRO_256)
    # a bank covers 4*depth bytes, so 1024 words is only 1/4 of a 512x8 bank
    with pytest.raises(ValueError):
        Gf180WishboneSRAM(instance="u_ram", size=1024, macro=MACRO_512)
    with pytest.raises(ValueError):
        Gf180WishboneSRAM(instance="u_ram", size=1024, macro="no_such_macro")

    # wrong-width macro entry is rejected
    monkeypatch.setitem(MACROS, "fake_wide_macro", (64, 16, 6))
    with pytest.raises(ValueError):
        Gf180WishboneSRAM(instance="u_ram", size=1024,
                          macro="fake_wide_macro")

    single = Gf180WishboneSRAM(instance="u_ram", size=2048, macro=MACRO_512)
    assert [bank.name for bank in single.banks] == ["u_ram"]
    assert single.bank_names == ["u_ram"]
    assert single.macro_instance_names == [
        "u_ram_lane0", "u_ram_lane1", "u_ram_lane2", "u_ram_lane3"]
    assert [lane.name for lane in single.banks[0].lanes] == \
        single.macro_instance_names
    assert single.macro_memory == {
        "name": MACRO_512, "depth": 512, "width": 8,
        "addr_width": 9, "bytes": 512,
    }

    two = Gf180WishboneSRAM(instance="u_ram", size=4096, macro=MACRO_512)
    assert [bank.name for bank in two.banks] == ["u_ram_bank0", "u_ram_bank1"]
    assert two.bank_names == ["u_ram_bank0", "u_ram_bank1"]
    assert two.macro_instance_names == [
        "u_ram_bank0_lane0", "u_ram_bank0_lane1",
        "u_ram_bank0_lane2", "u_ram_bank0_lane3",
        "u_ram_bank1_lane0", "u_ram_bank1_lane1",
        "u_ram_bank1_lane2", "u_ram_bank1_lane3",
    ]
    assert len(two.macro_instance_names) == len(set(two.macro_instance_names))

    # four-bank, non-power-of-two bank count with the smaller 256x8 macro
    four = Gf180WishboneSRAM(instance="u_ram", size=4096, macro=MACRO_256)
    assert [bank.name for bank in four.banks] == [
        "u_ram_bank0", "u_ram_bank1", "u_ram_bank2", "u_ram_bank3"]
    assert four.macro_instance_names == [
        f"u_ram_bank{bank}_lane{lane}"
        for bank in range(4) for lane in range(4)
    ]


# ---------------------------------------------------------------------------
# simulation behavior


def test_single_bank_write_read_and_byte_lanes(monkeypatch):
    dut = _make(monkeypatch, instance="u_ram", size=1024, macro=MACRO_256)
    memories = {
        lane.name: [0] * 256 for bank in dut.banks for lane in bank.lanes}
    lanes = dut.banks[0].lanes

    def bench():
        yield from _bus_idle(dut.bus)
        yield
        # full-word write and read back, single bank (4 lanes x 8 bits)
        ack, err, _, edges = yield from _transaction(
            dut.bus, addr=5, we=1, data=0xDEADBEEF, sel=0xF)
        assert (ack, err, edges) == (1, 0, 3)
        # lane k carries byte k of the word in the macro array
        assert [memories[lane.name][5] for lane in lanes] == \
            [0xEF, 0xBE, 0xAD, 0xDE]
        ack, err, data, _ = yield from _transaction(dut.bus, addr=5, we=0)
        assert (ack, err, data) == (1, 0, 0xDEADBEEF)

        # byte-lane write: sel=0b0101 writes bytes 0 and 2 only
        yield from _transaction(dut.bus, addr=5, we=1, data=0x12345678,
                                sel=0b0101)
        expected = (0xDEADBEEF & ~0x00FF00FF) | (0x12345678 & 0x00FF00FF)
        assert [memories[lane.name][5] for lane in lanes] == \
            [0x78, 0xBE, 0x34, 0xDE]
        _, _, data, _ = yield from _transaction(dut.bus, addr=5, we=0)
        assert data == expected == 0xDE34BE78

        # sel=0b1010 writes bytes 1 and 3 only
        yield from _transaction(dut.bus, addr=5, we=1, data=0xA1B2C3D4,
                                sel=0b1010)
        expected = (expected & ~0xFF00FF00) | (0xA1B2C3D4 & 0xFF00FF00)
        assert [memories[lane.name][5] for lane in lanes] == \
            [0x78, 0xC3, 0x34, 0xA1]
        _, _, data, _ = yield from _transaction(dut.bus, addr=5, we=0)
        assert data == expected == 0xA134C378

        # a second address is independent
        yield from _transaction(dut.bus, addr=6, we=1, data=0x0BADF00D)
        _, _, data, _ = yield from _transaction(dut.bus, addr=6, we=0)
        assert data == 0x0BADF00D
        assert [memories[lane.name][0] for lane in lanes] == [0, 0, 0, 0]

    run_simulation(dut, [bench(), *_model_generators(dut, memories)])


def test_two_banks_same_offset_and_back_to_back_alternating_reads(monkeypatch):
    dut = _make(monkeypatch, instance="u_ram", size=4096, macro=MACRO_512)
    memories = {
        lane.name: [0] * 512 for bank in dut.banks for lane in bank.lanes}
    bank0, bank1 = dut.banks

    def bench():
        yield from _bus_idle(dut.bus)
        yield
        # same word offset 7 in each bank (word address 7 and 512 + 7)
        yield from _transaction(dut.bus, addr=7, we=1, data=0x11111111)
        yield from _transaction(dut.bus, addr=512 + 7, we=1, data=0x22222222)
        yield from _transaction(dut.bus, addr=8, we=1, data=0x33333333)
        yield from _transaction(dut.bus, addr=512 + 8, we=1, data=0x44444444)

        # only the selected bank's lanes assert CEN low, sharing the address
        yield from _present(dut.bus, 7, 0)
        yield
        for lane in bank0.lanes:
            assert (yield lane.cen) == 0
            assert (yield lane.addr) == 7
            assert (yield lane.gwen) == 1
        for lane in bank1.lanes:
            assert (yield lane.cen) == 1
            assert (yield lane.addr) == 7
        yield dut.bus.cyc.eq(0)
        yield dut.bus.stb.eq(0)
        yield
        yield

        # back-to-back reads alternating banks, same offsets
        got = yield from _read_burst(dut.bus, [7, 512 + 7, 8, 512 + 8,
                                               7, 512 + 7])
        assert got == [0x11111111, 0x22222222, 0x33333333, 0x44444444,
                       0x11111111, 0x22222222]

    run_simulation(dut, [bench(), *_model_generators(dut, memories)])


def test_read_only_write_errors_and_data_unchanged(monkeypatch):
    dut = _make(monkeypatch, instance="u_rom", size=2048, macro=MACRO_512,
                read_only=True)
    # contents come from the physical image: preload the stand-in macros
    memories = {
        lane.name: [0] * 512 for bank in dut.banks for lane in bank.lanes}
    word = 0xCAFEBABE
    for index, lane in enumerate(dut.banks[0].lanes):
        memories[lane.name][3] = (word >> (8 * index)) & 0xFF

    def bench():
        yield from _bus_idle(dut.bus)
        yield
        ack, err, data, edges = yield from _transaction(
            dut.bus, addr=3, we=0)
        assert (ack, err, data, edges) == (1, 0, 0xCAFEBABE, 3)

        # write attempt returns ERR (not ACK), same latency, and does not
        # change the array or ever drive the macro write enables active
        ack, err, _, edges = yield from _transaction(
            dut.bus, addr=3, we=1, data=0x12345678, sel=0xF)
        assert (ack, err, edges) == (0, 1, 3)
        ack, err, data, _ = yield from _transaction(dut.bus, addr=3, we=0)
        assert (ack, err, data) == (1, 0, 0xCAFEBABE)

    # Also check the macro pins are tied off while the write transaction is
    # being presented.
    def monitor_pins():
        yield "passive"
        lanes = [lane for bank in dut.banks for lane in bank.lanes]
        while True:
            yield
            for lane in lanes:
                assert (yield lane.gwen) == 1
                assert (yield lane.wen) == 0xFF
                assert (yield lane.din) == 0

    run_simulation(dut, [bench(), monitor_pins(),
                         *_model_generators(dut, memories)])


def test_latency_contract_and_abort_matches_ihp(monkeypatch):
    """Response contract identical to litex_tapeout.ip.ihp_sram."""
    dut = _make(monkeypatch, instance="u_ram", size=1024, macro=MACRO_256)
    memories = {
        lane.name: [0] * 256 for bank in dut.banks for lane in bank.lanes}

    def bench():
        yield from _bus_idle(dut.bus)
        yield
        yield from _transaction(dut.bus, addr=1, we=1, data=0x12345678)
        # read: exactly the same latency as write
        ack, err, data, edges = yield from _transaction(dut.bus, addr=1, we=0)
        assert (ack, err, data, edges) == (1, 0, 0x12345678, 3)

        # aborted request: drop CYC one cycle after presenting it, before ACK
        ack, err, _, edges = yield from _transaction(
            dut.bus, addr=1, we=0, abort=True)
        assert (ack, err) == (0, 0)
        # a following transaction still works normally
        ack, err, data, edges = yield from _transaction(dut.bus, addr=1, we=0)
        assert (ack, err, data, edges) == (1, 0, 0x12345678, 3)

    run_simulation(dut, [bench(), *_model_generators(dut, memories)])


def test_deselected_slave_holds_no_stale_ack(monkeypatch):
    dut = _make(monkeypatch, instance="u_ram", size=1024, macro=MACRO_256)
    memories = {
        lane.name: [0] * 256 for bank in dut.banks for lane in bank.lanes}

    def bench():
        yield from _bus_idle(dut.bus)
        yield
        yield from _transaction(dut.bus, addr=4, we=1, data=0xA5A5A5A5)

        # Present a read and wait for ACK, then drop STB only: the response
        # must deassert immediately on the shared bus.
        yield from _present(dut.bus, 4, 0)
        while True:
            yield
            if (yield dut.bus.ack):
                break
        assert (yield dut.bus.dat_r) == 0xA5A5A5A5
        yield dut.bus.stb.eq(0)
        yield
        assert (yield dut.bus.ack) == 0
        assert (yield dut.bus.err) == 0
        # Keep CYC high and STB low for several edges: still no response.
        for _ in range(3):
            yield
            assert (yield dut.bus.ack) == 0
            assert (yield dut.bus.err) == 0
        yield dut.bus.cyc.eq(0)
        yield
        assert (yield dut.bus.ack) == 0

    run_simulation(dut, [bench(), *_model_generators(dut, memories)])


def test_reset_blocks_requests_and_responses(monkeypatch):
    from migen import Signal

    rst = Signal()
    dut = _make(monkeypatch, instance="u_ram", size=1024, macro=MACRO_256,
                rst=rst)
    memories = {
        lane.name: [0] * 256 for bank in dut.banks for lane in bank.lanes}

    def bench():
        yield rst.eq(1)
        yield from _bus_idle(dut.bus)
        yield from _present(dut.bus, 2, 1, 0xAAAAAAAA)
        for _ in range(4):
            yield
            assert (yield dut.bus.ack) == 0
            assert (yield dut.bus.err) == 0
            for lane in dut.banks[0].lanes:
                assert (yield lane.cen) == 1
        yield dut.bus.cyc.eq(0)
        yield dut.bus.stb.eq(0)
        yield rst.eq(0)
        yield
        yield from _transaction(dut.bus, addr=2, we=0)
        ack, err, data, _ = yield from _transaction(dut.bus, addr=2, we=0)
        assert (ack, err, data) == (1, 0, 0)

    run_simulation(dut, [bench(), *_model_generators(dut, memories)])


# ---------------------------------------------------------------------------
# synthesis stubs


def test_blackbox_verilog_output(monkeypatch=None):
    text = blackbox_verilog()
    for macro, depth, addr_width in (
        (MACRO_64, 64, 6), (MACRO_128, 128, 7),
        (MACRO_256, 256, 8), (MACRO_512, 512, 9),
    ):
        assert text.count(f"(* blackbox *)\nmodule {macro} (") == 1
        assert f"input  wire [{addr_width - 1}:0] A" in text
    for port in ("CLK", "CEN", "GWEN", "WEN", "A", "D", "Q"):
        assert f" {port}," in text or f" {port}\n" in text, port
    assert "input  wire [7:0] WEN" in text
    assert "input  wire [7:0] D" in text
    assert "output wire [7:0] Q" in text
    assert "VDD" not in text and "VSS" not in text

    one = blackbox_verilog(macros=(MACRO_64,))
    assert f"module {MACRO_64} (" in one
    assert f"module {MACRO_512} (" not in one
    with pytest.raises(ValueError):
        blackbox_verilog(macros=("unknown",))
