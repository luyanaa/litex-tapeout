"""cocotb MBIST tests for the IHP SRAM BIST port.

DUT: ``bist_harness`` (harness.py) = the WishboneSRAM adapter with a *live*
``BistPorts`` record plus the RTL Wishbone master fixture, wired to the
official IHP behavioral model ``RM_IHPSG13_1P_1024x32_c2_bm_bist``.

Why this exists: the macro has an independent test access port, but until now
all ``A_BIST_*`` inputs were elaboration-time zeros, so the BIST capability of
the macro was unreachable and untested.  These tests drive that port from the
March sequence in ``march.py`` and check the array through ``A_DOUT``.

Macro semantics being relied on (official ``_core_behavioral_bm_bist`` model):
when ``A_BIST_EN`` is high the *entire* interface -- address, data, bit mask,
MEN/WEN/REN and the clock -- is muxed onto ``A_BIST_*``; a write happens on
``MEN & WEN`` with per-bit masking, and a read (``MEN & REN``) loads ``dr_r`` at
the clock edge, which is what ``A_DOUT`` returns.
"""

import logging

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from march import PHASE_WEIGHT, march_c_minus
from wb_driver import master_txn, pulse_reset

log = logging.getLogger("cocotb.test")

DEPTH = 1024
ONES = 0xFFFFFFFF
CLK_NS = 10


class BistDriver:
    """Drive the macro's BIST access port one operation at a time.

    Values are applied on the falling edge and captured at the following
    rising edge, so ``read`` returns the ``dr_r`` value the macro loaded at
    that edge -- the same one-cycle read behaviour the Wishbone path sees.
    """

    def __init__(self, dut):
        self.dut = dut
        dut.bist_en.value = 0
        dut.bist_men.value = 0
        dut.bist_wen.value = 0
        dut.bist_ren.value = 0
        dut.bist_adr.value = 0
        dut.bist_din.value = 0
        dut.bist_bm.value = 0

    async def cycle(self, *, en=1, men=0, wen=0, ren=0, adr=0, din=0, bm=0):
        d = self.dut
        await FallingEdge(d.bist_clk)
        d.bist_adr.value = adr
        d.bist_din.value = din
        d.bist_bm.value = bm
        d.bist_men.value = men
        d.bist_wen.value = wen
        d.bist_ren.value = ren
        d.bist_en.value = en
        await RisingEdge(d.bist_clk)
        await ReadOnly()
        # raw value: A_DOUT is X before the first write touches that word, and
        # only the read path converts
        return d.obs_dout.value

    async def write(self, adr, data, bm=ONES):
        return await self.cycle(men=1, wen=1, adr=adr, din=data, bm=bm)

    async def read(self, adr):
        return int(await self.cycle(men=1, ren=1, adr=adr))

    async def idle(self):
        await self.cycle(en=0)


async def _start(dut):
    cocotb.start_soon(Clock(dut.sys_clk, CLK_NS, "ns").start())
    cocotb.start_soon(Clock(dut.bist_clk, CLK_NS, "ns").start())
    await pulse_reset(dut)


@cocotb.test()
async def march_c_minus_through_bist_port(dut):
    """Full March C- over all 1024 words through the BIST access port."""

    await _start(dut)
    drv = BistDriver(dut)

    ops = march_c_minus(DEPTH)
    assert len(ops) == 6 * DEPTH
    assert sum(PHASE_WEIGHT[op.phase] for op in ops) == 10 * DEPTH  # 10,240

    failures = []
    for op in ops:
        if op.read is not None:
            got = await drv.read(op.addr)
            if got != op.read:
                failures.append(f"{op.phase} word {op.addr}: "
                                f"expected 0x{op.read:08x}, read 0x{got:08x}")
                if len(failures) >= 8:
                    break
        if op.write is not None:
            await drv.write(op.addr, op.write)
    await drv.idle()
    assert not failures, "March C- mismatches: " + "; ".join(failures)


@cocotb.test()
async def bit_mask_through_bist_port(dut):
    """The BIST data path really honours A_BIST_BM and really reads back."""

    await _start(dut)
    drv = BistDriver(dut)

    await drv.write(16, 0x12345678)
    assert await drv.read(16) == 0x12345678

    # byte 1 only: 0x12345678 -> 0x1234A578
    await drv.write(16, 0xA5A5A5A5, bm=0x0000FF00)
    assert await drv.read(16) == 0x1234A578

    # no byte selected: the write must be a no-op, not a partial update
    await drv.write(16, 0xFFFFFFFF, bm=0x00000000)
    assert await drv.read(16) == 0x1234A578

    # a mask that is live on one byte must change exactly that byte
    await drv.write(16, 0x5A000000, bm=0xFF000000)
    assert await drv.read(16) == 0x5A34A578
    await drv.idle()


@cocotb.test()
async def bist_excludes_functional_access(dut):
    """DFT-008: while BIST owns the array a Wishbone write must not land."""

    await _start(dut)
    drv = BistDriver(dut)

    await drv.write(5, 0x0BADF00D)
    assert await drv.read(5) == 0x0BADF00D

    # BIST_EN stays high: the macro interface is muxed away from the adapter.
    # The master drops STB after the request cycle while CYC stays high; a
    # functional ACK here would complete the transaction, so `aborted` is the
    # proof that the adapter stayed silent instead of acknowledging a write the
    # macro never saw.
    aborted, err, dat, _ = await master_txn(
        dut, adr=5, we=1, data=0xDEADBEEF, hold_cyc=True)
    assert aborted and not err
    assert await drv.read(5) == 0x0BADF00D, "functional write reached the array during BIST"

    # Handing the array back lets the functional path see the same contents.
    await drv.idle()
    aborted, err, dat, _ = await master_txn(dut, adr=5, we=0)
    assert not aborted and not err
    assert dat == f"{0x0BADF00D:032b}"
