"""cocotb tests for the RTL March C- controller against the IHP SRAM model.

DUT: ``mbist_harness`` = ``litex_tapeout.ip.mbist.MarchCController`` driving the
macro's ``A_BIST_*`` port through ``WishboneSRAM``, with the Wishbone master
still attached.  The official behavioral model ``RM_IHPSG13_1P_1024x32_c2_bm_bist``
is compiled in, so what is being tested is the controller against the real
macro semantics -- the sequence, the one-cycle read latency, the error counters
and the hand-back of the array to functional access.

The model cannot be made to fail, which is why the controller has a documented
test hook: ``mbist_fault_enable``/``mbist_fault_addr`` invert the expected data
for one address.  A run with it enabled proves that the comparator, the error
counter and the first-failure record actually fire instead of the controller
passing everything by construction.
"""

import logging

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from litex_tapeout.ip.mbist import PHASE_READ, run_cycles
from wb_driver import master_txn, pulse_reset

log = logging.getLogger("cocotb.test")

WORDS = 1024
CLK_NS = 10


async def _start(dut):
    cocotb.start_soon(Clock(dut.sys_clk, CLK_NS, "ns").start())
    dut.mbist_start.value = 0
    dut.mbist_fault_enable.value = 0
    dut.mbist_fault_addr.value = 0
    await pulse_reset(dut)


async def _run(dut, fault_addr=None):
    """Start one March C- run and return (cycles, result dict)."""

    await FallingEdge(dut.sys_clk)
    if fault_addr is None:
        dut.mbist_fault_enable.value = 0
    else:
        dut.mbist_fault_enable.value = 1
        dut.mbist_fault_addr.value = fault_addr
    dut.mbist_start.value = 1

    budget = run_cycles(WORDS) + 32
    cycles = 0
    while True:
        await RisingEdge(dut.sys_clk)
        await ReadOnly()
        cycles += 1
        if int(dut.mbist_done.value):
            break
        assert cycles < budget, f"March C- did not finish in {budget} cycles"

    result = {
        "done": int(dut.mbist_done.value),
        "failed": int(dut.mbist_failed.value),
        "errors": int(dut.mbist_errors.value),
        "fail_addr": int(dut.mbist_fail_addr.value),
        "fail_phase": int(dut.mbist_fail_phase.value),
        "busy": int(dut.mbist_busy.value),
    }
    log.info("March C- result after %d cycles: %s", cycles, result)
    await FallingEdge(dut.sys_clk)
    dut.mbist_start.value = 0
    dut.mbist_fault_enable.value = 0
    return cycles, result


@cocotb.test()
async def march_c_minus_cleans_the_array(dut):
    """A full run finishes in the documented cycle budget with no errors."""

    await _start(dut)
    cycles, result = await _run(dut)
    log.info("March C- finished in %d cycles", cycles)
    assert result["done"] and not result["busy"]
    assert result["failed"] == 0
    assert result["errors"] == 0
    # 11 cycles per word for the 6-phase sequence: one write-only walk (1), four
    # read/write walks (2 each) and one read-only walk (1), plus the dispatch.
    assert abs(cycles - run_cycles(WORDS)) <= 2, (
        f"{cycles} cycles, expected about {run_cycles(WORDS)}")


@cocotb.test()
async def the_comparator_and_counters_actually_fire(dut):
    """An inverted expectation at one address must be reported exactly once."""

    await _start(dut)
    fault = 777
    cycles, result = await _run(dut, fault_addr=fault)
    assert result["done"]
    assert result["failed"] == 1
    # phase 1 is the first phase that reads (r0, after the w0 walk), so the
    # inverted expectation shows up there and nowhere else
    assert result["fail_phase"] == 1
    assert result["fail_addr"] == fault
    # every phase that reads the inverted address reports it: the five read
    # phases of March C-, and nothing else
    read_phases = sum(1 for read in PHASE_READ if read is not None)
    assert result["errors"] == read_phases, (
        f"{result['errors']} errors, expected {read_phases}")


@cocotb.test()
async def the_array_is_handed_back_to_functional_access(dut):
    """While idle the BIST port is off, and after a run the data is readable."""

    await _start(dut)
    # before any run the functional port owns the array
    aborted, err, dat, _ = await master_txn(dut, adr=3, we=1, data=0xCAFEBABE)
    assert not aborted and not err
    aborted, err, dat, _ = await master_txn(dut, adr=3, we=0)
    assert dat == f"{0xCAFEBABE:032b}"

    cycles, result = await _run(dut)
    assert result["done"] and result["errors"] == 0

    # March C- ends on the r0 walk, so every word must read back as zero
    for address in (0, 3, WORDS - 1):
        aborted, err, dat, _ = await master_txn(dut, adr=address, we=0)
        assert not aborted and not err
        assert dat == f"{0:032b}", f"word {address} is {dat} after March C-"
