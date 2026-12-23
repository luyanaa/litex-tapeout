from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from litex_tapeout.flow import harden


ROOT = Path(__file__).resolve().parents[1]


def test_sky130_core_plan_and_command_use_sky130_paths(monkeypatch):
    monkeypatch.delenv("LITEX_TAPEOUT_IHP_DIR", raising=False)
    chosen = SimpleNamespace(
        process="sky130A", scl="sky130_fd_sc_hd", root=Path("/pdk-root"),
        hbt=False, label="SkyWater SKY130A",
    )
    monkeypatch.setattr(harden, "resolve", lambda *args, **kwargs: chosen)

    command = harden._core_librelane_command(chosen, "tag", False)
    assert command == (
        "librelane flow/sky130/config.yaml "
        "--design-dir flow/sky130 "
        "--manual-pdk --pdk-root /pdk-root "
        "--pdk sky130A --scl sky130_fd_sc_hd "
        "--run-tag tag --save-views-to results/sky130/core/tag"
    )
    assert "ihp130" not in command
    assert "analog-config.json" not in command

    plan = harden.plan_for("core", process="sky130A", run_tag="tag")
    assert "pdk: sky130A" in plan
    assert "scl: sky130_fd_sc_hd" in plan
    assert "flow: Classic" in plan
    assert "config: flow/sky130/config.yaml" in plan
    assert "target: standard-cell CSR peripheral" in plan
    assert "status: implemented" in plan
    assert "--design-dir flow/sky130" in plan
    assert "--save-views-to results/sky130/core/tag" in plan
    assert "flow/ihp130" not in plan
    assert "results/ihp130" not in plan
    assert "LitexAnalog" not in plan
    assert "bandgap" not in plan
    assert "analog-config.json" not in plan


def test_ihp_command_paths_and_defaults_are_unchanged(monkeypatch):
    monkeypatch.delenv("LITEX_TAPEOUT_IHP_DIR", raising=False)
    analog = SimpleNamespace(
        process="ihp-sg13cmos5l", scl="sg13cmos5l_stdcell", root=Path("/pdk"),
    )
    assert harden._core_librelane_command(analog, "t", True) == (
        "librelane flow/ihp130/config.yaml "
        "build/ihp130/core_analog/analog-config.json "
        "--design-dir flow/ihp130 "
        "--manual-pdk --pdk-root /pdk "
        "--pdk ihp-sg13cmos5l --scl sg13cmos5l_stdcell "
        "--run-tag t --save-views-to results/ihp130/core/t"
    )
    digital = SimpleNamespace(
        process="ihp-sg13g2", scl="ez130_8t_v1p1", root=Path("/pdk"),
    )
    assert harden._core_librelane_command(digital, "t", False) == (
        "librelane flow/ihp130/config.yaml "
        "--design-dir flow/ihp130 "
        "--manual-pdk --pdk-root /pdk "
        "--pdk ihp-sg13g2 --scl ez130_8t_v1p1 "
        "--run-tag t --save-views-to results/ihp130/core/t"
    )
    assert harden._core_output_dir() == Path("build/ihp130/core_analog")
    assert harden._core_output_dir("ihp-sg13cmos5l") == Path("build/ihp130/core_analog")
    assert harden._core_output_dir("ihp-sg13g2") == Path("build/ihp130/min_soc")
    assert harden._new_core_run_tag("ihp-sg13cmos5l").startswith("core-analog-")
    assert harden._new_core_run_tag("ihp-sg13g2").startswith("core-digital-")


def test_sky130_output_dir_run_tag_and_env_override(monkeypatch):
    monkeypatch.delenv("LITEX_TAPEOUT_IHP_DIR", raising=False)
    assert harden._core_output_dir("sky130A") == Path("build/sky130/min_soc")
    assert harden._new_core_run_tag("sky130A").startswith("core-digital-")
    monkeypatch.setenv("LITEX_TAPEOUT_IHP_DIR", "build/explicit")
    assert harden._core_output_dir("sky130A") == Path("build/explicit")
    assert harden._core_output_dir() == Path("build/explicit")


def test_sky130_runner_passes_sky130_output_dir_to_generator(tmp_path, monkeypatch):
    monkeypatch.delenv("LITEX_TAPEOUT_IHP_DIR", raising=False)
    chosen = SimpleNamespace(
        process="sky130A", scl="sky130_fd_sc_hd", root=tmp_path,
    )
    monkeypatch.setattr(harden, "resolve", lambda *args, **kwargs: chosen)
    calls = []
    monkeypatch.setattr(harden.subprocess, "check_call",
                        lambda argv, **kwargs: calls.append((argv, kwargs)))
    harden._run_core(process="sky130A", run_tag="sky130-tag")
    assert calls[0][0] == [harden.sys.executable, "examples/gen_ihp_csr.py"]
    env = calls[0][1]["env"]
    assert env["LITEX_TAPEOUT_IHP_DIR"] == "build/sky130/min_soc"
    assert env["LITEX_TAPEOUT_PDK"] == "sky130A"
    assert env["PDK_ROOT"] == str(tmp_path)
    command = calls[1][0][-1]
    assert "flow/sky130/config.yaml" in command
    assert "--design-dir flow/sky130" in command
    assert "--run-tag sky130-tag" in command
    assert "results/sky130/core/sky130-tag" in command
    assert "analog-config.json" not in command


def test_process_without_flow_config_is_refused(monkeypatch):
    # Every real process now carries a core flow config, so the refusal is
    # exercised with a name no provider or slug table knows.
    with pytest.raises(ValueError, match="no core flow config for bogus130X"):
        harden._flow_slug("core", "bogus130X")
    chosen = SimpleNamespace(
        process="bogus130X", scl="bogus_stdcell", root=Path("/pdk"),
    )
    with pytest.raises(ValueError, match="no core flow config for bogus130X"):
        harden._core_librelane_command(chosen, "t", False)
    monkeypatch.setattr(harden, "resolve", lambda *args, **kwargs: chosen)
    with pytest.raises(ValueError, match="no core flow config for bogus130X"):
        harden.plan_for("core", process="bogus130X")
    with pytest.raises(ValueError, match="no core flow config for bogus130X"):
        harden._run_core(process="bogus130X")


def test_sky130_config_parses_and_matches_generator_layout(monkeypatch):
    monkeypatch.delenv("LITEX_TAPEOUT_IHP_DIR", raising=False)
    path = ROOT / "flow/sky130/config.yaml"
    text = path.read_text(encoding="utf-8")
    config = yaml.safe_load(text)
    assert config["DESIGN_NAME"] == "min_soc"
    assert config["CLOCK_PORT"] == "sys_clk"
    assert config["DIE_AREA"] == [0, 0, 300, 300]
    assert config["VDD_NETS"] == ["VDD"]
    assert config["GND_NETS"] == ["VSS"]
    assert config["MAX_TRANSITION_CONSTRAINT"] == 0.75
    assert not [key for key in config if str(key).upper().startswith("DFT")]
    assert "meta" not in config
    assert "PDK" not in config
    assert "STD_CELL_LIBRARY" not in config
    assert "ihp130" not in text

    build = (ROOT / "build/sky130/min_soc").resolve()
    assert (ROOT / harden._core_output_dir("sky130A")).resolve() == build

    def resolve_dir(value):
        assert value.startswith("dir::"), value
        return (path.parent / value[5:]).resolve()

    assert [resolve_dir(value) for value in config["VERILOG_FILES"]] == [
        build / "min_soc.v",
    ]
    assert [resolve_dir(config[key]) for key in ("PNR_SDC_FILE", "SIGNOFF_SDC_FILE")] == [
        build / "min_soc.sdc",
        build / "min_soc.sdc",
    ]


def test_sky130_vexriscv_plan_discloses_no_dft_and_single_corner(monkeypatch):
    chosen = SimpleNamespace(
        process="sky130A", scl="sky130_fd_sc_hd", root=Path("/pdk-root"),
        hbt=False, label="SkyWater SKY130A",
    )
    monkeypatch.setattr(harden, "resolve", lambda *args, **kwargs: chosen)
    plan = harden.plan_for("vexriscv", process="sky130A")
    assert "pdk: sky130A" in plan
    assert "dft: NONE" in plan
    assert "single TT liberty" in plan
    assert "config: flow/sky130/vexriscv/config.yaml" in plan
    assert "Difetto" not in plan
    assert "build/ihp130" not in plan


def test_ihp_vexriscv_plan_still_means_the_dft_pipeline(monkeypatch):
    chosen = SimpleNamespace(
        process="ihp-sg13cmos5l", scl="sg13cmos5l_stdcell", root=Path("/pdk"),
        hbt=False, label="IHP SG13CMOS5L",
    )
    monkeypatch.setattr(harden, "_resolve_vexriscv", lambda *args, **kwargs: chosen)
    plan = harden.plan_for("vexriscv")
    assert "dft_pnr_<id>" in plan
    assert "Difetto" in plan
    assert "dft: NONE" not in plan


def test_plain_vexriscv_command_targets_sky130_flow_config(monkeypatch):
    chosen = SimpleNamespace(
        process="sky130A", scl="sky130_fd_sc_hd", root=Path("/pdk-root"),
        hbt=False, label="SkyWater SKY130A",
    )
    monkeypatch.setattr(harden, "resolve", lambda *args, **kwargs: chosen)
    calls = []

    def fake_call(argv, cwd=None, env=None):
        calls.append((argv, env))

    monkeypatch.setattr(harden.subprocess, "check_call", fake_call)
    out = harden._run_vexriscv_plain("sky130A", None, to="OpenROAD.Floorplan")
    assert out == (ROOT / "build/sky130/vexriscv").resolve()
    # First subprocess: the generator, with the sky130 environment contract.
    generator_argv, generator_env = calls[0]
    assert generator_argv[-1].endswith("examples/gen_vexriscv_soc.py")
    assert generator_env["LITEX_TAPEOUT_PDK"] == "sky130A"
    assert generator_env["LITEX_TAPEOUT_VEXRISCV_DIR"] == str(out)
    assert "LITEX_TAPEOUT_WITH_DFT" not in generator_env
    # Second subprocess: librelane inside the deps/librelane nix shell.
    flow_argv, _ = calls[1]
    assert flow_argv[:3] == ["nix-shell", "deps/librelane", "--run"]
    inner = flow_argv[3]
    assert "flow/sky130/vexriscv/config.yaml" in inner
    assert "--design-dir" in inner and "flow/sky130/vexriscv" in inner
    assert "--manual-pdk" in inner
    assert "--pdk sky130A" in inner
    assert "--scl sky130_fd_sc_hd" in inner
    assert "--to OpenROAD.Floorplan" in inner
    assert "results/sky130/vexriscv" in inner
    assert "Difetto" not in inner


def test_plain_vexriscv_refuses_process_without_flow_config(monkeypatch):
    # ics55 is deliberately smoke-only this milestone (no SRAM physical
    # views), so it is the real process without a vexriscv flow config.
    chosen = SimpleNamespace(
        process="ics55", scl="ics55_LLSC_H7CR", root=Path("/pdk"),
        hbt=False, label="ICsprout55",
    )
    monkeypatch.setattr(harden, "resolve", lambda *args, **kwargs: chosen)
    monkeypatch.setattr(harden.subprocess, "check_call",
                        lambda *args, **kwargs: pytest.fail("no subprocess may run"))
    with pytest.raises(SystemExit, match="no vexriscv flow config for ics55"):
        harden._run_vexriscv_plain("ics55", None)


def test_sky130_vexriscv_config_yaml_shape():
    config = yaml.safe_load((ROOT / "flow/sky130/vexriscv/config.yaml").read_text())
    assert config["DESIGN_NAME"] == "vexriscv"
    assert "PDK" not in config and "STD_CELL_LIBRARY" not in config
    assert not any("dft" in str(key).lower() for key in config)
    macros = config["MACROS"]["sky130_sram_2kbyte_1rw1r_32x512_8"]
    assert sorted(macros["instances"]) == [
        "u_ram_bank0", "u_ram_bank1", "u_rom_bank0", "u_rom_bank1"]
    libs = macros["lib"]
    # The verified mechanism is one fnmatch wildcard key pointing at the
    # single TT liberty the OpenRAM macros ship; it is loaded into every
    # corner, which the comment in the config must disclose.
    assert set(libs) == {"*"}
    paths = {path for entries in libs.values() for path in entries}
    assert len(paths) == 1
    assert "TT_1p8V_25C" in next(iter(paths))
    connections = config["PDN_MACRO_CONNECTIONS"]
    assert len(connections) == 4
    for line in connections:
        instance = line.split()[0]
        assert instance in macros["instances"]
        assert line.endswith("vccd1 vssd1")
    # dir:: paths resolve relative to the design directory two levels deep.
    design_dir = ROOT / "flow/sky130/vexriscv"
    for entry in config["VERILOG_FILES"]:
        assert entry.startswith("dir::../../../build/sky130/vexriscv/")
    assert config["MAX_FANOUT_CONSTRAINT"] == 10
    assert config["MAX_TRANSITION_CONSTRAINT"] == 0.75
    # Signoff tail contract: Magic misreads the OpenRAM macro GDS internals
    # (13 orphan top cells), so KLayout is the only GDS source.  The
    # PRIMARY_GDSII_STREAMOUT_TOOL pin is load-bearing — without it the PDK
    # compat layer defaults to "magic" and Magic DRC dies with
    # "missing required input 'gds'" (round-4 failure).
    assert config["RUN_MAGIC_STREAMOUT"] is False
    assert config["RUN_MAGIC_WRITE_LEF"] is False
    assert config["RUN_KLAYOUT_XOR"] is False
    assert config["PRIMARY_GDSII_STREAMOUT_TOOL"] == "klayout"


def test_min_soc_smoke_config_matches_the_pdk_rules():
    config = yaml.safe_load((ROOT / "flow/sky130/config.yaml").read_text())
    assert config["DESIGN_NAME"] == "min_soc"
    # sky130_fd_sc_hd's own LibreLane config caps fanout at 10 and transition
    # at 0.75 ns; the smoke config must not drift to IHP numbers.
    assert config["MAX_FANOUT_CONSTRAINT"] == 10
    assert config["MAX_TRANSITION_CONSTRAINT"] == 0.75
    assert "PDK" not in config and "STD_CELL_LIBRARY" not in config
    assert not any("dft" in str(key).lower() for key in config)

def test_gf180_vexriscv_config_yaml_shape():
    config = yaml.safe_load((ROOT / "flow/gf180/vexriscv/config.yaml").read_text())
    assert config["DESIGN_NAME"] == "vexriscv"
    assert "PDK" not in config and "STD_CELL_LIBRARY" not in config
    assert not any("dft" in str(key).lower() for key in config)
    macros = config["MACROS"]["gf180mcu_fd_ip_sram__sram256x8m8wm1"]
    instances = sorted(macros["instances"])
    assert len(instances) == 16
    for window in ("rom", "ram"):
        for bank in range(2):
            for lane in range(4):
                assert f"u_{window}_bank{bank}_lane{lane}" in instances
    # Unlike sky130's single TT liberty, gf180 ships per-corner macro libs
    # keyed by the STA corner process corner in the filename.
    libs = macros["lib"]
    assert set(libs) == {"*tt*", "*ss*", "*ff*"}
    for key, corner in (("*tt*", "tt_025C_5v00"), ("*ss*", "ss_125C_4v50"),
                        ("*ff*", "ff_n40C_5v50")):
        paths = libs[key]
        assert len(paths) == 1
        assert corner in paths[0]
    connections = config["PDN_MACRO_CONNECTIONS"]
    assert len(connections) == 16
    for line in connections:
        instance = line.split()[0]
        assert instance in macros["instances"]
        # gf180 macro power pins are plain VDD/VSS, no array supplies.
        assert line.endswith("VDD VSS")
    # The floorplan grid is load-bearing: lane pitch x = 431.86 + 100 channel,
    # y = 340.88 + 50 gap, and the die must enclose the grid with the margins
    # the comment in the config documents.
    xs, ys = set(), set()
    for spec in macros["instances"].values():
        xs.add(spec["location"][0])
        ys.add(spec["location"][1])
        assert spec["orientation"] == "N"
    assert xs == {150, 681.86, 1213.72, 1745.58}
    assert ys == {150, 540.88, 931.76, 1322.64}
    assert config["DIE_AREA"] == [0, 0, 2330, 1815]
    assert config["MAX_FANOUT_CONSTRAINT"] == 10
    assert config["MAX_TRANSITION_CONSTRAINT"] == 3
    assert config["RUN_MAGIC_STREAMOUT"] is False
    assert config["RUN_MAGIC_WRITE_LEF"] is False
    assert config["RUN_KLAYOUT_XOR"] is False
    assert config["PRIMARY_GDSII_STREAMOUT_TOOL"] == "klayout"
    for entry in config["VERILOG_FILES"]:
        assert entry.startswith("dir::../../../build/gf180/vexriscv/")


def test_gf180_min_soc_config_shape():
    config = yaml.safe_load((ROOT / "flow/gf180/config.yaml").read_text())
    assert config["DESIGN_NAME"] == "min_soc"
    assert "PDK" not in config and "STD_CELL_LIBRARY" not in config
    # gf180mcu mcu7's own LibreLane config carries fanout/transition caps, so
    # the smoke config must not override them with sky130/IHP numbers.
    assert "MAX_TRANSITION_CONSTRAINT" not in config
    assert "MAX_FANOUT_CONSTRAINT" not in config


def test_ics55_min_soc_config_shape():
    config = yaml.safe_load((ROOT / "flow/ics55/config.yaml").read_text())
    assert config["DESIGN_NAME"] == "min_soc"
    assert "PDK" not in config and "STD_CELL_LIBRARY" not in config
    # Magic is extraction-only in this PDK: every Magic step, both checkers,
    # the XOR pair and the overlap check must be nulled, and LVS must be
    # routed through the ICS55 KLayout plugin exactly as the PDK's own
    # validated counter example does.
    steps = config["meta"]["substituting_steps"]
    for null_step in ("Magic.DRC", "Checker.MagicDRC", "Magic.SpiceExtraction",
                      "Magic.StreamOut", "Magic.WriteLEF",
                      "Odb.CheckDesignAntennaProperties",
                      "Checker.IllegalOverlap", "KLayout.XOR", "Checker.XOR"):
        assert null_step in steps, null_step
        assert steps[null_step] is None
    assert steps["-Netgen.LVS"] == "OpenROAD.WriteCDL"
    assert steps["Netgen.LVS"] == "ICS55.KLayoutLVS"
    assert config["KLAYOUT_DRC_OPTIONS"]["densityRules"] == 0
    assert config["KLAYOUT_LVS_OPTIONS"]["run_mode"] == "deep"
    assert config["RUN_HEURISTIC_DIODE_INSERTION"] is False
    # RC numbers are the signoff substrate for STA in this PDK; they must be
    # the values copied from the PDK's own counter example.
    assert "MET5" in config["LAYERS_RC"]["nom_*"]
    assert "T4M2" in config["LAYERS_RC"]["nom_*"]

