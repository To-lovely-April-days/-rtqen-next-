"""看图、识别文字、画图改图。看图模型、图像服务都是假的。"""
from __future__ import annotations

import base64
import json

import httpx

from tests.tools.conftest import rtqen, text_of

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def _vision(seen: list[dict], answer: str = "R-101 出口接的是 E-101 冷却器", status: int = 200):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "model.internal"
        seen.append(json.loads(request.content))
        if status != 200:
            return httpx.Response(status, json={"error": "image input not supported"})
        return httpx.Response(200, json={"choices": [{"message": {"content": answer}}]})

    return handler


def test_view_image_asks_the_vision_model_and_shows_the_picture(run_tool, make_user, attachments, services_http, set_config):
    set_config("model.chat.url", "http://model.internal/v1")
    set_config("vision.enabled", "true")
    seen: list[dict] = []
    services_http(_vision(seen))
    attachments.add("PID-加氢.png", PNG, mime="application/octet-stream")          # 浏览器给的类型不对：按扩展名定
    r = run_tool(make_user(), "view_image", {"file": "PID-加氢.png", "question": "R-101 出口接的是什么"})
    assert not r.is_error, text_of(r)
    sent = seen[0]["messages"]
    assert "请仔细看图回答：R-101 出口接的是什么" in sent[0]["content"] and "看不清就说看不清，不要猜" in sent[0]["content"]
    assert sent[1]["content"][1]["image_url"]["url"] == "data:image/png;base64," + base64.b64encode(PNG).decode()
    assert text_of(r).startswith("[1] 看图结果（模型看图生成，位号和数字可能有误，回答时提醒以原图为准）：\nR-101 出口接的是 E-101 冷却器")
    card = rtqen(r)["cards"][0]
    assert card["kind"] == "image" and card["file"] == "PID-加氢.png" and card["answer"] == "R-101 出口接的是 E-101 冷却器"
    assert card["thumb"].startswith("data:image/png;base64,")
    assert rtqen(r)["sources"][0]["kind"] == "attachment" and rtqen(r)["step"]["result"] == "已看图"


def test_ocr_reads_text_and_non_images_give_parsed_text(run_tool, make_user, attachments, services_http, set_config):
    set_config("model.chat.url", "http://model.internal/v1")
    set_config("vision.enabled", "true")
    seen: list[dict] = []
    services_http(_vision(seen, "型号 HT-50\n设计压力 10 MPa\n[看不清]"))
    attachments.add("铭牌.jpg", b"\xff\xd8jpeg", mime="image/jpeg")
    attachments.add("询价单.pdf", b"%PDF", text="【第 1 页】\n询价单：50L 加氢釜一台")
    user = make_user()
    r = run_tool(user, "ocr_image", {"file": "铭牌.jpg"})
    assert "逐行原样转写" in seen[0]["messages"][0]["content"]
    card = rtqen(r)["cards"][0]
    assert card == {"kind": "ocr", "file": "铭牌.jpg", "text": "型号 HT-50\n设计压力 10 MPa\n[看不清]", "note": "看不清的地方标了 [看不清]，请对照原件"}
    pdf = run_tool(user, "ocr_image", {"file": "询价单.pdf"})
    assert len(seen) == 1                                                       # 不是图片：不去问看图模型
    assert "不是图片，下面是解析出的文字" in text_of(pdf) and "50L 加氢釜一台" in text_of(pdf)
    assert rtqen(pdf)["cards"][0]["note"] == "这是文件解析时读出的文字"
    assert "本对话里没有叫「没有.png」的附件" in text_of(run_tool(user, "view_image", {"file": "没有.png", "question": "x"}))


def test_model_that_takes_no_pictures_is_reported(run_tool, make_user, attachments, services_http, set_config):
    set_config("model.chat.url", "http://model.internal/v1")
    set_config("vision.enabled", "true")
    services_http(_vision([], status=400))
    attachments.add("图.png", PNG, mime="image/png")
    r = run_tool(make_user(), "view_image", {"file": "图.png", "question": "有什么"})
    assert "看图模型现在用不了" in text_of(r) and rtqen(r)["cards"] == []


# ── 画图改图 ─────────────────────────────────────────

class ImageGen:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.fail: tuple[int, str] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "imagegen" and request.url.path == "/v1/images"
        assert request.headers.get("content-length") == str(len(request.content))
        self.requests.append(json.loads(request.content))
        if self.fail is not None:
            return httpx.Response(self.fail[0], json={"error": self.fail[1]})
        return httpx.Response(200, json={"images": [base64.b64encode(PNG + b"1").decode(), base64.b64encode(PNG + b"2").decode()],
                                         "width": 1024, "height": 576, "seconds": 8.5})


def test_make_image_is_hidden_until_the_service_is_configured(run_tool, make_user, set_config):
    off = run_tool(make_user(), "make_image", {"title": "吉祥物", "prompt": "a cute robot mascot"})
    assert off.is_error and "没有开启" in text_of(off)


def test_make_image_saves_two_candidates_and_shows_a_picture_card(run_tool, make_user, attachments, services_http, set_config, audit_rows):
    set_config("assistant.image_gen_url", "http://imagegen:8003/")
    gen = ImageGen()
    services_http(gen)
    user = make_user()
    r = run_tool(user, "make_image", {"title": "吉祥物/初稿", "prompt": "a cute robot mascot, flat style", "shape": "wide"})
    assert not r.is_error, text_of(r)
    assert gen.requests[0] == {"prompt": "a cute robot mascot, flat style", "n": 2, "width": 1024, "height": 576}
    assert [m.name for m, _, _ in attachments.made] == ["吉祥物_初稿-1.png", "吉祥物_初稿-2.png"]
    card = rtqen(r)["cards"][0]
    assert card["kind"] == "made_image" and card["title"] == "吉祥物_初稿" and card["basedOn"] is None and card["seconds"] == 8.5
    assert card["images"] == [{"name": m.name, "url": m.url} for m, _, _ in attachments.made]
    assert "已经出了 2 张图并显示给用户：《吉祥物_初稿-1.png》、《吉祥物_初稿-2.png》。" in text_of(r) and "你看不到这些图" in text_of(r)
    assert audit_rows("qa.image.made")[-1].detail == {"title": "吉祥物_初稿", "count": 2, "edit": False}

    # 接着改其中一张：底图按文件名找这条对话里之前出的图；文件名接着往后编号
    r2 = run_tool(user, "make_image", {"title": "吉祥物/初稿", "prompt": "Keep the helmet. The legs are much longer.", "image": "吉祥物_初稿-2"})
    assert gen.requests[1]["image"] == base64.b64encode(PNG + b"2").decode() and "width" not in gen.requests[1]
    assert rtqen(r2)["cards"][0]["basedOn"] == "吉祥物_初稿-2.png"
    assert [i["name"] for i in rtqen(r2)["cards"][0]["images"]] == ["吉祥物_初稿-3.png", "吉祥物_初稿-4.png"]
    assert "（在《吉祥物_初稿-2.png》上改的）" in text_of(r2)

    # 一次回答最多出两轮
    third = run_tool(user, "make_image", {"title": "再来", "prompt": "another one"})
    assert third.is_error and "已经出过两轮图了" in text_of(third) and len(gen.requests) == 2


def test_make_image_edits_an_uploaded_picture_and_rejects_non_pictures(run_tool, make_user, attachments, services_http, set_config):
    set_config("assistant.image_gen_url", "http://imagegen:8003")
    gen = ImageGen()
    services_http(gen)
    attachments.add("产品照片.jpg", b"\xff\xd8photo", mime="image/jpeg")
    attachments.add("技术协议.docx", b"PK")
    user = make_user()
    r = run_tool(user, "make_image", {"title": "海报底图", "prompt": "Keep the product. Add a clean blue background.", "image": "产品照片.jpg"})
    assert gen.requests[0]["image"] == base64.b64encode(b"\xff\xd8photo").decode() and rtqen(r)["cards"][0]["basedOn"] == "产品照片.jpg"
    assert "不是图片，不能在它上面改图" in text_of(run_tool(make_user(), "make_image", {"title": "x", "prompt": "y", "image": "技术协议.docx"}))
    assert "找不到叫「没有这张」的图" in text_of(run_tool(make_user(), "make_image", {"title": "x", "prompt": "y", "image": "没有这张"}))


def test_image_service_trouble_is_told_apart_from_a_bad_request(run_tool, make_user, attachments, services_http, set_config):
    set_config("assistant.image_gen_url", "http://imagegen:8003")
    gen = ImageGen()
    services_http(gen)
    gen.fail = (503, "显存不够")
    busy = run_tool(make_user(), "make_image", {"title": "a", "prompt": "x"})
    assert busy.is_error and "图像服务现在用不了（显存不够）" in text_of(busy) and "不要用代码或组件拼一个代替" in text_of(busy)
    gen.fail = (400, "prompt 太长")
    bad = run_tool(make_user(), "make_image", {"title": "a", "prompt": "x"})
    assert "图没出成：prompt 太长" in text_of(bad) and attachments.made == []
