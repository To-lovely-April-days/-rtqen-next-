"""接到别的块上：组织那块的审批、工具那块查资料的范围。别的块没装就跳过。"""
from __future__ import annotations

import uuid

import pytest

from app.modules.documents import wiring
from tests.documents.conftest import approve, doc_row, upload_mine


@pytest.fixture()
def wired():
    done = wiring.wire()
    yield done
    wiring.unwire()


def test_file_review_is_registered_with_org(org, db, me_of, wired, kb):
    hooks = pytest.importorskip("app.modules.org.hooks")
    assert wired["org"] is True
    by_a = upload_mine(org["a"])["docId"]
    by_c = upload_mine(org["c"])["docId"]
    boss = me_of(org["boss"].user)
    pending = hooks.file_review("pending")(db, boss)
    assert {str(p["id"]) for p in pending} == {by_a, by_c}             # 全部待审的；按部门筛由组织那块做
    assert all("uploadedById" in p for p in pending)
    assert hooks.file_review("reject")(db, boss, [uuid.UUID(by_c)], "不归我") == 0
    assert hooks.file_review("approve")(db, boss, [uuid.UUID(by_a), uuid.UUID(by_c)]) == 1
    assert doc_row(by_a).parse_status == "Parsed" and doc_row(by_c).review == "Pending"
    history = hooks.file_review("history")(db, boss)
    assert [(h["kind"], str(h["id"]), h["review"], h["by"]) for h in history] == [("file", by_a, "Approved", "a")]


def test_tools_search_scope_is_replaced(org, admin_client, db, me_of, wired, kb):
    tools_access = pytest.importorskip("app.tools.access")
    assert wired["tools"] is True
    a, b = me_of(org["a"].user), me_of(org["c"].user)      # 别的部门的人
    r = upload_mine(org["a"], text="轴封 泄漏 处理", visibility="Department", classification="Confidential")
    # 知识库里有、我们库里没有记录的文件：谁也不给
    stray_ds = kb.ensure_dataset("别处建的库", "别处建的库")
    stray = kb.add_text(stray_ds, "来路不明.txt", "轴封 泄漏 来路不明")
    assert tools_access.allowed_scope(db, a)[0] == []                  # 还没审过：什么都查不到
    approve(admin_client, r["docId"])
    db.expire_all()
    d = doc_row(r["docId"])

    scope = tools_access.allowed_scope(db, a)
    assert scope[0] == [d.kb_dataset_id]
    hits = kb.retrieve("轴封 泄漏", [d.kb_dataset_id, stray_ds], None)
    kept, dropped = tools_access.check_chunks(hits, scope)
    assert [c.doc_id for c in kept] == [d.kb_doc_id] and dropped == 1
    info = tools_access.describe_chunk(db, a, kept[0])
    assert (info.doc_id, info.title, info.file_name, info.classification) == (r["docId"], "说明", "说明.txt", "Confidential")

    assert tools_access.locate_document(db, a, kb, d.kb_doc_id) == d.kb_dataset_id
    assert tools_access.document_allowed(scope, d.kb_doc_id, tools_access.locate_document(db, a, kb, d.kb_doc_id))
    # 只分享给本部门的，别的部门看不了；来路不明的谁都不给
    b_scope = tools_access.allowed_scope(db, b)
    assert b_scope[0] == [] and tools_access.check_chunks(hits, b_scope)[0] == []
    assert not tools_access.document_allowed(scope, stray, tools_access.locate_document(db, a, kb, stray))
    assert not tools_access.document_allowed(b_scope, d.kb_doc_id, tools_access.locate_document(db, b, kb, d.kb_doc_id))


def test_wire_survives_missing_modules(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "app.modules.org.hooks", None)
    monkeypatch.setitem(sys.modules, "app.tools.access", None)
    try:
        assert wiring.wire() == {"org": False, "tools": False}
    finally:
        wiring.unwire()
