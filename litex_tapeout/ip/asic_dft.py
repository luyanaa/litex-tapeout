"""The SoC side of test access: ports, and a check against the stitched result.

Difetto exports a scan architecture manifest and an endpoint contract; it does
not know LiteX. This module is the other half, and it deliberately stops short of
being a test controller:

* it reserves the ports and the clocks the SoC has to expose (``ASICDftEndpoint``),
* it holds the CPU and reports test mode (``cpu_hold``),
* and it checks the manifest the flow actually produced against what was
  reserved (``check_budget``).

The two-phase order matters. LiteX builds the RTL before placement knows how many
chains there are, so the SoC can only reserve an upper bound; the manifest is
produced later by stitching. What must *not* happen is the SoC quietly growing a
test interface that the netlist does not have, or stitching producing more chains
than the ports can carry -- both are errors here, not surprises at the tester.

Scan-in and scan-out are left undriven on purpose: the chain they belong to does
not exist until DFT insertion, and connecting them to anything in RTL would make
the scan path look like functional logic to synthesis.
"""

from migen import Module, Signal

from litex_tapeout.ip.asic_jtag import (
    ASICJTAGEndpoint,
    ASICJTAGTAP,
    IR_ANALOG_TEST,
    IR_BYPASS,
    IR_DMI,
    IR_DTMCS,
    IR_EXTEST,
    IR_IDCODE,
    IR_INTERNAL_SCAN,
    IR_LITEX_STREAM,
    IR_MBIST_CONTROL,
    IR_MBIST_STATUS,
    IR_SAMPLE_PRELOAD,
    IR_SCAN_CONFIG,
    IR_TEST_CONTROL,
    IR_WIDTH,
    TapInstructionRegister,
    add_asic_jtagbone,
    make_idcode,
)
from litex_tapeout.ip.test_access import (
    JtagDRRouter,
    JtagDataRegister,
    JtagInstructionRegister,
    MODE_ANALOG,
    MODE_COUNT,
    MODE_IDLE,
    MODE_LOADER,
    MODE_MBIST,
    MODE_SCAN,
    TestControlCDC,
    TestModeController,
    TestRequest,
    TestStatus,
    TestStatusCDC,
    TestStatusCSR,
)

__all__ = [
    "ASICDftEndpoint",
    "ASICJTAGEndpoint",
    "ASICJTAGTAP",
    "IR_ANALOG_TEST",
    "IR_BYPASS",
    "IR_DMI",
    "IR_DTMCS",
    "IR_EXTEST",
    "IR_IDCODE",
    "IR_INTERNAL_SCAN",
    "IR_LITEX_STREAM",
    "IR_MBIST_CONTROL",
    "IR_MBIST_STATUS",
    "IR_SAMPLE_PRELOAD",
    "IR_SCAN_CONFIG",
    "IR_TEST_CONTROL",
    "IR_WIDTH",
    "BudgetError",
    "JtagDRRouter",
    "JtagDataRegister",
    "JtagInstructionRegister",
    "MODE_ANALOG",
    "MODE_COUNT",
    "MODE_IDLE",
    "MODE_LOADER",
    "MODE_MBIST",
    "MODE_SCAN",
    "TestControlCDC",
    "TestModeController",
    "TestRequest",
    "TestStatus",
    "TestStatusCDC",
    "TestStatusCSR",
    "add_asic_dft",
    "budget_from",
    "check_budget",
]


class BudgetError(ValueError):
    """A stitched scan architecture that does not fit the reserved hardware."""


def budget_from(chains, clock_domains=("sys",), shift_clock="scan_clk",
                bank_selected=False):
    """What the SoC reserves, before anyone knows the final chains.

    Deliberately the same shape as ``scan_arch.Architecture.budget()`` for the
    fields both can know, so the two can be compared without a translation table
    that could disagree with itself.
    """

    if chains < 1:
        raise BudgetError(f"a test endpoint needs at least one chain, got {chains}")
    return {
        "chains": chains,
        "scan_in_pins": chains,
        "scan_out_pins": chains,
        "clock_domains": sorted(clock_domains),
        "shift_clocks": [shift_clock],
        "longest_chain": None,
        "cells": None,
        "bank_selected": bank_selected,
    }


def check_budget(budget, manifest):
    """Refuse a manifest that the reserved hardware cannot carry.

    ``budget`` is :func:`budget_from` (or a manifest's ``budget()``, which has the
    same keys), ``manifest`` is the stitched architecture's budget. Overflowing
    the reserved pins is the failure this exists for: it means the SoC that was
    synthesised cannot reach every chain, so some of the design is untestable and
    re-running the flow with the same numbers would not fix it.

    ``shift_clocks`` is compared too, not just the pin count.  A manifest whose
    chains are shifted by a clock the SoC never routed is exactly as unreachable
    as a chain without a pin, and checking only pins would let it through.
    """

    problems = []
    for key, what in (("scan_in_pins", "scan-in"), ("scan_out_pins", "scan-out")):
        reserved, needed = budget.get(key) or 0, manifest.get(key) or 0
        if needed > reserved:
            problems.append(
                f"{needed} {what} pins are needed but {reserved} were reserved")
    reserved_domains = set(budget.get("clock_domains") or ())
    needed_domains = set(manifest.get("clock_domains") or ())
    if not needed_domains <= reserved_domains:
        extra = ", ".join(sorted(needed_domains - reserved_domains))
        problems.append(
            f"the stitched chains use clock domains the SoC did not reserve: {extra}")
    reserved_shift = set(budget.get("shift_clocks") or ())
    needed_shift = set(manifest.get("shift_clocks") or ())
    if not needed_shift <= reserved_shift:
        extra = ", ".join(sorted(needed_shift - reserved_shift))
        problems.append(
            f"the stitched chains are shifted by clocks the SoC did not route: {extra}")
    if budget.get("bank_selected") is False and manifest.get("bank_selected"):
        problems.append("the stitched architecture is bank-selected but the SoC "
                        "reserved parallel scan")
    if problems:
        raise BudgetError(
            "the scan architecture does not fit the reserved test interface: "
            + "; ".join(problems)
            + " -- the SoC has to be rebuilt with the larger budget, or the "
            "stitching has to respect it")
    return True


class ASICDftEndpoint(Module):
    """The ports one test access endpoint exposes, plus a CPU hold.

    No CSR and no dependence on the CPU: manufacturing test has to work on a die
    whose firmware never booted, so the control comes from pins only.

    The reset policy is deliberately split.  ``test_mode`` holds the CPU still
    (``cpu_hold``); ``test_reset`` is a *scan-chain* reset and is exported as
    ``scan_reset``.  Tying ``test_reset`` into the CPU hold would be harmless only
    if the CPU hold never reached a scanned flop's asynchronous reset -- and it
    usually does.  In that case, holding the reset through a shift would clear
    every flop being shifted, so ``scan_reset`` is kept separate and is the only
    signal DFT insertion may connect to the scan reset tree.

    All pin inputs are asynchronous to the SoC, so they are synchronised here
    before they drive anything combinational.
    """

    def __init__(self, chains=1, scan_clk="scan_clk"):
        if chains < 1:
            raise BudgetError(f"an endpoint needs at least one chain, got {chains}")
        self.chains = chains

        self.test_mode = Signal(name="test_mode")
        self.scan_enable = Signal(name="scan_enable")
        self.scan_capture = Signal(name="scan_capture")
        self.test_reset = Signal(name="test_reset")
        self.scan_clk = Signal(name=scan_clk)
        self.scan_in = [Signal(name=f"scan_in_{index}") for index in range(chains)]
        self.scan_out = [Signal(name=f"scan_out_{index}") for index in range(chains)]

        #: high while the design is not allowed to execute: asserted in test mode
        self.cpu_hold = Signal(name="dft_cpu_hold")
        #: the only reset DFT insertion may connect to the scan chain reset tree
        self.scan_reset = Signal(name="dft_scan_reset")
        #: ATE-controlled capture window synchronised from the scan_capture pad
        self.capture_request = Signal(name="dft_scan_capture")
        #: test mode after synchronisation, for the MBIST/test-session logic
        self.test_mode_sync = Signal(name="dft_test_mode_sync")

        # these ports are connected by DFT insertion, not by RTL, so synthesis
        # must be told to keep them; without this an unused scan_in disappears
        # and the stitched netlist ends up with a chain nothing can drive
        for signal in ([self.test_mode, self.scan_enable, self.scan_capture,
                        self.test_reset, self.scan_clk] + self.scan_in
                       + self.scan_out):
            signal.attr.add("keep")
        self.scan_reset.attr.add("keep")
        self.capture_request.attr.add("keep")

        # two flops on each asynchronous pin, marked so synthesis and PnR keep
        # them together and STA does not treat them as ordinary logic
        meta = {}
        for name, source in (("test_mode", self.test_mode),
                             ("test_reset", self.test_reset),
                             ("scan_enable", self.scan_enable),
                             ("scan_capture", self.scan_capture)):
            stages = [Signal(name=f"dft_{name}_meta")]
            stages += [Signal(name=f"dft_{name}_sync")]
            for signal in stages:
                signal.attr.add("async_reg")
                signal.attr.add("keep")
            self.sync += [stages[0].eq(source), stages[1].eq(stages[0])]
            meta[name] = stages[-1]
        self.comb += [
            self.test_mode_sync.eq(meta["test_mode"]),
            self.scan_reset.eq(meta["test_reset"]),
            # The CPU is held by test mode, not by test_reset.  A scan reset
            # must be assertable and releasable without changing cpu_hold.
            self.cpu_hold.eq(meta["test_mode"]),
        ]
        self.scan_enable_sync = meta["scan_enable"]
        # Capture is an ATE-controlled level, not a one-cycle sys pulse.
        # The tester owns scan_clk; it asserts scan_capture while supplying
        # exactly one complete scan-clock pulse and deasserts it before the
        # next shift phase.  Generating a 20 ns request in sys and trying to
        # cover a 40 ns scan clock half-cycle was not a valid physical
        # contract (it could miss the edge or produce a runt pulse).
        self.comb += self.capture_request.eq(meta["scan_capture"])

        # ``scan_out`` is a scan-insertion point: the stitched chain's last Q
        # is what really drives it, and that connection only exists after DFT
        # insertion.  Until then the net has no driver at all, which is not a
        # cosmetic problem -- the pad would be floating on a bare die and
        # LibreLane's Yosys synth check rejects the netlist outright.
        #
        # Park it on a sys-domain register that reads zero.  Difetto's
        # ``topological_chain``/``Chain`` steps call ``module.connect(sink,
        # last)``, which overwrites the existing connection on the sink wire,
        # so the stitched chain takes over this driver and the parking flop
        # becomes an ordinary scannable element.
        #
        # A constant tie-off would be simpler and wrong: ``opt_clean`` folds a
        # constant through the ``scan_out = dft_scan_out_N`` alias before
        # insertion runs, the pad ends up hard-wired to zero, and the chain's
        # sink connection is left driving a wire nothing reads.
        self.sync += [out.eq(0) for out in self.scan_out]

    def ports(self):
        """The signals the SoC top level has to expose."""

        return ([self.test_mode, self.scan_enable, self.scan_capture,
                 self.test_reset, self.scan_clk]
                + self.scan_in + self.scan_out)

    def budget(self, clock_domains=("sys",), shift_clock="scan_clk",
               bank_selected=False):
        return budget_from(self.chains, clock_domains=clock_domains,
                           shift_clock=shift_clock,
                           bank_selected=bank_selected)


def add_asic_dft(soc, chains=1, clock_domains=("sys",), shift_clock="scan_clk",
                 bank_selected=False):
    """Attach a test access endpoint to ``soc`` and return it.

    Returns the endpoint, whose ``ports()`` the caller has to export at the top
    level (the SoC builder decides how ports are declared; this module does not
    guess at a platform). ``endpoint.budget()`` is what to record for the second
    phase, and :func:`check_budget` compares it with the manifest the flow
    produces.
    """

    endpoint = ASICDftEndpoint(chains=chains, scan_clk=shift_clock)
    endpoint.reserved = endpoint.budget(clock_domains=clock_domains,
                                        shift_clock=shift_clock,
                                        bank_selected=bank_selected)
    soc.submodules.dft = endpoint
    return endpoint
