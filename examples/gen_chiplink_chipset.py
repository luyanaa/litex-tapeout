#!/usr/bin/env python3
"""CPU-less FPGA chipset: the far half of a LiteChipLink system.

The system has one LiteX description and two dies.  The ASIC carries the CPU and
a little debug; the FPGA carries the memory, the console and the storage.  This
generator builds the FPGA half and nothing else: no CPU, no boot ROM, no
integrated RAM — a ``SoCCore(cpu_type=None)`` whose bus has one extra master,
the link target, plus the memory window the ASIC can reach.

It also writes the artifacts the rest of the system consumes (``csr.json``,
``csr.csv``, ``csr.h``, ``soc.h``, ``mem.h``, ``link_contract.json``,
``memory_map.json``).  Two of them are the reason this exists as a *system*
generator rather than a board target: the link contract and the memory map are
what the ASIC side and the software have to agree with, so they are emitted from
the same object that builds the hardware instead of being written by hand.

Run it directly to see the artifacts; the test suite runs the same script.

    python examples/gen_chiplink_chipset.py [output-directory]
"""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from litex_tapeout.system.chipset import (  # noqa: E402
    ChipsetSoC, emit_artifacts,
)


def build(directory, sys_clk_freq=int(50e6), target_id=1, sram_size=0x8000):
    soc = ChipsetSoC(sys_clk_freq=sys_clk_freq, target_id=target_id,
                     sram_size=sram_size)
    soc.finalize()
    return soc, emit_artifacts(soc, directory)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    directory = Path(argv[0] if argv else os.environ.get(
        "LITEX_TAPEOUT_CHIPSET_DIR", "build/fpga/chipset")).resolve()
    soc, files = build(directory)
    for name in sorted(files):
        print(f"generated {files[name]}")
    for name, origin, size in soc.memory_windows():
        print(f"window {name:<14} 0x{origin:08x} + 0x{size:x}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
