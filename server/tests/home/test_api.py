"""首页的接口：今天（系统台词 / 模型写 / 模型慢 / 换一批）、天气、资料库今天新增、这周我做成了。"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx

from app.core import db as core_db
from app.core.db import utcnow
from app.modules.chat.models import QaMessage, QaSession
from app.modules.home import brief, service, weather

CN = timezone(timedelta(hours=8))


def test_today_uses_system_lines_without_starting_goose(auth_client, model):
    c = auth_client(role="presales", display_name="张工")
    with core_db.session_scope() as s:
        for i in range(6):
            s.add(QaSession(user_id=c.user.id, company_id=c.user.company_id, title=f"对话 {i}",
                            updated_at=utcnow() - timedelta(minutes=10 - i)))
        s.add(QaSession(user_id=c.user.id, company_id=c.user.company_id, title="删掉的", hidden_at=utcnow()))
    r = c.get("/api/home/today").json()
    assert r["name"] == "张工" and r["generated"] is False and r["pending"] is False
    assert r["lines"]["morning"] == {"title": "早，张工 ☀️", "sub": "新的一天，先喝杯水，慢慢进入状态。"}
    assert set(r["lines"]) == set(brief.SLOTS)
    assert r["recent"] == ["对话 5", "对话 4", "对话 3", "对话 2"]
    assert r["offWork"] == "18:00" and r["refreshLeft"] == 3 and r["work"] == []
    assert r["date"] == datetime.now(CN).strftime("%Y-%m-%d")
    assert model.prompts == [] and model.sessions == []          # 默认不让模型写：不为打开首页去起 goose
    assert auth_client(role="customer", kind="Customer").get("/api/home/today").status_code == 200


def test_today_model_writes_and_result_is_cached(auth_client, model, set_config):
    set_config("home.brief_model", "on")
    extra = brief.Candidate("X1", "price", "📈", "+6.2%", "up", "C276 板材从 268 到 285", "C276 涨价了", "细节", "看看", "问")
    provider = lambda db, me, hay, now: [extra]  # noqa: E731
    service.register_candidates(provider)
    try:
        model.reply = lambda text: json.dumps({
            "lines": {"noon": {"title": "中午了，吃点热乎的 🍜", "sub": "天冷，多喝点汤。"},
                      "morning": {"title": "反应釜没炸吧", "sub": "哈哈"}},
            "work": [{"id": "X1", "title": "C276 涨了", "action": "重算"}, {"id": "编的"}]}, ensure_ascii=False)
        c = auth_client(role="presales", display_name="张工")
        r = c.get("/api/home/today").json()
        assert r["generated"] is True and r["pending"] is False
        assert r["lines"]["noon"]["title"] == "中午了，吃点热乎的 🍜"
        assert r["lines"]["morning"]["title"] == "早，张工 ☀️"            # 不得体的那段换成系统的
        assert [(w["id"], w["title"], w["badge"], w["action"]) for w in r["work"]] == [("X1", "C276 涨了", "+6.2%", "重算")]
        assert len(model.prompts) == 1 and "X1：C276 板材从 268 到 285" in model.prompts[0]
        assert model.sessions[0]["enabled_extensions"] == []             # 不带任何工具
        c.get("/api/home/today")
        assert len(model.prompts) == 1                                   # 今天那份存着，不再问

        # 换一批：每天最多 3 次
        for left in (2, 1, 0):
            assert c.get("/api/home/today?refresh=true").json()["refreshLeft"] == left
        assert len(model.prompts) == 4
        assert c.get("/api/home/today?refresh=true").json()["refreshLeft"] == 0
        assert len(model.prompts) == 4
    finally:
        service._candidate_providers.remove(provider)


def test_today_does_not_wait_for_a_slow_or_broken_model(auth_client, model, set_config, monkeypatch):
    set_config("home.brief_model", "on")
    monkeypatch.setattr(service, "WAIT_SECONDS", 0.05)
    model.delay = 0.4
    model.reply = lambda text: '{"lines":{"noon":{"title":"慢慢写好的","sub":"喝点水"}}}'
    c = auth_client(role="presales")
    # 开着应用的事件循环，后台那份才写得完
    with c:
        r = c.get("/api/home/today").json()
        assert r["pending"] is True and r["generated"] is False
        import time
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            r = c.get("/api/home/today").json()
            if r["generated"]:
                break
            time.sleep(0.05)
        assert r["generated"] is True and r["lines"]["noon"]["title"] == "慢慢写好的"

    model.delay = 0
    model.unavailable = "goose 没装"
    other = auth_client(role="presales")
    r = other.get("/api/home/today").json()
    assert r["generated"] is False and r["pending"] is False and r["lines"]["evening"]["title"] == "快下班了"


def test_doc_candidates_follow_what_the_user_can_search(auth_client, db):
    from app.core.deps import build_current_user
    from app.modules.documents.models import DocMetadata, Document, KnowledgeBase

    c = auth_client(permissions=["qa.internal"], classifications=["Internal", "Public"])
    me = build_current_user(db, c.user.id, check_session=False)
    now = datetime.now(CN)
    with core_db.session_scope() as s:
        kb = KnowledgeBase(name="私有库", tier="Private", company_id=c.user.company_id)
        from app.modules.accounts.models import Company

        elsewhere = Company(code="OTHER", name="别的公司")
        s.add(elsewhere)
        s.flush()
        other = KnowledgeBase(name="别家的", tier="Private", company_id=elsewhere.id)
        s.add_all([kb, other])
        s.flush()

        def doc(title, kb_id=None, **kw):
            kw.setdefault("review", "Approved")
            d = Document(kb_id=kb_id or kb.id, file_name=title + ".pdf", title=title, file_key="k",
                         uploaded_by_id=uuid.uuid4(), parse_status="Parsed", **kw)
            s.add(d)
            s.flush()
            return d

        mine = doc("华理高压釜技术协议")
        s.add(DocMetadata(document_id=mine.id, customer_name="华东理工", year=2026, device_type="高压釜", doc_category="技术协议"))
        doc("普通资料")
        doc("机密报价", classification="Confidential")
        doc("没审的", review="Pending")
        doc("下架的", is_withdrawn=True)
        doc("别家的资料", kb_id=other.id)
        doc("只给别的部门的", visibility="Departments")
        doc("上个月的", uploaded_at=utcnow() - timedelta(days=20))
    cands = service._doc_candidates(db, me, ["在跟华东理工的项目"], now)
    assert [(x.id, x.kind, x.badge) for x in cands] == [("D1", "doc", "新文件"), ("D2", "docs", "2 份")]
    assert "华东理工" in cands[0].title and "技术协议" in cands[0].facts
    assert "机密报价" not in cands[1].facts and "别家的资料" not in cands[1].facts
    assert "只给别的部门的" not in cands[1].facts
    assert service._doc_candidates(db, me, [], now)[0].kind == "docs"
    assert c.get("/api/home/docs-today").json() == {"count": 5}           # 今天入库、审过的、本公司的（和老系统一样不看密级）
    nobody = build_current_user(db, auth_client(permissions=[]).user.id, check_session=False)
    assert service._doc_candidates(db, nobody, [], now) == []


def _amap(seen):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        q = request.url.params
        if request.url.path.endswith("/config/district"):
            return httpx.Response(200, json={"status": "1", "districts": [{"adcode": "310000"}]})
        if q.get("extensions") == "base":
            return httpx.Response(200, json={"status": "1", "lives": [
                {"weather": "小雨", "temperature": "8.6", "windpower": "≤3"}]})
        return httpx.Response(200, json={"status": "1", "forecasts": [{"casts": [{"daytemp": "11", "nighttemp": "6"}]}]})
    return handler


def test_weather(auth_client, set_config):
    c = auth_client(role="presales")
    assert c.get("/api/home/weather").json() == {"ok": False}             # 没填城市
    seen: list[str] = []
    weather.set_transport(httpx.MockTransport(_amap(seen)))
    set_config("home.weather_city", "上海")
    set_config("home.weather_api_key", "k-123")
    w = c.get("/api/home/weather").json()
    assert w["ok"] is True
    assert (w["city"], w["temp"], w["min"], w["max"], w["kind"], w["label"], w["outfit"]) == ("上海", 9, 6, 11, "rain", "小雨", "rain")
    assert w["tip"] == "下雨了，路上慢点，记得带伞。" and w["veryHot"] is False
    assert len(seen) == 3 and all("k-123" in u for u in seen)
    c.get("/api/home/weather")
    assert len(seen) == 3                                                 # 半小时内不再去取


def test_weather_failure_is_quiet_and_remembered(auth_client, set_config):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, json={"status": "0", "info": "INVALID_USER_KEY"})

    weather.set_transport(httpx.MockTransport(handler))
    set_config("home.weather_city", "上海")
    set_config("home.weather_api_key", "bad")
    c = auth_client(role="presales")
    assert c.get("/api/home/weather").json() == {"ok": False}
    assert c.get("/api/home/weather").json() == {"ok": False}
    assert len(calls) == 1


def test_weather_key_never_reaches_the_log(auth_client, set_config, caplog):
    """高德报 403 / 超时这类错时，日志里不能出现带 key 的网址。"""
    import logging

    for i, handler in enumerate((lambda request: httpx.Response(403, text="quota"),
                                 lambda request: (_ for _ in ()).throw(httpx.ConnectTimeout("超时", request=request)),
                                 lambda request: httpx.Response(200, text="<html>不是 JSON</html>"))):
        weather.set_transport(httpx.MockTransport(handler))
        set_config("home.weather_city", f"上海{i}")              # 换个城市，绕开「取不到先记 10 分钟」
        set_config("home.weather_api_key", "secret-key-123")
        with caplog.at_level(logging.DEBUG):
            assert auth_client(role="presales").get("/api/home/weather").json() == {"ok": False}
    assert caplog.records and "secret-key-123" not in caplog.text
    assert "secret-key-123" not in "".join(str(r.args) + str(r.exc_info) for r in caplog.records)


def test_week_recap_counts_what_was_really_done(auth_client, db):
    from app.core.deps import build_current_user
    from app.tools.models import ToolMadeFile

    c = auth_client(role="presales")
    me = build_current_user(db, c.user.id, check_session=False)
    friday = datetime(2026, 11, 27, 15, 0, tzinfo=CN)
    in_week = datetime(2026, 11, 25, 10, 0, tzinfo=CN)
    with core_db.session_scope() as s:
        a = QaSession(user_id=c.user.id, company_id=c.user.company_id, title="中科科乐技术协议")
        b = QaSession(user_id=c.user.id, company_id=c.user.company_id, title="随便问问")
        s.add_all([a, b])
        s.flush()
        for i in range(3):
            s.add(QaMessage(session_id=a.id, question=f"q{i}", at=in_week + timedelta(minutes=i),
                            payload={"steps": [{"tool": "search_knowledge"}, {"tool": "think"}]}))
        s.add(QaMessage(session_id=b.id, question="q", at=in_week, payload={"steps": [{"tool": "web_search"}]}))
        s.add(QaMessage(session_id=b.id, question="上周的", at=in_week - timedelta(days=7)))
        s.add(ToolMadeFile(user_id=c.user.id, session_id=str(a.id), file_id="f1", name="协议.docx", kind="docx",
                           created_at=in_week))
    w = service.this_week(db, me, friday)
    assert w == {"show": True, "from": "2026-11-23", "to": "2026-11-27", "questions": 4, "files": 1, "lookups": 4,
                 "hardest": {"title": "中科科乐技术协议", "rounds": 3, "files": 1}}
    assert service.this_week(db, me, datetime(2026, 11, 25, 15, 0, tzinfo=CN))["show"] is False       # 周三不出
    r = c.get("/api/home/week")
    assert r.status_code == 200 and set(r.json()) == {"show", "from", "to", "questions", "files", "lookups", "hardest"}


def test_weather_only_connects_to_public_addresses(auth_client, set_config):
    from app.tools import outbound

    sent, asked = [], []
    outbound.set_fetcher(outbound.WebFetcher(transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200, json={})),
                                             resolver=lambda host, port: asked.append(host) or ["10.0.0.5"]))
    try:
        set_config("home.weather_city", "上海内网")
        set_config("home.weather_api_key", "k-123")
        assert auth_client(role="presales").get("/api/home/weather").json() == {"ok": False}
        assert asked == ["restapi.amap.com"] and sent == []
    finally:
        outbound.set_fetcher(None)
