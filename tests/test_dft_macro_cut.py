"""The macro cut list has to reach ``sdff_cut -macro``, not just the config.

``sdff_cut`` (difetto's Yosys plugin) has always understood ``-macro <instance>``
and ``-exclude_io <instance>/<port>``; the LibreLane wrapper simply never passed
the instance list on.  That gap is patched in ``deps/difetto``, so this file
holds the three things that can silently break the arrangement:

* the arguments our contract implies (``-macro <instance>`` per macro),
* the patched script actually assembling them, and
* the contract reporting the truth about the checkout it is paired with.
"""

import json
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from litex_tapeout.flow import dft

LIBRARY = "sg13cmos5l_stdcell"
CELLS = {
    "sg13cmos5l_dfrbp_1", "sg13cmos5l_sdfrbp_1",
    "sg13cmos5l_dfrbpq_1", "sg13cmos5l_sdfrbpq_1",
}

from test_dft_contract import BANDGAP, SRAM  # noqa: E402  (shared fixtures)


def contract(**kwargs):
    return dft.dft_contract([SRAM, BANDGAP], CELLS, LIBRARY,
                            reset_pins=["sys_rst"], clock_pins=["sys_clk"], **kwargs)


# -- what the contract implies -------------------------------------------------

def test_cut_list_becomes_one_macro_argument_per_instance():
    arguments = dft.macro_cut_arguments(contract(macro_cut_supported=True))
    assert arguments == ["-macro", "u_sram", "-macro", "u_bandgap"]


def test_a_cut_entry_without_an_instance_is_refused():
    broken = contract(macro_cut_supported=True)
    broken.macro_cut_list = [{"test_pins": ["TEST_EN"]}]
    with pytest.raises(dft.DftError, match="without an instance name"):
        dft.macro_cut_arguments(broken)


def test_bare_instance_names_are_accepted_too():
    """The script reads ``entry["instance"]``; a plain string must not vanish."""

    flat = contract(macro_cut_supported=True)
    flat.macro_cut_list = ["u_sram", "u_ram"]
    assert dft.macro_cut_arguments(flat) == ["-macro", "u_sram", "-macro", "u_ram"]


# -- the pinned plugin --------------------------------------------------------

def test_the_patched_plugin_passes_the_cut_list_on():
    supported = dft.cut_script_supports_macro()
    if supported is None:
        pytest.skip("deps/difetto is not checked out")
    assert supported is True, (
        "deps/difetto/librelane_plugin_difetto/scripts/pyosys/cut.py no longer "
        "passes DFT_MACRO_CUT_LIST to sdff_cut -macro")
    source = (dft.DIFETTO_ROOT / dft.CUT_SCRIPT).read_text(encoding="utf-8")
    # the flag has to be built from the config, right where sdff_cut is called
    assert '"-macro"' in source
    assert "DFT_MACRO_CUT_LIST" in source
    assert source.index("DFT_MACRO_CUT_LIST") < source.index('"-macro"')


def test_cut_loads_macro_definitions_before_cutting(tmp_path, monkeypatch):
    calls = []

    class Design:
        def run_pass(self, *args):
            calls.append(args)

        def add_blackbox_models(self, models, **kwargs):
            calls.append(("blackboxes", models, kwargs))

    monkeypatch.setitem(sys.modules, "ys_common",
                        SimpleNamespace(ys=SimpleNamespace(Design=Design)))
    monkeypatch.setenv("DIFETTO_PLUGIN", "/tools/difetto.so")
    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "DESIGN_NAME": "top", "DFT_TOP_MODULE": None,
        "DFT_BSCAN_EXCLUDE_IO": [], "DFT_MACRO_CUT_LIST": ["u_sram"],
        "DFT_JSON_MAPPING": "mapping.json", "DFT_TEST_MODE_WIRE": "test_mode",
        "DFT_TEST_CLOCK_WIRE": "scan_clk",
        "MACROS": {"sram": {"vh": ["sram_bb.v"]}},
    }))
    script = runpy.run_path(str(dft.DIFETTO_ROOT / dft.CUT_SCRIPT))
    script["cut"].callback("cut.v", str(config), "input.v")
    assert calls[0] == ("plugin", "-i", "/tools/difetto.so")
    models = calls.index(("blackboxes", ["sram_bb.v"],
                          {"includes": [], "defines": []}))
    cut = next(i for i, call in enumerate(calls) if call[0] == "sdff_cut")
    assert models < calls.index(("read_verilog", "input.v")) < cut
    assert calls[cut][-2:] == ("-macro", "u_sram")


def test_the_contract_reports_the_checkout_it_is_paired_with():
    supported = dft.cut_script_supports_macro()
    if supported is None:
        pytest.skip("deps/difetto is not checked out")
    assert contract().macro_cut_supported is True
    assert contract().blockers == []
    assert contract().report()["macro_cut_supported"] is True


# -- the two failure modes the contract must state -----------------------------

def test_an_unpatched_checkout_is_reported_as_a_blocker(tmp_path):
    script = tmp_path / dft.CUT_SCRIPT
    script.parent.mkdir(parents=True)
    script.write_text(
        "d.run_pass('sdff_cut', '-json_mapping', mapping)\n", encoding="utf-8")
    assert dft.cut_script_supports_macro(tmp_path) is False
    unpatched = contract(macro_cut_supported=dft.cut_script_supports_macro(tmp_path))
    assert unpatched.blockers and "sdff_cut -macro" in unpatched.blockers[0]
    assert unpatched.report()["macro_cut_supported"] is False


def test_a_missing_checkout_is_unverified_not_supported(tmp_path):
    assert dft.cut_script_supports_macro(tmp_path) is None
    unknown = contract(macro_cut_supported=dft.cut_script_supports_macro(tmp_path))
    assert unknown.blockers and "unverified" in unknown.blockers[0]
    assert unknown.report()["macro_cut_supported"] is None


# -- the key has to be declared, or LibreLane rejects the config --------------

def test_every_dft_key_we_emit_is_declared_by_the_plugin():
    """LibreLane refuses unknown configuration keys, so the patch is not done
    until the plugin declares the variables our contract emits."""

    if dft.cut_script_supports_macro() is None:
        pytest.skip("deps/difetto is not checked out")
    steps = dft.DIFETTO_ROOT / "librelane_plugin_difetto" / "steps.py"
    assert steps.is_file(), f"{steps} is missing"
    source = steps.read_text(encoding="utf-8")
    emitted = set(dft.difetto_config(contract(macro_cut_supported=True)))
    undeclared = sorted(
        key for key in emitted
        if f'"{key}"' not in source)
    assert undeclared == [], f"plugin does not declare {undeclared}"
    for key in ("DFT_MACRO_CUT_LIST", "DFT_MACRO_TEST_PORTS"):
        assert f'"{key}"' in source
