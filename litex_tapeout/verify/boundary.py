"""Select and validate routed boundary networks from an OpenRCX SPEF."""

import hashlib
import re
from pathlib import Path


class BoundaryExtractionError(ValueError):
    pass


def extract_boundary_spef(source, output, nets):
    """Keep extracted R/C and terminal names; do not synthesize parasitics.

    ``nets`` maps actual dbNet names to expected SPEF terminal names, obtained
    from the final ODB. Macro internal device PEX is deliberately not part of
    this interconnect boundary extraction.
    """
    source = Path(source)
    text = source.read_text(encoding="utf-8")
    units = {}
    for unit in ("R", "C", "T", "L"):
        match = re.search(rf"^\*{unit}_UNIT\s+(\S+)\s+(\S+)\s*$", text, re.M)
        if match:
            units[unit] = [match.group(1), match.group(2)]
    if "R" not in units or "C" not in units:
        raise BoundaryExtractionError("RCX-001: SPEF is missing resistance or capacitance units")
    delimiter_match = re.search(r"^\*DELIMITER\s+(\S+)", text, re.M)
    delimiter = delimiter_match.group(1) if delimiter_match else ":"
    name_map = {}
    section = False
    for line in text.splitlines():
        if line.strip() == "*NAME_MAP":
            section = True
            continue
        if section:
            entry = re.match(r"\s*(\*\d+)\s+(\S+)\s*$", line)
            if entry:
                name_map[entry.group(1)] = entry.group(2)
            elif line.strip() and not line.lstrip().startswith("//"):
                section = False

    def expand(name):
        # A terminal may be '*123:pin', or the entire terminal may be mapped.
        if name in name_map:
            return name_map[name]
        if delimiter in name:
            left, right = name.split(delimiter, 1)
            return name_map.get(left, left) + delimiter + name_map.get(right, right)
        return name

    blocks = {}
    first = None
    for match in re.finditer(r"^\*D_NET\s+(\S+)\s+(\S+)[^\n]*\n.*?^\*END\s*$", text, re.M | re.S):
        first = match.start() if first is None else first
        name = expand(match.group(1))
        if name in blocks:
            raise BoundaryExtractionError(f"RCX-001: duplicate SPEF network {name}")
        blocks[name] = (match.group(0), match.group(2))
    if not blocks:
        raise BoundaryExtractionError("RCX-001: SPEF contains no extracted networks")
    selected = []
    report = {"source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(), "units": units, "nets": {}}
    for name, expected in nets.items():
        if name not in blocks:
            raise BoundaryExtractionError(f"RCX-001: no extracted boundary network for actual dbNet {name}")
        block, total_cap = blocks[name]
        terminals = set()
        nodes = set()
        resistance_edges = []
        capacitors = 0
        current = None
        for line in block.splitlines()[1:]:
            stripped = line.strip()
            if stripped in {"*CONN", "*CAP", "*RES", "*END"}:
                current = stripped
                continue
            fields = stripped.split()
            if not fields or fields[0].startswith("//"):
                continue
            if current == "*CONN" and fields[0] in {"*I", "*P"} and len(fields) >= 3:
                terminals.add(expand(fields[1]))
            elif current == "*RES" and len(fields) == 4:
                left, right = expand(fields[1]), expand(fields[2])
                value = _number(fields[3], name)
                if value < 0:
                    raise BoundaryExtractionError(f"RCX-001: {name} has a negative resistance")
                resistance_edges.append((left, right))
                nodes.update((left, right))
            elif current == "*CAP" and len(fields) in {3, 4}:
                if _number(fields[-1], name) < 0:
                    raise BoundaryExtractionError(f"RCX-001: {name} has a negative capacitance")
                capacitors += 1
        missing = set(expected) - terminals
        if missing:
            raise BoundaryExtractionError(f"RCX-001: {name} missing ODB terminals {sorted(missing)}")
        if not resistance_edges or not capacitors or _number(total_cap, name) <= 0:
            raise BoundaryExtractionError(f"RCX-001: {name} has no measured nonzero boundary R/C network")
        # Verify electrical network continuity, not only that terminal strings
        # appear somewhere in the SPEF connection section.
        graph = {node: set() for node in nodes}
        for left, right in resistance_edges:
            graph[left].add(right)
            graph[right].add(left)
        expected = set(expected)
        if expected:
            reached = set()
            stack = [next(iter(expected))]
            while stack:
                node = stack.pop()
                if node in reached:
                    continue
                reached.add(node)
                stack.extend(graph.get(node, set()) - reached)
            if not expected <= reached:
                raise BoundaryExtractionError(f"RCX-001: {name} terminal R network is disconnected")
        selected.append(block)
        report["nets"][name] = {"terminals": sorted(terminals), "resistors": len(resistance_edges), "capacitors": capacitors, "total_capacitance": total_cap}
    if not selected:
        raise BoundaryExtractionError("RCX-001: no signal boundary networks were requested")
    output = Path(output)
    output.write_text(text[:first] + "\n\n".join(selected) + "\n", encoding="utf-8")
    report["spef"] = str(output)
    return report


def _number(text, net):
    try:
        value = float(text)
    except ValueError:
        raise BoundaryExtractionError(f"RCX-001: invalid extracted number {text!r} on {net}") from None
    import math
    if not math.isfinite(value):
        raise BoundaryExtractionError(f"RCX-001: nonfinite extracted value on {net}")
    return value
