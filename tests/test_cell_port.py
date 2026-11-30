"""Can ``dfbbp_1`` be carried from SG13G2 to SG13CMOS5L?  Evidence, not folklore.

The claim under test is the one that decides the DFT mapping table: the donor
does not have the cell either, so there is nothing to port.  These tests read
the installed PDKs, so if either library gains ``dfbbp_1`` the suite says so
instead of the documentation silently going stale.
"""

from pathlib import Path

import pytest

from litex_tapeout.flow import cell_port as cp

DONOR = "ihp-sg13g2"
TARGET = "ihp-sg13cmos5l"


def _installed(process):
    try:
        cp.library_dir(process)
    except cp.CellPortError:
        return False
    return True


needs_pdk = pytest.mark.skipif(
    not (_installed(DONOR) and _installed(TARGET)),
    reason="both IHP standard-cell libraries must be installed under ~/.ciel")


@pytest.fixture(scope="module")
def inventories():
    return cp.inventory(DONOR), cp.inventory(TARGET)


# -- the libraries themselves -------------------------------------------------

@needs_pdk
def test_each_library_is_view_complete(inventories):
    for lib in inventories:
        assert lib.cells, f"{lib.process}: no LEF cells parsed"
        # a cell present in one view and missing from another is a broken
        # library, and would make the comparison below meaningless
        assert lib.view_gaps() == {}, f"{lib.process}: {lib.view_gaps()}"
        # the only non-cell MACRO record in the IHP decks is the LEF extension
        assert lib.skipped == ("CatenaDesignType",)


@needs_pdk
def test_the_two_libraries_ship_the_same_cell_set(inventories):
    donor, target = inventories
    report = cp.compare(donor, target)
    assert report.donor_only == ()
    assert report.target_only == ()
    assert len(report.common) == len(donor.cells) == len(target.cells)


@needs_pdk
def test_sequential_inventory_matches_and_the_scan_cell_is_there(inventories):
    donor, target = inventories
    seq = cp.sequential_inventory(donor)
    assert seq == cp.sequential_inventory(target)
    assert "sdfbbp_1" in seq
    assert "dfbbp_1" not in seq
    # what synthesis actually emits for a flop with async reset and set
    assert {"dfrbp_1", "sdfrbp_1", "sdfbbp_1"} <= seq


# -- the dfbbp_1 question -----------------------------------------------------

@needs_pdk
def test_dfbbp_1_exists_in_neither_library(inventories):
    donor, target = inventories
    for lib in (donor, target):
        assert [cell for cell in lib.cells if cell.endswith("_dfbbp_1")] == []
        assert [cell for cell in lib.cells if cell.endswith("_sdfbbp_1")]


@needs_pdk
def test_there_is_nothing_to_port_for_dfbbp_1():
    verdict = cp.dfbbp_1_verdict()
    assert verdict["portable"] is False
    assert verdict["dfbbp_1"] == {"donor": [], "target": []}
    assert verdict["donor_only_sequential"] == []
    assert verdict["target_only_sequential"] == []
    assert len(verdict["routes"]) == 3


@needs_pdk
def test_the_scan_cell_has_the_same_interface_in_both_libraries(inventories):
    """Equal pins make a transplant *look* easy; the BEOL still differs."""

    donor, target = inventories
    donor_pins = donor.pins("sg13g2_sdfbbp_1")
    target_pins = target.pins("sg13cmos5l_sdfbbp_1")
    assert donor_pins["lef"] == target_pins["lef"]
    assert {"RESET_B", "SET_B", "SCD", "SCE", "CLK", "D", "Q", "Q_N"} <= set(
        donor_pins["lef"])
    # the scan mux is what a plain dfbbp_1 would drop; the tie-off route relies
    # on exactly these two pins being present
    assert {"SCD", "SCE"} <= set(target_pins["cdl"])


# -- the machinery ------------------------------------------------------------

def test_unknown_process_is_refused():
    with pytest.raises(cp.CellPortError, match="unknown process"):
        cp.library_dir("ihp-sg13xx")


def test_missing_library_is_refused(tmp_path):
    with pytest.raises(cp.CellPortError, match="not installed"):
        cp.library_dir(TARGET, root=tmp_path)


def test_bare_names_let_two_prefixes_be_compared():
    donor = cp.LibraryInventory(DONOR, "sg13g2_stdcell", Path("/x"),
                               lef_pins={"sg13g2_inv_1": ("A", "Y")},
                               prefix="sg13g2_")
    target = cp.LibraryInventory(TARGET, "sg13cmos5l_stdcell", Path("/y"),
                                lef_pins={"sg13cmos5l_inv_1": ("A", "Y")},
                                prefix="sg13cmos5l_")
    report = cp.compare(donor, target)
    assert report.common == ("inv_1",)
    assert report.donor_only == () and report.target_only == ()
    assert donor.cells == {"sg13g2_inv_1"}


def test_portable_cells_are_reported_per_name(tmp_path):
    donor = cp.LibraryInventory(DONOR, "sg13g2_stdcell", Path("/x"),
                               lef_pins={"sg13g2_inv_1": (), "sg13g2_dbb_9": ()},
                               prefix="sg13g2_")
    target = cp.LibraryInventory(TARGET, "sg13cmos5l_stdcell", Path("/y"),
                                lef_pins={"sg13cmos5l_inv_1": ()},
                                prefix="sg13cmos5l_")
    assert cp.compare(donor, target).portable() == ("dbb_9",)
