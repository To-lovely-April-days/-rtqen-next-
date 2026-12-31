"""运维的其余接口：知识库对账和重新送、模型在不在、总表、远程接入一览、助手工具那一页。"""
from __future__ import annotations

import uuid

import httpx
import pytest

from app.core import db as core_db
from app.goose.settings import goose_settings
from app.modules.documents.models import Document
from app.modules.ops import consistency, health


def upload(admin_client, kb_id, name="手册.txt", text="高压釜安全阀校验周期\n\n每年校验一次"):
    r = admin_client.post("/api/documents", files={"file": (name, text.encode("utf-8"), "text/plain")},
                          data={"kbId": str(kb_id)})
    assert r.status_code == 200, r.text
    body = r.json()
    doc_id = body.get("id") or body.get("docId") or (body.get("ids") or body.get("documents") or [None])[0]
    if isinstance(doc_id, dict):
        doc_id = doc_id.get("id")
    assert doc_id, body
    return uuid.UUID(str(doc_id))


def row(doc_id) -> Document:
    with core_db.session_scope() as s:
        d = s.get(Document, doc_id)
        _ = d.kb
        s.expunge_all()
        return d


def edit(doc_id, **values) -> None:
    with core_db.session_scope() as s:
        d = s.get(Document, doc_id)
        for k, v in values.items():
            setattr(d, k, v)


@pytest.fixture()
def parsed(admin_client, kbs, kb):
    """三份已经读完、查得到的文件。"""
    ids = [upload(admin_client, kbs["Private"], f"手册{i}.txt") for i in range(3)]
    r = admin_client.post("/api/documents/parse", json={"docIds": [str(i) for i in ids]})
    assert r.status_code == 200 and r.json()["queued"] == 3, r.text
    from app.modules.documents import kbsync
    from app.modules.documents.storage import get_storage

    with core_db.session_scope() as s:
        kbsync.sync_pending(s, kb, get_storage(), force=True)
    for i in ids:
        d = row(i)
        assert d.parse_status == "Parsed" and d.kb_doc_id and d.kb_enabled, (d.parse_status, d.review)
    return ids


def test_everything_consistent(admin_client, parsed):
    quick = admin_client.get("/api/ops/embedding-consistency").json()
    assert quick["inconsistent"] == 0 and quick["totalChunks"] == 3 and quick["deep"] is False
    assert "知识库" in quick["currentModel"] and quick["unit"] == "documents"      # 界面读的三项都在
    deep = admin_client.get("/api/ops/kb-consistency?deep=true").json()
    assert deep["inconsistent"] == 0 and deep["deep"] is True and deep["reachable"] is True and deep["items"] == []
    assert admin_client.post("/api/ops/embedding-rebuild", json={}).json() == {
        "documents": 0, "chunks": 0, "switched": 0, "failed": 0}


def test_deep_check_finds_every_kind_of_disagreement(admin_client, parsed, kb, db):
    a, b, c = parsed
    kb.delete_document(row(a).kb_dataset_id, row(a).kb_doc_id)              # 知识库里没有了
    kb.set_enabled(row(b).kb_dataset_id, row(b).kb_doc_id, False)            # 那边被关了，我们还记着开着
    edit(c, chunk_count=99)                                                  # 分块数对不上
    # 快查看不出这三种（都要问知识库）
    assert admin_client.get("/api/ops/embedding-consistency").json()["inconsistent"] == 0
    deep = admin_client.get("/api/ops/kb-consistency?deep=true").json()
    got = {i["id"]: i["reason"] for i in deep["items"]}
    assert got == {str(a): "missing", str(b): "switch", str(c): "chunks"}
    assert all(i["reasonText"] and i["title"] and i["fileName"] and i["kbName"] for i in deep["items"])
    # 细查的结果留着：那一行数字跟着变
    assert admin_client.get("/api/ops/embedding-consistency").json()["inconsistent"] == 3


def test_repush_fixes_them(admin_client, parsed, kb, audit_rows):
    a, b, c = parsed
    old_a = row(a).kb_doc_id
    kb.delete_document(row(a).kb_dataset_id, old_a)
    kb.set_enabled(row(b).kb_dataset_id, row(b).kb_doc_id, False)
    edit(c, chunk_count=99)
    r = admin_client.post("/api/ops/embedding-rebuild", json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["documents"], body["switched"], body["failed"]) == (2, 1, 0) and body["chunks"] >= 99
    assert row(a).kb_doc_id and row(a).kb_doc_id != old_a                    # 重新上传了一份
    assert kb.status(row(b).kb_dataset_id, row(b).kb_doc_id).enabled is True
    assert row(c).chunk_count == kb.status(row(c).kb_dataset_id, row(c).kb_doc_id).chunk_count
    for i in parsed:
        assert row(i).parse_status == "Parsed" and row(i).kb_enabled
    assert admin_client.get("/api/ops/kb-consistency?deep=true&refresh=true").json()["inconsistent"] == 0
    (log,) = audit_rows("kb.repush")
    assert log.detail["mismatched"] == 3 and log.detail["reasons"] == ["chunks", "missing", "switch"]
    # 另一个地址是同一件事
    assert admin_client.post("/api/ops/kb-consistency/repush").json()["documents"] == 0


def test_quick_check_sees_never_pushed_and_local_switch(admin_client, parsed, kb):
    a, b, c = parsed
    edit(a, kb_doc_id=None, kb_enabled=False)        # 老数据搬过来的样子：记着读完了，却没送进过知识库
    edit(b, kb_enabled=False)                        # 我们自己记着没对上
    edit(c, is_withdrawn=True)                       # 下架了，却还记着开着
    quick = admin_client.get("/api/ops/embedding-consistency").json()
    assert {i["id"]: i["reason"] for i in quick["items"]} == {
        str(a): "never_pushed", str(b): "switch", str(c): "switch"}
    r = admin_client.post("/api/ops/embedding-rebuild", json={}).json()
    assert r["documents"] == 1 and r["failed"] == 0
    assert row(a).kb_doc_id and row(a).parse_status == "Parsed"
    assert kb.status(row(c).kb_dataset_id, row(c).kb_doc_id).enabled is False   # 下架的关上了
    assert admin_client.get("/api/ops/kb-consistency?deep=true&refresh=true").json()["inconsistent"] == 0


def test_unreachable_kb_is_reported_not_repushed(admin_client, parsed, kb, monkeypatch):
    def down(*a, **kw):
        raise ConnectionError("知识库连不上")

    monkeypatch.setattr(kb, "status", down)
    deep = admin_client.get("/api/ops/kb-consistency?deep=true&refresh=true").json()
    assert deep["reachable"] is False and deep["inconsistent"] == 0
    r = admin_client.post("/api/ops/embedding-rebuild", json={})
    assert r.status_code == 503 and r.json()["code"] == "KB_UNREACHABLE"
    assert all(row(i).parse_status == "Parsed" for i in parsed)              # 什么都没动


def test_deleted_dataset_counts_as_missing_and_gets_repushed(admin_client, parsed, kb, monkeypatch):
    """知识库重装过、某个库被删了：真的 RAGFlow 客户端抛的是 RagflowError（带业务码），不是 KeyError。

    这种不能当成「连不上」：要记成「没有了」，接着对后面的，重新送的时候当成没送过。
    """
    from app.ragflow.client import RagflowError

    a, b, c = parsed
    gone = {row(a).kb_doc_id, row(b).kb_doc_id}
    real_status = kb.status

    def status(dataset_id, doc_id):
        if doc_id in gone:
            raise RagflowError("看文件状态：知识库（RAGFlow）说「You don't own the dataset」", code=102, status=200)
        return real_status(dataset_id, doc_id)

    monkeypatch.setattr(kb, "status", status)
    edit(c, chunk_count=99)                                                  # 排在后面的毛病不能被前面的挡住
    deep = admin_client.get("/api/ops/kb-consistency?deep=true&refresh=true").json()
    assert deep["reachable"] is True
    assert {i["id"]: i["reason"] for i in deep["items"]} == {str(a): "missing", str(b): "missing", str(c): "chunks"}
    assert all("You don't own" in i["detail"] for i in deep["items"] if i["reason"] == "missing")
    r = admin_client.post("/api/ops/embedding-rebuild", json={})
    assert r.status_code == 200, r.text
    assert (r.json()["documents"], r.json()["failed"]) == (3, 0)
    for i in (a, b):
        assert row(i).kb_doc_id and row(i).kb_doc_id not in gone and row(i).parse_status == "Parsed"
    assert admin_client.get("/api/ops/kb-consistency?deep=true&refresh=true").json()["inconsistent"] == 0


@pytest.mark.parametrize("kwargs", [
    {},                                  # 连不上、超时：没有业务码也没有 HTTP 状态
    {"status": 502},                     # 回的不是 JSON
    {"code": 502, "status": 502},        # 网关出错
    {"code": 109, "status": 200},        # 密钥不对
    {"code": 401, "status": 401},
    {"code": 100, "status": 200},        # RAGFlow 自己出错
])
def test_ragflow_trouble_is_still_unreachable(admin_client, parsed, kb, monkeypatch, kwargs):
    from app.ragflow.client import RagflowError

    def down(*a, **kw):
        raise RagflowError("看文件状态：出错了", **kwargs)

    monkeypatch.setattr(kb, "status", down)
    assert consistency.kb_answered_no(RagflowError("x", **kwargs)) is False
    deep = admin_client.get("/api/ops/kb-consistency?deep=true&refresh=true").json()
    assert deep["reachable"] is False and deep["inconsistent"] == 0
    assert admin_client.post("/api/ops/embedding-rebuild", json={}).status_code == 503
    assert all(row(i).kb_doc_id and row(i).parse_status == "Parsed" for i in parsed)


def test_deep_result_is_kept_per_database_and_expires(parsed, db, kb):
    report = consistency.check(db, kb, deep=True)
    consistency.keep(report)
    assert consistency.kept() is report
    report.at -= consistency.DEEP_KEEP_SECONDS + 1
    assert consistency.kept() is None
    consistency.forget()


# ── 模型在不在 ──────────────────────────────────────────────

@pytest.fixture()
def model(monkeypatch):
    seen: list[httpx.Request] = []
    state = {"mode": "ok"}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if state["mode"] == "down":
            raise httpx.ConnectError("refused")
        if state["mode"] == "slow":
            raise httpx.ReadTimeout("slow")
        if state["mode"] == "500":
            return httpx.Response(500)
        if state["mode"] == "html":
            return httpx.Response(200, text="<html>")
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "company-model", "max_model_len": 1048576}]})
        return httpx.Response(200 if request.url.host in state.get("up", ()) else 503, json={})

    monkeypatch.setattr(health, "http_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(goose_settings, "openai_host", "http://model.internal:8000")
    monkeypatch.setattr(goose_settings, "openai_api_key", "sk-x")
    monkeypatch.setattr(goose_settings, "goose_model", "company-model")
    return state, seen


def test_model_status(admin_client, model, set_config, monkeypatch):
    state, seen = model
    set_config("vision.enabled", "true")
    r = admin_client.get("/api/ops/model-status").json()
    assert r == {"mode": "openai", "online": True, "name": "company-model", "maxModelLen": 1048576, "vision": True,
                 "maxTokens": r["maxTokens"], "error": None}
    assert str(seen[-1].url) == "http://model.internal:8000/v1/models"
    assert seen[-1].headers["authorization"] == "Bearer sk-x"
    for mode, error in (("down", "连不上模型服务"), ("slow", "3 秒内没有响应"), ("500", "HTTP 500"),
                        ("html", "返回格式不认识")):
        state["mode"] = mode
        r = admin_client.get("/api/ops/model-status").json()
        assert r["error"] == error and r["online"] is (mode == "html"), mode
    monkeypatch.setattr(goose_settings, "openai_host", "")
    r = admin_client.get("/api/ops/model-status").json()
    assert r["online"] is False and "OPENAI_HOST" in r["error"]


def test_model_status_follows_the_settings_page(admin_client, model, set_config):
    _, seen = model
    set_config("model.chat.provider", "deepseek")
    set_config("model.chat.url", "https://other.test/v1")
    set_config("model.chat.name", "other-model")
    set_config("model.chat.api_key", "sk-other")
    r = admin_client.get("/api/ops/model-status").json()
    assert r["name"] == "other-model" and r["online"] is True
    assert str(seen[-1].url) == "https://other.test/v1/models" and seen[-1].headers["authorization"] == "Bearer sk-other"


def test_system_health(admin_client, model, files_root):
    h = admin_client.get("/api/ops/health").json()
    assert set(h) == {"database", "knowledgeBase", "files", "model", "goose", "backup", "ok"}
    assert h["database"] == {"ok": True, "detail": "SQLite（本机试用）"}
    assert h["knowledgeBase"]["ok"] is False and "假知识库" in h["knowledgeBase"]["detail"]
    assert h["files"]["ok"] is True and str(files_root) in h["files"]["detail"]
    assert h["model"] == {"ok": True, "detail": "company-model"}
    assert h["goose"]["runner"] == "local" and h["goose"]["ok"] is True
    assert h["backup"]["ok"] is False and "SQLite" in h["backup"]["detail"]
    assert h["ok"] is False


def test_health_warns_about_shell_without_isolation(admin_client, model, monkeypatch):
    monkeypatch.setattr(goose_settings, "goose_developer_tools", ["shell"])
    g = admin_client.get("/api/ops/health").json()["goose"]
    assert g["ok"] is False and "GOOSE_DEVELOPER_TOOLS" in g["detail"]


# ── 远程接入一览 ────────────────────────────────────────────

def test_remote_access_lists_bindings_and_recent_logins(admin_client, make_user, login_as):
    user = make_user("zhang", display_name="张三")
    r = admin_client.post(f"/api/users/{user.id}/terminals", json={"terminalId": "pc-zhang", "name": "张三的电脑"})
    assert r.status_code < 300, r.text
    login_as("zhang", terminal_id="pc-zhang")
    body = admin_client.get("/api/ops/remote-access").json()
    (b,) = body["bindings"]
    assert b["terminalId"] == "pc-zhang" and b["name"] == "张三的电脑" and b["isActive"] is True
    assert b["username"] == b["user"] == "zhang" and b["displayName"] == b["display"] == "张三"
    assert b["online"] is True and b["lastSeenAt"] is not None
    assert {"at", "username", "result", "ip", "terminalId"} == set(body["recentLogins"][0])
    assert body["recentLogins"][0]["username"] == "zhang" and body["recentLogins"][0]["terminalId"] == "pc-zhang"


# ── 助手工具那一页 ──────────────────────────────────────────

def test_tools_health_probes_each_service(admin_client, model, set_config):
    state, seen = model
    state["up"] = ("sandbox", "office", "searxng")
    set_config("assistant.epo_api_key", "k")
    set_config("assistant.epo_secret_api_key", "s")
    h = admin_client.get("/api/ops/tools/health").json()
    assert {"sandbox", "search", "hazchem", "office", "epo", "vision", "browser", "dwsim", "imagegen",
            "imagegenSet", "memory"} <= set(h)
    assert (h["sandbox"], h["office"], h["search"], h["browser"], h["dwsim"]) == (True, True, True, False, False)
    assert h["imagegenSet"] is False and h["imagegen"] is False and h["epo"] is True
    assert set(h["memory"]) == {"users", "total"}
    urls = {str(r.url) for r in seen}
    assert {"http://sandbox:8000/health", "http://office:3000/health", "http://searxng:8080/healthz",
            "http://browser:8100/health"} <= urls
    set_config("assistant.image_gen_url", "http://imagegen:8003/")
    state["up"] = ("imagegen",)
    h = admin_client.get("/api/ops/tools/health").json()
    assert h["imagegenSet"] is True and h["imagegen"] is True and h["sandbox"] is False


def test_tools_stats_counts_last_week_from_audit(admin_client, db):
    from app.core.audit import write_audit
    from app.core.db import utcnow
    from app.modules.accounts.models import AuditLog
    from datetime import timedelta

    write_audit("qa.tool", username="zhang", detail={"tool": "web_search", "ms": 300})
    write_audit("qa.tool", "Failed", username="zhang", detail={"tool": "web_search", "ms": 100})
    write_audit("tool.web_search", username="zhang", detail={"query": "x"})        # 工具自己另记的明细，不重复数
    write_audit("qa.tool", username="li", detail={"tool": "search_documents", "ms": 50})
    write_audit("tool.denied", "Denied", username="li")
    write_audit("qa.tool", username="old", detail={"tool": "open_webpage"})
    db.execute(AuditLog.__table__.update().where(AuditLog.username == "old").values(at=utcnow() - timedelta(days=8)))
    db.commit()
    s = admin_client.get("/api/ops/tools/stats").json()
    assert s["total"] == 3 and s["asks"] == 0
    assert s["tools"] == [{"tool": "web_search", "calls": 2, "failed": 1, "avgMs": 200},
                          {"tool": "search_documents", "calls": 1, "failed": 0, "avgMs": 50}]
    assert isinstance(s["files"], list) and set(s["delegate"]) == {"runs", "avgTasks", "failedPct"}


def test_test_search_redacts_and_reports(admin_client, monkeypatch):
    from app.tools import outbound

    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.params["q"])
        return httpx.Response(200, json={
            "results": [{"title": "t", "url": "https://a.example/1", "content": "c", "engine": "bing"},
                        {"title": "t2", "url": "https://a.example/2", "content": "c", "engine": "bing"}],
            "unresponsive_engines": [["baidu", "timeout"]]})

    monkeypatch.setattr(outbound, "http_transport", httpx.MockTransport(handler))
    r = admin_client.post("/api/ops/tools/test-search", json={"query": "加氢反应釜 报价 12.5万元"}).json()
    assert r["ok"] is True and r["count"] == 2 and r["engines"] == {"bing": 2}
    assert r["failed"] == [{"engine": "baidu", "reason": "timeout"}] and r["error"] is None
    assert r["query"] == asked[0] and len(r["hits"]) == 2 and "seconds" in r
    assert isinstance(r["redacted"], bool)

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(outbound, "http_transport", httpx.MockTransport(down))
    r = admin_client.post("/api/ops/tools/test-search", json={"query": "x"}).json()
    assert r["ok"] is False and r["error"]


def test_test_epo_without_keys(admin_client, set_config, monkeypatch):
    assert admin_client.post("/api/ops/tools/test-epo").json() == {"ok": False, "error": "还没填密钥"}
    set_config("assistant.epo_api_key", "k")
    set_config("assistant.epo_secret_api_key", "s")
    from app.tools import literature

    tried = []
    monkeypatch.setattr(literature, "check_patent_key", lambda key, secret: tried.append((key, secret)) or len(tried) == 1)
    assert admin_client.post("/api/ops/tools/test-epo").json() == {"ok": True}
    assert admin_client.post("/api/ops/tools/test-epo").json() == {"ok": False}
    assert tried == [("k", "s"), ("k", "s")]
