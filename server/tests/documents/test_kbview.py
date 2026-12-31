"""对照预览页的分块和配图：从知识库现取，按权限给，图由后端代取。"""
from __future__ import annotations

import pytest

from app.modules.documents import kbview
from tests.documents.conftest import doc_row, upload_admin

PNG = b"\x89PNG fake"


@pytest.fixture(autouse=True)
def _forget():
    kbview._known.clear()
    yield
    kbview._known.clear()


def _put(client, kb, kb_id, text: str, **form) -> tuple[str, str]:
    """传一份、读完。返回（文件编号, 知识库那边的编号）。"""
    doc_id = upload_admin(client, kb_id, text=text, **form)["docId"]
    client.post("/api/documents/parse", json={"docIds": [doc_id]})
    return doc_id, doc_row(doc_id).kb_doc_id


def test_chunks_and_images_of_a_document(admin_client, kbs, kb):
    doc_id, kb_doc = _put(admin_client, kb, kbs["Private"], "第一页第一段\n\n第一页第二段\f第二页")
    image = kb.add_image(PNG, "image/png", doc_id=kb_doc, chunk_index=2)
    rows = admin_client.get(f"/api/documents/{doc_id}/chunks").json()
    assert [(r["id"], r["seq"], r["pageNo"], r["text"]) for r in rows] == [
        (1, 1, 1, "第一页第一段"), (2, 2, 1, "第一页第二段"), (3, 3, 2, "第二页")]
    assert set(rows[0]) == {"id", "seq", "sectionPath", "pageNo", "bbox", "text", "embeddingModel", "isActive", "chunkKey"}
    assert admin_client.get(f"/api/files/{doc_id}/images").json() == [
        {"id": image, "caption": None, "pageNo": 2, "bbox": None, "seq": 0}]
    r = admin_client.get(f"/api/files/{doc_id}/images/{image}")
    assert r.status_code == 200 and r.content == PNG and r.headers["content-type"] == "image/png"


def test_image_of_another_document_is_refused_even_with_its_id(admin_client, auth_client, kbs, kb, audit_rows):
    mine, _ = _put(admin_client, kb, kbs["Private"], "能看的")
    secret, secret_kb = _put(admin_client, kb, kbs["Private"], "机密的", name="机密.txt", classification="Confidential")
    image = kb.add_image(PNG, doc_id=secret_kb, chunk_index=0)
    assert admin_client.get(f"/api/files/{secret}/images/{image}").status_code == 200
    staff = auth_client(permissions=["qa.internal"], classifications=["Internal", "Public"])
    assert staff.get(f"/api/files/{secret}/images/{image}").status_code == 403           # 这份他看不了
    assert audit_rows("doc.image_view")[-1].result == "Denied"
    r = staff.get(f"/api/files/{mine}/images/{image}")                                   # 换成能看的那份的地址也拿不到
    assert r.status_code == 422 and r.json()["code"] == "IMAGE_NOT_FOUND"
    assert staff.get(f"/api/documents/{mine}/chunks").status_code == 403                 # 分块只在资料管理里看


def test_kb_down_is_said_plainly(admin_client, kbs, kb, monkeypatch):
    doc_id, _ = _put(admin_client, kb, kbs["Private"], "一段")

    def down(*a, **k):
        raise RuntimeError("连不上")

    monkeypatch.setattr(kb, "list_chunks", down)
    r = admin_client.get(f"/api/documents/{doc_id}/chunks")
    assert r.status_code == 503 and r.json() == {"code": "KB_UNAVAILABLE", "message": kbview.MSG_KB_DOWN}
    assert admin_client.get(f"/api/files/{doc_id}/images").json() == []


def test_box_covers_all_lines_on_the_first_page():
    from app.ragflow.client import RagChunk

    c = RagChunk(doc_id="d", doc_name="n", text="t", page=3,
                 positions=[[3, 50, 300, 100, 120], [3, 40, 320.5, 120, 140], [4, 0, 900, 0, 20]])
    assert kbview.bbox_of(c) == "40,100,320.5,140"
    assert kbview.bbox_of(RagChunk(doc_id="d", doc_name="n", text="t")) is None
