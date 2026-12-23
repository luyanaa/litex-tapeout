#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

from migen import Constant, If, Instance, Module, Signal
from migen.fhdl.decorators import ModuleTransformer
from migen.fhdl.specials import Special, SPECIAL_INPUT, SPECIAL_OUTPUT
from migen.fhdl.structure import wrap
from migen.fhdl.tools import list_targets, rename_clock_domain

from litex_tapeout import pdk as _pdk


class ScanProtected(ModuleTransformer):
    def __init__(self, reason, domains=None, remap=None):
        self.reason = reason
        self.domains = domains
        self.remap = remap or {}

    def transform_fragment(self, module, fragment):
        for domain, statements in fragment.sync.items():
            if self.domains is None or domain in self.domains:
                for signal in list_targets(statements):
                    signal.attr.update({"no_scan", "keep",
                                        ("dft_exclude_reason", self.reason)})
        for old, new in self.remap.items():
            rename_clock_domain(fragment, old, new)


class ActivityHold(Module):
    """Keep a clock gate open for a fixed number of cycles after activity.

    The counter lives on the ungated clock, so it can close the gate again
    only after the gated block has finished what the event started.  Without
    it a byte handed to the UART would open the gate for a single cycle and the
    transmitter would stop in the middle of a frame.

    The window is a plain cycle count, so it only stays correct while it is at
    least one UART frame long; :func:`uart_wake_window` checks that instead of
    leaving it to a comment.
    """

    def __init__(self, bits=13):
        self.activity = Signal()
        self.active = Signal()
        self.count = Signal(bits, name="activity_hold_count")
        self.sync += [
            If(self.activity,
               self.count.eq(2**bits - 1),
               ).Elif(self.count != 0,
                      self.count.eq(self.count - 1),
                      )
        ]
        self.comb += self.active.eq(self.activity | (self.count != 0))


#: Bits in an 8N1 frame: start, eight data, stop.
UART_FRAME_BITS = 10


def uart_wake_window(bits, clk_freq, baudrate):
    """Check that an ``ActivityHold(bits)`` outlasts one UART frame.

    The console-UART wake is level based, not edge based: LiteX wires the
    transmit FIFO to ``uart.source`` (``tx_fifo.source.connect(self.source)``)
    and ``uart.source`` on to ``phy.sink``, so ``uart.source.valid`` is "a
    transmit byte is waiting" and it stays high for as long as any byte is
    pending -- a burst of writes cannot outrun the gate.  ``~uart_rx_sync``
    covers the receive line being low.

    What the counter has to cover is therefore the part no level signal can see:
    the byte the PHY is still shifting when the FIFO drains (one frame), and the
    high run inside a received frame (stop bit plus data, at most nine bit
    times).  One frame is the requirement, and it is checked here because the
    window is a fixed cycle count while the frame time scales with the baud
    rate: 8191 cycles cover 4341 at 115200 baud on 50 MHz (1.89x), but the same
    window is short by 15 % at 9600 baud.

    Returns ``(window_cycles, required_cycles)``.
    """
    if bits <= 0:
        raise ValueError(f"activity-hold width must be positive, got {bits}")
    if clk_freq <= 0 or baudrate <= 0:
        raise ValueError("clock frequency and baud rate must be positive")
    window = 2**bits - 1
    required = -(-UART_FRAME_BITS * int(clk_freq) // int(baudrate))
    if window < required:
        raise ValueError(
            f"activity hold of {bits} bits is {window} cycles, but a "
            f"{UART_FRAME_BITS}-bit frame at {baudrate} baud on {clk_freq} Hz is "
            f"{required} cycles; the UART clock gate would close inside the last "
            f"frame")
    return window, required


#: Processes whose clocking declaration does not live in ``pdk.PROVIDERS`` yet.
#: When the provider declares a process it is the single source of truth; this
#: table only covers a process the provider does not know yet, so the RTL does
#: not hard-code IHP cell names while the port is being staged.
_UNDECLARED_CLOCKING = {
    "sky130A": {
        "gate": {
            "cell": "sky130_fd_sc_hd__sdlclkp_2",
            "pins": {"clk": "CLK", "gate": "GATE",
                     "sce": "SCE", "gclk": "GCLK"},
        },
        "inverter": {
            "cell": "sky130_fd_sc_hd__inv_1",
            "pins": {"a": "A", "y": "Y"},
        },
    },
}

#: DFT clock-switch cells the PDK provider does not carry.  A process without
#: an entry declares no equivalent and the classes below fail loudly rather
#: than mapping a cell name from another library.
_DFT_SWITCH_CELLS = {
    "ihp-sg13cmos5l": {
        "latch": {
            "cell": "sg13cmos5l_dllrq_1",
            "pins": {"d": "D", "gate_n": "GATE_N",
                     "reset_b": "RESET_B", "q": "Q"},
        },
        "and": {
            "cell": "sg13cmos5l_and2_1",
            "pins": {"a": "A", "b": "B", "x": "X"},
        },
        "or": {
            "cell": "sg13cmos5l_or2_1",
            "pins": {"a": "A", "b": "B", "x": "X"},
        },
    },
}

_GATE_LOGICAL_PORTS = {"clk": "CLK", "gate": "GATE",
                       "sce": "SCE", "gclk": "GCLK"}


def _copy_cell(cell):
    return {"cell": cell["cell"], "pins": dict(cell["pins"])}


def _gate_pin_map(process, clocking, gate_cell):
    """Map the four logical gate roles to this process's physical pins."""
    roles = getattr(clocking, "clock_gate_roles", ())
    if roles:
        if len(roles) != len(_GATE_LOGICAL_PORTS):
            raise ValueError(
                f"{process} clock gate {gate_cell} declares "
                f"{len(roles)} pin role(s) {tuple(roles)}, but the clock "
                f"gating interface has {len(_GATE_LOGICAL_PORTS)} logical "
                f"roles {', '.join(_GATE_LOGICAL_PORTS)}")
        pins = dict(zip(_GATE_LOGICAL_PORTS, roles))
    else:
        pins = dict(_GATE_LOGICAL_PORTS)
    ports = set(clocking.clock_gate_ports)
    missing = sorted(set(pins.values()) - ports)
    if missing:
        raise ValueError(
            f"{process} clock gate {gate_cell} lacks port(s) "
            f"{', '.join(missing)}; clock gating here needs "
            f"{', '.join(pins.values())}")
    return pins


def clocking_cells(process=_pdk.DEFAULT_PROCESS):
    """Return the clocking library cells ``process`` declares.

    The gate cell, its port map and the inverter come from the PDK provider
    (:mod:`litex_tapeout.pdk`) whenever it declares the process; the table in
    this module only carries what the provider does not -- the DFT switch
    cells -- and a staging entry for a process not yet in ``pdk.PROVIDERS``.
    A process with no clock gate raises :class:`ValueError` instead of falling
    back to another library's cell.
    """
    try:
        chosen = _pdk.provider(process)
    except ValueError:
        fallback = _UNDECLARED_CLOCKING.get(process)
        if fallback is None:
            raise
        gate = _copy_cell(fallback["gate"])
        inverter = _copy_cell(fallback["inverter"])
    else:
        gate_cell = chosen.clocking.require_clock_gate(f"clocking on {process}")
        gate = {"cell": gate_cell,
                "pins": _gate_pin_map(process, chosen.clocking, gate_cell)}
        inv_cell, inv_in, inv_out = chosen.stdcell.inverter
        inverter = {"cell": inv_cell, "pins": {"a": inv_in, "y": inv_out}}
    switches = _DFT_SWITCH_CELLS.get(process)
    dft_switch = None if switches is None else {
        name: _copy_cell(cell) for name, cell in switches.items()}
    return {
        "process": process,
        "gate": gate,
        "inverter": inverter,
        "dft_switch": dft_switch,
    }


def _require_switches(klass, process, capability, cells, needed):
    switches = cells["dft_switch"]
    missing = [name for name in needed
               if not switches or name not in switches]
    if missing:
        raise ValueError(
            f"{klass}: process {process!r} declares no DFT {capability} "
            f"(missing {', '.join(missing)}); it is not available on this PDK")
    return switches


def blackbox_verilog(process=_pdk.DEFAULT_PROCESS):
    """Synthesis stubs for the library cells this module instantiates.

    A flow that reads the generated RTL without the stdcell library (Yosys
    unit tests, lint) otherwise fails in ``hierarchy`` with "module ...
    referenced ... is not part of the design".  Power pins are LEF-only and
    stay implicit, as in :func:`litex_tapeout.ip.ihp_sram.blackbox_verilog`.
    Only the gate and inverter are emitted; the DFT switch cells are not part
    of the M1 clock-gating interface.
    """
    cells = clocking_cells(process)
    gate = cells["gate"]
    inverter = cells["inverter"]
    library_cells = (
        (gate["cell"], (
            ("input", gate["pins"]["clk"]),
            ("input", gate["pins"]["gate"]),
            ("input", gate["pins"]["sce"]),
            ("output", gate["pins"]["gclk"]),
        )),
        (inverter["cell"], (
            ("input", inverter["pins"]["a"]),
            ("output", inverter["pins"]["y"]),
        )),
    )
    blocks = []
    for cell, ports in library_cells:
        names = ", ".join(port for _, port in ports)
        body = ";\n".join(f"    {direction} wire {port}"
                          for direction, port in ports)
        blocks.append(f"(* blackbox *)\nmodule {cell} ({names});\n"
                      f"{body};\nendmodule\n")
    return "\n".join(blocks)


class IntegratedClockGate(Module):
    """The process clock gate driving a gated clock domain, with a test bypass.

    The gate pins are resolved by logical role, not by hard-coded names:
    ``sce`` (``SCE`` on IHP/sky130, ``TE`` on gf180mcuD) is the scan/test
    bypass of the cell: while it is high the gate is transparent, so scan
    shift, capture and every test mode see the ungated source clock and the
    gated flops stay usable on the scan chain.  ``gate`` is the functional
    enable and has to include the reset, because a gated domain cannot release
    a synchronous reset without a clock edge.

    The instance carries ``no_scan`` only.  A ``dont_touch`` attribute in the
    Verilog is not usable in this flow: this OpenROAD build (dcf36133) throws
    ``std::stoi`` from ``link_design`` on any instance that has one, which
    aborted the ICG floorplan.  On IHP the cell does not need it -- the
    sg13cmos5l liberty marks ``sg13cmos5l_slgcp_1`` ``dont_touch`` and
    ``dont_use`` already, so placement, CTS and resizing leave the gate alone.
    """

    def __init__(self, source, gated, enable, test_enable,
                 cell=None, name="icg", process=_pdk.DEFAULT_PROCESS):
        gate = clocking_cells(process)["gate"]
        pins = gate["pins"]
        self.gclk = Signal(name=name + "_gclk")
        self.specials += Instance(cell or gate["cell"],
            **{f"i_{pins['clk']}": source.clk,
               f"i_{pins['gate']}": enable,
               f"i_{pins['sce']}": test_enable,
               f"o_{pins['gclk']}": self.gclk},
            attr={"no_scan"})
        self.comb += gated.clk.eq(self.gclk)


class AcknowledgedClockGate(Module):
    def __init__(self, clk, request, output, process=_pdk.DEFAULT_PROCESS):
        cells = clocking_cells(process)
        switches = _require_switches(
            "AcknowledgedClockGate", process, "clock-gating cells",
            cells, ("latch", "and"))
        latch = switches["latch"]
        and_cell = switches["and"]
        self.enabled = Signal(name="clock_gate_enabled")
        self.enabled.attr.update({"keep", "no_scan",
                                  ("dft_exclude_reason", "clock_gate")})
        # Expose the actual low-phase latch, not a delayed copy of its request.
        self.specials += [
            Instance(latch["cell"],
                     **{f"i_{latch['pins']['d']}": request,
                        f"i_{latch['pins']['gate_n']}": clk,
                        f"i_{latch['pins']['reset_b']}": Constant(1),
                        f"o_{latch['pins']['q']}": self.enabled},
                     attr={"dont_touch", "no_scan"}),
            Instance(and_cell["cell"],
                     **{f"i_{and_cell['pins']['a']}": clk,
                        f"i_{and_cell['pins']['b']}": self.enabled,
                        f"o_{and_cell['pins']['x']}": output},
                     attr={"dont_touch"}),
        ]


class ScanClockSwitch(Module):
    RUN, STOP, SCAN, STOP_SCAN, RESET, RELEASE = range(6)

    def __init__(self, sys_clk, bist_clk, scan_clk, scan_gate_active,
                 sys_reset, bist_reset, process=_pdk.DEFAULT_PROCESS):
        cells = clocking_cells(process)
        switches = _require_switches(
            "ScanClockSwitch", process, "clock-switch cells",
            cells, ("latch", "and", "or"))
        or_cell = switches["or"]
        self.request = Signal()
        self.ready = Signal()
        self.restored = Signal()
        self.selected = Signal(name="scan_selected")
        self.isolate = Signal(name="scan_isolate")
        self.reset_hold = Signal()
        self.sys_clk = Signal(name="scan_sys_clk")
        self.bist_clk = Signal(name="scan_bist_clk")
        self.state = Signal(3, reset=self.STOP_SCAN)
        functional = Signal()
        stopped = Signal()
        running = Signal()
        gate_states = []
        for name, clk in (("control", sys_clk), ("bist_control", bist_clk)):
            meta = Signal(name=f"{name}_clock_run_meta")
            enable = Signal(name=f"{name}_clock_run_sync")
            meta.attr.add("async_reg")
            enable.attr.add("async_reg")
            sync = getattr(self.sync, name)
            sync += [meta.eq(functional), enable.eq(meta)]
            gated = Signal(name=f"{name}_functional_clk")
            gate = AcknowledgedClockGate(clk, enable, gated, process=process)
            setattr(self.submodules, name + "_gate", gate)
            gate_meta = Signal(name=f"{name}_clock_on_meta")
            gate_sync = Signal(name=f"{name}_clock_on_sync")
            gate_meta.attr.add("async_reg")
            gate_sync.attr.add("async_reg")
            self.sync.control += [gate_meta.eq(gate.enabled),
                                  gate_sync.eq(gate_meta)]
            gate_states.append(gate_sync)
            output = self.sys_clk if name == "control" else self.bist_clk
            self.specials += Instance(
                or_cell["cell"], name=name + "_scan_clock_join",
                **{f"i_{or_cell['pins']['a']}": gated,
                   f"i_{or_cell['pins']['b']}": scan_clk,
                   f"o_{or_cell['pins']['x']}": output},
                attr={"dont_touch"})
        scan_meta = Signal(reset=1)
        scan_on = Signal(reset=1)
        reset_meta = Signal(reset=1)
        reset_pending = Signal(reset=1)
        for signal in (scan_meta, scan_on, reset_meta, reset_pending):
            signal.attr.add("async_reg")
        self.sync.control += [
            scan_meta.eq(scan_gate_active), scan_on.eq(scan_meta),
            reset_meta.eq(sys_reset | bist_reset),
            reset_pending.eq(reset_meta),
        ]
        self.comb += [
            functional.eq((self.state == self.RUN)
                          | (self.state == self.RESET)
                          | (self.state == self.RELEASE)),
            stopped.eq(~gate_states[0] & ~gate_states[1]),
            running.eq(gate_states[0] & gate_states[1]),
            self.ready.eq(self.state == self.SCAN),
            self.restored.eq(self.state == self.RUN),
            self.selected.eq((self.state == self.SCAN)
                             | (self.state == self.STOP_SCAN)),
            self.isolate.eq(self.state != self.RUN),
            self.reset_hold.eq(self.state == self.RESET),
        ]
        self.sync.control += [
            If(self.state == self.RUN,
               If(self.request, self.state.eq(self.STOP)),
               ).Elif(self.state == self.STOP,
                     If(stopped,
                        If(self.request, self.state.eq(self.SCAN))
                        .Else(self.state.eq(self.RESET))),
                     ).Elif(self.state == self.SCAN,
                           If(~self.request, self.state.eq(self.STOP_SCAN)),
                           ).Elif(self.state == self.STOP_SCAN,
                                 If(~scan_on, self.state.eq(self.RESET)),
                                 ).Elif(self.state == self.RESET,
                                       If(running, self.state.eq(self.RELEASE)),
                                       ).Elif(self.state == self.RELEASE,
                                             If(~reset_pending,
                                                self.state.eq(self.RUN))),
        ]
        for signal in (self.selected, self.isolate, self.sys_clk, self.bist_clk):
            signal.attr.add("keep")
        ScanProtected("scan_clock_switch")(self)


class ClockInverter(Special):
    """Invert a clock net.

    The generic lowering is a plain ``~`` assignment, which is what simulation
    and every RTL-level tool expect.  It is deliberately *not* what the ASIC
    toolchain uses: :class:`litex_tapeout.build.asic.ASICClockInverter`
    replaces it with a single hard inverter cell.

    Why a special exists at all
    ---------------------------
    A behavioural ``~`` on a clock net does not survive technology mapping.
    LibreLane's ABC script ends in ``&nf``, which clones the inverter once per
    sink, so a four-flop falling-edge domain comes back as five inverters on
    five different nets.  Two things then break:

    * ``create_generated_clock ... [get_nets {<name>}]`` has no single net left
      to bind to.  The constraint silently resolves to nothing and the
      falling-edge flops are unconstrained.
    * Adding ``keep`` to the net makes it worse, not better: yosys turns a
      ``keep`` wire into an ABC primary output, so the named net gets its own
      dedicated inverter with *zero* loads while the real flops are re-driven
      by the clones.  TritonCTS then null-dereferences in
      ``separateMacroRegSinks`` (``inst->getFirstOutput()->getNet()
      ->get1stSignalInput(false)`` returns ``nullptr`` for a loadless net) and
      the flow dies with SIGSEGV in clock tree synthesis.

    A hard-instantiated library cell is not visible to ABC, so exactly one
    inverter survives with every sink on one named net.
    """

    def __init__(self, clk_in, clk_out):
        Special.__init__(self)
        self.clk_in = wrap(clk_in)
        self.clk_out = wrap(clk_out)

    def iter_expressions(self):
        yield self, "clk_in", SPECIAL_INPUT
        yield self, "clk_out", SPECIAL_OUTPUT

    @staticmethod
    def lower(dr):
        return _ClockInverterImpl(dr.clk_in, dr.clk_out)


class _ClockInverterImpl(Module):
    """Simulation / generic-RTL lowering: a behavioural inversion."""

    def __init__(self, clk_in, clk_out):
        self.comb += clk_out.eq(~clk_in)
