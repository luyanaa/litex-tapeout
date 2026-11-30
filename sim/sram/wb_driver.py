"""cocotb-side driver helpers for the RTL Wishbone master fixture.

The master fixture (harness.WishboneMasterFixture) is real RTL: it drives
CYC/STB and samples ACK/ERR at the rising edge, exactly like a synchronous
Wishbone master in a SoC.  These helpers only feed its command interface.
"""

from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge


def binstr(sig):
    return str(sig.value)


async def master_start(dut, adr, we, data=0, sel=0xF, abort=False, hold_cyc=False):
    """Feed one command to the master fixture (sampled at the next rising edge)."""
    await FallingEdge(dut.sys_clk)
    assert int(dut.cmd_ready.value) == 1, "master fixture busy"
    dut.cmd_adr.value = adr
    dut.cmd_we.value = we
    dut.cmd_dat.value = data
    dut.cmd_sel.value = sel
    dut.cmd_abort.value = int(abort)
    dut.cmd_hold_cyc.value = int(hold_cyc)
    dut.cmd_valid.value = 1
    await RisingEdge(dut.sys_clk)
    await FallingEdge(dut.sys_clk)
    dut.cmd_valid.value = 0


async def master_wait(dut, timeout_edges=40):
    """Wait for the fixture's done pulse. Returns (aborted, err, dat, edges)."""
    for edges in range(1, timeout_edges + 1):
        await RisingEdge(dut.sys_clk)
        await ReadOnly()
        if int(dut.done.value):
            result = (int(dut.aborted.value), int(dut.resp_err.value),
                      binstr(dut.resp_dat), edges)
            # Let the bus monitor finish processing the response edge before
            # the caller inspects the scoreboard (same-timestep coroutine
            # ordering is not deterministic).  cocotb runs every callback of
            # the current timestep before advancing to the next edge.
            await RisingEdge(dut.sys_clk)
            await ReadOnly()
            return result
    raise TimeoutError("wishbone master fixture did not complete the transaction")


async def master_txn(dut, adr, we, data=0, sel=0xF, abort=False, hold_cyc=False):
    """One full transaction. Returns (aborted, err, dat_r_binstr, edges)."""
    await master_start(dut, adr, we, data=data, sel=sel, abort=abort,
                       hold_cyc=hold_cyc)
    return await master_wait(dut)


async def pulse_reset(dut, hold=1):
    """Pulse sys_rst for `hold` cycles while the fixture is idle."""
    await FallingEdge(dut.sys_clk)
    dut.sys_rst.value = 1
    for _ in range(hold):
        await RisingEdge(dut.sys_clk)
        await ReadOnly()
        assert not int(dut.done.value), "master completed during reset"
    await FallingEdge(dut.sys_clk)
    dut.sys_rst.value = 0
