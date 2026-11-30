"""C2/C3: conservative co-simulation of an analog island against a digital model."""

import math

import pytest

from litex_tapeout.sim.cosim import (
    BridgePin,
    CosimConvergenceError,
    CosimError,
    Island,
    run,
)
from litex_tapeout.sim.ngspice import available

pytestmark = pytest.mark.skipif(not available(), reason="libngspice is not installed")

TAU = 10e-9  # 10 k * 1 p

DECK = [
    "* comparator on the bandgap reference",
    "Ven en 0 DC 0",
    "R1 en out 10k",
    "C1 out 0 1p",
]

PINS = [
    BridgePin(name="en", direction="d2a", node="en", source="Ven", v_high=1.2, rise=1e-10),
    BridgePin(name="cmp", direction="a2d", node="out", threshold=0.6, hysteresis=0.02),
]


class Digital:
    """A digital model that enables the block after three clock edges."""

    def __init__(self, period=100e-9, enable_after=3):
        self.period = period
        self.enable_after = enable_after
        self.time = 0.0
        self.edges = []
        self.level = 0
        self.analog_seen = []

    def outputs(self):
        return {"en": self.level}

    def next_event(self):
        return self.time + self.period

    def advance_to(self, time, analog):
        self.time = time
        self.edges.append(time)
        self.analog_seen.append((time, dict(analog)))
        if len(self.edges) == self.enable_after:
            self.level = 1


def make_island(deck=DECK, pins=PINS, *, tstep=1e-9):
    return Island(deck, pins, tstep=tstep)


def test_threshold_crossing_stops_the_analog_side_at_the_event():
    digital = Digital(period=100e-9, enable_after=3)
    island = make_island()
    trace = run(digital, island, 600e-9)

    enable_time = digital.edges[2]
    assert enable_time == pytest.approx(300e-9)
    events = trace.events("cmp")
    assert len(events) == 1
    _, when, level = events[0]
    assert level == 1
    # out charges towards 1.2 V with tau = 10 ns, crossing 0.6 V at ln(2) * tau
    expected = enable_time + math.log(2) * TAU
    assert when == pytest.approx(expected, abs=2e-9)
    assert island.levels["cmp"] == 1


def test_digital_side_only_ever_sees_committed_analog_time():
    digital = Digital()
    island = make_island()
    trace = run(digital, island, 500e-9)
    committed = [segment.end for segment in trace.segments]
    assert committed == digital.edges
    assert committed == sorted(committed)
    assert all(segment.end > segment.start for segment in trace.segments)
    # the crossing segment is the coarse one refined down to the event
    refined = [segment for segment in trace.segments if segment.refinements]
    assert refined and refined[0].refinements >= 1


def test_state_is_committed_and_reused_between_segments():
    island = make_island()
    run(Digital(), island, 300e-9)
    assert island.state is not None
    assert "out" in island.state
    assert list(island.state.values()) == pytest.approx([0.0] * len(island.state), abs=1e-9)
    second = island.advance(island.time + 100e-9, {"en": 1})
    assert second.restarted_from_state is True


def test_zero_delay_feedback_is_refused():
    # no capacitance: a d2a change moves the a2d node within the same instant
    deck = ["* direct", "Ven en 0 DC 0", "R1 en out 1"]
    pins = [PINS[0], BridgePin(name="cmp", direction="a2d", node="out", threshold=0.6)]
    digital = Digital(period=100e-9, enable_after=1)
    island = make_island(deck, pins)
    with pytest.raises(CosimConvergenceError, match="no delay"):
        run(digital, island, 300e-9)


def test_time_must_move_forward():
    island = make_island()
    run(Digital(), island, 100e-9)
    with pytest.raises(CosimError, match="must move forward"):
        island.advance(island.time, {"en": 0})
    with pytest.raises(CosimError, match="not after"):
        run(Digital(), island, 0.0)


def test_declarations_are_validated():
    with pytest.raises(CosimError, match="direction must be"):
        BridgePin(name="x", direction="sideways", node="x")
    with pytest.raises(CosimError, match="needs the deck source"):
        BridgePin(name="x", direction="d2a", node="x")
    with pytest.raises(CosimError, match="v_high must exceed"):
        BridgePin(name="x", direction="a2d", node="x", v_low=1.2, v_high=1.2)
    with pytest.raises(CosimError, match="declared twice"):
        Island(DECK, [PINS[0], PINS[0], PINS[1]], tstep=1e-9)
    with pytest.raises(CosimError, match="without an a2d pin"):
        Island(DECK, [PINS[0]], tstep=1e-9)
    with pytest.raises(CosimError, match="empty deck"):
        Island([], PINS, tstep=1e-9)
