#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
. .venv/bin/activate
python examples/gen_ihp_csr.py
PDK_ROOT="${PDK_ROOT:-$HOME/.ciel/ciel/ihp-sg13/versions/c4b8b4e5e7a05f375cca3815d51b3a37721fbf5c}"
nix-shell deps/librelane --run "librelane flow/ihp130/config.yaml --manual-pdk --pdk-root \"$PDK_ROOT\" --pdk ihp-sg13g2 --scl sg13g2_stdcell --design-dir flow/ihp130 --run-tag ihp130 --overwrite --save-views-to results/ihp130/min_soc"
