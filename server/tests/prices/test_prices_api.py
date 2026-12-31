"""价格库的接口：权限、导入（传文件 → 预览 → 导入）、版本、查价、历史、删除、给工具用的入口。"""
from __future__ import annotations

from datetime import date

import pytest

from app.core.errors import ApiError
from tests.prices.conftest import BASIC, import_table, upload, xlsx


@pytest.fixture()
def buyer(auth_client):
    return auth_client(role="purchasing")


def me_of(db, user):
    from app.core.deps import build_current_user
    return build_current_user(db, user.id, check_session=False)


# ── 权限 ─────────────────────────────────────────────────

def test_only_people_with_price_permission_see_prices(auth_client, audit_rows):
    assert auth_client(role="purchasing").get("/api/prices").status_code == 200
    after = auth_client(role="aftersales")
    for path in ("/api/prices", "/api/prices/search", "/api/prices/items/1/history"):
        r = after.get(path)
        assert r.status_code == 403, path
        assert r.json() == {"code": "PRICE_FORBIDDEN", "message": "没有查看采购价格的权限"}
    denied = audit_rows("authz.denied", username=after.user.username)
    assert [d.detail["via"] for d in denied] == ["prices.overview", "prices.search", "prices.history"]
    assert client_is_anonymous_rejected(after)


def client_is_anonymous_rejected(c) -> bool:
    from fastapi.testclient import TestClient
    return TestClient(c.app).get("/api/prices").status_code == 401


def test_viewer_cannot_import_or_delete(auth_client, buyer):
    table_id = import_table(buyer, xlsx({"Sheet1": BASIC}))
    viewer = auth_client(permissions=["price.view"])
    assert viewer.get("/api/prices").status_code == 200
    r = upload(viewer, xlsx({"Sheet1": BASIC}))
    assert r.status_code == 403 and r.json()["message"] == "没有管理价格库的权限"
    assert viewer.post("/api/prices/preview", json={"fileKey": "x", "fileName": "x.xlsx"}).status_code == 403
    assert viewer.post("/api/prices/commit", json={"fileKey": "x", "fileName": "x.xlsx", "map": [],
                                                   "versionDate": "2026-01-01"}).status_code == 403
    assert viewer.delete(f"/api/prices/{table_id}").status_code == 403
    assert len(viewer.get("/api/prices/search").json()) == 4


# ── 导入 ─────────────────────────────────────────────────

def test_upload_rejects_wrong_files(buyer):
    r = upload(buyer, b"hello", "价格.xls")
    assert r.status_code == 422 and r.json()["code"] == "PRICE_BAD_FILE"
    assert "另存为 .xlsx" in r.json()["message"]
    assert upload(buyer, b"hello", "价格.csv").json()["code"] == "PRICE_BAD_FILE"
    assert upload(buyer, b"not a zip", "价格.xlsx").json()["code"] == "PRICE_BAD_FILE"
    assert upload(buyer, xlsx({"Sheet1": []}), "空.xlsx").json()["code"] == "PRICE_EMPTY"


def test_upload_preview_commit_and_overview(buyer, audit_rows):
    data = xlsx({"Sheet1": BASIC, "空表": []})
    up = upload(buyer, data, "原材料单价表-HT20240409.xlsx").json()
    assert up["sheets"] == ["Sheet1"] and up["fileName"] == "原材料单价表-HT20240409.xlsx"
    pv = buyer.post("/api/prices/preview", json={"fileKey": up["fileKey"], "fileName": up["fileName"], "tableId": None,
                                                 "sheet": None, "map": None, "tableName": None}).json()
    assert pv["tableName"] == "原材料单价表"          # 文件名去掉日期当表名
    assert pv["suggestedDate"] == "2024-04-09"        # 日期从文件名里认
    assert pv["tableId"] is None and pv["diff"] is None
    assert pv["itemCount"] == 4 and pv["headerRowNo"] == 1 and pv["includedSheets"] == ["Sheet1"]
    assert [m["field"] for m in pv["map"]] == ["name", "spec", "supplier", "unit", "price", "note"]
    assert pv["sample"][0] == {
        "rowNo": 2, "group": None, "name": "316L 管", "spec": "φ25×2", "material": "316L", "supplier": "甲钢管",
        "model": None, "code": None, "unit": "米", "priceUnit": "元/米", "taxLow": 26.1, "taxHigh": 26.1,
        "netLow": 23.1, "netHigh": 23.1, "taxDerived": False, "leadTime": None, "frequency": None, "note": None,
        "date": None, "key": "316l管|φ25x2|甲钢管|"}
    kinds = {i["kind"]: i for i in pv["issues"]}
    assert kinds["range"]["rows"] == [3] and kinds["missing"]["rows"] == [5]

    # 没有单价列不让导入
    bad = buyer.post("/api/prices/commit", json={"fileKey": up["fileKey"], "fileName": up["fileName"], "tableName": "原材料",
                                                 "map": [{"col": 0, "header": "名称", "field": "name", "supplier": None}],
                                                 "versionDate": "2024-04-09"})
    assert bad.status_code == 422 and bad.json()["code"] == "PRICE_NO_PRICE_COL"
    # 新表要有名字
    no_name = buyer.post("/api/prices/commit", json={"fileKey": up["fileKey"], "fileName": up["fileName"], "tableName": " ",
                                                     "map": pv["map"], "versionDate": "2024-04-09"})
    assert no_name.json()["code"] == "PRICE_NAME"

    done = buyer.post("/api/prices/commit", json={"fileKey": up["fileKey"], "fileName": up["fileName"], "tableId": None,
                                                  "tableName": "原材料单价表", "description": " 每季度更新 ",
                                                  "sheet": pv["sheet"], "map": pv["map"], "versionDate": "2024-04-09"})
    assert done.status_code == 200
    table_id = done.json()["id"]
    # 导入完，那份传上来的文件就不能再拿来导一遍
    again = buyer.post("/api/prices/preview", json={"fileKey": up["fileKey"], "fileName": up["fileName"]})
    assert again.json()["code"] == "PRICE_STAGE_EXPIRED"

    ov = buyer.get("/api/prices").json()
    (t,) = ov["tables"]
    assert t["id"] == table_id and t["name"] == "原材料单价表" and t["description"] == "每季度更新"
    assert t["itemCount"] == 4 and t["versionDate"] == "2024-04-09" and t["versions"] == 1
    assert t["stale"] is True and t["ageMonths"] >= 12 and t["uploadedBy"] == buyer.user.display_name
    assert {i["kind"] for i in t["issues"]} == {"range", "missing"}
    assert ov["totalItems"] == 4 and ov["staleMonths"] == 12 and ov["queries30d"] == 0
    assert ov["materials"] == ["316L", "C276"] and ov["suppliers"] == ["丙仪表", "乙合金", "甲钢管"] or set(ov["suppliers"]) == {"甲钢管", "乙合金", "丙仪表"}

    (log,) = audit_rows("price.import")
    assert log.detail["table"] == "原材料单价表" and log.detail["items"] == 4 and log.detail["date"] == "2024-04-09"
    assert log.target_id == table_id


def test_staged_file_belongs_to_its_uploader(buyer, auth_client):
    up = upload(buyer, xlsx({"Sheet1": BASIC})).json()
    other = auth_client(role="purchasing")
    r = other.post("/api/prices/preview", json={"fileKey": up["fileKey"], "fileName": up["fileName"]})
    assert r.status_code == 422 and r.json()["code"] == "PRICE_STAGE_EXPIRED"
    # 不是传上来的文件（随便写一个存储键）也一样
    r = buyer.post("/api/prices/preview", json={"fileKey": "../../etc/passwd", "fileName": "x.xlsx"})
    assert r.json()["code"] == "PRICE_STAGE_EXPIRED"


def test_staged_file_expires_after_two_hours(buyer, monkeypatch):
    from app.modules.prices import service

    up = upload(buyer, xlsx({"Sheet1": BASIC})).json()
    real = service.time.monotonic
    monkeypatch.setattr(service.time, "monotonic", lambda: real() + 2 * 3600 + 1)
    r = buyer.post("/api/prices/preview", json={"fileKey": up["fileKey"], "fileName": up["fileName"]})
    assert r.json()["code"] == "PRICE_STAGE_EXPIRED"


def test_new_version_diff_history_and_change(buyer):
    table_id = import_table(buyer, xlsx({"Sheet1": BASIC}), version_date="2026-01-10")
    v2 = [BASIC[0],
          ["316L 管", "φ25×2", "甲钢管", "米", 28.71, ""],      # 涨 10%
          ["C276 板", "δ12", "乙合金", "kg", 369, ""],          # 降 10%
          ["热电偶", "K 型 300mm", "丙仪表", "支", "无", ""],   # 还是没价
          ["TA2 棒", "φ35", "丁钛业", "kg", 120, ""]]           # 新增；316L 棒没了
    # 同名的表不带编号传上来：认成上传新版，并和上一版比
    up = upload(buyer, xlsx({"Sheet1": v2}), "原材料单价表 2026-03-01.xlsx").json()
    pv = buyer.post("/api/prices/preview", json={"fileKey": up["fileKey"], "fileName": up["fileName"]}).json()
    assert pv["tableId"] == table_id and pv["suggestedDate"] == "2026-03-01"
    d = pv["diff"]
    assert (d["up"], d["down"], d["added"], d["removed"], d["same"]) == (1, 1, 1, 1, 1)
    assert {(c["name"], c["pct"]) for c in d["top"]} == {("316L 管", 10.0), ("C276 板", -10.0)}
    # 新建同名的表不行
    dup = buyer.post("/api/prices/commit", json={"fileKey": up["fileKey"], "fileName": up["fileName"], "tableName": "原材料单价表",
                                                 "map": pv["map"], "versionDate": "2026-03-01"})
    assert dup.json()["code"] == "PRICE_NAME_TAKEN"
    ok = buyer.post("/api/prices/commit", json={"fileKey": up["fileKey"], "fileName": up["fileName"], "tableId": table_id,
                                                "tableName": None, "sheet": pv["sheet"], "map": pv["map"],
                                                "versionDate": "2026-03-01"})
    assert ok.status_code == 200 and ok.json()["id"] == table_id

    (t,) = buyer.get("/api/prices").json()["tables"]
    assert t["versions"] == 2 and t["itemCount"] == 4 and t["versionDate"] == "2026-03-01"
    hits = buyer.get("/api/prices/search", params={"q": "316L", "table": "", "material": "", "supplier": "", "take": "60"}).json()
    (pipe,) = hits                                   # 查的只是当前版本：316L 棒已经不在了
    assert pipe["taxLow"] == 28.71 and pipe["changePct"] == 10.0 and pipe["versions"] == 2
    assert pipe["versionDate"] == "2026-03-01" and pipe["priceDate"] is None and pipe["purchases"] == 0
    points = buyer.get(f"/api/prices/items/{pipe['id']}/history").json()
    assert [(p["versionDate"], p["taxLow"]) for p in points] == [("2026-01-10", 26.1), ("2026-03-01", 28.71)]
    assert points[1]["fileName"] == "原材料单价表 2026-03-01.xlsx"


def test_stored_column_map_is_reused_while_headers_stay_the_same(buyer):
    rows = [["品名", "参数", "价"], ["热电偶", "K 型", 55], ["热电偶", "J 型", 60]]
    up = upload(buyer, xlsx({"Sheet1": rows}), "仪表.xlsx").json()
    pv = buyer.post("/api/prices/preview", json={"fileKey": up["fileKey"], "fileName": up["fileName"]}).json()
    assert [m["field"] for m in pv["map"]] == ["name", "ignore", "price"]     # 「参数」认不出来
    fixed = [dict(m, field="spec") if m["header"] == "参数" else m for m in pv["map"]]
    table_id = buyer.post("/api/prices/commit", json={"fileKey": up["fileKey"], "fileName": up["fileName"], "tableName": "仪表",
                                                      "sheet": pv["sheet"], "map": fixed, "versionDate": "2026-01-01"}).json()["id"]
    # 新版表头没变：沿用上次人改过的对应关系
    up2 = upload(buyer, xlsx({"Sheet1": rows}), "仪表.xlsx").json()
    pv2 = buyer.post("/api/prices/preview", json={"fileKey": up2["fileKey"], "fileName": up2["fileName"], "tableId": table_id}).json()
    assert [m["field"] for m in pv2["map"]] == ["name", "spec", "price"]
    assert pv2["sample"][0]["spec"] == "K 型"
    # 表头变了：重新猜
    up3 = upload(buyer, xlsx({"Sheet1": [["品名", "备注", "价"], ["热电偶", "K 型", 55]]}), "仪表.xlsx").json()
    pv3 = buyer.post("/api/prices/preview", json={"fileKey": up3["fileKey"], "fileName": up3["fileName"], "tableId": table_id}).json()
    assert [m["field"] for m in pv3["map"]] == ["name", "note", "price"]
    # 不认识的列含义直接丢掉
    pv4 = buyer.post("/api/prices/preview", json={"fileKey": up3["fileKey"], "fileName": up3["fileName"], "tableId": table_id,
                                                  "map": [{"col": 0, "header": "品名", "field": "name"},
                                                          {"col": 1, "header": "备注", "field": "乱写"},
                                                          {"col": 2, "header": "价", "field": "price"}]}).json()
    assert [m["field"] for m in pv4["map"]] == ["name", "price"]
    assert buyer.post("/api/prices/preview", json={"fileKey": up3["fileKey"], "fileName": "x.xlsx",
                                                   "tableId": "00000000-0000-0000-0000-000000000001"}).json()["code"] == "PRICE_NOT_FOUND"


def test_sheets_with_identical_headers_are_imported_together(buyer):
    head = ["名称", "规格", "单价"]
    data = xlsx({"Sheet1": [head, ["卡套接头", "1/4", 30]],
                 "阀门": [head, ["球阀", "1/4", 190], ["针阀", "1/4", "无"]],
                 "别的": [["日期", "事项"], ["2026-01-01", "开会"]]})
    up = upload(buyer, data, "标准品.xlsx").json()
    assert up["sheets"] == ["Sheet1", "阀门", "别的"]
    pv = buyer.post("/api/prices/preview", json={"fileKey": up["fileKey"], "fileName": up["fileName"]}).json()
    assert pv["includedSheets"] == ["Sheet1", "阀门"] and pv["itemCount"] == 3
    assert [(s["name"], s["group"]) for s in pv["sample"]] == [("卡套接头", None), ("球阀", "阀门"), ("针阀", "阀门")]
    (missing,) = [i for i in pv["issues"] if i["kind"] == "missing"]
    assert missing["count"] == 1 and missing["rows"] == []       # 别的工作表的行号不列（行号会混）
    # 换一个工作表看
    pv2 = buyer.post("/api/prices/preview", json={"fileKey": up["fileKey"], "fileName": up["fileName"], "sheet": "阀门"}).json()
    assert pv2["sheet"] == "阀门" and pv2["includedSheets"] == ["阀门", "Sheet1"]


def test_merged_cells_and_two_row_header_survive_the_real_file(buyer):
    rows = [["物料代码", "物料名称", "规格", "OSK", None, "析钛", None],
            [None, None, None, "单价", "型号", "单价", "型号"],
            ["08.01", "卡套直通接头", "1/4 材质：316L", 30, "SS-SF-F4", 26, "SS-U-K4F"],
            ["08.02", "卡套直通接头", "3/8 材质：316L", None, None, 41, "SS-U-K6F"]]
    data = xlsx({"Sheet1": rows}, merges={"Sheet1": ["A1:A2", "B1:B2", "C1:C2", "D1:E1", "F1:G1"]})
    up = upload(buyer, data, "标准品.xlsx").json()
    pv = buyer.post("/api/prices/preview", json={"fileKey": up["fileKey"], "fileName": up["fileName"]}).json()
    assert pv["itemCount"] == 3 and pv["headerRowNo"] == 1
    assert [(m["field"], m["supplier"]) for m in pv["map"][3:]] == [("price", "OSK"), ("model", "OSK"), ("price", "析钛"), ("model", "析钛")]
    assert [(s["rowNo"], s["supplier"], s["taxLow"], s["model"]) for s in pv["sample"]] == [
        (3, "OSK", 30, "SS-SF-F4"), (3, "析钛", 26, "SS-U-K4F"), (4, "析钛", 41, "SS-U-K6F")]


def test_reader_keeps_numbers_and_writes_dates_as_iso():
    from datetime import datetime

    from app.modules.prices import reader

    data = xlsx({"S": [["名称", "日期", "单价", "在用"], ["电机", datetime(2026, 1, 2), 23.0973451327434, True], [None, None, None, None],
                       ["减速机", date(2026, 1, 3), 30.0, False]]})
    (g,) = reader.read(data, "a.xlsx")
    assert [r.row_no for r in g.rows] == [1, 2, 4]          # 空行不要，行号是 Excel 里的
    assert g.rows[1].cells == ["电机", "2026-01-02", "23.0973451327434", "TRUE"]
    assert g.rows[2].cells == ["减速机", "2026-01-03", "30", "FALSE"]
    with pytest.raises(ApiError) as e:
        reader.read(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1 old xls", "a.xlsx")
    assert e.value.code == "PRICE_BAD_FILE"


# ── 采购记录 ─────────────────────────────────────────────

LEDGER = [
    ["供应商", "日期", "单据编号", "物料名称", "规格型号", "数量", "单位", "单价", "税率(%)", "实际含税单价"],
    ["甲贸易", "2026-01-02", "PO1", "步进电机", "86x116", 30, "个", 185.8407, 13, 210],
    [None, None, None, "行星减速机", "1:10", 30, "个", 159.292, 13, None],
    ["甲贸易", "2026-02-05", "PO2", "步进电机", "86x116", 10, "个", 176.9912, 13, 200],
    ["乙建材", "2026-03-05", "PO3", "步进电机", "86x116", 10, "个", 168.1416, 13, 190],
]


def test_purchase_records_show_latest_purchase_with_count_and_range(buyer):
    import_table(buyer, xlsx({"采购订单": LEDGER}), "采购记录一月到三月.xlsx")
    (t,) = buyer.get("/api/prices").json()["tables"]
    assert t["versionDate"] == "2026-06-01" and {"ledger", "filled", "derived"} <= {i["kind"] for i in t["issues"]}
    hits = buyer.get("/api/prices/search", params={"q": "步进电机"}).json()
    assert len(hits) == 2                              # 甲贸易买过两次，只出最近一次；乙建材一条
    by = {h["supplier"]: h for h in hits}
    a = by["甲贸易"]
    assert a["priceDate"] == "2026-02-05" and a["versionDate"] == "2026-02-05" and a["taxLow"] == 200
    assert a["purchases"] == 2 and (a["minTax"], a["maxTax"]) == (200, 210) and a["firstDate"] == "2026-01-02"
    assert a["changePct"] == -4.8 and a["versions"] == 1
    assert by["乙建材"]["purchases"] == 1 and by["乙建材"]["changePct"] is None
    assert hits[0]["supplier"] == "乙建材"            # 最近买过的排前面
    points = buyer.get(f"/api/prices/items/{a['id']}/history").json()
    assert [(p["versionDate"], p["taxLow"]) for p in points] == [("2026-01-02", 210), ("2026-02-05", 200)]
    assert points[0]["fileName"] == "采购记录一月到三月 第 2 行"
    (gear,) = buyer.get("/api/prices/search", params={"q": "减速机"}).json()
    assert gear["supplier"] == "甲贸易" and gear["taxLow"] == 180 and gear["taxDerived"] is True

    # 第二张采购记录表：查价时合在一起看
    more = [LEDGER[0], ["甲贸易", "2026-04-01", "PO9", "步进电机", "86x116", 5, "个", 194.6903, 13, 220]]
    import_table(buyer, xlsx({"采购订单": more}), "采购记录四月.xlsx")
    by = {h["supplier"]: h for h in buyer.get("/api/prices/search", params={"q": "步进电机"}).json()}
    assert by["甲贸易"]["priceDate"] == "2026-04-01" and by["甲贸易"]["purchases"] == 3
    assert by["甲贸易"]["tableName"] == "采购记录四月" and by["甲贸易"]["changePct"] == 10.0


# ── 查价 ─────────────────────────────────────────────────

def test_search_normalises_and_ranks_and_filters(buyer, audit_rows):
    table_id = import_table(buyer, xlsx({"Sheet1": BASIC + [["接头", "316L 卡套", "甲钢管", "个", 30, ""]]}))
    names = lambda **p: [h["name"] for h in buyer.get("/api/prices/search", params=p).json()]  # noqa: E731
    assert names(q="316l") == ["316L 管", "316L 棒", "接头"]          # 名称里有关键词的排前面
    assert names(q="Ф25*2") == ["316L 管"]                            # φ 的几种写法、× 和 * 都认
    assert names(q="316L，棒") == ["316L 棒"]                          # 几个词都要有
    assert names(q="100%") == []                                       # % 就是 % 这个字，不是通配
    assert names(supplier="乙合金") == ["C276 板"]
    assert names(material="C276") == ["C276 板"]
    assert names(q="热电偶")[0] == "热电偶" and names()[-1] == "热电偶"   # 没价格的排最后
    assert len(names(take=2)) == 2 and len(names(take=0)) == 1
    assert names(table=table_id, q="接头") == ["接头"]
    assert names(table="00000000-0000-0000-0000-000000000009") == []
    assert buyer.get("/api/prices/search", params={"table": "不是编号"}).status_code == 422

    logs = audit_rows("price.search")
    assert logs[0].detail == {"q": "316l", "material": None, "supplier": None, "rows": 3, "tables": ["原材料单价表"]}
    assert "26.1" not in str([x.detail for x in logs])                 # 记录里不写价格
    hit = buyer.get("/api/prices/search", params={"q": "C276"}).json()[0]
    buyer.get(f"/api/prices/items/{hit['id']}/history")
    (view,) = audit_rows("price.view")
    assert view.detail == {"itemId": hit["id"], "table": "原材料单价表", "name": "C276 板", "spec": "δ12", "supplier": "乙合金"}
    assert buyer.get("/api/prices/items/999999/history").json()["code"] == "PRICE_NOT_FOUND"


def test_prices_are_per_company(buyer, make_user, login_as, db):
    from app.modules.accounts.models import Company

    import_table(buyer, xlsx({"Sheet1": BASIC}))
    other = Company(code="OT", name="别的公司")
    db.add(other)
    db.commit()
    stranger = make_user("stranger", role="purchasing", company_id=other.id)
    c = login_as(stranger.username)
    assert c.get("/api/prices").json()["tables"] == []
    assert c.get("/api/prices/search").json() == []
    item = buyer.get("/api/prices/search").json()[0]
    assert c.get(f"/api/prices/items/{item['id']}/history").json()["code"] == "PRICE_NOT_FOUND"
    table_id = buyer.get("/api/prices").json()["tables"][0]["id"]
    assert c.delete(f"/api/prices/{table_id}").json()["code"] == "PRICE_NOT_FOUND"
    # 别的公司可以有同名的表
    assert import_table(c, xlsx({"Sheet1": BASIC})) != table_id


def test_stale_months_and_tax_rate_come_from_settings(buyer, set_config):
    today = date.today()
    import_table(buyer, xlsx({"Sheet1": [["名称", "未税单价"], ["316L 棒", 100]]}),
                 version_date=date(today.year - 1, today.month, 1).isoformat())
    assert buyer.get("/api/prices").json()["tables"][0]["stale"] is True
    set_config("price.stale_months", "36")
    ov = buyer.get("/api/prices").json()
    assert ov["staleMonths"] == 36 and ov["tables"][0]["stale"] is False
    assert buyer.get("/api/prices/search").json()[0]["taxLow"] == 113
    set_config("price.tax_rate", "1.06")
    import_table(buyer, xlsx({"Sheet1": [["名称", "未税单价"], ["服务费", 100]]}), "服务.xlsx")
    assert buyer.get("/api/prices/search", params={"q": "服务费"}).json()[0]["taxLow"] == 106
    set_config("price.tax_rate", "5")          # 不合理的税率不用
    import_table(buyer, xlsx({"Sheet1": [["名称", "未税单价"], ["运费", 100]]}), "运费.xlsx")
    assert buyer.get("/api/prices/search", params={"q": "运费"}).json()[0]["taxLow"] == 113


def test_delete_removes_table_versions_items_and_files(buyer, audit_rows, db, tmp_path):
    from app.modules.prices.models import PriceItem, PriceTable, PriceVersion

    table_id = import_table(buyer, xlsx({"Sheet1": BASIC}))
    files = [p for p in (tmp_path / "files").rglob("*") if p.is_file()]
    assert len(files) == 1
    assert buyer.delete(f"/api/prices/{table_id}").status_code == 204
    assert db.query(PriceTable).count() == db.query(PriceVersion).count() == db.query(PriceItem).count() == 0
    assert not files[0].exists()
    (log,) = audit_rows("price.delete")
    assert log.detail == {"table": "原材料单价表", "versions": 1}
    assert buyer.delete(f"/api/prices/{table_id}").json()["code"] == "PRICE_NOT_FOUND"


def test_overview_counts_assistant_lookups_from_tool_audit_rows(buyer):
    from app.core.audit import write_audit

    for tool in ("search_prices", "cost_estimate", "calculate"):
        write_audit("qa.tool", user_id=buyer.user.id, username=buyer.user.username, company_id=buyer.user.company_id,
                    detail={"tool": tool})
    write_audit("qa.tool", username="别的公司的人", detail={"tool": "search_prices"})
    assert buyer.get("/api/prices").json()["queries30d"] == 2


# ── 给工具用的入口 ───────────────────────────────────────

def test_api_search_and_estimate_recompute_totals(buyer, make_user, db):
    from app.modules.prices import api

    import_table(buyer, xlsx({"Sheet1": BASIC + [["焊丝", "ER316L", "甲钢管", "kg", "", ""]]}), version_date="2026-06-01")
    me = me_of(db, buyer.user)
    hits = api.search(db, me, "C276 板")
    assert [h["name"] for h in hits] == ["C276 板"] and api.can_view(me)
    plate = hits[0]["id"]
    rod = api.search(db, me, "316L 棒")[0]["id"]
    pipe = api.search(db, me, "316L 管", limit=1)[0]["id"]
    wire = api.search(db, me, "焊丝")[0]["id"]
    r = api.estimate(db, me, [
        {"group": "主体材料", "name": "C276 板（筒体）", "spec": "δ12", "qty": 86, "qty_unit": "kg", "price_id": plate, "ref": 1,
         "price": 1, "subtotal": 1},                                                    # 模型自己写的数字不看
        {"group": "主体材料", "name": "316L 棒", "qty": "14", "qtyUnit": "公斤", "priceId": rod, "ref": 2},
        {"group": "管件", "name": "316L 管", "qty": 3, "qty_unit": "kg", "price_id": pipe},   # 单位对不上
        {"group": "管件", "name": "焊丝", "qty": 2, "qty_unit": "kg", "price_id": wire},      # 库里这条没有价格
        {"group": "管件", "name": "搅拌器", "qty": 1, "qty_unit": "套"},                       # 没给价格编号
        {"name": "不存在的", "qty": 1, "qty_unit": "个", "price_id": 987654},
        {"name": "没用量", "qty_unit": "kg", "price_id": plate},
        "乱写的",
    ])
    assert [g["name"] for g in r["groups"]] == ["主体材料", "管件", "其他"]
    main = r["groups"][0]
    assert (main["subLow"], main["subHigh"]) == (35260 + 504, 35260 + 560)
    assert [l["status"] for g in r["groups"] for l in g["lines"]] == ["ok", "ok", "unit", "missing", "missing", "missing", "noqty"]
    first = main["lines"][0]
    assert first["i"] == 1 and first["ref"] == 1 and first["priceId"] == plate and first["priceLow"] == 410
    assert first["subLow"] == 35260 and first["supplier"] == "乙合金" and first["priceUnit"] == "元/kg"
    assert r["total"]["taxLow"] == 35764 and r["total"]["taxHigh"] == 35820
    assert r["total"]["netLow"] == round(86 * 362.83 + 14 * 31.86, 2) and r["total"]["netHigh"] == round(86 * 362.83 + 14 * 35.4, 2)
    assert r["priced"] == 2 and r["count"] == 7 and r["oldest"] == "2026-06-01"
    assert any("316L 管：用量单位「kg」和计价单位「元/米」对不上" == p for p in r["problems"])
    assert "不存在的：价格编号 987654 在价格库里找不到" in r["problems"] and "没用量：没有给用量" in r["problems"]

    outsider = me_of(db, make_user("after", role="aftersales"))
    assert not api.can_view(outsider)
    for call in (lambda: api.search(db, outsider, "C276"), lambda: api.estimate(db, outsider, [{"name": "x", "price_id": plate}])):
        with pytest.raises(ApiError) as e:
            call()
        assert (e.value.status, e.value.code) == (403, "PRICE_FORBIDDEN")
