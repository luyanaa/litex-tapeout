from pathlib import Path

import pytest

from litex_tapeout.verify.boundary import BoundaryExtractionError, extract_boundary_spef


SPEF = '''*SPEF "IEEE 1481-1998"
*DESIGN "fixture"
*DIVIDER /
*DELIMITER :
*T_UNIT 1 NS
*C_UNIT 1 PF
*R_UNIT 1 OHM
*NAME_MAP
*1 reference_net
*2 u_bg
*3 analog_port
*PORTS
analog_port O
*D_NET *1 0.25
*CONN
*I *2:vref O
*P *3 O
*CAP
1 *2:vref 0.1
2 *1:1 0.05
3 *3 0.1
*RES
1 *2:vref *1:1 3.5
2 *1:1 *3 7.0
*END
'''


def test_boundary_keeps_measured_rc_units_and_expands_real_terminal_names(tmp_path):
    source = tmp_path / "rcx.spef"
    source.write_text(SPEF, encoding="utf-8")
    report = extract_boundary_spef(source, tmp_path / "boundary.spef", {
        "reference_net": {"u_bg:vref", "analog_port"},
    })
    assert report["units"]["R"] == ["1", "OHM"]
    assert report["units"]["C"] == ["1", "PF"]
    assert report["nets"]["reference_net"]["total_capacitance"] == "0.25"
    assert "1 *2:vref *1:1 3.5" in Path(report["spef"]).read_text(encoding="utf-8")
    assert report["nets"]["reference_net"]["terminals"] == ["analog_port", "u_bg:vref"]


@pytest.mark.parametrize("corrupt, terminals", [
    (SPEF.replace("2 *1:1 *3 7.0\n", ""), {"u_bg:vref", "analog_port"}),
    (SPEF.replace("*P *3 O\n", ""), {"u_bg:vref", "analog_port"}),
    (SPEF.replace("*R_UNIT 1 OHM\n", ""), {"u_bg:vref", "analog_port"}),
    (SPEF.replace("*1 0.25", "*1 0"), {"u_bg:vref", "analog_port"}),
    (SPEF.replace("3.5", "nan"), {"u_bg:vref", "analog_port"}),
])
def test_missing_or_disconnected_boundary_evidence_is_not_a_pass(tmp_path, corrupt, terminals):
    source = tmp_path / "rcx.spef"
    source.write_text(corrupt, encoding="utf-8")
    with pytest.raises(BoundaryExtractionError, match="RCX-001"):
        extract_boundary_spef(source, tmp_path / "boundary.spef", {"reference_net": terminals})
    assert not (tmp_path / "boundary.spef").exists()
