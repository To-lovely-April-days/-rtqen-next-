"""价格库测试共用的：原件目录指到临时目录；做一个 .xlsx；一步导入一张价格表。"""
from __future__ import annotations

import io

import openpyxl
import pytest


@pytest.fixture(autouse=True)
def _price_isolation(tmp_path, monkeypatch):
    from app.modules.prices import service

    monkeypatch.setenv("FILES_ROOT", str(tmp_path / "files"))
    service.clear_staged()
    yield
    service.clear_staged()


def xlsx(sheets: dict[str, list[list]], merges: dict[str, list[str]] | None = None) -> bytes:
    """xlsx({"Sheet1": [[表头…], [第一行…]]}, merges={"Sheet1": ["A1:A2"]}) → 文件内容。"""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for r in rows:
            ws.append(r)
        for ref in (merges or {}).get(name, []):
            ws.merge_cells(ref)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def upload(client, data: bytes, name: str = "原材料单价表.xlsx"):
    return client.post("/api/prices/upload", files={"file": (name, data, "application/octet-stream")})


def import_table(client, data: bytes, name: str = "原材料单价表.xlsx", *, table_id: str | None = None,
                 table_name: str | None = None, version_date: str = "2026-06-01") -> str:
    """传上去、预览、按认出来的列导入，返回价格表编号。"""
    up = upload(client, data, name)
    assert up.status_code == 200, up.text
    f = up.json()
    pv = client.post("/api/prices/preview", json={"fileKey": f["fileKey"], "fileName": f["fileName"], "tableId": table_id,
                                                  "sheet": None, "map": None, "tableName": table_name})
    assert pv.status_code == 200, pv.text
    p = pv.json()
    done = client.post("/api/prices/commit", json={
        "fileKey": f["fileKey"], "fileName": f["fileName"], "tableId": table_id or p["tableId"],
        "tableName": None if (table_id or p["tableId"]) else (table_name or p["tableName"]),
        "sheet": p["sheet"], "map": p["map"], "versionDate": version_date})
    assert done.status_code == 200, done.text
    return done.json()["id"]


BASIC = [
    ["名称", "规格", "供应商", "单位", "含税单价", "备注"],
    ["316L 管", "φ25×2", "甲钢管", "米", 26.1, ""],
    ["316L 棒", "Ф8", "甲钢管", "kg", "36-40", "区间价"],
    ["C276 板", "δ12", "乙合金", "kg", 410, ""],
    ["热电偶", "K 型 300mm", "丙仪表", "支", "无", ""],
]
