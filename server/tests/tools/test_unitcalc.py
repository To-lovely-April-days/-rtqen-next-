"""计算和单位换算（老系统 UnitCalcTests 搬过来，再补几条）。"""
from __future__ import annotations

import pytest

from app.tools import unitcalc
from app.tools.unitcalc import CalcError


@pytest.mark.parametrize("expr, expected", [
    ("1+2*3", 7),
    ("(1+2)*3", 9),
    ("2^3^2", 512),
    ("-3+5", 2),
    ("sqrt(16)+round(2.345, 2)", 6.35),
    ("3.14*0.25^2/4", 0.0490625),
    ("（2+3）×4", 20),
    ("2**10", 1024),
    ("max(1, 5, 3) - min(4, 2)", 3),
    ("1.5e3 / 3", 500),
    ("ln(e) + log10(1000)", 4),
    ("round(2.5)", 3),          # 逢五远离零，不是银行家舍入
    ("round(-0.5)", -1),
    ("abs(-2) * pi", 6.2831853),
])
def test_evaluates(expr, expected):
    assert unitcalc.evaluate(expr) == pytest.approx(expected, abs=1e-6)


@pytest.mark.parametrize("expr", ["2+rm -rf", "", "1/0", "(1+2", "foo(1)", "x", "1 2", "sqrt(-1)", "__import__('os')",
                                  "10^10^10"])
def test_rejects_garbage(expr):
    with pytest.raises(CalcError):
        unitcalc.evaluate(expr)


@pytest.mark.parametrize("value, src, dst, expected", [
    (3, "mbar", "Pa", 300),
    (2, "MPa", "bar", 20),
    (1, "atm", "kPa", 101.325),
    (50, "℃", "K", 323.15),
    (212, "°F", "C", 100),
    (20, "L/h", "m3/h", 0.02),
    (1, "m3/h", "L/min", 16.6666667),
    (100, "cP", "Pa·s", 0.1),
    (1, "kgf/cm2", "MPa", 0.0980665),
    (1, "兆帕", "巴", 10),
    (36, "kg/h", "g/s", 10),
    (1, "kWh", "kJ", 3600),
])
def test_converts(value, src, dst, expected):
    assert unitcalc.convert(value, src, dst) == pytest.approx(expected, abs=1e-5)


@pytest.mark.parametrize("src, dst", [("MPa", "L"), ("℃", "MPa"), ("MPa", "furlong"), ("L/kg", "m3/h")])
def test_refuses_mixed_dimensions_and_unknown_units(src, dst):
    with pytest.raises(CalcError):
        unitcalc.convert(1, src, dst)


@pytest.mark.parametrize("value, text", [
    (0, "0"), (20.0, "20"), (0.1 + 0.2, "0.3"), (16.666666666, "16.66666667"), (1.5e9, "1.5E+9"),
    (1e-7, "1E-7"), (-2.50, "-2.5"), (123456789.123, "123456789.123"),
])
def test_formats_numbers_for_people(value, text):
    assert unitcalc.fmt(value) == text


def test_tools_return_what_the_old_ones_did(run_tool, make_user):
    from tests.tools.conftest import rtqen, text_of

    user = make_user()
    r = run_tool(user, "convert_unit", {"value": 3, "from": "mbar", "to": "Pa"})
    assert text_of(r) == "3 mbar = 300 Pa"
    assert rtqen(r)["step"]["detail"] == "3 mbar → Pa" and rtqen(r)["step"]["result"] == "= 300 Pa"
    # 数字写成了字符串也认
    assert text_of(run_tool(user, "convert_unit", {"value": "2", "from": "MPa", "to": "bar"})) == "2 MPa = 20 bar"
    bad = run_tool(user, "convert_unit", {"value": 1, "from": "MPa", "to": "L"})
    assert bad.is_error and "不是同一类量" in text_of(bad)
    assert run_tool(user, "convert_unit", {"value": 1, "from": "MPa"}).is_error
