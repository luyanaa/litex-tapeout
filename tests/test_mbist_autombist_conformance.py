"""The autoMBIST conformance experiment, as a regression.

`sim/sram/run_autombist_conformance.py` answers whether autoMBIST's generated
March controller can drive the IHP macro at all (section 6.4 of
docs/dft_integration.md): it generates the RTL, puts our adapter
(`sim/sram/ihp_mbist_port_shim.v`) between it and the *official* behavioral model,
and checks two runs -- a clean array that must pass, and one stuck bit that must
be reported.

This test wraps that script so the answer stays answered: the generator is an
optional engine, so a missing Jinja2/typer install (exit status 2) skips rather
than fails, and a behaviour change fails. The script is the interesting part; the
test only refuses to let it rot.
"""

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "sim" / "sram" / "run_autombist_conformance.py"


def test_the_generated_controller_drives_our_macro(tmp_path):
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--build-dir", str(tmp_path / "conformance")],
        capture_output=True, text=True, timeout=900,
    )
    if result.returncode == 2:
        pytest.skip(result.stderr.strip() or "generator or simulator unavailable")

    assert result.returncode == 0, result.stdout + result.stderr
    output = result.stdout
    # the two runs the experiment is made of, and the cost it reports
    assert "clean array          : PASS" in output, output
    assert "bit 0 stuck" in output and "FAIL" in output, output
    assert "cycles, generated" in output and "ratio" in output, output


def test_the_adapter_is_a_shim_and_says_so():
    # the shim exists because the two port models differ; if it ever disappears,
    # the experiment above would be testing a coincidence
    shim = (ROOT / "sim" / "sram" / "ihp_mbist_port_shim.v").read_text(encoding="utf8")
    assert "RM_IHPSG13_1P_1024x32_c2_bm_bist" in shim
    assert "A_MEN" in shim and "A_WEN" in shim and "A_REN" in shim
    assert "A_DLY" in shim, "A_DLY is what makes a read take a cycle"
    assert "A_BM" in shim, "the bit mask has to be driven, the generated model has none"
