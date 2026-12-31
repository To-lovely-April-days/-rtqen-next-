"""/api/web：开关和角色、读网页、代取图片和图标、运行 Python。"""
import json

import httpx
import pytest

from app.modules.webpanel import fetch
from tests.webpanel.test_reader import ARTICLE

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20
ICO = b"\x00\x00\x01\x00" + b"0" * 20


@pytest.fixture()
def staff(auth_client):
    return auth_client(permissions=["qa.internal"])


def test_caps_follow_the_assistant_switches(staff, auth_client, set_config):
    assert staff.get("/api/web/caps").json() == {"web": True, "python": True, "browser": True}
    set_config("assistant.tool.run_python", "off")
    set_config("assistant.tool.fetch_url.roles", "admin")
    assert staff.get("/api/web/caps").json() == {"web": False, "python": False, "browser": True}
    for r in (staff.get("/api/web/read", params={"url": "https://a.com"}), staff.post("/api/web/python", json={"code": "1"}),
              staff.get("/api/web/image", params={"url": "https://a.com/a.png"}), staff.get("/api/web/favicon", params={"host": "a.com"})):
        assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN"
    customer = auth_client(role="customer", kind="Customer")
    assert customer.get("/api/web/caps").json() == {"web": False, "python": False, "browser": False}


def test_caps_need_login(client):
    assert client.get("/api/web/caps").status_code == 401


def test_read_returns_blocks(staff, public, audit_rows):
    seen = []

    def site(req):
        seen.append(req)
        if req.url.path == "/old":
            return httpx.Response(302, headers={"location": "/news/a.html"})
        return httpx.Response(200, headers={"content-type": "text/html; charset=gbk", "x-frame-options": "DENY"},
                              content=ARTICLE.encode("gbk", errors="xmlcharrefreplace"))
    public(site)
    r = staff.get("/api/web/read", params={"url": "https://example.org/old"}).json()
    assert r["ok"] is True and r["note"] is None and r["url"] == "https://example.org/news/a.html"
    assert r["embeddable"] is False and r["title"] == "镍基合金对比" and r["site"] == "腐蚀网" and r["fetchedAt"]
    assert set(r["blocks"][0]) == {"type", "text", "level", "rows", "src"}
    assert r["markdown"].startswith("# 镍基合金对比")
    assert seen[0].url.host == "93.184.216.34" and seen[0].headers["host"] == "example.org"      # 连的是查过的那个地址
    row, = audit_rows("web.read")
    assert row.detail["url"] == "https://example.org/news/a.html"


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://10.0.0.5/", "file:///etc/passwd", "https://a.com:8080/", "",
                                 "http://169.254.169.254/latest", "http://[::1]/", "http://u:p@a.com/"])
def test_read_only_opens_public_sites(staff, public, url):
    def never(req):
        raise AssertionError("不该连出去")
    public(never)
    r = staff.get("/api/web/read", params={"url": url})
    assert r.status_code == 200 and r.json()["ok"] is False and r.json()["note"].startswith("打不开：")


def test_redirect_and_dns_into_the_intranet_are_blocked(staff, public):
    public(lambda req: httpx.Response(302, headers={"location": "http://192.168.1.1/"}))
    r = staff.get("/api/web/read", params={"url": "https://a.com/"}).json()
    assert r["ok"] is False and "内网" in r["note"]
    public(lambda req: httpx.Response(200, text="x"), resolver=lambda h, p: ["172.18.0.3"])
    assert "内网" in staff.get("/api/web/read", params={"url": "https://a.com/"}).json()["note"]


def test_read_explains_what_it_cannot_show(staff, public):
    def note(resp):
        public(lambda req: resp)
        r = staff.get("/api/web/read", params={"url": "https://a.com/x"}).json()
        assert r["ok"] is False
        return r["note"]
    assert "PDF" in note(httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF"))
    assert "拒绝" in note(httpx.Response(403))
    assert "500" in note(httpx.Response(500))
    assert "不是网页" in note(httpx.Response(200, headers={"content-type": "image/png"}, content=PNG))
    assert "没有读到正文" in note(httpx.Response(200, headers={"content-type": "text/html"}, text="<html><body></body></html>"))

    def slow(req):
        raise httpx.ReadTimeout("慢")
    public(slow)
    assert "超时" in staff.get("/api/web/read", params={"url": "https://a.com/x"}).json()["note"]


def test_image_proxy_takes_bitmaps_only(staff, public):
    seen = []

    def answer(kind, data, **headers):
        def site(req):
            seen.append(req.headers.get("referer"))
            return httpx.Response(200, headers={"content-type": kind, **headers}, content=data)
        public(site)
        return staff.get("/api/web/image", params={"url": "https://a.com/i"})
    ok = answer("image/png", PNG)
    assert ok.status_code == 200 and ok.content == PNG and ok.headers["x-content-type-options"] == "nosniff"
    assert seen == ["https://a.com/"]
    assert answer("image/svg+xml", b"<svg/>").status_code == 404
    assert answer("text/html", b"<html>").status_code == 404
    assert answer("image/png", b"0" * (fetch.IMAGE_CAP + 5)).status_code == 404
    assert staff.get("/api/web/image", params={"url": "http://127.0.0.1/a.png"}).status_code == 404


def test_favicon_from_home_page_and_cached(staff, public):
    paths = []

    def site(req):
        paths.append(req.url.path)
        if req.url.path == "/favicon.ico":
            return httpx.Response(404)
        if req.url.path == "/":
            return httpx.Response(200, headers={"content-type": "text/html"},
                                  text="<link rel='mask-icon' href='/m.svg'><link rel=apple-touch-icon href=/big.png><link rel=\"shortcut icon\" href=\"/s.ico\">")
        return httpx.Response(200, headers={"content-type": "text/plain"}, content=ICO)
    public(site)
    for _ in range(2):
        r = staff.get("/api/web/favicon", params={"host": "A.com"})
        assert r.status_code == 200 and r.headers["content-type"] == "image/x-icon" and r.content == ICO
    assert paths == ["/favicon.ico", "/", "/s.ico"]
    for bad in ("localhost", "a.com/x", ""):
        assert staff.get("/api/web/favicon", params={"host": bad}).status_code == 404
    assert staff.get("/api/web/favicon", params={"host": "10.0.0.1"}).status_code == 404
    assert len(paths) == 3


def test_icon_links_order_and_sniff():
    assert fetch.icon_links('<link rel="apple-touch-icon" href="/a.png"><link rel="icon" href="/b.svg"><link rel="icon" href="/c.png?v=1">'
                            '<link rel="stylesheet" href="/d.css">') == ["/c.png?v=1", "/a.png"]
    assert fetch.sniff_image(b"RIFF1234WEBPxx") == "image/webp" and fetch.sniff_image(b"<svg>") is None


def test_run_python(staff, inner, audit_rows):
    sent = []

    def sandbox(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"stdout": "4\n" + "x" * 30000, "error": None, "images": ["aGk="], "seconds": 0.3})
    inner(sandbox)
    r = staff.post("/api/web/python", json={"code": "print(2+2)"}).json()
    assert r["stdout"].startswith("4\n") and len(r["stdout"]) == 20000
    assert (r["error"], r["images"], r["seconds"]) == (None, ["aGk="], 0.3)
    assert sent[0]["code"] == "print(2+2)" and sent[0]["timeout"] == 30
    assert audit_rows("web.python")[0].detail == {"chars": 10, "seconds": 0.3}
    for code in ("  ", "x" * 50_001, None):
        bad = staff.post("/api/web/python", json={"code": code})
        assert bad.status_code == 400 and bad.json()["code"] == "BAD_CODE"

    def down(req):
        raise httpx.ConnectError("没起来")
    inner(down)
    r = staff.post("/api/web/python", json={"code": "1"})
    assert r.status_code == 503 and r.json() == {"code": "SANDBOX_DOWN", "message": "计算环境现在连不上"}
