"""The ngspice slave must produce real numbers, and refuse to fake them."""

import math
import os
import subprocess
import sys

import pytest

from litex_tapeout.sim.ngspice import (
    NgSpice,
    NgSpiceError,
    NgSpiceUnavailable,
    TransientResult,
    available,
    library_path,
)

pytestmark = pytest.mark.skipif(not available(), reason="libngspice is not installed")


RC = [
    "* rc low pass",
    "V1 in 0 PULSE(0 1 0 1n 1n 1 2)",
    "R1 in out 1k",
    "C1 out 0 1n",
    ".tran 10n 5u",
    ".end",
]

DIVIDER = [
    "* divider",
    "V1 in 0 1",
    "R1 in out 1k",
    "R2 out 0 1k",
    ".tran 1u 10u",
    ".end",
]


@pytest.fixture(scope="module")
def ngspice():
    session = NgSpice()
    yield session
    session.close()


def test_library_is_discoverable():
    assert library_path()
    assert available() is True
    assert available("/nonexistent/libngspice.so") is False


def test_missing_library_is_reported_actionably():
    # in a fresh process, so the singleton cannot answer for the missing library
    completed = subprocess.run(
        [sys.executable, "-c", "from litex_tapeout.sim.ngspice import NgSpice; NgSpice()"],
        capture_output=True, text=True,
        env={**os.environ, "NGSPICE_LIBRARY": "/nonexistent/libngspice.so"})
    assert completed.returncode != 0
    assert "cannot load libngspice" in completed.stderr
    assert "NGSPICE_LIBRARY" in completed.stderr


def test_a_second_library_is_refused(ngspice):
    with pytest.raises(NgSpiceError, match="already loaded"):
        NgSpice(library="/nonexistent/libngspice.so")


def test_session_is_a_process_singleton(ngspice):
    assert NgSpice() is ngspice


def test_rc_transient_matches_the_analytic_solution(ngspice):
    result = ngspice.run(RC, ["v(out)"], workdir=None)
    assert isinstance(result, TransientResult)
    assert result.plot.startswith("tran")
    # 1 - exp(-t/tau) with tau = 1k * 1n and 5 us of settling
    expected = 1.0 - math.exp(-5.0)
    assert result.final("v(out)") == pytest.approx(expected, abs=2e-3)
    assert result.at("v(out)", 0.0) == pytest.approx(0.0, abs=1e-3)
    # one time constant in: 63.2 %
    assert result.at("v(out)", 1e-6) == pytest.approx(1 - math.exp(-1), abs=5e-3)


def test_divider_is_solved_and_two_vectors_can_be_read(ngspice):
    result = ngspice.run(DIVIDER, ["v(out)", "v(in)"], workdir=None)
    assert result.final("v(out)") == pytest.approx(0.5, abs=1e-9)
    assert result.final("v(in)") == pytest.approx(1.0, abs=1e-9)
    assert len(result.scale("v(out)")) == len(result.trace("v(in)"))
    assert len(result.vectors) == 2


def test_unknown_vector_is_an_error(ngspice):
    with pytest.raises(NgSpiceError):
        ngspice.run(DIVIDER, ["v(does_not_exist)"], workdir=None)


def test_broken_deck_is_rejected(ngspice):
    with pytest.raises(NgSpiceError, match="deck"):
        ngspice.load([
            "* broken",
            "V1 in 0 1",
            "X1 in 0 missing_subckt",
            ".tran 1u 1u",
            ".end",
        ])


def test_empty_netlist_is_an_error(ngspice):
    with pytest.raises(NgSpiceError, match="empty netlist"):
        ngspice.load([])


def test_result_helpers_fail_closed():
    result = TransientResult(plot="tran1", vectors={"v(out)": ([0.0, 1.0], [1.0, 3.0])})
    assert result.at("v(out)", 0.5) == pytest.approx(2.0)
    assert result.at("v(out)", 2.0) == 3.0
    assert result.peak("v(out)") == 3.0
    with pytest.raises(NgSpiceError, match="was not produced"):
        result.trace("v(in)")


def test_breakpoint_can_be_commanded(ngspice):
    ngspice.load(RC)
    ngspice.command("reset")
    # ngspice-44.2 answers 1 for an accepted breakpoint; the raw status is returned.
    assert ngspice.set_breakpoint(2e-6) >= 0
    assert ngspice.last_breakpoint == 2e-6
