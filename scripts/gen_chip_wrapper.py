#!/usr/bin/env python3
"""Generate the chip wrapper, pad-ring placement and chip SDC from the contract.

Three artefacts used to be maintained by hand and described the same pad cells.
They are now all derived from ``pad_contract.yaml``; this script is the only
writer, and ``tests/test_chip_wrapper.py`` proves the checked-in files are
reproducible.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# The script is the only writer of the three chip artefacts and is meant to be
# run directly, so it must not depend on the caller having put the repository
# on PYTHONPATH.  Without this, ``tests/test_chip_wrapper.py`` -- the test that
# proves the checked-in files are reproducible -- only passes in a shell where
# PYTHONPATH happens to be set.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from litex_tapeout.flow import chip_contract  # noqa: E402


DEFAULT_CONTRACT = ROOT / "flow/ihp130/vexriscv_chip/pad_contract.yaml"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--contract", type=Path, default=DEFAULT_CONTRACT)
    parser.add_argument("--wrapper", type=Path,
                        default=ROOT / "flow/ihp130/vexriscv_chip/chip_top.v")
    parser.add_argument("--pad-ring", type=Path,
                        default=ROOT / "flow/ihp130/vexriscv_chip/pad_ring.yaml")
    parser.add_argument("--sdc", type=Path,
                        default=ROOT / "flow/ihp130/vexriscv_chip/chip_top.sdc")
    args = parser.parse_args()

    contract = chip_contract.load(args.contract)
    args.wrapper.write_text(chip_contract.wrapper(contract), encoding="utf-8")
    args.pad_ring.write_text(chip_contract.pad_ring(contract), encoding="utf-8")
    args.sdc.write_text(chip_contract.sdc(contract), encoding="utf-8")
    print(f"generated {args.wrapper.name}, {args.pad_ring.name}, {args.sdc.name} "
          f"({len(chip_contract.pad_names(contract))} pad cells)")


if __name__ == "__main__":
    main()
