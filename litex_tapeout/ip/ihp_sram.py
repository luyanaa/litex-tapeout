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

    ``req``/``grant`` are the ownership handshake around that mux.  The
    controller raises ``req`` for the whole run; the wrapper raises ``grant``
    only after the functional bridge is idle (no pending transaction and no
    CYC/STB), and only then is the macro allowed to see ``A_BIST_EN``.  This is
    what keeps a Wishbone ACK from appearing while the array is on the BIST
    port, and it makes the clock-mux switch happen with MEN/WEN/REN deasserted.
    The switch itself is still a plain mux inside the hard macro: the protocol
    cannot remove a possible narrow pulse from it, it can only guarantee that
    the pulse is not accompanied by a memory operation.
    """

    def __init__(self):
        # Explicit names: these leave the module as top-level ports in test
        # harnesses, where bare ``adr``/``en``/``clk`` would be ambiguous with
        # the Wishbone and system signals.
        self.clk = Signal(name="bist_clk")
        #: the controller asks for the array; the wrapper grants it only when the
        #: functional port is idle.  ``en`` is the controller's own "run in
        #: progress" level and is gated by ``grant`` at the macro.
        self.req = Signal(name="bist_req")
        self.grant = Signal(name="bist_grant")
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

    def __init__(self, instance, read_only=False, rst=None, bist=None,
                 bist_handshake=True):
        self.bus = wishbone.Interface(data_width=WIDTH, address_width=32, addressing="word")
        self.instance = instance
        self.read_only = read_only

        pending = Signal()
        pending_we = Signal()
        ack = Signal()
        request = Signal()
        dout = Signal(WIDTH)
        bit_mask = Signal(WIDTH)

        # Ownership: a request from the BIST controller blocks *new* functional
        # requests immediately, but a transaction already accepted is allowed to
        # finish.  ``grant`` is only raised once that transaction is gone, so the
        # macro never sees the functional and BIST ports active together.
        #
        # ``bist_handshake=False`` is the raw-port escape hatch used by the
        # macro-level testbenches: they drive ``bist.en`` directly and have no
        # controller to raise ``req``.  The functional port is still locked out
        # by that level; only the request/grant sequencing is bypassed.
        if bist is None:
            bist_req = Constant(0)
            bist_grant = Constant(0)
            bist_lockout = Constant(0)
        elif bist_handshake:
            bist_req = bist.req
            bist_grant = bist.grant
            # `en` is the controller's own ownership level; `grant` is the
            # wrapper's permission.  Lock the functional port on either one, so
            # a controller that raises `en` before the request/grant sequence
            # completes still cannot get a functional ACK.
            bist_lockout = bist.en | bist.grant
        else:
            bist_req = Constant(0)
            bist_grant = Constant(1)
            bist_lockout = bist.en
        accepted = (self.bus.cyc & self.bus.stb & ~ack & ~pending
                    & ~bist_req & ~bist_lockout)
        if rst is not None:
            accepted = accepted & ~rst
        self.comb += request.eq(accepted)
        if bist is not None and bist_handshake:
            grant_logic = [
                If(~bist.req,
                   bist.grant.eq(0),
                   ).Elif(~bist.grant,
                         If(~pending & ~ack & ~(self.bus.cyc & self.bus.stb),
                            bist.grant.eq(1),
                            ),
                         ),
            ]
            if rst is None:
                self.sync += grant_logic
            else:
                self.sync += If(rst, bist.grant.eq(0)).Else(*grant_logic)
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
        response_valid = ack & self.bus.cyc & self.bus.stb & ~bist_lockout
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
        #: the functional bridge is locked out while the BIST side owns the macro
        self.bist_owned = bist_lockout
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
            # off, exactly as before, so an existing design is unchanged.  The
            # whole group is gated by ``grant``: a BIST request that has not yet
            # been granted must not reach the macro, and the handover therefore
            # always happens with MEN/WEN/REN low.
            i_A_BIST_CLK=(bist.clk if bist is not None else 0),
            i_A_BIST_EN=(bist.en & bist_grant if bist is not None else 0),
            i_A_BIST_MEN=(bist.men & bist_grant if bist is not None else 0),
            i_A_BIST_WEN=(bist.wen & bist_grant if bist is not None else 0),
            i_A_BIST_REN=(bist.ren & bist_grant if bist is not None else 0),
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
