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


def recorded_run(digital, island, tstop, **kwargs):
    """run(), but keep the segments on the island for later inspection."""
    import litex_tapeout.sim.cosim as cosim
    segments = []
    original = cosim.Island.advance

    def advance(self, end, levels):
        segment = original(self, end, levels)
        segments.append(segment)
        return segment
    cosim.Island.advance = advance
    try:
        trace = cosim.run(digital, island, tstop, **kwargs)
    finally:
        cosim.Island.advance = original
    island._segments = segments
    return trace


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
    # rise=0: without any edge rate the boundary would have to react instantly
    instant = BridgePin(name="en", direction="d2a", node="en", source="Ven",
                        v_high=1.2, rise=0.0)
    pins = [instant, BridgePin(name="cmp", direction="a2d", node="out", threshold=0.6)]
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


def test_a_deck_with_unrestorable_state_is_refused():
    # an inductor carries branch current, which .ic + uic cannot restore
    deck = ["* with an inductor", "Ven en 0 DC 0", "R1 en out 10k", "C1 out 0 1p",
            "L1 out 0 1u"]
    with pytest.raises(CosimError, match="cannot restore"):
        make_island(deck, PINS)
    # the caller can opt in, and then the approximation is recorded, not hidden
    island = Island(deck, PINS, tstep=1e-9, allow_state_loss=True)
    recorded_run(Digital(), island, 200e-9)
    assert island.state_restart == "ic+uic (approximate)"
    assert all(segment.state_restart.startswith("ic+uic (approximate)")
               for segment in island_history(island))
    assert "inductor" in island.state_warnings[0]


def island_history(island):
    return getattr(island, "_segments", [])


def crossing_segment(resolution, max_refinements=8):
    digital = Digital(period=100e-9, enable_after=3)
    island = Island(DECK, PINS, tstep=1e-9, resolution=resolution,
                    max_refinements=max_refinements)
    trace = run(digital, island, 600e-9)
    segment = [entry for entry in trace.segments if entry.crossings][0]
    return island, segment, digital


def test_the_crossing_error_is_measured_and_within_the_resolution():
    island, segment, digital = crossing_segment(1e-10)
    error = segment.crossing_error_s["cmp"]
    assert 0 <= error <= island.resolution
    assert segment.state_restart == "ic+uic"
    # never before the digital enable, and the bracket is the committed time
    assert segment.end >= digital.edges[2]
    assert segment.crossings["cmp"] == segment.end

    # the same scenario at a finer target lands within the coarse resolution:
    # that is a convergence check, not a promise about the model
    fine_island, fine_segment, _ = crossing_segment(1e-11, max_refinements=14)
    assert fine_segment.crossing_error_s["cmp"] <= fine_island.resolution
    assert abs(fine_segment.end - segment.end) <= island.resolution


def test_a_truncated_segment_keeps_the_edge_rate():
    # a 50 ns edge sampled by 10 ns segments must arrive over five segments, not
    # compress into whichever segment happens to end early
    slow = BridgePin(name="en", direction="d2a", node="en", source="Ven",
                     v_high=1.0, rise=50e-9)
    pins = [slow, BridgePin(name="cmp", direction="a2d", node="out", threshold=2.0,
                            hysteresis=0.0)]
    deck = ["* slow edge", "Ven en 0 DC 0", "R1 en out 1", "C1 out 0 1f"]
    island = Island(deck, pins, tstep=1e-9, allow_state_loss=True)
    voltages = []
    for _ in range(6):
        island.advance(island.time + 10e-9, {"en": 1})
        voltages.append(island.d2a_volts["en"])
    # 0.2 of the swing per 10 ns segment, so the edge is never shortened
    assert voltages[:5] == pytest.approx([0.2, 0.4, 0.6, 0.8, 1.0], abs=1e-6)
    assert voltages[-1] == pytest.approx(1.0)
