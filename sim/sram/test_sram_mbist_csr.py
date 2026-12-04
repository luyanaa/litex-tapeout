"""cocotb: the CSR bank starts March C- on the IHP macro, across two clocks.

DUT: ``mbist_csr_harness`` = ``litex_tapeout.ip.mbist.MbistCSR`` in front of the
official ``RM_IHPSG13_1P_1024x32_c2_bm_bist`` model, with the March engine on
``bist_clk`` (37 ns) and the CSR bank, the Wishbone master and the macro's
functional port on ``sys_clk`` (10 ns).

What this adds over ``test_sram_mbist.py``, which drives the controller directly:

* the run is started through the CSR *write path* (``wr_stb``/``wr_data``, the
  pair the CSR bank drives after address decode), so "software can start MBIST"
  is exercised rather than assumed;
* the result is read back through the status registers, which means the aggregate
  has crossed from the BIST domain into ``sys`` -- the part a checker running on
  the CPU actually sees;
* the two clocks are not related by an integer ratio, which is the case a
  handshake that relies on one period lining up would fail;
* ``cpu_hold`` is asserted for the run, ``A_BIST_EN`` is released afterwards, and
  the pattern's residue is what a functional read then sees.

The model still cannot be made to fail, so the controller's documented fault hook
is used for the failing case: it inverts bit 0 of the expectation for one address,
which is what makes the per-bit mask meaningful (a full-word inversion would make
the mask all ones, indistinguishable from a stuck mask).
"""

import logging

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from litex_tapeout.ip.mbist import run_cycles
from wb_driver import master_txn, pulse_reset

log = logging.getLogger("cocotb.test")

WORDS = 1024
SYS_NS = 10
BIST_NS = 37  # deliberately not a multiple of the system period


async def _start_clocks(dut):
    cocotb.start_soon(Clock(dut.sys_clk, SYS_NS, "ns").start())
    cocotb.start_soon(Clock(dut.bist_clk, BIST_NS, "ns").start())
    dut.csr_start_wr.value = 0
    dut.csr_start_data.value = 0
    dut.mbist_fault_enable.value = 0
    dut.mbist_fault_addr.value = 0
    # the reset has to outlast a whole BIST period, or the flops of that domain
    # would come out of simulation-X instead of out of reset
    await pulse_reset(dut, hold=(2 * BIST_NS // SYS_NS) + 1)


async def _csr_write(dut, value):
    """Write the start register the way the CSR bank does after address decode."""

    await FallingEdge(dut.sys_clk)
    dut.csr_start_data.value = value
    dut.csr_start_wr.value = 1
    await RisingEdge(dut.sys_clk)
    await FallingEdge(dut.sys_clk)
    dut.csr_start_wr.value = 0
    dut.csr_start_data.value = 0


async def _csr_start(dut):
    # a run needs a fresh 0->1 on the start bit, so software clears it first --
    # which is also how a second run of a diagnostic loop has to be written
    await _csr_write(dut, 0)
    await _csr_write(dut, 1)


async def _run(dut):
    """Start one run from the CSR side and poll the status register."""

    await _csr_start(dut)
    budget = run_cycles(WORDS) * (BIST_NS // SYS_NS + 2) + 64
    held = bist = cycles = 0
    for _ in range(budget):
        await RisingEdge(dut.sys_clk)
        await ReadOnly()
        cycles += 1
        held += int(dut.obs_cpu_hold.value)
        bist += int(dut.obs_bist_en.value)
        if int(dut.obs_status.value) & 1:
            break
    else:
        raise AssertionError(
            f"the CSR never reported completion within {budget} system cycles")

    # one more edge: the aggregate snapshot is registered in the same cycle as the
    # completion flag, so reading it here is the steady state, not a race
    await RisingEdge(dut.sys_clk)
    await ReadOnly()
    status = int(dut.obs_status.value)
    result = {
        "done": status & 1,
        "failed": (status >> 1) & 1,
        "busy": (status >> 2) & 1,
        "errors": int(dut.obs_errors.value),
        "fail": int(dut.obs_fail.value),
        "fail_bits": int(dut.obs_fail_bits.value),
        "cycles": cycles,
        "held_cycles": held,
        "bist_en_cycles": bist,
    }
    log.info("March C- through the CSR: %s", result)
    return result


@cocotb.test()
async def a_csr_write_runs_march_c_on_the_test_clock(dut):
    """Software starts a run, the CSR reports it, then the array comes back."""

    await _start_clocks(dut)
    assert int(dut.obs_bist_en.value) == 0, "BIST owns the array before it is asked to"
    assert int(dut.obs_cpu_hold.value) == 0, "the core is held before any run"

    # the array is functional before the run: put a pattern in one word
    _aborted, err, dat, _edges = await master_txn(
        dut, adr=0x10, we=1, data=0xDEADBEEF)
    assert not err, "the write did not complete"
    _aborted, err, dat, _edges = await master_txn(dut, adr=0x10, we=0)
    assert int(dat, 2) == 0xDEADBEEF, hex(int(dat, 2))

    result = await _run(dut)

    assert result["done"] == 1, "the run did not report completion"
    assert result["failed"] == 0
    assert result["errors"] == 0
    assert result["fail"] == 0
    assert result["fail_bits"] == 0
    assert result["busy"] == 0, "a finished run is not busy"
    # 11N+2 engine cycles at 37 ns cannot fit in fewer system cycles than this
    assert result["cycles"] >= run_cycles(WORDS) * BIST_NS / SYS_NS, (
        f"{result['cycles']} system cycles: the run was not paced by the test clock")
    assert result["bist_en_cycles"] > 0, "A_BIST_EN was never asserted"
    assert result["held_cycles"] >= result["bist_en_cycles"], (
        "the core must stay held at least as long as BIST owns the array")

    # hand-back: BIST is off the port as soon as the run ends, and the core is
    # released even though the start bit is still set -- the register is a
    # command, not a hold.  Clearing it is only what arms the next 0->1 edge.
    assert int(dut.obs_bist_en.value) == 0, "the array was not handed back"
    await RisingEdge(dut.sys_clk)
    await ReadOnly()
    assert int(dut.obs_cpu_hold.value) == 0, (
        "the core is still held by a start bit that is only a command")
    await _csr_write(dut, 0)

    # and a functional read now sees what the last write phase of March C- left
    # behind, which is zeros
    _aborted, err, dat, _edges = await master_txn(dut, adr=0x10, we=0)
    assert not err
    assert int(dat, 2) == 0, (
        f"after March C- the word should be zero, read {int(dat, 2):#x}")


@cocotb.test()
async def a_second_run_rearms_the_handshake(dut):
    """Two runs in a row: the toggle scheme has to work more than once."""

    await _start_clocks(dut)
    first = await _run(dut)
    second = await _run(dut)

    assert first["done"] == 1 and first["errors"] == 0
    assert second["done"] == 1, "the second start never reached the engine"
    assert second["errors"] == 0
    assert second["fail_bits"] == 0


@cocotb.test()
async def the_functional_port_is_locked_out_during_a_run(dut):
    """While the BIST side owns the macro, a Wishbone master gets no ACK.

    This is the end-to-end version of the ownership test: the run was started
    through the CSR path, so the request comes from ``run_active`` and the grant
    from the SRAM wrapper -- not from a testbench tying ``bist_en`` high.
    """

    await _start_clocks(dut)
    await _csr_start(dut)
    for _ in range(200):
        await RisingEdge(dut.sys_clk)
        await ReadOnly()
        if int(dut.obs_bist_en.value):
            break
    else:
        raise AssertionError("the run never asserted A_BIST_EN")

    aborted, err, dat, _ = await master_txn(
        dut, adr=0, we=1, data=0xDEADBEEF, hold_cyc=True)
    assert aborted and not err, (
        "the functional bridge acknowledged a transaction while BIST owned the array")

    for _ in range(run_cycles(WORDS) * 4 + 128):
        await RisingEdge(dut.sys_clk)
        await ReadOnly()
        if int(dut.obs_status.value) & 1:
            break
    else:
        raise AssertionError("the run did not finish after the functional attempt")
    assert int(dut.obs_status.value) & 1
    assert int(dut.obs_bist_en.value) == 0


@cocotb.test()
async def the_fault_hook_crosses_the_domain_as_a_bit_mask(dut):
    """The failing comparison is reported per bit, from the BIST domain."""

    await _start_clocks(dut)
    await FallingEdge(dut.sys_clk)
    dut.mbist_fault_enable.value = 1
    dut.mbist_fault_addr.value = 2

    result = await _run(dut)

    assert result["done"] == 1
    assert result["failed"] == 1, "the comparator did not fire"
    assert result["errors"] == 5, "one per phase that reads the address"
    assert result["fail"] == (1 << 10) | 2, (
        f"first failure should be address 2 in phase 1, got {result['fail']:#x}")
    assert result["fail_bits"] == 1, (
        "only bit 0 of the expectation was inverted, so only bit 0 may be reported")
