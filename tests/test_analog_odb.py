"""Exercise analog ODB failure checks against real OpenDB geometry."""

import json
import os
import shlex
import subprocess
from pathlib import Path

import pya
import pytest

from litex_tapeout.flow.views import prepare_views
from litex_tapeout.ip.macro import MacroDefinition, Pin
from litex_tapeout.pdk import resolve


ROOT = Path(__file__).resolve().parents[1]
ROUTE = {
    "segments": [
        {"layer": "Metal1", "width": 0.16, "points": [[30.5, 30.5], [32.0, 30.5]]},
        {"layer": "Metal2", "width": 0.20, "points": [[32.0, 30.5], [40.0, 30.5]]},
    ],
    "vias": [{"name": "Via1_s", "at": [32.0, 30.5]}],
    "ports": {"vref": {"layer": "Metal2", "rect": [39.8, 30.3, 40.2, 30.7]}},
}


@pytest.fixture(scope="module")
def analog_fixture(tmp_path_factory):
    work = tmp_path_factory.mktemp("analog-odb-contract")
    layout = pya.Layout()
    layout.dbu = 0.001
    source_cell = layout.create_cell("physical_source")
    source_cell.shapes(layout.layer(8, 0)).insert(pya.Box(0, 0, 1000, 1000))
    source_cell.shapes(layout.layer(8, 2)).insert(pya.Text("reference", pya.Trans(500, 500)))
    source_gds = work / "source.gds"
    layout.write(str(source_gds))

    macro = MacroDefinition(
        name="odb-probe",
        cell="odb_probe_macro",
        gds_cell="physical_source",
        pdk="ihp-sg13cmos5l",
        pins=(Pin("reference", "input", "analog", "reference", frozenset({"fixed", "no_buffer"})),),
        views={"gds": str(source_gds)},
        source_root=work,
        keepout_um=0,
    )
    views = prepare_views(macro, ROOT, work / "views")
    definition = work / "macro.json"
    definition.write_text(json.dumps({
        "name": macro.name,
        "cell": macro.cell,
        "gds_cell": macro.gds_cell,
        "pdk": macro.pdk,
        "pins": [{
            "name": "reference",
            "direction": "input",
            "electrical_type": "analog",
            "role": "reference",
            "policies": ["fixed", "no_buffer"],
        }],
        "views": {"gds": str(source_gds)},
        "source_root": str(work),
        "keepout_um": 0,
    }), encoding="utf-8")
    manifest = work / "instances.json"
    manifest.write_text(json.dumps({
        "definitions": {"probe": str(definition)},
        "instances": [{
            "macro": "probe",
            "name": "u_probe",
            "connections": {"reference": {
                "name": "N_REFERENCE",
                "electrical_type": "analog",
                "role": "reference",
                "policies": ["fixed", "no_buffer"],
                "routing": ROUTE,
            }},
            "location": [30, 30],
            "orientation": "R0",
        }],
    }), encoding="utf-8")
    pdk = resolve()
    tech_lef = pdk.pdk_dir / "libs.ref/sg13cmos5l_stdcell/lef/sg13cmos5l_tech.lef"
    return {
        "root": work,
        "manifest": manifest,
        "views": views,
        "tech_lef": tech_lef,
    }


def _run_openroad(work, script):
    script_path = work / "run_openroad.py"
    script_path.write_text(script, encoding="utf-8")
    site_paths = "$(python3 -c 'import sys; print(\":\".join(p for p in sys.path if \"site-packages\" in p))')"
    command = (
        f'export PYTHONPATH="{site_paths}${{PYTHONPATH:+:$PYTHONPATH}}"; '
        "openroad -python -exit -no_splash " + shlex.quote(str(script_path))
    )
    return subprocess.run(
        ["nix-shell", "deps/librelane", "--run", command],
        cwd=ROOT,
        text=True,
        capture_output=True,
        env=os.environ.copy(),
        check=False,
    )


def _make_actual_odb(work, fixture, binding="expected", wire=None):
    output = work / "input.odb"
    script = f'''import odb

db = odb.dbDatabase.create()
odb.read_lef(db, {str(fixture["tech_lef"])!r})
lib = odb.read_lef(db, {str(fixture["views"]["lef"])!r})
chip = odb.dbChip.create(db, db.getTech())
block = odb.dbBlock.create(chip, "analog_probe")
block.setDefUnits(1000)
block.setDieArea(odb.Rect(0, 0, 100000, 100000))
inst = odb.dbInst.create(block, lib.findMaster("odb_probe_macro"), "u_probe")
inst.setOrient("R0")
inst.setLocation(30000, 30000)
inst.setPlacementStatus("LOCKED")
actual_bbox = inst.getBBox()
odb.dbBlockage.create(block, actual_bbox.xMin(), actual_bbox.yMin(), actual_bbox.xMax(), actual_bbox.yMax())
net = odb.dbNet.create(block, "N_REFERENCE")
wrong = odb.dbNet.create(block, "WRONG_BINDING")
actual_iterm = inst.findITerm("reference")
actual_iterm.connect(wrong if {binding!r} == "wrong" else net)
bterm = odb.dbBTerm.create(net, "vref")
bpin = odb.dbBPin.create(bterm)
odb.dbBox.create(bpin, db.getTech().findLayer("Metal2"), 39800, 30300, 40200, 30700)
bpin.setPlacementStatus("FIRM")
wire_mode = {wire!r}
if wire_mode in ("missing_via", "short", "short_rect", "short_extension", "fixed_extension"):
    actual_wire = odb.dbWire.create(net)
    encoder = odb.dbWireEncoder()
    encoder.begin(actual_wire)
    encoder.newPath(db.getTech().findLayer("Metal1"), "FIXED")
    encoder.addPoint(30500, 30500)
    encoder.addITerm(actual_iterm)
    if wire_mode == "missing_via":
        encoder.addPoint(40000, 30500)
        encoder.addBTerm(bterm)
    else:
        encoder.addPoint(32000, 30500)
        via = next(via for via in db.getTech().getVias() if via.getName() == "Via1_s")
        encoder.addTechVia(via)
        if wire_mode == "fixed_extension":
            encoder.addPoint(40000, 30500, 300, 0)
        else:
            encoder.addPoint(40000, 30500)
        encoder.addBTerm(bterm)
    encoder.end()
    net.setWireType("FIXED")
if wire_mode in ("short", "short_rect", "short_extension"):
    digital = odb.dbNet.create(block, "N_DIGITAL")
    digital_wire = odb.dbWire.create(digital)
    digital_encoder = odb.dbWireEncoder()
    digital_encoder.begin(digital_wire)
    digital_encoder.newPath(db.getTech().findLayer("Metal2"), "ROUTED")
    if wire_mode == "short_rect":
        digital_encoder.addPoint(35000, 31500)
        digital_encoder.addRect(-100, -1100, 100, 100)
        digital_encoder.addPoint(41000, 31500)
    elif wire_mode == "short_extension":
        digital_encoder.addPoint(41000, 30500, 1200, 0)
        digital_encoder.addPoint(42000, 30500)
    else:
        digital_encoder.addPoint(35000, 30500)
        digital_encoder.addPoint(41000, 30500)
    digital_encoder.end()
    digital.setWireType("ROUTED")
inst.setDoNotTouch(True)
net.setDoNotTouch(True)
odb.write_db(db, {str(output)!r})
'''
    result = _run_openroad(work, script)
    assert result.returncode == 0, result.stdout + result.stderr
    return output


def _invoke_engine(work, fixture, input_odb, action):
    request = {
        "action": action,
        "input_odb": str(input_odb),
        "report": str(work / "report.json"),
        "manifests": [str(fixture["manifest"])],
        "macros": {"odb_probe_macro": {
            "gds": str(fixture["views"]["gds"]),
            "lef": str(fixture["views"]["lef"]),
            "liberty": str(fixture["views"]["liberty"]),
        }},
        "design_name": "analog_probe",
        "output_odb": str(work / "output.odb"),
        "output_def": str(work / "output.def"),
    }
    request_path = work / "request.json"
    error_path = work / "engine_error.txt"
    request_path.write_text(json.dumps(request), encoding="utf-8")
    script = f'''import json
import sys
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from litex_tapeout.flow.odb_analog import run
try:
    run(json.loads(Path({str(request_path)!r}).read_text(encoding="utf-8")))
except Exception as error:
    Path({str(error_path)!r}).write_text(type(error).__name__ + ": " + str(error), encoding="utf-8")
'''
    result = _run_openroad(work, script)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (work / "report.json").is_file(), result.stdout + result.stderr
    return error_path.read_text(encoding="utf-8") if error_path.exists() else None


def _invoke_route_less_supply_proof(work, input_odb, disconnected=False):
    error_path = work / "supply_proof_error.txt"
    script = f'''import odb
import sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, {str(ROOT)!r})
from litex_tapeout.flow.odb_analog import _check_route_less_supply_proof

db = odb.dbDatabase.create()
odb.read_db(db, {str(input_odb)!r})
block = db.getChip().getBlock()
net = block.findNet("N_REFERENCE")
net.setDoNotTouch(False)
net.setSigType("POWER")
first = block.findInst("u_probe")
master = first.getMaster()
second = odb.dbInst.create(block, master, "u_probe2")
second.setOrient("R0")
second.setLocation(50000, 30000)
second.setPlacementStatus("LOCKED")
second.findITerm("reference").connect(net)

def pin_rect(iterm):
    layer, rect = next(
        (layer, rect) for layer, rect in iterm.getGeometries()
        if layer.getName() == "Metal1"
    )
    return layer, (rect.xMin(), rect.yMin(), rect.xMax(), rect.yMax())

first_layer, first_rect = pin_rect(first.findITerm("reference"))
second_layer, second_rect = pin_rect(second.findITerm("reference"))
assert first_layer.getName() == second_layer.getName()
bterm = odb.dbBTerm.create(net, "VDD")
bterm.setSigType("POWER")
bpin = odb.dbBPin.create(bterm)
bterm_x = max(first_rect[2], second_rect[2]) + 5000
bterm_rect = (bterm_x, min(first_rect[1], second_rect[1]), bterm_x + 1000,
              max(first_rect[3], second_rect[3]))
odb.dbBox.create(bpin, first_layer, *bterm_rect)
bpin.setPlacementStatus("FIRM")
swire = odb.dbSWire.create(net, "ROUTED")
if {disconnected!r}:
    box = first_rect
else:
    box = (min(first_rect[0], second_rect[0]), min(first_rect[1], second_rect[1]),
           bterm_rect[2], max(first_rect[3], second_rect[3]))
odb.dbSBox.create(swire, first_layer, *box, "STRIPE")

pin = SimpleNamespace(lef_name=lambda: "reference")
contract = SimpleNamespace(electrical_type="supply")
metadata = {{
    "contract": contract,
    "routing": None,
    "pins": [(SimpleNamespace(name="u_probe"), pin), (SimpleNamespace(name="u_probe2"), pin)],
}}
try:
    _check_route_less_supply_proof(block, {{"N_REFERENCE": metadata}})
except Exception as error:
    Path({str(error_path)!r}).write_text(type(error).__name__ + ": " + str(error), encoding="utf-8")
'''
    result = _run_openroad(work, script)
    assert result.returncode == 0, result.stdout + result.stderr
    return error_path.read_text(encoding="utf-8") if error_path.exists() else None


def _invoke_topology_policy(work, fixture, input_odb, policies, role, consumer):
    error_path = work / "topology_policy_error.txt"
    cells_lef = fixture["tech_lef"].with_name("sg13cmos5l_stdcell.lef")
    tie_master = None
    if consumer == "tie_pg":
        tie_master = next(
            line.strip().split()[1]
            for line in cells_lef.read_text(encoding="utf-8").splitlines()
            if line.strip().startswith("MACRO ")
            and any(token in line.strip().split()[1].lower() for token in ("tiehi", "tielo", "tie_hi", "tie_lo"))
        )
    script = f'''import odb
import sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, {str(ROOT)!r})
from litex_tapeout.flow.odb_analog import _check_protected_topology, _enum_name

db = odb.dbDatabase.create()
odb.read_db(db, {str(input_odb)!r})
block = db.getChip().getBlock()
net = block.findNet("N_REFERENCE")
net.setDoNotTouch(False)
if {consumer!r} == "buffer":
    lib = odb.read_lef(db, {str(cells_lef)!r})
    load = odb.dbInst.create(block, lib.findMaster("sg13cmos5l_buf_1"), "inserted_buffer")
    load.findITerm("A").connect(net)
elif {consumer!r} == "ordinary":
    load = odb.dbInst.create(block, block.findInst("u_probe").getMaster(), "ordinary_load")
    load.setOrient("R0")
    load.setLocation(50000, 30000)
    load.findITerm("reference").connect(net)
elif {consumer!r} == "tie_pg":
    lib = odb.read_lef(db, {str(cells_lef)!r})
    load = odb.dbInst.create(block, lib.findMaster({tie_master!r}), "tie_pg_load")
    power_terms = [
        iterm for iterm in load.getITerms()
        if _enum_name(iterm.getMTerm().getSigType()).upper() == "POWER"
    ]
    if not power_terms:
        raise RuntimeError("actual tie cell has no inspectable POWER ITerm")
    power_terms[0].connect(net)

pin = SimpleNamespace(name="reference", lef_name=lambda: "reference")
macro = SimpleNamespace(pins=(pin,))
expected = SimpleNamespace(
    name="u_probe",
    macro=macro,
    connections={{"reference": SimpleNamespace(name="N_REFERENCE")}},
)
metadata = {{
    "contract": SimpleNamespace(role={role!r}),
    "routing": None,
    "policies": set({tuple(policies)!r}),
}}
try:
    _check_protected_topology(block, [expected], {{"N_REFERENCE": metadata}})
except Exception as error:
    Path({str(error_path)!r}).write_text(type(error).__name__ + ": " + str(error), encoding="utf-8")
'''
    result = _run_openroad(work, script)
    assert result.returncode == 0, result.stdout + result.stderr
    return error_path.read_text(encoding="utf-8") if error_path.exists() else None


@pytest.mark.parametrize(
    ("wire", "expected_error"),
    [
        (None, "no actual dbWire conductor exists"),
        ("missing_via", "paths differ from the explicit fixed-route graph"),
        ("fixed_extension", "extended dbWire point on explicit fixed route"),
    ],
)
def test_check_rejects_missing_actual_route_geometry(analog_fixture, tmp_path, wire, expected_error):
    input_odb = _make_actual_odb(tmp_path, analog_fixture, wire=wire)
    error = _invoke_engine(tmp_path, analog_fixture, input_odb, "check")
    assert error is not None
    assert "N_REFERENCE" in error
    assert expected_error in error


@pytest.mark.parametrize("wire", ["short", "short_rect", "short_extension"])
def test_check_rejects_short_against_another_net_actual_wire(analog_fixture, tmp_path, wire):
    input_odb = _make_actual_odb(tmp_path, analog_fixture, wire=wire)
    error = _invoke_engine(tmp_path, analog_fixture, input_odb, "check")
    assert error is not None
    assert "physical short" in error
    assert "N_REFERENCE" in error
    assert "N_DIGITAL" in error


def test_route_less_supply_proof_uses_connected_swire_geometry(analog_fixture, tmp_path):
    input_odb = _make_actual_odb(tmp_path, analog_fixture)
    assert _invoke_route_less_supply_proof(tmp_path, input_odb) is None
    error = _invoke_route_less_supply_proof(tmp_path, input_odb, disconnected=True)
    assert error is not None
    assert "actual PDN conductor does not overlap macro ITerm u_probe2:reference" in error


def test_via_component_links_follow_each_actual_cut_position(analog_fixture, tmp_path):
    error_path = tmp_path / "cut_component_error.txt"
    script = f'''import odb
import pya
import sys
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from litex_tapeout.flow.odb_analog import _decode_via, _metal_component_graph

db = odb.dbDatabase.create()
odb.read_lef(db, {str(analog_fixture["tech_lef"])!r})
tech = db.getTech()
chip = odb.dbChip.create(db, tech)
block = odb.dbBlock.create(chip, "via_component_probe")
block.setDefUnits(1000)
block.setDieArea(odb.Rect(0, 0, 100000, 100000))
net = odb.dbNet.create(block, "N_VIA")
via = next(via for via in tech.getVias() if via.getName() == "Via1_s")
first = _decode_via(via, (0, 0))
second = _decode_via(via, (10000, 0))
record = dict(first)
record["boxes"] = first["boxes"] + second["boxes"]
record["cut_boxes"] = first["cut_boxes"] + second["cut_boxes"]
decoded = {{"segment_boxes": [], "rects": [], "special_boxes": [], "vias": [record]}}
graph = _metal_component_graph(block, net, decoded, pya)
first_bottom_rect = next(rect for layer, rect in first["boxes"] if layer == first["bottom"])
second_top_rect = next(rect for layer, rect in second["boxes"] if layer == second["top"])
first_bottom = graph["overlaps"](first["bottom"], first_bottom_rect)[0]
second_top = graph["overlaps"](second["top"], second_top_rect)[0]
if graph["find"](first_bottom) == graph["find"](second_top):
    Path({str(error_path)!r}).write_text("distinct via cut positions were joined together", encoding="utf-8")
'''
    result = _run_openroad(tmp_path, script)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not error_path.exists()



def test_bind_refuses_an_existing_wrong_nonnull_iterm_net(analog_fixture, tmp_path):
    input_odb = _make_actual_odb(tmp_path, analog_fixture, binding="wrong")
    error = _invoke_engine(tmp_path, analog_fixture, input_odb, "bind")
    assert error is not None
    assert "refusing to replace existing non-null net 'WRONG_BINDING' with 'N_REFERENCE'" in error



def test_no_buffer_is_not_overridden_by_cts_allowed(analog_fixture, tmp_path):
    input_odb = _make_actual_odb(tmp_path, analog_fixture)
    error = _invoke_topology_policy(
        tmp_path, analog_fixture, input_odb, ("no_buffer", "cts_allowed"), "clock", "buffer"
    )
    assert error is not None
    assert "forbidden inserted topology cell inserted_buffer:A" in error


def test_cts_allowed_buffer_remains_legal_with_no_tie(analog_fixture, tmp_path):
    input_odb = _make_actual_odb(tmp_path, analog_fixture)
    assert _invoke_topology_policy(
        tmp_path, analog_fixture, input_odb, ("no_tie", "cts_allowed"), "clock", "buffer"
    ) is None


def test_ordinary_macro_load_is_legal_on_no_buffer_net(analog_fixture, tmp_path):
    input_odb = _make_actual_odb(tmp_path, analog_fixture)
    assert _invoke_topology_policy(
        tmp_path, analog_fixture, input_odb, ("no_buffer",), "reference", "ordinary"
    ) is None


def test_tie_cell_pg_pin_is_not_a_no_tie_signal_attachment(analog_fixture, tmp_path):
    input_odb = _make_actual_odb(tmp_path, analog_fixture)
    assert _invoke_topology_policy(
        tmp_path, analog_fixture, input_odb, ("no_tie",), "supply", "tie_pg"
    ) is None


def test_guard_rejects_an_unwanted_attachment_to_fixed_single_iterm_route(analog_fixture, tmp_path):
    input_odb = _make_actual_odb(tmp_path, analog_fixture)
    cells_lef = analog_fixture["tech_lef"].with_name("sg13cmos5l_stdcell.lef")
    script = f'''import odb
db = odb.dbDatabase.create()
odb.read_db(db, {str(input_odb)!r})
lib = odb.read_lef(db, {str(cells_lef)!r})
block = db.getChip().getBlock()
net = block.findNet("N_REFERENCE")
net.setDoNotTouch(False)
inst = odb.dbInst.create(block, lib.findMaster("sg13cmos5l_buf_1"), "inserted_buffer")
inst.findITerm("A").connect(net)
odb.write_db(db, {str(tmp_path / "changed.odb")!r})
'''
    result = _run_openroad(tmp_path, script)
    assert result.returncode == 0, result.stdout + result.stderr
    error = _invoke_engine(tmp_path, analog_fixture, tmp_path / "changed.odb", "guard")
    assert error is not None
    assert "unexpected connected ITerm inserted_buffer:A on explicit fixed route" in error
