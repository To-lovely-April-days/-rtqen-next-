"""头像：哪些地址能用、编号怎么算怎么认、是不是图片（照 AvatarsTests.cs 翻的）；再加取头像的接口。"""
import uuid

import httpx
import pytest

from app.modules.org import avatar_service, avatars

WHO = uuid.UUID("0f8fad5b-d9cb-469f-a165-70867728950e")
URL = "https://static-legacy.dingtalk.com/media/lADPD3lGs_abc_640_640.jpg"
JPEG = b"\xff\xd8\xff\xe0" + b"\0" * 64


@pytest.mark.parametrize("url,ok", [
    ("https://static-legacy.dingtalk.com/media/a.jpg", True),
    ("https://dingtalk.com/a.jpg", True),
    ("http://static-legacy.dingtalk.com/media/a.jpg", False),    # 不是 https
    ("https://evil-dingtalk.com/a.jpg", False),                   # 只是名字像
    ("https://127.0.0.1/a.jpg", False),
    ("", False),
    (None, False),
])
def test_only_dingtalk_https_addresses_are_usable(url, ok):
    assert avatars.avatar_usable(url) is ok


def test_token_names_the_user_and_changes_with_the_picture():
    token = avatars.avatar_token(WHO, URL)
    assert len(token) == 49
    assert token.startswith(WHO.hex + "-")
    assert token == avatars.avatar_token(WHO, " " + URL + " ")                 # 前后空格不算换了头像
    assert token != avatars.avatar_token(WHO, URL.replace("abc", "xyz"))        # 换了头像，编号跟着变
    assert avatars.avatar_path(WHO, URL) == "/api/avatars/" + token
    assert avatars.avatar_token(WHO, None) is None
    assert avatars.avatar_path(WHO, "http://example.com/a.jpg") is None


def test_token_matches_the_old_system():
    # 老系统：账号编号（32 位十六进制）+ 横线 + 地址 SHA-256 的前 16 位（大写）
    import hashlib
    assert avatars.avatar_token(WHO, URL) == WHO.hex + "-" + hashlib.sha256(URL.encode()).hexdigest().upper()[:16]


def test_token_gives_back_the_user():
    assert avatars.try_user(avatars.avatar_token(WHO, URL)) == WHO
    assert avatars.try_user("not-a-token") is None
    assert avatars.try_user(WHO.hex + "-zzzzzzzzzzzzzzzz") is None      # 指纹不是十六进制
    assert avatars.try_user(WHO.hex + "/../../etc/passwd..") is None
    assert avatars.try_user(None) is None


def test_only_real_pictures_are_kept():
    assert avatars.image_type(bytes([0xFF, 0xD8, 0xFF, 0xE0, 0, 0])) == "image/jpeg"
    assert avatars.image_type(bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A])) == "image/png"
    assert avatars.image_type(b"GIF89a....") == "image/gif"
    assert avatars.image_type(b"RIFF\0\0\0\0WEBPVP8 ") == "image/webp"
    assert avatars.image_type(b"<html>not found</html>") is None
    assert avatars.image_type(b"") is None


# ── 接口 ──

def _serve(handler):
    calls = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return handler(request)

    avatar_service.set_transport(httpx.MockTransport(wrapped))
    return calls


def test_avatar_is_downloaded_once_then_served_from_disk(client, make_user, tmp_path):
    user = make_user("lin", avatar_url=URL)
    token = avatars.avatar_token(user.id, URL)
    calls = _serve(lambda r: httpx.Response(200, content=JPEG))

    r = client.get(f"/api/avatars/{token}")        # 不用登录
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    assert r.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert r.content == JPEG
    assert (tmp_path / "files" / "avatars" / token).read_bytes() == JPEG

    assert client.get(f"/api/avatars/{token}").status_code == 200
    assert calls == [URL]                           # 第二次直接给存着的，不再去钉钉


def test_stale_or_wrong_tokens_get_404_and_are_not_cached(client, make_user):
    user = make_user("lin", avatar_url=URL)
    calls = _serve(lambda r: httpx.Response(200, content=JPEG))
    old = avatars.avatar_token(user.id, URL.replace("abc", "old"))     # 换头像之前的编号
    for token in (old, "not-a-token", avatars.avatar_token(uuid.uuid4(), URL)):
        r = client.get(f"/api/avatars/{token}")
        assert r.status_code == 404
        assert r.headers["cache-control"] == "no-store"
    assert calls == []


def test_non_pictures_and_failures_are_not_stored_and_wait_before_retry(client, make_user, tmp_path, monkeypatch):
    user = make_user("lin", avatar_url=URL)
    token = avatars.avatar_token(user.id, URL)
    calls = _serve(lambda r: httpx.Response(200, content=b"<html>not found</html>"))
    assert client.get(f"/api/avatars/{token}").status_code == 404
    assert client.get(f"/api/avatars/{token}").status_code == 404
    assert len(calls) == 1                          # 十分钟内不再去试
    assert not (tmp_path / "files" / "avatars" / token).exists()

    # 过了十分钟再试，这回下载到了
    real = avatar_service.time.time
    monkeypatch.setattr(avatar_service.time, "time", lambda: real() + avatar_service.RETRY_AFTER_SECONDS + 1)
    avatar_service._transport = httpx.MockTransport(lambda r: httpx.Response(200, content=JPEG))
    assert client.get(f"/api/avatars/{token}").status_code == 200


def test_too_big_or_unreachable_pictures_are_refused(client, make_user):
    user = make_user("lin", avatar_url=URL)
    token = avatars.avatar_token(user.id, URL)
    _serve(lambda r: httpx.Response(200, content=b"\xff\xd8\xff" + b"\0" * (avatars.MAX_BYTES + 1)))
    assert client.get(f"/api/avatars/{token}").status_code == 404

    def boom(request):
        raise httpx.ConnectError("连不上")

    _serve(boom)
    assert client.get(f"/api/avatars/{token}").status_code == 404
    _serve(lambda r: httpx.Response(302, headers={"Location": "https://127.0.0.1/a.jpg"}))
    assert client.get(f"/api/avatars/{token}").status_code == 404     # 不跟着跳转走


def test_a_broken_saved_file_is_downloaded_again(client, make_user, tmp_path):
    user = make_user("lin", avatar_url=URL)
    token = avatars.avatar_token(user.id, URL)
    folder = tmp_path / "files" / "avatars"
    folder.mkdir(parents=True)
    (folder / token).write_bytes(b"broken")
    _serve(lambda r: httpx.Response(200, content=JPEG))
    assert client.get(f"/api/avatars/{token}").content == JPEG
    assert (folder / token).read_bytes() == JPEG


def test_avatars_are_only_fetched_from_public_addresses(client, make_user):
    from app.tools import outbound

    where = {"ip": "10.0.0.5"}
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.host, request.headers["host"]))
        return httpx.Response(200, content=JPEG)

    outbound.set_fetcher(outbound.WebFetcher(transport=httpx.MockTransport(handler), resolver=lambda host, port: [where["ip"]]))
    try:
        token = avatars.avatar_token(make_user("lin", avatar_url=URL).id, URL)
        assert client.get(f"/api/avatars/{token}").status_code == 404 and sent == []
        where["ip"] = "93.184.216.34"
        avatar_service.set_transport(None)               # 忘掉「十分钟内不再试」
        assert client.get(f"/api/avatars/{token}").status_code == 200
        assert sent == [("93.184.216.34", "static-legacy.dingtalk.com")]
    finally:
        outbound.set_fetcher(None)
