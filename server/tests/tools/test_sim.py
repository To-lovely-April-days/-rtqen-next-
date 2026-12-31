"""流程模拟（DWSIM）：流程描述的校验、换算成 DWSIM 调用、排版、结果解析（从老系统 ProcessSimTests 翻过来的），和 process_sim 整个流程。"""
from __future__ import annotations

import base64
import copy
import io
import json
import zipfile

import httpx
import pytest

from app.tools import services, sim
from tests.tools.conftest import rtqen, text_of

BENZENE = {
    "title": "苯加氢中试", "compounds": ["Benzene", "Hydrogen", "Cyclohexane"], "package": "Peng-Robinson (PR)",
    "reactions": [{"name": "加氢", "stoich": {"Benzene": -1, "Hydrogen": -3, "Cyclohexane": 1}, "base": "Benzene", "conversion": 99}],
    "feeds": [{"id": "1", "label": "苯", "T": 25, "P": 3.0, "mass": 10, "comp": {"Benzene": 1}},
              {"id": "2", "label": "氢气", "T": 25, "P": 3.0, "mole": 0.448, "comp": {"Hydrogen": 1}}],
    "units": [{"id": "M-101", "type": "Mixer", "in": ["1", "2"], "out": ["3"]},
              {"id": "R-101", "type": "ConversionReactor", "label": "加氢反应器", "in": ["3"], "out": ["4", "5"], "T_out": 180},
              {"id": "E-101", "type": "Cooler", "in": ["4"], "out": ["6"], "T_out": 40, "dP": 0.05},
              {"id": "V-101", "type": "Vessel", "in": ["6"], "out": ["7", "8"]}],
}


def test_valid_spec_parses_and_converts_to_si():
    spec, errors = sim.parse(copy.deepcopy(BENZENE))
    assert errors == []
    plan = sim.plan(spec)
    feed = next(c for c in plan if c.tool == "dwsim_stream_add_material" and c.args["name"] == "1").args
    assert feed["temperature_K"] == pytest.approx(298.15)
    assert feed["pressure_Pa"] == pytest.approx(3.101325e6)
    assert feed["mass_flow_kg_s"] == pytest.approx(10 / 3600)
    assert next(c for c in plan if c.args.get("name") == "2").args["molar_flow_mol_s"] == pytest.approx(0.448 * 1000 / 3600)
    cooler = next(c for c in plan if c.tool == "dwsim_unitop_set" and c.args["name"] == "E-101").args["properties"]
    assert cooler["CalcMode"] == "OutletTemperature" and cooler["OutletTemperature"] == pytest.approx(313.15)
    assert cooler["DeltaP"] == pytest.approx(50000)
    reactor = next(c for c in plan if c.tool == "dwsim_unitop_set" and c.args["name"] == "R-101").args["properties"]
    assert reactor["ReactorOperationMode"] == "OutletTemperature" and reactor["OutletTemperature"] == pytest.approx(453.15)
    assert any(c.tool == "dwsim_reaction_add_conversion" and c.args["phase"] == "Mixture" and c.args["conversion"] == "99" for c in plan)
    # 能量流：反应器、冷却器各一股，接在出的一侧
    assert any(c.tool == "dwsim_unitop_connect" and c.args.get("energy_product") == "Q-R-101" for c in plan)
    assert any(c.tool == "dwsim_unitop_connect" and c.args.get("energy_product") == "Q-E-101" for c in plan)
    # 分离罐两个出口按顺序接 0（气）、1（液）
    assert any(c.tool == "dwsim_unitop_connect" and c.args.get("product_stream") == "8" and c.args["product_port"] == 1 for c in plan)


def test_problems_are_all_listed():
    spec, errors = sim.parse({
        "compounds": ["Water"], "package": "NRTL",
        "feeds": [{"id": "1", "T": 25, "P": 0.1, "comp": {"Water": 1, "Salt": 0}}],
        "units": [{"id": "H-1", "type": "Heater", "in": ["1"], "out": ["2"]},
                  {"id": "X-1", "type": "DistillationColumn", "in": ["2"], "out": ["3", "4"]},
                  {"id": "P-1", "type": "Pump", "in": ["9"], "out": ["5"], "P_out": 0.5}]})
    assert spec is None
    assert any("mass" in e and "mole" in e for e in errors)
    assert any("Salt" in e for e in errors)
    assert any("H-1" in e and "T_out" in e for e in errors)
    assert any("DistillationColumn" in e and "不支持" in e for e in errors)
    assert any("9" in e and "没有来处" in e for e in errors)


def test_loops_and_shared_streams_are_refused():
    feed = [{"id": "1", "T": 25, "P": 0.1, "mass": 1, "comp": {"Water": 1}}]
    loop = {"compounds": ["Water"], "package": "NRTL", "feeds": feed,
            "units": [{"id": "M-1", "type": "Mixer", "in": ["1", "4"], "out": ["2"]},
                      {"id": "S-1", "type": "Splitter", "in": ["2"], "out": ["3", "4"], "ratio": [0.5, 0.5]}]}
    assert any("循环" in e for e in sim.parse(loop)[1])
    shared = {"compounds": ["Water"], "package": "NRTL", "feeds": feed,
              "units": [{"id": "H-1", "type": "Heater", "in": ["1"], "out": ["2"], "T_out": 50},
                        {"id": "H-2", "type": "Heater", "in": ["1"], "out": ["3"], "T_out": 60}]}
    assert any("同时进了" in e for e in sim.parse(shared)[1])


def test_layout_places_every_object_left_to_right_without_overlap():
    spec, _ = sim.parse(copy.deepcopy(BENZENE))
    pos = sim.layout(spec)
    for name in ["1", "2", "3", "4", "5", "6", "7", "8", "M-101", "R-101", "E-101", "V-101", "Q-R-101", "Q-E-101"]:
        assert name in pos, name
    assert pos["M-101"][0] < pos["R-101"][0] < pos["E-101"][0] < pos["V-101"][0]
    assert len(set(pos.values())) == len(pos)


def test_rpc_errors_and_tool_errors_carry_dwsim_words():
    ok = services.dwsim_unwrap('{"jsonrpc":"2.0","id":1,"result":{"content":[{"type":"text","text":"{\\"flowsheet_id\\":\\"x1\\"}"}]}}')
    assert ok["flowsheet_id"] == "x1"
    with pytest.raises(services.DwsimError) as e1:
        services.dwsim_unwrap('{"jsonrpc":"2.0","id":1,"error":{"code":-32602,"message":"Missing required parameter: name"}}')
    assert "Missing required parameter" in e1.value.message and not e1.value.unavailable
    with pytest.raises(services.DwsimError) as e2:
        services.dwsim_unwrap('{"jsonrpc":"2.0","id":1,"result":{"isError":true,"content":[{"type":"text","text":"{\\"error\\":\\"There isn\'t any stream with tag \'9\'.\\"}"}]}}')
    assert "tag '9'" in e2.value.message
    with pytest.raises(services.DwsimError) as e3:
        services.dwsim_unwrap("<html>502</html>")
    assert e3.value.unavailable


def _dwxmz() -> bytes:
    xml = """<DWSIM_Simulation_Data><SimulationObjects>
      <SimulationObject><Type>DWSIM.UnitOperations.Streams.EnergyStream</Type><Name>EN-1</Name><EnergyFlow>5.894</EnergyFlow></SimulationObject>
      <SimulationObject><Type>DWSIM.Thermodynamics.Streams.MaterialStream</Type><Name>MAT-1</Name></SimulationObject>
    </SimulationObjects><GraphicObjects>
      <GraphicObject><Name>EN-1</Name><Tag>Q-R-101</Tag></GraphicObject><GraphicObject><Name>MAT-1</Name><Tag>1</Tag></GraphicObject>
    </GraphicObjects></DWSIM_Simulation_Data>"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("abc.xml", xml)
    return buf.getvalue()


def test_energy_flows_come_from_the_saved_file():
    flows = sim.energy_flows(_dwxmz())
    assert flows == {"Q-R-101": pytest.approx(5.894)}
    assert sim.energy_flows(b"not a zip") == {}


# ── process_sim 整个流程（假的 DWSIM）────────────────

class FakeDwsim:
    def __init__(self, tmp_path, *, solve_ok: bool = True) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.tmp_path = tmp_path
        self.solve_ok = solve_ok
        self.tokens: list[str | None] = []

    def _tool(self, name: str, args: dict):
        if name == "dwsim_flowsheet_create":
            return {"flowsheet_id": "fs1"}
        if name == "dwsim_flowsheet_check":
            return {"blockers": 0, "findings": []}
        if name == "dwsim_solve_run":
            if self.solve_ok:
                return {"ok": True, "findings": [{"severity": "info", "object": "V-101", "message": "液相很少"}]}
            return {"ok": False, "errors": ["Flash did not converge"], "objects": [{"name": "V-101", "error": "PT flash failed"}]}
        if name == "dwsim_stream_get_results":
            vapor = 1.0 if args["name"] in ("2", "7") else 0.0
            return {"temperature_K": 313.15, "pressure_Pa": 3.051325e6, "mass_flow_kg_s": 10.9 / 3600, "molar_flow_mol_s": 0.127 / 3.6,
                    "phases": [{"name": "Mixture", "compounds": {"Cyclohexane": {"mole_fraction": 0.97, "mass_fraction": 0.985},
                                                                 "Benzene": {"mole_fraction": 0.03, "mass_fraction": 0.015}}},
                               {"name": "Vapor", "fraction": vapor}]}
        if name == "dwsim_flowsheet_save":
            with open(args["filepath"], "wb") as fh:
                fh.write(_dwxmz())
            return {"ok": True}
        if name == "dwsim_unitop_get_results":
            return {"properties": {"Calculation Mode": {"value": "OutletTemperature", "units": ""},
                                   "Outlet Temperature": {"value": "453.15", "units": "K"}}}
        if name == "dwsim_graphic_screenshot":
            return {"base64_png": base64.b64encode(b"\x89PNG-shot").decode()}
        return {"ok": True}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "dwsim" and request.url.path == "/mcp"
        assert request.headers.get("content-length") == str(len(request.content))
        self.tokens.append(request.headers.get("x-mcp-token"))
        body = json.loads(request.content)
        assert body["method"] == "tools/call"
        name, args = body["params"]["name"], body["params"]["arguments"]
        self.calls.append((name, args))
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                         "result": {"content": [{"type": "text", "text": json.dumps(self._tool(name, args))}]}})


def test_process_sim_builds_solves_and_shows_the_flowsheet(run_tool, make_user, services_http, attachments, set_config, tmp_path, monkeypatch):
    monkeypatch.setenv("DWSIM_TOKEN", "s3cret")
    set_config("assistant.dwsim_files_dir", str(tmp_path))
    dwsim = FakeDwsim(tmp_path)
    services_http(dwsim)
    r = run_tool(make_user(), "process_sim", copy.deepcopy(BENZENE))
    assert not r.is_error, text_of(r)
    names = [n for n, _ in dwsim.calls]
    assert names[0] == "dwsim_flowsheet_create" and names[-1] == "dwsim_flowsheet_close"          # 算完就关
    assert names.index("dwsim_solve_run") > names.index("dwsim_flowsheet_check") > names.index("dwsim_unitop_set")
    assert all(a.get("flowsheet_id") == "fs1" for n, a in dwsim.calls[1:])
    assert set(dwsim.tokens) == {"s3cret"}                                                        # 口令放在请求头里
    block, card = rtqen(r)["cards"]
    assert block["kind"] == "block" and block["block"] == "pfd" and block["note"] == "DWSIM 计算 · 物性方法 Peng-Robinson (PR)"
    assert [u["type"] for u in block["data"]["units"]] == ["mixer", "reactor", "cooler", "separator"]
    assert block["data"]["streams"][0]["T"] == "40 ℃" and block["data"]["streams"][0]["unit"] == "kg/h"
    assert card["kind"] == "sim" and card["title"] == "苯加氢中试" and len(card["streams"]) == 8 and len(card["units"]) == 4
    assert card["streams"][0] == {"id": "1", "label": "苯", "from": None, "to": "M-101", "T": 40.0, "P": 2.95, "mass": 10.9,
                                  "mole": 0.127, "vf": 0.0, "comp": {"Cyclohexane": 0.97, "Benzene": 0.03}}
    reactor = next(u for u in card["units"] if u["id"] == "R-101")
    assert reactor["duty"] == 5.894 and reactor["dutyKind"] == "撤热" and reactor["typeName"] == "转化反应器"
    assert reactor["props"] == [{"name": "Outlet Temperature", "value": "453.1", "units": "K"}]       # 「Calculation Mode」那一行不要
    assert card["notes"] == "V-101：液相很少"
    # DWSIM 文件和它自己画的图存成这条对话做出来的文件
    assert card["fileUrl"].startswith("/api/chat/made-files/") and card["imageUrl"].startswith("/api/chat/made-files/")
    assert sorted(m.name for m, _, _ in attachments.made) == ["苯加氢中试.dwxmz", "苯加氢中试.png"]
    assert "流程模拟「苯加氢中试」已收敛" in text_of(r) and "R-101（转化反应器，加氢反应器）：撤热 5.894 kW" in text_of(r)
    assert 5.894 in rtqen(r)["computed"] and 40.0 in rtqen(r)["computed"]
    assert list(tmp_path.iterdir()) == []                                                         # 共用目录里的临时文件删掉了


def test_bad_description_and_no_convergence_go_back_to_the_assistant(run_tool, make_user, services_http, attachments, tmp_path):
    user = make_user()
    dwsim = FakeDwsim(tmp_path, solve_ok=False)
    services_http(dwsim)
    bad = run_tool(user, "process_sim", {"compounds": ["Water"], "package": "NRTL", "feeds": [], "units": []})
    assert bad.is_error and "流程描述有问题" in text_of(bad) and "feeds 至少要有一股进料" in text_of(bad) and dwsim.calls == []
    r = run_tool(user, "process_sim", copy.deepcopy(BENZENE))
    assert r.is_error and "DWSIM 没算出来：没算收敛：Flash did not converge；V-101：PT flash failed" in text_of(r)
    assert dwsim.calls[-1][0] == "dwsim_flowsheet_close"
    third = run_tool(user, "process_sim", {"compounds": ["Water"], "package": "NRTL", "feeds": [], "units": []})
    assert "已经改了 3 次还没算出来，不要再试了" in text_of(third)


def test_dwsim_down_says_so(run_tool, make_user, services_http):
    def down(request):
        raise httpx.ConnectError("refused")

    services_http(down)
    r = run_tool(make_user(), "process_sim", copy.deepcopy(BENZENE))
    assert r.is_error and "流程模拟服务连不上" in text_of(r) and "用估算回答并说明没能模拟" in text_of(r)
