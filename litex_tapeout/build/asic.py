#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import os
import re
import subprocess

from migen import Instance, Module, Signal
from migen.genlib.resetsync import AsyncResetSynchronizer

from litex.build.generic_platform import GenericPlatform
from litex.build.generic_toolchain import GenericToolchain
from litex.build.tools import write_to_file

from litex_tapeout.build.rom_lowering import (
    externalize_memory_init,
    lower_memory_init,
)
from litex_tapeout.ip.clocking import ClockInverter
from litex_tapeout.pdk import DEFAULT_PROCESS, clock_inverter_cell


_RESET_SYNC_MODULE = """
// Asynchronous assert, synchronous deassert reset synchroniser for the ASIC
// flow.  Both flops are marked async_reg so synthesis and PnR keep them as a
// pair rather than retiming one of them into ordinary logic.
module litex_tapeout_reset_sync (
    input  wire clk,
    input  wire arst,
    output wire rst
);
    (* async_reg = "true", keep = "true", no_scan = "true", dft_exclude_reason = "reset_synchronizer" *) reg meta;
    (* async_reg = "true", keep = "true", no_scan = "true", dft_exclude_reason = "reset_synchronizer" *) reg sync;
    always @(posedge clk or posedge arst) begin
        if (arst) begin
            meta <= 1'b1;
            sync <= 1'b1;
        end else begin
            meta <= 1'b0;
            sync <= meta;
        end
    end
    assign rst = sync;
endmodule
"""


# Test-access registers run on TCK, the inverted TCK, or the BIST clock.  They
# are the mechanism that drives scan, not functional state that ATPG should
# scan; leaving them in the chain splits it by clock edge and, with a single
# scan_in/scan_out pair, makes the chain planner refuse to stitch.  Marking the
# names here covers the direct, one-bit registers; Difetto also excludes whole
# clock domains by net (DFT_SCAN_EXCLUDE_CLOCKS), which is what survives
# synthesis renaming and ``splitnets`` for vectors and nested test logic.
_TEST_LOGIC_PREFIXES = (
    "tap_",
    "asicjtagtap_",
    "control_cdc_",
    "teststatuscdc_",
    "testmodecontroller_",
    "mbist_ram_",
    "mbist_rom_",
    "phy_",
    "test_mode_",
)

_NO_SCAN_REG = re.compile(
    r"^(?P<indent>[ \t]*)(?P<attrs>(?:\(\*[^*]*\*\)\s*)*)reg"
    r"(?P<rest>\s+(?:\[[^\]]+\]\s+)?(?P<name>[A-Za-z_]\w*)\s*;)",
    re.MULTILINE,
)


def mark_test_logic_no_scan(source):
    """Add ``no_scan`` to test-access registers in generated Verilog."""

    def replace(match):
        if not match.group("name").startswith(_TEST_LOGIC_PREFIXES):
            return match.group(0)
        attrs = match.group("attrs")
        if "no_scan" in attrs:
            return match.group(0)
        return (f'{match.group("indent")}{attrs}'
                f'(* no_scan = 1, dft_exclude_reason = "test_logic" *)'
                f' reg{match.group("rest")}')

    return _NO_SCAN_REG.sub(replace, source)


class ASICAsyncResetSynchronizerImpl(Module):
    """Lower migen's ``AsyncResetSynchronizer`` to the ASIC blackbox above."""

    def __init__(self, cd, async_reset):
        rst = Signal()
        self.specials += Instance(
            "litex_tapeout_reset_sync",
            i_clk=cd.clk,
            i_arst=async_reset,
            o_rst=rst,
        )
        self.comb += cd.rst.eq(rst)


class ASICAsyncResetSynchronizer:
    @staticmethod
    def lower(dr):
        return ASICAsyncResetSynchronizerImpl(dr.cd, dr.async_reset)


class ASICClockInverterImpl(Module):
    """One hard library inverter driving the inverted clock net.

    ABC cannot clone a liberty cell instance, so the net keeps a single driver
    and every sink stays on it.  That is what makes
    ``create_generated_clock ... [get_nets {<net>}]`` bind to something real,
    and it is also what keeps TritonCTS from walking into a loadless net.
    """

    def __init__(self, clk_in, clk_out, cell):
        master, in_pin, out_pin = cell
        self.specials += Instance(
            master,
            **{f"i_{in_pin}": clk_in, f"o_{out_pin}": clk_out},
        )


class ASICClockInverter:
    """ASIC lowering for :class:`litex_tapeout.ip.clocking.ClockInverter`.

    ``lower`` is a plain function of the instance, so the PDK cell has to come
    from somewhere else; :class:`ASICToolchain` carries it and
    :meth:`ASICPlatform.get_verilog` installs the bound override.
    """

    def __init__(self, cell):
        self.cell = cell

    def lower(self, dr):
        return ASICClockInverterImpl(dr.clk_in, dr.clk_out, self.cell)


asic_special_overrides = {
    AsyncResetSynchronizer: ASICAsyncResetSynchronizer,
}


#: How migen attribute names become Verilog attributes.
#:
#: LiteX's Verilog writer resolves a string attribute through
#: ``attr_translate.get(name)`` and *drops it silently* when the key is absent.
#: ``GenericToolchain`` declares a table but never hands it to ``get_verilog``,
#: so every ``signal.attr.add("keep")`` and ``attr.add("async_reg")`` in this
#: repository used to disappear from the generated RTL.  That is not cosmetic:
#: it removed the only thing stopping ``opt_clean`` from deleting the nets DFT
#: insertion binds to, and it left the 2-FF synchronisers unmarked for STA.
#: Anything added here is emitted; anything omitted stays invisible, so the
#: table is deliberately small and each entry is a synthesis directive.
ASIC_ATTR_TRANSLATE = {
    "keep": ("keep", "true"),
    "async_reg": ("async_reg", "true"),
    "dont_touch": ("dont_touch", "true"),
    "no_scan": ("no_scan", "true"),
}


class ASICToolchain(GenericToolchain):
    """Generate ASIC Verilog and SDC without invoking an FPGA vendor flow.

    ``memory_init`` selects what happens to LiteX ``$readmemh`` images:

    - ``"external"`` — strip the image and record a manifest (a simulation
      artifact; loading it into a macro is a separate flow step),
    - ``"readmemh"`` — keep it (simulation only, rejected by ``legalize``),
    - ``"lower"`` — rewrite read-only memories into deterministic ``case``
      lookup logic so the image is part of the netlist (see
      ``litex_tapeout.build.rom_lowering`` and ``verify_roms``).
    """

    supported_build_backend = ["litex"]

    def __init__(self, memory_init="external", process=DEFAULT_PROCESS):
        super().__init__()
        if memory_init not in ("external", "readmemh", "lower"):
            raise ValueError("memory_init must be 'external', 'readmemh' or 'lower'.")
        self.memory_init = memory_init
        self.process = process
        self.clock_inverter = clock_inverter_cell(process)
        self.generated_clocks = []
        self.memory_manifest = []
        self.lowered_memories = []
        self.max_delays = []
        self.bus_skews = []
        self.pin_false_paths = []
        self.hold_through_false_paths = []
        self.hold_false_paths = []
        self.max_transition = None
        self.generated_source = None

    def build_io_constraints(self):
        lines = [
            "# Port manifest generated by litex-tapeout.",
            "# Physical pads, LEF placement, and IO cells are intentionally not assigned here.",
        ]
        for signal, pins, _others, _resource in self.named_sc:
            lines.append(f"# port {signal} pins={','.join(pins)}")
        write_to_file(f"{self._build_name}.ports", "\n".join(lines) + "\n")
        return (f"{self._build_name}.ports", "PORTS")

    def build_timing_constraints(self, vns):
        lines = [
            "# SDC generated by litex-tapeout.",
            "# Periods are nanoseconds. This is a first-pass constraint, not signoff.",
        ]
        if self.max_transition is not None:
            # Emitted here, not left to the flow configuration: LibreLane only
            # applies ``MAX_TRANSITION_CONSTRAINT`` inside its fallback SDC,
            # and a design that supplies its own PnR/SIGNOFF SDC never reads
            # that file, so the variable is silently inert.  The resizer then
            # works to the Liberty maximum, which for sg13cmos5l is the slowest
            # index of its own delay tables (2.5074 ns): 1-2 ns slews survive
            # and a shared control net turns into a 20+ stage buf_1 repeater
            # chain of ~0.5 ns per stage at the slow corner.
            lines.append(
                f"set_max_transition {self.max_transition:.3f} [current_design]")
        names = {}
        port_names = set()
        for clock, (period, name) in sorted(self.clocks.items(), key=lambda item: item[0].duid):
            net_name = vns.get_name(clock)
            clock_name = net_name if name is None else name
            names[clock] = clock_name
            is_port = any(signal == net_name for signal, _pins, _others, _resource in self.named_sc)
            collection = "ports" if is_port else "nets"
            if is_port:
                port_names.add(net_name)
            lines.append(
                f"create_clock -name {clock_name} -period {period:.3f} "
                f"[get_{collection} {{{net_name}}}]"
            )

        def constraint_name(value):
            if isinstance(value, str):
                return value
            return names.get(value, vns.get_name(value))

        clock_names = set(names.values())
        for source, destination in sorted(self.false_paths, key=lambda item: tuple(map(constraint_name, item))):
            lines.append(
                "set_false_path "
                f"-from [get_clocks {{{constraint_name(source)}}}] "
                f"-to [get_clocks {{{constraint_name(destination)}}}]"
            )
        for source, destination in sorted(self.pin_false_paths,
                                          key=lambda item: (item[0], constraint_name(item[1]))):
            pins = " ".join(source)
            lines.append(
                "set_false_path "
                f"-from [get_pins {{{pins}}}] "
                f"-to [get_clocks {{{constraint_name(destination)}}}]"
            )
        for source, destination, delay, datapath_only in sorted(
                self.max_delays,
                key=lambda item: tuple(map(constraint_name, item[:2]))):
            # OpenSTA has no ``-datapath_only``; ``-ignore_clock_latency`` is
            # its data-path-only form.  An unknown flag is not a warning, it
            # aborts the PnR run, so the flag has to be one OpenSTA accepts.
            option = "-ignore_clock_latency " if datapath_only else ""
            lines.append(
                f"set_max_delay {option}{delay:.3f} "
                f"-from [get_clocks {{{constraint_name(source)}}}] "
                f"-to [get_clocks {{{constraint_name(destination)}}}]"
            )
        for source, destination, nets in sorted(
                self.hold_through_false_paths,
                key=lambda item: tuple(map(constraint_name, item[:2]))):
            # A quasi-static snapshot bus: the source registers only change
            # after run_done has crossed its 2-FF synchroniser, so the hold
            # check between the unrelated test and system clocks is not a
            # protocol requirement.  The exception is restricted to paths
            # through the named source nets and to the destination clock, so
            # synchroniser inputs and functional SRAM paths keep their hold
            # checks.  It follows the max_delay on purpose: the max_delay
            # still covers the bus, and its min path-delay check must not
            # reintroduce the hold check on these nets.
            net_list = " ".join(nets)
            lines.append(
                "set_false_path -hold "
                f"-from [get_clocks {{{constraint_name(source)}}}] "
                f"-to [get_clocks {{{constraint_name(destination)}}}] "
                f"-through [get_pins -of_objects [get_nets {{{net_list}}}]]"
            )
        for source, destination in sorted(
                self.hold_false_paths,
                key=lambda item: tuple(map(constraint_name, item))):
            # A hold check between two unrelated clocks is not a protocol
            # requirement: the receiving synchroniser resets the phase
            # relationship every capture, so hold is handled by RTL structure
            # and MTBF, not by delay.  Only the hold check is waived; any setup
            # or data-path bound on the same clocks stays in force.
            lines.append(
                "set_false_path -hold "
                f"-from [get_clocks {{{constraint_name(source)}}}] "
                f"-to [get_clocks {{{constraint_name(destination)}}}]")
        for source, destination, skew in sorted(
                self.bus_skews,
                key=lambda item: tuple(map(constraint_name, item[:2]))):
            # OpenSTA has no ``set_bus_skew`` at all: emitting it makes
            # ``read_sdc`` fail with "invalid command name" and the flow dies.
            # The budget is recorded as a comment instead of being dropped
            # silently, and it stays a real gap: nothing in this flow checks
            # the skew of a bundled-data bus.
            lines.append(
                f"# bus-skew budget {skew:.3f} "
                f"{constraint_name(source)} -> {constraint_name(destination)}: "
                "NOT CHECKED. OpenSTA has no set_bus_skew; a signoff tool that "
                "does must consume this budget."
            )
        for name, source, target, divide_by, invert in self.generated_clocks:
            # A generated clock's -source should name the physical source
            # object when one exists: a port, a pin, or a net.  Using
            # [get_clocks] here loses the object relation and makes some STA
            # tools treat the generated clock as unrelated to the pad.
            source_net = (vns.get_name(source)
                          if not isinstance(source, str) else source)
            # Prefer the physical object when it is a port.  A signal that is
            # also used as a clock source still has a port object, and using
            # [get_clocks] would discard the port relation we are trying to
            # preserve for the generated clock.
            if source_net in port_names:
                source_name = source_net
                source_collection = "ports"
            elif source in names or (isinstance(source, str)
                                     and source in clock_names):
                source_name = constraint_name(source)
                source_collection = "clocks"
            else:
                source_name = source_net
                source_collection = "nets"
            invert_option = " -invert" if invert else ""
            lines.append(
                f"create_generated_clock -name {name} "
                f"-source [get_{source_collection} {{{source_name}}}]"
                f"{invert_option} -divide_by {divide_by} "
                f"[get_nets {{{constraint_name(target)}}}]"
            )
        lines.append("# set_false_path is a timing exception, not CDC or RDC evidence.")
        for filename, _content, word_count, memory_name in self.memory_manifest:
            lines.append(f"# memory-init {filename} memory={memory_name} words={word_count}")
        for rom in self.lowered_memories:
            lines.append(f"# rom-lowered name={rom.name} depth={rom.depth} "
                         f"width={rom.width} sha256={rom.sha256}")
        write_to_file(f"{self._build_name}.sdc", "\n".join(lines) + "\n")
        return (f"{self._build_name}.sdc", "SDC")

    def add_max_delay_constraint(self, from_, to, delay, datapath_only=True):
        """A CDC data-path constraint, stronger than a blanket false path.

        ``datapath_only`` keeps the launch/destination flop clocks out of the
        check, so the value is the permitted propagation delay through the
        synchroniser or bundled-data bus.  It is emitted as OpenSTA's
        ``-ignore_clock_latency``: OpenSTA has no ``-datapath_only``, and an
        unknown flag aborts ``read_sdc`` rather than being ignored.
        """
        self.max_delays.append((from_, to, float(delay), bool(datapath_only)))

    def add_bus_skew_constraint(self, from_, to, skew):
        """Record a skew budget for the bits of a bundled-data bus.

        OpenSTA has no ``set_bus_skew``, so this budget cannot be emitted as a
        constraint without killing the flow.  It is written into the SDC as a
        comment that says so, and it stays an open gap: nothing in this flow
        checks bundled-data skew.
        """
        self.bus_skews.append((from_, to, float(skew)))

    def build_script(self):
        script = "\n".join([
            "#!/bin/sh",
            "set -eu",
            f"yosys -p 'read_verilog -sv {self._build_name}.v; synth -top {self._build_name}; stat'",
            "",
        ])
        write_to_file("build_asic.sh", script)
        os.chmod("build_asic.sh", 0o755)
        return "build_asic.sh"

    def run_script(self, script):
        subprocess.check_call(["sh", script])


class ASICPlatform(GenericPlatform):
    """Platform wrapper that emits reset-accurate Verilog for ASIC tools."""

    def __init__(self, device="GENERIC_ASIC", io=(), connectors=(), name="asic",
                 regs_init=False, memory_init="external", memories=None,
                 process=DEFAULT_PROCESS):
        super().__init__(device, list(io), list(connectors), name)
        self.toolchain = ASICToolchain(memory_init=memory_init, process=process)
        self.regs_init = regs_init
        self.memories = {} if memories is None else dict(memories)

    def add_false_path_constraint(self, from_, to):
        self.toolchain.add_false_path_constraint(self, from_, to)

    def add_pin_false_path_constraint(self, pins, to):
        """Declare paths launched from specific pins as asynchronous.

        A clock-versus-clock exception is too broad here: the memory macros
        are launched by the functional clock in normal mode, but their
        BIST-only outputs are captured in the test clock domain.  Naming the
        macro clock pins keeps the handshake data path constrained.
        """
        self.toolchain.pin_false_paths.append((tuple(pins), to))

    def add_generated_clock(self, name, source, target, divide_by,
                            invert=False):
        self.toolchain.generated_clocks.append(
            (name, source, target, divide_by, bool(invert)))

    def add_max_delay_constraint(self, from_, to, delay, datapath_only=True):
        self.toolchain.add_max_delay_constraint(from_, to, delay,
                                                datapath_only=datapath_only)

    def add_bus_skew_constraint(self, from_, to, skew):
        self.toolchain.add_bus_skew_constraint(from_, to, skew)

    def add_hold_false_path_constraint(self, from_, to):
        """Waive the hold check between two unrelated clocks.

        This is the narrowest form that survives implementation: a net- or
        pin-scoped ``-through`` selection does not, because synthesis is free
        to merge an alias wire into the launching net and to rename the net at
        the register input.  Only hold is waived; setup and any
        ``set_max_delay`` bound on the same clock pair keep their checks.
        """
        self.toolchain.hold_false_paths.append((from_, to))

    def add_max_transition_constraint(self, value):
        """Cap the transition time (slew), in ns, on every net of the design.

        The limit is a constraint the resizer and every STA step have to see,
        so it belongs in the generated SDC; the flow's
        ``MAX_TRANSITION_CONSTRAINT`` variable alone does not reach them.
        """
        self.toolchain.max_transition = float(value)

    def add_hold_through_false_path_constraint(self, from_, to, nets):
        """Drop the hold check on a proven quasi-static bundled-data bus.

        The path is identified by the source net names and the clock pair, so
        the exception cannot cover the synchroniser or a functional SRAM path.
        The corresponding ``add_max_delay_constraint`` remains in force.
        """
        self.toolchain.hold_through_false_paths.append(
            (from_, to, tuple(nets)))

    def legalize_memories(self):
        from litex_tapeout.legal.rtl import check_memory_plan

        if self.toolchain.memory_init == "readmemh":
            return ["$readmemh retention is not a tapeout memory implementation"]
        if self.toolchain.memory_init == "lower":
            errors = []
            if self.toolchain.memory_manifest:
                names = ", ".join(entry[3] for entry in self.toolchain.memory_manifest)
                errors.append(f"memory init image for {names} was not lowered: writable "
                              "memories need a real SRAM macro binding")
            for rom in self.toolchain.lowered_memories:
                plan = self.memories.get(rom.name)
                if plan is not None and plan.get("implementation") not in (
                        None, "synthesized_rom"):
                    errors.append(f"{rom.name}: declared implementation "
                                  f"{plan['implementation']} contradicts ROM lowering")
            return errors
        return check_memory_plan(self.toolchain.memory_manifest, self.memories)

    def get_verilog(self, fragment, **kwargs):
        litex_verilog = _load_litex_verilog()
        kwargs.setdefault("regs_init", self.regs_init)
        kwargs.setdefault("attr_translate", ASIC_ATTR_TRANSLATE)
        overrides = dict(asic_special_overrides)
        overrides[ClockInverter] = ASICClockInverter(self.toolchain.clock_inverter)
        overrides.update(kwargs.pop("special_overrides", {}))
        output = litex_verilog.convert(fragment, platform=self,
                                       special_overrides=overrides, **kwargs)
        if "litex_tapeout_reset_sync" in output.main_source:
            output.set_main_source(output.main_source + _RESET_SYNC_MODULE)
        if self.toolchain.memory_init == "external":
            verilog, manifest = externalize_memory_init(output.main_source, output.data_files)
            output.set_main_source(verilog)
            output.memory_init = manifest
            self.toolchain.memory_manifest = manifest
        elif self.toolchain.memory_init == "lower":
            verilog, lowered, externalized = lower_memory_init(
                output.main_source, output.data_files)
            if externalized:
                # writable memories are not ROMs: keep the manifest path
                verilog, manifest = externalize_memory_init(verilog, output.data_files)
                if len(manifest) != len(externalized):
                    raise RuntimeError("memory externalization was inconsistent")
            if "$readmemh" in verilog:
                raise RuntimeError("ROM lowering left a $readmemh image in the Verilog")
            output.set_main_source(verilog)
            output.memory_init = externalized
            self.toolchain.memory_manifest = externalized
            self.toolchain.lowered_memories = lowered
        output.set_main_source(mark_test_logic_no_scan(output.main_source))
        self.toolchain.generated_source = output.main_source
        return output

    def build(self, fragment, **kwargs):
        result = self.toolchain.build(self, fragment, **kwargs)
        errors = self.legalize_memories()
        if errors:
            raise RuntimeError("\n".join(errors))
        return result

    def verify_roms(self):
        """Prove every lowered ROM: firmware == RTL == netlist."""
        from litex_tapeout.verify.rom import verify_rom

        source = self.toolchain.generated_source
        if source is None:
            raise RuntimeError("no generated Verilog yet; call build()/get_verilog() first")
        return [verify_rom(source, rom.name, list(rom.words), width=rom.width)
                for rom in self.toolchain.lowered_memories]


def _externalize_memory_init(output):
    """Backwards-compatible wrapper around ``externalize_memory_init``."""
    return externalize_memory_init(output.main_source, output.data_files)


def _load_litex_verilog():
    import importlib.util
    import litex

    path = os.path.join(os.path.dirname(litex.__file__), "gen", "fhdl", "verilog.py")
    spec = importlib.util.spec_from_file_location("litex_tapeout_litex_verilog", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
