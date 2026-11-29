#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import argparse
from pathlib import Path

from litex_tapeout.flow.views import prepare_views
from litex_tapeout.ip.macro import load_macro_definition, resolve_view_path
from litex_tapeout.verify import check_macro


def main():
    parser = argparse.ArgumentParser(description="Prepare analog hard-macro views.")
    parser.add_argument("contract", type=Path)
    args = parser.parse_args()
    macro = load_macro_definition(args.contract)
    source_root = macro.source_root or Path.cwd()
    views = prepare_views(macro, source_root, Path("build/analog") / macro.name)
    print(f"macro: {macro.name}")
    print(f"lef: {views['lef']}")
    print(f"liberty: {views['liberty']}")
    errors = check_macro(
        macro,
        stage="integrate",
        source_root=source_root,
        target_pdk=macro.pdk,
        geometry=views["geometry"],
        lef=views["lef"].read_text(encoding="utf-8"),
        schematic=resolve_view_path(macro, "schematic_spice", source_root).read_text(encoding="utf-8"),
        pex=resolve_view_path(macro, "pex_spice", source_root).read_text(encoding="utf-8"),
        liberty=views["liberty"].read_text(encoding="utf-8"),
    )
    pex_errors = [error for error in errors if error.startswith("PEX-")]
    integration_errors = [error for error in errors if not error.startswith("PEX-")]
    for error in integration_errors:
        print(error)
    if integration_errors:
        print("physical integration: blocked")
    else:
        print("physical integration: ready")
    for error in pex_errors:
        print(error)
    print(f"device PEX: {'failed' if pex_errors else 'ready'}")
    if errors:
        print("status: blocked")
        raise SystemExit(2)
    print("status: ready")


if __name__ == "__main__":
    main()
