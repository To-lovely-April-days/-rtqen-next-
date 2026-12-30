"""资料库：列表、建、改；层级建好不能改；客户账号不给看清单。"""
from __future__ import annotations

import uuid

from tests.documents.conftest import approve, upload_mine


def test_three_kbs_are_seeded_and_listed_by_tier(admin_client):
    rows = admin_client.get("/api/kbs").json()
    assert [(r["tier"], r["name"]) for r in rows] == [
        ("Shared", "集团共享库"), ("Private", "本公司私有库"), ("Public", "对外公开库")]
    assert set(rows[0]) == {"id", "name", "tier", "defaultChunkStrategy", "description", "isActive",
                            "docCount", "chunkCount", "lastUpdatedAt"}
    assert rows[1]["docCount"] == 0 and rows[1]["chunkCount"] == 0 and rows[1]["lastUpdatedAt"] is None


def test_customer_cannot_see_the_kb_list_and_it_is_recorded(auth_client, audit_rows):
    customer = auth_client(role="customer", kind="Customer")
    r = customer.get("/api/kbs")
    assert r.status_code == 403
    assert r.json() == {"code": "FORBIDDEN", "message": "你的角色不能查看知识库清单。本次请求已被记录。"}
    assert audit_rows("authz.denied")[-1].detail == {"path": "/api/kbs"}
    # 内部员工能看
    assert auth_client(role="aftersales").get("/api/kbs").status_code == 200


def test_create_needs_kb_manage_and_shared_has_no_company(admin_client, auth_client, db, audit_rows):
    from app.modules.documents.models import KnowledgeBase

    assert auth_client(role="presales").post("/api/kbs", json={"name": "x", "tier": "Private"}).status_code == 403
    r = admin_client.post("/api/kbs", json={"name": " 标准规范库 ", "tier": "Private",
                                            "defaultChunkStrategy": "ByClause", "description": None})
    assert r.status_code == 200
    kb_row = db.get(KnowledgeBase, uuid.UUID(r.json()["id"]))
    assert (kb_row.name, kb_row.tier, kb_row.default_chunk_strategy, kb_row.is_active) == (
        "标准规范库", "Private", "ByClause", True)
    assert kb_row.company_id is not None
    shared = admin_client.post("/api/kbs", json={"name": "集团标准", "tier": "Shared"}).json()["id"]
    assert db.get(KnowledgeBase, uuid.UUID(shared)).company_id is None
    assert audit_rows("kb.create")[-1].detail == {"name": "集团标准", "tier": "Shared"}

    assert admin_client.post("/api/kbs", json={"name": "", "tier": "Private"}).json()["code"] == "KB_NAME_REQUIRED"
    assert admin_client.post("/api/kbs", json={"name": "x", "tier": "Secret"}).json()["code"] == "KB_TIER_INVALID"
    assert admin_client.post("/api/kbs", json={"name": "x", "tier": "Private", "defaultChunkStrategy": "Nope"}
                             ).json()["code"] == "KB_STRATEGY_INVALID"


def test_update_cannot_change_the_tier(admin_client, kbs, db):
    from app.modules.documents.models import KnowledgeBase

    r = admin_client.put(f"/api/kbs/{kbs['Private']}", json={
        "name": "内部资料库", "defaultChunkStrategy": "ByHeading", "description": "改过了", "tier": "Public"})
    assert r.status_code == 204
    kb_row = db.get(KnowledgeBase, kbs["Private"])
    assert (kb_row.name, kb_row.tier, kb_row.default_chunk_strategy, kb_row.description) == (
        "内部资料库", "Private", "ByHeading", "改过了")
    missing = admin_client.put(f"/api/kbs/{uuid.uuid4()}", json={"name": "x", "defaultChunkStrategy": "General"})
    assert missing.status_code == 422 and missing.json()["code"] == "KB_NOT_FOUND"


def test_counts_include_files_attached_to_a_second_kb(admin_client, auth_client, kbs):
    second = admin_client.post("/api/kbs", json={"name": "第二个内部库", "tier": "Private"}).json()["id"]
    emp = auth_client(role="presales")
    r = upload_mine(emp, text="第一段\n\n第二段", kbIds=[str(kbs["Private"]), second])
    assert approve(admin_client, r["docId"]) == 1
    by_id = {k["id"]: k for k in admin_client.get("/api/kbs").json()}
    assert by_id[str(kbs["Private"])]["docCount"] == 1 and by_id[str(kbs["Private"])]["chunkCount"] == 2
    assert by_id[second]["docCount"] == 1 and by_id[second]["chunkCount"] == 2
    assert by_id[str(kbs["Private"])]["lastUpdatedAt"] is not None
    # 员工上传弹窗里能选的库：本公司启用中的内部库，带份数
    ctx = emp.get("/api/my-files/context").json()
    assert [(k["name"], k["docCount"]) for k in ctx["kbs"]] == [("本公司私有库", 1), ("第二个内部库", 1)]
