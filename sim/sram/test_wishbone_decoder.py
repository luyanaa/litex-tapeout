"""Directed tests for the LiteX wishbone.Decoder integration (soc_harness).

soc_harness wires the RTL Wishbone master fixture through a real LiteX
``wishbone.Decoder`` to: a read-only ROM SRAM at 0x00000000, a read-write
RAM SRAM at 0x10000000, a CSR-like register slave at 0x20000000, and an
error slave for every other address.  The Decoder ORs the ACK/ERR of all
slaves (``master.ack = OR(slave.ack)``) and gates each slave's CYC with its
select — so these tests check that the adapter never drives a stale
response that could terminate another slave's transaction early.

Byte-address table under test (word address = byte >> 2):
    ROM_BASE+0/4/4092  -> ROM words 0/1/1023 (read ACK, write ERR)
    RAM_BASE+0/4/4092  -> RAM words 0/1/1023
    RAM_BASE+4096      -> outside the region -> ERR from the default slave
    CSR_BASE+...       -> magic read from the register slave
"""

import logging
import os

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge

from wb_driver import master_txn

log = logging.getLogger("cocotb.test")

ROM_BASE = 0x00000000
RAM_BASE = 0x10000000
CSR_BASE = 0x20000000
CSR_MAGIC = 0xC5A50000


def w(byte_addr):
    """Byte address -> 30-bit word address on the bus."""
    return byte_addr >> 2


async def setup(dut):
    cocotb.start_soon(Clock(dut.sys_clk, 10, unit="ns").start())
    dut.sys_rst.value = 1
    dut.cmd_valid.value = 0
    dut.cmd_abort.value = 0
    for _ in range(3):
        await RisingEdge(dut.sys_clk)
    await FallingEdge(dut.sys_clk)
    dut.sys_rst.value = 0


@cocotb.test()
async def test_decoder_map(dut):
    """Byte-address to slave/word mapping, including the region edge."""
    await setup(dut)
    # RAM: byte addresses map to words 0/1/1023
    for byte, word in [(RAM_BASE, 0), (RAM_BASE + 4, 1), (RAM_BASE + 4092, 1023)]:
        data = (0xA5000000 | word) & 0xFFFFFFFF
        aborted, err, dat, _ = await master_txn(dut, w(byte), we=1, data=data, sel=0xF)
        assert not aborted and not err, hex(byte)
    for byte, word in [(RAM_BASE, 0), (RAM_BASE + 4, 1), (RAM_BASE + 4092, 1023)]:
        aborted, err, dat, _ = await master_txn(dut, w(byte), we=0)
        assert not err and dat == f"{(0xA5000000 | word) & 0xFFFFFFFF:032b}", hex(byte)
    # RAM_BASE + 4096 is outside the 4 KiB region -> default slave ERRs
    aborted, err, dat, _ = await master_txn(dut, w(RAM_BASE + 4096), we=0)
    assert err and not aborted
    # ... and the RAM was not accessed: word 0 still holds its old value
    aborted, err, dat, _ = await master_txn(dut, w(RAM_BASE), we=0)
    assert not err and dat == f"{0xA5000000:032b}"
    # ROM: reads ACK (content is X, protocol only), writes terminate with ERR
    aborted, err, dat, _ = await master_txn(dut, w(ROM_BASE), we=0)
    assert not aborted and not err
    aborted, err, dat, _ = await master_txn(dut, w(ROM_BASE + 4), we=1,
                                             data=0xFFFFFFFF, sel=0xF)
    assert err and not aborted, "ROM write must terminate with ERR"
    # CSR-like register slave: magic read
    aborted, err, dat, _ = await master_txn(dut, w(CSR_BASE), we=0)
    assert not err and dat == f"{CSR_MAGIC:032b}"
    aborted, err, dat, _ = await master_txn(dut, w(CSR_BASE + 0x40), we=0)
    assert not err and dat == f"{(CSR_MAGIC | 0x10) & 0xFFFFFFFF:032b}"


@cocotb.test()
async def test_decoder_slave_switch(dut):
    """Back-to-back transactions across ROM/RAM/CSR/err slaves: every
    response must belong to the addressed slave.  A stale ACK from a
    deselected slave would terminate the new transaction early with the
    wrong data or a wrong ERR."""
    await setup(dut)
    await master_txn(dut, w(RAM_BASE), we=1, data=0x11111111, sel=0xF)
    for i in range(40):
        pick = i % 4
        if pick == 0:    # RAM read
            aborted, err, dat, _ = await master_txn(dut, w(RAM_BASE), we=0)
            assert not err and dat == f"{0x11111111:032b}", f"iter {i}"
        elif pick == 1:  # CSR read
            aborted, err, dat, _ = await master_txn(dut, w(CSR_BASE), we=0)
            assert not err and dat == f"{CSR_MAGIC:032b}", f"iter {i}"
        elif pick == 2:  # ROM read (X data, protocol only)
            aborted, err, dat, _ = await master_txn(dut, w(ROM_BASE + 8), we=0)
            assert not aborted and not err, f"iter {i}"
        else:            # unmapped -> ERR
            aborted, err, dat, _ = await master_txn(dut, w(0x30000000), we=0)
            assert err and not aborted, f"iter {i}"
    # interleave RAM writes with reads of the other slaves
    for i in range(10):
        data = (0xB0000000 | i) & 0xFFFFFFFF
        aborted, err, _, _ = await master_txn(dut, w(RAM_BASE + 4 * i), we=1,
                                              data=data, sel=0xF)
        assert not err
        aborted, err, dat, _ = await master_txn(dut, w(CSR_BASE), we=0)
        assert not err and dat == f"{CSR_MAGIC:032b}"
        aborted, err, dat, _ = await master_txn(dut, w(RAM_BASE + 4 * i), we=0)
        assert not err and dat == f"{data:032b}", f"iter {i}"
    log.info("decoder slave switching: 70 transactions, all responses correct")


@cocotb.test()
async def test_decoder_abort_then_other_slave(dut):
    """Abort a RAM transaction, then immediately transact with another
    slave: the aborted slave must not return a stale ACK/ERR that ends the
    new transaction early."""
    await setup(dut)
    aborted, err, _, _ = await master_txn(dut, w(RAM_BASE), we=1, data=0x22222222,
                                          sel=0xF, abort=True)
    assert aborted, "expected an aborted transaction"
    aborted, err, dat, _ = await master_txn(dut, w(CSR_BASE), we=0)
    assert not aborted and not err and dat == f"{CSR_MAGIC:032b}"
    aborted, err, dat, _ = await master_txn(dut, w(RAM_BASE), we=0)
    assert not err and dat == f"{0x22222222:032b}", (
        "aborted write was sampled at its request edge and landed (documented)")
