#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

"""Sky130 OpenRAM SRAM hard macros as a banked Wishbone slave.

The sky130 OpenRAM macros are 32-bit pseudo-dual-port (port 0 read/write,
port 1 read-only) synchronous SRAMs with a registered interface: address and
control are sampled at a rising edge and the read data is available for the
following cycle.  Only port 0 is used here; port 1 is tied off.

This module is the non-DFT counterpart of :mod:`litex_tapeout.ip.ihp_sram`:
no BIST port, no scan collar and no pin-collar buffer cells.  The Wishbone
contract matches the IHP module: one outstanding request, two edges from the
request edge to the response the master samples, byte writes through the
macro write mask, and a write to a ``read_only`` instance terminates with
ERR instead of ACK.  As in the IHP module, ACK/ERR are gated with CYC/STB
(and reset) so a deselected or aborted slave cannot drive a stale response
onto a shared LiteX Wishbone bus.

Banks
-----

``size`` bytes are covered by ``ceil(size / macro_bytes)`` macro instances.
A single bank is named exactly ``<instance>`` (keeping the flat macro naming
used by the existing flow); a multi-bank instance names its banks
``<instance>_bank0``, ``<instance>_bank1``, ...  The bank is decoded from the
word-address bits above the macro's address width; bits higher still are
ignored (word addresses wrap modulo the configured size).  With a
non-power-of-two bank count an out-of-range bank selects no macro.

Read-data pipeline
------------------

Because every bank has its own macro output, the bank select used for the
read-data mux must be delayed by the macro's one-cycle read latency.  The
request edge registers ``read_bank`` (and the macro samples the address);
one edge later, while the selected bank's ``dout0`` is valid, the muxed read
data is latched into ``dout_latched`` together with setting the ACK register.
The master samples ACK one edge after that and sees the stable latched data.
This is what makes back-to-back accesses alternating between banks return
the right bank's data.
"""

from migen import (Array, ClockSignal, Constant, If, Instance, Module, Signal)

from litex.soc.interconnect import wishbone


WIDTH = 32
BYTES_PER_WORD = WIDTH // 8

#: macro name -> (depth in words, width in bits, address width in bits)
MACROS = {
    "sky130_sram_1kbyte_1rw1r_32x256_8": (256, 32, 8),
    "sky130_sram_2kbyte_1rw1r_32x512_8": (512, 32, 9),
}
DEFAULT_MACRO = "sky130_sram_2kbyte_1rw1r_32x512_8"

_LIBRARY = "libs.ref/sky130_sram_macros"


class Sky130MacroBank:
    """Port signals of one macro instance, exposed for simulation and debug."""

    def __init__(self, name, macro, addr_width, width):
        self.name = name
        self.macro = macro
        self.addr_width = addr_width
        self.width = width
        # Port 0: read/write (the clock is wired directly at the Instance)
        self.csb0 = Signal(name=f"{name}_csb0")
        self.web0 = Signal(name=f"{name}_web0")
        self.wmask0 = Signal(width // 8, name=f"{name}_wmask0")
        self.addr0 = Signal(addr_width, name=f"{name}_addr0")
        self.din0 = Signal(width, name=f"{name}_din0")
        self.dout0 = Signal(width, name=f"{name}_dout0")
        # Port 1 is unused and tied off at the Instance; only the output net
        # is kept so the unconnected macro output has a named target.
        self.dout1 = Signal(width, name=f"{name}_dout1")


class Sky130WishboneSRAM(Module):
    """A banked sky130 SRAM macro range behind a word-addressed Wishbone slave.

    ``bus.adr`` is a 30-bit word address (``address_width=32`` with
    ``addressing="word"`` selects a 32-bit byte address space).

    Parameters
    ----------
    instance : str
        Instance name prefix.  A single bank uses exactly ``instance``;
        multiple banks use ``{instance}_bank0``, ``{instance}_bank1``, ...
    size : int
        Total capacity in bytes; must be a positive multiple of the selected
        macro's capacity.
    macro : str
        One of :data:`MACROS`.
    read_only : bool
        Keep ``web0`` high and ``wmask0`` zero so the macro can never write.
        A bus write terminates with ERR (as in the IHP adapter).
    rst : Signal, optional
        Active-high synchronous reset for the bus FSM.  While asserted no new
        request is accepted and no response is produced.
    """

    def __init__(self, instance, size, macro=DEFAULT_MACRO, read_only=False,
                 rst=None):
        if not isinstance(instance, str) or not instance:
            raise ValueError("instance must be a non-empty string")
        if macro not in MACROS:
            raise ValueError(f"unknown sky130 SRAM macro {macro!r}")
        depth, width, addr_width = MACROS[macro]
        if width != WIDTH:
            raise ValueError(f"macro {macro} is {width}-bit, expected {WIDTH}")
        macro_bytes = depth * (width // 8)
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            raise ValueError("size must be a positive number of bytes")
        if size % macro_bytes:
            raise ValueError(
                f"size {size} is not a multiple of macro capacity {macro_bytes}")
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
            "addr_width": addr_width, "bytes": macro_bytes,
        }

        if banks == 1:
            bank_names = [instance]
        else:
            bank_names = [f"{instance}_bank{index}" for index in range(banks)]
        self.bank_names = bank_names
        self.banks = [
            Sky130MacroBank(name, macro, addr_width, WIDTH)
            for name in bank_names
        ]

        # ---- bus request / response FSM (mirrors litex_tapeout/ip/ihp_sram.py) ----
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

        # Read-data mux: one macro output per bank, selected by the delayed
        # bank index.
        if banks == 1:
            muxed_dout = self.banks[0].dout0
        else:
            muxed_dout = Signal(WIDTH, name=f"{instance}_muxed_dout")
            self.comb += muxed_dout.eq(
                Array([bank.dout0 for bank in self.banks])[read_bank])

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

        # ---- per-bank address decode and macro pins -----------------------
        for index, bank in enumerate(self.banks):
            if banks == 1:
                hit = Constant(1)
            else:
                hit = (self.bus.adr[addr_width:addr_width + bank_bits] == index)
            selected = request & hit
            self.comb += [
                bank.csb0.eq(~selected),
                bank.addr0.eq(self.bus.adr[:addr_width]),
            ]
            if read_only:
                # Tied off so the macro can never write.
                self.comb += [
                    bank.web0.eq(1),
                    bank.wmask0.eq(0),
                    bank.din0.eq(0),
                ]
            else:
                self.comb += [
                    bank.web0.eq(~(selected & self.bus.we)),
                    bank.wmask0.eq(self.bus.sel),
                    bank.din0.eq(self.bus.dat_w),
                ]

            self._add_macro(bank)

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

    def _add_macro(self, bank):
        """Instantiate one hard macro.  Tests replace this with a model hook."""
        self.specials += Instance(
            bank.macro,
            name=bank.name,
            i_clk0=ClockSignal("sys"),
            i_csb0=bank.csb0,
            i_web0=bank.web0,
            i_wmask0=bank.wmask0,
            i_addr0=bank.addr0,
            i_din0=bank.din0,
            o_dout0=bank.dout0,
            # Port 1 is unused: deselect it, hold its clock low and address 0.
            i_clk1=Constant(0),
            i_csb1=Constant(1),
            i_addr1=Constant(0, bank.addr_width),
            o_dout1=bank.dout1,
        )


def blackbox_verilog(macros=()):
    """Synthesis stubs for the given macro names (default: all of them).

    Power pins (``vccd1``/``vssd1``) are LEF-only and stay implicit, matching
    :func:`litex_tapeout.ip.ihp_sram.blackbox_verilog`.
    """
    names = list(macros) if macros else list(MACROS)
    chunks = []
    for macro in names:
        if macro not in MACROS:
            raise ValueError(f"unknown sky130 SRAM macro {macro!r}")
        depth, width, addr_width = MACROS[macro]
        ports = [
            ("input", "clk0", 1),
            ("input", "csb0", 1),
            ("input", "web0", 1),
            ("input", "wmask0", width // 8),
            ("input", "addr0", addr_width),
            ("input", "din0", width),
            ("output", "dout0", width),
            ("input", "clk1", 1),
            ("input", "csb1", 1),
            ("input", "addr1", addr_width),
            ("output", "dout1", width),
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


def macro_views(macro):
    """Relative view paths for one sky130 SRAM macro.

    Keys follow the repository's canonical integration-view names accepted by
    :func:`litex_tapeout.ip.steps.emit_librelane` (``lef``, ``gds``,
    ``liberty``, ``verilog_blackbox``).  Paths are relative to the sky130A
    PDK root and all live under ``libs.ref/sky130_sram_macros/``.  The macro
    ships a single TT 1.8 V 25 C Liberty corner
    (``<macro>_TT_1p8V_25C.lib``).
    """
    if macro not in MACROS:
        raise ValueError(f"unknown sky130 SRAM macro {macro!r}")
    return {
        "lef": f"{_LIBRARY}/lef/{macro}.lef",
        "gds": f"{_LIBRARY}/gds/{macro}.gds",
        "liberty": f"{_LIBRARY}/lib/{macro}_TT_1p8V_25C.lib",
        "verilog_blackbox": f"{_LIBRARY}/verilog/{macro}.v",
    }
