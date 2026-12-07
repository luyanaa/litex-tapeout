import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
CHIP = ROOT / "flow/ihp130/vexriscv_chip"
CONTRACT = CHIP / "pad_contract.yaml"
WRAPPER = CHIP / "chip_top.v"
PAD_RING = CHIP / "pad_ring.yaml"
SDC = CHIP / "chip_top.sdc"

#: What ``sg13cmos5l_io`` declares for every cell.  The real library is used
#: when the PDK is resolvable; these stubs only have to agree on the port set.
PAD_STUBS = """module sg13cmos5l_IOPadIn(input pad, output p2c, inout vdd, inout vss, inout iovdd, inout iovss); assign p2c=pad; endmodule
module sg13cmos5l_IOPadOut4mA(input c2p, output pad, inout vdd, inout vss, inout iovdd, inout iovss); assign pad=c2p; endmodule
module sg13cmos5l_IOPadTriOut4mA(input c2p, input c2p_en, output pad, inout vdd, inout vss, inout iovdd, inout iovss); assign pad=c2p_en?c2p:1'bz; endmodule
module sg13cmos5l_IOPadIOVdd(inout vdd, inout vss, inout iovdd, inout iovss); endmodule
module sg13cmos5l_IOPadIOVss(inout vdd, inout vss, inout iovdd, inout iovss); endmodule
module sg13cmos5l_IOPadVdd(inout vdd, inout vss, inout iovdd, inout iovss); endmodule
module sg13cmos5l_IOPadVss(inout vdd, inout vss, inout iovdd, inout iovss); endmodule
"""


def _run_generator(tmp):
    outputs = {
        "wrapper": Path(tmp) / "chip_top.v",
        "pad_ring": Path(tmp) / "pad_ring.yaml",
        "sdc": Path(tmp) / "chip_top.sdc",
    }
    command = [sys.executable, "scripts/gen_chip_wrapper.py",
               "--contract", str(CONTRACT)]
    for key, path in outputs.items():
        command += [f"--{key.replace('_', '-')}", str(path)]
    result = subprocess.run(command, cwd=ROOT, text=True, capture_output=True,
                            check=False)
    return result, outputs


class ChipWrapperTest(unittest.TestCase):
    def test_the_signal_pad_contract_has_one_entry_per_core_port(self):
        contract = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
        pads = contract["pads"]
        self.assertEqual(len(pads), 19)
        self.assertEqual(len({entry["name"] for entry in pads}), 19)
        self.assertEqual(
            len({entry["port"] for entry in pads}), 19,
            "a core port must not be connected to two different pads",
        )
        self.assertIn("jtag_tdo_oe", {entry.get("enable") for entry in pads})

    def test_every_pad_declares_a_timing_domain_and_a_side(self):
        contract = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
        domains = {entry["domain"] for entry in contract["clocks"]}
        sides = {"south", "east", "north", "west"}
        for entry in list(contract["pads"]) + contract["supply_pads"]:
            with self.subTest(pad=entry["name"]):
                self.assertIn(entry["side"], sides)
                if entry in contract["pads"]:
                    self.assertIn(entry["domain"], domains)

    def test_the_checked_in_artefacts_are_reproducible(self):
        with tempfile.TemporaryDirectory() as tmp:
            result, outputs = _run_generator(tmp)
            self.assertEqual(result.returncode, 0, result.stderr)
            for key, path in outputs.items():
                with self.subTest(artefact=key):
                    self.assertEqual(
                        path.read_text(encoding="utf-8"),
                        (CHIP / path.name).read_text(encoding="utf-8"),
                        "regenerate with scripts/gen_chip_wrapper.py",
                    )

    def test_every_contract_pad_is_a_wrapper_port_and_cell(self):
        contract = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
        wrapper = WRAPPER.read_text(encoding="utf-8")
        for entry in contract["pads"]:
            with self.subTest(pad=entry["name"]):
                instance = entry["name"]
                port = instance[:-4] + "_PAD"
                self.assertIn(f"inout wire {port}", wrapper)
                self.assertIn(f"{entry['cell']} {instance}", wrapper)
                self.assertIn(f".{entry['port']}", wrapper)
        self.assertIn("sg13cmos5l_IOPadTriOut4mA jtag_tdo_pad", wrapper)
        self.assertIn(".c2p_en(sig_jtag_tdo_oe)", wrapper)

    def test_every_io_cell_binds_all_four_supply_pins(self):
        """An unbound supply pin leaves the pad ring with no rail to abut."""

        contract = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
        wrapper = WRAPPER.read_text(encoding="utf-8")
        nets = contract["supplies"]
        for entry in list(contract["pads"]) + contract["supply_pads"]:
            with self.subTest(pad=entry["name"]):
                block = re.search(
                    rf"{re.escape(entry['cell'])}\s+{re.escape(entry['name'])}"
                    r"\s*\((.*?)\);", wrapper, re.S)
                self.assertIsNotNone(block)
                for pin, net in nets.items():
                    self.assertIn(f".{pin}({net})", block.group(1))

    def test_the_pad_ring_matches_the_contract_sides(self):
        contract = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
        ring = yaml.safe_load(PAD_RING.read_text(encoding="utf-8"))
        expected = {"south": [], "east": [], "north": [], "west": []}
        for entry in list(contract["pads"]) + contract["supply_pads"]:
            expected[entry["side"]].append(entry["name"])
        self.assertEqual(ring["PAD_SOUTH"], expected["south"])
        self.assertEqual(ring["PAD_EAST"], expected["east"])
        self.assertEqual(ring["PAD_NORTH"], expected["north"])
        self.assertEqual(ring["PAD_WEST"], expected["west"])

    def test_the_chip_config_does_not_duplicate_the_generated_pad_ring(self):
        config = yaml.safe_load((CHIP / "config.yaml").read_text(encoding="utf-8"))
        for key in ("PAD_SOUTH", "PAD_EAST", "PAD_NORTH", "PAD_WEST"):
            self.assertNotIn(
                key, config,
                f"{key} is generated into pad_ring.yaml; a hand-written copy "
                "will drift",
            )

    def test_chip_sdc_references_each_io_domain(self):
        sdc = SDC.read_text(encoding="utf-8")
        self.assertIn("set sys_clocks [get_clocks clk_PAD]", sdc)
        self.assertIn("set jtag_clocks [get_clocks jtag_tck_PAD]", sdc)
        self.assertIn("set bist_clocks [get_clocks bist_clk_PAD]", sdc)
        self.assertIn(
            "set_input_delay -max $input_delay_value -clock $jtag_clocks "
            "$jtag_inputs", sdc)
        self.assertIn(
            "set_output_delay $output_delay_value -clock $jtag_clocks "
            "-clock_fall $jtag_outputs", sdc)
        # The scan pins are sampled by the ATE-driven system clock; there is
        # no dedicated scan clock domain.
        self.assertIn("scan_in_PAD", sdc)
        self.assertIn("scan_out_PAD", sdc)
        self.assertNotIn("scan_clk", sdc)
        self.assertNotIn(
            "set_clock_groups -asynchronous -group [get_clocks {clk_PAD}]", sdc)
        self.assertNotIn(
            "set_input_delay -min 0 -clock $clocks $input_ports", sdc)

    def test_no_port_is_constrained_against_a_clock_it_does_not_belong_to(self):
        contract = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
        sdc = SDC.read_text(encoding="utf-8")
        buckets = dict(re.findall(
            r"set (\w+_(?:inputs|outputs)) \[get_ports \{([^}]*)\}\]", sdc))
        for entry in contract["pads"]:
            port = entry["name"][:-4] + "_PAD"
            for bucket, ports in buckets.items():
                if port in ports.split():
                    with self.subTest(pad=entry["name"]):
                        self.assertEqual(
                            bucket.split("_")[0], entry["domain"],
                            f"{port} is a {entry['domain']} port but the SDC "
                            f"constrains it as {bucket}",
                        )

    def test_clock_source_ports_get_no_input_delay(self):
        """The clock is created on the pad output; constraining the port would
        make the constraint self-referential."""

        contract = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
        sdc = SDC.read_text(encoding="utf-8")
        buckets = dict(re.findall(
            r"set (\w+_inputs) \[get_ports \{([^}]*)\}\]", sdc))
        constrained = {port for ports in buckets.values() for port in ports.split()}
        for entry in contract["clocks"]:
            port = entry["pad"][:-4] + "_PAD"
            self.assertNotIn(port, constrained)

    def test_the_wrapper_elaborates_against_a_stub_core_and_pad_library(self):
        yosys = shutil.which("yosys")
        if yosys is None:
            self.skipTest("yosys is not installed")
        contract = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
        ports = []
        for entry in contract["pads"]:
            direction = "output" if entry["direction"] in ("output", "tri") else "input"
            ports.append(f"    {direction} wire {entry['port']}")
        ports.append("    output wire jtag_tdo_oe")
        core = "module vexriscv (\n" + ",\n".join(ports) + "\n);\nendmodule\n"
        with tempfile.TemporaryDirectory() as tmp:
            core_path = Path(tmp) / "core.v"
            stub_path = Path(tmp) / "pads.v"
            core_path.write_text(core)
            stub_path.write_text(PAD_STUBS)
            result = subprocess.run(
                [yosys, "-q", "-p",
                 f"read_verilog -lib {stub_path}; "
                 f"read_verilog {core_path} {WRAPPER}; "
                 "hierarchy -top chip_top; check"],
                cwd=ROOT, text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class PadRingGeometryTest(unittest.TestCase):
    """The placer's arithmetic, reproduced from the real LEF."""

    def _io_paths(self):
        try:
            from litex_tapeout.pdk import DEFAULT_PROCESS, resolve
            pdk = resolve(DEFAULT_PROCESS).pdk_dir
        except Exception as error:  # pragma: no cover - environment dependent
            self.skipTest(f"the PDK is not resolvable: {error}")
        lef = pdk / "libs.ref/sg13cmos5l_io/lef/sg13cmos5l_io.lef"
        tcl = pdk / "libs.tech/librelane/sg13cmos5l_io/config.tcl"
        if not lef.is_file() or not tcl.is_file():
            self.skipTest("the IO pad library is not installed")
        return lef, tcl

    def test_the_pad_ring_fits_and_quantises_on_every_side(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        import check_pad_ring

        lef, tcl = self._io_paths()
        report, failures = check_pad_ring.check(lef, tcl)
        self.assertEqual(failures, [], "\n".join(report + failures))

    def test_a_bad_die_width_is_reported(self):
        """A regression guard: the geometry check must be able to fail."""

        sys.path.insert(0, str(ROOT / "scripts"))
        import check_pad_ring

        lef, tcl = self._io_paths()
        with tempfile.TemporaryDirectory() as tmp:
            config = yaml.safe_load((CHIP / "config.yaml").read_text(
                encoding="utf-8"))
            config["DIE_AREA"] = [0, 0, 700, 1600]
            path = Path(tmp) / "config.yaml"
            path.write_text(yaml.safe_dump(config))
            _report, failures = check_pad_ring.check(
                lef, tcl, config_path=path)
        self.assertTrue(failures)
        self.assertTrue(any("DOES NOT FIT" in item or "offers" in item
                            for item in failures))


if __name__ == "__main__":
    unittest.main()
