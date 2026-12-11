"""The UART clock-gate hold window has to outlast one UART frame.

The wake itself is level based: LiteX drives ``uart.source`` from the transmit
FIFO and on to ``phy.sink``, so ``uart.source.valid`` stays high while any byte
is pending and a burst of writes cannot outrun the gate.  What no level signal
covers is the byte the PHY is still shifting when the FIFO drains, and the high
run inside a received frame while the line is idle-high -- one frame, at most.

The counter is a fixed cycle count, so that requirement only holds for one
(clock, baud) pair.  ``uart_wake_window`` refuses to build a design where it
does not hold, and these tests pin the numbers the current design relies on.
"""

import importlib.util
from pathlib import Path

import pytest

from litex_tapeout.ip.clocking import (
    ActivityHold,
    UART_FRAME_BITS,
    uart_wake_window,
)

ROOT = Path(__file__).resolve().parents[1]


def _generator():
    spec = importlib.util.spec_from_file_location(
        "gen_vexriscv_soc", ROOT / "examples" / "gen_vexriscv_soc.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_current_configuration_covers_a_frame():
    window, required = uart_wake_window(13, 50_000_000, 115200)
    # 8191 cycles against 4341: the 115200 sign of a 13-bit counter at 50 MHz.
    assert (window, required) == (8191, 4341)
    assert window / required > 1.8


def test_a_slow_baud_rate_is_rejected():
    # The same window at 9600 baud is short by 15 %, which is exactly the silent
    # failure mode this check exists for: a byte stops mid-frame.
    with pytest.raises(ValueError, match="would close inside the last frame"):
        uart_wake_window(13, 50_000_000, 9600)


def test_the_window_must_cover_exactly_one_frame():
    required = 4341
    bits = (required).bit_length()          # 2**13 - 1 = 8191 >= 4341
    assert (2**bits - 1) >= required
    window, needed = uart_wake_window(bits, 50_000_000, 115200)
    assert window >= needed
    # One bit fewer is 4095 cycles, which no longer covers the frame.
    with pytest.raises(ValueError):
        uart_wake_window(bits - 1, 50_000_000, 115200)


def test_the_generator_and_the_check_agree():
    gen = _generator()
    assert (gen.SYS_CLK_FREQ, gen.UART_BAUDRATE) == (50_000_000, 115200)
    # The width the SoC instantiates is the width the check approves.
    hold = ActivityHold()
    assert hold.count.nbits == 13
    window, required = uart_wake_window(hold.count.nbits,
                                        gen.SYS_CLK_FREQ, gen.UART_BAUDRATE)
    assert window >= required


def test_a_frame_is_ten_bits():
    # 8N1: start, eight data, stop.  Both the transmitter tail and the longest
    # idle-high run inside a received frame are bounded by this.
    assert UART_FRAME_BITS == 10


def test_bad_arguments_are_rejected():
    with pytest.raises(ValueError):
        uart_wake_window(0, 50_000_000, 115200)
    with pytest.raises(ValueError):
        uart_wake_window(13, 0, 115200)
