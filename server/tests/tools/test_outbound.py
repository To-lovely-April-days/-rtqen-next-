"""出外网的规矩（老系统 ToolKitTests / SearxTests 搬过来）和联网搜索、打开网页两个工具。全程不连真外网。"""
from __future__ import annotations

import httpx
import pytest

from app.tools import outbound
from app.tools.outbound import FetchError, WebFetcher
from tests.tools.conftest import rtqen, text_of


def test_extracts_title_and_readable_text_from_html():
    title, text = outbound.extract_text(
        "<html><head><title>哈氏合金 C276</title><style>p{}</style></head><body><nav>菜单</nav><h1>耐蚀性</h1>"
        "<p>在盐酸中&nbsp;耐蚀性好。</p><script>alert(1)</script><table><tr><td>温度</td><td>80℃</td></tr></table></body></html>")
    assert title == "哈氏合金 C276"
    assert "在盐酸中 耐蚀性好。" in text
    assert "温度 | 80℃" in text
    assert "alert" not in text and "菜单" not in text


@pytest.mark.parametrize("ip, ok", [
    ("8.8.8.8", True), ("114.114.114.114", True), ("127.0.0.1", False), ("10.1.2.3", False), ("172.17.0.1", False),
    ("192.168.28.160", False), ("169.254.169.254", False), ("100.64.0.1", False), ("::1", False), ("fd00::1", False),
    ("::ffff:192.168.1.1", False), ("0.0.0.0", False), ("224.0.0.1", False), ("198.18.0.1", False), ("fe80::1", False),
    ("2001:4860:4860::8888", True), ("not-an-ip", False),
])
def test_only_public_addresses_are_allowed(ip, ok):
    assert outbound.is_public_ip(ip) is ok


@pytest.mark.parametrize("url, ok", [
    ("https://example.com/a", True), ("http://example.com:8080/", False), ("ftp://example.com/", False),
    ("file:///etc/passwd", False), ("http://user:pw@example.com/", False), ("http://example.com:443/", True),
    ("javascript:alert(1)", False), ("", False), ("http://", False),
])
def test_only_plain_http_urls_are_allowed(url, ok):
    assert outbound.is_allowed_url(url) is ok


def test_redacts_customer_names_project_numbers_and_amounts():
    text, changed = outbound.redact("华东理工 P-2024-018 反应釜报价 25.8 万元 哈氏合金", ["华东理工"], [], r"P-\d{4}-\d+")
    assert changed and text == "某客户 某项目 反应釜报价 某金额 哈氏合金"
    assert outbound.redact("哈氏合金 耐盐酸", ["华东理工"], [], None) == ("哈氏合金 耐盐酸", False)
    # 长的名字先换（免得只换掉一半）；项目编号不分大小写；正则写错了不影响别的
    text, _ = outbound.redact("华东理工大学 ht-2024-7 的釜 300 元", ["华东", "华东理工大学"], ["HT-2024-7"], "([")
    assert text == "某客户 某项目 的釜 某金额"
    # 一个字的「名字」、两个字符的「编号」不换（会误伤）
    assert outbound.redact("王工 A1 加氢釜", ["王"], ["A1"], None) == ("王工 A1 加氢釜", False)


def test_searx_recognises_dead_engines_and_parses_the_rest():
    r = outbound.parse_searx({
        "results": [{"title": "高压釜", "url": "https://a.example/1", "content": "参数", "engine": "bing"},
                    {"title": "重复", "url": "https://a.example/1", "content": "", "engine": "360search"},
                    {"title": "坏链接", "url": "javascript:void(0)", "content": "", "engine": "bing"}],
        "unresponsive_engines": [["baidu", "Suspended: CAPTCHA"], ["sogou", "unexpected crash"]]}, 8)
    assert len(r.hits) == 1
    assert r.failed == [("baidu", "Suspended: CAPTCHA"), ("sogou", "unexpected crash")]
    empty = outbound.parse_searx({"results": [], "unresponsive_engines": []}, 8)
    assert empty.hits == [] and empty.failed == []


def test_decodes_gbk_pages():
    gbk = '<meta charset="gbk"><p>反应釜</p>'.encode("gbk")
    assert "反应釜" in outbound.decode_html(gbk, None)
    assert "反应釜" in outbound.decode_html("反应釜".encode("gbk"), "GB2312")
    assert "反应釜" in outbound.decode_html("反应釜".encode(), "no-such-charset")


def test_reading_gives_up_on_a_stalled_download_and_stops_at_the_cap():
    def stalled():
        yield b"x" * 100
        raise httpx.ReadTimeout("stalled")

    with pytest.raises(FetchError, match="还没传完"):
        outbound.read_capped(stalled(), 1024, seconds=1)
    assert len(outbound.read_capped(iter([b"x" * 2000, b"y" * 3000]), 3000)) == 3000
    assert len(outbound.read_capped(iter([b"x" * 500]), 3000)) == 500


# ── 读网页：只连公网，跳转每一跳都查 ──

def _fetcher(handler, hosts: dict[str, list[str]]) -> WebFetcher:
    def resolver(host: str, port: int) -> list[str]:
        if host not in hosts:
            raise FetchError("这个网址解析不出地址")
        return hosts[host]

    return WebFetcher(transport=httpx.MockTransport(handler), resolver=resolver)


def test_fetch_reads_a_public_page_and_connects_to_the_checked_address():
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers["host"]))
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"},
                              content="<html><title>C276</title><body><p>耐盐酸腐蚀</p></body></html>".encode())

    page = _fetcher(handler, {"alloy.example": ["93.184.216.34"]}).fetch("https://alloy.example/c276?x=1")
    assert page.title == "C276" and "耐盐酸腐蚀" in page.text and page.note is None
    # 连的是查过的那个地址，主机名放在 Host 头里
    assert seen == [("https://93.184.216.34/c276?x=1", "alloy.example")]


@pytest.mark.parametrize("url, hosts", [
    ("http://intranet.example/", {"intranet.example": ["10.0.0.5"]}),
    ("http://mixed.example/", {"mixed.example": ["93.184.216.34", "127.0.0.1"]}),     # 一个公网一个内网：也不行
    ("http://169.254.169.254/latest/meta-data/", {}),
    ("http://127.0.0.1/", {}),
    ("http://[::1]/", {}),
    ("http://localhost/", {"localhost": ["127.0.0.1"]}),
])
def test_fetch_refuses_internal_addresses(url, hosts):
    def handler(request: httpx.Request) -> httpx.Response:   # pragma: no cover 不该连出去
        raise AssertionError("不该发出请求")

    with pytest.raises(FetchError, match="内网"):
        _fetcher(handler, hosts).fetch(url)


@pytest.mark.parametrize("url", ["ftp://example.com/", "file:///etc/passwd", "http://example.com:8080/", "http://u:p@example.com/"])
def test_fetch_refuses_urls_that_break_the_rules(url):
    with pytest.raises(FetchError, match="只能打开"):
        _fetcher(lambda r: httpx.Response(200), {}).fetch(url)


def test_fetch_checks_every_redirect_hop():
    def to_intranet(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://db.internal/"})

    with pytest.raises(FetchError, match="内网"):
        _fetcher(to_intranet, {"a.example": ["93.184.216.34"], "db.internal": ["192.168.1.9"]}).fetch("http://a.example/")

    def to_odd_port(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://a.example:6379/"})

    with pytest.raises(FetchError, match="不允许的地址"):
        _fetcher(to_odd_port, {"a.example": ["93.184.216.34"]}).fetch("http://a.example/")

    def forever(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "/again"})

    with pytest.raises(FetchError, match="跳转次数太多"):
        _fetcher(forever, {"a.example": ["93.184.216.34"]}).fetch("http://a.example/")

    hops: list[str] = []

    def one_hop(request: httpx.Request) -> httpx.Response:
        hops.append(request.url.path)
        if request.url.path == "/":
            return httpx.Response(301, headers={"location": "/real"})
        return httpx.Response(200, headers={"content-type": "text/plain"}, content="正文在这里".encode())

    page = _fetcher(one_hop, {"a.example": ["93.184.216.34"]}).fetch("http://a.example/")
    assert hops == ["/", "/real"] and page.url == "http://a.example/real" and page.text == "正文在这里"


def test_fetch_explains_what_it_cannot_read():
    hosts = {"a.example": ["93.184.216.34"]}
    assert "拒绝了访问" in _fetcher(lambda r: httpx.Response(403), hosts).fetch("http://a.example/").note
    assert "不是网页" in _fetcher(lambda r: httpx.Response(200, headers={"content-type": "image/png"}, content=b"x"),
                              hosts).fetch("http://a.example/a.png").note
    waf = "<html><body>您的请求被 WAF 拦截</body></html>".encode()
    assert "防火墙" in _fetcher(lambda r: httpx.Response(200, headers={"content-type": "text/html"}, content=waf),
                             hosts).fetch("http://a.example/").note
    assert "打不开" in _fetcher(lambda r: httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"not a pdf"),
                             hosts).fetch("http://a.example/a.pdf").note
    with pytest.raises(FetchError, match="500"):
        _fetcher(lambda r: httpx.Response(500), hosts).fetch("http://a.example/")


# ── 两个工具 ──

def _searx(results, unresponsive=()):
    calls: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        return httpx.Response(200, json={"results": results, "unresponsive_engines": [list(x) for x in unresponsive]})

    outbound.http_transport = httpx.MockTransport(handler)
    return calls


def test_web_search_hides_internal_words_before_they_leave(run_tool, make_user, set_config, audit_rows):
    calls = _searx([{"title": "加氢釜选型", "url": "https://a.example/1", "content": "选型要点", "engine": "bing"},
                    {"title": "哈氏合金", "url": "https://a.example/2", "content": "耐蚀", "engine": "bing"}])
    set_config("assistant.searx_url", "http://searx.test:8080")
    outbound.register_sensitive_terms(lambda db, user: (["华东理工"], ["HT-2024-018"]))
    user = make_user()
    r = run_tool(user, "web_search", {"query": "华东理工 HT-2024-018 P-2023-7 加氢釜 报价 25.8 万元"})
    sent = calls[0].params["q"]
    assert sent == "某客户 某项目 某项目 加氢釜 报价 某金额"
    assert calls[0].host == "searx.test" and calls[0].params["engines"] == "bing,360search,baidu,sogou"
    text = text_of(r)
    assert text.startswith("（搜索词里的内部信息已被替换为泛称）")
    assert "[1] 加氢釜选型（https://a.example/1）" in text and "[2] 哈氏合金" in text
    rt = rtqen(r)
    assert [s["n"] for s in rt["sources"]] == [1, 2]
    assert rt["sources"][0]["kind"] == "web" and rt["sources"][0]["url"] == "https://a.example/1"
    assert rt["sources"][0]["classification"] == "Public"
    assert rt["step"]["detail"].endswith("（已隐去内部信息）") and rt["step"]["result"] == "2 条"
    assert rt["events"] == [{"kind": "websearch", "payload": {"query": sent, "url": "https://a.example/1", "title": "加氢釜选型"}}]
    # 操作记录里记的也是隐去之后的词
    row = audit_rows("tool.web_search")[0]
    assert "华东理工" not in str(row.detail) and "某客户" in str(row.detail)


def test_web_search_tells_apart_nothing_found_and_search_down(run_tool, make_user):
    user = make_user()
    _searx([])
    r = run_tool(user, "web_search", {"query": "不存在的东西"})
    assert not r.is_error and "没搜到「不存在的东西」" in text_of(r) and rtqen(r)["step"]["empty"]

    _searx([], unresponsive=[("bing", "timeout"), ("360search", "x"), ("baidu", "CAPTCHA"), ("sogou", "x")])
    r = run_tool(user, "web_search", {"query": "哈氏合金 C276"})
    assert r.is_error and "搜索引擎都没有响应" in text_of(r)

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    outbound.http_transport = httpx.MockTransport(down)
    r = run_tool(user, "web_search", {"query": "哈氏合金 耐蚀"})
    assert r.is_error and "联网搜索现在用不了" in text_of(r)


def test_same_search_is_not_repeated_a_third_time(run_tool, make_user):
    calls = _searx([{"title": "t", "url": "https://a.example/1", "content": "c", "engine": "bing"}])
    user = make_user()
    for _ in range(2):
        assert "[1] t" in text_of(run_tool(user, "web_search", {"query": "哈氏合金"}))
    third = run_tool(user, "web_search", {"query": "哈氏合金"})
    assert "已经查过两次" in text_of(third) and len(calls) == 2
    # 新的一轮（用户又说话了）可以再查
    from app.tools.registry import registry
    from app.tools.server import conversation_key

    registry.begin_turn(conversation_key(user.id, "s1"))
    assert "[1] t" in text_of(run_tool(user, "web_search", {"query": "哈氏合金"}))


def test_open_webpage_returns_the_relevant_pieces_and_a_card(run_tool, make_user):
    body = "<html><title>连续缩聚工艺</title><body>" + "".join(
        f"<p>第{i}节 {'反应温度 280 ℃，压力 1.8 MPa。' if i == 7 else '其他内容。'}{'填充文字' * 200}</p>" for i in range(12)) + "</body></html>"
    outbound.set_fetcher(_fetcher(lambda r: httpx.Response(200, headers={"content-type": "text/html"}, content=body.encode()),
                                  {"paper.example": ["93.184.216.34"]}))
    user = make_user()
    r = run_tool(user, "open_webpage", {"url": "https://paper.example/p1", "focus": "反应温度 压力"})
    text = text_of(r)
    assert text.startswith("网页《连续缩聚工艺》（https://paper.example/p1）") and "280 ℃" in text
    rt = rtqen(r)
    assert rt["cards"] == [{"kind": "webpage", "url": "https://paper.example/p1", "title": "连续缩聚工艺",
                            "host": "paper.example", "pieces": 4}]
    assert len(rt["sources"]) == 4 and all(s["kind"] == "web" for s in rt["sources"])
    assert any("第 8 段" == s["section"] for s in rt["sources"])


def test_open_webpage_will_not_touch_the_intranet(run_tool, make_user, audit_rows):
    outbound.set_fetcher(_fetcher(lambda r: (_ for _ in ()).throw(AssertionError("不该发出请求")), {"db": ["10.0.0.5"]}))
    user = make_user()
    for url in ("http://db/", "http://169.254.169.254/latest/meta-data/", "http://127.0.0.1:8080/api/users", "file:///etc/passwd"):
        r = run_tool(user, "open_webpage", {"url": url})
        assert "这个网页打不开" in text_of(r) and rtqen(r)["cards"] == [] and rtqen(r)["sources"] == []
    assert len(audit_rows("tool.open_webpage")) == 4


# ── 客户名、项目编号从库里来 ──

def test_customer_list_and_document_info_are_hidden_without_anyone_registering(run_tool, make_user, db, audit_rows):
    """没有哪一块登记来源时，库里已有的客户名单（组织那块）和资料信息表里的客户名、项目编号也要隐去。"""
    from sqlalchemy import select

    from app.core.db import new_id, utcnow
    from app.modules.documents.models import DocMetadata, Document, KnowledgeBase
    from app.modules.org.models import CustomerRequest, CustomerRequestStatus

    calls = _searx([{"title": "聚合釜", "url": "https://a.example/1", "content": "c", "engine": "bing"}])
    user = make_user()
    kb_id = db.scalars(select(KnowledgeBase.id)).first()
    assert kb_id is not None
    doc_id = new_id()
    db.add(CustomerRequest(id=new_id(), company_id=user.company_id, name="上海华谊化工", requested_by_id=user.id,
                           requested_at=utcnow(), status=CustomerRequestStatus.APPROVED, final_name="上海华谊化工"))
    db.add(CustomerRequest(id=new_id(), company_id=user.company_id, name="还没批的客户", requested_by_id=user.id,
                           requested_at=utcnow(), status=CustomerRequestStatus.PENDING))
    db.add(Document(id=doc_id, kb_id=kb_id, file_name="协议.pdf", title="协议", file_key="k", uploaded_by_id=user.id))
    db.flush()
    db.add(DocMetadata(document_id=doc_id, project_no="HT-2024-018", customer_name="万华化学", year=2024,
                       device_type="聚合釜", doc_category="技术协议"))
    db.commit()

    r = run_tool(user, "web_search", {"query": "上海华谊化工 聚合釜 报价 万华化学 HT-2024-018"})
    assert calls[0].params["q"] == "某客户 聚合釜 报价 某客户 某项目"
    assert text_of(r).startswith("（搜索词里的内部信息已被替换为泛称）")
    row = audit_rows("tool.web_search")[0]
    assert "上海华谊化工" not in str(row.detail) and "万华化学" not in str(row.detail) and "HT-2024-018" not in str(row.detail)
    assert row.detail["redacted"] is True if isinstance(row.detail, dict) else "true" in str(row.detail).lower()


def test_search_does_not_go_out_when_the_name_list_cannot_be_read(run_tool, make_user):
    calls = _searx([{"title": "t", "url": "https://a.example/1", "content": "c", "engine": "bing"}])

    def broken(db, user):
        raise RuntimeError("台账读不到")

    outbound.register_sensitive_terms(broken)
    r = run_tool(make_user(), "web_search", {"query": "某某化工 聚合釜"})
    assert r.is_error and calls == []


def test_startup_says_which_name_sources_are_missing():
    gaps = outbound.sensitive_gaps()
    assert len(gaps) == 1 and "项目台账" in gaps[0] and "register_sensitive_terms" in gaps[0]
    outbound.register_sensitive_terms(lambda db, user: ([], []))
    assert outbound.sensitive_gaps() == []


# ── 网址里包着内网地址、外人写的坏网页 ──

@pytest.mark.parametrize("ip, ok", [
    ("64:ff9b::7f00:1", False), ("64:ff9b::a9fe:a9fe", False), ("64:ff9b::808:808", True),         # NAT64
    ("2002:7f00:1::", False), ("2002:c0a8:101::", False), ("2002:808:808::", True),                 # 6to4
    ("2001:0:808:808::f5ff:fffe", False), ("2001:0:a00:1::f7f7:f7f7", False),                       # Teredo：对方、中转服务器是内网
    ("::7f00:1", False), ("::a00:1", False), ("::", False),                                         # IPv4 兼容
    ("::ffff:0:a00:1", False), ("64:ff9b:1::a00:1", False), ("fec0::1", False), ("ff02::1", False), ("2001:db8::1", False),
    ("192.0.0.192", False), ("192.0.2.1", False), ("203.0.113.5", False), ("240.0.0.1", False), ("239.1.1.1", False),
    ("2606:4700::1111", True),
])
def test_addresses_that_wrap_or_are_not_global_are_refused(ip, ok):
    assert outbound.is_public_ip(ip) is ok


@pytest.mark.parametrize("piece", ["<script>", "<script", "<form>x</nav>", "<!--", "<title>", "<title", "<p", "<td", "<", "<a ",
                                   "<a href", "<a href='"])
def test_pages_full_of_unclosed_tags_are_read_quickly(piece):
    """十万个没有收尾的标签：老写法要算几分钟以上，这段时间整个后端都停着。"""
    import time

    page = "<p>正文在这里</p>" + piece * 100_000
    started = time.perf_counter()
    _, text = outbound.extract_text(page)
    outbound.page_links(page, "https://a.example/")
    outbound.is_block_page((piece * 20_000)[:20_000])
    assert time.perf_counter() - started < 5
    assert text.startswith("正文在这里")


def test_text_and_links_come_out_as_before():
    title, text = outbound.extract_text(
        "<TITLE lang=zh>标<b>题</b></TITLE><!-- 注释 <p>不要</p> --><header>头</header><script a=1>x<y</script ><form>没收尾 <nav>菜单</nav>"
        "<table><tr><th>温度</th><td class='a'>80</td></tr></table>甲<br/>乙 &lt;丙&gt; 3 < 5")
    assert title == "标题"
    assert text == "标 题 没收尾\n温度 | 80\n乙 <丙> 3 < 5"
    assert outbound.page_links("<a class=x href='/a'>1</a><a>2</a><abbr href='/no'><A data-href=/q HREF = \"b?x=1&amp;y=2\">3<a href=//c.example/z>",
                               "https://a.example/d/") == [
        "https://a.example/a", "https://a.example/q", "https://c.example/z"]


# ── 自己开 httpx.Client 的地方用的传输层 ──

def _guarded(handler, hosts: dict[str, list[str]]) -> httpx.Client:
    outbound.set_fetcher(_fetcher(handler, hosts))
    return httpx.Client(transport=outbound.PublicTransport(), follow_redirects=True, trust_env=False)


def test_public_transport_pins_the_checked_address_and_keeps_the_request():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/old":
            return httpx.Response(302, headers={"location": "/new?q=1"})
        return httpx.Response(200, text="好")

    with _guarded(handler, {"a.example": ["93.184.216.34"]}) as c:
        r = c.get("https://a.example/old")
        assert r.text == "好" and str(r.url) == "https://a.example/new?q=1"
        c.post("https://a.example/token", data={"k": "v"}, headers={"Authorization": "Basic x"})
    assert [str(x.url) for x in seen] == ["https://93.184.216.34/old", "https://93.184.216.34/new?q=1", "https://93.184.216.34/token"]
    assert all(x.headers["host"] == "a.example" and x.extensions["sni_hostname"] == "a.example" for x in seen)
    assert seen[2].read() == b"k=v" and seen[2].headers["authorization"] == "Basic x" and seen[2].method == "POST"


@pytest.mark.parametrize("target", ["http://db.internal/", "http://127.0.0.1/", "http://[64:ff9b::a9fe:a9fe]/", "http://a.example:6379/"])
def test_public_transport_checks_every_redirect(target):
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(302, headers={"location": target})

    with _guarded(handler, {"a.example": ["93.184.216.34"], "db.internal": ["192.168.1.9"]}) as c:
        with pytest.raises(httpx.ConnectError):
            c.get("http://a.example/")
        with pytest.raises(httpx.ConnectError):
            c.get("http://db.internal/")
    assert sent == ["http://93.184.216.34/"]
