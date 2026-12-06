import json
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from litex_tapeout.flow import harden


ROOT = Path(__file__).resolve().parents[1]


class HardenFlowTest(unittest.TestCase):
    def test_ip_kinds_are_not_integration_targets(self):
        for profile in ("macro", "analog"):
            with self.subTest(profile=profile):
                result = subprocess.run(
                    [sys.executable, "-m", "litex_tapeout.flow.harden", profile],
                    cwd=ROOT, text=True, capture_output=True, check=False,
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn("IP kind", result.stdout)

    def test_chip_composes_macros_and_stays_blocked(self):
        result = subprocess.run(
            [sys.executable, "-m", "litex_tapeout.flow.harden", "chip"],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("digital macro", result.stdout)
        self.assertIn("analog macro", result.stdout)
        self.assertIn("blocked", result.stdout)

    def test_default_core_plan_reports_mixed_flow_without_running_tools(self):
        result = subprocess.run(
            [sys.executable, "-m", "litex_tapeout.flow.harden", "core"],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pdk: ihp-sg13cmos5l", result.stdout)
        self.assertIn("flow: LitexAnalog", result.stdout)
        self.assertIn("bandgap_top u_bandgap fixed at (50, 60) R0", result.stdout)
        self.assertIn("config: flow/ihp130/config.yaml + build/ihp130/core_analog/analog-config.json", result.stdout)
        self.assertIn("device PEX: FAILED", result.stdout)
        self.assertIn("pnpMPA omission", result.stdout)
        self.assertIn("status: integration experiment; device PEX signoff failed", result.stdout)
        self.assertNotIn("--overwrite", result.stdout)

    def test_sg13g2_remains_a_digital_core(self):
        result = subprocess.run(
            [sys.executable, "-m", "litex_tapeout.flow.harden", "core", "--pdk", "ihp-sg13g2", "--scl", "ez130_8t_v1p1"],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pdk: ihp-sg13g2", result.stdout)
        self.assertIn("scl: ez130_8t_v1p1", result.stdout)
        self.assertIn("SiGe HBT enabled", result.stdout)
        self.assertIn("flow: Classic", result.stdout)
        self.assertIn("target: standard-cell CSR peripheral", result.stdout)
        self.assertNotIn("LitexAnalog", result.stdout)
        self.assertNotIn("analog-config.json", result.stdout)


    def test_the_chip_config_does_not_name_the_core_netlist(self):
        """The chip must not be able to place and route the RTL core by
        accident: the core comes from the scan-inserted DFT run, supplied as a
        separate configuration fragment."""

        import yaml

        config = yaml.safe_load(
            (ROOT / "flow/ihp130/vexriscv_chip/config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(config["VERILOG_FILES"], ["dir::chip_top.v"])
        self.assertNotIn("vexriscv.v", " ".join(config["VERILOG_FILES"]))

    def test_the_chip_run_refuses_without_a_scan_inserted_core(self):
        from litex_tapeout.flow import harden

        with tempfile.TemporaryDirectory() as tmp, patch.object(harden, "ROOT", Path(tmp)):
            self.assertIsNone(harden._dft_core_netlist())

    def test_the_chip_fragments_override_the_core_netlist(self):
        from litex_tapeout.flow import harden

        with tempfile.TemporaryDirectory() as tmp:
            core = Path(tmp) / "vexriscv.nl.v"
            core.write_text("module vexriscv(); endmodule\n", encoding="utf-8")
            fragments = harden._write_chip_fragments(core, out=Path(tmp))
            self.assertEqual(len(fragments), 2)
            self.assertEqual(fragments[1].name, "pad_ring.yaml")
            import yaml

            written = yaml.safe_load(fragments[0].read_text(encoding="utf-8"))
            self.assertIn(str(core), written["VERILOG_FILES"])
            self.assertTrue(any(path.endswith("chip_top.v")
                                for path in written["VERILOG_FILES"]))


CORE_NL = "module vexriscv(input scan_in, output scan_out); endmodule\n"


def _put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    """Real config/contract generation, fake external tools, no PDK or PnR."""
    from litex_tapeout.flow import dft_run

    root = tmp_path / "project 'quoted; $path"
    for profile in ("vexriscv", "vexriscv_chip"):
        relative = Path("flow/ihp130") / profile / "config.yaml"
        _put(root / relative, (ROOT / relative).read_text())
    _put(root / "examples/gen_vexriscv_soc.py", "# generator input\n")
    _put(root / "sim/sram/march.py", "# March input\n")
    _put(root / "litex_tapeout/ip/asic_dft.py", "# RTL source\n")
    base = root / "flow/ihp130/vexriscv/config.yaml"
    base.write_text(base.read_text() + "EXTRA_LEFS: [dir::reference.lef]\n")
    _put(base.parent / "reference.lef", "# static view\n")
    pdk = root / "pdk"
    for line in base.read_text().splitlines():
        if "pdk_dir::" in line:
            _put(pdk / harden.DEFAULT_PROCESS / line.split("pdk_dir::")[1], "macro view\n")
    chosen = SimpleNamespace(root=pdk, process=harden.DEFAULT_PROCESS,
                             scl="sg13cmos5l_stdcell", hbt=False, label="test PDK")
    plugin = _put(root / "tools/difetto 'test.so", "plugin\n")
    shell = root / "librelane shell"
    shell.mkdir()
    assert harden.LIBRELANE_SHELL == Path("/opt/librelane")
    monkeypatch.setattr(harden, "ROOT", root)
    monkeypatch.setattr(harden, "LIBRELANE_SHELL", shell)
    monkeypatch.setattr(harden, "_resolve_vexriscv", lambda *args: chosen)
    monkeypatch.setattr(harden.shutil, "which", lambda tool: "/bin/" + tool)
    monkeypatch.setenv("DIFETTO_PLUGIN", str(plugin))
    monkeypatch.setenv("PYTHONPATH", str(root / "plugin modules"))
    monkeypatch.setattr(dft_run, "library_cells", lambda *args: {
        "sg13cmos5l_dfrbp_1", "sg13cmos5l_sdfrbp_1",
        "sg13cmos5l_dfrbp_2", "sg13cmos5l_sdfrbp_2", "sg13cmos5l_inv_1"})
    calls = []

    def execute(argv, *, cwd, env):
        calls.append((argv, cwd, dict(env)))
        if Path(argv[1]).name == "gen_vexriscv_soc.py":
            out = Path(env["LITEX_TAPEOUT_VEXRISCV_DIR"])
            for name in ("vexriscv.v", "VexRiscv_Min.v", "sram_bb.v", "vexriscv.sdc"):
                _put(out / name, "generated " + name + "\n")
        elif Path(argv[1]).name == "gen_chip_wrapper.py":
            for flag in ("--wrapper", "--pad-ring", "--sdc"):
                _put(Path(argv[argv.index(flag) + 1]), "generated\n")
        else:
            assert argv[:3] == ["nix-shell", str(shell), "--run"]
        return 0

    monkeypatch.setattr(harden.subprocess, "check_call", execute)
    return SimpleNamespace(root=root, chosen=chosen, calls=calls, plugin=plugin, shell=shell)


def _command(call):
    tokens = shlex.split(call[0][-1])
    return tokens[tokens.index("librelane"):]


def _arg(command, key):
    return command[command.index(key) + 1]


def _chain_state(out):
    step = out / "runs" / out.name / "35-difetto-chain"
    netlist = _put(step / "vexriscv.nl.v", CORE_NL)
    database = _put(step / "vexriscv.odb", "database\n")
    return _put(step / "state_out.json", json.dumps({"nl": str(netlist), "odb": str(database)}))


def test_fresh_runs_are_isolated_and_stop_at_chain(runtime):
    source = runtime.root / "flow/ihp130/vexriscv/config.yaml"
    original = source.read_bytes()
    first = harden._run_vexriscv()
    first_command = _command(runtime.calls[-1])
    second = harden._run_vexriscv(to="Difetto.Chain")
    second_command = _command(runtime.calls[-1])
    assert first != second
    assert first.parent == runtime.root / "build/ihp130"
    assert first.name.startswith("dft_pnr_")
    assert source.read_bytes() == original
    assert not (source.parent / "config.dft.yaml").exists()
    assert not (runtime.root / "build/ihp130/vexriscv").exists()
    assert _arg(first_command, "--run-tag") != _arg(second_command, "--run-tag")
    assert _arg(first_command, "--save-views-to") != _arg(second_command, "--save-views-to")
    assert _arg(first_command, "--to") == "Difetto.Chain"
    assert "--overwrite" not in first_command
    assert "--with-initial-state" not in first_command
    config = yaml.safe_load((first / "config.dft.yaml").read_text())
    assert config["VERILOG_FILES"] == [str(first / name) for name in ("vexriscv.v", "VexRiscv_Min.v")]
    for key in ("PNR_SDC_FILE", "SIGNOFF_SDC_FILE"):
        assert config[key] == str(first / "vexriscv.sdc")
    macro = next(iter(config["MACROS"].values()))
    assert macro["vh"] == [str(first / "sram_bb.v")]
    assert macro["lef"][0].startswith("pdk_dir::")
    assert config["EXTRA_LEFS"] == [str(source.parent / "reference.lef")]
    assert config["SYNTH_WRITE_NOATTR"] is False
    assert config["meta"] == {"flow": "DifettoPNR"}
    assert (first / "mbist_plan.json").is_file()
    env = runtime.calls[-1][2]
    assert env["DIFETTO_PLUGIN"] == str(runtime.plugin)
    assert all(env[key] == "1" for key in ("LITEX_TAPEOUT_WITH_MBIST", "LITEX_TAPEOUT_WITH_DFT",
                                          "LITEX_TAPEOUT_WITH_ASIC_JTAG"))


def test_shell_quotes_arguments_and_preserves_explicit_environment(runtime):
    env = {"DIFETTO_PLUGIN": str(runtime.plugin), "PYTHONPATH": "explicit 'modules; $(false)"}
    command = ["librelane", "/path with 'quotes; $(false)/config.yaml", "--to", "Difetto.Chain"]
    harden._run_librelane(command, env)
    argv, cwd, inherited = runtime.calls[-1]
    assert argv[:3] == ["nix-shell", str(runtime.shell), "--run"]
    assert cwd == runtime.root
    assert inherited == env
    assert _command(runtime.calls[-1]) == command
    assert f"export DIFETTO_PLUGIN={shlex.quote(env['DIFETTO_PLUGIN'])}" in argv[-1]
    assert f"export PYTHONPATH={shlex.quote(env['PYTHONPATH'])}:\"${{PYTHONPATH:-}}\"" in argv[-1]
    assert "develop" not in argv and "--overwrite" not in argv
    # Execute only the quoted shell wrapper, not nix-shell or LibreLane. Mimic
    # a shell hook replacing the variables and verify restoration literally.
    probe = ("import json,os,sys; print(json.dumps([sys.argv[1:], "
             "os.environ['DIFETTO_PLUGIN'], os.environ['PYTHONPATH']]))")
    harden._run_librelane([sys.executable, "-c", probe, command[1]], env)
    result = subprocess.run(["/bin/bash", "--noprofile", "--norc", "-c", runtime.calls[-1][0][-1]],
                            env={"DIFETTO_PLUGIN": "hook override", "PYTHONPATH": "Nix modules"},
                            capture_output=True, text=True, check=True)
    assert json.loads(result.stdout) == [[command[1]], env["DIFETTO_PLUGIN"],
                                         env["PYTHONPATH"] + ":Nix modules"]


@pytest.mark.parametrize("missing", ["DIFETTO_PLUGIN", "PYTHONPATH", "nix-shell", "shell"])
def test_missing_dependencies_fail_actionably_before_generation(runtime, monkeypatch, missing):
    if missing in ("DIFETTO_PLUGIN", "PYTHONPATH"):
        monkeypatch.delenv(missing)
    elif missing == "nix-shell":
        monkeypatch.setattr(harden.shutil, "which", lambda tool: None)
    else:
        monkeypatch.setattr(harden, "LIBRELANE_SHELL", runtime.root / "missing shell")
    with pytest.raises(SystemExit, match="DIFETTO_PLUGIN|PYTHONPATH|nix-shell"):
        harden._run_vexriscv()
    assert runtime.calls == []
    assert not (runtime.root / "build").exists()


def test_incompatible_plugin_probe_has_actionable_error(runtime, monkeypatch):
    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(1, args[0])
    monkeypatch.setattr(harden.subprocess, "check_call", fail)
    with pytest.raises(SystemExit, match="pyosys ABI"):
        harden._run_vexriscv()
    assert not (runtime.root / "build").exists()


def test_resume_uses_explicit_state_and_new_tag_without_regenerating(runtime):
    out = harden._run_vexriscv()
    first_command = _command(runtime.calls[-1])
    state = _chain_state(out)
    _put(out / "gate_check.json", '{"passed": true}\n')
    runtime.calls.clear()
    assert harden._run_vexriscv(resume_run=out, initial_state=state,
                               from_step="OpenROAD.RepairDesign") == out
    command = _command(runtime.calls[-1])
    assert len(runtime.calls) == 2  # dependency probe and flow only
    assert _arg(command, "--with-initial-state") == str(state)
    assert _arg(command, "--from") == "OpenROAD.RepairDesign"
    assert _arg(command, "--run-tag") != _arg(first_command, "--run-tag")
    assert _arg(command, "--save-views-to") != _arg(first_command, "--save-views-to")
    assert "--to" not in command and "--overwrite" not in command


@pytest.mark.parametrize("changed", ["vexriscv.v", "vexriscv.sdc", "config.dft.yaml", "scan_mapping.json",
                                     "base", "source", "plugin", "PYTHONPATH"])
def test_resume_rejects_changed_inputs(runtime, monkeypatch, changed):
    out = harden._run_vexriscv()
    state = _chain_state(out)
    if changed == "PYTHONPATH":
        monkeypatch.setenv("PYTHONPATH", "changed modules")
    else:
        path = {"base": runtime.root / "flow/ihp130/vexriscv/config.yaml",
                "source": runtime.root / "litex_tapeout/ip/asic_dft.py",
                "plugin": runtime.plugin}.get(changed, out / changed)
        # YAML remains parseable; its byte hash must still reject stale synthesis.
        path.write_text(path.read_text() + "\n# changed\n")
    runtime.calls.clear()
    with pytest.raises(SystemExit, match="inputs changed.*stale synthesis"):
        harden._run_vexriscv(resume_run=out, initial_state=state, from_step="OpenROAD.RepairDesign")
    assert len(runtime.calls) == 1  # dependency probe, never PnR


@pytest.mark.parametrize("options", [
    {"from_step": "OpenROAD.CTS"}, {"resume_run": "/some/run"}, {"initial_state": "/some/state"},
    {"resume_run": "/some/run", "initial_state": "/some/state"},
])
def test_partial_resume_is_refused(runtime, options):
    with pytest.raises(SystemExit, match="requires --resume-run"):
        harden._run_vexriscv(**options)
    assert runtime.calls == []


def test_resume_rejects_foreign_or_missing_state(runtime):
    first = harden._run_vexriscv()
    second = harden._run_vexriscv()
    state = _chain_state(second)
    for wrong in (state, first / "runs/missing/state_out.json"):
        with pytest.raises(SystemExit, match="state_out.json inside"):
            harden._run_vexriscv(resume_run=first, initial_state=wrong, from_step="OpenROAD.CTS")
    local = _chain_state(first)
    local.write_text(state.read_text())
    with pytest.raises(SystemExit, match="existing view from the same run"):
        harden._run_vexriscv(resume_run=first, initial_state=local, from_step="OpenROAD.CTS")


def test_core_result_default_requires_unambiguous_result(tmp_path, monkeypatch):
    monkeypatch.setattr(harden, "ROOT", tmp_path)
    results = harden._dft_results_dir()
    assert harden._dft_core_netlist() is None
    first = _put(results / "a/final/nl/vexriscv.nl.v", CORE_NL)
    assert harden._dft_core_netlist() == first
    second = _put(results / "b/nl/vexriscv.nl.v", CORE_NL)
    with pytest.raises(ValueError, match="2 core netlists.*--core-result"):
        harden._dft_core_netlist()
    assert harden._dft_core_netlist(first) == first
    assert harden._dft_core_netlist(second.parent) == second


@pytest.mark.parametrize("name,text,message", [
    ("vexriscv.v", CORE_NL, "not RTL"),
    ("vexriscv.nl.v", "module other(); endmodule", "module vexriscv"),
    ("vexriscv.nl.v", "module vexriscv(); endmodule", "one scalar"),
    ("vexriscv.nl.v", CORE_NL.replace("input scan_in", "input [1:0] scan_in"), "one scalar"),
])
def test_explicit_core_result_is_validated(tmp_path, name, text, message):
    path = _put(tmp_path / name, text)
    with pytest.raises(ValueError, match=message):
        harden._dft_core_netlist(path)
    with pytest.raises(ValueError, match="does not exist"):
        harden._dft_core_netlist(tmp_path / "missing.nl.v")


def test_chip_uses_explicit_core_and_run_local_generated_files(runtime):
    source = runtime.root / "flow/ihp130/vexriscv_chip/config.yaml"
    original = source.read_bytes()
    core = _put(runtime.root / "selected result/vexriscv.nl.v", CORE_NL)
    out = harden._run_vexriscv_chip(core_result=core)
    config = yaml.safe_load((out / "config.chip.yaml").read_text())
    assert config["PNR_SDC_FILE"] == config["SIGNOFF_SDC_FILE"] == str(out / "chip_top.sdc")
    assert config["FALLBACK_SDC"] == str(out / "chip_top.sdc")
    assert config["VERILOG_FILES"] == [str(out / "chip_top.v")]
    assert source.read_bytes() == original
    assert not (source.parent / "chip_top.v").exists()
    assert not (source.parent / "chip_top.sdc").exists()
    files = yaml.safe_load((out / "core_netlist.yaml").read_text())["VERILOG_FILES"]
    assert str(core) in files
    assert str(out / "vexriscv.v") not in files
    assert all(Path(path).parent == out for path in files if path != str(core))
    command = _command(runtime.calls[-1])
    assert command[1:4] == [str(out / name) for name in
                            ("config.chip.yaml", "core_netlist.yaml", "pad_ring.yaml")]
    assert "--overwrite" not in command


def test_chip_rejects_ambiguous_results_before_generation(runtime):
    for run in ("a", "b"):
        _put(harden._dft_results_dir() / run / "nl/vexriscv.nl.v", CORE_NL)
    with pytest.raises(SystemExit, match="--core-result"):
        harden._run_vexriscv_chip()
    assert runtime.calls == []


def test_vexriscv_pdk_resolution_never_patches_installed_config(tmp_path, monkeypatch):
    monkeypatch.setattr(harden, "pdk_root", lambda: tmp_path)
    config = _put(tmp_path / harden.DEFAULT_PROCESS / "libs.tech/librelane/sg13cmos5l_stdcell/config.tcl",
                  "set ::env(CELL_LIBS) something\n")
    before = config.read_bytes()
    with pytest.raises(ValueError, match="will not modify the installed PDK"):
        harden._resolve_vexriscv(None, None)
    assert config.read_bytes() == before


@pytest.mark.parametrize("destination", ["run", "results"])
def test_existing_destination_is_never_reused(runtime, destination):
    out = harden._new_dft_dir()
    results = harden._dft_results_dir()
    path = out / "runs" / out.name if destination == "run" else results / out.name
    path.mkdir(parents=True)
    with pytest.raises(ValueError, match="already exists.*do not overwrite"):
        harden._vexriscv_command(runtime.chosen, out, out.name, out / "config.dft.yaml", results)
    assert runtime.calls == []


def test_cli_forwards_resume_options(runtime, monkeypatch, capsys):
    out = harden._run_vexriscv()
    state = _chain_state(out)
    monkeypatch.setattr(sys, "argv", ["harden", "vexriscv", "--run", "--resume-run", str(out),
                                     "--with-initial-state", str(state), "--from", "OpenROAD.RepairDesign",
                                     "--to", "OpenROAD.CTS"])
    harden.main()
    command = _command(runtime.calls[-1])
    assert _arg(command, "--from") == "OpenROAD.RepairDesign"
    assert _arg(command, "--to") == "OpenROAD.CTS"
    assert _arg(command, "--with-initial-state") == str(state)
    assert "nix-shell /opt/librelane" in capsys.readouterr().out


@pytest.mark.parametrize("options", [
    ["core", "--to", "Difetto.Chain"], ["core", "--core-result", "somewhere"],
    ["vexriscv", "--from", "OpenROAD.CTS"],
])
def test_cli_rejects_misplaced_or_partial_options(monkeypatch, options):
    monkeypatch.setattr(sys, "argv", ["harden", *options])
    with pytest.raises(SystemExit) as error:
        harden.main()
    assert error.value.code == 2


@pytest.mark.parametrize("analog", [True, False])
def test_core_runner_keeps_existing_shell_and_paths(tmp_path, monkeypatch, analog):
    chosen = SimpleNamespace(process=harden.DEFAULT_PROCESS if analog else "ihp-sg13g2",
                             scl="test_scl", root=tmp_path)
    monkeypatch.setattr(harden, "resolve", lambda *args, **kwargs: chosen)
    calls = []
    monkeypatch.setattr(harden.subprocess, "check_call", lambda argv, **kwargs: calls.append((argv, kwargs)))
    harden._run_core(process=chosen.process, run_tag="explicit-core-tag")
    assert calls[0][0] == [sys.executable, "examples/gen_ihp_csr.py", *(["--analog"] if analog else [])]
    assert calls[1][0][:3] == ["nix-shell", "deps/librelane", "--run"]
    command = calls[1][0][-1]
    assert "--run-tag explicit-core-tag" in command
    assert "results/ihp130/core/explicit-core-tag" in command
    assert "--overwrite" not in command
    assert ("analog-config.json" in command) == analog
