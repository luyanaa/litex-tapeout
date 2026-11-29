import pya

from litex_tapeout.verify.streamout import streamout_errors


def _streams(tmp_path):
    source = pya.Layout()
    source.dbu = 0.001
    master = source.create_cell("analog_master")
    master.shapes(source.layer(8, 0)).insert(pya.Box(0, 0, 10000, 5000))
    master.shapes(source.layer(10, 0)).insert(pya.Box(1000, 1000, 3000, 3000))
    master.shapes(source.layer(8, 2)).insert(pya.Text("reference", pya.Trans(1500, 1500)))
    source_path = tmp_path / "macro.gds"
    source.write(str(source_path))
    merged = pya.Layout()
    merged.read(str(source_path))
    top = merged.create_cell("top")
    top.insert(pya.CellInstArray(merged.cell("analog_master").cell_index(), pya.Trans(40000, 60000)))
    output_path = tmp_path / "final.gds"
    merged.write(str(output_path))
    placement = {
        "name": "u_macro", "master": "analog_master", "origin_um": [40, 60],
        "orientation": "R0", "gds": str(source_path),
        "pins": {"reference": {"Metal1": [[41, 61, 42, 62]]}},
        "layers": {"Metal1": {"gds": 8, "purpose": 0}},
    }
    return merged, top, output_path, placement


def test_actual_stream_subtree_matches_odb_pin_geometry(tmp_path):
    _, _, output, placement = _streams(tmp_path)
    assert streamout_errors(output, "top", [placement]) == []
    # The same-master second instance must be matched by the real transform,
    # rather than arbitrarily accepting its geometry.
    placement["origin_um"] = [41, 60]
    assert any("STR-001" in error for error in streamout_errors(output, "top", [placement]))


def test_empty_macro_that_klayout_does_not_mark_ghost_is_rejected(tmp_path):
    layout, _, output, placement = _streams(tmp_path)
    layout.cell("analog_master").clear()
    layout.write(str(output))
    assert not layout.cell("analog_master").is_ghost_cell()
    assert any("STR-002" in error for error in streamout_errors(output, "top", [placement]))


def test_wrong_transformed_pin_and_dropped_lower_layer_fail(tmp_path):
    layout, _, output, placement = _streams(tmp_path)
    placement["pins"]["reference"]["Metal1"] = [[49, 64, 51, 66]]
    assert any("STR-003" in error for error in streamout_errors(output, "top", [placement]))
    layout.cell("analog_master").shapes(layout.layer(10, 0)).clear()
    layout.write(str(output))
    assert any("STR-002" in error for error in streamout_errors(output, "top", [placement]))


def test_added_geometry_on_previously_unused_layer_is_rejected(tmp_path):
    layout, _, output, placement = _streams(tmp_path)
    layout.cell("analog_master").shapes(layout.layer(30, 0)).insert(pya.Box(0, 0, 10000, 1000))
    layout.write(str(output))
    assert any("STR-002" in error for error in streamout_errors(output, "top", [placement]))


def test_normalized_view_matches_negative_origin_source_and_rejects_new_metal(tmp_path):
    from litex_tapeout.ip.views.gds import write_integration_gds
    from litex_tapeout.verify.streamout import normalized_gds_errors

    source = pya.Layout()
    source.dbu = 0.001
    raw = source.create_cell("physical_source")
    raw.shapes(source.layer(8, 0)).insert(pya.Box(-5000, -3000, 15000, 7000))
    raw.shapes(source.layer(8, 2)).insert(pya.Text("reference", pya.Trans(0, 0)))
    path = tmp_path / "source.gds"
    source.write(str(path))
    normalized = write_integration_gds(path, "physical_source", "logical", tmp_path / "normalized.gds")
    assert normalized_gds_errors(path, "physical_source", normalized, "logical") == []
    changed = pya.Layout()
    changed.read(str(normalized))
    changed.cell("logical").shapes(changed.layer(30, 0)).insert(pya.Box(0, 0, 100, 100))
    changed.write(str(normalized))
    assert any(error.startswith("STR-004") for error in normalized_gds_errors(path, "physical_source", normalized, "logical"))
