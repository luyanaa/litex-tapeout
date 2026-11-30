#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

"""IHP SG13CMOS5L one-port SRAM macro as a Wishbone slave.

The macro is a hard block; ``blackbox_verilog`` is the synthesis stub and the
macro itself is bound through the LibreLane ``MACROS`` configuration.  The
Wishbone bridge is deliberately small: one outstanding request, one-cycle
synchronous read latency, and byte writes through the macro bit mask.

Functional contract (verified against the IHP behavioral model in
``sim/sram``): the macro samples a request at one rising edge (A_DLY tied
high) and the bridge returns ACK two cycles later, when ``A_DOUT`` is
stable.  If the master drops CYC before ACK, the transaction is dropped
without a response.  With ``rst`` connected, reset clears the bridge FSM
and blocks new requests, so the macro sees no access while the SoC is in
reset.  A ``read_only`` instance never asserts ``A_WEN``; a write
transaction is terminated with ERR instead of ACK, per the Wishbone
protocol (the SoC region should also be declared read-only).

The ACK/ERR outputs are gated by ``response_valid = ack & cyc & stb
(& ~rst)``: a LiteX ``wishbone.Decoder`` ORs the ACK/ERR of *all* slaves,
so a deselected or aborted slave must never drive a stale response onto
the shared bus.
"""

from migen import Cat, ClockSignal, Constant, If, Instance, Module, Replicate, Signal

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


class BistPorts:
    """The macro's BIST access port group.

    The IHP ``_bm_bist`` macros mux the whole memory interface (address, data,
    bit mask, MEN/WEN/REN and even the clock) onto ``A_BIST_*`` when
    ``A_BIST_EN`` is high, so a controller that drives these signals takes the
    array away from the Wishbone port entirely.  Exposing them as a record is
    what lets an MBIST engine exist at all; leaving them tied to zero, as before,
    made the BIST feature of the macro unreachable.
    """

    def __init__(self):
        # Explicit names: these leave the module as top-level ports in test
        # harnesses, where bare ``adr``/``en``/``clk`` would be ambiguous with
        # the Wishbone and system signals.
        self.clk = Signal(name="bist_clk")
        self.en = Signal(name="bist_en")
        self.men = Signal(name="bist_men")
        self.wen = Signal(name="bist_wen")
        self.ren = Signal(name="bist_ren")
        self.adr = Signal(ADDR_WIDTH, name="bist_adr")
        self.din = Signal(WIDTH, name="bist_din")
        self.bm = Signal(WIDTH, name="bist_bm")


class WishboneSRAM(Module):
    """One 1024x32 macro behind a word-addressed Wishbone slave.

    ``bus.adr`` is a 30-bit word address (``address_width=32`` selects a
    32-bit *byte* address space with ``addressing="word"``); only
    ``adr[:10]`` reaches the macro, so word addresses wrap modulo 1024.
    The SoC region decoder is responsible for keeping accesses inside the
    mapped window.
    """

    def __init__(self, instance, read_only=False, rst=None, bist=None):
        self.bus = wishbone.Interface(data_width=WIDTH, address_width=32, addressing="word")
        self.instance = instance
        self.read_only = read_only

        pending = Signal()
        pending_we = Signal()
        ack = Signal()
        request = Signal()
        dout = Signal(WIDTH)
        bit_mask = Signal(WIDTH)

        accepted = self.bus.cyc & self.bus.stb & ~ack & ~pending
        if rst is not None:
            accepted = accepted & ~rst
        self.comb += request.eq(accepted)
        fsm = [
            If(request,
                pending.eq(1),
                pending_we.eq(self.bus.we),
            ).Elif(pending,
                pending.eq(0),
                # Abort: if the master dropped CYC/STB, finish without ACK.
                If(self.bus.cyc & self.bus.stb, ack.eq(1)),
            ).Else(
                ack.eq(0),
            ),
        ]
        if rst is None:
            self.sync += fsm
        else:
            self.sync += If(rst, pending.eq(0), ack.eq(0)).Else(*fsm)

        if read_only:
            self.comb += bit_mask.eq(0)
        else:
            self.comb += bit_mask.eq(Cat(*[Replicate(self.bus.sel[index], 8)
                                           for index in range(WIDTH // 8)]))
        # Gate the response with CYC/STB (and reset): a LiteX wishbone
        # Decoder ORs all slave ACK/ERR, so a deselected or aborted slave
        # must never drive a stale response onto the shared bus.
        response_valid = ack & self.bus.cyc & self.bus.stb
        if rst is not None:
            response_valid = response_valid & ~rst
        if read_only:
            # A write to a read-only macro is a bus error, not an ACK.
            self.comb += [
                self.bus.ack.eq(response_valid & ~pending_we),
                self.bus.err.eq(response_valid & pending_we),
            ]
        else:
            self.comb += [
                self.bus.ack.eq(response_valid),
                self.bus.err.eq(0),
            ]
        self.comb += self.bus.dat_r.eq(dout)

        self.bist = bist
        # The macro's read data register (``A_DOUT``), exposed so a BIST
        # comparator can watch the array without touching the bus path.
        self.dout = dout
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
            # BIST access is opt-in: without a controller the ports stay tied
            # off, exactly as before, so an existing design is unchanged.
            i_A_BIST_CLK=(bist.clk if bist is not None else 0),
            i_A_BIST_EN=(bist.en if bist is not None else 0),
            i_A_BIST_MEN=(bist.men if bist is not None else 0),
            i_A_BIST_WEN=(bist.wen if bist is not None else 0),
            i_A_BIST_REN=(bist.ren if bist is not None else 0),
            i_A_BIST_ADDR=(bist.adr if bist is not None else Constant(0, ADDR_WIDTH)),
            i_A_BIST_DIN=(bist.din if bist is not None else Constant(0, WIDTH)),
            i_A_BIST_BM=(bist.bm if bist is not None else Constant(0, WIDTH)),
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
