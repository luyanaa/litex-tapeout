"""The SoC side of test access: ports it reserves, and the check against stitching.

Section 17 of docs/dft_integration.md splits digital DFR three ways; this is the
LiteX end of it. Two things can go wrong quietly here and both are tested:

* a scan port that synthesis removes because nothing in the RTL drives it, which
  leaves a stitched chain with nothing to drive it;
* a SoC that reserved two chains while stitching produced four, which makes part
  of the design untestable without anything failing.
"""

from migen import Module, run_simulation
from migen.fhdl import verilog

from litex_tapeout.ip.asic_dft import (ASICDftEndpoint, BudgetError, add_asic_dft,
                                       budget_from, check_budget)


def test_the_endpoint_exposes_every_port_a_tester_needs():
    endpoint = ASICDftEndpoint(chains=3)
    source = str(verilog.convert(endpoint, ios={signal for signal in endpoint.ports()}))
    for name in ("test_mode", "scan_enable", "scan_capture", "test_reset",
                 "scan_in_0", "scan_in_1", "scan_in_2",
                 "scan_out_0", "scan_out_1", "scan_out_2"):
        assert name in source, name
    assert "scan_clk" not in source, "the chain shifts on sys_clk"
    assert "dft_cpu_hold" in source


def test_the_scan_ports_are_kept_from_synthesis():
    # the chain they belong to does not exist in RTL, so nothing drives them
    endpoint = ASICDftEndpoint(chains=2)
    for signal in endpoint.ports():
        assert "keep" in signal.attr, signal


def test_scan_out_is_driven_before_scan_insertion():
    """``scan_out`` is a scan-insertion point, not an undriven pad.

    The stitched chain's last Q is what really drives it, and that connection
    only exists after DFT insertion.  Until then the net must still have a
    driver: an undriven net makes the pad float on a bare die, and LibreLane's
    ``Checker.YosysSynthChecks`` refuses the netlist outright.

    The driver has to be a register, not a constant.  ``opt_clean`` folds a
    constant through the ``scan_out = dft_scan_out_N`` alias before insertion
    runs, so the pad would be hard-wired to zero and Difetto's
    ``module.connect(sink, last)`` would end up driving a wire nothing reads.
    """
    endpoint = ASICDftEndpoint(chains=2)
    source = str(verilog.convert(endpoint, ios={signal for signal in endpoint.ports()}))
    for index in range(2):
        name = f"scan_out_{index}"
        assert f"{name} <=" in source, (
            f"{name} has no driver; scan insertion would leave the pad floating")
    # and it is not a constant tie-off
    assert "assign scan_out_0 = 1'b0" not in source


def test_scan_out_parking_register_reads_zero():
    endpoint = ASICDftEndpoint(chains=1)
    seen = []

    def generator():
        yield
        yield endpoint.scan_in[0].eq(1)
        yield
        seen.append((yield endpoint.scan_out[0]))
        yield
        seen.append((yield endpoint.scan_out[0]))

    run_simulation(endpoint, generator())
    assert seen == [0, 0]


def test_the_cpu_is_held_while_the_design_is_in_test_mode():
    endpoint = ASICDftEndpoint(chains=1)
    seen = []

    def generator():
        yield
        for test_mode, test_reset in ((0, 0), (1, 0), (1, 1), (0, 1), (0, 0)):
            yield endpoint.test_mode.eq(test_mode)
            yield endpoint.test_reset.eq(test_reset)
            # two synchroniser stages, plus the cycle the sampling flop needs
            for _ in range(3):
                yield
            seen.append((test_mode, test_reset, (yield endpoint.cpu_hold),
                         (yield endpoint.scan_reset)))

    run_simulation(endpoint, generator())
    # test_mode holds the core; test_reset alone does not, because it is a
    # scan-chain reset and may be connected to the scanned flops' async reset
    assert seen == [(0, 0, 0, 0), (1, 0, 1, 0), (1, 1, 1, 1),
                    (0, 1, 0, 1), (0, 0, 0, 0)]


def test_a_scan_capture_pad_is_an_ate_controlled_level():
    endpoint = ASICDftEndpoint(chains=1)
    seen = []

    def generator():
        for cycle in range(12):
            yield endpoint.scan_capture.eq(1 if cycle >= 3 else 0)
            yield
            seen.append((yield endpoint.capture_request))

    run_simulation(endpoint, generator())
    # The pad is synchronised but not edge-converted into a sys-cycle pulse.
    # The ATE owns sys_clk and must supply the capture edge(s) while this
    # level is asserted.
    assert seen[0] == 0
    assert seen[-1] == 1
    assert all(value == 1 for value in seen[5:]), seen


def test_a_shift_clock_the_soc_did_not_route_is_refused():
    budget = budget_from(2, clock_domains=("sys",), shift_clock="sys_clk")
    assert check_budget(budget, dict(budget, shift_clocks=["sys_clk"])) is True
    try:
        check_budget(budget, dict(budget, shift_clocks=["sys_clk", "jtag_clk"]))
    except BudgetError as error:
        assert "did not route: jtag_clk" in str(error)
    else:
        raise AssertionError("an unrouted shift clock was accepted")


def test_the_endpoint_needs_at_least_one_chain():
    try:
        ASICDftEndpoint(chains=0)
    except BudgetError as error:
        assert "at least one chain" in str(error)
    else:
        raise AssertionError("a zero-chain endpoint was accepted")


def test_the_reserved_budget_has_the_shape_the_manifest_has():
    budget = budget_from(4, clock_domains=("sys", "usb"), shift_clock="sys_clk")
    assert set(budget) == {
        "chains", "scan_in_pins", "scan_out_pins", "clock_domains",
        "shift_clocks", "longest_chain", "cells", "bank_selected"}
    assert budget["scan_in_pins"] == budget["scan_out_pins"] == 4
    assert budget["clock_domains"] == ["sys", "usb"]
    assert budget["shift_clocks"] == ["sys_clk"]
    # a reserved budget cannot know these; they come from stitching
    assert budget["longest_chain"] is None and budget["cells"] is None


def test_a_manifest_that_needs_more_pins_than_reserved_is_refused():
    budget = budget_from(2)
    try:
        check_budget(budget, dict(budget, scan_in_pins=3, scan_out_pins=3))
    except BudgetError as error:
        assert "3 scan-in pins are needed but 2 were reserved" in str(error)
    else:
        raise AssertionError("three chains fitted a two-chain reservation")


def test_a_clock_domain_that_was_not_reserved_is_refused():
    budget = budget_from(2, clock_domains=("sys",))
    try:
        check_budget(budget, dict(budget, clock_domains=["sys", "usb"]))
    except BudgetError as error:
        assert "did not reserve: usb" in str(error)
    else:
        raise AssertionError("an unreserved clock domain was accepted")


def test_bank_selection_cannot_appear_after_the_fact():
    budget = budget_from(2, bank_selected=False)
    try:
        check_budget(budget, dict(budget, bank_selected=True))
    except BudgetError as error:
        assert "bank-selected" in str(error)
    else:
        raise AssertionError("a bank-selected architecture fitted a parallel "
                             "reservation")


def test_a_budget_that_fits_is_accepted():
    budget = budget_from(4, clock_domains=("sys",))
    assert check_budget(budget, budget) is True
    # stitching may use fewer chains than were reserved: that is what a budget is
    assert check_budget(budget, dict(budget, chains=2, scan_in_pins=2,
                                     scan_out_pins=2)) is True


def test_add_asic_dft_attaches_the_endpoint_and_records_the_budget():
    class Soc(Module):
        pass

    soc = Soc()
    endpoint = add_asic_dft(soc, chains=4, clock_domains=("sys",))
    assert ("dft", endpoint) in soc._submodules
    assert endpoint.chains == 4
    assert endpoint.reserved["scan_in_pins"] == 4
    assert endpoint.reserved["clock_domains"] == ["sys"]
