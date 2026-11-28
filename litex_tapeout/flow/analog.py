#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import argparse
import json
from pathlib import Path

from litex_tapeout.flow.views import prepare_views
from litex_tapeout.verify import check_macro


def main():
    parser = argparse.ArgumentParser(description="Prepare analog hard-macro views.")
    parser.add_argument("contract", type=Path)
    args = parser.parse_args()
    contract = json.loads(args.contract.read_text(encoding="utf-8"))
    source = Path(contract.get("source_root", "."))
    views = prepare_views(contract, Path.cwd(), Path("build/analog") / contract["name"])
    print(f"macro: {contract['name']}")
    print(f"lef: {views['lef']}")
    print(f"liberty: {views['liberty']}")
    errors = check_macro(
        contract,
        Path.cwd(),
        contract.get("pdk"),
        views["geometry"],
        views["lef"].read_text(encoding="utf-8"),
        _text(contract, source, "schematic_spice"),
        _text(contract, source, "pex_spice"),
        views["liberty"].read_text(encoding="utf-8"),
    )
    for error in errors:
        print(error)
    if contract.get("pex_gap"):
        print(f"analog-testbench: blocked; {contract['pex_gap']}")
    if errors or contract.get("pex_gap"):
        print("status: blocked")
        raise SystemExit(2)
    print("status: ready")


def _text(contract, source, key):
    path = Path(contract[key])
    if not path.is_file():
        path = source / path
    return path.read_text(encoding="utf-8")


if __name__ == "__main__":
    main()
