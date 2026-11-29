import json
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path

from litex_tapeout.ip.macro import load_instances, resolve_view_path
from litex_tapeout.ip.steps import emit_librelane
from litex_tapeout.ip.views.liberty import emit_liberty
from litex_tapeout.ip.views.lef import emit_lef
from litex_tapeout.pdk import resolve
from litex_tapeout.ip.views.verilog import emit_blackbox


class MacroConfigTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.definition_path = self.root / "macro.json"
        self.config_path = self.root / "soc.json"
        self.definition_path.write_text(json.dumps(self._definition()), encoding="utf-8")
        self.config_path.write_text(json.dumps(self._soc_config()), encoding="utf-8")

    def tearDown(self):
        self.temporary.cleanup()

    def test_two_instances_and_two_supply_domains_emit_parsed_librelane_config(self):
        from librelane.common import GenericDict
        from librelane.config.flow import flow_common_variables
        from librelane.config.preprocessor import preprocess_dict

        instances = load_instances(self.config_path)
        self.assertEqual({instance.name for instance in instances}, {"u.bg[0]", "u.bg[1]"})
        self.assertEqual(resolve_view_path(instances[0].macro, "gds"), self.root / "raw.gds")

        paths = {name: self.root / f"bandgap_top.{extension}" for name, extension in (
            ("gds", "gds"), ("lef", "lef"), ("verilog_blackbox", "v"), ("liberty", "lib"),
        )}
        for path in paths.values():
            path.touch()
        views = {"bandgap_top": {name: str(path) for name, path in paths.items()}}
        emitted = emit_librelane(instances, views=views)
        parsed = json.loads(emitted["config"])
        preprocessed = preprocess_dict(parsed, design_dir=str(self.root), pdk="ihp-sg13cmos5l", pdkpath=str(self.root), scl="sg13cmos5l_stdcell")
        variable = next(variable for variable in flow_common_variables if variable.name == "MACROS")
        _, actual_macros = variable.compile(GenericDict(preprocessed), [])
        actual = actual_macros["bandgap_top"]
        self.assertEqual({name: tuple(instance.location) for name, instance in actual.instances.items()}, {"u.bg[0]": (10, 20), "u.bg[1]": (30, 40)})
        self.assertEqual({corner: list(map(str, files)) for corner, files in actual.lib.items()}, {"*": [str(paths["liberty"])]})
        self.assertEqual(list(map(str, actual.gds)), [str(paths["gds"])] )
        self.assertEqual(list(map(str, actual.lef)), [str(paths["lef"])] )
        self.assertEqual(list(map(str, actual.vh)), [str(paths["verilog_blackbox"])] )
        self.assertEqual(
            parsed["PDN_MACRO_CONNECTIONS"],
            [
                r"u\.bg\[0\] AVDD0 AVSS0 vdda vssa",
                r"u\.bg\[0\] DVDD0 DVSS0 vddd vssd",
                r"u\.bg\[1\] AVDD1 AVSS1 vdda vssa",
                r"u\.bg\[1\] DVDD1 DVSS1 vddd vssd",
            ],
        )
        self.assertFalse(emitted["analog_pdn_complete"])

    def test_two_instances_two_domains_bind_distinct_actual_odb_supplies(self):
        definition = self._definition()
        for index, pin in enumerate(definition["pins"][:4]):
            pin["view_names"] = {"lef": f"SUPPLY[{index}]"}
        self.definition_path.write_text(json.dumps(definition), encoding="utf-8")
        instances = load_instances(self.config_path)
        lef = self.root / "macro.lef"
        lef.write_text(emit_lef(instances[0].macro, {
            "width": 10, "height": 8,
            "pins": {pin.name: {"Metal1": [[1, index + 1, 2, index + 1.5]]}
                     for index, pin in enumerate(instances[0].macro.pins)},
        }), encoding="utf-8")
        root = Path(__file__).resolve().parents[1]
        pdk = resolve()
        technology = pdk.pdk_dir / "libs.ref/sg13cmos5l_stdcell/lef/sg13cmos5l_tech.lef"
        create = self.root / "create.py"
        create.write_text(f'''import odb
db = odb.dbDatabase.create()
odb.read_lef(db, {str(technology)!r})
lib = odb.read_lef(db, {str(lef)!r})
chip = odb.dbChip.create(db, db.getTech())
block = odb.dbBlock.create(chip, "two_domain_fixture")
for name, x in (("u.bg[0]", 10000), ("u.bg[1]", 30000)):
    inst = odb.dbInst.create(block, lib.findMaster("bandgap_top"), name)
    inst.setLocation(x, 20000)
    inst.setPlacementStatus("LOCKED")
odb.write_db(db, {str(self.root / 'before.odb')!r})
''', encoding="utf-8")
        hooks = emit_librelane(instances)["pdn_connections"]
        tcl = self.root / "connect.tcl"
        tcl.write_text(
            f"read_db {{{self.root / 'before.odb'}}}\n"
            "set ::env(PDN_CONNECT_MACROS_TO_GRID) 1\n"
            "set ::env(PDN_ENABLE_GLOBAL_CONNECTIONS) 0\n"
            "set ::env(PDN_MACRO_CONNECTIONS) {" + " ".join("{" + hook + "}" for hook in hooks) + "}\n"
            f"source {{{root / 'deps/librelane/librelane/scripts/openroad/common/set_global_connections.tcl'}}}\n"
            "set_global_connections\n"
            f"write_db {{{self.root / 'after.odb'}}}\nexit\n", encoding="utf-8",
        )
        inspect = self.root / "inspect.py"
        inspect.write_text(f'''import json
import odb
from pathlib import Path
db = odb.dbDatabase.create()
odb.read_db(db, {str(self.root / 'after.odb')!r})
block = db.getChip().getBlock()
actual = {{inst.getName(): {{iterm.getMTerm().getName(): [iterm.getNet().getName(), str(iterm.getNet().getSigType())]
                            for iterm in inst.getITerms() if iterm.getNet() is not None}}
          for inst in block.getInsts()}}
Path({str(self.root / 'actual.json')!r}).write_text(json.dumps(actual))
''', encoding="utf-8")
        command = " && ".join(shlex.join(arguments) for arguments in (
            ["openroad", "-python", "-exit", "-no_splash", str(create)],
            ["openroad", "-exit", "-no_splash", str(tcl)],
            ["openroad", "-python", "-exit", "-no_splash", str(inspect)],
        ))
        result = subprocess.run(["nix-shell", "deps/librelane", "--run", command], cwd=root, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        actual = json.loads((self.root / "actual.json").read_text(encoding="utf-8"))
        expected = {instance.name: {pin.lef_name(): [instance.connections[pin.name].name,
                    "POWER" if pin.electrical_type == "supply" else "GROUND"]
                    for pin in instance.macro.pins if pin.electrical_type in {"supply", "ground"}}
                    for instance in instances}
        self.assertEqual(actual, expected)

    def test_missing_pin_bindings_are_rejected(self):
        config = self._soc_config()
        config["instances"][0]["connections"].pop("vdda")
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, r"u\.bg\[0\]\.vdda: missing net binding"):
            load_instances(self.config_path)

    def test_conflicting_definitions_for_one_logical_master_are_rejected(self):
        conflicting = self._definition()
        conflicting["name"] = "different-ip-facts"
        conflicting["views"]["gds"] = "other.gds"
        conflicting_path = self.root / "other.json"
        conflicting_path.write_text(json.dumps(conflicting), encoding="utf-8")

        config = self._soc_config()
        config["definitions"]["other"] = "other.json"
        config["instances"][1]["macro"] = "other"
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "conflicting MacroDefinition.*bandgap_top"):
            load_instances(self.config_path)

    def test_electrical_type_role_and_policy_are_independent(self):
        instances = load_instances(self.config_path)
        pins = instances[0].macro.pins
        vref = next(pin for pin in pins if pin.name == "vref")
        clkout = next(pin for pin in pins if pin.name == "clkout")
        self.assertEqual((vref.electrical_type, vref.role), ("analog", "reference"))
        self.assertEqual(vref.policies, {"no_buffer", "no_tie"})
        self.assertEqual((clkout.electrical_type, clkout.role), ("digital", "clock"))
        self.assertEqual(clkout.policies, {"cts_allowed"})

        liberty = emit_liberty("bandgap_top", pins, {"width": 10, "height": 5})
        blackbox = emit_blackbox("bandgap_top", pins)
        self.assertIn("pin(vref)", liberty)
        self.assertIn("is_analog : true;", liberty)
        self.assertIn("direction : output;", liberty)
        self.assertIn("role: reference; policies: no_buffer,no_tie", liberty)
        clock_block = liberty.split("pin(clkout) {", 1)[1].split("}", 1)[0]
        self.assertIn("direction : output;", clock_block)
        self.assertNotIn("is_analog", clock_block)
        self.assertIn("role: clock; policies: cts_allowed", clock_block)
        self.assertIn("output vref", blackbox)
        self.assertIn("output clkout", blackbox)

    def test_misspelled_policy_is_rejected_before_configuration(self):
        definition = self._definition()
        definition["pins"][4]["policies"] = ["no_bufer"]
        self.definition_path.write_text(json.dumps(definition), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unknown implementation policies.*no_bufer"):
            load_instances(self.config_path)

    def test_conflicting_actual_net_contracts_are_rejected_across_instances(self):
        config = self._soc_config()
        first = config["instances"][0]["connections"]["vref"]
        second = config["instances"][1]["connections"]["vref"]
        second["name"] = first["name"]
        second["policies"] = ["autoroute"]
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "conflicting NetContract.*VREF0"):
            load_instances(self.config_path)

    def _definition(self):
        return {
            "name": "bandgap-ip",
            "kind": "analog",
            "cell": "bandgap_top",
            "gds_cell": "bandgap_layout",
            "pdk": "ihp-sg13cmos5l",
            "source_root": ".",
            "pins": [
                {"name": "vdda", "direction": "inout", "electrical_type": "supply", "role": "power", "supply_domain": "analog", "policies": ["no_buffer", "no_tie"]},
                {"name": "vssa", "direction": "inout", "electrical_type": "ground", "role": "ground", "supply_domain": "analog", "policies": ["no_buffer", "no_tie"]},
                {"name": "vddd", "direction": "inout", "electrical_type": "supply", "role": "power", "supply_domain": "digital", "policies": ["no_buffer", "no_tie"]},
                {"name": "vssd", "direction": "inout", "electrical_type": "ground", "role": "ground", "supply_domain": "digital", "policies": ["no_buffer", "no_tie"]},
                {"name": "vref", "direction": "output", "electrical_type": "analog", "role": "reference", "policies": ["no_buffer", "no_tie"]},
                {"name": "clkout", "direction": "output", "electrical_type": "digital", "role": "clock", "policies": ["cts_allowed"]},
            ],
            "views": {
                "gds": "raw.gds",
                "lef": "source.lef",
                "liberty": "source.lib",
                "verilog_blackbox": "source.v",
            },
        }

    def _soc_config(self):
        return {
            "definitions": {"bandgap": "macro.json"},
            "instances": [
                {
                    "macro": "bandgap",
                    "name": "u.bg[0]",
                    "location": [10, 20],
                    "orientation": "R0",
                    "connections": self._connections("0"),
                },
                {
                    "macro": "bandgap",
                    "name": "u.bg[1]",
                    "location": [30, 40],
                    "orientation": "R0",
                    "connections": self._connections("1"),
                },
            ],
        }

    @staticmethod
    def _connections(index):
        return {
            "vdda": {"name": f"AVDD{index}", "electrical_type": "supply", "role": "power", "policies": ["no_buffer"]},
            "vssa": {"name": f"AVSS{index}", "electrical_type": "ground", "role": "ground", "policies": ["no_buffer"]},
            "vddd": {"name": f"DVDD{index}", "electrical_type": "supply", "role": "power", "policies": ["no_buffer"]},
            "vssd": {"name": f"DVSS{index}", "electrical_type": "ground", "role": "ground", "policies": ["no_buffer"]},
            "vref": {"name": f"VREF{index}", "electrical_type": "analog", "role": "reference", "policies": ["no_buffer", "no_tie"]},
            "clkout": {"name": f"CLKOUT{index}", "electrical_type": "digital", "role": "clock", "policies": ["cts_allowed"]},
        }


if __name__ == "__main__":
    unittest.main()
