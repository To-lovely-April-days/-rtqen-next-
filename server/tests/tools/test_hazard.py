"""国家目录（自带数据）和查找规则（从老系统 HazardTests 翻过来的），以及 hazard_lookup / chemical_info 两个工具。"""
from __future__ import annotations

import json

import httpx
import pytest

from app.tools import hazard
from tests.tools.conftest import rtqen, text_of


def _raw(name: str) -> list[dict]:
    return json.loads((hazard.DATA_DIR / f"{name}.json").read_text(encoding="utf-8"))["items"]


def test_built_in_data_is_complete():
    processes = _raw("processes")
    assert len(processes) == 18
    h = next(x for x in processes if x["name"] == "加氢工艺")
    assert "氢气紧急切断系统" in h["requirements"] and "循环氢压缩机停机报警和联锁" in h["requirements"]
    chemicals = _raw("chemicals")
    assert len({x["seq"] for x in chemicals if not x["sub"]}) == 2828
    methanol = next(x for x in chemicals if x["name"] == "甲醇")
    assert methanol["cas"] == "67-56-1" and "易燃液体，类别2" in methanol["classes"]
    assert next(x for x in chemicals if x["seq"] == 1674 and not x["sub"])["name"] == "柴油"
    precursors = _raw("precursors")
    assert sum(1 for x in precursors if x["list"] == "yzb") == 74
    assert sum(1 for x in precursors if x["list"] == "yzd") == 38
    cat = hazard.builtin()
    assert len(cat.processes) == 18 and len(cat.chemicals) == len(chemicals) and len(cat.controlled) == 112


@pytest.mark.parametrize("query,expected", [
    ("催化加氢", "加氢工艺"), ("硝基苯加氢制苯胺", "加氢工艺"), ("乙烯聚合", "聚合工艺"), ("对甲苯磺化", "磺化工艺"),
    ("重氮化反应", "重氮化工艺"), ("蒽醌法生产过氧化氢", "过氧化工艺"), ("苯加氢生成环己烷", "加氢工艺")])
def test_processes_match_by_name_or_typical(query, expected):
    assert hazard.match_processes(query, hazard.builtin().processes)[0].name == expected


def test_unrelated_process_matches_nothing():
    assert hazard.match_processes("蒸馏提纯", hazard.builtin().processes) == []


@pytest.mark.parametrize("query,expected", [
    ("氢气", "氢"), ("1333-74-0", "氢"), ("甲醇", "甲醇"), ("木精", "甲醇"), ("methanol", "甲醇"), ("液氨", "氨"),
    ("氧气", "氧[压缩的或液化的]")])
def test_chemicals_match_by_name_alias_cas_english(query, expected):
    rows = hazard.find_chemical(query, hazard.builtin().chemicals)
    assert next(r for r in rows if not r.sub).name == expected


def test_unknown_chemical_is_not_guessed():
    assert hazard.find_chemical("雷尼镍", hazard.builtin().chemicals) == []
    assert hazard.find_chemical("水", hazard.builtin().chemicals) == []


def test_generic_entry_does_not_drag_in_all_sub_items():
    assert len(hazard.find_chemical("醇酸树脂涂料", hazard.builtin().chemicals)) <= 3


def test_keywords_cover_the_common_ways_of_saying_it():
    assert hazard.keywords("裂解（裂化）工艺") == ["裂解", "裂化"]
    assert "光气" in hazard.keywords("光气及光气化工艺")
    assert "氢化" in hazard.keywords("加氢工艺")
    assert hazard.norm("氧 [压缩的 或液化的]") == "氧" and hazard.norm("ＡＢＣ（无水）") == "abc"


# ── hazard_lookup ────────────────────────────────────

def test_hazard_lookup_quotes_the_catalogue_and_shows_a_card(run_tool, make_user):
    r = run_tool(make_user(), "hazard_lookup", {"process": "硝基苯加氢制苯胺", "chemicals": ["氢气", "甲醇", "雷尼镍", "硝酸"]})
    assert not r.is_error
    text = text_of(r)
    assert "[1] 来自《" in text and "加氢工艺（反应类型：" in text and "安全控制的基本要求：" in text and "氢气紧急切断系统" in text
    assert "「雷尼镍」：《危险化学品目录（2015版）》里没有这个名称或 CAS 号" in text and "没列入不等于没有危险" in text
    assert "另列入：易制爆（名录 1.1）" in text                                 # 硝酸
    assert text.rstrip().endswith("查不到写「待确认」。")
    card = rtqen(r)["cards"][0]
    assert card["kind"] == "hazard" and [p["name"] for p in card["processes"]] == ["加氢工艺"]
    proc = card["processes"][0]
    assert proc["n"] == 1 and proc["no"] >= 1 and proc["edited"] is False and "氢气紧急切断系统" in proc["requirements"]
    assert set(proc) == {"n", "no", "name", "reactionType", "monitorUnits", "params", "requirements", "controls", "hazards", "typical", "source", "edited"}
    by_query = {c["query"]: c for c in card["chemicals"]}
    assert by_query["氢气"]["found"] and by_query["氢气"]["name"] == "氢" and by_query["氢气"]["cas"] == "1333-74-0" and by_query["氢气"]["listed"]
    assert "易燃液体，类别2" in by_query["甲醇"]["classes"] and by_query["甲醇"]["toxic"] is False
    assert by_query["雷尼镍"] == {"query": "雷尼镍", "found": False, "suggest": []}
    assert by_query["硝酸"]["controlled"] == ["易制爆（名录 1.1）"]
    # 查到的原文进参考资料，可以引用
    sources = rtqen(r)["sources"]
    assert [s["kind"] for s in sources] == ["reg"] * 4 and sources[0]["title"] == "重点监管危险化工工艺 · 加氢工艺"
    assert rtqen(r)["step"]["result"] == "1 类工艺 · 3/4 种介质"


def test_hazard_lookup_says_when_the_process_is_not_listed_and_needs_something_to_look_up(run_tool, make_user):
    r = run_tool(make_user(), "hazard_lookup", {"process": "蒸馏提纯"})
    assert "在重点监管危险化工工艺目录（18 类）里没有对得上的" in text_of(r) and "光气及光气化工艺" in text_of(r)
    assert rtqen(r)["cards"][0]["processes"] == []
    assert "至少一样" in text_of(run_tool(make_user(), "hazard_lookup", {}))


def test_catalogue_can_come_from_another_source(run_tool, make_user):
    edited = hazard.Catalog([hazard.Process(4, "加氢工艺", requirements="后台改过的要求", source="公司修订", edited=True)], [], [])
    hazard.install_source(lambda db: edited)
    card = rtqen(run_tool(make_user(), "hazard_lookup", {"process": "催化加氢"}))["cards"][0]
    assert card["processes"][0]["edited"] is True and card["processes"][0]["requirements"] == "后台改过的要求"


# ── chemical_info（假的 PubChem）────────────────────

def _pubchem(request: httpx.Request) -> httpx.Response:
    assert request.headers["host"] == "pubchem.ncbi.nlm.nih.gov"
    path, query = request.url.path, request.url.query.decode()
    if "/compound/name/" in path:
        if "unobtainium" in path:
            return httpx.Response(404, json={"Fault": {"Code": "PUGREST.NotFound"}})
        return httpx.Response(200, json={"IdentifierList": {"CID": [887]}})
    if path.endswith("/property/Title,MolecularFormula,MolecularWeight,IUPACName/JSON"):
        return httpx.Response(200, json={"PropertyTable": {"Properties": [
            {"CID": 887, "Title": "Methanol", "MolecularFormula": "CH4O", "MolecularWeight": "32.042", "IUPACName": "methanol"}]}})
    if path.endswith("/synonyms/JSON"):
        return httpx.Response(200, json={"InformationList": {"Information": [{"Synonym": ["methanol", "wood alcohol", "67-56-1"]}]}})
    if "/pug_view/" in path:
        if "Boiling" in query:
            return httpx.Response(200, json={"Record": {"Section": [{"Information": [
                {"Value": {"StringWithMarkup": [{"String": "64.7 °C"}]}}, {"Value": {"Number": [148.5], "Unit": "°F"}}]}]}})
        if "GHS" in query:
            return httpx.Response(200, json={"Record": {"Section": [{"Information": [
                {"Value": {"StringWithMarkup": [{"String": "H225: Highly Flammable liquid and vapor [Danger Flammable liquids]",
                                                 "Markup": [{"Type": "Icon", "Extra": "Flammable"}]},
                                                {"String": "H301: Toxic if swallowed [Danger Acute toxicity, oral]"}]}}]}]}})
        return httpx.Response(404, json={})
    return httpx.Response(500)


def test_chemical_info_reads_pubchem_and_checks_the_local_catalogue(run_tool, make_user, public_http):
    public_http(_pubchem)
    r = run_tool(make_user(), "chemical_info", {"name": "methanol"})
    assert not r.is_error, text_of(r)
    text = text_of(r)
    assert text.startswith("[1] 来自 PubChem 公开数据库（https://pubchem.ncbi.nlm.nih.gov/compound/887）：")
    assert "CAS 67-56-1" in text and "分子式 CH4O，分子量 32.042" in text and "沸点：64.7 °C；148.5 °F" in text
    assert "GHS 危险性：H225: Highly Flammable liquid and vapor；H301: Toxic if swallowed" in text
    assert "列入本地《危险化学品目录》" in text
    card = rtqen(r)["cards"][0]
    assert card == {"kind": "chem", "n": 1, "title": "Methanol", "cid": 887, "cas": "67-56-1", "formula": "CH4O", "weight": "32.042",
                    "props": {"沸点": ["64.7 °C", "148.5 °F"]}, "hazards": ["H225: Highly Flammable liquid and vapor", "H301: Toxic if swallowed"],
                    "pictograms": ["Flammable"], "hazchem": True, "url": "https://pubchem.ncbi.nlm.nih.gov/compound/887"}
    assert rtqen(r)["sources"][0]["kind"] == "web" and rtqen(r)["step"]["result"] == "67-56-1"


def test_chemical_info_unknown_name_and_network_trouble(run_tool, make_user, public_http):
    public_http(_pubchem)
    missing = run_tool(make_user(), "chemical_info", {"name": "unobtainium"})
    assert "PubChem 里没查到「unobtainium」" in text_of(missing) and rtqen(missing)["step"]["empty"]

    def down(request):
        raise httpx.ConnectError("no route")

    public_http(down)
    r = run_tool(make_user(), "chemical_info", {"name": "methanol"})
    assert r.is_error and "PubChem 这次没连上" in text_of(r)


def test_public_lookups_refuse_addresses_that_resolve_inside(run_tool, make_user):
    from app.tools import outbound

    hits: list[str] = []
    outbound.set_fetcher(outbound.WebFetcher(transport=httpx.MockTransport(lambda req: hits.append(str(req.url)) or httpx.Response(200, json={})),
                                             resolver=lambda host, port: ["10.0.0.8"]))       # 域名被指到了内网
    r = run_tool(make_user(), "chemical_info", {"name": "methanol"})
    assert r.is_error and hits == []


def test_catalogue_in_the_database_is_used_and_follows_admin_edits(run_tool, make_user, db):
    """危化品那一块装了、库里有目录时用库里的；后台改了条目，这边跟着变（那一块没装就跳过）。"""
    hz = pytest.importorskip("app.modules.hazard.service")
    from sqlalchemy import select

    from app.modules.hazard.models import HazardProcess

    hz.ensure_loaded(db)
    db.commit()
    user = make_user()
    first = rtqen(run_tool(user, "hazard_lookup", {"process": "催化加氢", "chemicals": ["甲醇", "硝酸"]}))["cards"][0]
    assert first["processes"][0]["name"] == "加氢工艺" and first["processes"][0]["edited"] is False
    assert first["chemicals"][0]["cas"] == "67-56-1" and first["chemicals"][1]["controlled"] == ["易制爆（名录 1.1）"]
    assert hazard.catalog(db) is not hazard.builtin()                       # 用的是库里的那份

    row = db.scalar(select(HazardProcess).where(HazardProcess.name == "加氢工艺"))
    row.requirements = "公司补充：氢气紧急切断阀要做 SIL2 认证"
    row.updated_by_id = user.id
    db.commit()
    hz._changed()                                                            # 那一块改完会这样通知（后台保存时它自己调）
    registry_user = make_user()
    again = rtqen(run_tool(registry_user, "hazard_lookup", {"process": "催化加氢"}))["cards"][0]
    assert again["processes"][0]["edited"] is True and "SIL2" in again["processes"][0]["requirements"]


def test_chemical_info_hides_internal_information(run_tool, make_user, public_http):
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(404, json={})

    public_http(handler)
    r = run_tool(make_user(), "chemical_info", {"name": "P-2025-001 120万元 methanol"})
    assert "没查到「某项目 某金额 methanol」" in text_of(r)
    assert sent and not any("2025" in p or "120" in p for p in sent)
