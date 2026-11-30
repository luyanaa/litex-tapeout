"""Lower LiteX ``$readmemh`` memories into deterministic ROM logic.

LiteX emits every memory with an initialization image as

    reg [31:0] mem[0:1023];
    initial begin
        $readmemh("mem_1.init", mem);
    end

and reads it with ``mem[adr]``.  That image is a *file*, so synthesis silently
drops it unless a ROM macro is bound.  This module rewrites such read-only
memories into an explicit ``case`` lookup function inside the same module:

    // litex-tapeout lowered ROM: name=mem depth=1024 width=32 sha256=...
    function [31:0] mem_rom_read;
        input [9:0] a;
        begin
            case (a)
                10'd0: mem_rom_read = 32'h00000013;
                ...
                default: mem_rom_read = {32{1'bx}};
            endcase
        end
    endfunction

and every ``mem[expr]`` read becomes ``mem_rom_read(expr)``.  The result has
no external file dependency, no memory array and no initial block, so the
image is part of the netlist and can be proven (see ``litex_tapeout.verify.rom``).

Memories with a write port are not lowered (they are not ROMs); they are
externalized with a manifest instead, exactly as before.
"""

import hashlib
import re
from dataclasses import dataclass


_READMEM = re.compile(r'\$readmemh\(\s*"([^"]+)"\s*,\s*([A-Za-z_][A-Za-z0-9_]*)')
_DECL = re.compile(r"reg\s*\[\s*(\d+)\s*:\s*0\s*\]\s*([A-Za-z_][A-Za-z0-9_]*)\s*"
                   r"\[\s*0\s*:\s*(\d+)\s*\]\s*;")


def address_width(depth):
    return max(1, (depth - 1).bit_length())


def parse_init_words(text):
    """Parse the words of a LiteX ``.init`` file (one hex word per line)."""
    words = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("//") or line.startswith("@"):
            continue
        words.append(int(line, 16))
    if not words:
        raise ValueError("empty memory init image")
    return words


def emit_case_function(name, width, depth, words):
    """Deterministic combinational ROM lookup as a Verilog function."""
    if len(words) > depth:
        raise ValueError(f"{name}: image has {len(words)} words, depth is {depth}")
    adr_w = address_width(depth)
    digest = hashlib.sha256(
        b"".join(word.to_bytes((width + 7) // 8, "big") for word in words)).hexdigest()
    lines = [
        f"// litex-tapeout lowered ROM: name={name} depth={depth} width={width} "
        f"words={len(words)} sha256={digest}",
        f"function [{width - 1}:0] {name}_rom_read;",
        f"\tinput [{adr_w - 1}:0] a;",
        "\tbegin",
        "\t\tcase (a)",
    ]
    for adr, word in enumerate(words):
        lines.append(f"\t\t\t{adr_w}'d{adr}: {name}_rom_read = {width}'h{word:0{width // 4}x};")
    lines += [
        f"\t\t\tdefault: {name}_rom_read = {{{width}{{1'bx}}}};",
        "\t\tendcase",
        "\tend",
        "endfunction",
    ]
    return "\n".join(lines)


def _rewrite_reads(text, name, function_name):
    """Rewrite ``name[<expr>]`` reads into ``function_name(<expr>)``."""
    out = []
    index = 0
    pattern = re.compile(rf"\b{re.escape(name)}\s*\[")
    while True:
        match = pattern.search(text, index)
        if match is None:
            out.append(text[index:])
            return "".join(out)
        out.append(text[index:match.start()])
        depth = 0
        position = match.end() - 1
        while position < len(text):
            char = text[position]
            if char == "[":
                depth += 1
            elif char == "]":
                depth -= 1
                if depth == 0:
                    break
            position += 1
        if depth != 0:
            raise ValueError(f"unbalanced brackets after {name}[")
        inner = text[match.end():position]
        out.append(f"{function_name}({inner})")
        index = position + 1


@dataclass(frozen=True)
class LoweredRom:
    name: str
    width: int
    depth: int
    words: tuple
    function: str

    @property
    def sha256(self):
        return hashlib.sha256(
            b"".join(w.to_bytes((self.width + 7) // 8, "big") for w in self.words)).hexdigest()


def lower_memory_init(verilog, data_files):
    """Rewrite read-only ``$readmemh`` memories into case lookups.

    Returns ``(verilog, lowered, externalized)`` where ``externalized`` lists
    ``(filename, content, words, memory_name)`` for memories that have a write
    port and therefore cannot be lowered.
    """
    lowered = []
    externalized = []
    text = verilog
    for match in list(_READMEM.finditer(verilog)):
        filename, name = match.group(1), match.group(2)
        content = data_files[filename]
        words = parse_init_words(content)
        declaration = None
        for candidate in _DECL.finditer(text):
            if candidate.group(2) == name:
                declaration = candidate
                break
        if declaration is None:
            raise ValueError(f"{name}: no 'reg [w:0] {name}[0:depth]' declaration found")
        width = int(declaration.group(1)) + 1
        depth = int(declaration.group(3)) + 1
        # A write port means this is a RAM, not a ROM: keep the manifest path.
        if re.search(rf"\b{re.escape(name)}\s*\[[^\]]*\]\s*<=", text):
            externalized.append((filename, content, len(words), name))
            continue
        function = emit_case_function(name, width, depth, words)
        lowered.append(LoweredRom(name=name, width=width, depth=depth,
                                  words=tuple(words), function=function))
        # Remove the declaration and its initial block, then rewrite the reads.
        text = _remove_initial_block(text, name, filename)
        declaration = _find_declaration(text, name)
        text = text[:declaration.start()] + text[declaration.end():]
        text = _rewrite_reads(text, name, f"{name}_rom_read")
        # Insert the lookup function where the memory used to be declared.
        marker = f"// __LITEX_TAPEOUT_ROM_{name}__"
        text = text[:declaration.start()] + marker + "\n" + text[declaration.start():]
        text = text.replace(marker, function)
    return text, lowered, externalized


def _find_declaration(text, name):
    for candidate in _DECL.finditer(text):
        if candidate.group(2) == name:
            return candidate
    raise ValueError(f"{name}: declaration disappeared during lowering")


def _remove_initial_block(text, name, filename):
    pattern = re.compile(rf'initial\s+begin\s*\n\s*\$readmemh\(\s*"{re.escape(filename)}"\s*,'
                         rf"\s*{re.escape(name)}\s*\);\s*\n\s*end[ \t]*\n")
    new_text, count = pattern.subn("", text)
    if count == 0:
        # tolerate formatting differences but never silently keep the image
        raise ValueError(f"{name}: could not remove the $readmemh initial block")
    return new_text


def externalize_memory_init(verilog, data_files):
    """Strip ``$readmemh`` blocks and record them as a manifest (SIM artifact)."""
    lines = verilog.splitlines()
    out = []
    manifest = []
    index = 0
    while index < len(lines):
        if lines[index].strip() == "initial begin":
            end = index + 1
            while end < len(lines) and lines[end].strip() != "end":
                end += 1
            if end < len(lines):
                body = lines[index + 1:end]
                matches = [_READMEM.search(line) for line in body]
                if body and any(matches) and all(not line.strip() or match
                                                 for line, match in zip(body, matches)):
                    for match in matches:
                        if match is None:
                            continue
                        filename, name = match.group(1), match.group(2)
                        content = data_files[filename]
                        words = len(parse_init_words(content))
                        manifest.append((filename, content, words, name))
                        out.append(f"// ASIC_MEMORY_INIT file={filename} memory={name} words={words}")
                    out.append("// Synthesis ignores this memory image. "
                               "Load it through the ASIC ROM/SRAM flow.")
                    index = end + 1
                    continue
        match = _READMEM.search(lines[index])
        if match and lines[index].strip().startswith("initial"):
            filename, name = match.group(1), match.group(2)
            content = data_files[filename]
            words = len(parse_init_words(content))
            manifest.append((filename, content, words, name))
            out.append(f"// ASIC_MEMORY_INIT file={filename} memory={name} words={words}")
            index += 1
            continue
        out.append(lines[index])
        index += 1
    return "\n".join(out) + "\n", manifest
