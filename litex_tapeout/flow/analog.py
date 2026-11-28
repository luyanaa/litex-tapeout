#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import argparse
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def main():
    parser = argparse.ArgumentParser(description="Check an analog hard-macro integration contract.")
    parser.add_argument("contract", type=Path)
    args = parser.parse_args()
    contract = json.loads(args.contract.read_text(encoding="utf-8"))
    missing = list(contract.get("required_missing", []))
    print(f"macro: {contract['name']}")
    print(f"commit: {contract['commit']}")
    print("digital-testbench: blocked; LEF and Liberty are absent")
    print(f"analog-testbench: blocked; {contract['pex_gap']}")
    if missing or contract.get("pex_gap"):
        print("status: blocked")
        raise SystemExit(2)
    print("status: ready")


if __name__ == "__main__":
    main()
