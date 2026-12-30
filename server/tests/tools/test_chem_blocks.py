"""化工核对和卡片核对（老系统 ChemMathTests / HazardTests / BlockCheckTests 搬过来）。"""
from __future__ import annotations

import pytest

from app.tools import blocks, chem


@pytest.mark.parametrize("formula, hill, mass", [
    ("H2O", "H2O", 18.015),
    ("H2SO4", "H2O4S", 98.072),
    ("Ca(OH)2", "CaH2O2", 74.092),
    ("CuSO4·5H2O", "CuH10O9S", 249.67),
    ("C₆H₁₂O₆", "C6H12O6", 180.156),
    ("SO4^2-", "O4S", 96.056),
])
def test_formulas_are_split_into_elements(formula, hill, mass):
    c = chem.parse_formula(formula)
    assert c is not None
    assert chem.hill(c) == hill
    assert chem.mass(c) == pytest.approx(mass, abs=0.05)


@pytest.mark.parametrize("formula", ["Q235", "h2o", "Ca(OH", ""])
def test_bad_formulas_are_rejected(formula):
    assert chem.parse_formula(formula) is None


@pytest.mark.parametrize("smiles, formula, weight", [
    ("CCO", "C2H6O", 46.07),                         # 乙醇
    ("c1ccccc1", "C6H6", 78.11),                     # 苯
    ("CC(=O)Oc1ccccc1C(=O)O", "C9H8O4", 180.16),     # 阿司匹林
    ("c1ccncc1", "C5H5N", 79.10),                    # 吡啶
    ("c1ccsc1", "C4H4S", 84.14),                     # 噻吩
    ("c1cc[nH]c1", "C4H5N", 67.09),                  # 吡咯
    ("[Na+].[Cl-]", "ClNa", 58.44),
    ("C1CCCCC1", "C6H12", 84.16),                    # 环己烷
    ("OS(=O)(=O)O", "H2O4S", 98.07),                 # 硫酸
    ("C#N", "CHN", 27.03),
    ("ClC(Cl)Cl", "CHCl3", 119.37),
])
def test_smiles_give_formula_and_weight(smiles, formula, weight):
    r = chem.from_smiles(smiles)
    assert r.formula == formula
    assert r.weight == pytest.approx(weight, abs=0.05)


@pytest.mark.parametrize("smiles", ["C1CCC", "CC(C", "CC)C", "CXC"])
def test_broken_smiles_say_what_is_wrong(smiles):
    with pytest.raises(chem.ChemError):
        chem.from_smiles(smiles)


def test_balanced_reaction_has_no_difference():
    diff, err = chem.balance([chem.Species(1, "N2"), chem.Species(3, "H2")], [chem.Species(2, "NH3")])
    assert err is None and diff == {}


def test_unbalanced_reaction_names_the_element():
    diff, _ = chem.balance([chem.Species(1, "N2"), chem.Species(1, "H2")], [chem.Species(2, "NH3")])
    assert diff == {"H": -4}


def test_mass_balance_checks_each_unit_and_the_whole():
    streams = [chem.Stream("1", None, "R-101", 1000), chem.Stream("2", "R-101", "T-101", 1000),
               chem.Stream("3", "T-101", None, 600), chem.Stream("4", "T-101", None, 380)]
    units, overall = chem.mass_balance(streams)
    assert next(u for u in units if u.unit == "R-101").ok
    assert not next(u for u in units if u.unit == "T-101").ok
    assert overall is not None and not overall.ok


@pytest.mark.parametrize("mtsr, mtt, td24, expected", [
    (150, 250, 300, 1), (150, 300, 250, 2), (260, 250, 300, 3), (320, 250, 300, 4), (373, 250, 210, 5), (220, 250, 210, 5),
])
def test_stoessel_classes(mtsr, mtt, td24, expected):
    assert chem.stoessel_class(mtsr, mtt, td24) == expected


def test_show_block_writes_computed_values_and_reports_problems():
    mol = {"smiles": "CCO"}
    checks: list[str] = []
    blocks.chem_checks("molecule", mol, checks)
    assert mol["formula"] == "C2H6O" and mol["weight"] == 46.07 and checks == []

    rx = {"reactants": [{"coef": 1, "formula": "CH4"}, {"coef": 1, "formula": "O2"}],
          "products": [{"coef": 1, "formula": "CO2"}, {"coef": 2, "formula": "H2O"}]}
    blocks.chem_checks("reaction", rx, checks)
    assert rx["balance"]["ok"] is False
    assert any("O" in c for c in checks)

    bad = {"smiles": "C1CC"}
    blocks.chem_checks("molecule", bad, checks := [])
    assert "error" in bad and checks


def test_thermal_block_is_computed_by_the_system():
    d = {"dH": -250, "conc": 2, "density": 0.79, "cp": 2.5, "Tp": 120, "TD24": 210, "MTT": 250, "accumulation": 20}
    checks: list[str] = []
    blocks.chem_checks("thermal", d, checks)
    c = d["computed"]
    assert c["dTad"] == pytest.approx(253.2, abs=0.05)
    assert c["batch"]["class"] == 5
    assert c["semi"]["mtsr"] == pytest.approx(170.6, abs=0.05)
    assert c["semi"]["class"] == 2
    assert checks == []

    no_td = {"q": 500, "cp": 2, "Tp": 80, "MTT": 120}
    blocks.chem_checks("thermal", no_td, checks)
    assert no_td["computed"]["batch"]["mtsr"] == 330
    assert no_td["computed"]["batch"]["class"] is None
    assert any("TD24" in x for x in checks)

    missing = {"Tp": 80}
    blocks.chem_checks("thermal", missing, checks := [])
    assert "error" in missing["computed"] and checks


def test_pfd_mass_balance_is_written_back():
    d = {"streams": [{"id": "1", "to": "R-101", "flow": 1000, "unit": "kg/h"},
                     {"id": "2", "from": "R-101", "flow": "900 kg/h", "unit": "kg/h"}]}
    checks: list[str] = []
    blocks.chem_checks("pfd", d, checks)
    assert d["balance"]["flowUnit"] == "kg/h"
    assert [i["ok"] for i in d["balance"]["items"]] == [False, False]
    assert any("R-101 物料不平：进 1000，出 900" in c for c in checks)

    mixed = {"streams": [{"id": "1", "to": "R", "flow": 1, "unit": "kg/h"}, {"id": "2", "from": "R", "flow": 1, "unit": "t/h"}]}
    blocks.chem_checks("pfd", mixed, checks := [])
    assert "note" in mixed["balance"] and checks == []


def test_pid_checks_find_loose_ends_and_missing_safety_controls():
    d = {
        "process": "硝化",
        "equipment": [{"tag": "R-101", "type": "reactor", "label": "硝化釜"}, {"tag": "P-101", "type": "pump", "label": "进料泵"}],
        "lines": [
            {"id": "P-1001", "from": "P-101", "to": "R-101", "valves": [{"type": "control", "tag": "FV-101"}]},
            {"id": "CWS-1", "from": "", "to": "R-101", "utility": True, "valves": [{"type": "gate", "tag": "V-1"}]},
        ],
        "instruments": [{"tag": "TIC-101", "on": "R-101", "signal_to": "TV-999"}, {"tag": "PI-1", "on": "R-999"}],
    }
    checks: list[str] = []
    blocks.pid_checks(d, checks)
    text = "\n".join(checks)
    assert "FV-101 是调节阀 / 切断阀" in text
    assert "TIC-101 是控制仪表" in text
    assert "PI-1（on R-999）" in text
    assert "这是硝化工艺" in text
    for need in ("反应温度报警", "进料流量控制", "进料紧急切断阀", "紧急冷却或淬灭", "反应器安全泄放"):
        assert need in text

    good = {
        "process": "硝化",
        "equipment": [{"tag": "R-101", "type": "reactor", "label": "硝化釜"}, {"tag": "M-101", "type": "mixer", "label": "淬灭混合器"}],
        "lines": [
            {"id": "P-1001", "to": "R-101", "valves": [{"type": "control", "tag": "FV-101"}, {"type": "on-off", "tag": "XV-101"}]},
            {"id": "P-1002", "from": "R-101", "to": "", "label": "去火炬", "valves": [{"type": "safety", "tag": "PSV-101"}]},
        ],
        "instruments": [{"tag": "TZA-101", "on": "R-101", "signal_to": "XV-101"},
                        {"tag": "FIC-101", "on": "P-1001", "signal_to": "FV-101"}],
        "interlocks": [{"tag": "I-1", "causes": ["TZA-101"], "effects": ["XV-101"]}],
    }
    blocks.pid_checks(good, checks := [])
    assert checks == []

    dup = {"equipment": [{"tag": "R-101"}, {"tag": "r-101"}]}
    blocks.pid_checks(dup, checks := [])
    assert checks == ["位号重复：R-101"]


@pytest.mark.parametrize("quote, source, ok", [
    ("内压容器液压试验压力的最低值按下式确定", "4.6.2.2 液压试验\n内压容器液压试验压力的最低值，按下式确定：", True),
    ("设备到达需方现场后 30 日内由需方组织验收", "第 8.2 条 设备到达需方现场后30日内，由需方组织验收；", True),
    ("设备到达后 15 日内验收", "设备到达需方现场后30日内，由需方组织验收", False),
    ("", "任何内容", False),
])
def test_quotes_must_appear_in_the_source(quote, source, ok):
    assert blocks.quote_match(quote, source) is ok


def test_formula_is_recomputed():
    d = {"result": {"expr": "1.25×16×1.0", "value": "20.0 MPa"}}
    checks: list[str] = []
    assert blocks.check_formula(d, checks) == 20
    assert d["result"]["checked"] is True and d["result"]["computed"] == "20" and checks == []

    wrong = {"result": {"expr": "1.25*16", "value": "25 MPa"}}
    blocks.check_formula(wrong, checks)
    assert wrong["result"]["checked"] is False
    assert checks == ["计算结果写的是 25 MPa，按式子算是 20"]

    unparsable = {"result": {"expr": "P × D / 2", "value": "3"}}
    assert blocks.check_formula(unparsable, checks := []) is None
    assert unparsable["result"]["checked"] is None and checks == []


def test_same_content_needs_half_overlap():
    assert blocks.same_content({"a", "b", "c", "d"}, {"a", "b", "x", "y"})
    assert not blocks.same_content({"a", "b", "c", "d"}, {"a", "x", "y", "z"})
    assert blocks.same_content(None, {"a"}) and blocks.same_content({"a"}, set())
