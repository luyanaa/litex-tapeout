#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import argparse
import json
from pathlib import Path

from litex_tapeout.flow.views import prepare_views


def main():
    parser = argparse.ArgumentParser(description="Prepare analog hard-macro views.")
    parser.add_argument("contract", type=Path)
    args = parser.parse_args()
    contract = json.loads(args.contract.read_text(encoding="utf-8"))
    views = prepare_views(contract, Path.cwd(), Path("build/analog") / contract["name"])
    print(f"macro: {contract['name']}")
    print(f"lef: {views['lef']}")
    print(f"liberty: {views['liberty']}")
    if contract.get("pex_gap"):
        print(f"analog-testbench: blocked; {contract['pex_gap']}")
        print("status: blocked")
        raise SystemExit(2)
    print("status: ready")


if __name__ == "__main__":
    main()
