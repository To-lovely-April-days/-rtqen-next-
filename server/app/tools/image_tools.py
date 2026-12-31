"""图片的三个工具：看图（view_image）、识别文字（ocr_image）、画图改图（make_image）。照搬老系统的说明和规矩。

- 看图、识别文字：把本对话附件里的图片交给看图模型（公司模型的图片输入）；不是图片的附件直接给解析出的文字。
  后台没开看图（``vision.enabled``，默认没开）就不给这两个工具。
- 画图改图：把要求（英文）交给图像服务（deploy/imagegen），一次出两张候选，存成这条对话做出来的文件，
  回答里放一张图片卡。一次回答最多出两轮。后台没填图像服务的地址，这个工具就不给。
"""
from __future__ import annotations

import base64
import json
from typing import Any

from app.tools import files, services
from app.tools.base import ToolContext, ToolOutcome, ToolProblem, arg_str, obj, string, tool
from app.tools.blocks import clip
from app.tools.registry import Evidence

MAX_THUMB_BYTES = 1_500_000


def _look(ctx: ToolContext, args: dict, ocr: bool) -> ToolOutcome:
    name = arg_str(args, "file") or ""
    att = files.find_attachment(files.list_attachments(ctx), name)
    if att is None:
        return ToolOutcome(f"本对话里没有叫「{name}」的附件。", summary="找不到附件", detail=name)
    if not att.is_image:
        # PDF / Word：解析时已经读出文字（扫描件也经解析引擎识别过），直接给
        text = files.read_text(ctx, att).replace("\f", "\n").strip()
        if not text:
            return ToolOutcome("这个附件没有解析出文字（可能是纯图片的扫描件而解析引擎没识别）。", summary="没有文字", detail=name)
        cards = [{"kind": "ocr", "file": att.name, "text": clip(text, 12000), "note": "这是文件解析时读出的文字"}] if ocr else []
        return ToolOutcome(f"「{att.name}」不是图片，下面是解析出的文字：\n{clip(text, 6000)}", summary="解析出的文字",
                           detail=att.name, cards=cards)
    data = files.read_bytes(ctx, att.id)
    question = arg_str(args, "question") or ""
    instruction = ("把图片里的文字逐行原样转写出来，保持原来的行和表格顺序；看不清的字写成 [看不清]，不要猜，不要加解释。" if ocr
                   else f"请仔细看图回答：{question}\n只描述图里确实能看到的内容，位号、数字照图上写；看不清就说看不清，不要猜。")
    ctx.progress(0, 1, f"正在看图：{clip(att.name, 30)}")
    try:
        answer = services.model_see(ctx.db, data, att.image_type, instruction).strip()
    except services.VisionDown:
        return ToolOutcome("看图模型现在用不了（模型不支持图片输入或没开启）。", summary="看图不可用", detail=name)
    thumb = f"data:{att.image_type};base64,{base64.b64encode(data).decode('ascii')}" if len(data) <= MAX_THUMB_BYTES else None
    e = ctx.conv.add(
        f"img:{att.id}:{'ocr' if ocr else question}",
        lambda n: Evidence(n, "attachment", f"{att.name}（本对话上传）",
                           ("识别出的文字：" if ocr else f"看图（{question}）：") + answer,
                           file_name=att.name, classification="Internal"))
    card: dict[str, Any] = ({"kind": "ocr", "file": att.name, "text": answer, "note": "看不清的地方标了 [看不清]，请对照原件"} if ocr
                            else {"kind": "image", "file": att.name, "question": question, "answer": answer, "thumb": thumb})
    return ToolOutcome(
        f"[{e.n}] {'识别出的文字' if ocr else '看图结果'}（模型看图生成，位号和数字可能有误，回答时提醒以原图为准）：\n{clip(answer, 4000)}",
        summary="已识别" if ocr else "已看图", detail=att.name if ocr else f"{att.name}：{clip(question, 40)}",
        cards=[card], sources=[e])


@tool(
    "view_image", label="看图",
    description="看本对话上传的图片（图纸、PID 图、照片、截图），带着问题看，回答图里的具体内容。",
    schema=obj({"file": string("附件文件名"), "question": string("要在图里看什么，如「R-101 出口接的是什么」")}, "file", "question"),
    config_key="view_image", allowed=lambda me, db: services.vision_on(db), slow=True, private=("file", "question"),
)
def view_image(ctx: ToolContext, args: dict) -> ToolOutcome:
    return _look(ctx, args, ocr=False)


@tool(
    "ocr_image", label="识别文字",
    description="把本对话上传的图片或扫描件里的文字逐行读出来（手写询价单、拍照的铭牌、扫描页）。PDF/Word 附件直接返回已解析出的文字。",
    schema=obj({"file": string("附件文件名")}, "file"),
    config_key="view_image", allowed=lambda me, db: services.vision_on(db), slow=True, private=("file",),
)
def ocr_image(ctx: ToolContext, args: dict) -> ToolOutcome:
    return _look(ctx, args, ocr=True)


_BAD_NAME = set('\\/:*?"<>|')
_SHAPES = {"square": (1024, 1024), "wide": (1024, 576), "tall": (768, 1024)}


def _stem(name: str) -> str:
    return name.rsplit(".", 1)[0] if "." in name else name


@tool(
    "make_image", label="画图",
    description=(
        "画图、改图：把要求交给图像模型，一次出 2 张候选图给用户挑。只用于要好看的图——形象、吉祥物、海报底图、配图、宣传用的效果图；"
        "工程图、流程图、带尺寸的图、数据图表不要用它（它画不准结构和尺寸）。"
        "prompt 用英文写，要具体：画面里有什么、什么风格、什么背景。改图时先写保留什么（Keep the helmet design, the colors and the outfit details），再写改什么，"
        "改的地方说到能照着画的程度（the head is much smaller, about one third of the total height; the legs are much longer），不要只写「更好看」。"
        "图里要出现的英文字用引号写明；它写不对中文字，图里需要中文字时不要让它写，告诉用户字要另外加。换姿势时写明 exactly two arms and two hands。"
        "你看不到它出的图：回答里不要描述图里的细节，请用户自己看、挑一张，要改再说。"),
    schema=obj({
        "title": string("这张图的中文短名，做文件名用，如「吉祥物-调比例」"),
        "prompt": string("给图像模型的要求：英文、具体"),
        "image": string("要在哪张图上改：本对话附件的文件名，或者这个对话里之前出的图的文件名（接着改时用）。从头画就不填"),
        "shape": {"type": "string", "enum": ["square", "wide", "tall"],
                  "description": "画幅：square 方图、wide 横图（16:9）、tall 竖图（3:4）。不填：改图跟原图一样，从头画出方图"},
    }, "title", "prompt"),
    allowed=lambda me, db: bool(services.image_gen_url(db)),
    config_key="make_image", slow=True, private=("prompt", "image"),
)
def make_image(ctx: ToolContext, args: dict) -> ToolOutcome:
    prompt = arg_str(args, "prompt") or ""
    title = "".join("_" if (ch in _BAD_NAME or ord(ch) < 32) else ch for ch in (arg_str(args, "title") or "图"))[:40]
    memo = ctx.conv.turn.memo
    if int(memo.get("image_rounds") or 0) >= 2:
        return ToolOutcome("这次回答已经出过两轮图了，不再出：请用户先从已有的图里挑一张，或者说清楚还要怎么改。",
                           summary="不再出", detail=title, failed=True)

    base_image: bytes | None = None
    base_name: str | None = None
    want = arg_str(args, "image")
    before = files.made_before(ctx, "png")
    if want:
        low = want.lower()
        prev = next((f for f in before if f.name.lower() == low), None) or next((f for f in before if _stem(f.name).lower() == low), None)
        if prev is not None:
            base_name = prev.name
            base_image = files.read_made_bytes(ctx, prev.file_id)
        else:
            attachments = files.list_attachments(ctx)
            att = files.find_attachment(attachments, want) if attachments else None
            if att is None:
                return ToolOutcome(f"找不到叫「{want}」的图：image 要写本对话附件的文件名，或者这个对话里之前出的图的文件名；从头画就不要填 image。",
                                   summary="找不到图", detail=want, failed=True)
            if not att.is_image:
                return ToolOutcome(f"《{att.name}》不是图片，不能在它上面改图。", summary="不是图片", detail=att.name, failed=True)
            base_name = att.name
            base_image = files.read_bytes(ctx, att.id)
        if not base_image:
            return ToolOutcome(f"《{base_name}》已经过了保留期被清掉了，没法在它上面改：请用户重新上传，或者从头画。",
                               summary="图已清掉", detail=want, failed=True)

    width, height = _SHAPES.get(arg_str(args, "shape") or "", (None, None))
    memo["image_rounds"] = int(memo.get("image_rounds") or 0) + 1
    ctx.progress(0, 1, "正在出图（要一会儿）")
    try:
        r = services.image_generate(ctx.db, prompt, base_image, width, height, 2)
    except services.ImageGenError as e:
        if e.unavailable:
            return ToolOutcome(f"图像服务现在用不了（{e.message}）。如实告诉用户这次没出成图、过一会儿再试，不要用代码或组件拼一个代替。",
                               summary="出图不可用", detail=title, failed=True)
        return ToolOutcome(f"图没出成：{e.message}。改一下再调用一次，或者如实告诉用户。", summary="没出成", detail=title, failed=True)

    # 存成这个对话做出来的文件；同一个短名这个对话里用过了就接着往后编号，文件名不重（接着改时要按文件名找）
    taken = {f.name.lower() for f in before}
    info = json.loads(json.dumps({"tool": "make_image", "prompt": clip(prompt, 1500), "basedOn": base_name}))
    pics: list[dict[str, str]] = []
    names: list[str] = []
    first_id = ""
    nxt = 1
    for data in r.images:
        while f"{title}-{nxt}.png".lower() in taken:
            nxt += 1
        name = f"{title}-{nxt}.png"
        taken.add(name.lower())
        try:
            saved = files.save_made(ctx, name, data, "png", info)
        except ToolProblem:
            break
        first_id = first_id or saved.id
        pics.append({"name": saved.name, "url": saved.url})
        names.append(saved.name)
    if not names:
        return ToolOutcome("图出来了，但没能存下来交给用户：存文件的地方现在用不了。如实告诉用户这次没出成图。",
                           summary="没存上", detail=title, failed=True)

    card = {"kind": "made_image", "title": title, "basedOn": base_name, "prompt": clip(prompt, 600), "images": pics, "seconds": r.seconds}
    if base_image:
        card["fromFiles"] = True          # 在附件上改的：后台看别人的回答时不给看
    files.audit_made(ctx, "qa.image.made", first_id, {"title": title, "count": len(names), "edit": base_name is not None})
    listed = "、".join(f"《{n}》" for n in names)
    based = f"（在《{base_name}》上改的）" if base_name else ""
    text = (f"已经出了 {len(names)} 张图并显示给用户：{listed}{based}。"
            "你看不到这些图，回答里不要描述图里的细节：一两句话说明是按什么要求出的，请用户自己看、挑一张。"
            "提醒一句：图是图像模型画的，细节可能和原图有出入，图里的中文字可能不对。"
            "用户要接着改某一张时，下次调用把 image 写成那张的文件名。")
    return ToolOutcome(text, summary=f"出了 {len(names)} 张", detail=title, cards=[card])
