"""System-level composition: what lives on which die, and how they talk."""

from litex_tapeout.system.chipset import (  # noqa: F401
    ChipsetSoC, emit_artifacts, FPGA_IDENT, FPGA_MEMORY_BASE, FPGA_SRAM_SIZE,
)
