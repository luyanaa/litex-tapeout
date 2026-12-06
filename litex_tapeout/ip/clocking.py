#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

from migen import Constant, If, Instance, Module, Signal
from migen.fhdl.decorators import ModuleTransformer
from migen.fhdl.specials import Special, SPECIAL_INPUT, SPECIAL_OUTPUT
from migen.fhdl.structure import wrap
from migen.fhdl.tools import list_targets, rename_clock_domain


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


class AcknowledgedClockGate(Module):
    def __init__(self, clk, request, output):
        self.enabled = Signal(name="clock_gate_enabled")
        self.enabled.attr.update({"keep", "no_scan",
                                  ("dft_exclude_reason", "clock_gate")})
        # Expose the actual low-phase latch, not a delayed copy of its request.
        self.specials += [
            Instance("sg13cmos5l_dllrq_1", i_D=request, i_GATE_N=clk,
                     i_RESET_B=Constant(1), o_Q=self.enabled,
                     attr={"dont_touch", "no_scan"}),
            Instance("sg13cmos5l_and2_1", i_A=clk, i_B=self.enabled,
                     o_X=output, attr={"dont_touch"}),
        ]


class ScanClockSwitch(Module):
    RUN, STOP, SCAN, STOP_SCAN, RESET, RELEASE = range(6)

    def __init__(self, sys_clk, bist_clk, scan_clk, scan_gate_active,
                 sys_reset, bist_reset):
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
            gate = AcknowledgedClockGate(clk, enable, gated)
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
                "sg13cmos5l_or2_1", name=name + "_scan_clock_join",
                i_A=gated, i_B=scan_clk, o_X=output, attr={"dont_touch"})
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
