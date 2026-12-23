"""The clock-gating cells follow the process, and unsupported cells fail loudly.

The M1 sky130A port uses the pin-compatible scan clock gate
``sky130_fd_sc_hd__sdlclkp_2`` (CLK/GATE/SCE/GCLK) and ``sky130_fd_sc_hd__inv_1``.
The DFT clock-switch cells (IHP's latch + AND + OR) have no declared sky130
equivalent, so those classes must stop at construction rather than emit an IHP
cell name into a sky130 design.
"""

import re
import unittest
from types import SimpleNamespace
from unittest import mock

from migen import ClockDomain, Module, Signal
from migen.fhdl.verilog import convert
from migen.fhdl.specials import Instance

from litex_tapeout import pdk as _pdk
from litex_tapeout.ip.clocking import (
    AcknowledgedClockGate,
    IntegratedClockGate,
    ScanClockSwitch,
    blackbox_verilog,
    clocking_cells,
)


def _fake_provider(clock_gate="fake_gate", ports=(), roles=None,
                   inverter=("fake_inv_1", "A", "Y")):
    """A minimal provider for exercising one clocking path without a PDK."""
    def require_clock_gate(consumer="clock gating"):
        if not clock_gate:
            raise ValueError(
                f"{consumer} needs an integrated clock gate cell, but this PDK "
                f"declares none")
        return clock_gate

    clocking = SimpleNamespace(
        clock_gate=clock_gate,
        clock_gate_ports=tuple(ports),
        require_clock_gate=require_clock_gate,
    )
    if roles is not None:
        clocking.clock_gate_roles = tuple(roles)
    return SimpleNamespace(
        clocking=clocking,
        stdcell=SimpleNamespace(inverter=inverter),
    )


def _instance_ports(instance):
    names = {
        Instance.Input: "input",
        Instance.Output: "output",
        Instance.InOut: "inout",
    }
    return {(names[type(item)], item.name) for item in instance.items
            if type(item) in names}


class ClockingCellsTest(unittest.TestCase):
    def test_ihp_default_is_the_previous_hardcoded_table(self):
        cells = clocking_cells()
        self.assertEqual(cells, clocking_cells("ihp-sg13cmos5l"))
        self.assertEqual(cells["gate"], {
            "cell": "sg13cmos5l_slgcp_1",
            "pins": {"clk": "CLK", "gate": "GATE",
                     "sce": "SCE", "gclk": "GCLK"},
        })
        self.assertEqual(cells["inverter"], {
            "cell": "sg13cmos5l_inv_1",
            "pins": {"a": "A", "y": "Y"},
        })
        self.assertEqual(cells["dft_switch"]["latch"]["cell"],
                         "sg13cmos5l_dllrq_1")
        self.assertEqual(cells["dft_switch"]["and"]["cell"],
                         "sg13cmos5l_and2_1")
        self.assertEqual(cells["dft_switch"]["or"]["cell"],
                         "sg13cmos5l_or2_1")

    def test_sky130a_declares_the_gate_and_inverter_but_no_dft_switch(self):
        cells = clocking_cells("sky130A")
        self.assertEqual(cells["gate"], {
            "cell": "sky130_fd_sc_hd__sdlclkp_2",
            "pins": {"clk": "CLK", "gate": "GATE",
                     "sce": "SCE", "gclk": "GCLK"},
        })
        self.assertEqual(cells["inverter"], {
            "cell": "sky130_fd_sc_hd__inv_1",
            "pins": {"a": "A", "y": "Y"},
        })
        self.assertIsNone(cells["dft_switch"])

    def test_a_pdk_without_a_clock_gate_is_refused(self):
        fake = _fake_provider(clock_gate=None)
        with mock.patch.object(_pdk, "provider", return_value=fake):
            with self.assertRaises(ValueError) as missing:
                clocking_cells("no-gate")
        self.assertIn("integrated clock gate", str(missing.exception))
        self.assertIn("declares none", str(missing.exception))

    def test_gf180mcud_maps_the_icg_roles_to_e_te_and_q_pins(self):
        cells = clocking_cells("gf180mcuD")
        self.assertEqual(cells["gate"], {
            "cell": "gf180mcu_fd_sc_mcu7t5v0__icgtp_1",
            "pins": {"clk": "CLK", "gate": "E",
                     "sce": "TE", "gclk": "Q"},
        })
        self.assertIsNone(cells["dft_switch"])

    def test_the_legacy_pin_table_is_used_when_no_roles_are_declared(self):
        for roles in (None, ()):
            fake = _fake_provider(
                ports=("CLK", "GATE", "SCE", "GCLK"), roles=roles)
            with mock.patch.object(_pdk, "provider", return_value=fake):
                gate = clocking_cells("legacy")["gate"]
            self.assertEqual(gate["pins"], {
                "clk": "CLK", "gate": "GATE",
                "sce": "SCE", "gclk": "GCLK",
            })

    def test_a_missing_legacy_port_is_refused(self):
        fake = _fake_provider(ports=("CLK", "GATE", "GCLK"), roles=())
        with mock.patch.object(_pdk, "provider", return_value=fake):
            with self.assertRaises(ValueError) as missing:
                clocking_cells("missing-sce")
        message = str(missing.exception)
        self.assertIn("missing-sce", message)
        self.assertIn("lacks port(s) SCE", message)

    def test_a_missing_role_pin_is_refused(self):
        fake = _fake_provider(
            ports=("CLK", "E", "TE"),
            roles=("CLK", "E", "TE", "Q"))
        with mock.patch.object(_pdk, "provider", return_value=fake):
            with self.assertRaises(ValueError) as missing:
                clocking_cells("missing-q")
        message = str(missing.exception)
        self.assertIn("missing-q", message)
        self.assertIn("lacks port(s) Q", message)
        self.assertIn("CLK, E, TE, Q", message)

    def test_a_roles_tuple_of_the_wrong_length_is_refused(self):
        fake = _fake_provider(
            ports=("CLK", "E", "TE", "Q"),
            roles=("CLK", "E", "Q"))
        with mock.patch.object(_pdk, "provider", return_value=fake):
            with self.assertRaises(ValueError) as wrong:
                clocking_cells("short-roles")
        self.assertIn("4 logical roles", str(wrong.exception))


class IntegratedClockGateTest(unittest.TestCase):
    @staticmethod
    def _fragment(process):
        gate = IntegratedClockGate(
            ClockDomain("sys"), ClockDomain("gated"),
            Signal(name="enable"), Signal(name="test_enable"),
            process=process)
        return gate.get_fragment()

    def _gate_instance(self, process):
        fragment = self._fragment(process)
        instances = [special for special in fragment.specials
                     if isinstance(special, Instance)
                     and special.of.endswith(("_slgcp_1", "_sdlclkp_2",
                                              "_icgtp_1"))]
        self.assertEqual(len(instances), 1, process)
        return instances[0]

    def test_sky130a_elaborates_with_the_sdlclkp_cell_and_four_pins(self):
        instance = self._gate_instance("sky130A")
        self.assertEqual(instance.of, "sky130_fd_sc_hd__sdlclkp_2")
        self.assertEqual(_instance_ports(instance), {
            ("input", "CLK"), ("input", "GATE"),
            ("input", "SCE"), ("output", "GCLK"),
        })

    def test_sky130a_verilog_instantiates_the_sdlclkp_cell(self):
        top = Module()
        top.clock_domains.cd_sys = ClockDomain("sys")
        top.clock_domains.cd_gated = ClockDomain("gated")
        top.submodules.icg = IntegratedClockGate(
            top.cd_sys, top.cd_gated,
            Signal(name="gate_enable"), Signal(name="test_enable"),
            process="sky130A")
        text = str(convert(top))
        self.assertRegex(text, r"sky130_fd_sc_hd__sdlclkp_2\s+\w+\s*\(")
        for pin in ("CLK", "GATE", "SCE", "GCLK"):
            self.assertRegex(text, rf"\.{pin}\s*\(")
        self.assertNotIn("sg13cmos5l", text)

    def test_ihp_default_keeps_the_slgcp_cell(self):
        instance = self._gate_instance("ihp-sg13cmos5l")
        self.assertEqual(instance.of, "sg13cmos5l_slgcp_1")
        self.assertEqual(_instance_ports(instance), {
            ("input", "CLK"), ("input", "GATE"),
            ("input", "SCE"), ("output", "GCLK"),
        })

    def test_gf180mcud_elaborates_with_the_icgtp_cell_and_role_pins(self):
        instance = self._gate_instance("gf180mcuD")
        self.assertEqual(instance.of, "gf180mcu_fd_sc_mcu7t5v0__icgtp_1")
        self.assertEqual(_instance_ports(instance), {
            ("input", "CLK"), ("input", "E"),
            ("input", "TE"), ("output", "Q"),
        })


class BlackboxVerilogTest(unittest.TestCase):
    @staticmethod
    def _modules(text):
        return re.findall(r"^module (\S+) \(", text, re.M)

    def test_sky130a_declares_exactly_the_gate_and_inverter(self):
        text = blackbox_verilog("sky130A")
        self.assertEqual(self._modules(text), [
            "sky130_fd_sc_hd__sdlclkp_2",
            "sky130_fd_sc_hd__inv_1",
        ])
        self.assertNotIn("sg13cmos5l", text)
        self.assertRegex(text, r"module sky130_fd_sc_hd__sdlclkp_2 "
                               r"\(CLK, GATE, SCE, GCLK\);")
        self.assertRegex(text, r"module sky130_fd_sc_hd__inv_1 \(A, Y\);")

    def test_ihp_default_is_unchanged(self):
        text = blackbox_verilog()
        self.assertEqual(self._modules(text), [
            "sg13cmos5l_slgcp_1",
            "sg13cmos5l_inv_1",
        ])
        self.assertNotIn("sky130", text)

    def test_gf180mcud_declares_the_icg_stub_with_its_role_pins(self):
        text = blackbox_verilog("gf180mcuD")
        self.assertIn(
            "module gf180mcu_fd_sc_mcu7t5v0__icgtp_1 (CLK, E, TE, Q);", text)
        for direction, pin in (("input", "CLK"), ("input", "E"),
                               ("input", "TE"), ("output", "Q")):
            self.assertIn(f"    {direction} wire {pin}", text)


class DftSwitchCellGateTest(unittest.TestCase):
    def test_acknowledged_clock_gate_refuses_a_process_without_dft_cells(self):
        with self.assertRaises(ValueError) as refused:
            AcknowledgedClockGate(Signal(), Signal(), Signal(),
                                  process="sky130A")
        message = str(refused.exception)
        self.assertIn("AcknowledgedClockGate", message)
        self.assertIn("sky130A", message)
        self.assertIn("declares no DFT clock-gating cells", message)
        self.assertIn("latch", message)
        self.assertIn("and", message)

    def test_scan_clock_switch_refuses_a_process_without_dft_cells(self):
        with self.assertRaises(ValueError) as refused:
            ScanClockSwitch(
                Signal(name="sys_clk"), Signal(name="bist_clk"),
                Signal(name="scan_clk"), Signal(name="scan_gate_active"),
                Signal(name="sys_reset"), Signal(name="bist_reset"),
                process="sky130A")
        message = str(refused.exception)
        self.assertIn("ScanClockSwitch", message)
        self.assertIn("sky130A", message)
        self.assertIn("declares no DFT clock-switch cells", message)
        self.assertIn("latch", message)
        self.assertIn("and", message)
        self.assertIn("or", message)

    def test_ihp_default_still_builds_the_dft_clock_cells(self):
        fragment = AcknowledgedClockGate(
            Signal(), Signal(), Signal()).get_fragment()
        cells = {special.of for special in fragment.specials
                 if isinstance(special, Instance)}
        self.assertEqual(cells, {"sg13cmos5l_dllrq_1", "sg13cmos5l_and2_1"})

    def test_gf180mcud_has_no_dft_switch_cells_and_refuses_them(self):
        with self.assertRaises(ValueError) as refused:
            AcknowledgedClockGate(Signal(), Signal(), Signal(),
                                  process="gf180mcuD")
        message = str(refused.exception)
        self.assertIn("AcknowledgedClockGate", message)
        self.assertIn("gf180mcuD", message)
        self.assertIn("declares no DFT clock-gating cells", message)
        with self.assertRaises(ValueError) as refused:
            ScanClockSwitch(
                Signal(name="sys_clk"), Signal(name="bist_clk"),
                Signal(name="scan_clk"), Signal(name="scan_gate_active"),
                Signal(name="sys_reset"), Signal(name="bist_reset"),
                process="gf180mcuD")
        message = str(refused.exception)
        self.assertIn("ScanClockSwitch", message)
        self.assertIn("gf180mcuD", message)
        self.assertIn("declares no DFT clock-switch cells", message)


if __name__ == "__main__":
    unittest.main()
