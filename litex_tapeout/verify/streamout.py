"""Compare actual placed OpenDB macro terminals with the merged GDS stream."""



def normalized_gds_errors(source_gds, source_cell, integration_gds, master):
    """Check the actual integration wrapper against the untouched source."""
    import pya

    source = pya.Layout()
    source.read(str(source_gds))
    original = source.cell(source_cell)
    integration = pya.Layout()
    integration.read(str(integration_gds))
    wrapper = integration.cell(master)
    if original is None or original.is_empty() or wrapper is None or wrapper.is_empty():
        return [f"STR-004: missing or empty source {source_cell} or normalized master {master}"]
    bounds = original.bbox()
    transform = pya.ICplxTrans(source.dbu / integration.dbu, 0, False,
                              -round(bounds.left * source.dbu / integration.dbu),
                              -round(bounds.bottom * source.dbu / integration.dbu))
    specs = {(layout.get_info(index).layer, layout.get_info(index).datatype)
             for layout in (source, integration) for index in layout.layer_indexes()}
    errors = []
    for layer, datatype in sorted(specs):
        source_index = source.find_layer(layer, datatype)
        integration_index = integration.find_layer(layer, datatype)
        expected = pya.Region() if source_index is None else pya.Region(original.begin_shapes_rec(source_index))
        actual = pya.Region() if integration_index is None else pya.Region(wrapper.begin_shapes_rec(integration_index))
        expected.flatten()
        actual.flatten()
        if not (expected.transformed(transform) ^ actual).is_empty():
            errors.append(f"STR-004: normalized master {master} differs from source on {layer}/{datatype}")
    return errors


def streamout_errors(gds, top_name, placements):
    """Placements come from OpenDB, never from requested placement coordinates.

    Each entry has name, master, origin_um, orientation, gds and pins. Pins map
    pin names to {layer: [[x0,y0,x1,y1], ...]} in transformed design microns.
    The GDS view must be the normalized integration view of the logical master.
    """
    import pya

    final = pya.Layout()
    final.read(str(gds))
    top = final.cell(top_name)
    if top is None:
        return [f"STR-001: output GDS has no top {top_name}"]
    errors = []
    available = list(top.each_inst())
    consumed = set()
    for placed in placements:
        name = placed["name"]
        master = placed["master"]
        source = pya.Layout()
        source.read(str(placed["gds"]))
        raw = source.cell(master)
        if raw is None or raw.is_empty():
            errors.append(f"STR-001: {name}: integration view has no nonempty {master}")
            continue
        expected_transform = _transform(pya, placed["orientation"], placed["origin_um"])
        candidates = []
        for index, instance in enumerate(available):
            if index in consumed or instance.cell.name != master:
                continue
            transform = instance.dcplx_trans
            if transform == expected_transform:
                candidates.append((index, instance))
        if len(candidates) != 1:
            errors.append(f"STR-001: {name}: expected one {master} at actual ODB transform {expected_transform}, found {len(candidates)}")
            continue
        index, instance = candidates[0]
        consumed.add(index)
        specs = {
            (layout.get_info(layer).layer, layout.get_info(layer).datatype)
            for layout in (source, final) for layer in layout.layer_indexes()
        }
        for number, datatype in sorted(specs):
            info = pya.LayerInfo(number, datatype)
            source_layer = source.find_layer(number, datatype)
            target_layer = final.find_layer(number, datatype)
            expected = pya.Region() if source_layer is None else pya.Region(raw.begin_shapes_rec(source_layer))
            actual = pya.Region() if target_layer is None else pya.Region(instance.cell.begin_shapes_rec(target_layer))
            expected.flatten()
            actual.flatten()
            # Compare in physical units even when stream-out changes the DBU.
            if abs(source.dbu - final.dbu) > 1e-12:
                expected = expected.transformed(pya.ICplxTrans(source.dbu / final.dbu, 0, False, 0, 0))
            if not (expected ^ actual).is_empty():
                errors.append(f"STR-002: {name}: merged master differs on source layer {info}")
        for pin, layers in placed["pins"].items():
            for layer, rectangles in layers.items():
                spec = placed["layers"][layer]
                layer_index = final.find_layer(spec["gds"], spec.get("purpose", 0))
                if layer_index is None:
                    errors.append(f"STR-003: {name}.{pin}: missing output layer {layer}")
                    continue
                # Use the placed macro subtree, not other nets that happen to
                # occupy the same location elsewhere in the output design.
                metal = pya.Region(instance.cell.begin_shapes_rec(layer_index))
                metal.transform(instance.cplx_trans)
                for rect in rectangles:
                    box = pya.Box(*(round(value / final.dbu) for value in rect))
                    if not (pya.Region(box) - metal).is_empty():
                        errors.append(f"STR-003: {name}.{pin}: transformed ODB {layer} pin has no matching streamed conductor")
    return errors


def _transform(pya, orientation, origin):
    transforms = {
        "R0": (0, False), "N": (0, False),
        "R90": (90, False), "W": (90, False),
        "R180": (180, False), "S": (180, False),
        "R270": (270, False), "E": (270, False),
        "MX": (0, True), "FS": (0, True),
        "MY": (180, True), "FN": (180, True),
        "MXR90": (90, True), "FW": (90, True),
        "MYR90": (270, True), "FE": (270, True),
    }
    try:
        angle, mirror = transforms[orientation]
    except KeyError:
        raise ValueError(f"unsupported OpenDB orientation {orientation}") from None
    return pya.DCplxTrans(1, angle, mirror, *origin)
