"""学术发现：订阅、订阅里的新论文、期刊库（含中国期刊）、收藏点赞、中文要点、AI 速览、期刊封面、从期刊官网取论文。"""
from __future__ import annotations

import json
import uuid

import httpx
import pytest

from app.modules.academic import cn_journals, journal_covers, service
from app.modules.lit_tasks import fetch, sources


def _work(n, title="A paper", date="2026-12-15", source=("S33892871", "Chem Eng J"), abstract="We did it"):
    return {"id": f"https://openalex.org/W{5000 + n}", "doi": f"https://doi.org/10.1/a{n}", "display_name": f"{title} {n}",
            "publication_date": date, "cited_by_count": n, "language": "en",
            "primary_location": {"source": {"id": f"https://openalex.org/{source[0]}", "display_name": source[1]}},
            "authorships": [{"author": {"display_name": f"Author {i}"}} for i in range(5)],
            "abstract_inverted_index": {w: [i] for i, w in enumerate(("Abstract " + abstract).split())},
            "best_oa_location": {"landing_page_url": "https://oa.example.org/x"}}


@pytest.fixture()
def openalex():
    seen: list[tuple[str, dict]] = []
    state = {"down": False}

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        seen.append((request.url.path, params))
        if state["down"]:
            return httpx.Response(500)
        if request.url.path == "/sources":
            return httpx.Response(200, json={"results": [
                {"id": "https://openalex.org/S33892871", "display_name": "Chemical Engineering Journal",
                 "host_organization_name": "Elsevier", "country_code": "NL", "works_count": 90000}]})
        if request.url.path == "/authors":
            return httpx.Response(200, json={"results": [
                {"id": "https://openalex.org/A123456", "display_name": "Zhang Wei", "works_count": 120,
                 "last_known_institutions": [{"display_name": "ECUST"}]}, {"id": None, "display_name": "坏的"}]})
        f = params.get("filter", "")
        if "authorships.author.id" in f:
            return httpx.Response(200, json={"results": [_work(1, date="2026-12-20"), _work(9, "By author", "2026-11-01")]})
        if "title_and_abstract.search" in f:
            return httpx.Response(200, json={"results": [_work(2, "Keyword hit", "2026-12-18")]})
        return httpx.Response(200, json={"results": [_work(1, date="2026-12-20"), _work(3, "Journal new", "2026-12-25")]})

    sources.set_transport(httpx.MockTransport(handler))
    return seen, state


def test_subscriptions_rules(auth_client):
    c = auth_client(role="presales")
    j = c.post("/api/academic/subs", json={"kind": "journal", "lang": "zh", "key": "S78268018", "name": "化工学报"}).json()
    assert (j["kind"], j["lang"], j["key"], j["name"]) == ("journal", "zh", "S78268018", "化工学报")
    again = c.post("/api/academic/subs", json={"kind": "journal", "lang": "zh", "key": "S78268018", "name": "换个名"}).json()
    assert again["id"] == j["id"] and again["name"] == "化工学报"                  # 订过的再订返回原来那条
    a = c.post("/api/academic/subs", json={"kind": "author", "lang": "zh", "key": "A123456", "name": "Zhang Wei"}).json()
    assert a["lang"] == "en"
    k1 = c.post("/api/academic/subs", json={"kind": "keyword", "key": "  连续  缩聚 "}).json()
    k2 = c.post("/api/academic/subs", json={"kind": "keyword", "key": "hydrogenation"}).json()
    assert (k1["key"], k1["name"], k1["lang"]) == ("连续 缩聚", "连续 缩聚", "zh") and k2["lang"] == "en"
    for bad in ({"kind": "journal", "key": "A1", "name": "x"}, {"kind": "keyword", "key": "a"},
                {"kind": "别的", "key": "S123", "name": "x"}, {"kind": "author", "key": "A123456", "name": ""}):
        r = c.post("/api/academic/subs", json=bad)
        assert r.status_code == 400 and r.json()["message"] == "订阅的内容不对", bad
    assert [s["kind"] for s in c.get("/api/academic/subs").json()] == ["journal", "author", "keyword", "keyword"]
    other = auth_client(role="presales")
    assert other.get("/api/academic/subs").json() == []
    assert other.delete(f"/api/academic/subs/{j['id']}").status_code == 200       # 删不到别人的
    assert len(c.get("/api/academic/subs").json()) == 4
    assert c.delete(f"/api/academic/subs/{j['id']}").status_code == 200
    assert len(c.get("/api/academic/subs").json()) == 3


def test_feed_merges_queries_newest_first_with_marks(auth_client, openalex):
    seen, state = openalex
    c = auth_client(role="presales")
    assert c.get("/api/academic/feed?sub=all&page=1").json() == {"items": [], "more": False}
    c.post("/api/academic/subs", json={"kind": "journal", "key": "S33892871", "name": "CEJ"})
    c.post("/api/academic/subs", json={"kind": "author", "key": "A123456", "name": "Zhang Wei"})
    kw = c.post("/api/academic/subs", json={"kind": "keyword", "key": "nylon: 66, poly"}).json()
    r = c.get("/api/academic/feed?sub=all&page=1").json()
    filters = [p["filter"] for path, p in seen if path == "/works"]
    assert len(filters) == 3 and all(f.startswith("type:article|review,to_publication_date:") for f in filters)
    assert any("primary_location.source.id:S33892871" in f for f in filters)
    assert any("title_and_abstract.search:nylon  66  poly" in f and "language:en" in f for f in filters)   # 特殊符号换成空格
    items = r["items"]
    assert [i["date"] for i in items] == sorted((i["date"] for i in items), reverse=True)
    assert len({i["workId"] for i in items}) == len(items) == 4                 # 两处都有的那篇只留一次
    first = items[0]
    assert first["workId"] == "W5003" and first["date"] == "2026.12.25" and first["source"] == "Chem Eng J"
    assert first["sourceId"] == "S33892871" and first["authors"] == ["Author 0", "Author 1", "Author 2"]
    assert first["abstract"] == "We did it" and first["fullText"] == "https://oa.example.org/x"
    assert (first["fav"], first["liked"], first["likes"], first["zhTitle"], first["gist"]) == (False, False, 0, None, None)
    assert r["more"] is False

    only = c.get(f"/api/academic/feed?sub={kw['id']}&page=1").json()
    assert [i["title"] for i in only["items"]] == ["Keyword hit 2"]

    state["down"] = True
    assert c.get("/api/academic/feed?sub=all&page=2").json() == {"items": [], "more": False, "error": "论文库暂时连不上，过一会儿再看"}


def test_marks_favs_and_likes_count_per_company(auth_client, openalex):
    c, mate = auth_client(role="presales"), auth_client(role="presales")
    c.post("/api/academic/subs", json={"kind": "journal", "key": "S33892871", "name": "CEJ"})
    card = c.get("/api/academic/feed?sub=all").json()["items"][0]
    wid = card["workId"]
    assert c.put(f"/api/academic/marks/{wid}/fav", json={"card": {**card, "zhTitle": "中文题目", "gist": "要点", "likes": 99}}).status_code == 200
    assert c.put(f"/api/academic/marks/{wid}/fav", json={"card": card}).status_code == 200        # 再点一次不重复
    assert c.put(f"/api/academic/marks/{wid}/like", json={}).status_code == 200
    assert mate.put(f"/api/academic/marks/{wid}/like", json={"card": None}).status_code == 200
    assert c.put("/api/academic/marks/X1/fav", json={}).status_code == 400
    assert c.put(f"/api/academic/marks/{wid}/别的", json={}).status_code == 400

    mine = c.get("/api/academic/favs?page=1").json()
    (f,) = mine["items"]
    assert (f["workId"], f["title"], f["zhTitle"], f["gist"], f["fav"], f["liked"], f["likes"]) == (
        wid, card["title"], "中文题目", "要点", True, True, 2)
    assert mine["more"] is False and mate.get("/api/academic/favs").json()["items"] == []          # 收藏只自己看
    seen_by_mate = next(i for i in mate.get("/api/academic/explore?scope=intl").json()["items"] if i["workId"] == wid)
    assert (seen_by_mate["fav"], seen_by_mate["liked"], seen_by_mate["likes"]) == (False, True, 2)

    assert c.delete(f"/api/academic/marks/{wid}/fav").status_code == 200
    assert c.get("/api/academic/favs").json()["items"] == []
    # 从期刊官网取来的（C…）也能收藏；没带卡片时用编号顶着
    assert c.put("/api/academic/marks/C000000000012/fav", json={}).status_code == 200
    assert c.get("/api/academic/favs").json()["items"][0]["url"] == "https://openalex.org/C000000000012"


def test_explore_intl_search_journal_and_authors(auth_client, openalex):
    seen, state = openalex
    c = auth_client(role="presales")
    c.post("/api/academic/subs", json={"kind": "journal", "key": "S33892871", "name": "CEJ"})
    r = c.get("/api/academic/explore?scope=intl&page=1").json()
    assert r["journals"] == [] and r["note"] is None and len(r["items"]) == 2
    assert "primary_location.source.id:S149937609|S33892871" in seen[-1][1]["filter"]

    r = c.get("/api/academic/explore?scope=intl&q=catalyst").json()
    assert r["journals"] == [{"id": "S33892871", "name": "Chemical Engineering Journal", "publisher": "Elsevier",
                              "works": 90000, "subscribed": True}]
    works_call = next(p for path, p in reversed(seen) if path == "/works")
    assert works_call["search"] == "catalyst" and "country_code:!cn" in works_call["filter"] and "sort" not in works_call
    assert next(p for path, p in seen if path == "/sources")["filter"] == "type:journal,country_code:!cn"

    c.get("/api/academic/explore?scope=intl&journal=S1959426")
    assert seen[-1][1]["filter"].endswith("primary_location.source.id:S1959426")

    assert c.get("/api/academic/authors?q=z").json() == []
    assert c.get("/api/academic/authors?q=zhang").json() == [{"id": "A123456", "name": "Zhang Wei", "inst": "ECUST", "works": 120}]
    state["down"] = True
    assert c.get("/api/academic/authors?q=wang").json() == []
    r = c.get("/api/academic/explore?scope=intl&q=别的词").json()
    assert r["items"] == [] and r["error"] == "论文库暂时连不上，过一会儿再看"


# ── 中国期刊：从期刊官网取 ──────────────────────────────────

HOME = """
<a href="https://www.hgxb.com.cn/zh/article/doi/10.11949/0438-1157.20250001/">一</a>
<a href="https://www.hgxb.com.cn/zh/article/doi/10.11949/0438-1157.20250002/">二</a>
<a href="https://www.hgxb.com.cn/zh/article/doi/10.11949/0438-1157.20250001/">重复</a>
<a href="https://other.example.com/zh/article/doi/10.1/x/">别的站</a>
"""


def _article(title, day, authors=("张三", "李四"), abstract="本文研究了尼龙 66 连续缩聚的工艺条件，得到了温度和压力的合适范围。"):
    metas = "".join(f'<meta name="citation_author" content="{a}">' for a in authors)
    return (f'<html><head><meta name="citation_title" content="{title} &amp; 应用">{metas}'
            f'<meta name="citation_date" content="{day}"><meta name="description" content="描述"></head>'
            f'<body><div class="abstractsZh" id="a"><p>{abstract}</p>\n</div></body></html>')


def _site(pages, calls):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        assert "HTLAB-Literature" in request.headers["user-agent"]
        body = pages.get(str(request.url))
        return httpx.Response(404) if body is None else httpx.Response(200, text=body)
    return httpx.MockTransport(handler)


def test_cn_journal_parse_and_id():
    site = cn_journals.SITES[0]
    p = cn_journals.parse(site, "10.11949/0438-1157.20250001", "https://x/", _article("尼龙 66 连续缩聚", "2026-3-5"))
    assert p["title"] == "尼龙 66 连续缩聚 & 应用" and p["authors"] == ["张三", "李四"] and p["date"] == "2026.03.05"
    assert p["abstract"].startswith("本文研究了尼龙 66") and p["source"] == "化工学报" and p["site"] == "hgxb"
    assert p["id"] == cn_journals.id_of("10.11949/0438-1157.20250001".upper()) and len(p["id"]) == 13 and p["id"][0] == "C"
    assert service.MARK_ID.match(p["id"])
    assert cn_journals.parse(site, "d", "u", "<html>不是论文页</html>") is None
    short = cn_journals.parse(site, "d", "u", _article("题", "", abstract="短"))
    assert short["abstract"] == "描述" and short["date"] == ""


def test_cn_journals_refresh_store_and_show_in_explore(auth_client, openalex):
    calls: list[str] = []
    base = "https://www.hgxb.com.cn/zh/article/doi/10.11949/0438-1157."
    pages = {"https://www.hgxb.com.cn/zh/home/": HOME,
             base + "20250001/": _article("尼龙 66 连续缩聚", "2026-12-20"),
             base + "20250002/": _article("加氢反应器放大", "2026-12-24", authors=("王五",),
                                           abstract="本文研究了加氢反应器放大过程中的传质和传热问题，给出了放大准则。")}
    cn_journals.set_transport(_site(pages, calls))
    c = auth_client(role="presales")
    # 还没取到：退回去显示在中国出版的那一组刊，并说明
    r = c.get("/api/academic/explore?scope=cn").json()
    assert "还没从期刊官网取到" in r["note"] and len(r["items"]) == 2 and r["items"][0]["workId"].startswith("W")

    assert cn_journals.refresh_if_due(gap=0, home_retry_wait=0) is True
    assert len([u for u in calls if "20250001" in u]) == 1                       # 首页上重复的链接只打开一次
    st = {s["id"]: s for s in cn_journals.status()}
    assert st["hgxb"]["error"] is None and st["hgxb"]["lastOk"]
    assert "官网连不上" in st["hgjz"]["error"] and st["hgjz"]["lastOk"] is None     # 另一本这次没取成，照实记
    assert cn_journals.refresh_if_due(gap=0, home_retry_wait=0) is False          # 没到点不再去敲官网

    r = c.get("/api/academic/explore?scope=cn&page=1").json()
    assert [i["title"] for i in r["items"]] == ["加氢反应器放大 & 应用", "尼龙 66 连续缩聚 & 应用"]     # 新的在前
    one = r["items"][0]
    assert (one["source"], one["lang"], one["authors"], one["date"], one["workId"][0]) == ("化工学报", "zh", ["王五"], "2026.12.24", "C")
    assert "每天从期刊官网取一次新论文" in r["note"] and "化工进展这次没取成" in r["note"] and r["more"] is False
    # 带词：这两本刊里对得上的排在第一页最前面，后面照旧是论文库里的
    r = c.get("/api/academic/explore?scope=cn&q=尼龙").json()
    assert r["items"][0]["title"] == "尼龙 66 连续缩聚 & 应用" and r["items"][1]["workId"].startswith("W")
    # 存成了文件：忘掉内存里那份还读得回来；再取一次只打开没存过的
    cn_journals.reset()
    assert len(cn_journals.papers()) == 2
    cn_journals.reset()
    n = len(calls)
    cn_journals.refresh_site(cn_journals.SITES[0], gap=0, home_retry_wait=0)
    assert len(calls) == n + 1 and len(cn_journals.papers()) == 2


def test_cn_journal_site_changed_is_reported():
    calls: list[str] = []
    cn_journals.set_transport(_site({"https://www.hgxb.com.cn/zh/home/": "<html>改版了</html>"}, calls))
    st = cn_journals.refresh_site(cn_journals.SITES[0], gap=0, home_retry_wait=0)
    assert st["error"] == "官网首页上没找到论文链接，可能改版了" and st["lastOk"] is None
    assert cn_journals.is_due(st, __import__("datetime").datetime.now(__import__("datetime").timezone.utc)) is False


# ── 要问模型的两样 ─────────────────────────────────────────

def test_zh_titles_are_translated_once(auth_client, openalex, model):
    c = auth_client(role="presales")
    c.post("/api/academic/subs", json={"kind": "journal", "key": "S33892871", "name": "CEJ"})
    ids = [i["workId"] for i in c.get("/api/academic/feed?sub=all").json()["items"]]
    model.reply = lambda text: '[{"n":1,"title":"期刊新论文","gist":"做了一件事，收率 95%。"},{"n":9,"title":"越界的"},{"n":2,"title":"","gist":""}]'
    r = c.post("/api/academic/zh", json={"ids": [*ids, "W999999", "不是编号"]}).json()
    assert r == [{"workId": ids[0], "title": "期刊新论文", "gist": "做了一件事，收率 95%。"}]
    assert "标题：Journal new 3" in model.prompts[0] and "摘要：We did it" in model.prompts[0] and "不要编" in model.prompts[0]
    # 翻过的存着：列表里直接带上，再要也不重翻这一篇
    again = c.get("/api/academic/feed?sub=all").json()["items"][0]
    assert (again["zhTitle"], again["gist"]) == ("期刊新论文", "做了一件事，收率 95%。")
    c.post("/api/academic/zh", json={"ids": [ids[0]]})
    assert len(model.prompts) == 1
    model.unavailable = "模型不通"
    assert c.post("/api/academic/zh", json={"ids": ids}).json() == r              # 模型不通：有多少给多少，不报错


def test_brief_once_a_day_and_force(auth_client, openalex, model):
    c = auth_client(role="presales")
    r = c.post("/api/academic/brief", json={"force": False})
    assert r.status_code == 400 and "先订阅" in r.json()["message"]
    c.post("/api/academic/subs", json={"kind": "journal", "key": "S33892871", "name": "CEJ"})
    model.reply = lambda text: "这批论文主要讲反应器。\n- 新方法把收率提到 95% [1]\n- 另一条 [2]"
    b = c.post("/api/academic/brief", json={"force": False}).json()
    assert b["text"].startswith("这批论文主要讲反应器。") and b["date"]
    assert [(x["n"], x["workId"]) for x in b["refs"]] == [(1, "W5003"), (2, "W5001")] and b["refs"][0]["url"]
    assert "[1] Chem Eng J · 2026.12.25" in model.prompts[0] and "句末用 [编号] 标出处" in model.prompts[0]
    assert c.post("/api/academic/brief", json={}).json() == b and len(model.prompts) == 1       # 一人一天一份
    c.post("/api/academic/brief", json={"force": True})
    assert len(model.prompts) == 2
    model.reply = lambda text: " "
    r = c.post("/api/academic/brief", json={"force": True})
    assert r.status_code == 400 and r.json()["message"] == "大模型没写出内容，再点一次试试"
    model.unavailable = "不通"
    r = c.post("/api/academic/brief", json={"force": True})
    assert r.status_code == 400 and r.json()["message"] == "大模型暂时没回应，过一会儿再点一次"
    other = auth_client(role="presales")
    other.post("/api/academic/subs", json={"kind": "keyword", "key": "nylon"})
    assert other.post("/api/academic/brief", json={}).status_code == 400          # 别人的那份不通用，他的还得自己生成


# ── 期刊封面 ─────────────────────────────────────────────

class Net(fetch.BinaryFetcher):
    def __init__(self, table):
        super().__init__()
        self.table, self.urls = table, []

    def get_bytes(self, url, *, cap, accept="*/*", seconds=90.0, hops=5):
        self.urls.append(url)
        data = self.table.get(url)
        return (404, b"", "text/html") if data is None else (200, data, "image/gif")


GIF = b"GIF89a" + b"0" * 800


def test_journal_cover_by_issn_then_springer_and_remembers_miss(auth_client):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sources/S1111":
            return httpx.Response(200, json={"issn_l": "1385-8947", "issn": ["1385-8947", "1873-3212"],
                                             "host_organization_name": "Elsevier BV"})
        if request.url.path == "/sources/S2222":
            return httpx.Response(200, json={"issn_l": "2095-0179", "issn": [], "host_organization_name": "Springer Nature"})
        if request.url.path == "/sources/S3333":
            return httpx.Response(200, json={"issn_l": None, "issn": [], "host_organization_name": "ACS"})
        return httpx.Response(200, json={"results": [{"doi": "https://doi.org/10.1007/s11705-025-2501-3"}]})

    sources.set_transport(httpx.MockTransport(handler))
    springer = "https://media.springernature.com/w153/springer-static/cover/journal/11705.jpg"
    net = Net({"https://ars.els-cdn.com/content/image/S18733212.gif": GIF, springer: b"\xff\xd8\xff\xe0" + b"1" * 900})
    fetch.set_fetcher(net)
    c = auth_client(role="presales")
    r = c.get("/api/academic/journal-cover/S1111")
    assert r.status_code == 200 and r.headers["content-type"] == "image/gif" and r.content == GIF
    assert net.urls == ["https://ars.els-cdn.com/content/image/S13858947.gif", "https://ars.els-cdn.com/content/image/S18733212.gif"]
    assert c.get("/api/academic/journal-cover/S1111").content == GIF and len(net.urls) == 2     # 存着的直接取
    assert c.get("/api/academic/journal-cover/S2222").headers["content-type"] == "image/jpeg"
    assert net.urls[-1] == springer
    n = len(net.urls)
    assert c.get("/api/academic/journal-cover/S3333").status_code == 404
    assert c.get("/api/academic/journal-cover/S3333").status_code == 404 and len(net.urls) == n  # 拿不到的记一笔，不再试
    assert c.get("/api/academic/journal-cover/W123").status_code == 404
    assert journal_covers.is_source_id("S12") and not journal_covers.is_source_id("S1")
    assert str(uuid.uuid4())


# ── 出外网的规矩 ───────────────────────────────────────────

def test_internal_information_never_reaches_openalex(auth_client, openalex, set_config):
    seen, _ = openalex
    set_config("assistant.redact_names", "华东理工")
    c = auth_client(role="presales")
    c.get("/api/academic/explore", params={"scope": "intl", "q": "华东理工 P-2025-001 120万元 hydrogenation"})
    c.get("/api/academic/authors", params={"q": "P-2025-001 Zhang"})
    for i in range(10):                                   # 超过 8 个的并成一次查，那一次也要隐去
        c.post("/api/academic/subs", json={"kind": "keyword", "key": f"华东理工 nylon{i}"})
    c.get("/api/academic/feed?sub=all")
    c.post("/api/academic/brief", json={})
    sent = json.dumps([p for _, p in seen], ensure_ascii=False)
    assert "某客户 某项目 某金额 hydrogenation" in sent and "某项目 Zhang" in sent and "某客户 nylon9" in sent
    assert "华东理工" not in sent and "P-2025" not in sent and "120万" not in sent
    assert "华东理工 nylon0" in [s["key"] for s in c.get("/api/academic/subs").json()]      # 自己看的还是原话


@pytest.fixture()
def hostile_dns():
    """论文库、期刊官网都把人往内网带：回一个跳转。返回真正发出去的请求。"""
    from app.tools import outbound

    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(f"{request.headers['host']} {request.url.host}")
        return httpx.Response(302, headers={"location": "http://db.internal/"})

    outbound.set_fetcher(outbound.WebFetcher(
        transport=httpx.MockTransport(handler),
        resolver=lambda host, port: ["192.168.1.9"] if host == "db.internal" else ["93.184.216.34"]))
    yield sent
    outbound.set_fetcher(None)


def test_redirects_to_the_intranet_are_not_followed(hostile_dns):
    st = cn_journals.refresh_site(cn_journals.SITES[0], gap=0, home_retry_wait=0)
    assert "官网连不上" in st["error"] and "内网" in st["error"]
    assert hostile_dns == ["www.hgxb.com.cn 93.184.216.34"] * 2            # 首页试两次，跳到的内网地址一次也没连
    hostile_dns.clear()
    with pytest.raises(httpx.HTTPError):
        sources.papers("nylon", 5)
    with pytest.raises(httpx.HTTPError):
        sources.patents("nylon", 5, "key", "secret")
    assert set(hostile_dns) == {"api.openalex.org 93.184.216.34"} | {"ops.epo.org 93.184.216.34"}
