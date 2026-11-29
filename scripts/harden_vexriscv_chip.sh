#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
exec .venv/bin/python -m litex_tapeout.flow.harden vexriscv_chip --run
