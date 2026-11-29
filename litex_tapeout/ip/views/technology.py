#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause


# GDS layer numbers/datatype 0 from the pinned IHP SG13 KLayout layer maps.
# Layer purpose 2 is also kept as a conductor purpose; 4 and 22 are LEF OBS
# and fill polygons, respectively. Text labels are read from purposes 2/25.
_METAL_MAPS = {
    "ihp-sg13cmos5l": {
        "Metal1": (8, 0),
        "Metal2": (10, 0),
        "Metal3": (30, 0),
        "Metal4": (50, 0),
        "TopMetal1": (126, 0),
    },
    "ihp-sg13g2": {
        "Metal1": (8, 0),
        "Metal2": (10, 0),
        "Metal3": (30, 0),
        "Metal4": (50, 0),
        "Metal5": (67, 0),
        "TopMetal1": (126, 0),
        "TopMetal2": (134, 0),
    },
}

_VIA_MAPS = {
    "ihp-sg13cmos5l": {
        "Via1": (19, 0),
        "Via2": (29, 0),
        "Via3": (49, 0),
        "TopVia1": (125, 0),
    },
    "ihp-sg13g2": {
        "Via1": (19, 0),
        "Via2": (29, 0),
        "Via3": (49, 0),
        "Via4": (66, 0),
        "TopVia1": (125, 0),
        "TopVia2": (133, 0),
    },
}

_CONNECTIONS = {
    "ihp-sg13cmos5l": (
        ("Metal1", "Via1", "Metal2"),
        ("Metal2", "Via2", "Metal3"),
        ("Metal3", "Via3", "Metal4"),
        ("Metal4", "TopVia1", "TopMetal1"),
    ),
    "ihp-sg13g2": (
        ("Metal1", "Via1", "Metal2"),
        ("Metal2", "Via2", "Metal3"),
        ("Metal3", "Via3", "Metal4"),
        ("Metal4", "Via4", "Metal5"),
        ("Metal5", "TopVia1", "TopMetal1"),
        ("TopMetal1", "TopVia2", "TopMetal2"),
    ),
}

_METAL_DATATYPES = (0, 2, 4, 22)
_LABEL_DATATYPES = (2, 25)
_VIA_DATATYPES = (0,)


def physical_layers(pdk):
    """Return the conductor/cut topology from the pinned IHP layer maps."""
    try:
        metals = _METAL_MAPS[pdk]
        vias = _VIA_MAPS[pdk]
        connections = _CONNECTIONS[pdk]
    except KeyError:
        known = ", ".join(sorted(_METAL_MAPS))
        raise ValueError(f"unknown IHP physical stack {pdk!r}; known stacks: {known}") from None
    return {
        "metals": dict(metals),
        "vias": dict(vias),
        "connections": tuple(connections),
        "metal_datatypes": _METAL_DATATYPES,
        "label_datatypes": _LABEL_DATATYPES,
        "via_datatypes": _VIA_DATATYPES,
    }
