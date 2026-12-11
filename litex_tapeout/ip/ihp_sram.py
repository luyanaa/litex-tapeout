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

from migen import (Cat, ClockSignal, Constant, If, Instance, Module, Mux,
                   Replicate, Signal)

from litex.soc.interconnect import wishbone


MACRO = "RM_IHPSG13_1P_1024x32_c2_bm_bist"

#: Data-path buffer instantiated against every functional macro pin.
#:
#: The macro's Liberty caps its own pin slew at 0.380 ns (fast) and 0.476 ns
#: (typ), tighter than the 0.5 ns design target, while the resizer only honours
#: an SDC number and this OpenSTA's ``set_max_transition`` accepts a design or a
#: clock but not a pin.  Routed, the two macros came back with 0.88 ns (fast) and
#: 1.30 ns (typ) on A_DIN/A_ADDR: a hard characterisation bound missed by
#: 2.3x-2.7x, which also means the macro's delay tables were being extrapolated.
#: One buffer per pin, placed against the macro, leaves a short net on the macro
#: side and a normal logic pin (2.5074 ns Liberty limit) on the long side.
MACRO_COLLAR_CELL = "sg13cmos5l_buf_4"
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
                 bist_handshake=True, dft=False, dft_shift=None, dft_test_mode=None):
        self.bus = wishbone.Interface(data_width=WIDTH, address_width=32, addressing="word")
        self.instance = instance
        self.read_only = read_only
        if dft and rst is None:
            raise ValueError("the DFT collar needs rst to reset its bypass register")
        if dft and dft_shift is None:
            raise ValueError("the DFT collar needs the scan shift enable")
        if dft and dft_test_mode is None:
            raise ValueError("the DFT collar needs the test-mode select")
        self.dft = dft
        self.dft_shift = dft_shift
        self.dft_test_mode = dft_test_mode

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
            # Lock the functional port on the wrapper's system-domain `grant`.
            # `en` is the controller's *BIST-domain* ownership level, and using
            # it here would put that clock domain's combinational FSM cone into
            # the system-domain accept/response logic: a bist -> sys path that
            # is only quasi-static during a run and that no synchroniser covers.
            # In the handshake contract `grant` implies `en`: the wrapper raises
            # it only after the in-flight functional transaction is gone, and the
            # engine may assert `en` only after that grant crossed into its clock
            # domain.  New functional requests are already blocked by `bist_req`
            # above, so a request accepted before handover still finishes.
            bist_lockout = bist.grant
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
        # ---- DFT collar ------------------------------------------------------
        # The hard macro is cut out of ATPG, so its pins become primary
        # inputs/outputs in the cutaway netlist:
        #
        #  * A_DOUT is an ATPG primary input, but on silicon it is driven by
        #    the array.  ``dft_bypass_data`` is a scan-visible register; while
        #    ``dft_test_mode`` is high the read path uses that register instead
        #    of A_DOUT.  ATPG sees ``test_mode`` tied high in the cutaway, so
        #    every read response is justified through the scan register and no
        #    pattern can depend on the uncontrollable A_DOUT.
        #  * Every functional macro input is an ATPG primary output.  The
        #    ``dft_observe`` capture register samples those nets while
        #    ``dft_test_mode`` is high and is part of the scan chain, so the
        #    tester can observe the same pins that ATPG compares.  The
        #    A_BIST_* group is deliberately not observed here: it belongs to
        #    the BIST clock domain (a sys_clk capture would be a new CDC path),
        #    and the March engine already exercises that port.
        #
        # ``dft_test_mode`` (the raw test-mode pad) is the mux select, not a
        # scan flop: a flop's value is freely assigned by ATPG, so it could
        # still fall back to A_DOUT.  ``dft_shift`` only gates the
        # ``dft_bypass_data`` load; that load is unreachable while test mode is
        # asserted and exists solely to keep synthesis from folding a hold
        # register to a constant.  During shift the scan cell's SCE overrides
        # this functional path, and during capture ``dft_shift`` is low, so
        # ``dft_bypass_data`` holds the shifted value.
        read_data = dout
        self.dft_bypass_data = None
        self.dft_observe = None
        if dft:
            bypass_data = Signal(WIDTH, name=f"{instance}_dft_bypass_data")
            bypass_data.attr.add("keep")
            self.sync += If(rst,
                bypass_data.eq(0),
            ).Elif(dft_shift & ~dft_test_mode,
                # The XOR term is not functional: it only keeps the ROM and
                # RAM bypass registers structurally distinct so yosys
                # ``opt_merge`` cannot share one 32-bit register between the
                # two macros.  The load is disabled under test mode, which is
                # the constant ATPG sees in the cutaway.
                bypass_data.eq(self.bus.dat_w
                               ^ Replicate(self.bus.cyc, WIDTH)),
            )
            observed = [
                request,
                request & ~self.bus.we,
                self.bus.adr[:ADDR_WIDTH],
                self.bus.dat_w,
                bit_mask,
            ]
            if not read_only:
                observed.insert(1, request & self.bus.we)
            observe = Signal(sum(len(part) for part in observed),
                             name=f"{instance}_dft_observe")
            observe.attr.add("keep")
            self.sync += If(rst, observe.eq(0)).Elif(
                dft_test_mode, observe.eq(Cat(*observed)))
            read_data = Signal(WIDTH, name=f"{instance}_dft_read_data")
            self.comb += read_data.eq(Mux(dft_test_mode, bypass_data, dout))
            self.dft_bypass_data = bypass_data
            self.dft_observe = observe

        self.comb += self.bus.dat_r.eq(read_data)

        self.bist = bist
        #: the functional bridge is locked out while the BIST side owns the macro
        self.bist_owned = bist_lockout
        # The macro's read data register (``A_DOUT``), exposed so a BIST
        # comparator can watch the array without touching the bus path.
        self.dout = dout
        # ---- pin collar ------------------------------------------------------
        # Every macro pin goes through a buffer placed against the macro; see
        # MACRO_COLLAR_CELL for why the flow cannot do this itself.  The BIST
        # port is collared as well: leaving it bare put 0.72 ns on
        # A_BIST_WEN, and the macro's own setup time against that slew (0.93 ns)
        # ate 37 % of the 2.5 ns sys->bist budget, which is what the round-6
        # route came back with as the design's only setup violation.
        # `instance` is the macro instance name; callers that pass a bus
        # positionally (the SRAM unit tests) leave it non-string, so the collar
        # names are derived from a string stem.
        stem = instance if isinstance(instance, str) else "sram"

        def collar(port, source, width):
            buffered = Signal(width, name=f"{stem}_{port.lower()}_collar")
            buffered.attr.add("keep")
            for index in range(width):
                source_bit = source if width == 1 else source[index]
                target_bit = buffered if width == 1 else buffered[index]
                cell = Instance(MACRO_COLLAR_CELL,
                                name=f"{stem}_{port.lower()}_collar{index}",
                                i_A=source_bit, o_X=target_bit)
                cell.attr.add("keep")
                self.specials += cell
            return buffered

        macro_men = collar("A_MEN", request, 1)
        macro_ren = collar("A_REN", request & ~self.bus.we, 1)
        macro_addr = collar("A_ADDR", self.bus.adr[:ADDR_WIDTH], ADDR_WIDTH)
        if read_only:
            macro_wen = Constant(0)
            macro_din = Constant(0, WIDTH)
            macro_bm = Constant(0, WIDTH)
        else:
            macro_wen = collar("A_WEN", request & self.bus.we, 1)
            macro_din = collar("A_DIN", self.bus.dat_w, WIDTH)
            macro_bm = collar("A_BM", bit_mask, WIDTH)
        macro_dout = Signal(WIDTH, name=f"{stem}_a_dout_raw")
        self.comb += dout.eq(collar("A_DOUT", macro_dout, WIDTH))

        if bist is None:
            bist_en = bist_men = bist_wen = bist_ren = 0
            bist_addr = Constant(0, ADDR_WIDTH)
            bist_din = Constant(0, WIDTH)
            bist_bm = Constant(0, WIDTH)
        else:
            bist_en = collar("A_BIST_EN", bist.en & bist_grant, 1)
            bist_men = collar("A_BIST_MEN", bist.men & bist_grant, 1)
            bist_wen = collar("A_BIST_WEN", bist.wen & bist_grant, 1)
            bist_ren = collar("A_BIST_REN", bist.ren & bist_grant, 1)
            bist_addr = collar("A_BIST_ADDR", bist.adr, ADDR_WIDTH)
            if read_only:
                # A read-only macro cannot take a BIST write, so the pattern
                # data bus is a don't-care: tying it off saves the buffer and
                # exposes nothing on the BIST side.
                bist_din = Constant(0, WIDTH)
                bist_bm = Constant(0, WIDTH)
            else:
                bist_din = collar("A_BIST_DIN", bist.din, WIDTH)
                bist_bm = collar("A_BIST_BM", bist.bm, WIDTH)

        self.specials += Instance(
            MACRO,
            name=instance,
            i_A_CLK=ClockSignal("sys"),
            i_A_MEN=macro_men,
            i_A_WEN=macro_wen,
            i_A_REN=macro_ren,
            i_A_ADDR=macro_addr,
            i_A_DIN=macro_din,
            i_A_DLY=1,
            o_A_DOUT=macro_dout,
            i_A_BM=macro_bm,
            # BIST access is opt-in: without a controller the ports stay tied
            # off, exactly as before, so an existing design is unchanged.  The
            # whole group is gated by ``grant``: a BIST request that has not yet
            # been granted must not reach the macro, and the handover therefore
            # always happens with MEN/WEN/REN low.
            i_A_BIST_CLK=(bist.clk if bist is not None else 0),
            i_A_BIST_EN=bist_en,
            i_A_BIST_MEN=bist_men,
            i_A_BIST_WEN=bist_wen,
            i_A_BIST_REN=bist_ren,
            i_A_BIST_ADDR=bist_addr,
            i_A_BIST_DIN=bist_din,
            i_A_BIST_BM=bist_bm,
        )


def blackbox_verilog():
    """Synthesis stubs for the macro and the pin collar buffer.

    Power pins are LEF-only and stay implicit.  The collar cell lives here rather
    than in the clocking stubs because this is the module that instantiates it,
    and a flow that reads both stub files must not see it twice.
    """
    ports = []
    for direction, name, width in _SIGNAL_PORTS:
        declaration = "input " if direction == "input" else "output"
        if width == 1:
            ports.append(f"    {declaration} wire        {name}")
        else:
            ports.append(f"    {declaration} wire [{width - 1}:0] {name}")
    body = ",\n".join(ports)
    collar = (f"(* blackbox *)\nmodule {MACRO_COLLAR_CELL} (A, X);\n"
              "    input wire A;\n    output wire X;\nendmodule\n")
    return f"(* blackbox *)\nmodule {MACRO} (\n{body}\n);\nendmodule\n" + collar
