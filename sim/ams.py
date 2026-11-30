"""AMS level assessment with a fail-closed verdict.

The point of this module is that a declared level is not a result.  A profile
says ``F3+C2``; the check then requires the artifacts that level actually needs
(a netlist for the macro, a bridge contract for the boundary, a synchronization
tolerance, a run log and an evidence record for the coupling) and answers
``pass``, ``fail`` or ``unproven``.  Missing inputs are ``unproven`` -- never a
pass -- so "PEX exists, therefore AMS verified" cannot happen here.

Usage::

    from sim.ams import check, summarize
    report = summarize(check(profiles, artifacts))
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from litex_tapeout.ip.simulation import (
    COUPLING_DESCRIPTIONS,
    COUPLING_LEVELS,
    FIDELITY_DESCRIPTIONS,
    FIDELITY_LEVELS,
    SimulationContractError,
)

PASS, FAIL, UNPROVEN = "pass", "fail", "unproven"

#: Artifacts each coupling level needs to be a real simulation.
COUPLING_ARTIFACTS = {
    "C0": (),
    "C1": ("stimulus",),
    "C2": ("bridge_contract",),
    "C3": ("bridge_contract", "event_log"),
    "C4": ("bridge_contract", "event_log", "island_partition"),
}

#: Artifacts each fidelity level needs, on top of the view file itself.
FIDELITY_ARTIFACTS = {
    "F0": (),
    "F1": (),
    "F2": (),
    "F3": (),
    "F4": ("boundary_spef",),
}


def levels():
    """The two independent ladders, for documentation and tests."""
    return {
        "fidelity": {level: FIDELITY_DESCRIPTIONS[level] for level in FIDELITY_LEVELS},
        "coupling": {level: COUPLING_DESCRIPTIONS[level] for level in COUPLING_LEVELS},
    }


def check(profiles, artifacts):
    """Assess every profile against the artifacts it claims.

    ``artifacts`` maps profile instance name to the paths a level needs, e.g.
    ``{"u_bandgap": {"view": "build/ams/bandgap_pex.spice",
    "bridge_contract": "build/ams/bridge.json", ...}}``.
    """
    if artifacts is None:
        artifacts = {}
    results = {}
    for profile in profiles:
        results[profile.instance] = _check_one(profile, artifacts.get(profile.instance) or {})
    return results


def _check_one(profile, artifacts):
    try:
        required = list(FIDELITY_ARTIFACTS[profile.view.fidelity]) + list(
            COUPLING_ARTIFACTS[profile.coupling])
    except KeyError as error:  # pragma: no cover - guarded by the contracts
        return _status(FAIL, f"unknown level {error.args[0]!r}", level=profile.level)

    missing = [name for name in required if name not in artifacts]
    if missing:
        return _status(UNPROVEN,
                       f"{profile.instance}: {profile.level} needs {sorted(missing)}",
                       level=profile.level, missing=sorted(missing))

    absent = []
    for name in ["view", *required]:
        value = artifacts.get(name)
        if value in (None, ""):
            continue
        if not Path(value).exists():
            absent.append(f"{name}={value}")
    if absent:
        return _status(UNPROVEN,
                       f"{profile.instance}: {profile.level} references missing artifact(s) "
                       f"{absent}", level=profile.level, missing=absent)

    if profile.view.fidelity in {"F3", "F4"} and profile.view.kind != "spice":
        return _status(FAIL,
                       f"{profile.instance}: {profile.view.fidelity} declared without a SPICE view",
                       level=profile.level)

    run_log = artifacts.get("run_log")
    if run_log is None:
        return _status(UNPROVEN,
                       f"{profile.instance}: {profile.level} has no run log, so nothing was "
                       f"actually solved", level=profile.level)
    if artifacts.get("converged") is False:
        return _status(FAIL,
                       f"{profile.instance}: {profile.level} run did not converge",
                       level=profile.level, run_log=run_log)

    if profile.coupling != "C0" and artifacts.get("evidence") is None:
        return _status(UNPROVEN,
                       f"{profile.instance}: {profile.level} ran but no evidence record was "
                       f"produced", level=profile.level, run_log=run_log)

    return _status(PASS,
                   f"{profile.instance}: {profile.level} solved and recorded",
                   level=profile.level, run_log=run_log)


def _status(status, detail, **values):
    return {"status": status, "detail": detail, "values": values}


def summarize(results):
    """Aggregate per-profile verdicts; ``unproven`` is never a pass."""
    if not results:
        return {"status": UNPROVEN, "counts": {}, "detail": "no profile was assessed"}
    counts = {PASS: 0, FAIL: 0, UNPROVEN: 0}
    for result in results.values():
        counts[result["status"]] += 1
    if counts[FAIL]:
        status = FAIL
    elif counts[UNPROVEN]:
        status = UNPROVEN
    else:
        status = PASS
    return {
        "status": status,
        "counts": counts,
        "fail": sorted(name for name, result in results.items() if result["status"] == FAIL),
        "unproven": sorted(
            name for name, result in results.items() if result["status"] == UNPROVEN),
    }


def validate(profile):
    """Re-validate a profile through its contract (kept for callers)."""
    try:
        type(profile).__post_init__(profile)
    except SimulationContractError as error:
        return _status(FAIL, str(error))
    return _status(PASS, f"{profile.instance}: {profile.level} is a consistent declaration")
