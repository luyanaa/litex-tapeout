"""Cocotb tests for the hardware SRAM loader.

Mode is selected with ``LOADER_TB_MODE`` (``stream`` or ``spi``); the runner
``run_loader_tb.py`` builds and runs both.

The scoreboard is byte-exact against a dict of written words, and every check
goes through the loader (frame in, reply out) rather than poking the bus, so a
passing test means the whole path works: byte framing -> Wishbone master ->
IHP SRAM adapter -> macro -> read back.
"""

import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import NextTimeStep, ReadOnly, RisingEdge, Timer, with_timeout

from litex_tapeout.ip.loader import (
    CMD_READ, CMD_WRITE, FRAME_SYNC, STATUS_ACK, STATUS_ERR, STATUS_SYNC)

MODE = os.environ.get("LOADER_TB_MODE", "stream")
SEED = int(os.environ.get("LOADER_TB_SEED", "1"))
DEADLINE_US = int(os.environ.get("LOADER_TB_DEADLINE_US", "200"))


# Helpers ---------------------------------------------------------------------

def frame(cmd, adr, data=0):
    return bytes([FRAME_SYNC, cmd]) + adr.to_bytes(4, "little") + data.to_bytes(4, "little")


async def reset_dut(dut, cycles=6):
    """Start the 100 MHz sys clock (10 ns) and pulse the synchronous reset.

    The clock is started per test: cocotb kills tasks started inside a test when
    that test ends, so a clock shared across tests would stop after the first.
    """
    cocotb.start_soon(Clock(dut.sys_clk, 10, unit="ns").start())
    await Timer(1, "ns")
    dut.sys_rst.value = 1
    for _ in range(cycles):
        await RisingEdge(dut.sys_clk)
    dut.sys_rst.value = 0
    await RisingEdge(dut.sys_clk)


async def deadline(coro):
    """Bound every loader transaction so a stall fails instead of hanging."""
    return await with_timeout(coro, DEADLINE_US, "us")


async def send_bytes(dut, data, max_cycles=None):
    """Push bytes into the loader's byte stream, honouring ``in_ready``.

    Returns the number of bytes accepted.  With ``max_cycles`` the driver gives
    up on a byte after that many cycles instead of waiting forever, which is how
    the backpressure test proves the loader stops accepting input when its reply
    FIFO is full.
    """
    sent = 0
    for byte in data:
        dut.in_valid.value = 1
        dut.in_data.value = byte
        cycles = 0
        accepted = False
        while True:
            await ReadOnly()
            ready = int(dut.in_ready.value)
            await NextTimeStep()
            await RisingEdge(dut.sys_clk)
            cycles += 1
            if ready:
                accepted = True
                break
            if max_cycles is not None and cycles >= max_cycles:
                break
        if not accepted:
            break
        sent += 1
    await ReadOnly()
    await NextTimeStep()
    dut.in_valid.value = 0
    await RisingEdge(dut.sys_clk)
    return sent


async def recv_bytes(dut, count):
    """Collect ``count`` reply bytes (``out_ready`` must already be high)."""
    out = []
    for _ in range(count):
        while True:
            await ReadOnly()
            valid = int(dut.out_valid.value)
            data = int(dut.out_data.value) if valid else 0
            await NextTimeStep()
            await RisingEdge(dut.sys_clk)
            if valid:
                out.append(data)
                break
    return out


async def wb_write(dut, adr, data):
    """Write one word through the loader; returns the status byte."""
    await send_bytes(dut, frame(CMD_WRITE, adr, data))
    reply = await recv_bytes(dut, 2)
    assert reply[0] == STATUS_SYNC, f"bad reply sync: {reply[0]:#04x}"
    return reply[1]


async def wb_read(dut, adr):
    """Read one word through the loader; returns (status, value)."""
    await send_bytes(dut, frame(CMD_READ, adr))
    reply = await recv_bytes(dut, 6)
    assert reply[0] == STATUS_SYNC, f"bad reply sync: {reply[0]:#04x}"
    value = int.from_bytes(bytes(reply[2:6]), "little")
    return reply[1], value


async def no_reply(dut, cycles=40):
    """Assert that the loader produces no reply byte for ``cycles`` cycles."""
    for _ in range(cycles):
        await ReadOnly()
        valid = int(dut.out_valid.value)
        await NextTimeStep()
        await RisingEdge(dut.sys_clk)
        assert not valid, "unexpected reply byte"


# SPI master (bit level) ------------------------------------------------------

SPI_HALF_NS = 120      # SCLK half period, ~12 sys clocks at 100 MHz
SPI_CDC_NS = 60        # >= 3 sys clocks for the SCLK/CS synchronisers


async def spi_cs(dut, low):
    dut.cs_n.value = 0 if low else 1
    await Timer(2 * SPI_CDC_NS, "ns")


async def spi_xfer(dut, data, nread):
    """Full-duplex SPI mode-0 transfer: send ``data``, capture ``nread`` bytes."""
    out = []
    for i in range(max(len(data), nread)):
        tx = data[i] if i < len(data) else 0xFF
        rx = 0
        for bit in range(8):
            dut.mosi.value = (tx >> (7 - bit)) & 1
            await Timer(SPI_HALF_NS, "ns")
            dut.sck.value = 1
            await Timer(2 * SPI_CDC_NS, "ns")
            rx = (rx << 1) | int(dut.miso.value)
            dut.sck.value = 0
            await Timer(SPI_HALF_NS, "ns")
        out.append(rx)
    return out[:nread]


async def spi_write(dut, adr, data):
    await spi_cs(dut, True)
    await spi_xfer(dut, frame(CMD_WRITE, adr, data), 0)
    await spi_cs(dut, False)
    # The reply is read by clocking another chip-select window: the loader holds
    # the pending reply bytes until a master shifts them out.
    await spi_cs(dut, True)
    reply = await spi_xfer(dut, bytes(2), 2)
    await spi_cs(dut, False)
    assert reply[0] == STATUS_SYNC, f"bad reply sync: {reply[0]:#04x}"
    return reply[1]


async def spi_read(dut, adr):
    await spi_cs(dut, True)
    await spi_xfer(dut, frame(CMD_READ, adr), 0)
    await spi_cs(dut, False)
    await spi_cs(dut, True)
    reply = await spi_xfer(dut, bytes(6), 6)
    await spi_cs(dut, False)
    assert reply[0] == STATUS_SYNC, f"bad reply sync: {reply[0]:#04x}"
    return reply[1], int.from_bytes(bytes(reply[2:6]), "little")


# Stream tests ----------------------------------------------------------------

@cocotb.test(skip=(MODE != "stream"))
async def stream_write_readback(dut):
    """Write words 1..8 and read them back through the loader."""
    await reset_dut(dut)
    dut.out_ready.value = 1
    pattern = [0x12345678, 0xDEADBEEF, 0x00000000, 0xFFFFFFFF,
               0xA5A5A5A5, 0x0F0F0F0F, 0x80000001, 0x7FFFFF7F]
    for i, value in enumerate(pattern):
        status = await deadline(wb_write(dut, 1 + i, value))
        assert status == STATUS_ACK, f"word {1 + i}: status {status:#04x}"
    for i, value in enumerate(pattern):
        status, readback = await deadline(wb_read(dut, 1 + i))
        assert status == STATUS_ACK, f"word {1 + i}: status {status:#04x}"
        assert readback == value, f"word {1 + i}: {readback:#010x} != {value:#010x}"


@cocotb.test(skip=(MODE != "stream"))
async def stream_random(dut):
    """Random writes/reads through the loader against a dict scoreboard."""
    await reset_dut(dut)
    dut.out_ready.value = 1
    rng = random.Random(SEED)
    scoreboard = {}
    for _ in range(30):
        if rng.random() < 0.5:
            adr = rng.randrange(0, 1024)
            value = rng.getrandbits(32)
            status = await deadline(wb_write(dut, adr, value))
            assert status == STATUS_ACK
            scoreboard[adr] = value
        else:
            if not scoreboard:
                continue
            adr = rng.choice(sorted(scoreboard))
            status, value = await deadline(wb_read(dut, adr))
            assert status == STATUS_ACK
            assert value == scoreboard[adr], f"adr {adr}: {value:#010x} != {scoreboard[adr]:#010x}"


@cocotb.test(skip=(MODE != "stream"))
async def stream_resync_after_noise(dut):
    """Bytes that are not a frame sync are dropped and do not touch the bus."""
    await reset_dut(dut)
    dut.out_ready.value = 1
    assert await wb_write(dut, 4, 0xC0FFEE00) == STATUS_ACK
    # Line noise, then a valid frame: exactly one reply, write applied.
    await send_bytes(dut, bytes([0x00, 0xFF, 0x12, 0x34]))
    await no_reply(dut)
    assert await wb_write(dut, 4, 0x11223344) == STATUS_ACK
    status, value = await wb_read(dut, 4)
    assert status == STATUS_ACK
    assert value == 0x11223344


@cocotb.test(skip=(MODE != "stream"))
async def stream_illegal_command(dut):
    """An unknown command byte aborts the frame without a bus transaction."""
    await reset_dut(dut)
    dut.out_ready.value = 1
    assert await wb_write(dut, 2, 0x00BAD000) == STATUS_ACK
    await send_bytes(dut, bytes([FRAME_SYNC, 0x7F, 0x02, 0, 0, 0, 0, 0, 0, 0]))
    await no_reply(dut)
    status, value = await wb_read(dut, 2)
    assert status == STATUS_ACK
    assert value == 0x00BAD000, "illegal command modified memory"


@cocotb.test(skip=(MODE != "stream"))
async def stream_back_to_back(dut):
    """Pipelined frames (no gap, replies read concurrently) lose nothing."""
    await reset_dut(dut)
    dut.out_ready.value = 1
    stream = b"".join(frame(CMD_WRITE, 16 + i, 0x10000000 + i) for i in range(8))
    drainer = cocotb.start_soon(recv_bytes(dut, 16))
    assert await send_bytes(dut, stream) == len(stream)
    replies = await deadline(drainer)
    for i in range(8):
        assert replies[2 * i] == STATUS_SYNC, f"frame {i}: bad sync"
        assert replies[2 * i + 1] == STATUS_ACK, f"frame {i}: status {replies[2 * i + 1]:#04x}"
    for i in range(8):
        status, value = await wb_read(dut, 16 + i)
        assert status == STATUS_ACK
        assert value == 0x10000000 + i, f"word {16 + i}: {value:#010x}"


@cocotb.test(skip=(MODE != "stream"))
async def stream_reset_midframe(dut):
    """A reset in the middle of a frame must not leave a bus transaction."""
    await reset_dut(dut)
    dut.out_ready.value = 1
    assert await wb_write(dut, 32, 0x600D0000) == STATUS_ACK
    # Frame interrupted after the address phase.
    await send_bytes(dut, frame(CMD_WRITE, 32, 0xDEAD0000)[:7])
    dut.sys_rst.value = 1
    for _ in range(4):
        await RisingEdge(dut.sys_clk)
    dut.sys_rst.value = 0
    await RisingEdge(dut.sys_clk)
    await no_reply(dut)
    status, value = await wb_read(dut, 32)
    assert status == STATUS_ACK
    assert value == 0x600D0000, "interrupted frame wrote memory"


@cocotb.test(skip=(MODE != "stream"))
async def stream_reply_backpressure(dut):
    """A full reply FIFO stalls the input stream instead of dropping an ACK."""
    await reset_dut(dut)
    dut.out_ready.value = 0
    stream = b"".join(frame(CMD_WRITE, 40 + i, 0xA0000000 + i) for i in range(5))
    # The bytes of five frames are consumed: the FSM only stalls once it tries
    # to push the reply of the last frame into the full FIFO.
    assert await deadline(send_bytes(dut, stream)) == len(stream)
    # A sixth frame cannot even start: the loader refuses the sync byte.
    assert await deadline(send_bytes(dut, frame(CMD_WRITE, 46, 0xDEAD0000), max_cycles=40)) == 0
    # Draining the FIFO releases the loader; every buffered reply is an ACK.
    dut.out_ready.value = 1
    replies = await deadline(recv_bytes(dut, 10))
    for i in range(5):
        assert replies[2 * i] == STATUS_SYNC, f"frame {i}: bad sync"
        assert replies[2 * i + 1] == STATUS_ACK, f"frame {i}: status {replies[2 * i + 1]:#04x}"
    assert await deadline(send_bytes(dut, frame(CMD_WRITE, 46, 0xDEAD0000))) == 10
    reply = await deadline(recv_bytes(dut, 2))
    assert reply == [STATUS_SYNC, STATUS_ACK]
    # All six writes reached memory (five pipelined plus the released one).
    for i in range(5):
        status, value = await deadline(wb_read(dut, 40 + i))
        assert status == STATUS_ACK
        assert value == 0xA0000000 + i, f"word {40 + i}: {value:#010x}"
    status, value = await deadline(wb_read(dut, 46))
    assert status == STATUS_ACK
    assert value == 0xDEAD0000


@cocotb.test(skip=(MODE != "stream"))
async def stream_full_address_reaches_the_bus(dut):
    """All four address bytes must reach the bus, not just the low three.

    A LiteX 32-bit byte address space is a 30-bit word address.  Loading only
    24 bits would wrap a real SRAM aperture such as 0x10000000 byte
    (0x04000000 word) back onto address 0 and still answer ACK, which looks like
    a passing loader from the outside.
    """
    await reset_dut(dut)
    adr = 0x04000000
    status = await deadline(wb_write(dut, adr, 0x5EED1234))
    assert status == STATUS_ACK, f"write status {status:#04x}"
    assert int(dut.obs_adr.value) == adr, f"bus adr {int(dut.obs_adr.value):#010x} != {adr:#010x}"


@cocotb.test(skip=(MODE != "stream"))
async def stream_truncated_address_is_refused(dut):
    """An address above the 30-bit word space must be refused, not truncated."""
    await reset_dut(dut)
    adr = 0x40000000  # bit 30 set: not representable in 30-bit word space
    await deadline(send_bytes(dut, frame(CMD_READ, adr)))
    # an error reply is two bytes (sync, status); the data bytes are not sent
    reply = await deadline(recv_bytes(dut, 2))
    assert reply[0] == STATUS_SYNC, f"bad reply sync: {reply[0]:#04x}"
    assert reply[1] == STATUS_ERR, f"expected STATUS_ERR, got {reply[1]:#04x}"
    assert int(dut.obs_cyc.value) == 0, "a refused frame must not reach the bus"


@cocotb.test(skip=(MODE != "window"))
async def window_write_and_read_back(dut):
    await reset_dut(dut)
    dut.out_ready.value = 1
    status = await deadline(wb_write(dut, 0x10, 0xCAFEF00D))
    assert status == STATUS_ACK, f"write status {status:#04x}"
    status, value = await deadline(wb_read(dut, 0x10))
    assert status == STATUS_ACK, f"read status {status:#04x}"
    assert value == 0xCAFEF00D, f"{value:#010x}"


@cocotb.test(skip=(MODE != "window"))
async def window_outside_the_limit_is_refused(dut):
    """adr_limit is the loader's access-control point; outside it, no transaction."""
    await reset_dut(dut)
    dut.out_ready.value = 1
    status = await deadline(wb_write(dut, 0x200, 0xFFFFFFFF))
    assert status == STATUS_ERR, f"expected STATUS_ERR, got {status:#04x}"
    assert int(dut.obs_cyc.value) == 0, "an out-of-window frame must not reach the bus"


@cocotb.test(skip=(MODE != "spi"))
async def spi_write_readback(dut):
    """Write and read back words over real SPI pins, CS framed per frame."""
    dut.sck.value = 0
    dut.cs_n.value = 1
    dut.mosi.value = 0
    await reset_dut(dut)
    pattern = [0x0BADF00D, 0xCAFEBABE, 0x5555AAAA, 0x0000FFFF]
    for i, value in enumerate(pattern):
        status = await deadline(spi_write(dut, 64 + i, value))
        assert status == STATUS_ACK, f"word {64 + i}: status {status:#04x}"
    for i, value in enumerate(pattern):
        status, readback = await deadline(spi_read(dut, 64 + i))
        assert status == STATUS_ACK, f"word {64 + i}: status {status:#04x}"
        assert readback == value, f"word {64 + i}: {readback:#010x} != {value:#010x}"


@cocotb.test(skip=(MODE != "spi"))
async def spi_cs_framing(dut):
    """Chip select ends a partial byte frame; the next frame starts clean."""
    dut.sck.value = 0
    dut.cs_n.value = 1
    dut.mosi.value = 0
    await reset_dut(dut)
    # Clock only the sync byte and part of the command, then release CS.
    await spi_cs(dut, True)
    await spi_xfer(dut, bytes([FRAME_SYNC]), 0)
    await spi_cs(dut, False)
    # A complete frame afterwards must still work.
    assert await deadline(spi_write(dut, 3, 0xFEEDFACE)) == STATUS_ACK
    status, value = await deadline(spi_read(dut, 3))
    assert status == STATUS_ACK
    assert value == 0xFEEDFACE
