"""C1: replay a digital boundary trace into the analog island.

The cheapest honest coupling level is one-way.  The RTL simulation (or a
firmware trace, or a cocotb testbench) records what the digital side does to the
boundary; this module turns that record into explicit ``PWL`` sources, runs the
real solver once, and extracts the measurements the verification plan asks for.
Nothing is fed back, so a C1 result may never be used to claim that the analog
side influenced the digital side -- that is C2/C3, in ``cosim.py``.

Two rules keep a replay trustworthy:

* a driver that the deck does not implement is an error, not a silently ignored
  edge -- a replay that drops a stimulus looks exactly like a passing test;
* the trace must be monotonic in time and must name the pins the deck expects.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .ngspice import NgSpice, NgSpiceError, TransientResult

__all__ = [
    "ReplayError",
    "DigitalDriver",
    "Measurement",
    "ReplayResult",
    "replay",
    "final",
    "value_at",
    "crossing",
    "peak",
    "minimum",
]


class ReplayError(ValueError):
    """The trace and the deck cannot be replayed faithfully."""


@dataclass(frozen=True)
class DigitalDriver:
    """One digital output that drives an analog node."""

    pin: str
    source: str
    node: str
    v_low: float = 0.0
    v_high: float = 1.2
    rise: float = 1e-10

    def volts(self, level):
        if level not in (0, 1):
            raise ReplayError(f"{self.pin}: level {level!r} is not 0 or 1")
        return self.v_high if level else self.v_low


@dataclass
class Measurement:
    """A named scalar extracted from the analog result."""

    name: str
    extract: object
    vector: str | None = None

    def __call__(self, result, *, vector):
        return self.extract(result, vector)


@dataclass
class ReplayResult:
    result: TransientResult
    measurements: dict = field(default_factory=dict)
    deck: list = field(default_factory=list)
    sources: dict = field(default_factory=dict)
    time_range: tuple = (0.0, 0.0)

    def report(self):
        return {
            "plot": self.result.plot,
            "time_range_s": list(self.time_range),
            "measurements": dict(self.measurements),
            "drivers": {pin: line for pin, line in self.sources.items()},
            "environment_errors": list(self.result.environment_errors),
        }


def _pwl(driver, edges):
    """Build a PWL source line from a level trace (last write wins per time)."""
    ordered = sorted(edges)
    points = [(0.0, driver.volts(ordered[0][1]) if ordered else driver.volts(0))]
    for time, level in ordered:
        if time < 0:
            raise ReplayError(f"{driver.pin}: negative edge time {time}")
        if driver.rise <= 0:
            points.append((time, driver.volts(level)))
            continue
        previous = points[-1][1]
        points.append((max(time - driver.rise, 0.0), previous))
        points.append((time, driver.volts(level)))
    body = " ".join(f"{time:.6e} {volts:.6e}" for time, volts in points)
    return f"{driver.source} {driver.node} 0 PWL({body})"


def _replace_source(deck, source, line):
    replaced = False
    output = []
    for entry in deck:
        fields = entry.split()
        if fields and fields[0].lower() == source.lower():
            output.append(line)
            replaced = True
        else:
            output.append(entry)
    if not replaced:
        raise ReplayError(
            f"the deck has no source instance named {source!r}; a replay must not "
            f"drop a driver")
    return output


def replay(deck, drivers, trace, *, measurements=None, vectors=None, workdir=None,
           session=None):
    """Install ``trace`` as PWL sources, run the deck, extract measurements."""
    lines = (Path(deck).read_text(encoding="utf-8").splitlines()
             if isinstance(deck, (str, Path)) else list(deck))
    if not lines:
        raise ReplayError("cannot replay into an empty deck")
    drivers = list(drivers)
    if not drivers:
        raise ReplayError("no digital driver was declared")
    seen = set()
    for driver in drivers:
        if driver.pin in seen:
            raise ReplayError(f"driver for pin {driver.pin!r} was declared twice")
        seen.add(driver.pin)
    for pin in trace:
        if pin not in seen:
            raise ReplayError(f"trace drives pin {pin!r}, which has no driver")

    patched = lines
    sources = {}
    for driver in drivers:
        edges = trace.get(driver.pin, [])
        times = [time for time, _ in edges]
        if times != sorted(times) or len(set(times)) != len(times):
            raise ReplayError(f"{driver.pin}: trace is not strictly increasing in time")
        line = _pwl(driver, edges)
        sources[driver.pin] = line
        patched = _replace_source(patched, driver.source, line)

    waveform_vectors = list(vectors or [])
    requested = waveform_vectors
    for measurement in (measurements or {}).values():
        vector = getattr(measurement, "vector", None)
        if vector and vector not in requested:
            requested.append(vector)
    if not requested:
        raise ReplayError("a replay needs at least one vector or measurement")

    ngspice = session or NgSpice()
    result = ngspice.run(patched, requested, workdir=workdir)
    values = {}
    for name, measurement in (measurements or {}).items():
        vector = getattr(measurement, "vector", None) or requested[0]
        values[name] = measurement(result, vector=vector)
    times = result.scale(requested[0])
    return ReplayResult(result=result, measurements=values, deck=patched,
                        sources=sources, time_range=(times[0], times[-1]))


# -- built-in measurements -------------------------------------------------

def _bind(measurement, vector):
    measurement.vector = vector
    return measurement


def final(vector):
    return _bind(Measurement("final", lambda result, vector: result.final(vector)), vector)


def value_at(when, vector):
    return _bind(Measurement(f"value_at_{when:g}",
                             lambda result, vector: result.at(vector, when)), vector)


def crossing(level, vector, *, direction="rising"):
    def extract(result, vector):
        times, values = result.scale(vector), result.trace(vector)
        for index in range(1, len(times)):
            low, high = values[index - 1], values[index]
            if direction == "rising" and low < level <= high:
                span = high - low
                return times[index - 1] + (level - low) / span * (times[index] - times[index - 1])
            if direction == "falling" and low > level >= high:
                span = low - high
                return times[index - 1] + (low - level) / span * (times[index] - times[index - 1])
        raise ReplayError(f"vector {vector!r} never crosses {level} V ({direction})")
    return _bind(Measurement(f"crossing{level:g}_{direction}",
                             extract), vector)


def peak(vector):
    return _bind(Measurement("peak", lambda result, vector: result.peak(vector)), vector)


def minimum(vector):
    return _bind(Measurement("minimum", lambda result, vector: result.minimum(vector)), vector)
