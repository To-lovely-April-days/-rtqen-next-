"""术语表：谁能读、直接加、批量导入、提交补充待审、确认 / 驳回。"""
from __future__ import annotations

import pytest


@pytest.fixture()
def meta(auth_client):
    return auth_client(permissions=["meta.manage"])


@pytest.fixture()
def translator(auth_client):
    return auth_client(permissions=["translate"])


def test_who_can_read(auth_client, meta, translator, audit_rows):
    assert meta.get("/api/terms").json() == []
    assert translator.get("/api/terms?status=Approved").status_code == 200
    customer = auth_client(role="customer", kind="Customer")
    r = customer.get("/api/terms")
    assert r.status_code == 403 and r.json() == {"code": "FORBIDDEN", "message": "你的角色不能读取术语表。本次请求已被记录。"}
    (denied,) = audit_rows("authz.denied", username=customer.user.username)
    assert denied.detail == {"path": "/api/terms"}
    # 维护要 meta.manage，提交补充要 translate
    assert translator.post("/api/terms", json={"domain": "通用", "zh": "反应釜", "en": "reactor"}).status_code == 403
    assert meta.post("/api/terms/suggest", json={"domain": "通用", "zh": "反应釜", "en": "reactor"}).status_code == 403


def test_add_list_and_duplicates(meta, audit_rows):
    r = meta.post("/api/terms", json={"domain": " 通用 ", "zh": " 反应釜 ", "en": " reactor ", "note": None})
    assert r.status_code == 200
    term_id = r.json()["id"]
    (row,) = meta.get("/api/terms").json()
    assert set(row) == {"id", "domain", "zh", "en", "note", "status", "submittedBy", "createdAt"}
    assert (row["id"], row["domain"], row["zh"], row["en"], row["status"], row["submittedBy"]) == (
        term_id, "通用", "反应釜", "reactor", "Approved", None)
    dup = meta.post("/api/terms", json={"domain": "通用", "zh": "反应釜", "en": "reactor"})
    assert dup.status_code == 422 and dup.json() == {"code": "TERM_DUP", "message": "术语「反应釜 / reactor」已存在"}
    assert meta.post("/api/terms", json={"domain": "", "zh": "釜", "en": "kettle"}).json()["code"] == "TERM_DOMAIN_REQUIRED"
    assert meta.post("/api/terms", json={"domain": "通用", "zh": "釜", "en": " "}).json()["code"] == "TERM_PAIR_REQUIRED"
    # 同一个中文可以有另一个译法；别的领域也可以再有一条
    assert meta.post("/api/terms", json={"domain": "通用", "zh": "反应釜", "en": "autoclave"}).status_code == 200
    assert meta.post("/api/terms", json={"domain": "化工", "zh": "反应釜", "en": "reactor"}).status_code == 200
    assert [t["domain"] for t in meta.get("/api/terms").json()] == ["化工", "通用", "通用"]
    assert len(meta.get("/api/terms?domain=化工").json()) == 1
    (log,) = [a for a in audit_rows("term.add")][:1]
    assert log.detail == {"Domain": "通用", "Zh": "反应釜", "En": "reactor", "status": "Approved"} and log.target_id == term_id


def test_import_skips_duplicates_and_rejects_bad_rows(meta, audit_rows):
    meta.post("/api/terms", json={"domain": "通用", "zh": "反应釜", "en": "reactor"})
    rows = [{"domain": "通用", "zh": "反应釜", "en": "reactor"},            # 已经有了
            {"domain": "通用", "zh": "夹套", "en": "jacket", "note": "换热用"},
            {"domain": "通用", "zh": "夹套", "en": "jacket"},                # 这一批里自己重复
            {"domain": "通用", "zh": "搅拌桨", "en": "impeller"}]
    assert meta.post("/api/terms/import", json={"rows": rows}).json() == {"imported": 2}
    assert len(meta.get("/api/terms").json()) == 3
    bad = meta.post("/api/terms/import", json={"rows": [{"domain": "通用", "zh": "法兰", "en": "flange"}, {"domain": "通用", "zh": "", "en": "x"}]})
    assert bad.status_code == 422 and bad.json()["code"] == "TERM_PAIR_REQUIRED"
    assert len(meta.get("/api/terms").json()) == 3                           # 有一条不对整批不导
    too_many = [{"domain": "通用", "zh": f"词{i}", "en": f"w{i}"} for i in range(5001)]
    assert meta.post("/api/terms/import", json={"rows": too_many}).json()["code"] == "TERM_IMPORT_TOO_LARGE"
    (log,) = audit_rows("term.import")
    assert log.detail == {"requested": 4, "imported": 2}


def test_suggestions_wait_for_approval(meta, translator, db):
    from app.modules.terms import service

    r = translator.post("/api/terms/suggest", json={"domain": "通用", "zh": "釜盖", "en": "vessel head", "note": "原译 cover 不对"})
    assert r.status_code == 200
    pending_id = r.json()["id"]
    (p,) = meta.get("/api/terms?status=pending").json()                     # 状态不论大小写
    assert p["status"] == "Pending" and p["submittedBy"] == str(translator.user.id) and p["note"] == "原译 cover 不对"
    assert meta.get("/api/terms?status=Approved").json() == []
    assert len(meta.get("/api/terms?status=乱写").json()) == 1               # 不认识的状态当没给
    assert service.approved_terms(db) == []                                 # 没确认的不参与翻译
    again = translator.post("/api/terms/suggest", json={"domain": "通用", "zh": "釜盖", "en": "vessel head"})
    assert again.json() == {"code": "TERM_DUP", "message": "同样的对照已在术语表中"}

    assert translator.post(f"/api/terms/{pending_id}/approve").status_code == 403
    assert meta.post(f"/api/terms/{pending_id}/approve").status_code == 204
    db.expire_all()
    assert service.approved_terms(db) == [{"zh": "釜盖", "en": "vessel head", "domain": "通用"}]
    assert service.approved_terms(db, "别的领域") == []

    other = translator.post("/api/terms/suggest", json={"domain": "通用", "zh": "釜盖", "en": "lid"}).json()["id"]
    assert meta.post(f"/api/terms/{other}/reject").status_code == 204
    assert meta.get("/api/terms?status=Rejected").json()[0]["en"] == "lid"
    # 驳回过的可以再提一次
    assert translator.post("/api/terms/suggest", json={"domain": "通用", "zh": "釜盖", "en": "lid"}).status_code == 200
    missing = "00000000-0000-0000-0000-000000000001"
    assert meta.post(f"/api/terms/{missing}/approve").json() == {"code": "TERM_NOT_FOUND", "message": "术语不存在"}
