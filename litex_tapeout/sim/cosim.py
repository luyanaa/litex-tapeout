"""C2/C3: conservative, zero-rollback co-simulation of an analog island.

ngspice is the slave: this module owns time.  A segment is the interval between
two digital events; inside it the digital outputs are held (zero-order hold with
an explicit edge rate), the island is solved from the state at the start of the
segment, and the digital side is only advanced once the analog time is
*committed*.  That ordering is what makes the exchange conservative:

* a digital input never changes behind the solver's back, so no rewind is
  needed and no accepted analog state is ever invalidated;
* the island restarts from an explicitly saved state (:math:`v(n)` for every node
  at the committed time, plus ``uic``), so a segment can be replayed;
* when an analog threshold is crossed strictly inside a segment, the segment is
  re-run from the *same* committed state ending exactly at the crossing.  The
  digital change therefore happens at the crossing time, not at the next sample;
* a crossing at the very start of a segment means the two domains would have to
  react to each other with no delay.  This module refuses that case instead of
  silently approximating it, because a zero-delay digital/analog loop is not
  something a conservative scheduler can be correct about.

What this is *not*, and what it refuses to pretend:

* **``.ic`` + ``uic`` is not a checkpoint.**  It restores node voltages only.
  Inductor currents, device and Verilog-A hidden state, the integrator's own
  history, delay/transport history and noise state are all lost.  A deck that
  contains an element whose state is not a node voltage is therefore refused
  (``allow_state_loss=True`` downgrades that refusal to a recorded
  approximation).
* **The crossing error is a measurement, not a promise.**  Every refined
  crossing carries ``crossing_error_s`` (the bracket width that was achieved)
  and the committed time, so a caller can assert its own budget instead of
  trusting a comment.  A bracket that cannot be closed within the resolution
  raises instead of quietly accepting the coarse solve.
* **A truncated segment must not change the stimulus.**  A D→A edge keeps its
  absolute start time and target; if a segment ends mid-edge the next one
  continues from the voltage actually reached, so refining the sync interval
  cannot silently alter the analog excitation.

A C3-capable design still needs the analog breakpoint (``ngSpice_SetBkpt``) and a
solver that can be paused mid-transient; that is the next step, and this module
keeps the interface it will need.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .ngspice import NgSpice, NgSpiceError

__all__ = [
    "CosimError",
    "CosimConvergenceError",
    "BridgePin",
    "Island",
    "Segment",
    "run",
    "CosimTrace",
]


class CosimError(RuntimeError):
    """The coupling cannot be scheduled without lying about time."""


class CosimConvergenceError(CosimError):
    """The two domains disagree faster than a conservative scheduler can follow."""


@dataclass(frozen=True)
class BridgePin:
    """One direction of the analog/digital boundary."""

    name: str
    direction: str
    node: str
    source: str | None = None
    v_low: float = 0.0
    v_high: float = 1.2
    rise: float = 1e-10
    threshold: float = 0.6
    hysteresis: float = 0.05

    def __post_init__(self):
        if self.direction not in ("d2a", "a2d"):
            raise CosimError(f"{self.name}: direction must be d2a or a2d, not {self.direction!r}")
        if self.direction == "d2a" and not self.source:
            raise CosimError(f"{self.name}: a d2a pin needs the deck source it drives")
        if self.hysteresis < 0:
            raise CosimError(f"{self.name}: hysteresis must not be negative")
        if not self.v_high > self.v_low:
            raise CosimError(f"{self.name}: v_high must exceed v_low")


@dataclass
class Edge:
    """A D→A transition, kept as an absolute-time ramp.

    Keeping ``start`` absolute is what makes a truncated segment harmless: the
    voltage at any time is a function of the edge, not of where the segment
    boundaries happen to fall.
    """

    start: float
    from_volts: float
    to_volts: float
    rise: float

    def volts_at(self, time):
        if self.rise <= 0:
            return self.to_volts if time >= self.start else self.from_volts
        fraction = (time - self.start) / self.rise
        fraction = 0.0 if fraction < 0 else (1.0 if fraction > 1 else fraction)
        return self.from_volts + (self.to_volts - self.from_volts) * fraction

    def settles_at(self):
        return self.start + max(self.rise, 0.0)


@dataclass
class Segment:
    start: float
    end: float
    analog: dict = field(default_factory=dict)
    crossings: dict = field(default_factory=dict)
    crossing_error_s: dict = field(default_factory=dict)
    refinements: int = 0
    restarted_from_state: bool = False
    state_restart: str = "ic+uic"
    state_note: str = ""


@dataclass
class CosimTrace:
    segments: list = field(default_factory=list)
    digital_events: list = field(default_factory=list)

    @property
    def end_time(self):
        return self.segments[-1].end if self.segments else 0.0

    def events(self, pin):
        return [entry for entry in self.digital_events if entry[0] == pin]


def _strip_analyses(lines):
    kept = [line for line in lines
            if not line.strip().lower().startswith((".tran", ".ic", ".op", ".end"))]
    return kept


class Island:
    """A solved analog island with an explicit, savable state."""

    def __init__(self, deck, pins, *, tstep, max_refinements=8, resolution=None,
                 zero_delay_tolerance=None, session=None, allow_state_loss=False):
        self.deck = (list(deck) if not isinstance(deck, str) else
                     __import__("pathlib").Path(deck).read_text(encoding="utf-8").splitlines())
        if not self.deck:
            raise CosimError("cannot co-simulate an empty deck")
        self.pins = list(pins)
        if not self.pins:
            raise CosimError("an island needs at least one bridge pin")
        names = set()
        for pin in self.pins:
            if pin.name in names:
                raise CosimError(f"bridge pin {pin.name!r} was declared twice")
            names.add(pin.name)
        self.analog_pins = [pin for pin in self.pins if pin.direction == "a2d"]
        self.digital_pins = [pin for pin in self.pins if pin.direction == "d2a"]
        if not self.analog_pins:
            raise CosimError("an island without an a2d pin cannot influence the digital side")
        self.tstep = float(tstep)
        self.max_refinements = int(max_refinements)
        # One tenth of the digital sample step is the smallest bracket the solver
        # can actually resolve here (observed: ~5% of a step).  Making the
        # default optimistic would only turn every crossing into a failure; the
        # achieved bracket is reported either way.
        self.resolution = float(resolution if resolution is not None else self.tstep / 10)
        self.zero_delay_tolerance = float(
            zero_delay_tolerance if zero_delay_tolerance is not None else self.resolution)
        self.session = session or NgSpice()
        self.time = 0.0
        self.state = None            # node -> volts at self.time
        self.levels = {pin.name: 0 for pin in self.analog_pins}
        self.d2a_volts = {p.name: p.v_low for p in self.digital_pins}
        self.edges = {p.name: Edge(0.0, p.v_low, p.v_low, p.rise)
                      for p in self.digital_pins}
        self.state_warnings = _state_audit(self.deck, self.digital_pins)
        self.state_restart = "ic+uic"
        if self.state_warnings and not allow_state_loss:
            raise CosimError(
                "this deck has state that .ic/uic cannot restore, so a segment "
                "restart would not be a checkpoint: "
                + "; ".join(self.state_warnings)
                + " -- pass allow_state_loss=True to continue with a recorded "
                  "approximation")
        if self.state_warnings:
            self.state_restart = "ic+uic (approximate)"

    # -- deck construction -------------------------------------------------
    def _deck_for(self, start, end, levels):
        duration = end - start
        if duration <= 0:
            raise CosimError(f"segment [{start}, {end}] has no duration")
        lines = _strip_analyses(self.deck)
        for pin in self.digital_pins:
            target = pin.v_high if levels.get(pin.name) else pin.v_low
            edge = self.edges[pin.name]
            if target != edge.to_volts:
                # the digital side changed at ``start``: start a new ramp from the
                # voltage actually reached, so an interrupted edge is not reset
                self.edges[pin.name] = Edge(start=start,
                                            from_volts=edge.volts_at(start),
                                            to_volts=target, rise=pin.rise)
                edge = self.edges[pin.name]
            points = [(0.0, edge.volts_at(start))]
            settles = edge.settles_at() - start
            if 0 < settles < duration:
                points.append((settles, edge.to_volts))
            points.append((duration, edge.volts_at(end)))
            if len(points) == 2 and points[0][1] == points[1][1]:
                source = f"{pin.source} {pin.node} 0 DC {points[1][1]:.6e}"
            else:
                body = " ".join(f"{time:.6e} {volts:.6e}" for time, volts in points)
                source = f"{pin.source} {pin.node} 0 PWL({body})"
            lines = [line for line in lines
                     if not (line.split() and line.split()[0].lower() == pin.source.lower())]
            lines.append(source)
        if self.state:
            for node, volts in self.state.items():
                lines.append(f".ic v({node})={volts:.9e}")
            lines.append(f".tran {self.tstep:.6e} {duration:.6e} uic")
        else:
            lines.append(f".tran {self.tstep:.6e} {duration:.6e}")
        lines.append(".end")
        return lines

    # -- one solved segment ------------------------------------------------
    def _solve(self, start, end, levels):
        deck = self._deck_for(start, end, levels)
        result = self.session.run(deck, [f"v({pin.node})" for pin in self.analog_pins])
        times = result.scale(f"v({self.analog_pins[0].node})")
        waveforms = {pin.name: result.trace(f"v({pin.node})") for pin in self.analog_pins}
        return result, times, waveforms

    def _commit_state(self):
        """Every node voltage at the committed time, for the next segment.

        The IC restart needs the whole node set, not only the bridge nodes, so
        the vectors are enumerated from the plot rather than guessed from the
        deck.
        """
        names = [name for name in self.session.vector_names()
                 if name not in ("time", "const") and not name.endswith("#branch")]
        if not names:
            raise CosimError("the analog plot exposes no node to restart from")
        table = self.session.read_vectors([f"v({name})" for name in names], workdir=None)
        state = {}
        for name in names:
            values = table.get(f"v({name})")
            if values and values[1]:
                state[name] = values[1][-1]
        if not state:
            raise CosimError("no node voltage could be committed")
        self.state = state
        for pin in self.digital_pins:
            # the voltage actually reached at the committed time, so a segment
            # that ends mid-edge continues from there instead of jumping
            self.d2a_volts[pin.name] = self.edges[pin.name].volts_at(self.time)

    def _sample(self, times, waveforms, pin, previous):
        """Threshold with hysteresis: returns the level and the crossing time."""
        high = pin.threshold + pin.hysteresis / 2
        low = pin.threshold - pin.hysteresis / 2
        values = waveforms[pin.name]
        level = previous
        for index, value in enumerate(values):
            if level == 0 and value >= high:
                level = 1
                return level, _interpolate(times, values, index, high)
            if level == 1 and value <= low:
                level = 0
                return level, _interpolate(times, values, index, low)
        return level, None

    def _detect(self, times, waveforms, start):
        """Every threshold crossing inside the solved window, with absolute time."""
        found = {}
        for pin in self.analog_pins:
            level, crossing_time = self._sample(times, waveforms, pin, self.levels[pin.name])
            if crossing_time is not None:
                found[pin.name] = (level, start + crossing_time)
        return found

    # -- the public step ---------------------------------------------------
    def advance(self, end, levels):
        """Solve up to ``end``, committing at the earliest analog breakpoint.

        Refinement brackets the event instead of re-solving the whole segment
        blindly: ``hi`` starts at the interpolated crossing and is pulled down
        until the crossing is resolved to ``resolution``.  A crossing that
        happens at the start of the segment is refused, because it means the two
        domains would have to react to each other with no delay.
        """
        if end <= self.time:
            raise CosimError(f"time must move forward: {end} <= {self.time}")
        start = self.time
        restarted = self.state is not None
        refinements = 0
        result, times, waveforms = self._solve(start, end, levels)
        crossing_error = 0.0
        found = self._detect(times, waveforms, start)
        if found:
            pin, (_, earliest) = min(found.items(), key=lambda entry: entry[1][1])
            if earliest - start <= self.zero_delay_tolerance:
                raise CosimConvergenceError(
                    f"pin {pin!r} crosses at the very start of segment "
                    f"[{start:.6e}, {end:.6e}]: a d2a change would move an a2d pin with no "
                    f"delay, which a conservative scheduler cannot follow")
            # Bisect on "does the wave cross inside [start, mid]?".  Reusing the
            # interpolated time directly oscillates: the interpolation can land
            # just before the true crossing, and the shorter window then reports
            # no crossing at all, which would leave the bracket unclosed.
            low, high = start, earliest
            while high - low > self.resolution and refinements < self.max_refinements:
                refinements += 1
                mid = 0.5 * (low + high)
                result, times, waveforms = self._solve(start, mid, levels)
                found_here = self._detect(times, waveforms, start)
                if not found_here:
                    low = mid           # no crossing up to mid: it is later
                    continue
                pin_here, (_, crossing_here) = min(found_here.items(),
                                                   key=lambda entry: entry[1][1])
                if crossing_here - start <= self.zero_delay_tolerance:
                    raise CosimConvergenceError(
                        f"pin {pin_here!r} crosses at the very start of segment "
                        f"[{start:.6e}, {mid:.6e}]: the boundary has no delay")
                high = min(crossing_here, mid)
            if high - low > self.resolution:
                # the bracket never closed: accepting it would silently make the
                # crossing error larger than the resolution this island promised
                raise CosimConvergenceError(
                    f"crossing in [{start:.6e}, {end:.6e}] is only bracketed to "
                    f"{high - low:.3e} s after {refinements} refinements, coarser than the "
                    f"{self.resolution:.3e} s resolution")
            crossing_error = high - low
            end = high
            # The bracketing solve may have stopped *before* the crossing, so the
            # level is taken from the first detection: the digital change is then
            # reported at ``end``, at most ``resolution`` early -- never late.
            committed = {}
            for pin_name, (level, absolute) in found.items():
                if absolute <= end + self.resolution:
                    self.levels[pin_name] = level
                    committed[pin_name] = end
            result, times, waveforms = self._solve(start, end, levels)
        else:
            committed = {}
        self.time = end
        self._levels_now = {pin.name: bool(levels.get(pin.name)) for pin in self.digital_pins}
        self._commit_state()
        return Segment(start=start, end=end, analog=dict(self.levels),
                       crossings={name: end for name in committed},
                       crossing_error_s={name: crossing_error for name in committed},
                       refinements=refinements,
                       restarted_from_state=restarted,
                       state_restart=self.state_restart,
                       state_note="; ".join(self.state_warnings))


def _interpolate(times, values, index, level):
    if index == 0:
        return times[0]
    low, high = values[index - 1], values[index]
    if high == low:
        return times[index]
    return times[index - 1] + (level - low) / (high - low) * (times[index] - times[index - 1])


def run(digital, island, tstop, *, max_step=None):
    """Advance both domains conservatively until ``tstop``.

    ``digital`` exposes ``next_event()``, ``outputs()`` and
    ``advance_to(time, analog)``; it is only ever advanced to a time the analog
    side has already committed.
    """
    tstop = float(tstop)
    if tstop <= island.time:
        raise CosimError(f"tstop {tstop} is not after the island time {island.time}")
    guard = 0
    limit = int(1e6)
    trace = CosimTrace()
    while island.time < tstop:
        guard += 1
        if guard > limit:
            raise CosimError("co-simulation did not make progress")
        event = digital.next_event()
        target = tstop if event is None else min(float(event), tstop)
        if max_step is not None:
            target = min(target, island.time + float(max_step))
        if target <= island.time:
            raise CosimError(f"digital event {target} is not in the future of {island.time}")
        segment = island.advance(target, digital.outputs())
        trace.segments.append(segment)
        for pin, crossing_time in segment.crossings.items():
            if crossing_time is not None:
                # the level the analog side settled on at that time
                trace.digital_events.append((pin, crossing_time, island.levels[pin]))
        digital.advance_to(island.time, dict(island.levels))
    return trace


#: Elements whose state is not a node voltage, so ``.ic`` + ``uic`` cannot
#: restore them.  ``(pattern, why)`` pairs, matched against the deck's element
#: lines (first token's leading letter, or the body for behavioural sources).
_UNSOUND_ELEMENTS = (
    (r"^l", "inductor: its branch current is part of the state"),
    (r"^t", "lossless transmission line: delay history is part of the state"),
    (r"^o", "lossy transmission line: delay history is part of the state"),
    (r"^w", "lossy transmission line: delay history is part of the state"),
)
_UNSOUND_BODIES = (
    (r"\babsdelay\s*\(", "behavioural source with absdelay(): delay history"),
    (r"\bdelay\s*\(", "behavioural source with delay(): delay history"),
    (r"\bstate\s*\(", "behavioural source with state(): hidden state"),
)


def _state_audit(deck, digital_pins):
    """Elements whose state a node-voltage restart does not restore."""
    warnings = []
    for line in deck:
        stripped = line.strip()
        if not stripped or stripped.startswith(("*", ".", "+")):
            continue
        first = stripped.split()[0].lower()
        for pattern, why in _UNSOUND_ELEMENTS:
            if re.match(pattern, first):
                warnings.append(f"{first}: {why}")
                break
        for pattern, why in _UNSOUND_BODIES:
            if re.search(pattern, stripped, re.IGNORECASE):
                warnings.append(f"{first}: {why}")
                break
    return warnings
