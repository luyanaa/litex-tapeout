"""C1: a digital trace replayed into the analog island."""

import math

import pytest

from litex_tapeout.sim.ngspice import available
from litex_tapeout.sim.replay import (
    DigitalDriver,
    ReplayError,
    crossing,
    final,
    replay,
    value_at,
)

pytestmark = pytest.mark.skipif(not available(), reason="libngspice is not installed")

DECK = [
    "* bandgap vref reference kickback",
    "Vtrim trim 0 DC 0",
    "R1 trim vref 10k",
    "C1 vref 0 1p",
    ".tran 1n 2u",
    ".end",
]

DRIVER = DigitalDriver(pin="trim", source="Vtrim", node="trim", v_low=0.0, v_high=1.2,
                       rise=1e-9)


def test_trace_becomes_a_pwl_source_and_measurements_are_extracted():
    outcome = replay(DECK, [DRIVER], {"trim": [(0.0, 0), (500e-9, 1)]},
                     measurements={
                         "vref_final": final("v(vref)"),
                         "vref_before_edge": value_at(490e-9, "v(vref)"),
                         "half": crossing(0.6, "v(vref)"),
                     })
    assert "PWL(" in outcome.sources["trim"]
    assert outcome.measurements["vref_final"] == pytest.approx(1.2, abs=1e-6)
    # still 0 V just before the edge (the ramp starts rise time earlier, 499 ns);
    # a driver that was never applied would also read 0 there, which is why both
    # the pre-edge value and the settled value are asserted.
    assert outcome.measurements["vref_before_edge"] == pytest.approx(0.0, abs=1e-6)
    # tau = 10k * 1p = 10 ns; the node charges towards 1.2 V, so it crosses the
    # 0.6 V half point at ln(2) * tau after the edge. The tolerance covers the
    # finite edge rate and the 1 ns solver grid, both of which shift the crossing
    # by about one nanosecond.
    expected = 500e-9 + math.log(2) * 10e-9
    assert outcome.measurements["half"] == pytest.approx(expected, rel=1e-2)
    assert outcome.report()["measurements"]["vref_final"] == pytest.approx(1.2, abs=1e-6)


def test_multi_edge_trace_keeps_order():
    outcome = replay(DECK, [DRIVER], {"trim": [(0.0, 0), (200e-9, 1), (400e-9, 0)]},
                     measurements={"vref_final": final("v(vref)")})
    # 200 ns high is 20 tau, so the node settles to 1.2 V and then decays back
    assert outcome.measurements["vref_final"] == pytest.approx(0.0, abs=1e-3)


def test_driver_without_a_deck_source_is_an_error():
    driver = DigitalDriver(pin="trim", source="Vmissing", node="trim")
    with pytest.raises(ReplayError, match="no source instance"):
        replay(DECK, [driver], {"trim": [(0.0, 1)]}, measurements={"v": final("v(vref)")})


def test_trace_for_an_undeclared_pin_is_an_error():
    with pytest.raises(ReplayError, match="no driver"):
        replay(DECK, [DRIVER], {"trim": [(0.0, 1)], "extra": [(0.0, 1)]},
               measurements={"v": final("v(vref)")})


def test_non_monotonic_trace_is_an_error():
    with pytest.raises(ReplayError, match="strictly increasing"):
        replay(DECK, [DRIVER], {"trim": [(100e-9, 1), (50e-9, 0)]},
               measurements={"v": final("v(vref)")})


def test_replay_needs_something_to_measure_or_record():
    with pytest.raises(ReplayError, match="at least one vector"):
        replay(DECK, [DRIVER], {"trim": [(0.0, 1)]})


def test_crossing_that_never_happens_is_an_error():
    with pytest.raises(ReplayError, match="never crosses"):
        replay(DECK, [DRIVER], {"trim": [(0.0, 0)]},
               measurements={"v": crossing(0.6, "v(vref)")})
