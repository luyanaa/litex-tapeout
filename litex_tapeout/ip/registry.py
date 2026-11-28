#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause


PROCESSES = {
    "ihp-sg13cmos5l": {
        "hbt": False,
        "vdd": (1.08, 3.63),
        "metals": ("Metal1", "Metal2", "Metal3", "Metal4", "TopMetal1"),
    },
    "ihp-sg13g2": {
        "hbt": True,
        "vdd": (1.08, 3.63),
        "metals": ("Metal1", "Metal2", "Metal3", "Metal4", "Metal5", "TopMetal1", "TopMetal2"),
    },
}


def compatible(macro_pdk, target_pdk):
    """Shared MOS models do not make a macro transferable across BEOL stacks."""
    return macro_pdk == target_pdk and macro_pdk in PROCESSES
