#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

import json
import subprocess
import tempfile
from pathlib import Path

from litex_tapeout.ip.views.technology import physical_layers
from litex_tapeout.pdk import DEFAULT_PROCESS


_SCRIPT = r"""
import json
from pathlib import Path
import pya

config = json.loads(__CONFIG__)
layout = pya.Layout()
layout.read(__GDS__)
top = layout.cell(__CELL__)
if top is None:
    raise RuntimeError("GDS cell was not found: " + __CELL__)


def layer_spec(value):
    if isinstance(value, dict):
        return int(value.get("gds", value.get("layer"))), int(value.get("datatype", 0))
    if isinstance(value, (list, tuple)):
        return int(value[0]), int(value[1]) if len(value) > 1 else 0
    return int(value), 0


metal_specs = {name: layer_spec(value) for name, value in config["metals"].items()}
via_specs = {name: layer_spec(value) for name, value in config["vias"].items()}
metal_datatypes = set(int(value) for value in config["metal_datatypes"])
via_datatypes = set(int(value) for value in config["via_datatypes"])
label_datatypes = set(int(value) for value in config["label_datatypes"])


def layer_indexes(specs, datatypes):
    result = {}
    for name, (layer, purpose) in specs.items():
        indexes = []
        for datatype in sorted(datatypes | {purpose}):
            index = layout.find_layer(layer, datatype)
            if index is not None and index >= 0:
                indexes.append((datatype, index))
        result[name] = indexes
    return result


metal_indexes = layer_indexes(metal_specs, metal_datatypes)
via_indexes = layer_indexes(via_specs, via_datatypes)
label_indexes = {}
for name, (layer, _) in metal_specs.items():
    indexes = []
    for datatype in sorted(label_datatypes):
        index = layout.find_layer(layer, datatype)
        if index is not None and index >= 0:
            indexes.append((datatype, index))
    label_indexes[name] = indexes

all_indexes = sorted({
    index
    for group in (metal_indexes, via_indexes, label_indexes)
    for entries in group.values()
    for _, index in entries
})
if not all_indexes:
    raise RuntimeError("no physical routing layers are present in the GDS")

extractor = pya.LayoutToNetlist(
    pya.RecursiveShapeIterator(layout, top, all_indexes)
)
metal_layers = {}
for name, entries in metal_indexes.items():
    regions = [
        extractor.make_polygon_layer(index, f"{name}_{datatype}")
        for datatype, index in entries
    ]
    metal_layers[name] = regions
    for region in regions:
        extractor.connect(region)
    for left_index, left in enumerate(regions):
        for right in regions[left_index + 1:]:
            extractor.connect(left, right)
    for datatype, index in label_indexes[name]:
        labels = extractor.make_text_layer(index, f"{name}_labels_{datatype}")
        for region in regions:
            extractor.connect(region, labels)

via_layers = {}
for name, entries in via_indexes.items():
    via_layers[name] = [
        extractor.make_polygon_layer(index, f"{name}_{datatype}")
        for datatype, index in entries
    ]

for lower, via, upper in config["connections"]:
    for via_region in via_layers.get(via, ()):
        extractor.connect(via_region)
        for lower_region in metal_layers.get(lower, ()):
            extractor.connect(lower_region, via_region)
        for upper_region in metal_layers.get(upper, ()):
            extractor.connect(via_region, upper_region)
extractor.extract_netlist()


def geometry_from_layout(indexes):
    region = pya.Region()
    polygons = []
    for _, index in indexes:
        iterator = top.begin_shapes_rec(index)
        while not iterator.at_end():
            shape = iterator.shape()
            if shape.is_box() or shape.is_polygon() or shape.is_simple_polygon() or shape.is_path():
                polygon = shape.polygon.transformed(iterator.itrans())
                region.insert(polygon)
                polygons.append(polygon)
            iterator.next()
    region.merge()
    return region, polygons


metal_geometry = {
    name: geometry_from_layout(entries)
    for name, entries in metal_indexes.items()
}
metal_regions = {name: result[0] for name, result in metal_geometry.items()}
metal_polygons = {name: result[1] for name, result in metal_geometry.items()}
via_regions = {
    name: geometry_from_layout(entries)[0]
    for name, entries in via_indexes.items()
}

box = top.bbox()
if box.right <= box.left or box.top <= box.bottom:
    raise RuntimeError("GDS cell has empty physical bounds")
offset_x, offset_y = box.left, box.bottom
dbu = layout.dbu



def text_records():
    records = []
    for layer_name, entries in label_indexes.items():
        for _, index in entries:
            iterator = top.begin_shapes_rec(index)
            while not iterator.at_end():
                shape = iterator.shape()
                if shape.is_text():
                    text = shape.text.transformed(iterator.itrans())
                    point = text.trans.disp
                    records.append({
                        "name": text.string,
                        "layer": layer_name,
                        "point": [int(point.x), int(point.y)],
                        "top_level": iterator.cell_index() == top.cell_index(),
                        "owner": iterator.cell().name,
                    })
                iterator.next()
    return records


all_labels = text_records()
wanted = set(__PINS__)
top_labels = {
    pin: [item for item in all_labels if item["top_level"] and item["name"] == pin]
    for pin in wanted
}
child_labels = {
    pin: [item for item in all_labels if not item["top_level"] and item["name"] == pin]
    for pin in wanted
}


def net_at(layer_name, point):
    candidates = {}
    for region in metal_layers.get(layer_name, ()):
        net = extractor.probe_net(region, pya.Point(point[0], point[1]))
        if net is not None:
            candidates[int(net.cluster_id)] = net
    if len(candidates) > 1:
        raise RuntimeError(
            "ambiguous GDS label resolves to multiple nets on "
            + layer_name
            + " at "
            + str(point)
        )
    return next(iter(candidates.values())) if candidates else None


pin_nets = {}
for pin in __PINS__:
    labels = top_labels[pin]
    if not labels:
        if child_labels[pin]:
            raise RuntimeError(
                "pin "
                + pin
                + " has only hierarchical GDS labels; a top-level port label is required"
            )
        raise RuntimeError("pin " + pin + " has no top-level GDS label")
    nets = []
    for label in labels:
        net = net_at(label["layer"], label["point"])
        if net is None:
            raise RuntimeError(
                "pin label "
                + pin
                + " is not attached to metal at "
                + str(label["point"])
            )
        nets.append(net)
    net_ids = {int(net.cluster_id) for net in nets}
    if len(net_ids) != 1:
        raise RuntimeError(
            "pin "
            + pin
            + " has disconnected same-name top-level GDS label components"
        )
    pin_nets[pin] = nets[0]

for index, pin in enumerate(__PINS__):
    for other in __PINS__[index + 1:]:
        if int(pin_nets[pin].cluster_id) == int(pin_nets[other].cluster_id):
            raise RuntimeError("GDS physical short between pins " + pin + " and " + other)


def net_region(net, layer_name):
    result = pya.Region()
    for source in metal_layers.get(layer_name, ()):
        result += extractor.shapes_of_net(net, source, True)
    result.merge()
    return result


def landing_at(polygons, point):
    landing = pya.Region()
    probe = pya.Point(point[0], point[1])
    for polygon in polygons:
        if polygon.inside(probe):
            landing.insert(polygon)
    landing.merge()
    return landing


pin_regions = {pin: {} for pin in __PINS__}
conductor_regions = {pin: {} for pin in __PINS__}
for pin, net in pin_nets.items():
    for layer_name in metal_specs:
        connected = net_region(net, layer_name)
        if not list(connected.each()):
            continue
        conductor_regions[pin][layer_name] = connected
    for label in top_labels[pin]:
        layer_name = label["layer"]
        connected = conductor_regions[pin].get(layer_name)
        if connected is None:
            raise RuntimeError(
                "pin label " + pin + " has no connected landing region on " + layer_name
            )
        landing = landing_at(metal_polygons[layer_name], label["point"])
        if not list(landing.each()):
            raise RuntimeError(
                "pin label " + pin + " is not inside its connected landing region"
            )
        pin_regions[pin][layer_name] = (
            pin_regions[pin].get(layer_name, pya.Region()) + landing
        ).merged()

all_pin_regions = {name: pya.Region() for name in metal_specs}
for pin in __PINS__:
    for layer_name, region in pin_regions[pin].items():
        all_pin_regions[layer_name] += region
for region in all_pin_regions.values():
    region.merge()


def rects(region, strict=False):
    result = []
    pieces = region.decompose_trapezoids_to_region()
    for item in pieces.each():
        polygon = item.polygon if hasattr(item, "polygon") else item
        if not polygon.is_box() and strict:
            raise RuntimeError("pin landing is not rectilinear and cannot be represented exactly in LEF")
        bounds = polygon.bbox()
        rect = (
            round((bounds.left - offset_x) * dbu, 3),
            round((bounds.bottom - offset_y) * dbu, 3),
            round((bounds.right - offset_x) * dbu, 3),
            round((bounds.top - offset_y) * dbu, 3),
        )
        if rect[0] < rect[2] and rect[1] < rect[3]:
            result.append(list(rect))
    return sorted(set(tuple(rect) for rect in result))


pin_rects = {}
label_result = {}
conductor_rects = {}
for pin in __PINS__:
    pin_rects[pin] = {
        layer_name: rects(region, strict=True)
        for layer_name, region in sorted(pin_regions[pin].items())
    }
    label_result[pin] = [
        {
            "layer": label["layer"],
            "point": [
                round(label["point"][0] * dbu, 3),
                round(label["point"][1] * dbu, 3),
            ],
        }
        for label in top_labels[pin]
    ]
    conductor_rects[pin] = {
        layer_name: rects(region)
        for layer_name, region in sorted(conductor_regions[pin].items())
    }

metal_result = {
    layer_name: rects(region)
    for layer_name, region in sorted(metal_regions.items())
}
obs_regions = {
    layer_name: region - all_pin_regions.get(layer_name, pya.Region())
    for layer_name, region in metal_regions.items()
}
obs_regions.update(via_regions)
obs_result = {
    layer_name: rects(region)
    for layer_name, region in sorted(obs_regions.items())
}

layer_result = {}
for name, (layer, purpose) in metal_specs.items():
    layer_result[name] = {
        "gds": layer,
        "purpose": purpose,
        "datatypes": sorted(metal_datatypes | {purpose}),
        "type": "routing",
    }
for name, (layer, purpose) in via_specs.items():
    layer_result[name] = {
        "gds": layer,
        "purpose": purpose,
        "datatypes": sorted(via_datatypes | {purpose}),
        "type": "cut",
    }

Path(__OUT__).write_text(json.dumps({
    "dbu": dbu,
    "cell": top.name,
    "offset": [round(offset_x * dbu, 3), round(offset_y * dbu, 3)],
    "width": round((box.right - box.left) * dbu, 3),
    "height": round((box.top - box.bottom) * dbu, 3),
    "layers": layer_result,
    "pins": pin_rects,
    "labels": label_result,
    "conductors": conductor_rects,
    "pin_net_ids": {pin: int(net.cluster_id) for pin, net in pin_nets.items()},
    "metal": metal_result,
    "obs": obs_result,
}), encoding="utf-8")
"""


_NORMALIZE_SCRIPT = r"""
import pya

layout = pya.Layout()
layout.read(__IN__)
source = layout.cell(__SOURCE_CELL__)
if source is None:
    raise RuntimeError("GDS cell was not found: " + __SOURCE_CELL__)
source_box = source.bbox()
if source_box.right <= source_box.left or source_box.top <= source_box.bottom:
    raise RuntimeError("GDS cell has empty physical bounds")

used_names = {cell.name for cell in layout.each_cell()}


def unique_name(base):
    name = base
    suffix = 1
    while name in used_names:
        name = base + "_" + str(suffix)
        suffix += 1
    used_names.add(name)
    return name


source.name = unique_name(__LOGICAL_CELL__ + "__gds_source")
existing = layout.cell(__LOGICAL_CELL__)
if existing is not None:
    existing.name = unique_name(__LOGICAL_CELL__ + "__gds_existing")
wrapper = layout.create_cell(__LOGICAL_CELL__)
wrapper.insert(pya.CellInstArray(
    source.cell_index(),
    pya.Trans(-source_box.left, -source_box.bottom),
))
layout.write(__OUT__)
"""


def extract_pin_conductors(gds, cell, pins, layers=None, vias=None):
    """Extract hierarchical, via-aware pin geometry from a GDS cell.

    ``layers`` may be a full physical-stack mapping or a map of conductor
    names to GDS layer/datatype pairs. ``vias`` overrides the cut-layer map.
    """
    pins = list(pins)
    technology = _technology(layers, vias)
    with tempfile.TemporaryDirectory() as directory:
        script = Path(directory) / "extract.py"
        output = Path(directory) / "geometry.json"
        script.write_text(
            _SCRIPT
            .replace("__CONFIG__", repr(json.dumps(technology)))
            .replace("__GDS__", repr(str(gds)))
            .replace("__CELL__", repr(str(cell)))
            .replace("__PINS__", repr(pins))
            .replace("__OUT__", repr(str(output))),
            encoding="utf-8",
        )
        result = subprocess.run(
            ["klayout", "-b", "-r", str(script)],
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode != 0 or not output.is_file():
            raise RuntimeError(
                result.stderr.strip()
                or result.stdout.strip()
                or "KLayout GDS connectivity extraction failed"
            )
        return json.loads(output.read_text(encoding="utf-8"))


def write_integration_gds(gds, source_cell, logical_cell, output):
    """Write a normalized wrapper whose top cell is the logical LEF master."""
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as directory:
        script = Path(directory) / "normalize.py"
        script.write_text(
            _NORMALIZE_SCRIPT
            .replace("__IN__", repr(str(gds)))
            .replace("__SOURCE_CELL__", repr(str(source_cell)))
            .replace("__LOGICAL_CELL__", repr(str(logical_cell)))
            .replace("__OUT__", repr(str(output))),
            encoding="utf-8",
        )
        result = subprocess.run(
            ["klayout", "-b", "-r", str(script)],
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode != 0 or not output.is_file():
            raise RuntimeError(
                result.stderr.strip()
                or result.stdout.strip()
                or "KLayout normalized GDS generation failed"
            )
    return output


def _technology(layers, vias):
    technology = physical_layers(DEFAULT_PROCESS)
    if layers is not None:
        if not hasattr(layers, "items"):
            raise TypeError("layers must be a mapping")
        if "metals" in layers:
            technology.update(layers)
            technology["metals"] = _layer_map(technology["metals"])
            technology["vias"] = _layer_map(technology.get("vias", {}))
            if "connections" not in layers:
                technology["connections"] = _connections(
                    technology["metals"], technology["vias"]
                )
        else:
            reserved = {
                "connections",
                "metal_datatypes",
                "label_datatypes",
                "via_datatypes",
            }
            technology["metals"] = _layer_map({
                name: value for name, value in layers.items() if name not in reserved
            })
            technology["connections"] = layers.get(
                "connections",
                _connections(technology["metals"], technology["vias"]),
            )
            for key in ("metal_datatypes", "label_datatypes", "via_datatypes"):
                if key in layers:
                    technology[key] = tuple(layers[key])
    if vias is not None:
        technology["vias"] = _layer_map(vias)
        if layers is not None and "connections" not in layers:
            technology["connections"] = _connections(
                technology["metals"], technology["vias"]
            )
    technology["metals"] = {
        name: list(_layer_spec(spec))
        for name, spec in technology["metals"].items()
    }
    technology["vias"] = {
        name: list(_layer_spec(spec))
        for name, spec in technology["vias"].items()
    }
    technology["connections"] = [list(connection) for connection in technology["connections"]]
    for key in ("metal_datatypes", "label_datatypes", "via_datatypes"):
        technology[key] = list(technology[key])
    return technology


def _layer_map(mapping):
    return {str(name): _layer_spec(value) for name, value in mapping.items()}


def _layer_spec(value):
    if isinstance(value, dict):
        return (
            int(value.get("gds", value.get("layer"))),
            int(value.get("datatype", 0)),
        )
    if isinstance(value, (list, tuple)):
        return int(value[0]), int(value[1]) if len(value) > 1 else 0
    return int(value), 0


def _connections(metals, vias):
    connections = []
    for number in range(1, 5):
        lower = f"Metal{number}"
        upper = f"Metal{number + 1}"
        via = f"Via{number}"
        if lower in metals and via in vias and upper in metals:
            connections.append((lower, via, upper))
    if "TopVia1" in vias and "TopMetal1" in metals:
        lower = "Metal5" if "Metal5" in metals else "Metal4"
        if lower in metals:
            connections.append((lower, "TopVia1", "TopMetal1"))
    if "TopVia2" in vias and "TopMetal1" in metals and "TopMetal2" in metals:
        connections.append(("TopMetal1", "TopVia2", "TopMetal2"))
    return tuple(connections)
