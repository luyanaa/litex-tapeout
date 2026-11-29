import unittest

from litex_tapeout.legal.domains import check_domains, check_sdc
from litex_tapeout.legal.physical import check_cross_view, check_placement
from litex_tapeout.legal.rtl import check_memory_plan, check_netlist
from litex_tapeout.legal.signoff import check_signoff
from litex_tapeout.sim.ams import evaluate



def _domains():
    return {
        "clocks": [
            {"name": "sys", "generated": False},
            {"name": "div", "generated": True, "source": "sys"},
        ],
        "endpoints": [{"name": "reg", "clock": "sys"}],
        "crossings": [{"source": "sys", "destination": "div", "mechanism": "synchronizer"}],
        "instances": [{"name": "cpu", "domain": "DVDD"}],
        "power_paths": [{
            "source": "io",
            "sink": "core",
            "source_voltage": 3.3,
            "sink_voltage": 1.2,
            "level_shifter": True,
            "source_off": False,
            "sink_on": True,
            "isolation": True,
            "needs_retention": False,
            "retention": False,
        }],
    }



class LegalityTest(unittest.TestCase):
    def test_bus_map_allows_power_pins_only_in_cdl(self):
        bits = [f"data[{index}]" for index in range(10)]
        spec = {
            "verilog": ["data[9:0]"],
            "lef": bits + ["vdd", "vss"],
            "cdl": bits + ["vdd", "vss"],
            "gds_labels": bits + ["vdd", "vss"],
            "lef_use": {bit: "SIGNAL" for bit in bits},
            "liberty": [],
            "obs": ["Metal2"],
            "required_obs": ["Metal2"],
            "pins": [
                {"name": "data[9:0]", "kind": "digital"},
                {"name": "vdd", "kind": "power"},
                {"name": "vss", "kind": "ground"},
            ],
        }
        spec["lef_use"]["vdd"] = "POWER"
        spec["lef_use"]["vss"] = "GROUND"
        self.assertEqual(check_cross_view(spec), [])
        spec["lef_use"]["vdd"] = "SIGNAL"
        self.assertTrue(any("USE SIGNAL" in error for error in check_cross_view(spec)))

    def test_liberty_cannot_describe_vref(self):
        spec = {
            "verilog": ["vref"],
            "lef": ["vref"],
            "cdl": ["vref"],
            "gds_labels": ["vref"],
            "lef_use": {"vref": "ANALOG"},
            "liberty": ["vref"],
            "pins": [{"name": "vref", "kind": "vref"}],
        }
        self.assertTrue(any("Liberty cannot model" in error for error in check_cross_view(spec)))

    def test_placement_catches_overlap_and_orientation(self):
        die = (0, 0, 100, 100)
        overlap = check_placement(die, [
            {"name": "a", "x": 0, "y": 0, "w": 60, "h": 60, "orientation": "N", "allowed": {"N"}},
            {"name": "b", "x": 40, "y": 40, "w": 30, "h": 30, "orientation": "N", "allowed": {"N"}},
        ])
        self.assertTrue(any("overlaps" in error for error in overlap))
        turned = check_placement(die, [
            {"name": "a", "x": 0, "y": 0, "w": 10, "h": 10, "orientation": "W", "allowed": {"N"}},
        ])
        self.assertTrue(any("orientation" in error for error in turned))

    def test_false_path_is_not_cdc_and_voltage_needs_a_shifter(self):
        self.assertEqual(check_domains(_domains()), [])
        crossed = _domains()
        crossed["crossings"][0]["mechanism"] = "false_path"
        self.assertTrue(any("not a CDC or RDC" in error for error in check_domains(crossed)))
        shifted = _domains()
        shifted["power_paths"][0]["level_shifter"] = False
        self.assertTrue(any("level shifter" in error for error in check_domains(shifted)))
        sdc = "\n".join([
            "create_clock -name sys -period 10.000 [get_ports {sys_clk}]",
            "set_false_path -from [get_clocks {sys}] -to [get_clocks {missing}]",
            "set_disable_timing [get_ports {sys_clk}]",
        ])
        errors = check_sdc(sdc, {"sys_clk", "sys"})
        self.assertTrue(any("matches nothing" in error for error in errors))
        self.assertTrue(any("unsupported SDC command set_disable_timing" in error for error in errors))

    def test_signoff_rejects_blackbox_lvs_and_missing_timing(self):
        macro = {
            "name": "sram",
            "lvs": "pass",
            "lvs_gds_sha256": "abc",
            "integrated_gds_sha256": "abc",
            "timing_required": True,
            "liberty": True,
        }
        self.assertEqual(check_signoff([macro], "pass", []), [])
        self.assertTrue(check_signoff([macro], "pass", ["sram"]))
        unverified = dict(macro, lvs="unverified")
        self.assertTrue(any("not a pass" in error for error in check_signoff([unverified], "fail", [])))
        mismatched = dict(macro, integrated_gds_sha256="def")
        self.assertTrue(any("does not match" in error for error in check_signoff([mismatched], "pass", [])))
        untimed = dict(macro, liberty=False)
        self.assertTrue(any("no Liberty" in error for error in check_signoff([untimed], "pass", [])))

    def test_memory_strategies_reject_a_rom_without_an_image(self):
        manifest = [("bios.init", "\n", 0, "boot_rom"), ("cache.init", "00\n", 1, "cache0")]
        missing = check_memory_plan(manifest, {
            "boot_rom": {"kind": "rom", "implementation": "synthesized_rom", "image": "bios.init"},
            "cache0": {"kind": "cache", "clear_data": True, "reset_valid": True},
        })
        self.assertTrue(any("boot_rom" in error for error in missing))
        self.assertTrue(any("cache0" in error for error in missing))
        ready = check_memory_plan(
            [("bios.init", "00000010\n", 1, "boot_rom")],
            {"boot_rom": {"kind": "rom", "implementation": "synthesized_rom", "image": "bios.init"}},
        )
        self.assertEqual(ready, [])

    def test_fpga_primitives_are_reported_without_rewriting_source(self):
        source = "module top(input clk, output clk_net);\n  BUFG bufg_sys (.I(clk), .O(clk_net));\nendmodule\n"
        errors = check_netlist(source, "top")
        self.assertTrue(any("clock-tree buffer" in error for error in errors))
        self.assertIn("BUFG bufg_sys", source)
        waived = check_netlist(source, "top", waivers=["bufg_sys"])
        self.assertFalse(any("clock-tree buffer" in error for error in waived))
        self.assertTrue(waived)

    def test_yosys_rejects_latches_and_combinational_loops(self):
        loop = "module top(input a, output b);\n  assign b = ~b | a;\nendmodule\n"
        latch = "module top(input en, input d, output reg q);\n  always @(*) if (en) q = d;\nendmodule\n"
        clean = "module top(input clk, input d, output reg q);\n  always @(posedge clk) q <= d;\nendmodule\n"
        self.assertTrue(any("combinational loop" in error for error in check_netlist(loop, "top")))
        self.assertTrue(any("inferred latch" in error for error in check_netlist(latch, "top")))
        self.assertEqual(check_netlist(clean, "top"), [])


class AmsTest(unittest.TestCase):
    def test_characterization_changes_system_boot_and_sample_exchange_is_not_pex(self):
        def boot(parameters):
            return parameters.get("startup", True) is True

        self.assertTrue(evaluate(0, [], boot)["ok"])
        degraded = evaluate(1, [{
            "name": "ldo",
            "kind": "ldo",
            "parameters": {"startup": False, "dropout": 0.2},
        }], boot)
        self.assertFalse(degraded["ok"])
        exchanged = evaluate(2, [{"name": "ldo", "exchange_only": True, "pex": False}], boot)
        self.assertTrue(any("not AMS-2" in error for error in exchanged["errors"]))
        self.assertTrue(any("requires a PEX" in error for error in exchanged["errors"]))
        self.assertTrue(evaluate(2, [{"name": "ldo", "exchange_only": False, "pex": True}], boot)["ok"])
