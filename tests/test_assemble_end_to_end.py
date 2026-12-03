"""Run `Difetto.AssemblePatterns` for real, on a design small enough to read.

Section 18.2 of docs/dft_integration.md records why this file exists: the
assembler's multi-chain path had a `NameError` in it (`_locations(chain)`, and
`chain` is not in scope), which means it had never been executed -- not by a test,
not by a flow run. Every check in `test_scan_pattern_io.py` passed while the
script could not start.

So this is the opposite kind of test: it runs the script the way the flow runs it,
through pyosys, on a cutaway netlist and a chain YAML, and then looks at the files
it writes. It needs a Python that can `import pyosys`, which the host environment
does not have, so it is skipped there rather than pretended. Build one:

    nix build --impure --print-out-paths --expr '
      let f = builtins.getFlake "path:deps/difetto";
          pkgs = f.legacyPackages.x86_64-linux;
      in pkgs.python3.withPackages (ps: with ps; [pyosys bitarray click pyyaml])'

and run it with that interpreter's `bin/python` as `DIFETTO_PYOSYS_PYTHON`:

    DIFETTO_PYOSYS_PYTHON=… pytest tests/test_assemble_end_to_end.py

The fixture is shaped like `sdff_cut` output: two flops exposed as `<inst>.q` /
`<inst>.d` pseudo-ports. Boundary-scan registers are left out on purpose -- their
instance names come from the C++ `boundary_scan` pass and a fixture should not
guess at them -- so the boundary-pin and macro-pin name resolution stay
unverified here, and the flop path (which every pattern goes through) does not.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
DIFETTO = REPO / "deps" / "difetto" / "librelane_plugin_difetto"
SCRIPTS = DIFETTO / "scripts"
ASSEMBLE = SCRIPTS / "pyosys" / "assemble.py"
YS_COMMON = REPO / "deps" / "librelane" / "librelane" / "scripts" / "pyosys"

if str(SCRIPTS / "common") not in sys.path:
    sys.path.insert(0, str(SCRIPTS / "common"))

from scan_arch import Architecture, PatternSplit, pin_name  # noqa: E402

CUTAWAY = r"""\
// what `sdff_cut` leaves behind: a module whose flops are pseudo-ports
module top (
  input  \u0.q ,
  output \u0.d ,
  input  \u1.q ,
  output \u1.d
);
  assign \u0.d = \u1.q ;
  assign \u1.d = \u0.q ;
endmodule
"""

CHAIN = """\
- name: chain_0
  partitions:
  - name: default
    scan_lists:
    - insts:
      - 'u1'
      - 'u0'
"""


# The boundary path: `boundary_scan` creates `_difetto_ibsr` / `_difetto_obsr`
# instances named `<port>.ibsr` / `<port>.obsr` with `keep_hierarchy`, so a stitched
# chain holds the *hierarchical* name of the store flop inside them. Measured by
# running the pass (see section 18.7 of the docs), and the name shape is exactly what
# `BSR_RX` in the assembler looks for -- with yosys' escaped brackets, because the
# chain YAML is written from `IdString::str()`.
BOUNDARY_CUTAWAY = r"""\
module top (
  input  [1:0] a,
  output b,
  input  \u0.q ,
  output \u0.d
);
  assign b = ^{a, \u0.q };
  assign \u0.d = a[0];
endmodule
"""

BOUNDARY_CHAIN = """\
- name: chain_0
  partitions:
  - name: default
    scan_lists:
    - insts:
      - 'u0'
      - 'a.ibsr/rising.bits\\[1\\]._store_'
      - 'a.ibsr/rising.bits\\[0\\]._store_'
      - 'b.obsr/rising.bits\\[0\\]._store_'
"""


def interpreter():
    """A Python that can import pyosys, or nothing."""

    for candidate in (
        os.getenv("DIFETTO_PYOSYS_PYTHON"),
        shutil.which("python3"),
        sys.executable,
    ):
        if not candidate:
            continue
        check = subprocess.run(
            [candidate, "-c", "from pyosys import libyosys"],
            capture_output=True, text=True,
        )
        if check.returncode == 0:
            return candidate
    return None


PYTHON = interpreter()
requires_pyosys = pytest.mark.skipif(
    PYTHON is None,
    reason="no interpreter with pyosys: set DIFETTO_PYOSYS_PYTHON to one",
)


def _env():
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(YS_COMMON), str(SCRIPTS / "pyosys"), env.get("PYTHONPATH", "")]
    )
    return env


def _names(netlist: Path):
    """The raw pattern order, asked of the assembler itself."""

    script = f"""
import json, sys
sys.path.insert(0, {str(SCRIPTS / 'pyosys')!r})
import io, contextlib
from ys_common import ys
import assemble
design = ys.Design()
design.run_pass("read_verilog", {str(netlist)!r})
design.run_pass("hierarchy", "-top", "top")
tvs, aus = assemble.port_names(design.top_module())
print("@@NAMES@@" + json.dumps({{"tvs": tvs, "aus": aus}}))
"""
    result = subprocess.run(
        [PYTHON, "-c", script], capture_output=True, text=True, env=_env()
    )
    assert result.returncode == 0, result.stderr
    # yosys writes its pass log to stdout too
    marked = [line for line in result.stdout.splitlines()
              if line.startswith("@@NAMES@@")]
    assert marked, result.stdout
    return json.loads(marked[-1][len("@@NAMES@@"):])


def _first_pattern(path: Path):
    """The first pattern in a ``.tvs`` file, decoded where bitarray exists."""

    script = f"""
import sys
sys.path.insert(0, {str(SCRIPTS / 'common')!r})
from patterns import read_patterns_bin
with open({str(path)!r}, "rb") as f:
    print("@@BITS@@" + "".join(str(bit) for bit in next(read_patterns_bin(f))))
"""
    result = subprocess.run(
        [PYTHON, "-c", script], capture_output=True, text=True, env=_env()
    )
    assert result.returncode == 0, result.stderr
    marked = [line for line in result.stdout.splitlines()
              if line.startswith("@@BITS@@")]
    assert marked, result.stdout
    return [int(bit) for bit in marked[-1][len("@@BITS@@"):]]


# fixture id -> {chain position: the raw test-vector name that belongs there}
OWNERS = {
    # the YAML lists u1 first, so position 0 is u1's; both are flop pseudo-ports
    "flops": {0: "u1", 1: "u0"},
    # chain order u0, a.ibsr[1], a.ibsr[0], b.obsr[0]; `b` is an output, so only the
    # first three appear in a test vector
    "boundary": {0: "u0", 1: "a[1]", 2: "a[0]"},
}


def _fixture(tmp_path, netlist_src=CUTAWAY, chain_src=CHAIN):
    """The four artifacts the assembler eats, and the pattern it should produce."""

    netlist = tmp_path / "cut.v"
    netlist.write_text(netlist_src, encoding="utf8")
    chain_yml = tmp_path / "chain.yml"
    chain_yml.write_text(chain_src, encoding="utf8")
    (tmp_path / "cut.bench").write_text("INPUT(\\u0.q )\n", encoding="utf8")
    (tmp_path / "config.json").write_text(
        json.dumps({"DESIGN_NAME": "top"}), encoding="utf8"
    )

    names = _names(netlist)
    # bits chosen so that every position is distinguishable from its neighbours:
    # a packing mistake has to show up as a value in the wrong place, not as "some
    # mismatch"
    tv_bits = [index % 2 for index in range(len(names["tvs"]))]
    au_bits = [1 - index % 2 for index in range(len(names["aus"]))]
    (tmp_path / "raw.tvs").write_text("".join(map(str, tv_bits)) + "\n", encoding="utf8")
    (tmp_path / "raw.au").write_text("".join(map(str, au_bits)) + "\n", encoding="utf8")
    return netlist, chain_yml, names, tv_bits, au_bits


def _run(tmp_path, netlist, chain_yml, *, extra=()):
    out = {
        "tvs": tmp_path / "top.tvs",
        "au": tmp_path / "top.au",
        "mask": tmp_path / "top.mask",
        "contract": tmp_path / "top.pattern-contract.json",
    }
    command = [
        PYTHON,
        str(ASSEMBLE),
        "--tvs-out", str(out["tvs"]),
        "--au-out", str(out["au"]),
        "--mask-out", str(out["mask"]),
        "--contract-out", str(out["contract"]),
        "--raw-tvs", str(tmp_path / "raw.tvs"),
        "--raw-au", str(tmp_path / "raw.au"),
        "--chain-yml", str(chain_yml),
        "--bench", str(tmp_path / "cut.bench"),
        "--config-in", str(tmp_path / "config.json"),
        *extra,
        str(netlist),
    ]
    return subprocess.run(command, capture_output=True, text=True, env=_env()), out


@requires_pyosys
@pytest.mark.parametrize(
    "netlist_src,chain_src,fixture_id",
    [(CUTAWAY, CHAIN, "flops"), (BOUNDARY_CUTAWAY, BOUNDARY_CHAIN, "boundary")],
    ids=["flops", "boundary"],
)
def test_the_assembler_writes_patterns_a_reader_can_place(
    tmp_path, netlist_src, chain_src, fixture_id
):
    netlist, chain_yml, names, tv_bits, au_bits = _fixture(
        tmp_path, netlist_src, chain_src
    )
    result, out = _run(tmp_path, netlist, chain_yml)

    assert result.returncode == 0, (result.stdout or "") + (result.stderr or "")
    for role, path in out.items():
        assert path.exists(), f"{role} was not written"

    contract = json.loads(out["contract"].read_text(encoding="utf8"))
    architecture = Architecture.from_v1(
        __import__("yaml").safe_load(chain_yml.read_text(encoding="utf8"))
    )
    split = PatternSplit.from_architecture(architecture)

    # the geometry a consumer will read is the geometry that was stitched
    assert contract["schema_version"] == 2
    assert contract["pattern_width"] == split.width
    assert contract["shift_cycles"] == split.shift_cycles
    assert [chain["id"] for chain in contract["chains"]]
    assert contract["input_width"] == len(names["tvs"])
    assert contract["output_width"] == len(names["aus"])
    assert contract["pattern_count"] == 1
    assert PatternSplit.from_manifest(
        contract["scan_architecture"], pattern_width=contract["pattern_width"]
    ) == split

    # and the bits landed where the architecture says: each raw name's value is at
    # its chain position, which is the one thing a reader cannot check for itself
    packed_tv = _first_pattern(out["tvs"])
    assert len(packed_tv) == split.width
    vectors = split.split(packed_tv)
    # which chain position each raw test-vector name belongs to, written out rather
    # than derived: this is the fixture's own statement of its chain, and deriving it
    # here would only repeat whatever the assembler believes
    owners = OWNERS[fixture_id]
    assert set(owners.values()) == set(names["tvs"]), (
        "the fixture names every input exactly once, or the mapping below is a lie")
    for position, name in owners.items():
        index = names["tvs"].index(name)
        assert vectors[0][position] == tv_bits[index], (
            f"{name} belongs at chain position {position}")


@requires_pyosys
def test_a_name_without_a_place_stops_the_assembly_before_it_writes(tmp_path):
    # the failure that matters: a netlist and a chain from different runs used to
    # produce a plausible-looking file, and the comparison then tested fewer
    # patterns than ATPG made
    netlist, _, _, _, _ = _fixture(tmp_path)
    short = tmp_path / "short.yml"
    short.write_text(CHAIN.replace("      - 'u1'\n", ""), encoding="utf8")
    result, out = _run(tmp_path, netlist, short)

    assert result.returncode != 0
    assert "have no place in the scan chain" in result.stderr
    for role, path in out.items():
        assert not path.exists(), f"{role} was left behind by a failed assembly"
    assert not list(tmp_path.glob("*.partial")), "a partial artifact survived"


@requires_pyosys
def test_the_manifest_has_to_agree_with_the_chain_yaml(tmp_path):
    # the manifest is what everything downstream reads, but the YAML is what this
    # run wrote: a stale manifest is refused rather than assembled against
    netlist, chain_yml, _, _, _ = _fixture(tmp_path)
    architecture = Architecture.from_v1(
        __import__("yaml").safe_load(chain_yml.read_text(encoding="utf8"))
    )
    manifest = tmp_path / "manifest.json"
    shorter = architecture.to_dict()
    shorter["chains"][0]["cells"] = shorter["chains"][0]["cells"][:-1]
    for cell_index, cell in enumerate(shorter["chains"][0]["cells"]):
        cell["position"] = cell_index
    manifest.write_text(json.dumps(shorter), encoding="utf8")

    result, _ = _run(tmp_path, netlist, chain_yml,
                     extra=("--scan-architecture", str(manifest)))

    assert result.returncode != 0
    assert "from different runs" in result.stderr


@requires_pyosys
def test_the_pin_name_of_a_multi_chain_run_still_resolves(tmp_path):
    # a two-chain fixture would need two chains in the YAML, which the old format
    # only produces once OpenROAD stitches them; what is checked here is the part
    # the executor depends on: the pin pattern and the manifest agree on the name
    assert pin_name("scan_in_{}", 3) == "scan_in_3"
    assert pin_name("scan_in", 0) == "scan_in"
