"""The LiteX side of the analog/digital boundary.

``litex_tapeout/sim/modules/analog_bridge`` is a normal LiteX simulation module:
a shared object that the Verilator build dlopen()s and drives through
``ext_module_s``.  This module holds the Python half of that contract --
registration with ``SimConfig``, the build options the runner needs, the bridge
trace/response files, and a build helper so the module is compiled and exercised
by the test suite instead of being taken on trust.

The coupling is deliberately explicit: the module records what the RTL does to
the d2a pads and applies a previously solved a2d response.  Iterating those two
steps to a fixed point is C2; solving the island between iterations is
``litex_tapeout/sim/cosim.py``.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

__all__ = [
    "BridgeModuleError",
    "MODULE_NAME",
    "MODULE_DIR",
    "HARNESS_SOURCE",
    "litex_sim_core",
    "bridge_args",
    "add_analog_bridge",
    "build_options",
    "build_module",
    "build_harness",
    "read_trace",
    "write_response",
]

MODULE_NAME = "analog_bridge"
MODULE_DIR = Path(__file__).resolve().with_name("modules")
MODULE_SOURCE = MODULE_DIR / MODULE_NAME / f"{MODULE_NAME}.c"
HARNESS_SOURCE = (Path(__file__).resolve().parents[2] / "tests" / "c"
                  / "analog_bridge_harness.c")


class BridgeModuleError(RuntimeError):
    """The bridge module cannot be registered, built or read faithfully."""


def litex_sim_core():
    """The LiteX simulation core directory (headers and module rules)."""
    try:
        import litex.build.sim as sim
    except ImportError as error:  # pragma: no cover - LiteX is a hard dependency
        raise BridgeModuleError(f"LiteX is not importable: {error}") from None
    core = Path(sim.__file__).resolve().parent / "core"
    if not (core / "modules.h").exists():
        raise BridgeModuleError(f"{core} does not look like the LiteX simulation core")
    return core


def bridge_args(*, contract, netlist, trace, response=None, pins):
    """The JSON object the C module parses, as a plain dict."""
    pins = list(pins)
    if not pins:
        raise BridgeModuleError("a bridge needs at least one pin")
    for pin in pins:
        for key in ("name", "pad", "direction"):
            if key not in pin:
                raise BridgeModuleError(f"pin {pin!r} is missing {key!r}")
        if pin["direction"] not in ("d2a", "a2d"):
            raise BridgeModuleError(
                f"{pin['name']}: direction must be d2a or a2d, not {pin['direction']!r}")
        if pin["direction"] == "a2d" and "threshold" not in pin:
            raise BridgeModuleError(f"{pin['name']}: an a2d pin needs a threshold")
    args = {
        "contract": str(contract),
        "netlist": str(netlist),
        "trace": str(trace),
        "pins": pins,
    }
    if response is not None:
        args["response"] = str(response)
    return args


def add_analog_bridge(sim_config, *, contract, netlist, trace, response=None, pins,
                      interface=MODULE_NAME, clock="sys_clk", tickfirst=False):
    """Register the module with a LiteX ``SimConfig`` and return its args."""
    args = bridge_args(contract=contract, netlist=netlist, trace=trace,
                       response=response, pins=pins)
    sim_config.add_module(MODULE_NAME, interfaces=[interface], clocks=clock,
                          args=args, tickfirst=tickfirst)
    return args


def build_options():
    """Keyword arguments ``SimRunner`` needs to build and load the module."""
    return {"extra_mods": [MODULE_NAME], "extra_mods_path": str(MODULE_DIR)}


def _gcc():
    compiler = shutil.which("gcc") or shutil.which("cc")
    if not compiler:
        raise BridgeModuleError("no C compiler (gcc/cc) is available")
    return compiler


def build_module(destination=None, *, require_litex=True):
    """Compile the module into a shared object, exactly as the runner would."""
    if not MODULE_SOURCE.exists():
        raise BridgeModuleError(f"{MODULE_SOURCE} does not exist")
    output = Path(destination) if destination else Path("/tmp") / f"{MODULE_NAME}.so"
    include = []
    if require_litex:
        include = ["-I", str(litex_sim_core())]
    command = [_gcc(), "-shared", "-fPIC", "-Wall", "-Werror", "-O2",
               *include, "-I", "/usr/include/json-c",
               "-o", str(output), str(MODULE_SOURCE), "-ljson-c"]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise BridgeModuleError(
            f"compiling {MODULE_SOURCE} failed:\n{result.stdout}{result.stderr}")
    if not output.exists():
        raise BridgeModuleError(f"{output} was not produced")
    return output


def build_harness(destination=None):
    """Compile the module together with the standalone harness."""
    if not HARNESS_SOURCE.exists():
        raise BridgeModuleError(f"{HARNESS_SOURCE} does not exist")
    output = Path(destination) if destination else Path("/tmp") / "analog_bridge_harness"
    command = [_gcc(), "-Wall", "-Werror", "-O2", "-DANALOG_BRIDGE_HARNESS",
               "-I", str(litex_sim_core()), "-I", "/usr/include/json-c",
               "-o", str(output), str(HARNESS_SOURCE), str(MODULE_SOURCE), "-ljson-c"]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise BridgeModuleError(
            f"compiling the harness failed:\n{result.stdout}{result.stderr}")
    return output


def read_trace(path):
    """Parse a bridge trace, refusing a trace that did not finish a run."""
    path = Path(path)
    if not path.exists():
        raise BridgeModuleError(f"{path} does not exist")
    events, summary = [], None
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as error:
            raise BridgeModuleError(f"{path}:{number}: {error}") from None
        if record.get("summary"):
            summary = record
            continue
        for key in ("t_ps", "pin", "level"):
            if key not in record:
                raise BridgeModuleError(f"{path}:{number}: event without {key!r}")
        events.append(record)
    if summary is None:
        raise BridgeModuleError(
            f"{path} has no summary record: the run did not close cleanly, so its "
            f"events cannot be trusted")
    return {"events": events, "summary": summary}


def write_response(path, samples):
    """Write an a2d response timeline (time in seconds, volts) for the module."""
    samples = sorted(samples)
    if not samples:
        raise BridgeModuleError("an empty a2d response cannot be applied")
    previous = None
    lines = ["# time_s volts"]
    for time, volts in samples:
        if time < 0:
            raise BridgeModuleError(f"response sample at negative time {time}")
        if previous is not None and time <= previous:
            raise BridgeModuleError(f"response samples are not strictly increasing at {time}")
        previous = time
        lines.append(f"{time:.9e} {volts:.9e}")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
