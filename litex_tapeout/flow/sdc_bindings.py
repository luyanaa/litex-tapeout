"""Check that the objects an SDC names still exist in the netlist it constrains.

A constraint that names a net or port which synthesis renamed or removed does
not fail: STA reports it as a warning and then times nothing.  That is the worst
kind of bug in a timing file, because the report still looks clean.  This module
resolves the object references in an SDC against a netlist so the flow can
refuse to hand over a constraint file that silently binds to nothing.

Only the object references are checked, not the constraint semantics: whether
``set_max_delay -datapath_only`` is the right budget is a question for a real
STA run, and this module does not pretend to answer it.
"""

from __future__ import annotations

import re
from pathlib import Path

__all__ = ["sdc_object_bindings"]

#: ``get_ports {a b}``, ``get_nets {x}``, ``get_clocks {c}`` and the bare
#: ``get_ports a`` form.
_OBJECT = re.compile(
    r"\bget_(ports|nets|pins|clocks|cells)\s*(?:\{\s*([^}]*)\s*\}|\s+([^\s\]]+))")

#: Clock names created by ``create_clock``/``create_generated_clock``; anything
#: else a ``get_clocks`` names has to come from somewhere else and is reported.
_CLOCK_NAME = re.compile(
    r"^\s*create_(?:generated_)?clock\b.*?-name\s+(\S+)", re.M)


def _module_ports_and_nets(text):
    ports, nets, instances = set(), set(), set()
    for match in re.finditer(
            r"^\s*(input|output|inout)\s+(?:wire\s+|reg\s+)?"
            r"(?:\[[^\]]*\]\s*)?([A-Za-z_\\][^\s;]*)", text, re.M):
        ports.add(match.group(2))
    for match in re.finditer(
            r"^\s*(?:wire|reg)\s+(?:\[[^\]]*\]\s*)?([A-Za-z_\\][^\s;]*)\s*;",
            text, re.M):
        nets.add(match.group(1))
    # a port is also a net, which is how STA sees it
    nets |= ports
    for match in re.finditer(
            r"^\s*(?:\(\*[^)]*\*\)\s*)?([A-Za-z_]\w*)\s+([A-Za-z_\\]\S*?)\s*\(",
            text, re.M):
        if match.group(1) not in ("module", "assign", "wire", "reg", "input",
                                  "output", "inout", "always", "if", "end"):
            instances.add(match.group(2))
    return ports, nets, instances


def sdc_object_bindings(sdc, netlist, module=None):
    """Resolve every ``get_*`` reference in ``sdc`` against ``netlist``.

    Returns ``{"problems": [...], "checked": {...}}``.  ``module`` restricts the
    netlist search to one module body; without it every module in the file is
    considered, which is what a flat netlist needs.
    """

    sdc_text = Path(sdc).read_text(encoding="utf-8", errors="replace")
    netlist_text = Path(netlist).read_text(encoding="utf-8", errors="replace")
    if module is not None:
        body = re.search(
            rf"^\s*module\s+{re.escape(module)}\b(.*?)^\s*endmodule\b",
            netlist_text, re.M | re.S)
        if body is None:
            return {"problems": [f"module {module!r} is not in {netlist}"],
                    "checked": {}}
        netlist_text = body.group(1)

    ports, nets, instances = _module_ports_and_nets(netlist_text)
    declared_clocks = set(_CLOCK_NAME.findall(sdc_text))

    problems = []
    checked = {"ports": [], "nets": [], "pins": [], "clocks": [], "cells": []}
    for match in _OBJECT.finditer(sdc_text):
        kind = match.group(1)
        names = (match.group(2) or match.group(3) or "").split()
        for name in names:
            name = name.strip()
            if not name:
                continue
            checked[kind].append(name)
            if kind == "clocks":
                if name not in declared_clocks:
                    problems.append(
                        f"get_clocks {{{name}}} names a clock the SDC never "
                        f"creates")
                continue
            if kind in ("ports", "nets"):
                pool = ports if kind == "ports" else nets
                if name not in pool:
                    problems.append(
                        f"get_{kind} {{{name}}} is not in the netlist; the "
                        f"constraint binds to nothing")
                continue
            # pins and cells are hierarchical paths.  The leaf pin cannot be
            # checked against a flat netlist, but the instance can, and that is
            # the half that actually goes missing when a wrapper is regenerated.
            root = name.split("/")[0]
            if root not in instances:
                problems.append(
                    f"get_{kind} {{{name}}}: no instance {root!r} in the "
                    f"netlist; the constraint binds to nothing")
    return {"problems": problems,
            "checked": {key: sorted(set(value)) for key, value in checked.items()}}
