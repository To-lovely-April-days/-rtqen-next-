"""全公司只装一套（这一套就是总部，``NODE_IS_HEADQUARTERS=true``）：共享库在这里直接管，不靠谁下发。"""
from __future__ import annotations

import uuid

import pytest

from app.core import db as core_db
from app.core.config import settings
from app.modules.documents import seed
from app.modules.documents.models import KnowledgeBase
from tests.documents.conftest import doc_row, found_ids, upload_admin


@pytest.fixture()
def hq(monkeypatch):
    monkeypatch.setattr(settings, "node_is_headquarters", True)


def test_shared_library_is_managed_directly(hq, org, admin_client, kbs, kb):
    doc = upload_admin(admin_client, kbs["Shared"], text="集团 焊接 规范")["docId"]
    assert admin_client.post("/api/documents/parse", json={"docIds": [doc]}).status_code == 200
    assert found_ids(org["a"], "集团 焊接") == {doc}
    assert admin_client.post("/api/documents/reparse-all").json() == {"queued": 1}     # 重读全部也包括共享库
    assert admin_client.delete(f"/api/drive/files/{doc}").status_code == 204
    assert found_ids(org["a"], "集团 焊接") == set() and not kb.docs[doc_row(doc).kb_doc_id].enabled
    assert admin_client.post(f"/api/drive/trash/{doc}/restore").status_code == 204
    assert found_ids(org["a"], "集团 焊接") == {doc}
    assert admin_client.delete(f"/api/documents/{doc}").status_code < 300
    assert doc_row(doc) is None


def test_company_side_does_not_reparse_the_shared_library(admin_client, kbs, kb, monkeypatch):
    monkeypatch.setattr(settings, "node_is_headquarters", True)
    doc = upload_admin(admin_client, kbs["Shared"])["docId"]
    admin_client.post("/api/documents/parse", json={"docIds": [doc]})
    monkeypatch.setattr(settings, "node_is_headquarters", False)
    assert admin_client.post("/api/documents/reparse-all").json() == {"queued": 0}


def test_profile_tells_the_page_and_shared_note_follows(app, admin_client, kbs, monkeypatch):
    def note() -> str | None:
        with core_db.session_scope() as s:
            seed.seed(s)
        with core_db.session_scope() as s:
            return s.get(KnowledgeBase, uuid.UUID(str(kbs["Shared"]))).description

    monkeypatch.setattr(settings, "node_is_headquarters", False)
    assert admin_client.get("/api/auth/me").json()["isHeadquarters"] is False
    assert note() == "总部下发，本地只读"
    monkeypatch.setattr(settings, "node_is_headquarters", True)
    assert admin_client.get("/api/auth/me").json()["isHeadquarters"] is True
    assert note() == "全公司共用，在这里直接维护"
    with core_db.session_scope() as s:
        s.get(KnowledgeBase, uuid.UUID(str(kbs["Shared"]))).description = "管理员自己写的"
    assert note() == "管理员自己写的"
