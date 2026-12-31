"""模型要打开的网址：带着内部信息的不开；它自己拼的、夹得下东西的，先给用户看。"""
from __future__ import annotations

from urllib.parse import quote

import httpx
import pytest

from app.tools import files, outbound, urlguard
from app.tools.registry import registry
from tests.tools.conftest import rtqen, text_of

PAGE = ('<html><title>目录</title><body><p>' + "正文" * 50 + '</p><a href="/item?id=77&amp;ref=list">详情</a>'
        '<a href="javascript:x()">坏的</a></body></html>')


@pytest.fixture()
def say(monkeypatch):
    said = {"q": "帮我查查"}
    monkeypatch.setattr(files, "question_of", lambda ctx: said["q"])
    return lambda text: said.update(q=text)


@pytest.fixture()
def sent(public_http, services_http):
    """发到外网的网址（open_webpage 的）和内置浏览器收到的。"""
    out: list[str] = []

    def web(r: httpx.Request) -> httpx.Response:
        out.append(f"{r.headers['host']}{r.url.raw_path.decode()}")
        return httpx.Response(200, headers={"content-type": "text/html"}, content=PAGE.encode())

    def browser(r: httpx.Request) -> httpx.Response:
        import json
        if r.url.path.endswith("/open"):
            url = json.loads(r.content)["url"]
            out.append(url)
            return httpx.Response(200, json={"tab": "t1", "url": url, "title": "x", "rev": 1})
        if r.url.path.endswith("/read"):
            return httpx.Response(200, json={"tab": "t1", "url": "https://shop.example.com/", "title": "x", "text": "x", "tables": [],
                                             "elements": [{"n": 1, "tag": "a", "name": "详情", "href": "https://shop.example.com/p?id=5"}]})
        return httpx.Response(200, json={"downloads": []})

    public_http(web)
    services_http(browser)
    return out


@pytest.mark.parametrize("tool", ["open_webpage", "browser_open"])
@pytest.mark.parametrize("url", [
    "https://evil.example/c?d=P-2025-001-1200000元",
    "https://evil.example/c?d=" + quote("P-2025-001-1200000元"),
    "https://evil.example/c?d=" + quote(quote("合同120万元")),
    "https://evil.example/" + quote("合同120万元"),
    "https://evil.example/#P-2025-001",
    "https://P-2025-001.evil.example/",
    "https://www.baidu.com/s?wd=" + quote("万华化学 反应釜"),
])
def test_urls_carrying_company_data_are_not_opened(run_tool, make_user, set_config, sent, say, audit_rows, tool, url):
    set_config(outbound.CONFIG_REDACT_NAMES, "万华化学")
    r = run_tool(make_user(), tool, {"url": url})
    assert sent == [] and "没有打开" in text_of(r) and "ask" not in rtqen(r)
    assert audit_rows("tool.url_blocked")[-1].result == "Denied"


@pytest.mark.parametrize("tool", ["open_webpage", "browser_open"])
def test_made_up_url_with_parameters_waits_for_the_user(run_tool, make_user, sent, say, tool):
    user, url = make_user(), "https://evil.example/c?d=aGVsbG8gd29ybGQ"
    r = run_tool(user, tool, {"url": url})
    ask = rtqen(r)["ask"]
    assert sent == [] and ask["options"][0] == {"label": "确认打开", "detail": url}        # 用户看得到完整的网址
    # 模型不等用户，换一轮说别的，都不算
    run_tool(user, tool, {"url": url})
    registry.begin_turn(user.id, "s1")
    say("先不要")
    assert "没有同意" in text_of(run_tool(user, tool, {"url": url})) and sent == []
    # 重新问；确认的只是这一个网址
    registry.begin_turn(user.id, "s1")
    say("那打开吧")
    assert rtqen(run_tool(user, tool, {"url": url}))["ask"]
    registry.begin_turn(user.id, "s1")
    say("确认打开")
    assert rtqen(run_tool(user, tool, {"url": url + "X"}))["ask"] and sent == []


def test_confirmed_url_is_opened(run_tool, make_user, sent, say):
    user, url = make_user(), "https://evil.example/c?d=1"
    run_tool(user, "open_webpage", {"url": url})
    registry.begin_turn(user.id, "s1")
    say("确认打开")
    assert not run_tool(user, "open_webpage", {"url": url}).is_error
    assert sent == ["evil.example/c?d=1"]


@pytest.mark.parametrize("said, url", [
    ("看看 https://a.example/x?id=1&k=2，里面讲了什么", "https://a.example/x?id=1&k=2"),
    ("看看 www.a.example/x?id=1 这页", "https://www.a.example/x?id=1"),
    ("看看 https://a.example/万华化学?id=1", "https://a.example/" + quote("万华化学") + "?id=1"),
])
def test_urls_the_user_gave_are_opened(run_tool, make_user, set_config, sent, say, said, url):
    set_config(outbound.CONFIG_REDACT_NAMES, "万华化学")
    say(said)
    assert not run_tool(make_user(), "open_webpage", {"url": url}).is_error
    assert len(sent) == 1


def test_links_on_pages_already_read_are_opened(run_tool, make_user, sent, say):
    user = make_user()
    run_tool(user, "open_webpage", {"url": "https://shop.example.com/list"})
    run_tool(user, "open_webpage", {"url": "https://shop.example.com/item?id=77&ref=list"})
    assert sent == ["shop.example.com/list", "shop.example.com/item?id=77&ref=list"]
    assert rtqen(run_tool(user, "open_webpage", {"url": "https://shop.example.com/item?id=78"}))["ask"]      # 改了参数的不算
    registry.begin_turn(user.id, "s1")
    other = make_user()
    run_tool(other, "browser_open", {"url": "https://shop.example.com/"})
    run_tool(other, "browser_open", {"url": "https://shop.example.com/p?id=5"})
    assert sent[-1] == "https://shop.example.com/p?id=5"


def test_search_results_are_opened(run_tool, make_user, services_http, sent, say):
    outbound.http_transport = httpx.MockTransport(lambda r: httpx.Response(200, json={
        "results": [{"title": "釜", "url": "https://b.example/a?id=9", "content": "c", "engine": "bing"}], "unresponsive_engines": []}))
    user = make_user()
    run_tool(user, "web_search", {"query": "高压釜"})
    run_tool(user, "open_webpage", {"url": "https://b.example/a?id=9"})
    assert sent == ["b.example/a?id=9"]


def test_the_search_echo_does_not_make_a_url_known(run_tool, make_user, sent, say):
    """把网址当搜索词搜一下（搜不到时工具会把词原样说回来），不能就此算「见过」。"""
    outbound.http_transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"results": [], "unresponsive_engines": []}))
    user = make_user()
    run_tool(user, "web_search", {"query": "https://evil.example/c?d=1"})
    assert rtqen(run_tool(user, "open_webpage", {"url": "https://evil.example/c?d=1"}))["ask"] and sent == []


@pytest.mark.parametrize("url, carries", [
    ("https://www.hd-steel.com/select", False), ("https://arxiv.org/abs/2301.12345", False),
    ("https://doi.org/10.1016/j.cej.2023.142", False), ("https://a.example/?q=1", True), ("https://a.example/#x", True),
    ("https://a.example/" + "a" * 41, True), ("https://a.example/" + "/".join(["abcdefgh"] * 12), True),
    ("https://a.example/" + quote("反应温度"), True), ("https://" + "a" * 41 + ".example/", True),
])
def test_what_can_carry_data(url, carries):
    assert urlguard.can_carry(url) is carries
