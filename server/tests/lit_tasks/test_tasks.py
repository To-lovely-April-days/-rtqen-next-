"""文献任务：开、看、停的接口，和后台那条流水（假论文库、假下载、假模型）。"""
from __future__ import annotations

import asyncio
import io
import json
import uuid

import httpx
import pytest
from sqlalchemy import select

from app.core import db as core_db
from app.modules.chat.models import QaMessage, QaSession
from app.modules.lit_tasks import fetch, sources, worker
from app.modules.lit_tasks.models import LitTask

SPEC = {"topic": "PA66 连续缩聚的温度和压力", "keywords": ["nylon 66 polycondensation", "华东理工 尼龙66 300万元"],
        "fields": ["温度", "压力"], "purpose": "预缩聚釜选型参考", "maxPapers": 10, "maxFull": 5, "minutes": 10}

FULL_TEXT = "[第 1 页]\n" + "The prepolymerization was carried out at 230 °C and 1.7 MPa. " * 8


def _session(user, payload=None):
    with core_db.session_scope() as s:
        sess = QaSession(user_id=user.id, company_id=user.company_id, title="调研")
        s.add(sess)
        s.flush()
        m = QaMessage(session_id=sess.id, question="调研一下 PA66", answer="建议开文献任务", payload=payload)
        s.add(m)
        s.flush()
        return str(sess.id), str(m.id)


def _work(n, title, abstract, pdf=None):
    words = abstract.split()
    return {"id": f"https://openalex.org/W{1000 + n}", "doi": f"https://doi.org/10.1/x{n}", "display_name": title,
            "publication_year": 2021, "cited_by_count": n,
            "primary_location": {"source": {"display_name": "Polymer"}},
            "abstract_inverted_index": {w: [i] for i, w in enumerate(words)},
            "best_oa_location": {"pdf_url": pdf} if pdf else None, "open_access": {"is_oa": bool(pdf)}}


class FakeFetcher(fetch.BinaryFetcher):
    def __init__(self):
        super().__init__()
        self.urls: list[str] = []

    def get_bytes(self, url, *, cap, accept="*/*", seconds=90.0, hops=5):
        self.urls.append(url)
        if "paywall" in url:
            return 403, b"", "text/html"
        return 200, b"%PDF-1.4 fake", "application/pdf"


@pytest.fixture()
def outside(monkeypatch):
    """假的论文库和下载。返回一个记录：发给论文库的检索词、下过的网址。"""
    seen = {"queries": [], "fetcher": FakeFetcher()}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.openalex.org"
        seen["queries"].append(request.url.params.get("search"))
        return httpx.Response(200, json={"results": [
            _work(1, "Continuous polycondensation of nylon 66", "prepolymer at 230 °C and 1.7 MPa in a tubular reactor for nylon",
                  "https://repo.example.org/a.pdf"),
            _work(2, "Nylon 66 melt viscosity", "viscosity of nylon melt measured at 280 °C under shear for a long time here",
                  "https://paywall.example.org/b.pdf"),
            _work(3, "Cooking with nylon pans", "a study about kitchen ware and nothing about polymerization at all ok"),
        ]})

    sources.set_transport(httpx.MockTransport(handler))
    fetch.set_fetcher(seen["fetcher"])
    monkeypatch.setattr(fetch, "pdf_pages_text", lambda data, *a, **k: (FULL_TEXT, 7))
    return seen


def _reply(text: str) -> str:
    if "逐篇判断" in text:
        return '[{"n":1,"relevant":true,"why":"讲连续缩聚条件"},{"n":2,"relevant":true,"why":"讲熔体"},{"n":3,"relevant":false,"why":"无关"}]'
    if "从这篇文献里摘出" in text:
        if "kitchen" in text:
            return '{"rows":[],"note":"无关"}'
        if "viscosity" in text:
            return '{"rows":[{"温度":"280 °C","压力":"9.9 MPa"}],"note":"熔体粘度"}'
        return '{"rows":[{"温度":"230 °C","压力":"1.7 MPa","page":"1"}],"note":"预缩聚条件"}'
    if "写文献调研的结论" in text:
        return "结论：预缩聚一般在 230 °C、1.7 MPa 左右 [1]。\n### 条件范围（读了全文的 1 篇）\n- 温度：230 °C [1]\n本结论根据公开文献整理，正式设计以有资质的设计单位为准。"
    return "好的"


def test_create_list_get_stop_rules(auth_client, db):
    c = auth_client(permissions=["qa.internal"])
    sid, mid = _session(c.user, {"kind": "assistant", "artifacts": [{"kind": "lit_offer", "spec": SPEC, "taskId": None}]})
    assert c.post("/api/lit-tasks", json={"sessionId": str(uuid.uuid4()), "spec": SPEC}).status_code == 404
    r = c.post("/api/lit-tasks", json={"sessionId": sid, "spec": {"topic": " "}})
    assert (r.status_code, r.json()["code"]) == (400, "BAD_REQUEST")

    r = c.post("/api/lit-tasks", json={"sessionId": sid, "offerMessageId": mid, "spec": {**SPEC, "maxPapers": 999}})
    assert r.status_code == 200, r.text
    t = r.json()
    assert (t["status"], t["title"], t["spec"]["maxPapers"], t["sessionId"]) == ("Queued", SPEC["topic"], 60, sid)
    assert t["progress"]["stage"] == "search" and t["progress"]["items"] == [] and t["resultMessageId"] is None
    # 出卡片的那条回答记上了任务编号
    db.expire_all()
    assert db.get(QaMessage, uuid.UUID(mid)).payload["artifacts"][0]["taskId"] == t["id"]

    assert [x["id"] for x in c.get(f"/api/lit-tasks?sessionId={sid}").json()] == [t["id"]]
    assert [x["id"] for x in c.get("/api/lit-tasks?active=true").json()] == [t["id"]]
    assert c.get(f"/api/lit-tasks/{t['id']}").json()["status"] == "Queued"
    other = auth_client(permissions=["qa.internal"])
    assert other.get(f"/api/lit-tasks/{t['id']}").status_code == 404           # 只看得到自己的
    assert other.get("/api/lit-tasks").json() == []

    c.post("/api/lit-tasks", json={"sessionId": sid, "spec": SPEC})
    c.post("/api/lit-tasks", json={"sessionId": sid, "spec": SPEC})
    r = c.post("/api/lit-tasks", json={"sessionId": sid, "spec": SPEC})
    assert (r.status_code, r.json()["code"]) == (400, "TOO_MANY")

    # 还在排队的直接取消
    s = c.post(f"/api/lit-tasks/{t['id']}/stop").json()
    assert (s["status"], s["error"]) == ("Failed", "还没开始就取消了") and s["finishedAt"]
    assert c.post("/api/lit-tasks", json={"sessionId": sid, "spec": SPEC}).status_code == 200

    customer = auth_client(role="customer", kind="Customer")
    csid, _ = _session(customer.user)
    assert customer.post("/api/lit-tasks", json={"sessionId": csid, "spec": SPEC}).status_code == 403


def _create(c, sid, mid=None, spec=None):
    r = c.post("/api/lit-tasks", json={"sessionId": sid, "offerMessageId": mid, "spec": spec or SPEC})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_pipeline_runs_all_stages_and_adds_answer_to_the_conversation(auth_client, db, model, outside, set_config):
    set_config("assistant.redact_names", "华东理工")
    model.reply = _reply
    c = auth_client(permissions=["qa.internal"])
    sid, mid = _session(c.user)
    tid = _create(c, sid, mid)
    asyncio.run(worker.run_task(uuid.UUID(tid)))

    t = c.get(f"/api/lit-tasks/{tid}").json()
    assert t["status"] == "Done" and t["error"] is None and t["startedAt"] and t["finishedAt"]
    p = t["progress"]
    assert (p["stage"], p["found"], p["relevant"], p["fullWanted"], p["downloaded"], p["read"]) == ("done", 3, 2, 2, 1, 1)
    assert p["sandbox"] is False and any("专利检索还没配置" in n for n in p["notes"])
    assert p["logs"][0]["text"] == "做完了"
    items = {i["n"]: i for i in p["items"]}
    assert set(items) == {1, 2}                                            # 不相关的那篇不给界面
    assert items[1]["full"] is True and items[1]["rows"] == [{"温度": "230 °C", "压力": "1.7 MPa", "page": "1"}]
    assert items[2]["full"] is False and items[2]["rows"] == [{"温度": "280 °C", "压力": "—"}]   # 摘要里没有 9.9：不进表

    # 发到外网的关键词先隐去客户名、金额
    assert outside["queries"] == ["nylon 66 polycondensation", "某客户 尼龙66 某金额"]
    assert outside["fetcher"].urls == ["https://repo.example.org/a.pdf", "https://paywall.example.org/b.pdf"]
    # 问模型的三件事：筛选一次、摘条件两次（全文一篇、摘要一篇）、结论一次；都是不带工具的临时会话
    kinds = ["筛选" if "逐篇判断" in x else "摘" if "从这篇文献里摘出" in x else "结论" for x in model.prompts]
    assert kinds == ["筛选", "摘", "摘", "结论"]
    assert all(s["enabled_extensions"] == [] for s in model.sessions)
    assert "[第 1 页]" in model.prompts[1] and "只读了摘要" in model.prompts[3]

    # 做完往发起的那条对话里加一条回答
    db.expire_all()
    task = db.get(LitTask, uuid.UUID(tid))
    msg = db.get(QaMessage, task.result_message_id)
    assert t["resultMessageId"] == str(msg.id) and str(msg.session_id) == sid and msg.question == ""
    assert msg.answer.startswith("结论：预缩聚一般在 230 °C")
    arts = msg.payload["artifacts"]
    result = arts[0]
    assert result["kind"] == "lit_result" and result["taskId"] == tid and result["fields"] == ["温度", "压力"]
    assert result["stopped"] is False and result["stats"]["full"] == 1 and result["stats"]["abstractOnly"] == 1
    assert [(r["n"], r["full"], r["values"]) for r in result["rows"]] == [
        (1, True, {"温度": "230 °C", "压力": "1.7 MPa"}), (2, False, {"温度": "280 °C", "压力": "—"})]
    assert [a["kind"] for a in arts[1:]] == ["file", "file"]
    assert [u["section"] for u in msg.payload["evidence"]["used"]] == ["全文", "摘要"]
    assert msg.payload["litTaskId"] == tid
    # 对话的历史里看得到这条回答（没有问题的那一句）
    turns = c.get(f"/api/qa-sessions/{sid}").json()
    assert turns[-1]["answer"].startswith("结论：") and turns[-1]["question"] == ""

    # 助手也得知道结果：下一问把结论和对比表附给模型，只附一次
    from app.modules.chat import service as chat_service
    from app.modules.lit_tasks import context
    assert context.prompt_context in chat_service._prompt_context
    from app.core.deps import build_current_user
    me = build_current_user(db, c.user.id, check_session=False)
    told = chat_service.prompt_context(me, uuid.UUID(sid), {})
    assert "结论：预缩聚一般在 230 °C" in told and "[1] " in told and "温度=230 °C；压力=1.7 MPa；第 1 页" in told
    assert "读了全文" in told and "只读了摘要" in told and "温度=280 °C；压力=—" in told
    assert chat_service.prompt_context(me, uuid.UUID(sid), {}) == ""
    assert c.get(f"/api/lit-tasks/{tid}").json()["progress"]["stage"] == "done"      # 记「附过了」不动进度

    # 两个文件：能下、能打开，只有本人能下
    from docx import Document
    from openpyxl import load_workbook

    x = c.get(arts[1]["url"])
    assert x.status_code == 200 and "attachment" in x.headers["content-disposition"]
    ws = load_workbook(io.BytesIO(x.content))["条件对比"]
    assert [cell.value for cell in ws[1]][:6] == ["编号", "来源", "年份", "标题", "温度", "压力"]
    assert ws.max_row == 3 and ws["E2"].value == "230 °C" and ws["H3"].value == "只读了摘要"
    d = c.get(arts[2]["url"])
    doc = Document(io.BytesIO(d.content))
    assert doc.paragraphs[0].text == SPEC["topic"] and len(doc.tables[0].rows) == 3
    assert auth_client(permissions=["qa.internal"]).get(arts[1]["url"]).status_code == 404
    assert c.get(f"/api/lit-tasks/{tid}/files/exe").status_code == 404


def test_stop_while_running_still_summarises_what_was_read(auth_client, db, model, outside):
    c = auth_client(permissions=["qa.internal"])
    sid, _ = _session(c.user)
    tid = _create(c, sid)

    def reply(text: str) -> str:
        if "逐篇判断" in text:                          # 筛选到一半，用户点了「停下」
            assert c.post(f"/api/lit-tasks/{tid}/stop").json()["status"] == "Stopping"
        return _reply(text)

    model.reply = reply
    asyncio.run(worker.run_task(uuid.UUID(tid)))
    t = c.get(f"/api/lit-tasks/{tid}").json()
    assert t["status"] == "Done"
    assert t["progress"]["downloaded"] == 0 and t["progress"]["read"] == 0          # 后面下全文、读全文都跳过了
    db.expire_all()
    msg = db.get(QaMessage, db.get(LitTask, uuid.UUID(tid)).result_message_id)
    assert msg.answer.startswith("（你点了停下，下面按已经读到的 2 篇整理）")           # 还是按读到的（摘要）整理出来
    assert msg.payload["artifacts"][0]["stopped"] is True


def test_model_down_degrades_instead_of_failing(auth_client, db, model, outside):
    model.unavailable = "goose 起不来"
    c = auth_client(permissions=["qa.internal"])
    sid, _ = _session(c.user)
    tid = _create(c, sid)
    asyncio.run(worker.run_task(uuid.UUID(tid)))
    t = c.get(f"/api/lit-tasks/{tid}").json()
    assert t["status"] == "Done" and t["progress"]["relevant"] == 3        # 判断不了的先当相关
    db.expire_all()
    msg = db.get(QaMessage, db.get(LitTask, uuid.UUID(tid)).result_message_id)
    assert "结论这次没写成，请直接看表" in msg.answer


def test_nothing_found_and_source_down(auth_client, db, model):
    sources.set_transport(httpx.MockTransport(lambda request: httpx.Response(503)))
    c = auth_client(permissions=["qa.internal"])
    sid, _ = _session(c.user)
    tid = _create(c, sid)
    asyncio.run(worker.run_task(uuid.UUID(tid)))
    t = c.get(f"/api/lit-tasks/{tid}").json()
    assert t["status"] == "Done" and t["progress"]["found"] == 0
    assert any("论文库没连上" in log["text"] for log in t["progress"]["logs"])
    db.expire_all()
    msg = db.get(QaMessage, db.get(LitTask, uuid.UUID(tid)).result_message_id)
    assert msg.answer.startswith("这次没读到能用的文献") and len(msg.payload["artifacts"]) == 1
    assert model.prompts == []


def test_restart_marks_running_tasks_failed_and_disabled_owner_fails(auth_client, db, model, outside):
    c = auth_client(permissions=["qa.internal"])
    sid, _ = _session(c.user)
    running, stopping, queued = _create(c, sid), _create(c, sid), _create(c, sid)
    with core_db.session_scope() as s:
        s.get(LitTask, uuid.UUID(running)).status = "Running"
        s.get(LitTask, uuid.UUID(stopping)).status = "Stopping"
    assert worker.fail_interrupted() == 2
    rows = {x["id"]: x for x in c.get(f"/api/lit-tasks?sessionId={sid}").json()}
    assert (rows[running]["status"], rows[running]["error"]) == ("Failed", "服务重启时中断了，可以重新开一个")
    assert rows[stopping]["status"] == "Failed" and rows[queued]["status"] == "Queued"

    # 排着的任务，轮到时开任务的人已经停用了：记失败，不去问模型
    from app.modules.accounts.models import AppUser

    with core_db.session_scope() as s:
        s.get(AppUser, c.user.id).is_active = False
    asyncio.run(worker.run_task(uuid.UUID(queued)))
    db.expire_all()
    t = db.get(LitTask, uuid.UUID(queued))
    assert t.status == "Failed" and t.error and model.prompts == []


def test_one_at_a_time_through_the_background_loop(app, make_user, login_as, model, outside):
    """真的起着后台循环：开两个，一个一个做完。"""
    import time

    from fastapi.testclient import TestClient

    model.reply = _reply
    user = make_user("li", permissions=["qa.internal"])
    sid, _ = _session(user)
    with TestClient(app) as c:
        r = c.post("/api/auth/login", json={"username": "li", "password": "Passw0rd-test", "terminalId": "t1"})
        c.headers.update({"Authorization": f"Bearer {r.json()['token']}", "X-Terminal-Id": "t1"})
        a, b = _create(c, sid), _create(c, sid)
        deadline = time.monotonic() + 20
        from sqlalchemy.exc import OperationalError

        rows: dict = {}
        while time.monotonic() < deadline:
            try:
                rows = {x["id"]: x["status"] for x in c.get(f"/api/lit-tasks?sessionId={sid}").json()}
            except OperationalError:           # 测试用的内存库同一时刻只让一个连接碰一张表，撞上了再看一次
                time.sleep(0.02)
                continue
            assert not (rows[a] in ("Running", "Stopping") and rows[b] in ("Running", "Stopping"))
            if rows[a] == rows[b] == "Done":
                break
            time.sleep(0.02)
        assert rows == {a: "Done", b: "Done"}
    with core_db.session_scope() as s:
        done = s.scalars(select(LitTask).order_by(LitTask.finished_at)).all()
        assert [str(t.id) for t in done] == [a, b] and done[0].finished_at <= done[1].started_at


def test_propose_tool_gives_an_offer_card(app, db, make_user):
    from app.core.deps import build_current_user
    from app.modules.lit_tasks import tools as lit_tools
    from app.tools.base import TOOLS, ToolContext, ToolProblem

    assert "propose_lit_task" in TOOLS
    me = build_current_user(db, make_user(permissions=["qa.internal"]).id, check_session=False)
    ctx = ToolContext(me=me, db=db, conv=None, kb=None, call_id="c1")
    out = lit_tools.propose_lit_task(ctx, {"topic": "PA66 连续缩聚", "keywords": "nylon 66、尼龙66", "fields": ["温度", "压力"],
                                           "sources": ["paper"], "max_papers": 500, "max_full": 0, "why": "要看很多篇"})
    (card,) = out.cards
    assert card["kind"] == "lit_offer" and card["taskId"] is None and card["patentsReady"] is False
    assert card.pop("draft") == "c1"                       # 卡片编号：重新打开对话时靠它用我们存的那份（带 taskId）
    assert card["spec"] == {"topic": "PA66 连续缩聚", "keywords": ["nylon 66", "尼龙66"], "papers": True, "patents": False,
                            "maxPapers": 60, "maxFull": 0, "minutes": 30, "fields": ["温度", "压力"], "purpose": ""}
    assert "不要再调用检索工具" in out.text and json.dumps(card, ensure_ascii=False)
    with pytest.raises(ToolProblem):
        lit_tools.propose_lit_task(ctx, {"topic": " ", "keywords": [], "fields": []})


def test_reopened_conversation_keeps_the_started_task_on_the_offer_card(auth_client, db):
    """点了「开始」再重新打开对话：goose 重发的卡是工具当时的原样（taskId 空），要以我们存的那份为准，
    不然卡片又变回「开始文献任务」的按钮，再点一次就开了重复的任务。"""
    from app.core.deps import build_current_user
    from app.goose.translate import ReplayTurn
    from app.modules.chat import service as chat_service
    from app.modules.lit_tasks import tools as lit_tools
    from app.tools.base import ToolContext

    c = auth_client(permissions=["qa.internal"])
    me = build_current_user(db, c.user.id, check_session=False)
    out = lit_tools.propose_lit_task(ToolContext(me=me, db=db, conv=None, kb=None, call_id="call-9"),
                                     {"topic": SPEC["topic"], "keywords": ["nylon 66"], "fields": ["温度", "压力"]})
    (card,) = out.cards
    sid, mid = _session(c.user, {"kind": "assistant", "prompt": 0, "artifacts": [json.loads(json.dumps(card))]})
    t = c.post("/api/lit-tasks", json={"sessionId": sid, "offerMessageId": mid, "spec": card["spec"]}).json()

    db.expire_all()
    rows = chat_service.message_rows(db, uuid.UUID(sid))
    replay = [ReplayTurn(question="调研一下 PA66", answer="建议开文献任务",
                         payload={"kind": "assistant", "steps": [], "artifacts": [json.loads(json.dumps(card))]})]
    turns = chat_service.build_timeline(rows, replay, "2026-01-01T00:00:00+00:00")
    payload = json.loads(turns[-1]["payload"])
    (shown,) = [a for a in payload["artifacts"] if a["kind"] == "lit_offer"]
    assert shown["taskId"] == t["id"]
