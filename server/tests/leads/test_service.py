"""商机线索：找一轮的全过程（搜索、模型、打开原文都用假的）、到点才找、接口。"""
from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest

from app.core.db import utcnow
from app.modules.leads import rules, service as leads_service
from app.modules.leads.service import ModelUnavailable, beijing_today, service
from app.tools import outbound
from app.tools.outbound import Hit, SearchResult, SearchUnavailable


def day(offset: int) -> str:
    return (beijing_today() - timedelta(days=offset)).isoformat()


class World:
    """假的外面：搜索引擎、模型、网页。"""

    def __init__(self):
        self.results: dict[str, list[Hit]] = {}      # 搜索词里含这个词 → 结果
        self.failed: list[tuple[str, str]] = []
        self.search_down = False
        self.model_down = False
        self.verdict_type: dict[str, str] = {}       # 标题里含这个词 → 种类（没写的算 tender）
        self.pages: dict[str, str] = {}
        self.queries: list[str] = []
        self.prompts: list[str] = []
        self.opened: list[str] = []

    def search(self, url, query, engines, take, time_range):
        self.queries.append(query)
        assert (take, time_range) == (20, "month")
        if self.search_down:
            raise SearchUnavailable("connection refused")
        hits = [h for word, found in self.results.items() if word in query for h in found]
        return SearchResult(hits, list(self.failed))

    def complete(self, system, user):
        assert system == rules.JUDGE_SYSTEM
        self.prompts.append(user)
        if self.model_down:
            raise ModelUnavailable("模型没开")
        out = []
        for line in user.splitlines():
            head, _, rest = line.partition(". 标题：")
            if not head.isdigit():
                continue
            kind = next((t for word, t in self.verdict_type.items() if word in rest), "tender")
            out.append({"n": int(head), "type": kind, "buyer": "某某大学", "item": "反应釜", "region": "江苏南京", "date": "", "budget": ""})
        return "好的：" + json.dumps(out, ensure_ascii=False)

    def fetch(self, url):
        self.opened.append(url)
        return self.pages.get(url, "")


@pytest.fixture()
def world(app, tmp_path, monkeypatch, set_config):
    monkeypatch.setenv("FILES_ROOT", str(tmp_path / "files"))
    set_config("leads.keywords", "反应釜")
    w = World()
    service.reset()
    monkeypatch.setattr(service, "search", w.search)
    monkeypatch.setattr(service, "complete", w.complete)
    monkeypatch.setattr(service, "fetch_html", w.fetch)
    monkeypatch.setattr(service, "search_gap", 0)
    monkeypatch.setattr(service, "open_gap", 0)
    service.stop.clear()
    yield w
    service.reset()


def hit(url: str, title: str, snippet: str = "") -> Hit:
    return Hit(title, url, snippet, "360search")


def test_one_round(world):
    world.results["反应釜 招标公告"] = [
        hit("https://www.njtech.edu.cn/2026/1205/c1a2/page.htm", "南京工业大学实验反应釜采购项目招标公告", "采购实验反应釜 2 台"),
        hit(f"https://ggzy.example.gov.cn/jyxx/{day(3).replace('-', '')}/abcd.html", "某某市公共资源交易中心-高压反应釜采购公告"),
        hit("https://www.okcis.cn/a/1.html", "反应釜采购公告-转载", f"{day(5)[:4]}年{int(day(5)[5:7])}月{int(day(5)[8:])}日 - 采购反应釜"),
        hit("https://www.okcis.cn/a/2.html", "某厂反应釜检修劳务招标公告", "检修"),
        hit("https://www.1688.com/offer/1.html", "反应釜厂家直销招标公告"),                      # 卖东西的网站：直接不要
        hit("https://www.qianlima.com/gjxx/499864_24_4", "上海高压反应釜山东威海招标采购"),        # 汇总页：直接不要
        hit("https://www.zhangzhou.gov.cn/cms/html/zzsrmzf/2016-03-21/1234567.html", "反应釜项目环评二次公示"),   # 十年前的
        hit("https://www.jianyu360.cn/article/x.html", "南京工业大学实验反应釜采购项目招标公告 - 剑鱼标讯"),       # 同一条公告的转载
        hit("https://www.pxlihua.com/news/detail-1.html", "加氢装置反应釜采购招标公告", "现进行公开招标"),
        hit("https://www.eia-site.com/p/9.html", "聚合中试项目反应釜环评公示", "现予以公示"),
    ]
    world.failed = [("baidu", "timeout"), ("sogou", "CAPTCHA")]
    world.verdict_type = {"检修": "none", "环评": "eia"}
    world.pages["https://www.pxlihua.com/news/detail-1.html"] = f'<meta name="PubDate" content="{day(2)} 09:00"><p>加氢装置反应釜采购</p>'
    world.pages["https://www.okcis.cn/a/1.html"] = "<html><body>请登录</body></html>"

    assert service.refresh_if_due() is True
    assert world.queries == ["反应釜 招标公告", "反应釜 采购公告", "反应釜 采购意向", "反应釜 环境影响评价 公示"]

    leads = {x["url"]: x for x in service.leads()}
    assert set(leads) == {
        "https://www.njtech.edu.cn/2026/1205/c1a2/page.htm",
        f"https://ggzy.example.gov.cn/jyxx/{day(3).replace('-', '')}/abcd.html",
        "https://www.okcis.cn/a/1.html", "https://www.pxlihua.com/news/detail-1.html", "https://www.eia-site.com/p/9.html"} - (
        {"https://www.njtech.edu.cn/2026/1205/c1a2/page.htm"} if rules.too_old("2026-12-05", beijing_today()) else set())
    gov = leads[f"https://ggzy.example.gov.cn/jyxx/{day(3).replace('-', '')}/abcd.html"]
    assert (gov["date"], gov["dateBy"], gov["siteKind"], gov["type"], gov["keyword"]) == (day(3), "url", "official", "tender", "反应釜")
    assert (gov["buyer"], gov["item"], gov["region"], gov["site"]) == ("某某大学", "反应釜", "江苏南京", "ggzy.example.gov.cn")
    assert gov["id"] == rules.id_of(gov["url"]) and gov["foundAt"]
    agg = leads["https://www.okcis.cn/a/1.html"]            # 原文读不出日期：用摘要里的
    assert (agg["date"], agg["dateBy"], agg["siteKind"]) == (day(5), "text", "aggregator")
    page = leads["https://www.pxlihua.com/news/detail-1.html"]     # 摘要里没有：打开原文读到了
    assert (page["date"], page["dateBy"]) == (day(2), "page")
    eia = leads["https://www.eia-site.com/p/9.html"]        # 都认不出：照样收，标明没认出日期
    assert (eia["date"], eia["dateBy"], eia["type"]) == ("", "none", "eia")
    # 网址里有日期的不用打开原文；卖东西的、汇总页、同一条的转载根本没交给模型
    assert set(world.opened) == {"https://www.okcis.cn/a/1.html", "https://www.pxlihua.com/news/detail-1.html", "https://www.eia-site.com/p/9.html"}
    assert "1688" not in world.prompts[0] and "山东威海" not in world.prompts[0] and "剑鱼标讯" not in world.prompts[0]
    # 排的先后：有日期的新的在前，没认出日期的在最后
    order = [x["date"] for x in service.leads()]
    assert order == sorted([d for d in order if d], reverse=True) + [""]

    st = service.status()
    assert st["error"] is None and st["lastOk"] == st["lastTry"] and st["added"] == len(leads)
    assert st["enginesDown"] == ["baidu", "sogou"] and st["dropped"] >= 1        # 十年前的那条没收

    # 存成了文件，键名和老系统一样；重启（忘掉内存里那份）以后还在
    saved = json.loads(service.path().read_text(encoding="utf-8"))
    assert set(saved) == {"dateRules", "judgeRules", "leads", "seen", "status"}
    assert set(saved["leads"][0]) == {"id", "type", "title", "buyer", "item", "region", "date", "budget", "url", "site",
                                      "siteKind", "keyword", "foundAt", "dateBy"}
    service.reset()
    assert {x["url"] for x in service.leads()} == set(leads)

    # 刚找过：不到点不找；判过的网页下次搜到不再判
    asked = len(world.prompts)
    assert service.refresh_if_due() is False and len(world.prompts) == asked
    assert service.why_not_now().startswith("刚找过（0 分钟前）")


def test_seen_pages_are_not_judged_again(world, monkeypatch):
    world.results["反应釜 招标公告"] = [hit("https://www.eia-site.com/p/9.html", "某厂反应釜检修劳务招标公告")]
    world.verdict_type = {"检修": "none"}
    service.refresh_if_due()
    assert service.leads() == [] and len(world.prompts) == 1
    # 到了第二天：同一个网页还在搜索结果里，不再交给模型
    monkeypatch.setattr(leads_service, "_now", lambda: utcnow() + timedelta(hours=21))
    assert service.refresh_if_due() is True
    assert len(world.prompts) == 1 and service.status()["added"] == 0


def test_search_down_is_reported_and_retried_after_two_hours(world, monkeypatch):
    world.search_down = True
    assert service.refresh_if_due() is True
    st = service.status()
    assert st["error"] == "联网搜索连不上（connection refused）" and st["lastOk"] is None and st["lastTry"] is not None
    assert world.prompts == []
    assert service.refresh_if_due() is False                         # 没找成的，2 小时内不再试
    monkeypatch.setattr(leads_service, "_now", lambda: utcnow() + timedelta(hours=2, minutes=1))
    world.search_down = False
    world.results["反应釜 采购公告"] = [hit(f"https://x.gov.cn/art/{day(1).replace('-', '/')}/art_1.html", "某某研究院高压反应釜采购公告")]
    assert service.refresh_if_due() is True
    assert service.status()["error"] is None and len(service.leads()) == 1


def test_search_gives_up_after_four_failures_in_a_row(world, set_config):
    set_config("leads.keywords", "反应釜,高压釜,聚合装置")          # 12 次搜索
    world.search_down = True
    service.refresh_if_due()
    assert len(world.queries) == 4
    assert service.status()["error"].startswith("联网搜索连不上（")


def test_model_down_keeps_pages_for_next_round(world, monkeypatch):
    world.results["反应釜 招标公告"] = [hit(f"https://x.gov.cn/a/{i}0001.html", f"第{i}研究所反应釜采购项目招标公告") for i in range(30)]
    world.model_down = True
    service.refresh_if_due()
    assert service.status()["error"] == "模型现在判不了（没回应，或者回的话读不懂）"
    assert len(world.prompts) == 2 and service.leads() == []         # 连着两批没判出来就不往下试
    # 模型好了以后，这些网页还会再判（没被记成「判过的」）
    world.model_down = False
    monkeypatch.setattr(leads_service, "_now", lambda: utcnow() + timedelta(hours=3))
    service.refresh_if_due()
    assert len(service.leads()) == 30 and service.status()["error"] is None
    assert all(x["dateBy"] == "none" for x in service.leads())


def test_stored_leads_are_tidied_without_searching(world):
    """没到点、但存着的线索里有没核过日期的、有栏目页的：只整理，不去搜。"""
    now = utcnow()
    def lead(url, title, date, date_by):
        return {"id": rules.id_of(url), "type": "tender", "title": title, "buyer": "", "item": "", "region": "", "date": date,
                "budget": "", "url": url, "site": rules.host_of(url), "siteKind": "other", "keyword": "反应釜",
                "foundAt": now.isoformat(), "dateBy": date_by}
    state = {"dateRules": leads_service.DATE_RULES_NOW, "judgeRules": leads_service.JUDGE_RULES_NOW, "seen": [],
             "status": {"lastOk": now.isoformat(), "lastTry": now.isoformat(), "error": None, "added": 4, "enginesDown": []},
             "leads": [
                 lead("https://a.com/p/1.html", "甲公司反应釜采购公告", "", None),                       # 没核过：原文里写着是老的
                 lead("https://a.com/p/2.html", "乙公司反应釜采购公告", day(4), None),                   # 没核过：原文读不出，留原来的
                 lead("https://www.okcis.cn/syzz_pro/", "实验装置招标_实验装置招标采购公告", day(1), "text"),   # 栏目页
                 lead("https://a.com/p/3.html", "丙公司反应釜采购公告", day(200), "page"),               # 已经太早了
             ]}
    service.path().parent.mkdir(parents=True, exist_ok=True)
    service.path().write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    service.reset()
    world.pages["https://a.com/p/1.html"] = '<meta name="PubDate" content="2013-08-28">'
    assert service.refresh_if_due() is False
    assert world.queries == [] and world.prompts == []
    left = {x["url"]: (x["date"], x["dateBy"]) for x in service.leads()}
    assert left == {"https://a.com/p/2.html": (day(4), "text")}
    assert service.status()["dropped"] == 2 and service.status()["added"] == 4


def test_instructions_changed_rejudges_stored_leads(world):
    now = utcnow()
    def lead(n, title):
        url = f"https://x.gov.cn/art/{day(1).replace('-', '/')}/art_{n}.html"
        return {"id": rules.id_of(url), "type": "tender", "title": title, "buyer": "", "item": "", "region": "", "date": day(1),
                "budget": "", "url": url, "site": "x.gov.cn", "siteKind": "official", "keyword": "反应釜",
                "foundAt": now.isoformat(), "dateBy": "url"}
    state = {"dateRules": leads_service.DATE_RULES_NOW, "judgeRules": 1, "seen": [],
             "status": {"lastOk": now.isoformat(), "lastTry": now.isoformat(), "error": None, "added": 2, "enginesDown": []},
             "leads": [lead(1, "某厂加氢装置催化剂采购公告"), lead(2, "某大学高压反应釜采购公告")]}
    service.path().parent.mkdir(parents=True, exist_ok=True)
    service.path().write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    service.reset()
    world.verdict_type = {"催化剂": "none"}
    service.refresh_if_due()
    assert [x["title"] for x in service.leads()] == ["某大学高压反应釜采购公告"]
    assert json.loads(service.path().read_text(encoding="utf-8"))["judgeRules"] == leads_service.JUDGE_RULES_NOW
    assert world.queries == []


def test_disabled(world, set_config):
    set_config("leads.enabled", "off")
    assert service.refresh_if_due() is False and world.queries == []
    assert service.why_not_now() == "商机线索在后台关着"
    service.refresh_now()
    assert world.queries == []


def test_search_words_are_redacted_before_going_out(world, set_config, monkeypatch):
    """关键词里写了客户名：发出去之前换成泛称（走的是工具那块同一套隐去规则）。"""
    set_config("assistant.redact_names", "华东理工")
    set_config("leads.keywords", "华东理工反应釜")
    service.refresh_if_due()
    assert world.queries[0] == "某客户反应釜 招标公告" and not any("华东理工" in q for q in world.queries)


def test_pages_are_opened_through_the_public_only_fetcher(world, monkeypatch):
    """打开原文走的是工具那块的读取器：内网地址不连，读不出日期就当没有。"""
    monkeypatch.setattr(service, "fetch_html", None)
    monkeypatch.setattr(leads_service, "_raw", None)
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"},
                              content='<meta name="PubDate" content="2013-08-28"><form><p>正文</p></form>'.encode())

    monkeypatch.setattr(outbound, "http_transport", httpx.MockTransport(handler))
    assert service._page_date("http://10.0.0.5/a.html", beijing_today()) == ""
    assert service._page_date("http://127.0.0.1:8290/api/config", beijing_today()) == ""
    assert service._page_date("file:///etc/passwd", beijing_today()) == ""
    assert asked == []                                              # 一个都没连出去
    assert service._page_date("http://93.184.216.34/notice.html", beijing_today()) == "2013-08-28"
    assert len(asked) == 1
    monkeypatch.setattr(leads_service, "_raw", None)


def test_company_model_is_asked_in_openai_style(app, monkeypatch, set_config):
    from app.goose.settings import goose_settings

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"], seen["auth"], seen["body"] = str(request.url), request.headers.get("authorization"), json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "[]"}}]})

    monkeypatch.setattr(leads_service, "model_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(goose_settings, "openai_host", "")
    with pytest.raises(ModelUnavailable):
        leads_service._complete_with_company_model("s", "u")
    monkeypatch.setattr(goose_settings, "openai_host", "http://10.0.0.5:8000/")
    monkeypatch.setattr(goose_settings, "openai_api_key", "k-1")
    monkeypatch.setattr(goose_settings, "goose_model", "company-model")
    assert leads_service._complete_with_company_model("s", "u") == "[]"
    assert seen["url"] == "http://10.0.0.5:8000/v1/chat/completions" and seen["auth"] == "Bearer k-1"
    assert seen["body"]["model"] == "company-model" and [m["role"] for m in seen["body"]["messages"]] == ["system", "user"]
    # 系统设置里换了对话模型：这里也跟着换
    set_config("model.chat.url", "http://new.test/v1")
    set_config("model.chat.name", "new-model")
    set_config("model.chat.api_key", "k-2")
    assert leads_service._complete_with_company_model("s", "u") == "[]"
    assert (seen["url"], seen["auth"], seen["body"]["model"]) == ("http://new.test/v1/chat/completions", "Bearer k-2", "new-model")
    monkeypatch.setattr(leads_service, "model_transport", httpx.MockTransport(lambda r: httpx.Response(500)))
    with pytest.raises(ModelUnavailable):
        leads_service._complete_with_company_model("s", "u")


# ── 接口 ─────────────────────────────────────────────────

def test_api_view_and_permissions(world, auth_client, admin_client):
    world.results["反应釜 招标公告"] = [hit(f"https://x.gov.cn/art/{day(1).replace('-', '/')}/art_1.html", "某某研究院高压反应釜采购公告")]
    world.failed = [("baidu", "timeout")]
    sales = auth_client(role="presales")
    before = sales.get("/api/leads").json()
    assert before["note"] == "还没有找过。服务启动几分钟后会自动找第一轮，要几分钟。"
    assert (before["enabled"], before["canManage"], before["running"], before["leads"]) == (True, False, False, [])
    assert before["keywords"] == ["反应釜"] and before["maxAgeDays"] == 60
    assert before["counts"] == {"tender": 0, "plan": 0, "award": 0, "eia": 0}

    service.refresh_if_due()
    data = sales.get("/api/leads").json()
    assert set(data) == {"enabled", "canManage", "running", "keywords", "note", "lastTry", "lastOk", "error", "added",
                         "dropped", "maxAgeDays", "enginesDown", "counts", "leads"}
    assert data["counts"]["tender"] == 1 and data["added"] == 1 and data["enginesDown"] == ["百度"]
    assert data["note"].startswith("上次找是 ") and "新找到 1 条。每天自动找一轮。" in data["note"]
    assert data["note"].endswith("这几个搜索引擎上次没回应：百度，所以能搜到的会少一些。")
    assert data["leads"][0]["title"] == "某某研究院高压反应釜采购公告"
    assert admin_client.get("/api/leads").json()["canManage"] is True

    customer = auth_client(role="customer", kind="Customer")
    r = customer.get("/api/leads")
    assert (r.status_code, r.json()) == (403, {"code": "FORBIDDEN", "message": "你的账号看不了商机线索。"})
    r = sales.post("/api/leads/refresh")
    assert (r.status_code, r.json()["message"]) == (403, "手动找一轮要有系统设置的权限。")
    r = sales.put("/api/leads/keywords", json={"keywords": "高压釜"})
    assert (r.status_code, r.json()["message"]) == (403, "改关键词要有系统设置的权限。")


def test_api_keywords_and_refresh(world, admin_client, set_config):
    r = admin_client.put("/api/leads/keywords", json={"keywords": " 高压釜，加氢装置、高压釜\n釜 "})
    assert r.json() == {"keywords": ["高压釜", "加氢装置"]}
    assert admin_client.get("/api/leads").json()["keywords"] == ["高压釜", "加氢装置"]
    r = admin_client.put("/api/leads/keywords", json={"keywords": "  "})          # 空着：恢复默认的那几个
    assert r.json()["keywords"] == rules.keywords(rules.DEFAULT_KEYWORDS)

    set_config("leads.keywords", "反应釜")
    world.results["反应釜 招标公告"] = [hit(f"https://x.gov.cn/art/{day(1).replace('-', '/')}/art_1.html", "某某研究院高压反应釜采购公告")]
    r = admin_client.post("/api/leads/refresh").json()
    assert r == {"started": True, "message": "开始找了，要几分钟，过一会儿这一页会自己更新。"}
    import time
    deadline = time.time() + 10
    while time.time() < deadline and (service.running or service.status()["lastTry"] is None):
        time.sleep(0.02)
    assert len(service.leads()) == 1
    r = admin_client.post("/api/leads/refresh").json()
    assert r["started"] is False and r["message"].startswith("刚找过（")

    set_config("leads.enabled", "off")
    assert admin_client.get("/api/leads").json()["note"].startswith("商机线索在后台关着，不会自动去找。")
    assert admin_client.post("/api/leads/refresh").json() == {"started": False, "message": "商机线索在后台关着"}
