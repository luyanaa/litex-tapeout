"""Check Liberty master and pin interfaces without interpreting timing tables."""

import json
import re

from litex_tapeout.ip.views.liberty import liberty_class


_TOKEN = re.compile(r'\s+|/\*.*?\*/|//[^\n]*|"(?:\\.|[^"\\])*"|[^\s(){}:;,]+|[(){}:;,]', re.S)


def _groups(text):
    tokens = [match.group() for match in _TOKEN.finditer(text)
              if not match.group().isspace() and not match.group().startswith(("/*", "//"))]

    def name(token):
        return json.loads(token) if token.startswith('"') else token

    def block(index, nested):
        result = []
        attributes = {}
        while index < len(tokens):
            token = tokens[index]
            if token == "}":
                if not nested:
                    raise ValueError("unexpected closing brace")
                return result, attributes, index + 1
            if index + 1 < len(tokens) and tokens[index + 1] == "(":
                start = index + 2
                end = start
                depth = 1
                while end < len(tokens) and depth:
                    if tokens[end] == "(":
                        depth += 1
                    elif tokens[end] == ")":
                        depth -= 1
                    end += 1
                if depth:
                    raise ValueError("unterminated group arguments")
                arguments = [name(value) for value in tokens[start:end - 1] if value != ","]
                if end < len(tokens) and tokens[end] == "{":
                    children, properties, index = block(end + 1, True)
                    result.append((token, arguments, children, properties))
                else:
                    index = end
            elif index + 1 < len(tokens) and tokens[index + 1] == ":":
                end = index + 2
                while end < len(tokens) and tokens[end] not in {";", "}"}:
                    end += 1
                if end == len(tokens) or tokens[end] != ";":
                    raise ValueError("unterminated attribute")
                attributes[token] = [name(value) for value in tokens[index + 2:end]]
                index = end + 1
            elif token in {"{", "(", ")"}:
                raise ValueError("malformed group")
            else:
                index += 1
        if nested:
            raise ValueError("unterminated group")
        return result, attributes, index

    return block(0, False)[0]


def liberty_content_errors(macro, text):
    """Validate timing policy and the logical cell/pin interface in one Liberty file."""
    errors = []
    kind = liberty_class(macro.pins, macro.timing_paths)
    if kind == "interface_only" and text and "timing (" in text:
        errors.append("TIM-001: interface_only Liberty contains a timing arc")
    if macro.timing_paths and (not text or "timing (" not in text):
        errors.append("TIM-001: digital timing path has no Liberty timing arc")
    errors.extend(liberty_errors(macro, text))
    return errors


def liberty_errors(macro, text):
    if not text:
        return []
    try:
        libraries = _groups(text)
        cells = [group for library in libraries if library[0] == "library"
                 for group in library[2] if group[0] == "cell"]
    except (ValueError, json.JSONDecodeError) as error:
        return [f"TIM-002: invalid Liberty structure: {error}"]
    if len(cells) != 1 or cells[0][1] != [macro.cell]:
        return [f"TIM-002: Liberty must contain exactly the logical master {macro.cell}"]
    cell = cells[0]
    actual = {}
    errors = []
    for kind, arguments, children, attributes in cell[2]:
        if kind not in {"pin", "pg_pin"}:
            continue
        if len(arguments) != 1 or arguments[0] in actual:
            errors.append("TIM-002: Liberty has duplicate or malformed pin groups")
            continue
        actual[arguments[0]] = (kind, attributes)
    expected = {pin.view_names.get("liberty", pin.name): pin for pin in macro.pins}
    if len(expected) != len(macro.pins) or set(actual) != set(expected):
        errors.append(f"TIM-002: Liberty pins {sorted(actual)} do not match {sorted(expected)}")
    for name, pin in expected.items():
        if name not in actual:
            continue
        kind, attributes = actual[name]
        supply = pin.electrical_type in {"supply", "ground"}
        if kind != ("pg_pin" if supply else "pin"):
            errors.append(f"TIM-002: {name} has the wrong signal/PG pin class")
        if supply:
            required = "primary_power" if pin.electrical_type == "supply" else "primary_ground"
            if attributes.get("pg_type") != [required]:
                errors.append(f"TIM-002: {name} must have pg_type {required}")
        elif attributes.get("direction") != [pin.direction]:
            errors.append(f"TIM-002: {name} direction does not match {pin.direction}")
    return errors
