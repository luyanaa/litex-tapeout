import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class LibreLaneStepTest(unittest.TestCase):
    def test_analog_steps_register_around_floorplan_and_routing(self):
        script = """
import librelane
from librelane.flows.flow import Flow
from librelane.steps import Step
flow = Flow.factory.get("LitexAnalog")
ids = [step.id for step in flow.Steps]
for name in (
    "Litex.CheckMacroContract",
    "Litex.ApplyAnalogConstraints",
    "Litex.RouteAnalogNets",
    "Litex.CheckAnalogConnectivity",
    "Litex.ExtractAnalogBoundary",
):
    assert Step.factory.get(name) is not None, name
floorplan = ids.index("OpenROAD.Floorplan")
routing = ids.index("OpenROAD.DetailedRouting")
assert ids.index("Litex.CheckMacroContract") < ids.index("Litex.ApplyAnalogConstraints") < floorplan
assert routing < ids.index("Litex.RouteAnalogNets") < ids.index("Litex.CheckAnalogConnectivity") < ids.index("Litex.ExtractAnalogBoundary")
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "register.py"
            path.write_text(script, encoding="utf-8")
            env = os.environ.copy()
            env["PYTHONPATH"] = str(ROOT)
            result = subprocess.run(
                ["nix-shell", "deps/librelane", "--run", f"python {path}"],
                cwd=ROOT,
                text=True,
                capture_output=True,
                check=False,
                env=env,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
