"""Replay ATPG vectors on the chained netlist, with the real library cells.

`sdff_cut` turns the design into a truth table: every scan flop becomes a `.d`
input and a `.q` output, and each hard macro becomes a group of pins.  A test
vector is therefore a complete assignment of that truth table, and checking one
means:

1. load the `.q` values into the chain (that is what the chain is for),
2. let the combinational cloud settle and compare the primary output and the
   macro pins the design drives,
3. capture (one clock with ``scan_enable`` low) and shift out: what comes out
   is each flop's captured ``.d``, in chain order.

Everything is compared against the vector's own bits, so nothing here trusts a
number that the ATPG tool did not produce.  The chain is exercised as a chain --
2602 shifts in, 2602 shifts out -- which is also the check `ValidateChain` is
for: a duplicated, missing or mis-ordered stage shows up as a mismatch.

Two things the vectors do not tell you, and this module decides explicitly:

* ``sys_rst`` is a primary input in the cutaway, so a vector may ask for reset.
  Asserting it asynchronously clears the flops and makes shifting impossible, so
  those vectors are skipped and counted (`skipped_reset`) rather than silently
  dropped;
* the macros' *outputs* are primary inputs of the cutaway -- ATPG was free to
  choose them.  The replay drives them from the vector (through a simulation
  model whose output register the testbench sets), which is the same
  macro-bypass a scan test uses.

A test vector file holds inputs only, so the outputs it must produce come from
`quaigh sim` -- the same golden file the flow uses to validate the patterns.

The cells are simulated from the library's own Verilog models, not from a
behavioural stand-in, so the scan muxing and the reset polarity are the ones
that will be manufactured.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from ..ip.ihp_sram import _SIGNAL_PORTS, MACRO
from . import scan_chain

__all__ = [
    "BenchPorts",
    "VectorPlan",
    "bench_ports",
    "vectors",
    "pin_map",
    "plan",
    "sram_model",
    "testbench",
    "command",
    "results",
    "shift_check",
    "prepare_models",
    "ARTIFACTS",
]

#: Files this step writes into the run directory.
ARTIFACTS = {
    "shift_in": "chain-sim-shift-in.txt",
    "capture": "chain-sim-capture.txt",
    "macro_drive": "chain-sim-macro-drive.txt",
    "macro_expect": "chain-sim-macro-expect.txt",
    "primary": "chain-sim-primary.txt",
    "po": "chain-sim-po.txt",
    "plan": "chain-sim-plan.json",
    "testbench": "chain-sim-tb.v",
    "model": "chain-sim-sram.v",
    "pattern": "8-chain-sim-pattern.txt",
    "shift_tb": "8-chain-sim-shift-tb.v",
    "log": "8-chain-sim.log",
    "results": "8-chain-sim.json",
}

#: The primary input and the primary output of the design itself (the ones that
#: are not scan or macro pins).
PRIMARY_INPUTS = ("serial_rx", "sys_rst")
PRIMARY_OUTPUTS = ("serial_tx",)
RESET_INPUT = "sys_rst"

#: A cutaway pin that belongs to a hard macro: ``u_ram/A_DOUT[3]``, or
#: ``u_ram/A_MEN`` when the pin is one bit wide.
_MACRO_PIN_RE = re.compile(r"^(\w+)/(\w+)(?:\[(\d+)\])?$")


@dataclass(frozen=True)
class BenchPorts:
    inputs: tuple
    outputs: tuple

    @property
    def state(self):
        """``{cell: input index}`` for the flops' ``.q`` pins."""

        return {name[:-2]: index for index, name in enumerate(self.inputs)
                if name.endswith(".q")}

    @property
    def capture(self):
        """``{cell: output index}`` for the flops' ``.d`` pins."""

        return {name[:-2]: index for index, name in enumerate(self.outputs)
                if name.endswith(".d")}

    @property
    def macro_drive(self):
        """``[(instance, pin, bit, input index)]`` -- macro outputs ATPG chose."""

        found = []
        for index, name in enumerate(self.inputs):
            match = _MACRO_PIN_RE.match(name)
            if match:
                found.append((match.group(1), match.group(2),
                              int(match.group(3) or 0), index))
        return found

    @property
    def macro_expect(self):
        """``[(instance, pin, bit, output index)]`` -- macro inputs to compare."""

        found = []
        for index, name in enumerate(self.outputs):
            match = _MACRO_PIN_RE.match(name)
            if match:
                found.append((match.group(1), match.group(2),
                              int(match.group(3) or 0), index))
        return found

    @property
    def primary_inputs(self):
        return {name: index for index, name in enumerate(self.inputs)
                if name in PRIMARY_INPUTS}

    @property
    def primary_outputs(self):
        return {name: index for index, name in enumerate(self.outputs)
                if name in PRIMARY_OUTPUTS}


def bench_ports(bench_text):
    """The BENCH port order, which is the order the test vectors are in."""

    if not bench_text:
        raise ValueError("empty BENCH file")
    inputs = tuple(re.findall(r"^INPUT\(([^)]+)\)", bench_text, re.MULTILINE))
    outputs = tuple(re.findall(r"^OUTPUT\(([^)]+)\)", bench_text, re.MULTILINE))
    if not inputs or not outputs:
        raise ValueError("no INPUT/OUTPUT lines in the BENCH file")
    return BenchPorts(inputs, outputs)


def vectors(tv_text):
    """``[(index, bits)]`` from a quaigh test vector file."""

    found = []
    for line in (tv_text or "").splitlines():
        match = re.match(r"^(\d+): ([01]+)$", line.strip())
        if match:
            found.append((int(match.group(1)), match.group(2)))
    return found


def pin_map(ports):
    """The macro pins, by role, with their bit positions in the vector.

    A pin is *driven* when the cutaway reads it (a macro output) and *compared*
    when the cutaway drives it (a macro input).
    """

    drive = {}
    for instance, pin, bit, index in ports.macro_drive:
        drive.setdefault(f"{instance}/{pin}", {})[bit] = index
    expect = {}
    for instance, pin, bit, index in ports.macro_expect:
        expect.setdefault(f"{instance}/{pin}", {})[bit] = index
    return {"drive": drive, "expect": expect}


#: A gate line of a BENCH file: ``out = GATE(in, in, ...)``.
_GATE_RE = re.compile(r"^(\S+)\s*=\s*([A-Z0-9_]+)\((.*)\)$")

#: The one input a replay cannot supply from the vector: it drives the clock.
CLOCK_INPUT = "sys_clk"


def clock_driven(bench_text, clock=CLOCK_INPUT):
    """Macro pins the design drives from the clock alone.

    A replay drives `sys_clk` with its own clock, so the vector's bit for
    `sys_clk` is meaningless and any pin whose cone is just that bit cannot be
    compared.  Measured: `u_ram/A_CLK` and `u_rom/A_CLK` are `BUF(sys_clk)` in
    the cutaway, and comparing them cost 16 of 35028 checks for nothing.
    """

    graph = {}
    for line in (bench_text or "").splitlines():
        match = _GATE_RE.match(line.strip())
        if match:
            graph[match.group(1)] = [item.strip() for item in match.group(3).split(",")
                                     if item.strip()]

    memo = {}

    def support(node, stack=frozenset()):
        if node in memo:
            return memo[node]
        if node in stack:
            return frozenset()
        args = graph.get(node)
        if args is None:
            result = frozenset((node,))
        else:
            acc = set()
            for arg in args:
                acc |= support(arg, stack | {node})
            result = frozenset(acc)
        memo[node] = result
        return result

    outputs = re.findall(r"^OUTPUT\(([^)]+)\)", bench_text or "", re.MULTILINE)
    return {name for name in outputs
            if _MACRO_PIN_RE.match(name)
            and support(name)
            and support(name) <= {clock}}


@dataclass(frozen=True)
class VectorPlan:
    """The bit strings one simulation run needs, plus what was skipped."""

    chain: tuple
    shift_in: list = field(default_factory=list)
    capture: list = field(default_factory=list)
    macro_drive: list = field(default_factory=list)
    macro_expect: list = field(default_factory=list)
    primary: list = field(default_factory=list)
    po: list = field(default_factory=list)
    skipped_reset: int = 0
    skipped_length: int = 0
    skipped_golden: int = 0
    clock_pins: tuple = ()

    @property
    def patterns(self):
        return len(self.shift_in)

    def summary(self):
        return {"patterns": self.patterns, "chain": len(self.chain),
                "skipped_reset": self.skipped_reset,
                "skipped_length": self.skipped_length,
                "skipped_golden": self.skipped_golden,
                "macro_drive_bits": len(self.macro_drive[0]) if self.macro_drive else 0,
                "macro_expect_bits": (len(self.macro_expect[0])
                                      if self.macro_expect else 0),
                "clock_pins": list(self.clock_pins)}


def plan(bench_text, tv_text, golden_text, chain, limit=None):
    """Turn vectors into the shift/compare strings the testbench consumes.

    ``tv_text`` holds the inputs and ``golden_text`` what ``quaigh sim`` made of
    them: a test vector file has no outputs in it, so the expected ``.d``
    values, macro pins and primary output all come from the golden file.  A
    vector with no golden line is counted, not assumed correct.

    ``chain`` is the instance order of ``chain.yml``: the first instance is the
    one next to ``scan_in``.  The state is shifted in **last stage first**
    (the first bit on ``scan_in`` ends up in the last cell), and shifting out
    returns ``.d`` values in the same reversed order -- an off-by-one in either
    direction shows up as every bit mismatching, which is the point.
    """

    ports = bench_ports(bench_text)
    state, capture = ports.state, ports.capture
    in_chain = [cell for cell in chain if cell in state and cell in capture]
    if not in_chain:
        raise ValueError("no vector port matches a chain instance: the chain "
                         "and the cutaway are from different runs")

    drive = pin_map(ports)["drive"]
    expect = pin_map(ports)["expect"]
    # a pin the design drives from the clock itself cannot be compared: the
    # replay supplies its own clock, so the vector's `sys_clk` bit means nothing
    skipped_pins = clock_driven(bench_text)
    expect = {name: bits for name, bits in expect.items() if name not in skipped_pins}
    # the testbench lays its columns out in plain pin-name order; a different
    # order here silently swaps whole buses (u_ram's data for u_rom's)
    drive_names = sorted(drive)
    expect_names = sorted(expect)

    golden = dict(vectors(golden_text))
    shift_in, capture_bits, macro_drive, macro_expect = [], [], [], []
    primary_bits, po_bits = [], []
    skipped_reset = skipped_length = skipped_golden = 0
    primary = ports.primary_inputs
    for index, bits in vectors(tv_text):
        expected = golden.get(index)
        if expected is None or len(expected) != len(ports.outputs):
            skipped_golden += 1
            continue
        if len(bits) != len(ports.inputs):
            skipped_length += 1
            continue
        if RESET_INPUT in primary and bits[primary[RESET_INPUT]] == "1":
            # an asserted reset clears the chain asynchronously; there is no
            # honest way to shift a state in while that is held
            skipped_reset += 1
            continue
        shift_in.append("".join(bits[state[cell]] for cell in reversed(in_chain)))
        capture_bits.append("".join(expected[capture[cell]]
                                    for cell in reversed(in_chain)))
        # ascending bit order within each pin: string position `offset + bit`
        # is that pin's bit `bit`, which is what both the `+:` drive slice and
        # the per-bit comparison in the testbench index
        macro_drive.append("".join(
            "".join(bits[drive[name][bit]] for bit in range(max(drive[name]) + 1))
            for name in drive_names))
        macro_expect.append("".join(
            "".join(expected[expect[name][bit]]
                    for bit in range(max(expect[name]) + 1))
            for name in expect_names))
        primary_bits.append("".join(bits[primary[name]] for name in PRIMARY_INPUTS))
        po_bits.append("".join(expected[ports.primary_outputs[name]]
                               for name in PRIMARY_OUTPUTS))
        if limit is not None and len(shift_in) >= limit:
            break
    return VectorPlan(chain=tuple(in_chain), shift_in=shift_in, capture=capture_bits,
                      macro_drive=macro_drive, macro_expect=macro_expect,
                      primary=primary_bits, po=po_bits,
                      skipped_reset=skipped_reset, skipped_length=skipped_length,
                      skipped_golden=skipped_golden,
                      clock_pins=tuple(sorted(skipped_pins)))


def sram_model(module=MACRO):
    """A simulation model of the SRAM macro whose output the testbench drives.

    The macro's *output* was a primary input for ATPG, so the replay has to be
    able to put any value on it.  A register exposed hierarchically is enough,
    and it keeps the model's other pins inert instead of pretending to be a
    memory.
    """

    ports = []
    for direction, name, width in _SIGNAL_PORTS:
        span = f"[{width - 1}:0] " if width > 1 else ""
        if direction == "output":
            # every output has to be declared, or the netlist will not
            # elaborate against this model
            ports.append(f"  output wire {span}{name}")
        elif direction == "input":
            ports.append(f"  input  wire {span}{name}")
    texts = [f"module {module} ("]
    text = texts
    text.append(",\n".join(ports))
    text.append(");")
    text.append("")
    text.append("  // driven by the testbench: ATPG treated this as a primary input")
    text.append("  reg [31:0] dout_reg;")
    text.append("  assign A_DOUT = dout_reg;")
    text.append("")
    return "\n".join(text) + "\nendmodule\n"


def _groups(pins):
    """``[(instance, pin, width, offset)]`` for a flat string of pin bits."""

    groups, offset = [], 0
    for name in sorted(pins):
        instance, pin = name.split("/")
        width = max(pins[name]) + 1
        groups.append((instance, pin, width, offset))
        offset += width
    return groups, offset


def testbench(plan_, drive_pins, expect_pins, *, clock_period_ns=20):
    """The Verilog testbench: shift in, compare, capture, shift out.

    Generated rather than checked in because the pin lists come from the run:
    a macro whose pins change changes the testbench, not a hand-maintained copy.
    """

    chain_bits = len(plan_.chain)
    patterns = plan_.patterns
    drive, drive_bits = _groups(drive_pins)
    expect, expect_bits = _groups(expect_pins)
    lines = [
        "`timescale 1ns/1ps",
        "// generated by litex_tapeout.flow.chain_sim -- do not edit",
        "module tb;",
        f"  localparam integer CHAIN = {chain_bits};",
        f"  localparam integer PATTERNS = {patterns};",
        "",
        "  reg clk = 0;",
        "  reg sys_rst = 1;",
        "  reg serial_rx = 0;",
        "  reg scan_enable = 0;",
        "  reg scan_in = 0;",
        "  wire serial_tx;",
        "  wire scan_out;",
        "",
        f"  always #{clock_period_ns // 2} clk = ~clk;",
        "",
        "  vexriscv dut (",
        "    .sys_clk(clk),",
        "    .sys_rst(sys_rst),",
        "    .serial_rx(serial_rx),",
        "    .serial_tx(serial_tx),",
        "    .scan_enable(scan_enable),",
        "    .scan_in(scan_in),",
        "    .scan_out(scan_out)",
        "  );",
        "",
        # ascending ranges, every one of them: `$readmemb` fills the leftmost
        # character into the leftmost bit of a vector, so only an ascending
        # range makes string index == bit index.  `[1:0]` here once drove
        # `sys_rst` from the vector's `serial_rx` bit and turned every
        # reset-sensitive cone into a mismatch.
        "  reg [0:CHAIN-1] shift_in [0:PATTERNS-1];",
        "  reg [0:CHAIN-1] capture  [0:PATTERNS-1];",
        f"  reg [0:{max(drive_bits - 1, 0)}] macro_drive [0:PATTERNS-1];",
        f"  reg [0:{max(expect_bits - 1, 0)}] macro_expect [0:PATTERNS-1];",
        "  reg [0:1] primary [0:PATTERNS-1];",
        "  reg po [0:PATTERNS-1];",
        "",
        "  integer k, i, mismatches, checks;",
        "  reg bit_value;",
        "",
        "  initial begin",
        f'    $readmemb("{ARTIFACTS["shift_in"]}", shift_in);',
        f'    $readmemb("{ARTIFACTS["capture"]}", capture);',
        f'    $readmemb("{ARTIFACTS["macro_drive"]}", macro_drive);',
        f'    $readmemb("{ARTIFACTS["macro_expect"]}", macro_expect);',
        f'    $readmemb("{ARTIFACTS["primary"]}", primary);',
        f'    $readmemb("{ARTIFACTS["po"]}", po);',
        "    mismatches = 0;",
        "    checks = 0;",
        "",
        "    sys_rst = 1;",
        "    repeat (4) @(posedge clk);",
        "    @(negedge clk);",
        "    sys_rst = 0;",
        "    @(negedge clk);",
        "",
        "    for (k = 0; k < PATTERNS; k = k + 1) begin",
        "      @(negedge clk);",
        "      // macro outputs are ATPG inputs: put the vector's value on them",
    ]
    for instance, pin, width, offset in drive:
        if pin != "A_DOUT":
            lines.append(f"      // {instance}/{pin} has no simulation driver")
            continue
        # one bit at a time: a part-select would have to agree with the model
        # register's direction, and `macro_drive` is declared ascending while
        # `dout_reg` descends, so `[offset +: width]` puts string position 0 on
        # bit 31.  Measured: that reversal is what made the design read a
        # different ROM word than the vector asked for.
        for bit in range(width):
            lines.append(f"      dut.{instance}.dout_reg[{bit}] = "
                         f"macro_drive[k][{offset + bit}];")
    lines += [
        "      serial_rx = primary[k][0];",
        "      sys_rst = primary[k][1];",
        "",
        "      // shift the state in: the first bit on scan_in ends up last.",
        "      // every drive below lands on a falling edge, so the DUT samples a",
        "      // value that has been stable for half a period -- assigning at a",
        "      // rising edge puts the testbench and the flop in the same region",
        "      scan_enable = 1;",
        "      for (i = 0; i < CHAIN; i = i + 1) begin",
        "        scan_in = shift_in[k][i];",
        "        @(posedge clk);",
        "        @(negedge clk);",
        "      end",
        "",
        "      // the cloud is settled now (we are on a falling edge): compare what",
        "      // the design drives",
        "      checks = checks + 1;",
        "      if (serial_tx !== po[k]) begin",
        "        mismatches = mismatches + 1;",
        '        $display("CHAIN_SIM_MISMATCH k=%0d pin=serial_tx", k);',
        "      end",
    ]
    for instance, pin, width, offset in expect:
        for bit in range(width - 1, -1, -1):
            index = offset + bit
            # a 1-bit pin has no index to select
            signal = (f"dut.{instance}.{pin}[{bit}]" if width > 1
                      else f"dut.{instance}.{pin}")
            lines += [
                "      checks = checks + 1;",
                f"      if ({signal} !== macro_expect[k][{index}]) begin",
                "        mismatches = mismatches + 1;",
                f'        $display("CHAIN_SIM_MISMATCH k=%0d pin={instance}/{pin}[{bit}]", k);',
                "      end",
            ]
    lines += [
        "",
        "      // capture, then shift out: what comes out is each captured .d.",
        "      // exactly one rising edge with the mux in function mode, and the",
        "      // mux is re-armed on the following falling edge, not at the edge",
        "      scan_enable = 0;",
        "      @(posedge clk);",
        "      @(negedge clk);",
        "      scan_enable = 1;",
        "      for (i = 0; i < CHAIN; i = i + 1) begin",
        "        checks = checks + 1;",
        "        if (scan_out !== capture[k][i]) begin",
        "          mismatches = mismatches + 1;",
        '          $display("CHAIN_SIM_MISMATCH k=%0d stage=%0d", k, i);',
        "        end",
        "        @(posedge clk);",
        "        @(negedge clk);",
        "      end",
        "    end",
        "",
        '    $display("CHAIN_SIM patterns=%0d checks=%0d mismatches=%0d",',
        "             PATTERNS, checks, mismatches);",
        "    $finish;",
        "  end",
        "endmodule",
    ]
    return "\n".join(lines) + "\n"


def write(out_dir, bench_text, tv_text, golden_text, chain, *, limit=None):
    """Write the testbench, its data files and the model; return the plan."""

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    plan_ = plan(bench_text, tv_text, golden_text, chain, limit=limit)
    ports = bench_ports(bench_text)
    pins = pin_map(ports)
    for key, values in (("shift_in", plan_.shift_in), ("capture", plan_.capture),
                        ("macro_drive", plan_.macro_drive),
                        ("macro_expect", plan_.macro_expect),
                        ("primary", plan_.primary), ("po", plan_.po)):
        (out / ARTIFACTS[key]).write_text("".join(v + "\n" for v in values),
                                          encoding="utf-8")
    compared = {name: bits for name, bits in pins["expect"].items()
                if name not in plan_.clock_pins}
    (out / ARTIFACTS["testbench"]).write_text(
        testbench(plan_, pins["drive"], compared), encoding="utf-8")
    (out / ARTIFACTS["model"]).write_text(sram_model(), encoding="utf-8")
    (out / ARTIFACTS["plan"]).write_text(
        json.dumps(plan_.summary(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return plan_


def shift_check(out_dir, chain_bits, *, clock_period_ns=20):
    """A testbench that only shifts: load a pattern, shift it straight back out.

    This exists because a replay that mismatches has two very different causes,
    and they must not be confused: the chain (or this testbench's handling of it)
    is not shifting what it is told, or the vector is not describing the circuit
    that was built.  A pattern that comes back unchanged proves the first half;
    anything else is a plumbing bug and makes every replay number meaningless.

    The pattern alternates, which is what catches a reversed shift order: a
    reversed alternating pattern is its own inverse under a one-bit rotation, so
    a mismatch is visible at the first stage rather than hidden in a run of
    identical bits.
    """

    out = Path(out_dir)
    pattern = "10" * (chain_bits // 2) + ("1" if chain_bits % 2 else "")
    (out / ARTIFACTS["pattern"]).write_text(pattern + "\n", encoding="utf-8")
    lines = [
        "`timescale 1ns/1ps",
        "// generated by litex_tapeout.flow.chain_sim -- shift self-check",
        "module tb;",
        f"  localparam integer CHAIN = {chain_bits};",
        "  reg clk = 0;",
        "  reg sys_rst = 0;",
        "  reg serial_rx = 0;",
        "  reg scan_enable = 0;",
        "  reg scan_in = 0;",
        "  wire serial_tx;",
        "  wire scan_out;",
        f"  always #{clock_period_ns // 2} clk = ~clk;",
        "  vexriscv dut (",
        "    .sys_clk(clk),",
        "    .sys_rst(sys_rst),",
        "    .serial_rx(serial_rx),",
        "    .serial_tx(serial_tx),",
        "    .scan_enable(scan_enable),",
        "    .scan_in(scan_in),",
        "    .scan_out(scan_out)",
        "  );",
        "  reg [0:CHAIN-1] pattern [0:0];",
        "  integer i, mismatches;",
        "  initial begin",
        f'    $readmemb("{ARTIFACTS["pattern"]}", pattern);',
        "    mismatches = 0;",
        "    scan_enable = 1;",
        "    for (i = 0; i < CHAIN; i = i + 1) begin",
        "      scan_in = pattern[0][i];",
        "      @(posedge clk);",
        "    end",
        "    for (i = 0; i < CHAIN; i = i + 1) begin",
        "      @(negedge clk);",
        "      if (scan_out !== pattern[0][i]) begin",
        "        mismatches = mismatches + 1;",
        '        if (mismatches < 8) $display("SHIFT_MISMATCH stage=%0d expected=%b got=%b", i, pattern[0][i], scan_out);',
        "      end",
        "      @(posedge clk);",
        "    end",
        '    $display("CHAIN_SIM patterns=1 checks=%0d mismatches=%0d", CHAIN, mismatches);',
        "    $finish;",
        "  end",
        "endmodule",
    ]
    (out / ARTIFACTS["shift_tb"]).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out / ARTIFACTS["shift_tb"]


#: ``wire delayed_CLK, delayed_D;`` in the library models: the nets a
#: `specify` block is supposed to drive.
_DELAYED_RE = re.compile(r"^\s*wire\s+(delayed_\w+(?:\s*,\s*delayed_\w+)*)\s*;")


def prepare_models(library_models, out_dir):
    """Copy the library models with their ``specify`` delays tied off.

    The IHP models are written for a simulator with timing checks: each cell
    drives its behaviour through ``delayed_CLK``/``delayed_D``/... nets that a
    ``specify`` block is supposed to fill.  Icarus Verilog says so on every file
    ("Timing checks are not supported and delayed signal ... will not be
    driven") and then every cell evaluates to ``x`` -- measured: a scan flop
    with proper stimulus stays ``x`` forever, which is what made the first
    replay mismatches meaningless rather than wrong.

    Tying each delayed net to its source keeps the cell's logical behaviour and
    drops only the timing, which is what a functional scan test needs and what
    this flow can honestly claim.  Timing sign-off is a different step.
    """

    out = Path(out_dir)
    written = []
    for source in library_models:
        source = Path(source)
        lines, tied = [], 0
        for line in source.read_text(encoding="utf-8", errors="replace").splitlines():
            lines.append(line)
            match = _DELAYED_RE.match(line)
            if match:
                for name in (item.strip() for item in match.group(1).split(",")):
                    lines.append(f"    assign {name} = {name[len('delayed_'):]};"
                                 "  // no specify support: delay dropped")
                    tied += 1
        target = out / f"chain-sim-{source.name}"
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        written.append(target)
    return written


def command(out_dir, *, netlist, library_models, run_dir=None,
            testbench=None, binary="chain-sim.vvp", log=None):
    """Compile and run a testbench with iverilog, against patched cell models.

    ``library_models`` are the PDK's own Verilog models; they are copied with
    their timing nets tied off first (`prepare_models`), because without that
    every cell evaluates to ``x`` and the whole run measures nothing.
    """

    out = Path(run_dir if run_dir is not None else out_dir)
    models = prepare_models([Path(model) for model in library_models], out)
    testbench = ARTIFACTS["testbench"] if testbench is None else testbench
    log = ARTIFACTS["log"] if log is None else log
    return (
        f"cd {out} && iverilog -g2012 -o {binary} "
        f"{testbench} {netlist} {ARTIFACTS['model']} "
        + " ".join(model.name for model in models)
        + f" && vvp {binary} > {log} 2>&1"
    )


def results(log_text):
    """What the simulation reported, or ``None`` if it never got that far."""

    if not log_text:
        return None
    match = re.search(r"CHAIN_SIM patterns=(\d+) checks=(\d+) mismatches=(\d+)",
                      log_text)
    if not match:
        return None
    return {"patterns": int(match.group(1)), "checks": int(match.group(2)),
            "mismatches": int(match.group(3))}
