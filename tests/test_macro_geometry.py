import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from litex_tapeout.ip.macro import MacroDefinition, Pin
from litex_tapeout.ip.views.gds import extract_pin_conductors
from litex_tapeout.ip.views.lef import emit_lef
from litex_tapeout.verify.crossview import physical_errors


_LAYERS = {
    "metals": {
        "Metal1": (100, 0),
        "Metal2": (102, 0),
        "Metal3": (104, 0),
    },
    "vias": {
        "Via1": (101, 0),
        "Via2": (103, 0),
    },
    "connections": (
        ("Metal1", "Via1", "Metal2"),
        ("Metal2", "Via2", "Metal3"),
    ),
    "metal_datatypes": (0,),
    "label_datatypes": (2,),
    "via_datatypes": (0,),
}


_PYA_FIXTURE = r"""
import pya

layout = pya.Layout()
layout.dbu = 0.001
metal1 = layout.layer(100, 0)
label1 = layout.layer(100, 2)
via1 = layout.layer(101, 0)
metal2 = layout.layer(102, 0)
via2 = layout.layer(103, 0)
metal3 = layout.layer(104, 0)
top = layout.create_cell("RAW")

if __MODE__ == "positive":
    child = layout.create_cell("HIER")
    child.shapes(metal1).insert(pya.Box(0, 0, 1000, 1000))
    child.shapes(metal1).insert(pya.Text("sig", pya.Trans(500, 500)))
    child.shapes(via1).insert(pya.Box(400, 400, 450, 450))
    child.shapes(metal2).insert(pya.Polygon([
        pya.Point(300, 300), pya.Point(800, 300),
        pya.Point(800, 500), pya.Point(500, 500),
        pya.Point(500, 800), pya.Point(300, 800),
    ]))
    child.shapes(via2).insert(pya.Box(350, 650, 450, 750))
    child.shapes(metal3).insert(pya.Box(350, 650, 450, 750))
    top.insert(pya.CellInstArray(child.cell_index(), pya.Trans(10000, 20000)))
    top.shapes(label1).insert(pya.Text("sig", pya.Trans(10500, 20500)))

    local = layout.create_cell("LOCAL")
    local.shapes(metal1).insert(pya.Box(0, 0, 500, 500))
    local.shapes(label1).insert(pya.Text("sig", pya.Trans(250, 250)))
    top.insert(pya.CellInstArray(local.cell_index(), pya.Trans(-3000, 5000)))

    top.shapes(metal1).insert(pya.Box(-2000, -1000, -1000, 0))
    top.shapes(label1).insert(pya.Text("out", pya.Trans(-1500, -500)))
elif __MODE__ == "diagonal":
    for name, offset in (("p", 0), ("n", 1000)):
        center = 600 + offset
        top.shapes(metal1).insert(pya.Box(400, center - 100, 600, center + 100))
        top.shapes(label1).insert(pya.Text(name, pya.Trans(500, center)))
        top.shapes(via1).insert(pya.Box(450, center - 50, 550, center + 50))
        top.shapes(metal2).insert(pya.Polygon([
            pya.Point(0, offset), pya.Point(10000, 10000 + offset),
            pya.Point(10000, 10200 + offset), pya.Point(0, 200 + offset),
        ]))
elif __MODE__ == "same-name":
    for x in (0, 2000):
        top.shapes(metal1).insert(pya.Box(x, 0, x + 500, 500))
        top.shapes(label1).insert(pya.Text("sig", pya.Trans(x + 250, 250)))
elif __MODE__ == "via-short":
    top.shapes(metal1).insert(pya.Box(0, 0, 1000, 1000))
    top.shapes(metal2).insert(pya.Box(0, 0, 1000, 1000))
    top.shapes(via1).insert(pya.Box(250, 250, 750, 750))
    top.shapes(label1).insert(pya.Text("p", pya.Trans(500, 500)))
    top.shapes(label1).insert(pya.Text("n", pya.Trans(700, 700)))
else:
    raise RuntimeError("unknown test fixture " + __MODE__)

layout.write(__OUT__)
"""


class MacroGeometryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temporary = tempfile.TemporaryDirectory()
        cls.root = Path(cls._temporary.name)
        cls.gds = _write_fixture(cls.root, "positive")
        cls.pins = (
            Pin("sig", "inout", "analog", "sensor"),
            Pin("out", "output", "analog", "reference"),
        )
        cls.macro = MacroDefinition(
            name="geometry-fixture",
            cell="FIXTURE",
            gds_cell="RAW",
            pdk="ihp-sg13cmos5l",
            pins=cls.pins,
            views={"gds": str(cls.gds)},
            source_root=cls.root,
        )
        cls.geometry = extract_pin_conductors(
            cls.gds,
            "RAW",
            [pin.name for pin in cls.pins],
            layers=_LAYERS,
        )
        cls.lef = emit_lef(cls.macro, cls.geometry)

    @classmethod
    def tearDownClass(cls):
        cls._temporary.cleanup()

    def _errors(self, lef):
        return physical_errors(
            lef,
            self.geometry,
            pins=self.pins,
            cell=self.macro.cell,
            gds_cell=self.macro.gds_cell,
        )

    def test_hierarchical_multilayer_geometry_and_exact_obs(self):
        self.assertEqual(self.geometry["cell"], "RAW")
        self.assertEqual(set(self.geometry["labels"]["sig"][0]), {"layer", "point"})
        self.assertEqual(self.geometry["labels"]["sig"][0]["layer"], "Metal1")
        self.assertIn("Metal2", self.geometry["conductors"]["sig"])
        self.assertIn("Metal3", self.geometry["conductors"]["sig"])
        self.assertEqual(self.geometry["layers"]["Metal2"]["gds"], 102)
        self.assertEqual(self.geometry["layers"]["Via1"]["type"], "cut")
        area = sum(
            (x1 - x0) * (y1 - y0)
            for x0, y0, x1, y1 in self.geometry["metal"]["Metal2"]
        )
        self.assertAlmostEqual(area, 0.16)
        self.assertIn("LAYER Metal2", self.lef)
        self.assertIn("LAYER Via1", self.lef)
        self.assertEqual(self._errors(self.lef), [])

    def test_deleting_a_pin_fails(self):
        start = self.lef.index("  PIN sig\n")
        end = self.lef.index("  END sig\n", start) + len("  END sig\n")
        errors = self._errors(self.lef[:start] + self.lef[end:])
        self.assertTrue(any(error.startswith("PHY-004") for error in errors))

    def test_wrong_layer_and_oversized_port_fail(self):
        start = self.lef.index("  PIN sig\n")
        end = self.lef.index("  END sig\n", start)
        pin_block = self.lef[start:end]
        wrong_layer = self.lef[:start] + pin_block.replace(
            "LAYER Metal1 ;", "LAYER Metal2 ;", 1
        ) + self.lef[end:]
        self.assertTrue(any(error.startswith("PHY-005") for error in self._errors(wrong_layer)))

        rect = re.search(
            r"RECT\s+([\d.-]+)\s+([\d.-]+)\s+([\d.-]+)\s+([\d.-]+)\s*;",
            pin_block,
        )
        values = [float(rect.group(index)) for index in range(1, 5)]
        values[2] += 0.001
        oversized = pin_block[:rect.start()] + (
            "RECT " + " ".join(f"{value:.3f}" for value in values) + " ;"
        ) + pin_block[rect.end():]
        oversized = self.lef[:start] + oversized + self.lef[end:]
        self.assertTrue(any(error.startswith("PHY-005") for error in self._errors(oversized)))

    def test_wrong_master_and_size_fail(self):
        wrong_master = self.lef.replace("MACRO FIXTURE", "MACRO WRONG", 1)
        self.assertTrue(any(error.startswith("PHY-001") for error in self._errors(wrong_master)))
        wrong_size = re.sub(
            r"SIZE\s+([\d.-]+)\s+BY\s+([\d.-]+)",
            lambda match: f"SIZE {float(match.group(1)) + 0.001:.3f} BY {match.group(2)}",
            self.lef,
            count=1,
        )
        self.assertTrue(any(error.startswith("PHY-001") for error in self._errors(wrong_size)))

    def test_deleting_hierarchical_metal_obs_fails(self):
        start = self.lef.index("  OBS\n")
        end = self.lef.index("  END\n", start)
        obs = self.lef[start:end]
        layer = obs.index("LAYER Metal2 ;")
        rect = re.search(r"\s+RECT\s+[^\n]+\n", obs[layer:])
        self.assertIsNotNone(rect)
        removed = obs[:layer] + obs[layer:][:rect.start()] + obs[layer:][rect.end():]
        corrupted = self.lef[:start] + removed + self.lef[end:]
        self.assertTrue(any(error.startswith("PHY-003") for error in self._errors(corrupted)))

    def test_off_conductor_polygon_port_is_rejected(self):
        corrupted = self.lef.replace("      LAYER Metal1 ;", "      LAYER Metal1 ;\n        POLYGON 100 100 110 100 110 110 100 110 ;", 1)
        self.assertTrue(any(error.startswith("PHY-005") for error in self._errors(corrupted)))

    def test_disjoint_diagonal_conductors_do_not_become_bbox_shorts(self):
        gds = _write_fixture(self.root, "diagonal")
        pins = (Pin("p", "input", "analog", "sensor"), Pin("n", "input", "analog", "sensor"))
        macro = MacroDefinition("diagonal", "DIAGONAL", "RAW", "ihp-sg13cmos5l", pins, {"gds": str(gds)})
        geometry = extract_pin_conductors(gds, "RAW", [pin.name for pin in pins], layers=_LAYERS)
        self.assertNotEqual(geometry["pin_net_ids"]["p"], geometry["pin_net_ids"]["n"])
        self.assertEqual(physical_errors(emit_lef(macro, geometry), geometry, pins=pins, cell="DIAGONAL", gds_cell="RAW"), [])

    def test_disconnected_same_name_labels_fail(self):
        gds = _write_fixture(self.root, "same-name")
        with self.assertRaisesRegex(RuntimeError, "disconnected same-name"):
            extract_pin_conductors(gds, "RAW", ["sig"], layers=_LAYERS)

    def test_via_connected_pin_short_fails(self):
        gds = _write_fixture(self.root, "via-short")
        with self.assertRaisesRegex(RuntimeError, "physical short"):
            extract_pin_conductors(gds, "RAW", ["p", "n"], layers=_LAYERS)


def _write_fixture(directory, mode):
    path = directory / f"{mode}.gds"
    script = directory / f"{mode}.py"
    script.write_text(
        _PYA_FIXTURE
        .replace("__MODE__", repr(mode))
        .replace("__OUT__", repr(str(path))),
        encoding="utf-8",
    )
    result = subprocess.run(
        ["klayout", "-b", "-r", str(script)],
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0 or not path.is_file():
        raise RuntimeError(result.stderr.strip() or result.stdout.strip())
    return path
