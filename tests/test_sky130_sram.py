"""Pure-Python Migen simulation tests for the sky130 SRAM Wishbone adapter.

The sky130 OpenRAM macro is replaced by a small behavioral model attached to
the adapter's exposed macro-port signals (``dut.banks[i]``); no Verilog
simulator or real macro model is needed.  The model mirrors the macro's
contract: inputs are sampled at a rising edge, reads return the addressed
word for the following cycle, and ``dout0`` is invalidated when the macro is
not selected.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from migen.sim import run_simulation  # noqa: E402

from litex_tapeout.ip import sky130_sram  # noqa: E402
from litex_tapeout.ip.sky130_sram import (  # noqa: E402
    DEFAULT_MACRO, MACROS, Sky130WishboneSRAM, blackbox_verilog, macro_views,
)


UNKNOWN = 0xDEADBEEF
MACRO_2K = "sky130_sram_2kbyte_1rw1r_32x512_8"
MACRO_1K = "sky130_sram_1kbyte_1rw1r_32x256_8"


def _install_no_instance(monkeypatch):
    """Drop the yosys Instance special; simulation drives the port signals."""
    monkeypatch.setattr(Sky130WishboneSRAM, "_add_macro",
                        lambda self, bank: None)


def _make(monkeypatch, *, instance="u_ram", size, macro=DEFAULT_MACRO,
          read_only=False, rst=None):
    _install_no_instance(monkeypatch)
    return Sky130WishboneSRAM(instance=instance, size=size, macro=macro,
                              read_only=read_only, rst=rst)


def _macro_model(bank, depth, memory):
    """Behavioral stand-in for one sky130 macro (port 0 only)."""
    yield "passive"
    while True:
        csb0 = yield bank.csb0
        web0 = yield bank.web0
        wmask0 = yield bank.wmask0
        addr0 = (yield bank.addr0) % depth
        din0 = yield bank.din0
        new_dout = UNKNOWN
        if csb0 == 0:
            if web0 == 0:
                for byte in range(4):
                    if (wmask0 >> byte) & 1:
                        mask = 0xFF << (8 * byte)
                        memory[addr0] = (memory[addr0] & ~mask) | (din0 & mask)
            else:
                new_dout = memory[addr0]
        yield bank.dout0.eq(new_dout)
        yield


def _model_generators(dut, memories):
    return [_macro_model(bank, dut.macro_memory["depth"], memories[bank.name])
            for bank in dut.banks]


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
    master-sample edge, i.e. the same 2-edge response latency as the IHP
    adapter (request sampled at E, ACK sampled by the master at E+2).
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

    Returns the list of data words, one per address.  Because the bus is
    pipelined only in the sense that the next address is presented as soon as
    ACK is seen, a bank-select mux not delayed to match the macro read
    latency would return the wrong bank's word.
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
    assert MACROS[MACRO_1K] == (256, 32, 8)
    assert MACROS[MACRO_2K] == (512, 32, 9)
    assert DEFAULT_MACRO == MACRO_2K

    _install_no_instance(monkeypatch)
    with pytest.raises(ValueError):
        Sky130WishboneSRAM(instance="u_ram", size=0)
    with pytest.raises(ValueError):
        Sky130WishboneSRAM(instance="u_ram", size=1000, macro=MACRO_1K)
    with pytest.raises(ValueError):
        Sky130WishboneSRAM(instance="u_ram", size=2048, macro="no_such_macro")

    single = Sky130WishboneSRAM(instance="u_ram", size=2048, macro=MACRO_2K)
    assert [bank.name for bank in single.banks] == ["u_ram"]
    two = Sky130WishboneSRAM(instance="u_ram", size=4096, macro=MACRO_2K)
    assert [bank.name for bank in two.banks] == ["u_ram_bank0", "u_ram_bank1"]
    three = Sky130WishboneSRAM(instance="u_ram", size=4096, macro=MACRO_1K)
    assert [bank.name for bank in three.banks] == [
        "u_ram_bank0", "u_ram_bank1", "u_ram_bank2", "u_ram_bank3"]


# ---------------------------------------------------------------------------
# simulation behavior


def test_single_bank_write_read_and_byte_lanes(monkeypatch):
    dut = _make(monkeypatch, instance="u_ram", size=1024, macro=MACRO_1K)
    memories = {bank.name: [0] * 256 for bank in dut.banks}

    def bench():
        yield from _bus_idle(dut.bus)
        yield
        # full-word write and read back, single 1 kB bank
        ack, err, _, edges = yield from _transaction(
            dut.bus, addr=5, we=1, data=0xDEADBEEF, sel=0xF)
        assert (ack, err, edges) == (1, 0, 3)
        ack, err, data, _ = yield from _transaction(dut.bus, addr=5, we=0)
        assert (ack, err, data) == (1, 0, 0xDEADBEEF)

        # byte-lane write: sel=0b0101 writes bytes 0 and 2 only
        yield from _transaction(dut.bus, addr=5, we=1, data=0x12345678,
                                sel=0b0101)
        expected = (0xDEADBEEF & ~0x00FF00FF) | (0x12345678 & 0x00FF00FF)
        _, _, data, _ = yield from _transaction(dut.bus, addr=5, we=0)
        assert data == expected == 0xDE34BE78

        # sel=0b1010 writes bytes 1 and 3 only
        yield from _transaction(dut.bus, addr=5, we=1, data=0xA1B2C3D4,
                                sel=0b1010)
        expected = (expected & ~0xFF00FF00) | (0xA1B2C3D4 & 0xFF00FF00)
        _, _, data, _ = yield from _transaction(dut.bus, addr=5, we=0)
        assert data == expected == 0xA134C378

        # a second address is independent
        yield from _transaction(dut.bus, addr=6, we=1, data=0x0BADF00D)
        _, _, data, _ = yield from _transaction(dut.bus, addr=6, we=0)
        assert data == 0x0BADF00D
        assert memories["u_ram"][0] == 0

    run_simulation(dut, [bench(), *_model_generators(dut, memories)])


def test_two_banks_same_offset_and_back_to_back_alternating_reads(monkeypatch):
    dut = _make(monkeypatch, instance="u_ram", size=4096, macro=MACRO_2K)
    memories = {bank.name: [0] * 512 for bank in dut.banks}
    bank0, bank1 = dut.banks

    def bench():
        yield from _bus_idle(dut.bus)
        yield
        # same word offset 7 in each bank (word address 7 and 512 + 7)
        yield from _transaction(dut.bus, addr=7, we=1, data=0x11111111)
        yield from _transaction(dut.bus, addr=512 + 7, we=1, data=0x22222222)
        yield from _transaction(dut.bus, addr=8, we=1, data=0x33333333)
        yield from _transaction(dut.bus, addr=512 + 8, we=1, data=0x44444444)

        # only the selected bank asserts csb0 (active low) on a request
        yield from _present(dut.bus, 7, 0)
        yield
        assert (yield bank0.csb0) == 0
        assert (yield bank1.csb0) == 1
        assert (yield bank0.addr0) == 7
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
    dut = _make(monkeypatch, instance="u_rom", size=2048, macro=MACRO_2K,
                read_only=True)
    # contents come from the physical image: preload the stand-in macro
    memories = {bank.name: [0] * 512 for bank in dut.banks}
    memories["u_rom"][3] = 0xCAFEBABE

    def bench():
        yield from _bus_idle(dut.bus)
        yield
        ack, err, data, edges = yield from _transaction(
            dut.bus, addr=3, we=0)
        assert (ack, err, data, edges) == (1, 0, 0xCAFEBABE, 3)

        # write attempt returns ERR (not ACK), same latency, and does not
        # change the array or ever drive the macro write enable low
        ack, err, _, edges = yield from _transaction(
            dut.bus, addr=3, we=1, data=0x12345678, sel=0xF)
        assert (ack, err, edges) == (0, 1, 3)
        ack, err, data, _ = yield from _transaction(dut.bus, addr=3, we=0)
        assert (ack, err, data) == (1, 0, 0xCAFEBABE)

    # Also check the macro pins are tied off while the write transaction is
    # being presented.
    def monitor_pins():
        yield "passive"
        while True:
            yield
            assert (yield dut.banks[0].web0) == 1
            assert (yield dut.banks[0].wmask0) == 0
            assert (yield dut.banks[0].din0) == 0

    run_simulation(dut, [bench(), monitor_pins(),
                         *_model_generators(dut, memories)])


def test_latency_contract_and_abort_matches_ihp(monkeypatch):
    """Response contract identical to litex_tapeout.ip.ihp_sram.

    The request is sampled at edge E, the ACK register asserts at E+1 and a
    synchronous master samples it at E+2 (three simulator yields after the
    request is presented).  Dropping CYC/STB before the response produces no
    ACK/ERR.
    """
    dut = _make(monkeypatch, instance="u_ram", size=1024, macro=MACRO_1K)
    memories = {bank.name: [0] * 256 for bank in dut.banks}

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


def test_reset_blocks_requests_and_responses(monkeypatch):
    from migen import Signal

    rst = Signal()
    dut = _make(monkeypatch, instance="u_ram", size=1024, macro=MACRO_1K,
                rst=rst)
    memories = {bank.name: [0] * 256 for bank in dut.banks}

    def bench():
        yield rst.eq(1)
        yield from _bus_idle(dut.bus)
        yield from _present(dut.bus, 2, 1, 0xAAAAAAAA)
        for _ in range(4):
            yield
            assert (yield dut.bus.ack) == 0
            assert (yield dut.bus.err) == 0
            assert (yield dut.banks[0].csb0) == 1
        yield dut.bus.cyc.eq(0)
        yield dut.bus.stb.eq(0)
        yield rst.eq(0)
        yield
        yield from _transaction(dut.bus, addr=2, we=0)
        ack, err, data, _ = yield from _transaction(dut.bus, addr=2, we=0)
        assert (ack, err, data) == (1, 0, 0)

    run_simulation(dut, [bench(), *_model_generators(dut, memories)])


# ---------------------------------------------------------------------------
# synthesis stubs and PDK views


def test_blackbox_verilog_output(monkeypatch=None):
    text = blackbox_verilog()
    for macro, addr_width in ((MACRO_1K, 8), (MACRO_2K, 9)):
        assert text.count(f"(* blackbox *)\nmodule {macro} (") == 1
        assert f"input  wire [{addr_width - 1}:0] addr0" in text
        assert f"input  wire [{addr_width - 1}:0] addr1" in text
    for port in ("clk0", "csb0", "web0", "wmask0", "addr0", "din0", "dout0",
                 "clk1", "csb1", "addr1", "dout1"):
        assert f" {port}," in text or f" {port}\n" in text, port
    assert "vccd1" not in text and "vssd1" not in text

    one = blackbox_verilog(macros=(MACRO_1K,))
    assert f"module {MACRO_1K} (" in one
    assert f"module {MACRO_2K} (" not in one
    with pytest.raises(ValueError):
        blackbox_verilog(macros=("unknown",))


def test_macro_views_paths_exist():
    sky130_root = Path.home() / ".ciel/sky130A"
    if not (sky130_root / "libs.ref/sky130_sram_macros").is_dir():
        pytest.skip("sky130A PDK not installed")
    for macro in MACROS:
        views = macro_views(macro)
        assert set(views) == {"lef", "gds", "liberty", "verilog_blackbox"}
        assert views["liberty"].endswith(
            f"/{macro}_TT_1p8V_25C.lib")
        for key, relative in views.items():
            path = sky130_root / relative
            assert path.is_file(), f"{macro} {key} missing: {path}"
    with pytest.raises(ValueError):
        macro_views("unknown")
