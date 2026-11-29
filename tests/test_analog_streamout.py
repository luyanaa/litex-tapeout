"""Exercise the locked OpenDB -> DEF -> KLayout stream-out boundary."""

import os
import subprocess
import tempfile
from pathlib import Path

import pya

from litex_tapeout.flow.views import prepare_views
from litex_tapeout.ip.macro import MacroDefinition, Pin
from litex_tapeout.pdk import resolve


ROOT = Path(__file__).resolve().parents[1]


def test_nonzero_placement_preserves_normalized_macro_geometry():
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        layout = pya.Layout()
        layout.dbu = 0.001
        raw = layout.create_cell("physical_source")
        child = layout.create_cell("internal_geometry")
        child.shapes(layout.layer(8, 0)).insert(pya.Box(-5000, -3000, 15000, 7000))
        raw.insert(pya.CellInstArray(child.cell_index(), pya.Trans()))
        raw.shapes(layout.layer(8, 2)).insert(pya.Text("reference", pya.Trans(-3000, -1000)))
        raw.shapes(layout.layer(10, 0)).insert(pya.Polygon([
            pya.Point(1000, 1000), pya.Point(4000, 1000), pya.Point(4000, 5000),
            pya.Point(3000, 5000), pya.Point(3000, 2000), pya.Point(1000, 2000),
        ]))
        source = work / "source.gds"
        layout.write(str(source))
        macro = MacroDefinition(
            name="roundtrip-fixture", cell="logical_master", gds_cell=raw.name,
            pdk="ihp-sg13cmos5l", pins=(Pin("reference", "output", "analog", "reference", frozenset({"no_buffer"})),),
            views={"gds": str(source)}, source_root=work,
        )
        views = prepare_views(macro, ROOT, work / "views")
        pdk = resolve()
        tech = pdk.pdk_dir / "libs.ref/sg13cmos5l_stdcell/lef/sg13cmos5l_tech.lef"
        script = work / "place.py"
        script.write_text(f'''import odb
from pathlib import Path
db = odb.dbDatabase.create()
odb.read_lef(db, {str(tech)!r})
lib = odb.read_lef(db, {str(views['lef'])!r})
chip = odb.dbChip.create(db, db.getTech())
block = odb.dbBlock.create(chip, "roundtrip")
block.setDefUnits(1000)
block.setDieArea(odb.Rect(0, 0, 200000, 200000))
inst = odb.dbInst.create(block, lib.findMaster("logical_master"), "u_analog")
inst.setOrient("R0")
inst.setLocation(40000, 60000)
inst.setPlacementStatus("LOCKED")
net = odb.dbNet.create(block, "actual_reference_net")
inst.findITerm("reference").connect(net)
import json
rects = [(layer.getName(), [rect.xMin(), rect.yMin(), rect.xMax(), rect.yMax()]) for layer, rect in inst.findITerm("reference").getGeometries()]
Path({str(work / 'pin.json')!r}).write_text(json.dumps(rects))
odb.write_db(db, {str(work / 'placed.odb')!r})
odb.write_def(block, {str(work / 'placed.def')!r})
''', encoding="utf-8")
        result = subprocess.run(
            ["nix-shell", "deps/librelane", "--run", f"openroad -python -exit -no_splash {script}"],
            cwd=ROOT, text=True, capture_output=True, env=os.environ.copy(), check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        final = work / "final.gds"
        technology = pdk.pdk_dir / "libs.tech/klayout/tech"
        result = subprocess.run([
            str(ROOT / ".venv/bin/python"),
            str(ROOT / "deps/librelane/librelane/scripts/klayout/stream_out.py"),
            "-o", str(final), "-l", str(tech), "-l", str(views["lef"]),
            "-T", str(technology / "sg13cmos5l.lyt"),
            "-P", str(technology / "sg13cmos5l.lyp"),
            "-M", str(technology / "sg13cmos5l.map"),
            "-w", str(views["gds"]), "-t", "roundtrip", str(work / "placed.def"),
        ], cwd=ROOT, text=True, capture_output=True, check=False)
        assert result.returncode == 0, result.stdout + result.stderr
        merged = pya.Layout()
        merged.read(str(final))
        top = merged.cell("roundtrip")
        assert top is not None
        # Entire source geometry, not just a bbox or successful tool exit.
        transform = pya.Trans(45000, 63000)
        for gds_layer in (8, 10):
            expected = pya.Region(raw.begin_shapes_rec(layout.layer(gds_layer, 0))).transformed(transform)
            actual = pya.Region(top.begin_shapes_rec(merged.layer(gds_layer, 0)))
            assert not expected.is_empty()
            assert (actual ^ expected).is_empty(), f"layer {gds_layer}: geometry shifted, dropped, or duplicated"
        import json
        pins = json.loads((work / "pin.json").read_text(encoding="utf-8"))
        actual = pya.Region(top.begin_shapes_rec(merged.layer(8, 0)))
        for layer, rect in pins:
            assert layer == "Metal1"
            assert (pya.Region(pya.Box(*rect)) - actual).is_empty(), "ODB pin is outside streamed conductor"
        # Normalization must never alter the source stream.
        unchanged = pya.Layout()
        unchanged.read(str(source))
        assert unchanged.cell("physical_source").bbox() == pya.Box(-5000, -3000, 15000, 7000)
