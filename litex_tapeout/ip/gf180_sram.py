#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

"""gf180mcu single-port SRAM hard macros as a banked Wishbone slave.

The gf180mcu ``gf180mcu_fd_ip_sram`` macros are single-port synchronous SRAMs
with an active-low control interface: address, write data and control
(``CEN``, ``GWEN``, ``WEN``) are sampled at a rising clock edge and the read
data is available for the following cycle (one-cycle read latency, the same
timing shape as the sky130 OpenRAM macro used in
:mod:`litex_tapeout.ip.sky130_sram`).

Each macro is only 8 bits wide, so a 32-bit Wishbone word is built from four
lanes in parallel: lane ``k`` carries byte ``k`` of the word.  Lanes in a bank
share clock, chip enable, global write enable and address; each lane has its
own per-bit write enable ``WEN[7:0]`` (active low).  A bus byte select bit is
replicated across the lane's eight write-enable bits, so byte writes are
implemented with the macro's bit write mask.

The Wishbone contract is identical to :mod:`litex_tapeout.ip.sky130_sram`:
one outstanding request, two edges from the request edge to the response the
master samples, byte writes through the macro write mask, and a write to a
``read_only`` instance terminates with ERR instead of ACK.  ACK/ERR are gated
with CYC/STB (and reset) so a deselected or aborted slave cannot drive a stale
response onto a shared LiteX Wishbone bus.

Banks
-----

``size`` bytes are covered by ``ceil(size / macro_bytes)`` banks, where
``macro_bytes`` is the capacity of one bank: four 8-bit lanes of ``depth``
words each, i.e. ``4 * depth`` bytes.  A single bank names its macro instances
``<instance>_lane0`` .. ``<instance>_lane3``; a multi-bank instance names them
``<instance>_bank<i>_lane0`` .. ``<instance>_bank<i>_lane3``.  The bank is
decoded from the word-address bits above the macro's address width; bits
higher still are ignored (word addresses wrap modulo the configured size).
With a non-power-of-two bank count an out-of-range bank selects no macro.

Read-data pipeline
------------------

Because every bank has its own macro outputs, the bank select used for the
read-data mux must be delayed by the macro's one-cycle read latency.  The
request edge registers ``read_bank`` (and the macros sample the address); one
edge later, while the selected bank's lanes drive valid read data, the muxed
read data is latched into ``dout_latched`` together with setting the ACK
register.  The master samples ACK one edge after that and sees the stable
latched data.
"""

from migen import (
    Array,
    Cat,
    ClockSignal,
    Constant,
    If,
    Instance,
    Module,
    Replicate,
    Signal,
)

from litex.soc.interconnect import wishbone


WIDTH = 32
BYTES_PER_WORD = WIDTH // 8
#: each gf180mcu SRAM macro is 8 bits wide
MACRO_WIDTH = 8
#: number of 8-bit macro lanes that make up one 32-bit word
LANES = WIDTH // MACRO_WIDTH

#: macro name -> (depth in words, width in bits, address width in bits)
#: All four macros are 8 bits wide with a per-bit active-low write enable.
MACROS = {
    "gf180mcu_fd_ip_sram__sram64x8m8wm1": (64, 8, 6),
    "gf180mcu_fd_ip_sram__sram128x8m8wm1": (128, 8, 7),
    "gf180mcu_fd_ip_sram__sram256x8m8wm1": (256, 8, 8),
    "gf180mcu_fd_ip_sram__sram512x8m8wm1": (512, 8, 9),
}
DEFAULT_MACRO = "gf180mcu_fd_ip_sram__sram512x8m8wm1"

_LIBRARY = "libs.ref/gf180mcu_fd_ip_sram"


class Gf180MacroLane:
    """Port signals of one 8-bit macro instance, exposed for simulation/debug."""

    def __init__(self, name, macro, addr_width, width=MACRO_WIDTH):
        self.name = name
        self.macro = macro
        self.addr_width = addr_width
        self.width = width
        # Active-low control and write mask (the clock is wired at Instance).
        self.cen = Signal(name=f"{name}_cen")
        self.gwen = Signal(name=f"{name}_gwen")
        self.wen = Signal(width, name=f"{name}_wen")
        self.addr = Signal(addr_width, name=f"{name}_addr")
        self.din = Signal(width, name=f"{name}_din")
        self.dout = Signal(width, name=f"{name}_dout")


class Gf180MacroBank:
    """A bank of four parallel 8-bit macro lanes forming one 32-bit word."""

    def __init__(self, name, macro, addr_width):
        self.name = name
        self.macro = macro
        self.addr_width = addr_width
        self.lanes = [
            Gf180MacroLane(f"{name}_lane{index}", macro, addr_width)
            for index in range(LANES)
        ]
        self.dout = Signal(WIDTH, name=f"{name}_dout")


class Gf180WishboneSRAM(Module):
    """A banked gf180mcu SRAM macro range behind a word-addressed Wishbone slave.

    ``bus.adr`` is a 30-bit word address (``address_width=32`` with
    ``addressing="word"`` selects a 32-bit byte address space).

    Parameters
    ----------
    instance : str
        Instance name prefix.  Macro lanes are named ``{instance}_lane<k>``
        for a single bank and ``{instance}_bank<i>_lane<k>`` for multiple
        banks.  The flat list of all macro instance names is exposed as
        :attr:`macro_instance_names`.
    size : int
        Total capacity in bytes; must be a positive multiple of the capacity
        of one bank (``4 * depth`` bytes for an 8-bit macro of ``depth``
        words).
    macro : str
        One of :data:`MACROS`.
    read_only : bool
        Keep ``GWEN`` high, ``WEN`` all ones and ``D`` zero so the macros can
        never write.  A bus write terminates with ERR (as in the sky130
        adapter).
    rst : Signal, optional
        Active-high synchronous reset for the bus FSM.  While asserted no new
        request is accepted and no response is produced.
    """

    def __init__(self, instance, size, macro=DEFAULT_MACRO, read_only=False,
                 rst=None):
        if not isinstance(instance, str) or not instance:
            raise ValueError("instance must be a non-empty string")
        if macro not in MACROS:
            raise ValueError(f"unknown gf180 SRAM macro {macro!r}")
        depth, width, addr_width = MACROS[macro]
        if width != MACRO_WIDTH:
            raise ValueError(
                f"macro {macro} is {width}-bit, expected {MACRO_WIDTH}")
        macro_bytes = depth * (MACRO_WIDTH // 8) * LANES
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            raise ValueError("size must be a positive number of bytes")
        if size % macro_bytes:
            raise ValueError(
                f"size {size} is not a multiple of bank capacity {macro_bytes}")
        banks = size // macro_bytes

        self.bus = wishbone.Interface(
            data_width=WIDTH, address_width=32, addressing="word")
        self.instance = instance
        self.macro = macro
        self.size = size
        self.read_only = read_only
        self.rst = rst
        self.macro_memory = {
            "name": macro, "depth": depth, "width": width,
            "addr_width": addr_width, "bytes": depth * (width // 8),
        }

        if banks == 1:
            bank_names = [instance]
        else:
            bank_names = [f"{instance}_bank{index}" for index in range(banks)]
        self.bank_names = bank_names
        self.banks = [
            Gf180MacroBank(name, macro, addr_width) for name in bank_names
        ]
        self.macro_instance_names = [
            lane.name for bank in self.banks for lane in bank.lanes
        ]

        # ---- bus request / response FSM (mirrors sky130_sram.py) ----------
        pending = Signal()
        pending_we = Signal()
        ack = Signal()
        request = Signal()
        dout_latched = Signal(WIDTH)
        # Read-data mux select, delayed by one edge (the macro read latency).
        if banks > 1:
            bank_bits = (banks - 1).bit_length()
            read_bank = Signal(max=banks, name=f"{instance}_read_bank")
            bank_index = Signal(bank_bits, name=f"{instance}_bank_index")
            self.comb += bank_index.eq(
                self.bus.adr[addr_width:addr_width + bank_bits])
        else:
            read_bank = None
            bank_index = None

        accepted = self.bus.cyc & self.bus.stb & ~ack & ~pending
        if rst is not None:
            accepted = accepted & ~rst
        self.comb += request.eq(accepted)

        # Combine the four 8-bit lanes of each bank into a 32-bit word.
        for bank in self.banks:
            self.comb += bank.dout.eq(
                Cat(*[lane.dout for lane in bank.lanes]))

        # Read-data mux: one bank output, selected by the delayed bank index.
        if banks == 1:
            muxed_dout = self.banks[0].dout
        else:
            muxed_dout = Signal(WIDTH, name=f"{instance}_muxed_dout")
            self.comb += muxed_dout.eq(
                Array([bank.dout for bank in self.banks])[read_bank])

        request_branch = [
            pending.eq(1),
            pending_we.eq(self.bus.we),
        ]
        if banks > 1:
            request_branch.append(read_bank.eq(bank_index))
        fsm = [
            If(request, *request_branch).Elif(
                pending,
                pending.eq(0),
                dout_latched.eq(muxed_dout),
                # Abort: if the master dropped CYC/STB, finish without ACK.
                If(self.bus.cyc & self.bus.stb, ack.eq(1)),
            ).Else(
                ack.eq(0),
            ),
        ]
        if rst is None:
            self.sync += fsm
        else:
            reset_targets = [pending.eq(0), ack.eq(0), dout_latched.eq(0)]
            if banks > 1:
                reset_targets.append(read_bank.eq(0))
            self.sync += If(rst, *reset_targets).Else(*fsm)

        # ---- per-bank decode and macro lane pins --------------------------
        for index, bank in enumerate(self.banks):
            if banks == 1:
                hit = Constant(1)
            else:
                hit = (self.bus.adr[addr_width:addr_width + bank_bits] == index)
            selected = request & hit
            write_selected = selected & self.bus.we
            for lane_index, lane in enumerate(bank.lanes):
                self.comb += [
                    lane.cen.eq(~selected),
                    lane.addr.eq(self.bus.adr[:addr_width]),
                ]
                if read_only:
                    # Tied off so the macro can never write.
                    self.comb += [
                        lane.gwen.eq(1),
                        lane.wen.eq(Constant((1 << MACRO_WIDTH) - 1,
                                             MACRO_WIDTH)),
                        lane.din.eq(0),
                    ]
                else:
                    byte_write = write_selected & self.bus.sel[lane_index]
                    self.comb += [
                        # GWEN active low: low only on a selected write.
                        lane.gwen.eq(~(selected & self.bus.we)),
                        # WEN active low per bit: the byte select bit is
                        # replicated across all 8 bits of the lane.
                        lane.wen.eq(~Replicate(byte_write, MACRO_WIDTH)),
                        lane.din.eq(
                            self.bus.dat_w[lane_index * 8:(lane_index + 1) * 8]),
                    ]
                self._add_macro(lane)

        # ---- Wishbone response --------------------------------------------
        response_valid = ack & self.bus.cyc & self.bus.stb
        if rst is not None:
            response_valid = response_valid & ~rst
        if read_only:
            self.comb += [
                self.bus.ack.eq(response_valid & ~pending_we),
                self.bus.err.eq(response_valid & pending_we),
            ]
        else:
            self.comb += [
                self.bus.ack.eq(response_valid),
                self.bus.err.eq(0),
            ]
        self.comb += self.bus.dat_r.eq(dout_latched)

    def _add_macro(self, lane):
        """Instantiate one hard macro.  Tests replace this with a model hook.

        Power pins (VDD/VSS) are LEF-only and stay implicit, matching
        :func:`litex_tapeout.ip.sky130_sram.Sky130WishboneSRAM._add_macro`.
        """
        self.specials += Instance(
            lane.macro,
            name=lane.name,
            i_CLK=ClockSignal("sys"),
            i_CEN=lane.cen,
            i_GWEN=lane.gwen,
            i_WEN=lane.wen,
            i_A=lane.addr,
            i_D=lane.din,
            o_Q=lane.dout,
        )


def blackbox_verilog(macros=()):
    """Synthesis stubs for the given macro names (default: all of them).

    Power pins (``VDD``/``VSS``) are LEF-only and stay implicit, matching
    :func:`litex_tapeout.ip.sky130_sram.blackbox_verilog` and the PDK's own
    ``*__blackbox.v`` stubs.
    """
    names = list(macros) if macros else list(MACROS)
    chunks = []
    for macro in names:
        if macro not in MACROS:
            raise ValueError(f"unknown gf180 SRAM macro {macro!r}")
        depth, width, addr_width = MACROS[macro]
        ports = [
            ("input", "CLK", 1),
            ("input", "CEN", 1),
            ("input", "GWEN", 1),
            ("input", "WEN", width),
            ("input", "A", addr_width),
            ("input", "D", width),
            ("output", "Q", width),
        ]
        lines = []
        for direction, name, size in ports:
            declaration = "input " if direction == "input" else "output"
            if size == 1:
                lines.append(f"    {declaration} wire        {name}")
            else:
                lines.append(f"    {declaration} wire [{size - 1}:0] {name}")
        body = ",\n".join(lines)
        chunks.append(
            f"(* blackbox *)\nmodule {macro} (\n{body}\n);\nendmodule\n")
    return "".join(chunks)
