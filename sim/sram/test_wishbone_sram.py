"""cocotb functional tests for litex_tapeout.ip.ihp_sram.WishboneSRAM.

DUT: ``sram_harness`` (harness.py) = an RTL Wishbone master fixture driving
the WishboneSRAM adapter, wired to the official IHP behavioral model
``RM_IHPSG13_1P_1024x32_c2_bm_bist`` compiled with ``FUNCTIONAL`` defined
(A_DLY tied to 1, all BIST pins tied to 0).

Timing contract (measured with the two-phase monitor below): the macro
samples a request at edge E; ACK is asserted on the bus from edge E+2
(``response_valid``), and a synchronous master samples it at edge E+3 —
i.e. CYC is high for 3 cycles per transaction.  "2-cycle ACK latency" below
always means "2 edges after the request edge".

The monitor samples signals at the falling edge (what the next rising edge
will sample — what a real master/SRAM sees) and checks registered state
(pending) after the rising edge.  The scoreboard keeps a reference memory
with a per-word known-bit mask: unwritten macro bits are X and must stay X.

Covered risks:
- read latency: response 2 edges after the request edge, A_DOUT stable
- byte write: all 16 SEL patterns + random SEL, against fresh base values
- rapid sequential transactions: no lost or duplicated responses
- CYC abort: dropping CYC before the response produces no ACK/ERR
- read-only: writes terminate with ERR, never ACK, content unchanged
- address decode: word addresses 0..1023 distinct, wrap modulo 1024
- reset: no macro access, no response during or right after reset
- BIST: pins are elaboration-time constants (checked in the harness source)
"""

import logging
import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from wb_driver import binstr, master_start, master_txn, master_wait, pulse_reset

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


class Scoreboard:
    """Reference memory with per-word known-bit mask + response queue."""

    def __init__(self, dut):
        self.dut = dut
        self.value = [0] * DEPTH
        self.known = [0] * DEPTH  # bit mask of initialized bits per word
        self.queue = []           # (adr, we, accept_cycle) awaiting a response
        self.accepted = 0
        self.responded = 0
        self.abandoned = 0
        self.abandoned_reads = 0
        self.abandoned_writes = 0
        self.cycle = 0

    def apply_write(self, adr, we, sel, data):
        if we and not READ_ONLY:
            bm = sel_to_bm(sel)
            self.value[adr] = ((self.value[adr] & ~bm) | (data & bm)) & MASK32
            self.known[adr] |= bm

    def check_read(self, adr, got, cycle):
        if READ_ONLY:
            return
        exp_v, exp_k = self.value[adr], self.known[adr]
        for i in range(32):
            bit = got[31 - i]  # binstr is msb-first
            if (exp_k >> i) & 1:
                assert bit == str((exp_v >> i) & 1), (
                    f"cycle {cycle}: read adr={adr:#x} bit {i}: got {bit}, "
                    f"expected {(exp_v >> i) & 1} (word {exp_v:#x})")
            else:
                assert bit in "xX", (
                    f"cycle {cycle}: read adr={adr:#x} bit {i}: got {bit}, "
                    f"expected X (never written)")

    async def monitor(self):
        dut = self.dut
        while True:
            # Phase 1 (falling edge): record what the next rising edge samples.
            await FallingEdge(dut.sys_clk)
            pre = {
                "rst": int(dut.sys_rst.value),
                "cyc": int(dut.obs_cyc.value),
                "stb": int(dut.obs_stb.value),
                "ack": int(dut.obs_ack.value),
                "err": int(dut.obs_err.value),
                "adr": int(dut.obs_adr.value),
                "we": int(dut.obs_we.value),
                "sel": int(dut.obs_sel.value),
                "dat": int(dut.obs_dat_w.value),
                "pending": int(dut.sram_pending.value),
                # exact accept condition from the adapter (bus.ack is not the
                # internal ack register: read-only writes split it into ERR)
                "request": int(dut.sram_request.value),
            }
            # Phase 2 (rising edge): check registered state transitions.
            await RisingEdge(dut.sys_clk)
            await ReadOnly()
            self.cycle += 1
            pending_post = int(dut.sram_pending.value)
            if pre["rst"]:
                assert not pre["ack"] and not pre["err"], (
                    f"cycle {self.cycle}: response during reset")
                assert not int(dut.sram_request.value), (
                    f"cycle {self.cycle}: macro access during reset")
            else:
                # request accepted at this edge (sampled from the adapter)
                if pre["request"]:
                    adr = pre["adr"] & (DEPTH - 1)
                    self.apply_write(adr, pre["we"], pre["sel"], pre["dat"])
                    self.queue.append((adr, pre["we"], self.cycle))
                    self.accepted += 1
                if pre["ack"] or pre["err"]:
                    # a synchronous master samples the response at this edge
                    assert pre["cyc"] and pre["stb"], (
                        f"cycle {self.cycle}: ACK/ERR without CYC/STB")
                    assert self.queue, f"cycle {self.cycle}: unexpected response"
                    adr, we, accept_cycle = self.queue.pop(0)
                    self.responded += 1
                    latency = self.cycle - accept_cycle
                    assert latency == 2, (
                        f"cycle {self.cycle}: response {latency} edges after the "
                        f"request edge, expected 2")
                    if pre["err"]:
                        assert READ_ONLY and we, f"cycle {self.cycle}: unexpected ERR"
                    else:
                        assert not (READ_ONLY and we), (
                            f"cycle {self.cycle}: ACK for read-only write")
                        if not we:
                            self.check_read(adr, binstr(dut.obs_dat_r), self.cycle)
            # A queued transaction must be answered within 2 edges; if not,
            # it was aborted (CYC dropped) and completes silently.
            if self.queue and self.cycle - self.queue[0][2] > 2:
                adr, we, accept_cycle = self.queue.pop(0)
                log.info(f"cycle {self.cycle}: abandoned adr={adr:#x} we={we} "
                         f"accepted_at={accept_cycle}")
                self.abandoned += 1
                if we:
                    self.abandoned_writes += 1
                else:
                    self.abandoned_reads += 1


_scoreboard = None  # shared across tests: the macro memory persists per sim


async def setup(dut):
    # cocotb kills background tasks at the end of each test, so every test
    # starts its own clock and its own monitor on the shared scoreboard.
    global _scoreboard
    cocotb.start_soon(Clock(dut.sys_clk, 10, unit="ns").start())
    dut.sys_rst.value = 1
    dut.cmd_valid.value = 0
    dut.cmd_abort.value = 0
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


@cocotb.test(skip=READ_ONLY)
async def test_read_latency_and_data_stability(dut):
    """Response 2 edges after the request edge (master done on the 3rd edge
    after cmd); A_DOUT stable and correct at the sampled response."""
    sb, task = await setup(dut)
    try:
        await master_txn(dut, adr=5, we=1, data=0xDEADBEEF, sel=0xF)
        aborted, err, dat, edges = await master_txn(dut, adr=5, we=0)
        assert not aborted and not err
        assert edges == 3, f"master completed after {edges} edges, expected 3"
        assert dat == f"{0xDEADBEEF:032b}"
        # a second identical read must return identical, stable data
        aborted, err, dat2, _ = await master_txn(dut, adr=5, we=0)
        assert dat2 == dat
        assert not sb.queue
    finally:
        task.cancel()


@cocotb.test(skip=READ_ONLY)
async def test_byte_write_all_sel(dut):
    """Every SEL pattern writes exactly its byte lanes.  The base value is
    restored to a distinct pattern before each SEL so a wrongly-written byte
    can never hide behind a previous 0xA5 byte."""
    sb, task = await setup(dut)
    try:
        for sel in range(16):
            base, data = 0x12345678, 0xEDCBA987
            await master_txn(dut, adr=16, we=1, data=base, sel=0xF)
            await master_txn(dut, adr=16, we=1, data=data, sel=sel)
            bm = sel_to_bm(sel)
            expected = ((base & ~bm) | (data & bm)) & MASK32
            aborted, err, actual, _ = await master_txn(dut, adr=16, we=0)
            assert not err and not aborted
            assert actual == f"{expected:032b}", (
                f"sel={sel:#04x}: read {actual}, expected {expected:032b}")
        assert not sb.queue
    finally:
        task.cancel()


@cocotb.test(skip=READ_ONLY)
async def test_rapid_sequential(dut):
    """Transactions issued back-to-back (next cmd the cycle after done):
    no lost or duplicated responses."""
    sb, task = await setup(dut)
    try:
        rng = random.Random(0xB2B)
        n = 60
        accepted0, responded0 = sb.accepted, sb.responded
        for _ in range(n):
            we = 1 if rng.random() < 0.5 else 0
            await master_txn(dut, adr=rng.randrange(DEPTH), we=we,
                             data=rng.getrandbits(32), sel=0xF)
        assert sb.responded - responded0 == n and sb.accepted - accepted0 == n \
            and not sb.queue, (
            f"accepted={sb.accepted - accepted0} responded={sb.responded - responded0} "
            f"queued={len(sb.queue)}")
    finally:
        task.cancel()


@cocotb.test(skip=READ_ONLY)
async def test_cyc_abort(dut):
    """Dropping CYC before the response must not produce ACK/ERR; a later
    transaction must still complete normally.  A write whose request edge
    was already sampled still lands in the macro (documented behavior)."""
    sb, task = await setup(dut)
    try:
        abandoned0 = sb.abandoned
        await master_txn(dut, adr=32, we=1, data=0x11111111, sel=0xF)
        aborted, err, dat, _ = await master_txn(dut, adr=32, we=1,
                                                 data=0x22222222, sel=0xF, abort=True)
        assert aborted and not err
        aborted, err, dat, _ = await master_txn(dut, adr=32, we=0)
        assert not aborted and not err and dat == f"{0x22222222:032b}"
        # abort a read as well
        aborted, err, dat, _ = await master_txn(dut, adr=32, we=0, abort=True)
        assert aborted
        aborted, err, dat, _ = await master_txn(dut, adr=32, we=0)
        assert dat == f"{0x22222222:032b}"
        for _ in range(4):
            await RisingEdge(dut.sys_clk)
        assert sb.abandoned - abandoned0 == 2 and not sb.queue, (
            f"abandoned={sb.abandoned - abandoned0} queued={len(sb.queue)}")
    finally:
        task.cancel()


@cocotb.test(skip=READ_ONLY)
async def test_stb_dropped_no_response(dut):
    """A master that drops STB while keeping CYC must not receive ACK/ERR:
    the response is gated by CYC *and* STB, so no stale response can leak
    onto a shared (decoder) bus."""
    sb, task = await setup(dut)
    try:
        await master_txn(dut, adr=64, we=1, data=0xA5A50000, sel=0xF)
        abandoned0, responded0 = sb.abandoned, sb.responded
        aborted, err, dat, _ = await master_txn(dut, adr=64, we=0, hold_cyc=True)
        assert aborted and not err, "dropped STB must not complete the transaction"
        assert sb.responded == responded0, "slave answered after STB was dropped"
        for _ in range(4):
            await RisingEdge(dut.sys_clk)
        assert sb.abandoned - abandoned0 == 1
        aborted, err, dat, _ = await master_txn(dut, adr=64, we=0)
        assert not err and dat == f"{0xA5A50000:032b}"
        assert not sb.queue
    finally:
        task.cancel()


@cocotb.test(skip=READ_ONLY)
async def test_address_wrap(dut):
    """Word addresses are truncated to 10 bits: 0..1023 distinct, 1024 wraps to 0."""
    sb, task = await setup(dut)
    try:
        def pattern(a):
            return (a * 2654435761 + 0x5BD1E995) & MASK32

        for adr in range(DEPTH):
            await master_txn(dut, adr=adr, we=1, data=pattern(adr), sel=0xF)
        for adr in range(DEPTH):
            aborted, err, dat, _ = await master_txn(dut, adr=adr, we=0)
            assert not err and dat == f"{pattern(adr):032b}", (
                f"alias inside 0..1023 at {adr:#x}")
        # adr[29:10] is dropped by the adapter: word address 1024 aliases to 0
        await master_txn(dut, adr=DEPTH, we=1, data=0x600DFEED, sel=0xF)
        _, _, dat, _ = await master_txn(dut, adr=0, we=0)
        assert dat == f"{0x600DFEED:032b}"
        _, _, dat, _ = await master_txn(dut, adr=DEPTH, we=0)
        assert dat == f"{0x600DFEED:032b}"
        _, _, dat, _ = await master_txn(dut, adr=DEPTH + 7, we=0)
        assert dat == f"{pattern(7):032b}"
        assert not sb.queue
    finally:
        task.cancel()


@cocotb.test()
async def test_reset(dut):
    """Reset clears the bridge: no ACK/ERR and no macro access during reset.
    A transaction in flight across reset is re-accepted afterwards and
    completes; nothing spurious is returned."""
    sb, task = await setup(dut)
    try:
        if not READ_ONLY:
            await master_txn(dut, adr=48, we=1, data=0x33333333, sel=0xF)
            # Reset during an in-flight write: the master fixture lives in the
            # same reset domain, so reset clears it (as a SoC master would be)
            # and no response is returned for the abandoned transaction.
            await master_start(dut, adr=48, we=1, data=0x44444444, sel=0xF)
            await RisingEdge(dut.sys_clk)  # request edge of the in-flight write
            await pulse_reset(dut, hold=2)
            for _ in range(3):
                await RisingEdge(dut.sys_clk)
                await ReadOnly()
                assert not int(dut.done.value), "master completed during reset"
            assert int(dut.cmd_ready.value) == 1, "master not idle after reset"
            # the write was sampled before reset and landed in the macro
            aborted, err, dat, _ = await master_txn(dut, adr=48, we=0)
            assert not err and dat == f"{0x44444444:032b}"
        for _ in range(3):
            await pulse_reset(dut, hold=1)
        aborted, err, _, _ = await master_txn(dut, adr=0, we=0)
        assert not aborted and not err
        for _ in range(4):
            await RisingEdge(dut.sys_clk)
        assert not sb.queue, f"queued={len(sb.queue)}"
        log.info(f"reset done: accepted={sb.accepted} responded={sb.responded} "
                 f"abandoned={sb.abandoned}")
    finally:
        task.cancel()


@cocotb.test(skip=not READ_ONLY)
async def test_read_only_write_returns_err(dut):
    """read_only: a write is terminated with ERR (not ACK) at the normal
    latency, and the macro content is unchanged."""
    sb, task = await setup(dut)
    try:
        aborted, err, first, _ = await master_txn(dut, adr=7, we=0)
        assert not aborted and not err
        aborted, err, dat, edges = await master_txn(dut, adr=7, we=1,
                                                     data=0xFFFFFFFF, sel=0xF)
        assert not aborted and err and edges == 3, (
            f"read-only write: err={err} edges={edges}, expected ERR after 3 edges")
        aborted, err, second, _ = await master_txn(dut, adr=7, we=0)
        assert not err and first == second, "read-only macro content changed"
        assert not sb.queue
    finally:
        task.cancel()


@cocotb.test()
async def test_random_wishbone(dut):
    """Random reads/writes (random SEL) with CYC aborts and idle reset
    pulses, all checked by the scoreboard (known-bit aware)."""
    sb, task = await setup(dut)
    rng = random.Random(SEED)
    try:
        for _ in range(RANDOM_TXNS):
            adr = rng.randrange(DEPTH) if rng.random() < 0.9 else rng.randrange(4 * DEPTH)
            we = 1 if rng.random() < (0.3 if READ_ONLY else 0.5) else 0
            data = rng.getrandbits(32)
            sel = rng.randrange(16)
            r = rng.random()
            if r < 0.04:
                await master_txn(dut, adr=adr, we=we, data=data, sel=sel, abort=True)
            elif r < 0.06:
                await pulse_reset(dut, hold=rng.choice([1, 2]))
            else:
                await master_txn(dut, adr=adr, we=we, data=data, sel=sel)
        for _ in range(5):
            await RisingEdge(dut.sys_clk)
        assert not sb.queue, f"{len(sb.queue)} transactions without response"
        log.info(f"random done: accepted={sb.accepted} responded={sb.responded} "
                 f"abandoned={sb.abandoned} "
                 f"(reads={sb.abandoned_reads}, writes={sb.abandoned_writes})")
    finally:
        task.cancel()
