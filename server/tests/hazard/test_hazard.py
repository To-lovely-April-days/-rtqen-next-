"""国家目录：自带数据齐不齐（从老系统 HazardTests 翻来的那一条）、放进库里、后台查看和修改、恢复原文。
查找规则（工艺 / 化学品对得上哪一条）在工具那块，测试也在那边。"""
from __future__ import annotations

import pytest

from app.modules.hazard import service


def test_built_in_data_is_complete():
    p = service.builtin("processes")["items"]
    assert len(p) == 18
    (h,) = [x for x in p if x["name"] == "加氢工艺"]
    assert "氢气紧急切断系统" in h["requirements"] and "循环氢压缩机停机报警和联锁" in h["requirements"]
    c = service.builtin("chemicals")["items"]
    assert len({x["seq"] for x in c if not x["sub"]}) == 2828
    (methanol,) = [x for x in c if x["name"] == "甲醇"]
    assert methanol["cas"] == "67-56-1" and "易燃液体，类别2" in methanol["classes"]
    (diesel,) = [x for x in c if x["seq"] == 1674 and not x["sub"]]
    assert diesel["name"] == "柴油"
    pre = service.builtin("precursors")["items"]
    assert len([x for x in pre if x["list"] == "yzb"]) == 74 and len([x for x in pre if x["list"] == "yzd"]) == 38
    assert service.DATA_DIR.joinpath("chemicals.json").is_file()


@pytest.mark.parametrize("s,ok", [("67-56-1", True), (" 7697-37-2 ", True), ("1333-74-0", True), ("67561", False),
                                  ("6-56-1", False), ("甲醇", False), ("", False)])
def test_cas_format(s, ok):
    assert service.is_cas(s) is ok


@pytest.fixture()
def manager(auth_client):
    return auth_client(permissions=["template.manage"])


def test_needs_template_manage(auth_client, db):
    from app.modules.hazard.models import HazardChemical

    c = auth_client(role="presales")
    for path in ("meta", "processes", "chemicals", "controlled"):
        assert c.get(f"/api/hazard-data/{path}").status_code == 403
    assert db.query(HazardChemical).count() == 0          # 没权限的人来问，不会顺手把几千条放进库


def test_catalogue_is_loaded_and_listed(manager, db):
    from app.modules.hazard.models import HazardChemical

    m = manager.get("/api/hazard-data/meta").json()
    assert (m["processes"], m["chemicals"], m["explosive"], m["drug"], m["edited"]) == (18, 2828, 74, 38, 0)
    assert m["toxic"] > 100 and len(m["sources"]) == 4 and m["sources"][2] == "易制爆危险化学品名录（2017年版）：公安部"
    total = db.query(HazardChemical).count()
    service.ensure_data(db)                                # 再放一次不会多
    assert db.query(HazardChemical).count() == total > 2828

    procs = manager.get("/api/hazard-data/processes").json()
    assert [p["no"] for p in procs] == list(range(1, 19)) and procs[0]["name"] == "光气及光气化工艺"
    assert set(procs[0]) == {"id", "no", "name", "reactionType", "monitorUnits", "intro", "hazards", "typical", "params",
                             "requirements", "controls", "source", "updatedAt", "edited"}
    assert procs[0]["edited"] is False and procs[0]["source"] == "重点监管危险化工工艺目录（2013年完整版）"

    ctl = manager.get("/api/hazard-data/controlled").json()
    assert len(ctl) == 112 and ctl[0]["list"] == "yzb" and ctl[-1]["list"] == "yzd"
    assert set(ctl[0]) == {"id", "list", "no", "name", "cas", "category"}
    assert [c["category"] for c in ctl if c["list"] == "yzd"] == sorted(c["category"] for c in ctl if c["list"] == "yzd")


def test_chemical_search_and_paging(manager):
    page = manager.get("/api/hazard-data/chemicals").json()
    assert page["page"] == 1 and page["size"] == 50 and len(page["items"]) == 50 and page["total"] > 2828
    assert page["items"][0]["seq"] == 1 and page["items"][0]["name"] == "阿片"
    assert set(page["items"][0]) == {"id", "seq", "sub", "name", "aliases", "english", "cas", "classes", "toxic", "note",
                                     "edited", "controlled"}
    assert manager.get("/api/hazard-data/chemicals?page=2").json()["items"][0]["seq"] > page["items"][0]["seq"]
    assert manager.get("/api/hazard-data/chemicals?page=0").json()["page"] == 1

    find = lambda q: manager.get("/api/hazard-data/chemicals", params={"q": q}).json()  # noqa: E731
    assert [c["name"] for c in find("67-56-1")["items"]] == ["甲醇"]                   # CAS 号
    assert "甲醇" in [c["name"] for c in find("木精")["items"]]                        # 别名
    assert "甲醇" in [c["name"] for c in find("METHANOL")["items"]]                    # 英文名不论大小写
    assert {c["seq"] for c in find("1674")["items"]} == {1674}                          # 数字按目录序号查
    assert find("绝对没有这个东西")["total"] == 0 and find("100%")["total"] >= 0
    (nitric,) = [c for c in find("7697-37-2")["items"] if not c["sub"]]
    assert nitric["controlled"] == ["易制爆"]
    (acetone,) = [c for c in find("67-64-1")["items"] if not c["sub"]]
    assert acetone["name"] == "丙酮" and acetone["controlled"] == ["易制毒第三类"]
    assert find("67-56-1")["items"][0]["controlled"] == []


def test_edit_and_reset_process(manager, audit_rows, db):
    seen = []
    service.on_change(lambda: seen.append(1))
    procs = manager.get("/api/hazard-data/processes").json()
    p = next(x for x in procs if x["name"] == "加氢工艺")
    original = p["params"]
    body = {k: p[k] for k in ("reactionType", "monitorUnits", "intro", "hazards", "typical", "requirements", "controls")}
    seen.clear()
    r = manager.put(f"/api/hazard-data/processes/{p['id']}", json={**body, "params": "  反应釜温度、压力；氢气流量  ", "intro": "长" * 5000})
    assert r.status_code == 204 and seen == [1]
    after = next(x for x in manager.get("/api/hazard-data/processes").json() if x["id"] == p["id"])
    assert after["params"] == "反应釜温度、压力；氢气流量" and after["edited"] is True and len(after["intro"]) == 4000
    assert manager.get("/api/hazard-data/meta").json()["edited"] == 1
    (log,) = audit_rows("hazard.process.edit")
    assert log.detail == {"No": p["no"], "Name": "加氢工艺"} and log.target_id == p["id"]

    service.ensure_data(db)                                # 系统更新时：后台改过的不动
    db.expire_all()
    assert next(x for x in manager.get("/api/hazard-data/processes").json() if x["id"] == p["id"])["params"] == "反应釜温度、压力；氢气流量"

    assert manager.post(f"/api/hazard-data/processes/{p['id']}/reset", json={}).status_code == 204
    back = next(x for x in manager.get("/api/hazard-data/processes").json() if x["id"] == p["id"])
    assert back["params"] == original and back["intro"] == p["intro"] and back["edited"] is False
    missing = "00000000-0000-0000-0000-000000000001"
    r = manager.put(f"/api/hazard-data/processes/{missing}", json=body)
    assert r.status_code == 404 and r.json() == {"code": "NOT_FOUND", "message": "找不到这一类工艺"}
    assert manager.post(f"/api/hazard-data/processes/{missing}/reset", json={}).status_code == 404
    service._listeners.clear()


def test_unedited_processes_follow_the_built_in_text(manager, db):
    from app.modules.hazard.models import HazardProcess

    manager.get("/api/hazard-data/meta")
    p = db.query(HazardProcess).filter_by(no=1).one()
    p.intro = "库里是旧版的文字"
    db.commit()
    service.ensure_data(db)
    db.expire_all()
    assert db.query(HazardProcess).filter_by(no=1).one().intro.startswith("光气及光气化工艺包含")


def test_edit_chemical(manager, audit_rows):
    c = manager.get("/api/hazard-data/chemicals", params={"q": "67-56-1"}).json()["items"][0]
    url = f"/api/hazard-data/chemicals/{c['id']}"
    r = manager.put(url, json={"name": " 甲醇 ", "aliases": " 木醇；木精；工业酒精 ", "cas": " 67-56-1 ",
                               "classes": "易燃液体，类别2\n\n  急性毒性-经口，类别3  \n", "toxic": True})
    assert r.status_code == 204
    after = manager.get("/api/hazard-data/chemicals", params={"q": "工业酒精"}).json()["items"][0]
    assert after["name"] == "甲醇" and after["aliases"] == "木醇；木精；工业酒精" and after["cas"] == "67-56-1"
    assert after["classes"] == "易燃液体，类别2\n急性毒性-经口，类别3" and after["toxic"] is True and after["edited"] is True
    assert manager.put(url, json={"name": " ", "toxic": False}).json() == {"code": "NAME", "message": "品名不能空"}
    assert manager.put(url, json={"name": "甲醇", "cas": "67561", "toxic": False}).json() == {
        "code": "CAS", "message": "CAS 号格式不对（如 67-56-1）"}
    assert manager.put(url, json={"name": "甲醇", "cas": "", "classes": None, "aliases": None, "toxic": False}).status_code == 204
    assert manager.get("/api/hazard-data/chemicals", params={"q": "67-56-1"}).json()["total"] == 0
    assert manager.put("/api/hazard-data/chemicals/00000000-0000-0000-0000-000000000001", json={"name": "x"}).json() == {
        "code": "NOT_FOUND", "message": "找不到这一条"}
    assert [a.detail for a in audit_rows("hazard.chemical.edit")] == [{"Seq": c["seq"], "Name": "甲醇"}] * 2
