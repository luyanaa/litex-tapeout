#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

"""IHP SG13CMOS5L one-port SRAM macro as a Wishbone slave.

The macro is a hard block; ``blackbox_verilog`` is the synthesis stub and the
macro itself is bound through the LibreLane ``MACROS`` configuration.  The
Wishbone bridge is deliberately small: one outstanding request, one-cycle
synchronous read latency, and byte writes through the macro bit mask.
"""

from migen import Cat, ClockSignal, If, Instance, Module, Replicate, Signal

from litex.soc.interconnect import wishbone


MACRO = "RM_IHPSG13_1P_1024x32_c2_bm_bist"
DEPTH = 1024
WIDTH = 32
ADDR_WIDTH = 10

_SIGNAL_PORTS = (
    ("input", "A_CLK", 1),
    ("input", "A_MEN", 1),
    ("input", "A_WEN", 1),
    ("input", "A_REN", 1),
    ("input", "A_ADDR", ADDR_WIDTH),
    ("input", "A_DIN", WIDTH),
    ("input", "A_DLY", 1),
    ("output", "A_DOUT", WIDTH),
    ("input", "A_BM", WIDTH),
    ("input", "A_BIST_CLK", 1),
    ("input", "A_BIST_EN", 1),
    ("input", "A_BIST_MEN", 1),
    ("input", "A_BIST_WEN", 1),
    ("input", "A_BIST_REN", 1),
    ("input", "A_BIST_ADDR", ADDR_WIDTH),
    ("input", "A_BIST_DIN", WIDTH),
    ("input", "A_BIST_BM", WIDTH),
)


class WishboneSRAM(Module):
    """One 1024x32 macro behind a word-addressed Wishbone slave."""

    def __init__(self, instance, read_only=False):
        self.bus = wishbone.Interface(data_width=WIDTH, address_width=32, addressing="word")
        self.instance = instance

        pending = Signal()
        ack = Signal()
        request = Signal()
        dout = Signal(WIDTH)
        bit_mask = Signal(WIDTH)

        self.comb += request.eq(self.bus.cyc & self.bus.stb & ~ack & ~pending)
        self.sync += [
            If(request,
                pending.eq(1),
            ).Elif(pending,
                pending.eq(0),
                ack.eq(1),
            ).Else(
                ack.eq(0),
            ),
        ]
        if read_only:
            self.comb += bit_mask.eq(0)
        else:
            self.comb += bit_mask.eq(Cat(*[Replicate(self.bus.sel[index], 8)
                                           for index in range(WIDTH // 8)]))
        self.comb += [
            self.bus.ack.eq(ack),
            self.bus.err.eq(0),
            self.bus.dat_r.eq(dout),
        ]

        self.specials += Instance(
            MACRO,
            name=instance,
            i_A_CLK=ClockSignal("sys"),
            i_A_MEN=request,
            i_A_WEN=0 if read_only else request & self.bus.we,
            i_A_REN=request & ~self.bus.we,
            i_A_ADDR=self.bus.adr[:ADDR_WIDTH],
            i_A_DIN=self.bus.dat_w,
            i_A_DLY=1,
            o_A_DOUT=dout,
            i_A_BM=bit_mask,
            i_A_BIST_CLK=0,
            i_A_BIST_EN=0,
            i_A_BIST_MEN=0,
            i_A_BIST_WEN=0,
            i_A_BIST_REN=0,
            i_A_BIST_ADDR=0,
            i_A_BIST_DIN=0,
            i_A_BIST_BM=0,
        )


def blackbox_verilog():
    """Synthesis stub for the macro.  Power pins are LEF-only and stay implicit."""
    ports = []
    for direction, name, width in _SIGNAL_PORTS:
        declaration = "input " if direction == "input" else "output"
        if width == 1:
            ports.append(f"    {declaration} wire        {name}")
        else:
            ports.append(f"    {declaration} wire [{width - 1}:0] {name}")
    body = ",\n".join(ports)
    return f"(* blackbox *)\nmodule {MACRO} (\n{body}\n);\nendmodule\n"
