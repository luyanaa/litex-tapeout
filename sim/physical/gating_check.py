#!/usr/bin/env python3
"""Query the clock-gating checks on a routed database.

The LibreLane report prints the worst gating endpoint per path group, so only
one of the two ``sg13cmos5l_slgcp_1`` gates shows up in ``max.rpt``/``min.rpt``
-- and the second one is exactly the one nobody can eyeball.  This script loads
the routed ODB plus its SPEF in a standalone OpenROAD, asks for the checks on
every gate pin, and writes them as JSON so a test can hold the numbers.

Usage::

    sim/physical/gating_check.py --run <routed-run-dir> [--out docs/ppa/gating_sta.json]

``--run`` is the directory a ``run_physical_icg.py route`` produced, i.e. the one
holding ``final/odb``, ``final/sdc`` and ``final/spef``.  Only the slow corner is
queried: it is the one the design signs off on, and the fast/typ corners move in
the same direction.

What the numbers mean:

* ``setup`` -- the ``GATE``/``SCE`` to ``CLK`` setup check the cell declares with
  ``clock_gate_enable_pin``/``clock_gate_test_pin``;
* ``hold`` -- the matching hold check;
* ``sce`` -- a gate pin with no check at all.  ``SCE`` is driven by the
  ``test_mode`` pad, which carries no ``set_input_delay`` in this flow, so the
  path has no clocked startpoint and OpenSTA reports "No paths found".  That is
  recorded as ``not analysed`` rather than as a pass;
* ``pulse_width`` -- ``report_check_types -min_pulse_width``: this cell's
  Liberty has no pulse-width arcs on ``CLK``, so there is nothing to check
  against; the gate sits on the same CTS leaf as the flops it clocks.
"""

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from litex_tapeout.pdk import DEFAULT_PROCESS, pdk_root  # noqa: E402

GATES = ("sg13cmos5l_slgcp_1", "sg13cmos5l_slgcp_1_1")
#: corner -> (standard cell suffix, SRAM suffix).  The macro library uses a
#: different temperature token for the fast corner (m55C, not m40C).
CORNERS = {
    "nom_fast_1p32V_m40C": ("fast_1p32V_m40C", "fast_1p32V_m55C"),
    "nom_typ_1p20V_25C": ("typ_1p20V_25C", "typ_1p20V_25C"),
    "nom_slow_1p08V_125C": ("slow_1p08V_125C", "slow_1p08V_125C"),
}

SCRIPT = """
read_lef %(pdk)s/libs.ref/sg13cmos5l_stdcell/lef/sg13cmos5l_tech.lef
read_lef %(pdk)s/libs.ref/sg13cmos5l_stdcell/lef/sg13cmos5l_stdcell.lef
read_lef %(pdk)s/libs.ref/sg13cmos5l_sram/lef/RM_IHPSG13_1P_1024x32_c2_bm_bist.lef
read_liberty %(pdk)s/libs.ref/sg13cmos5l_stdcell/lib/sg13cmos5l_stdcell_%(scl)s.lib
read_liberty %(pdk)s/libs.ref/sg13cmos5l_sram/lib/RM_IHPSG13_1P_1024x32_c2_bm_bist_%(sram)s.lib
read_db %(run)s/final/odb/vexriscv.odb
read_sdc %(run)s/final/sdc/vexriscv.sdc
set_propagated_clock [all_clocks]
read_spef %(run)s/final/spef/nom/vexriscv.nom.spef
puts "@@GATING_BEGIN"
foreach gate {%(gates)s} {
  foreach pin {GATE SCE} {
    puts "@@PIN $gate/$pin"
    report_checks -to [get_pins $gate/$pin] -path_delay min_max -digits 3
  }
}
puts "@@PULSE_BEGIN"
report_check_types -min_pulse_width -digits 3
puts "@@GATING_END"
exit
"""


def _run_openroad(script_text):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "gating_check.tcl"
        path.write_text(script_text, encoding="utf-8")
        command = f"openroad -exit {path}"
        result = subprocess.run(
            ["nix-shell", "/opt/librelane", "--run", command],
            cwd=ROOT, text=True, capture_output=True, check=False)
    if "@@GATING_END" not in result.stdout:
        raise SystemExit("openroad did not finish the query:\n"
                         + result.stdout[-4000:] + result.stderr[-2000:])
    return result.stdout


def _parse(stdout):
    """``{pin: {"setup": {...}, "hold": {...}}}`` from the report text."""

    section = stdout.split("@@GATING_BEGIN", 1)[1].split("@@PULSE_BEGIN", 1)[0]
    pins, current, buffer = {}, None, []
    for line in section.splitlines():
        if line.startswith("@@PIN "):
            if current is not None:
                pins[current] = "\n".join(buffer)
            current, buffer = line[len("@@PIN "):].strip(), []
        elif current is not None:
            buffer.append(line)
    if current is not None:
        pins[current] = "\n".join(buffer)
    parsed = {}
    for pin, text in pins.items():
        if "No paths found" in text:
            parsed[pin] = None
            continue
        checks = {}
        for chunk in text.split("Startpoint: ")[1:]:
            kind = "hold" if "library hold time" in chunk else "setup"
            slack = re.search(r"([-\d.]+)\s+slack \((MET|VIOLATED)\)", chunk)
            if slack is None:
                continue
            checks[kind] = {"slack": float(slack.group(1)),
                            "status": slack.group(2)}
        parsed[pin] = checks
    return parsed


def _library_arcs():
    library = (pdk_root() / DEFAULT_PROCESS / "libs.ref/sg13cmos5l_stdcell"
               / "lib" / "sg13cmos5l_stdcell_slow_1p08V_125C.lib")
    text = library.read_text(encoding="utf-8")
    start = text.index("cell (sg13cmos5l_slgcp_1)")
    block = text[start:text.index("\n  cell (", start)]
    arcs = []
    for kind in ("setup_rising", "hold_rising"):
        if block.count(f"timing_type : {kind}") >= 2:
            arcs.append(kind.split("_")[0])
    return "+".join(arcs) if arcs else "none"


def _pulse_width_arc():
    library = (pdk_root() / DEFAULT_PROCESS / "libs.ref/sg13cmos5l_stdcell"
               / "lib" / "sg13cmos5l_stdcell_slow_1p08V_125C.lib")
    text = library.read_text(encoding="utf-8")
    start = text.index("cell (sg13cmos5l_slgcp_1)")
    block = text[start:text.index("\n  cell (", start)]
    return block.count("timing_type : min_pulse_width") > 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", type=Path, required=True,
                        help="routed run directory holding final/{odb,sdc,spef}")
    parser.add_argument("--out", type=Path,
                        default=ROOT / "docs/ppa/gating_sta.json")
    args = parser.parse_args()
    pdk = str(pdk_root() / DEFAULT_PROCESS)
    corners = {}
    for corner, (scl, sram) in CORNERS.items():
        text = SCRIPT % {"pdk": pdk, "scl": scl, "sram": sram,
                         "run": args.run.resolve(), "gates": " ".join(GATES)}
        stdout = _run_openroad(text)
        parsed = _parse(stdout)
        record = {}
        for gate in GATES:
            setup = parsed.get(f"{gate}/GATE", {}) or {}
            sce = parsed.get(f"{gate}/SCE", None)
            record[gate] = {
                "setup": setup.get("setup", {"slack": None, "status": "missing"}),
                "hold": setup.get("hold", {"slack": None, "status": "missing"}),
                "sce": "not analysed" if sce is None else sce,
            }
        corners[corner] = record
    payload = {
        "source": "sim/physical/gating_check.py on the routed database + SPEF",
        "run": str(args.run),
        "library": {
            "gate_arcs": _library_arcs(),
            "sce_arcs": _library_arcs(),
            # the cell carries a min_pulse_width arc indexed by the GATE slew,
            # so the required width depends on how the enable is driven.
            "pulse_width_arc": _pulse_width_arc(),
        },
        "corners": corners,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload, indent=2))


if __name__ == "__main__":
    main()
