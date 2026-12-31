"""和对话附件有关的三个工具：看附件（read_attachments）、两份文件逐条对照（compare_documents）、整份翻译（translate_file）。

照搬老系统的说明和交回的样子。附件由对话附件那一块管，这里通过 ``files.py`` 里约定的几个函数读写。
"""
from __future__ import annotations

import logging
from typing import Any

from app.core.audit import write_audit
from app.tools import access, doccompare, files, services, translation
from app.tools.base import (
    TOOLS, ToolContext, ToolOutcome, ToolProblem, arg_int, arg_str, integer, obj, string, tool, tool_allowed,
)
from app.tools.blocks import clip
from app.tools.registry import Evidence

log = logging.getLogger("rtqen.tools")

COMPARE_BATCH = 30
COMPARE_MAX_CHUNKS = 600


def _where(piece: files.Piece) -> str | None:
    return f"第 {piece.page} 页" if piece.page is not None else None


@tool(
    "read_attachments", label="看附件",
    description="看用户在这条对话里上传的文件，返回和问题最相关的片段（带编号 [n]）。",
    schema=obj({"query": string("想在附件里找什么；不填就按用户的问题找")}),
)
def read_attachments(ctx: ToolContext, args: dict) -> ToolOutcome:
    query = arg_str(args, "query") or files.question_of(ctx)
    attachments = files.list_attachments(ctx)
    if not attachments:
        return ToolOutcome("这条对话里没有上传文件。", summary="没有附件", detail=query, empty=True)
    pieces: list[files.Piece] = []
    unread: list[str] = []
    images = [a.name for a in attachments if a.is_image]
    for att in attachments:
        if att.is_image:
            continue                    # 图片交给 view_image / ocr_image
        text, why = files.read_text_or_why(ctx, att)
        if why is not None:
            unread.append(f"《{att.name}》{why}")
        pieces.extend(files.pieces_of(att, text))
    # 没读出文字的、是图片的，照实告诉模型（免得它以为附件里没有这部分内容）
    notes = ""
    if unread:
        notes += "没读出文字的附件：" + "；".join(unread[:5]) + "。\n"
    if images:
        # 看图没开时没有 view_image 这个工具，别让模型去找它
        how = ("要看图里的内容用 view_image" if tool_allowed(TOOLS["view_image"], ctx.me, ctx.db)
               else "现在看不了图里的内容，在回答里照实说")
        notes += f"图片附件（{how}）：" + "、".join(f"《{n}》" for n in images[:5]) + "。\n"
    picked = files.pick_pieces(pieces, query, 5)
    if not picked:
        return ToolOutcome("附件里没有读到内容。" + ("\n" + notes if notes else ""), summary="没读到内容", detail=query)
    out: list[str] = []
    sources: list[Evidence] = []
    for p in picked:
        e = ctx.conv.add(f"a{p.source_id}:{p.seq}", lambda n, p=p: Evidence(
            n, "attachment", f"{p.file_name}（本对话上传）", p.text, page_no=p.page, file_name=p.file_name, classification="Internal"))
        sources.append(e)
        out += [f"[{e.n}] 附件《{p.file_name}》{f' 第{p.page}页' if p.page is not None else ''}", clip(p.text, 1400), ""]
    return ToolOutcome("".join(x + "\n" for x in out) + notes, summary=f"{len(picked)} 段", detail=query, sources=sources)


# ── 两份文件逐条对照 ─────────────────────────────────

def _load_kb_doc(ctx: ToolContext, reference: str) -> tuple[str, str, str | None, str | None, list[tuple[str, str | None]]] | None:
    """资料文档（D 代号）的全文，按权限读。读不了返回 None。"""
    ref = ctx.conv.doc_of(reference)
    if ref is None:
        return None
    from app.tools import kb_tools          # 读原文的那套办法在查资料的工具里

    # 范围重新算一遍：文件可能刚被撤回，这个人的角色可能刚改
    scope = access.allowed_scope(ctx.db, ctx.me)
    located = access.locate_document(ctx.db, ctx.me, ctx.kb, ref.kb_doc_id)
    dataset_id = ref.dataset_id if located is None else located
    if not dataset_id or not access.document_allowed(scope, ref.kb_doc_id, dataset_id):
        return None
    try:
        status = ctx.kb.status(dataset_id, ref.kb_doc_id)
        if not status.enabled or status.state != "done":
            return None
        rows, _ = kb_tools._all_chunks(ctx, dataset_id, ref.kb_doc_id)
    except KeyError:
        return None
    except Exception as e:  # noqa: BLE001 知识库没回应：当成读不了
        log.warning("文件对比读原文出错：%s", e)
        return None
    rows = [c for c in rows if c.doc_id == ref.kb_doc_id]
    for c in rows:
        if getattr(c, "dataset_id", None) is None and hasattr(c, "dataset_id"):
            c.dataset_id = dataset_id  # type: ignore[attr-defined]
    rows, _ = access.check_chunks(rows, scope)
    blocks = [(c.text, f"第 {c.page} 页" if c.page is not None else None) for c in rows[:COMPARE_MAX_CHUNKS]]
    return ref.title or ref.ref, "doc", ref.doc_id or ref.kb_doc_id, None, blocks


def _load_for_compare(ctx: ToolContext, reference: str,
                      attachments: list[files.Attachment]) -> tuple[str, str, str | None, str | None, list[tuple[str, str | None]]] | None:
    """文件对比要的全文：资料文档（D 代号，按权限读）或本对话附件（按文件名，可只写一部分）。"""
    reference = reference.strip()
    if ctx.conv.doc_of(reference) is not None:
        return _load_kb_doc(ctx, reference)
    low = reference.lower()
    att = next((a for a in attachments if a.name.lower() == low), None)
    if att is None and len(reference) >= 2:
        att = next((a for a in attachments if low in a.name.lower()), None)
    if att is None:
        return None
    pieces = files.pieces_of(att, files.read_text(ctx, att))
    return f"{att.name}（本对话上传）", "attachment", None, att.name, [(p.text, _where(p)) for p in pieces]


@tool(
    "compare_documents", label="文件对比",
    description="逐条对照两份文件：把 a 切成一条条，每条在 b 里找最对应的那段，配成对给你判断满足/部分满足/没满足/有差异。"
                "a、b 可以是本对话附件的文件名，或资料的文档代号（D1…）。条目多时用 offset 分批看。",
    schema=obj({
        "a": string("基准文件（如客户需求书）：附件文件名或文档代号"),
        "b": string("对照文件（如我们的方案）：附件文件名或文档代号"),
        "offset": integer("从第几条开始（默认 0，每批 30 条）"),
    }, "a", "b"),
    config_key="compare_documents", slow=True, private=("a", "b"),
)
def compare_documents(ctx: ToolContext, args: dict) -> ToolOutcome:
    a_ref, b_ref = arg_str(args, "a") or "", arg_str(args, "b") or ""
    offset = max(0, arg_int(args, "offset") or 0)
    attachments = files.list_attachments(ctx)
    left = _load_for_compare(ctx, a_ref, attachments)
    right = _load_for_compare(ctx, b_ref, attachments)
    if left is None or right is None:
        missing = (f"「{a_ref}」" if left is None else "") + (f"「{b_ref}」" if right is None else "")
        return ToolOutcome(f"找不到{missing}。a、b 要用本对话附件的文件名，或搜索结果里的文档代号（D1…）。",
                           summary="找不到文件", detail=f"{a_ref} ↔ {b_ref}")
    l_title, l_kind, l_doc, l_file, l_blocks = left
    r_title, r_kind, r_doc, r_file, r_blocks = right
    a_items = doccompare.split_clauses(l_blocks)
    b_items = doccompare.split_clauses(r_blocks, 400)
    pairs = doccompare.match(a_items, b_items)[offset:offset + COMPARE_BATCH]
    out = [f"「{l_title}」共 {len(a_items)} 条，这次是第 {offset + 1}–{offset + len(pairs)} 条。"
           f"每条后面是在「{r_title}」里最对应的那段（没找到就写没找到），请逐条判断："]
    sources: list[Evidence] = []
    for p in pairs:
        ea = ctx.conv.add(f"cmpA:{a_ref}:{p.a.index}", lambda n, p=p: Evidence(
            n, l_kind, l_title, p.a.text, doc_id=l_doc, section=p.a.where, file_name=l_file))
        sources.append(ea)
        out.append(f"A{p.a.index} [{ea.n}]{f'（{p.a.where}）' if p.a.where else ''} {p.a.text}")
        if p.b is None:
            out.append("   ↔ 对照文件里没找到对应内容")
        else:
            eb = ctx.conv.add(f"cmpB:{b_ref}:{p.b.index}", lambda n, p=p: Evidence(
                n, r_kind, r_title, p.b.text, doc_id=r_doc, section=p.b.where, file_name=r_file))
            sources.append(eb)
            out.append(f"   ↔ [{eb.n}]{f'（{p.b.where}）' if p.b.where else ''} {p.b.text}")
    text = "".join(x + "\n" for x in out)
    rest = len(a_items) - offset - len(pairs)
    if rest > 0:
        text += f"\n还有 {rest} 条，用 offset={offset + len(pairs)} 接着看。"
    return ToolOutcome(text, summary=f"{len(pairs)} 条", detail=f"{l_title} ↔ {r_title}", sources=sources)


# ── 整份翻译 ─────────────────────────────────────────

PERM_TRANSLATE = "translate"        # 和 app/modules/accounts/permissions.py 的 TRANSLATE 同一个

@tool(
    "translate_file", label="整份翻译",
    description="整份翻译本对话上传的 Word 文件（保留版式，套用已审定术语），生成译文文件给用户下载。",
    schema=obj({
        "file": string("附件文件名（.docx）"),
        "direction": {"type": "string", "enum": ["en2zh", "zh2en"], "description": "en2zh 英译中，zh2en 中译英"},
    }, "file", "direction"),
    # 老系统：没有「翻译」权限的人，清单里就没有这个工具
    allowed=lambda me, db: me.has(PERM_TRANSLATE), config_key="translate_file", slow=True, private=("file",),
)
def translate_file(ctx: ToolContext, args: dict) -> ToolOutcome:
    if not ctx.me.has(PERM_TRANSLATE):
        return ToolOutcome("你的账号没有翻译的权限，不能整份翻译文件。", summary="没有权限", failed=True)
    name = arg_str(args, "file") or ""
    att = files.find_attachment(files.list_attachments(ctx), name)
    if att is None:
        return ToolOutcome(f"本对话里没有叫「{name}」的附件。", summary="找不到附件", detail=name)
    if not att.name.lower().endswith(".docx"):
        return ToolOutcome("整份翻译目前只支持 Word（.docx）文件。其它格式可以把内容贴进对话分段翻译。", summary="只支持 .docx", detail=att.name)
    direction = "zh2en" if arg_str(args, "direction") == "zh2en" else "en2zh"
    data = files.read_bytes(ctx, att.id)
    batch_chars = max(200, ctx.config_int(translation.CONFIG_BATCH_CHARS, 3000))
    all_terms = translation.approved_terms(ctx.db, ctx.me)
    ask_model = services.model_asker(ctx.db)
    # 术语命中在全文层面做一次，整篇共用同一份对照——同一设备全文译名一致
    hits: list[translation.Term] = []
    state: dict[str, Any] = {"done": 0, "matched": False}

    def translate(batch: list[str]) -> list[str]:
        if not state["matched"]:
            hits.extend(translation.match_terms("\n".join(batch), direction, all_terms))
            state["matched"] = True
        state["done"] += len(batch)
        ctx.progress(state["done"], None, f"正在翻译《{clip(att.name, 30)}》（已译 {state['done']} 段）")
        return translation.translate_batch(lambda system, user: ask_model(system, user, 8000, 0.2, 300), batch, direction, hits)

    try:
        r = translation.translate_docx(data, translate, batch_chars)
    except translation.BadDocx as e:
        return ToolOutcome(f"文件无法解析：{e}", summary="文件读不了", detail=att.name, failed=True)
    except services.ModelDown:
        return ToolOutcome("翻译模型服务暂时不可用，这次没译成。请用户稍后再试；不要自己逐段硬译整份文件。", summary="模型不可用",
                           detail=att.name, failed=True)
    out_name = translation.output_name(att.name, direction)
    try:
        saved = files.save_made(ctx, out_name, r.output, "docx",
                                {"tool": "translate_file", "source": att.name, "direction": direction,
                                 "paragraphs": r.paragraphs, "translated": r.translated, "unfillable": r.unfillable})
    except ToolProblem:
        return ToolOutcome(f"《{out_name}》译好了，但没能交给用户：存文件的地方现在用不了。在回答里如实说明。", summary="没存上",
                           detail=att.name, failed=True)
    ctx.db.commit()
    write_audit("translate.file", user=ctx.me, target_type="made_file", target_id=saved.id,
                detail={"direction": direction, "paragraphs": r.paragraphs, "translated": r.translated,
                        "unfillable": len(r.unfillable), "terms": len(hits)})
    detail = (f"保留原版式 · {r.paragraphs} 段，译出 {r.translated} 段"
              + (f" · {len(r.unfillable)} 处没法回填" if r.unfillable else ""))
    card = {"kind": "file", "title": saved.name, "url": saved.url, "detail": detail}
    text = f"已译好《{saved.name}》（{detail}），用户可以在卡片上下载。"
    if r.unfillable:
        text += "\n没法回填的：" + "；".join(r.unfillable) + "。在回答里照实告诉用户。"
    notice = translation.detect_contract(r.sample)
    if notice is not None:
        text += "\n" + notice + "回答里提醒用户。"
    return ToolOutcome(text, summary="已译好", detail=att.name, cards=[card])
