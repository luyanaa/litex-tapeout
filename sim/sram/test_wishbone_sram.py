"""cocotb functional tests for litex_tapeout.ip.ihp_sram.WishboneSRAM.

DUT: ``sram_harness`` (harness.py) = the WishboneSRAM adapter wired to the
official IHP behavioral model ``RM_IHPSG13_1P_1024x32_c2_bm_bist`` compiled
with ``FUNCTIONAL`` defined (A_DLY tied to 1, all BIST pins tied to 0).

A scoreboard keeps a reference memory: every accepted write is applied at
the cycle the macro samples it (the macro writes at its request edge, even
if the master aborts afterwards), and every ACK/ERR response is checked
for protocol (response only with CYC, never during reset, exactly 2 rising
edges after CYC/STB) and for read data.  Covered risks:

- read latency: ACK 2 rising edges after the request, A_DOUT stable
- byte write: all 16 SEL patterns write exactly their byte lanes
- back-to-back: continuous CYC, no lost or duplicated transactions
- CYC abort: dropping CYC before ACK produces no response
- read-only: writes terminate with ERR, never ACK, content unchanged
- address decode: word addresses 0..1023 distinct, wrap modulo 1024
- reset: no macro access, no spurious ACK/ERR during or after reset
- BIST: pins are elaboration-time constants (checked in the harness source)
"""

import logging
import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

log = logging.getLogger("cocotb.test")

MODE = os.environ.get("SRAM_TB_MODE", "rw")  # "rw" or "ro"
READ_ONLY = MODE == "ro"
RANDOM_TXNS = int(os.environ.get("SRAM_TB_RANDOM", "2000"))
SEED = int(os.environ.get("SRAM_TB_SEED", "1"))
DEPTH = 1024
MASK32 = 0xFFFFFFFF

def sel_to_bm(sel):
    bm = 0
    for i in range(4):
        if (sel >> i) & 1:
            bm |= 0xFF << (8 * i)
    return bm


def binstr(sig):
    value = sig.value
    try:
        return value.binstr
    except AttributeError:
        return str(value)


class Scoreboard:
    """Reference memory + expected-response queue, driven by the bus monitor."""

    def __init__(self, dut):
        self.dut = dut
        self.mem = [None] * DEPTH  # None = never written (macro output is X)
        self.queue = []            # (adr, we, accept_cycle) awaiting a response
        self.accepted = 0
        self.responded = 0
        self.abandoned = 0
        self.prev_pending = 0
        self.cycle = 0

    async def monitor(self):
        dut = self.dut
        while True:
            await RisingEdge(dut.sys_clk)
            await ReadOnly()
            self.cycle += 1
            rst = int(dut.sys_rst.value)
            ack = int(dut.ack.value)
            err = int(dut.err.value)
            cyc = int(dut.cyc.value)
            pending = int(dut.pending.value)
            if rst:
                assert not ack and not err, f"cycle {self.cycle}: response during reset"
                assert not pending, f"cycle {self.cycle}: pending survived reset"
                assert not int(dut.request.value), f"cycle {self.cycle}: macro access during reset"
                if self.prev_pending and self.queue:
                    self.queue.pop()
                    self.abandoned += 1
            else:
                if ack or err:
                    assert cyc, f"cycle {self.cycle}: ACK/ERR without CYC"
                    assert self.queue, f"cycle {self.cycle}: unexpected response"
                    adr, we, accept_cycle = self.queue.pop(0)
                    self.responded += 1
                    latency = self.cycle - accept_cycle
                    # accept edge: pending rises; the response follows on the
                    # next edge (2 rising edges after CYC/STB were asserted)
                    assert latency == 1, (
                        f"cycle {self.cycle}: response latency {latency}, expected 1")
                    if err:
                        assert READ_ONLY and we, f"cycle {self.cycle}: unexpected ERR"
                    else:
                        assert not (READ_ONLY and we), (
                            f"cycle {self.cycle}: ACK for read-only write")
                        if not we and not READ_ONLY:
                            got = binstr(dut.dat_r)
                            exp = self.mem[adr]
                            if exp is None:
                                assert "x" in got.lower(), (
                                    f"cycle {self.cycle}: adr={adr:#x} read {got}, expected X")
                            else:
                                assert got == f"{exp:032b}", (
                                    f"cycle {self.cycle}: read adr={adr:#x} got {got}, "
                                    f"expected {exp:#x}")
                if pending and not self.prev_pending:
                    # request accepted at this edge: the macro sampled the inputs
                    adr = int(dut.adr.value) & (DEPTH - 1)
                    we = int(dut.we.value)
                    if we and not READ_ONLY:
                        bm = sel_to_bm(int(dut.sel.value))
                        data = int(dut.dat_w.value)
                        old = self.mem[adr] or 0
                        self.mem[adr] = ((old & ~bm) | (data & bm)) & MASK32
                    self.queue.append((adr, we, self.cycle))
                    self.accepted += 1
                elif self.prev_pending and not pending and not (ack or err):
                    # CYC abort: transaction finished without a response
                    assert self.queue, f"cycle {self.cycle}: lost pending transaction"
                    self.queue.pop()
                    self.abandoned += 1
            self.prev_pending = pending


_scoreboard = None  # shared across tests: the macro memory persists per sim


async def setup(dut):
    # cocotb kills background tasks at the end of each test, so every test
    # starts its own clock and its own monitor on the shared scoreboard.
    global _scoreboard
    cocotb.start_soon(Clock(dut.sys_clk, 10, unit="ns").start())
    dut.sys_rst.value = 1
    dut.cyc.value = 0
    dut.stb.value = 0
    dut.we.value = 0
    dut.adr.value = 0
    dut.dat_w.value = 0
    dut.sel.value = 0
    for _ in range(3):
        await RisingEdge(dut.sys_clk)
    await FallingEdge(dut.sys_clk)
    dut.sys_rst.value = 0
    if _scoreboard is None:
        _scoreboard = Scoreboard(dut)
    sb = _scoreboard
    task = cocotb.start_soon(sb.monitor())
    await RisingEdge(dut.sys_clk)
    return sb, task


async def wb_txn(dut, adr, we, data=0, sel=0xF):
    """One classic Wishbone transaction; returns (ack, err, dat_r_binstr)."""
    await FallingEdge(dut.sys_clk)
    dut.cyc.value = 1
    dut.stb.value = 1
    dut.we.value = we
    dut.adr.value = adr
    dut.dat_w.value = data
    dut.sel.value = sel
    while True:
        await RisingEdge(dut.sys_clk)
        await ReadOnly()
        if int(dut.ack.value) or int(dut.err.value):
            break
    ack = int(dut.ack.value)
    err = int(dut.err.value)
    dat_r = binstr(dut.dat_r)
    await FallingEdge(dut.sys_clk)
    dut.cyc.value = 0
    dut.stb.value = 0
    return ack, err, dat_r


async def wb_abort(dut, adr, we, data=0, sel=0xF):
    """Assert CYC/STB for one cycle, then drop them before the response."""
    await FallingEdge(dut.sys_clk)
    dut.cyc.value = 1
    dut.stb.value = 1
    dut.we.value = we
    dut.adr.value = adr
    dut.dat_w.value = data
    dut.sel.value = sel
    await RisingEdge(dut.sys_clk)
    await ReadOnly()
    assert not int(dut.ack.value) and not int(dut.err.value), "response too early"
    await FallingEdge(dut.sys_clk)
    dut.cyc.value = 0
    dut.stb.value = 0
    for _ in range(3):
        await RisingEdge(dut.sys_clk)
        await ReadOnly()
        assert not int(dut.ack.value) and not int(dut.err.value), "ACK/ERR after CYC abort"


async def wb_reset_pulse(dut, hold=1, with_txn=False, adr=0x123, data=0xCAFEBABE):
    """Pulse sys_rst; optionally with an in-flight write transaction."""
    if with_txn:
        await FallingEdge(dut.sys_clk)
        dut.cyc.value = 1
        dut.stb.value = 1
        dut.we.value = 1
        dut.adr.value = adr
        dut.dat_w.value = data
        dut.sel.value = 0xF
        await RisingEdge(dut.sys_clk)
        await ReadOnly()
        assert int(dut.pending.value) == 1, "transaction not accepted"
    await FallingEdge(dut.sys_clk)
    dut.sys_rst.value = 1
    for _ in range(hold):
        await RisingEdge(dut.sys_clk)
        await ReadOnly()
        assert not int(dut.ack.value) and not int(dut.err.value), "response during reset"
        assert not int(dut.request.value), "macro access during reset"
    await FallingEdge(dut.sys_clk)
    dut.sys_rst.value = 0
    dut.cyc.value = 0
    dut.stb.value = 0
    for _ in range(3):
        await RisingEdge(dut.sys_clk)
        await ReadOnly()
        assert not int(dut.ack.value) and not int(dut.err.value), "ACK/ERR after reset"


@cocotb.test()
async def test_read_latency_and_data_stability(dut):
    """ACK exactly 2 cycles after the request; A_DOUT stable at and after ACK."""
    if READ_ONLY:
        log.info("skipped in read-only mode")
        return
    sb, task = await setup(dut)
    try:
        await wb_txn(dut, adr=5, we=1, data=0xDEADBEEF, sel=0xF)
        await FallingEdge(dut.sys_clk)
        dut.cyc.value = 1
        dut.stb.value = 1
        dut.we.value = 0
        dut.adr.value = 5
        dut.sel.value = 0xF
        await RisingEdge(dut.sys_clk)
        await ReadOnly()
        assert int(dut.pending.value) == 1
        assert not int(dut.ack.value), "ACK before the request was accepted"
        await RisingEdge(dut.sys_clk)
        await ReadOnly()
        assert int(dut.ack.value) and not int(dut.err.value), (
            "no ACK 2 rising edges after CYC/STB")
        assert binstr(dut.dat_r) == f"{0xDEADBEEF:032b}"
        stable = binstr(dut.dat_r)
        await RisingEdge(dut.sys_clk)
        await ReadOnly()
        assert binstr(dut.dat_r) == stable, "A_DOUT changed right after ACK"
        assert not int(dut.ack.value), "ACK did not deassert"
        await FallingEdge(dut.sys_clk)
        dut.cyc.value = 0
        dut.stb.value = 0
        for _ in range(3):
            await RisingEdge(dut.sys_clk)
        assert not sb.queue and sb.abandoned == 0
    finally:
        task.kill()


@cocotb.test()
async def test_byte_write_all_sel(dut):
    """Every SEL pattern writes exactly its byte lanes."""
    if READ_ONLY:
        log.info("skipped in read-only mode")
        return
    sb, task = await setup(dut)
    try:
        await wb_txn(dut, adr=16, we=1, data=0x12345678, sel=0xF)
        for sel in range(16):
            base = sb.mem[16]
            await wb_txn(dut, adr=16, we=1, data=0xA5A5A5A5, sel=sel)
            bm = sel_to_bm(sel)
            exp = ((base & ~bm) | (0xA5A5A5A5 & bm)) & MASK32
            assert sb.mem[16] == exp, f"model wrong for sel={sel:#x}"
            ack, err, dat_r = await wb_txn(dut, adr=16, we=0)
            assert ack and not err
            assert dat_r == f"{exp:032b}", f"sel={sel:#x}: read {dat_r}, expected {exp:#032b}"
        assert not sb.queue
    finally:
        task.kill()


@cocotb.test()
async def test_back_to_back(dut):
    """Continuous CYC with changing address: no lost or duplicated ACKs."""
    if READ_ONLY:
        log.info("skipped in read-only mode")
        return
    sb, task = await setup(dut)
    try:
        rng = random.Random(0xB2B)
        n = 60
        accepted0, responded0 = sb.accepted, sb.responded
        await FallingEdge(dut.sys_clk)
        dut.cyc.value = 1
        dut.stb.value = 1
        for _ in range(n):
            we = 1 if rng.random() < 0.5 else 0
            dut.we.value = we
            dut.adr.value = rng.randrange(DEPTH)
            dut.dat_w.value = rng.getrandbits(32)
            dut.sel.value = 0xF
            while True:
                await RisingEdge(dut.sys_clk)
                await ReadOnly()
                if int(dut.ack.value) or int(dut.err.value):
                    break
            await FallingEdge(dut.sys_clk)
        dut.cyc.value = 0
        dut.stb.value = 0
        for _ in range(4):
            await RisingEdge(dut.sys_clk)
        assert sb.responded - responded0 == n and sb.accepted - accepted0 == n \
            and not sb.queue, (
            f"accepted={sb.accepted - accepted0} responded={sb.responded - responded0} "
            f"queued={len(sb.queue)}")
    finally:
        task.kill()


@cocotb.test()
async def test_cyc_abort(dut):
    """Dropping CYC before ACK must not produce a response; a later
    transaction must still complete normally."""
    if READ_ONLY:
        log.info("skipped in read-only mode")
        return
    sb, task = await setup(dut)
    try:
        abandoned0 = sb.abandoned
        await wb_txn(dut, adr=32, we=1, data=0x11111111, sel=0xF)
        # Abort a write after its request edge: the macro has already sampled
        # it, so the data lands, but no ACK may be returned.
        await wb_abort(dut, adr=32, we=1, data=0x22222222, sel=0xF)
        ack, err, dat_r = await wb_txn(dut, adr=32, we=0)
        assert ack and dat_r == f"{0x22222222:032b}"
        # Abort a read as well.
        await wb_abort(dut, adr=32, we=0)
        ack, err, dat_r = await wb_txn(dut, adr=32, we=0)
        assert ack and dat_r == f"{0x22222222:032b}"
        for _ in range(3):
            await RisingEdge(dut.sys_clk)
        assert sb.abandoned - abandoned0 == 2 and not sb.queue, (
            f"abandoned={sb.abandoned - abandoned0} queued={len(sb.queue)}")
    finally:
        task.kill()


@cocotb.test()
async def test_address_wrap(dut):
    """Word addresses are truncated to 10 bits: 0..1023 distinct, 1024 wraps to 0."""
    if READ_ONLY:
        log.info("skipped in read-only mode")
        return
    sb, task = await setup(dut)
    try:
        def pattern(a):
            return (a * 2654435761 + 0x5BD1E995) & MASK32

        for adr in range(DEPTH):
            await wb_txn(dut, adr=adr, we=1, data=pattern(adr), sel=0xF)
        for adr in range(DEPTH):
            ack, err, dat_r = await wb_txn(dut, adr=adr, we=0)
            assert ack and dat_r == f"{pattern(adr):032b}", f"alias inside 0..1023 at {adr:#x}"
        # adr[31:10] is dropped by the adapter: word address 1024 aliases to 0.
        await wb_txn(dut, adr=DEPTH, we=1, data=0x600DFEED, sel=0xF)
        ack, err, dat_r = await wb_txn(dut, adr=0, we=0)
        assert dat_r == f"{0x600DFEED:032b}"
        ack, err, dat_r = await wb_txn(dut, adr=DEPTH, we=0)
        assert dat_r == f"{0x600DFEED:032b}"
        ack, err, dat_r = await wb_txn(dut, adr=DEPTH + 7, we=0)
        assert dat_r == f"{pattern(7):032b}"
        assert not sb.queue
    finally:
        task.kill()


@cocotb.test()
async def test_reset(dut):
    """Reset clears the bridge: no ACK/ERR, no macro access; in-flight
    transactions are abandoned without a response."""
    sb, task = await setup(dut)
    try:
        if not READ_ONLY:
            await wb_txn(dut, adr=48, we=1, data=0x33333333, sel=0xF)
            await wb_reset_pulse(dut, hold=2, with_txn=True, adr=48, data=0x44444444)
            # The write accepted before reset still landed in the macro.
            ack, err, dat_r = await wb_txn(dut, adr=48, we=0)
            assert ack and dat_r == f"{0x44444444:032b}"
        for _ in range(3):
            await wb_reset_pulse(dut, hold=1)
        ack, err, _ = await wb_txn(dut, adr=0, we=0)
        assert ack and not err
        for _ in range(3):
            await RisingEdge(dut.sys_clk)
        assert not sb.queue, f"queued={len(sb.queue)}"
        log.info(
            f"reset done: accepted={sb.accepted} responded={sb.responded} "
            f"abandoned={sb.abandoned}")
    finally:
        task.kill()


@cocotb.test()
async def test_read_only_write_returns_err(dut):
    """read_only: a write is terminated with ERR (not ACK) at the normal
    latency and the macro content is unchanged."""
    if not READ_ONLY:
        log.info("skipped in rw mode")
        return
    sb, task = await setup(dut)
    try:
        ack, err, first = await wb_txn(dut, adr=7, we=0)
        assert ack and not err
        await FallingEdge(dut.sys_clk)
        dut.cyc.value = 1
        dut.stb.value = 1
        dut.we.value = 1
        dut.adr.value = 7
        dut.dat_w.value = 0xFFFFFFFF
        dut.sel.value = 0xF
        await RisingEdge(dut.sys_clk)
        await ReadOnly()
        assert int(dut.pending.value) == 1
        await RisingEdge(dut.sys_clk)
        await ReadOnly()
        assert int(dut.err.value) and not int(dut.ack.value), (
            "write must terminate with ERR 2 rising edges after CYC/STB")
        await FallingEdge(dut.sys_clk)
        dut.cyc.value = 0
        dut.stb.value = 0
        for _ in range(3):
            await RisingEdge(dut.sys_clk)
        ack, err, second = await wb_txn(dut, adr=7, we=0)
        assert ack and not err
        assert first == second, "read-only macro content changed by a write attempt"
        assert not sb.queue
    finally:
        task.kill()


@cocotb.test()
async def test_random_wishbone(dut):
    """Random reads/writes with CYC aborts and reset pulses, checked by the scoreboard."""
    sb, task = await setup(dut)
    rng = random.Random(SEED)
    try:
        for _ in range(RANDOM_TXNS):
            adr = rng.randrange(DEPTH) if rng.random() < 0.9 else rng.randrange(4 * DEPTH)
            we = 1 if rng.random() < (0.3 if READ_ONLY else 0.5) else 0
            data = rng.getrandbits(32)
            sel = 0xF  # partial byte masks are covered by the directed test
            r = rng.random()
            if r < 0.04:
                await wb_abort(dut, adr=adr, we=we, data=data, sel=sel)
            elif r < 0.06:
                await wb_reset_pulse(
                    dut, hold=rng.choice([1, 2]), with_txn=(rng.random() < 0.5))
            else:
                await wb_txn(dut, adr=adr, we=we, data=data, sel=sel)
        for _ in range(5):
            await RisingEdge(dut.sys_clk)
        assert not sb.queue, f"{len(sb.queue)} transactions without response"
        log.info(
            f"random done: accepted={sb.accepted} responded={sb.responded} "
            f"abandoned={sb.abandoned}")
    finally:
        task.kill()
