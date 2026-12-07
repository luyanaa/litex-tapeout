"""Replace non-scan test-access flops in a Difetto cutaway with idle constants.

``Difetto.Cut`` turns every scannable flop into primary I/O, but the flops in
``DFT_SCAN_EXCLUDE_CLOCKS`` (JTAG TAP, MBIST engine, loader and test controller)
stay as sequential cells.  ``nl2bench`` only understands combinational cells, so
Quaigh cannot start on the raw cutaway.  This module produces the ATPG model the
tester actually applies: the excluded domains are held in their scan-test idle
state, which for this design is the reset state of the reset-only DFRBPQ cells
(JTAG TAP reset, MBIST off, loader/test FSM idle, CPU not held by MBIST/loader).

The transform is model-only.  The silicon netlist keeps the real test-access
logic; only the cutaway used for pattern generation is changed.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

#: Reset-only DFRBPQ.  A future flop with a set (reset-to-1) would need its own
#: value and must not silently inherit the zero tie.
DEFAULT_CELLS = ("sg13cmos5l_dfrbpq_1",)

_CELL = re.compile(
    r"^  (?P<type>{cells}) (?P<name>\S+) \((?P<body>.*?)\n  \);\n",
    re.M | re.S,
)


def _q_pin(body: str) -> str:
    match = re.search(r"\.Q\(\s*(.*?)\s*\)", body, re.S)
    if not match:
        raise ValueError("cell has no Q pin")
    return match.group(1)


def idle_cutaway(text: str, cells=DEFAULT_CELLS, value: int = 0) -> tuple[str, list[str]]:
    """Return ``text`` with every ``cells`` instance replaced by ``value`` on Q.

    The returned list contains the tied net names, in declaration order.  A Q
    net that is also a module port is rejected: tying it would change the
    cutaway interface instead of just the internal idle state.
    """

    pattern = _CELL.pattern.format(cells="|".join(re.escape(c) for c in cells))
    compiled = re.compile(pattern, re.M | re.S)
    tied: list[str] = []
    port_names = set(re.findall(
        r"^\s*(?:input|output|inout)\s+(?:wire\s+|reg\s+)?(?:\[[^\]]+\]\s*)?(\S+)\s*;",
        text, re.M))

    def replace(match):
        name = match.group("name")
        net = _q_pin(match.group("body"))
        if net in port_names:
            raise ValueError(f"{name}: Q net {net!r} is a module port")
        tied.append(net)
        return ""

    transformed = compiled.sub(replace, text)
    if not tied:
        raise ValueError("no matching sequential cells found; refusing to write an unchanged cutaway")
    if compiled.search(transformed):
        raise ValueError("some matching cells survived the transform")
    marker = "endmodule"
    index = transformed.rfind(marker)
    if index < 0:
        raise ValueError("no endmodule in the cutaway")
    assignments = "\n".join(f"  assign {net} = 1'b{value};" for net in tied)
    transformed = transformed[:index] + assignments + "\n" + transformed[index:]
    return transformed, tied


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Tie non-scan test-access flops in a Difetto cutaway to their idle state.")
    parser.add_argument("input", type=Path, help="Difetto cutaway netlist (cut_nl.v)")
    parser.add_argument("output", type=Path, help="written ATPG model")
    parser.add_argument("--cell", action="append", default=[],
                        help=f"sequential cell type to tie (default: {DEFAULT_CELLS[0]})")
    parser.add_argument("--value", type=int, choices=(0, 1), default=0,
                        help="idle value for the Q nets (default: 0)")
    args = parser.parse_args(argv)
    cells = tuple(args.cell) or DEFAULT_CELLS
    try:
        text = args.input.read_text()
        transformed, tied = idle_cutaway(text, cells=cells, value=args.value)
    except (OSError, ValueError) as error:
        print(f"test-access idle wrapper: {error}", file=sys.stderr)
        return 1
    args.output.write_text(transformed)
    print(f"test-access idle wrapper: tied {len(tied)} cells to {args.value} "
          f"({args.input} -> {args.output})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
