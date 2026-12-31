"""共享库同步：总部导出（节点令牌）→ 公司拉取合入。总部那头用录下来的返回顶替。"""
from __future__ import annotations

import uuid

import httpx
import pytest

from app.modules.drive import shared_sync
from tests.documents.conftest import doc_row, found_ids, upload_admin

TOKEN = "node-token-0123456789"
HQ = "http://hq.example.test"


@pytest.fixture()
def as_hq(monkeypatch):
    def _set(on: bool) -> None:
        monkeypatch.setenv("NODE_IS_HEADQUARTERS", "true" if on else "false")
    return _set


class FakeHq:
    """假的总部：按给的包和文件回；记下收到的请求。"""

    def __init__(self, monkeypatch):
        self.package: dict = {"batchNo": "SB-1", "generatedAt": "2026-01-01T00:00:00+00:00",
                              "embeddingModelTag": "", "docs": [], "withdrawnDocIds": []}
        self.files: dict[str, bytes] = {}
        self.calls: list[httpx.Request] = []
        self.status = 200
        self.down = False
        monkeypatch.setattr(shared_sync, "client_factory",
                            lambda: httpx.Client(transport=httpx.MockTransport(self._handle)))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.down:
            raise httpx.ConnectError("连不上", request=request)
        if request.headers.get("X-Sync-Token") != TOKEN:
            return httpx.Response(403, json={"code": "SYNC_TOKEN_INVALID", "message": "x"})
        if request.url.path == "/api/sync/shared/export":
            return httpx.Response(self.status, json=self.package)
        doc_id = request.url.path.rsplit("/", 1)[-1]
        if doc_id in self.files:
            return httpx.Response(200, content=self.files[doc_id])
        return httpx.Response(404, json={"code": "FILE_MISSING", "message": "x"})

    def doc(self, text: str, name: str = "集团制度.txt", doc_id: str | None = None, **extra) -> str:
        import hashlib

        doc_id = doc_id or str(uuid.uuid4())
        data = text.encode("utf-8")
        self.files[doc_id] = data
        self.package["docs"] = [d for d in self.package["docs"] if d["id"] != doc_id] + [{
            "id": doc_id, "title": name.rsplit(".", 1)[0], "fileName": name, "contentType": "text/plain",
            "fileSize": len(data), "classification": "Internal", "parseVersion": 1,
            "updatedAt": "2026-01-01T00:00:00+00:00", "sha256": hashlib.sha256(data).hexdigest(),
            "metadata": None, "chunks": [], **extra}]
        return doc_id


@pytest.fixture()
def hq(monkeypatch, set_config, as_hq):
    as_hq(False)
    set_config("sync.hq_url", HQ + "/")
    set_config("sync.token", TOKEN)
    return FakeHq(monkeypatch)


def _pull(client, full: bool = False) -> dict:
    r = client.post(f"/api/sync/shared?full={'true' if full else 'false'}")
    assert r.status_code == 200, r.text
    return r.json()


# ── 总部这边 ──

def test_export_needs_the_node_token(client, admin_client, kbs, set_config, as_hq, audit_rows):
    as_hq(True)
    # 没配令牌：一律拒绝（默认是关着的）；配短了也不行
    r = client.get("/api/sync/shared/export", headers={"X-Sync-Token": ""})
    assert r.status_code == 403 and r.json()["code"] == "SYNC_TOKEN_INVALID"
    set_config("sync.accept_token", "short")
    assert client.get("/api/sync/shared/export", headers={"X-Sync-Token": "short"}).status_code == 403
    assert audit_rows("sync.export")[-1].detail["reason"] == "accept_token_unset_or_short"
    set_config("sync.accept_token", TOKEN)
    assert client.get("/api/sync/shared/export").status_code == 403
    assert client.get("/api/sync/shared/export", headers={"X-Sync-Token": TOKEN + "x"}).status_code == 403
    last = audit_rows("sync.export")[-1]
    assert (last.result, last.username, last.detail["reason"]) == ("Denied", "sync-node", "token_mismatch")
    assert client.get(f"/api/sync/shared/files/{uuid.uuid4()}").status_code == 403
    # 登录了的管理员不带节点令牌也不行：对面是系统不是人
    assert admin_client.get("/api/sync/shared/export").status_code == 403
    ok = client.get("/api/sync/shared/export", headers={"X-Sync-Token": TOKEN})
    assert ok.status_code == 200 and ok.json()["docs"] == []


def test_export_only_from_headquarters(client, set_config, as_hq):
    as_hq(False)
    set_config("sync.accept_token", TOKEN)
    r = client.get("/api/sync/shared/export", headers={"X-Sync-Token": TOKEN})
    assert r.status_code == 422 and r.json()["code"] == "NOT_HQ"
    r = client.get(f"/api/sync/shared/files/{uuid.uuid4()}", headers={"X-Sync-Token": TOKEN})
    assert r.json()["code"] == "NOT_HQ"


def test_export_package_and_files(client, admin_client, kbs, set_config, as_hq, audit_rows):
    as_hq(True)
    set_config("sync.accept_token", TOKEN)
    h = {"X-Sync-Token": TOKEN}
    shared = upload_admin(admin_client, kbs["Shared"], name="集团制度.txt", text="集团 差旅 报销 标准")["docId"]
    unparsed = upload_admin(admin_client, kbs["Shared"], name="没读的.txt")["docId"]
    down = upload_admin(admin_client, kbs["Shared"], name="下架的.txt")["docId"]
    private = upload_admin(admin_client, kbs["Private"], name="本公司的.txt")["docId"]
    admin_client.post("/api/documents/parse", json={"docIds": [shared, down, private]})
    admin_client.post(f"/api/documents/{down}/withdraw")

    pkg = client.get("/api/sync/shared/export", headers=h).json()
    assert set(pkg) == {"batchNo", "generatedAt", "embeddingModelTag", "docs", "withdrawnDocIds"}
    assert pkg["batchNo"].startswith("SB-") and pkg["withdrawnDocIds"] == [down]
    assert [d["id"] for d in pkg["docs"]] == [shared]                     # 只有共享库里读完、没下架的
    d = pkg["docs"][0]
    assert (d["title"], d["fileName"], d["classification"], d["chunks"], d["metadata"]) == (
        "集团制度", "集团制度.txt", "Internal", [], None)
    assert d["sha256"] == doc_row(shared).sha256 and d["fileSize"] > 0 and d["updatedAt"]
    assert audit_rows("sync.export")[-1].detail["docs"] == 1
    # 增量：since 之后读完的才带；下架清单每次都全带
    later = client.get("/api/sync/shared/export", params={"since": "2099-01-01T00:00:00+00:00"}, headers=h).json()
    assert later["docs"] == [] and later["withdrawnDocIds"] == [down]
    earlier = client.get("/api/sync/shared/export", params={"since": "2000-01-01T00:00:00Z"}, headers=h).json()
    assert [x["id"] for x in earlier["docs"]] == [shared]

    f = client.get(f"/api/sync/shared/files/{shared}", headers=h)
    assert f.status_code == 200 and f.content.decode("utf-8") == "集团 差旅 报销 标准"
    assert client.get(f"/api/sync/shared/files/{private}", headers=h).json()["code"] == "NOT_SHARED"
    assert client.get(f"/api/sync/shared/files/{uuid.uuid4()}", headers=h).json()["code"] == "DOC_NOT_FOUND"
    assert unparsed not in [x["id"] for x in pkg["docs"]]


# ── 公司这边 ──

def test_pull_rules(admin_client, auth_client, set_config, as_hq, hq):
    assert auth_client(role="presales").post("/api/sync/shared").status_code == 403       # 要 kb.manage
    set_config("sync.hq_url", "")
    assert admin_client.post("/api/sync/shared").json()["code"] == "SYNC_NOT_CONFIGURED"
    set_config("sync.hq_url", HQ)
    hq.status = 403
    r = admin_client.post("/api/sync/shared")
    assert r.status_code == 422 and r.json()["code"] == "SYNC_HQ_REFUSED" and "403" in r.json()["message"]
    hq.status = 200
    hq.down = True
    assert admin_client.post("/api/sync/shared").json()["code"] == "SYNC_HQ_UNREACHABLE"
    hq.down = False
    hq.package = {}
    assert admin_client.post("/api/sync/shared").json()["code"] == "SYNC_EMPTY"
    as_hq(True)
    assert admin_client.post("/api/sync/shared").json()["code"] == "SYNC_IS_HQ"


def test_pull_merges_files_and_sends_them_to_be_read(admin_client, org, kbs, kb, hq, audit_rows, files_root):
    a = org["a"]
    doc = hq.doc("集团 差旅 报销 标准", metadata={
        "customerName": "-", "year": 2025, "deviceType": "通用", "docCategory": "标准规范",
        "projectNo": None, "docVersion": "V2"})
    result = _pull(admin_client)
    assert result == {"batchNo": "SB-1", "docsUpserted": 1, "chunksWritten": 0, "vectorsReused": 0,
                      "docsQueuedForEmbedding": 1, "withdrawn": 0, "warnings": []}
    d = doc_row(doc)
    assert (d.kb_id, d.file_name, d.title, d.review, d.parse_status, d.is_withdrawn, d.in_drive) == (
        kbs["Shared"], "集团制度.txt", "集团制度", "Approved", "Parsed", False, False)
    assert (files_root / d.file_key).read_bytes().decode("utf-8") == "集团 差旅 报销 标准"
    assert found_ids(a, "差旅 报销") == {doc}                               # 本公司的人按权限查得到
    assert a.get(f"/api/files/{doc}").status_code == 200
    row = next(r for r in admin_client.get("/api/documents").json() if r["id"] == doc)
    assert row["docCategory"] == "标准规范"
    # 请求的样子：带节点令牌；第一次没有 since
    first = hq.calls[0]
    assert first.url.path == "/api/sync/shared/export" and first.headers["X-Sync-Token"] == "node-token-0123456789"
    assert "since" not in first.url.params and hq.calls[1].url.path == f"/api/sync/shared/files/{doc}"
    assert audit_rows("sync.pull")[-1].detail["upserted"] == 1
    # 共享库在公司这边还是只读的：拉下来的不能在本地删
    assert admin_client.delete(f"/api/documents/{doc}").json()["code"] == "SHARED_KB_READONLY"

    # 第二次：增量（带 since）；原件没变就不重新拉、不重新读
    hq.calls.clear()
    kb_doc_id = d.kb_doc_id
    again = _pull(admin_client)
    assert (again["docsUpserted"], again["docsQueuedForEmbedding"]) == (1, 0)
    assert "since" in hq.calls[0].url.params and len(hq.calls) == 1
    assert doc_row(doc).kb_doc_id == kb_doc_id
    # 总部换了内容（指纹变了）：重新拉、知识库里换成新的
    hq.doc("集团 差旅 报销 新标准 高铁", doc_id=doc)
    changed = _pull(admin_client)
    assert changed["docsQueuedForEmbedding"] == 1
    d2 = doc_row(doc)
    assert d2.kb_doc_id != kb_doc_id and kb_doc_id not in kb.docs and d2.file_key != d.file_key
    assert not (files_root / d.file_key).exists()
    assert found_ids(a, "高铁") == {doc}


def test_pull_withdraws_what_headquarters_took_down(admin_client, org, kbs, kb, hq):
    a = org["a"]
    keep = hq.doc("集团 安全 手册 内容", name="安全手册.txt")
    drop = hq.doc("集团 旧版 制度 内容", name="旧制度.txt")
    local = upload_admin_private(admin_client, kbs)
    _pull(admin_client)
    assert found_ids(a, "集团 内容") == {keep, drop}
    # 总部下架了一份：这边也查不到了；本公司自己的文件不受影响（哪怕编号被点了名）
    hq.package["docs"] = [d for d in hq.package["docs"] if d["id"] != drop]
    hq.package["withdrawnDocIds"] = [drop, local, "not-a-uuid"]
    r = _pull(admin_client)
    assert r["withdrawn"] == 1
    assert doc_row(drop).is_withdrawn and not kb.docs[doc_row(drop).kb_doc_id].enabled
    assert not doc_row(local).is_withdrawn
    assert found_ids(a, "集团 内容") == {keep}
    # 总部又上架了：包里重新带上它，这边放开（不用重新读）
    hq.package["withdrawnDocIds"] = []
    hq.doc("集团 旧版 制度 内容", name="旧制度.txt", doc_id=drop)
    back = _pull(admin_client)
    assert back["docsQueuedForEmbedding"] == 0 and not doc_row(drop).is_withdrawn
    assert found_ids(a, "集团 内容") == {keep, drop}
    # 全量对齐：总部的包里根本没有的本地共享文件，一律下架；增量不会这样
    hq.package["docs"] = [d for d in hq.package["docs"] if d["id"] != keep]
    assert _pull(admin_client)["withdrawn"] == 0
    hq.calls.clear()
    full = _pull(admin_client, full=True)
    assert full["withdrawn"] == 1 and "since" not in hq.calls[0].url.params
    assert doc_row(keep).is_withdrawn and not doc_row(local).is_withdrawn
    assert found_ids(a, "集团 内容") == {drop}


def upload_admin_private(admin_client, kbs) -> str:
    doc = upload_admin(admin_client, kbs["Private"], name="本公司的.txt", text="本公司 自己 的 文件")["docId"]
    admin_client.post("/api/documents/parse", json={"docIds": [doc]})
    return doc


def test_pull_keeps_going_when_a_file_cannot_be_fetched(admin_client, org, kbs, hq):
    a = org["a"]
    good = hq.doc("集团 质量 手册 内容", name="质量手册.txt")
    bad = hq.doc("集团 采购 制度 内容", name="采购制度.txt")
    data = hq.files.pop(bad)
    virtual = hq.doc("x", name="案例.txt", contentType="application/x-ht-virtual")
    r = _pull(admin_client)
    assert (r["docsUpserted"], r["docsQueuedForEmbedding"]) == (2, 1)
    assert len(r["warnings"]) == 2
    assert any("采购制度" in w and "原件待下次同步补拉" in w for w in r["warnings"])
    assert any("案例" in w and "带不过来" in w for w in r["warnings"])
    assert doc_row(virtual) is None
    d = doc_row(bad)
    assert d.file_key.startswith("pending-sync:") and d.parse_status == "NotParsed" and d.parse_error
    assert found_ids(a, "集团 内容") == {good}
    assert a.get(f"/api/files/{bad}").status_code == 404                   # 原件还没有，下不了
    # 下一次：欠着原件，所以不按增量要包；补上以后正常能查
    hq.files[bad] = data
    hq.calls.clear()
    r = _pull(admin_client)
    assert "since" not in hq.calls[0].url.params
    assert r["docsQueuedForEmbedding"] == 1 and not doc_row(bad).file_key.startswith("pending-sync:")
    assert doc_row(bad).parse_error is None
    assert found_ids(a, "集团 内容") == {good, bad}


def test_round_trip_through_the_real_export(client, admin_client, org, kbs, set_config, as_hq, monkeypatch):
    """先把这一套当总部导出一份，再清掉，换成公司那一套拉回来：两头的格式对得上。"""
    as_hq(True)
    set_config("sync.accept_token", TOKEN)
    h = {"X-Sync-Token": TOKEN}
    doc = upload_admin(admin_client, kbs["Shared"], name="集团制度.txt", text="集团 差旅 报销 标准")["docId"]
    admin_client.post("/api/documents/parse", json={"docIds": [doc]})
    pkg = client.get("/api/sync/shared/export", headers=h).json()
    data = client.get(f"/api/sync/shared/files/{doc}", headers=h).content
    assert admin_client.delete(f"/api/documents/{doc}").status_code == 204
    assert doc_row(doc) is None

    as_hq(False)
    set_config("sync.hq_url", HQ)
    set_config("sync.token", TOKEN)
    fake = FakeHq(monkeypatch)
    fake.package, fake.files = pkg, {doc: data}
    r = _pull(admin_client)
    assert (r["batchNo"], r["docsUpserted"], r["docsQueuedForEmbedding"], r["warnings"]) == (pkg["batchNo"], 1, 1, [])
    d = doc_row(doc)
    assert (d.kb_id, d.title, d.classification, d.parse_status, d.sha256) == (
        kbs["Shared"], "集团制度", "Internal", "Parsed", pkg["docs"][0]["sha256"])
    assert found_ids(org["a"], "差旅 报销") == {doc}
