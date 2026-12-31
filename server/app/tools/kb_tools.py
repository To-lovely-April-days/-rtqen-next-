"""查公司资料（search_knowledge，老系统叫 search_documents）和打开原文（read_document）。

按权限把关的三步都在这里走：
1. ``access.allowed_scope`` 算出这个人能查的资料库和文件；
2. 知识库只在这个范围里找；
3. 回来的每一条再用 ``access.check_chunks`` 核一遍，核不过的丢掉。
打开原文时范围重新算一遍（文件可能刚被撤回、这个人的角色可能刚改），不靠之前搜索时的结论。
"""
from __future__ import annotations

import hashlib
import logging
from typing import Any

from app.core.kb_gateway import Chunk
from app.tools import access
from app.tools.base import ToolContext, ToolOutcome, arg_int, arg_str, integer, obj, string, tool
from app.tools.blocks import clip
from app.tools.registry import Evidence

log = logging.getLogger("rtqen.tools.kb")

CONFIG_TOP_K = "assistant.search_top_k"            # 一次搜索给模型几段（老系统同名，默认 6，2–12）
CONFIG_LOW_SCORE = "tools.kb.low_score"            # 最高分低于它就提醒「相关度偏低」；0 = 不提醒
READ_MAX_CHUNKS = 8                                # 打开原文一次给几段
READ_MAX_CHARS = 9000
READ_SCAN_LIMIT = 2000                             # 找「从哪段开始读」时最多翻多少段


def chunk_key(chunk: Chunk) -> str:
    """一段资料在一条对话里的身份：知识库给了分块编号就用它，没给（假知识库）就用文件编号加内容的指纹。"""
    cid = getattr(chunk, "chunk_id", None)
    if cid:
        return f"c{cid}"
    digest = hashlib.sha1(chunk.text.encode("utf-8")).hexdigest()[:16]
    return f"c{chunk.doc_id}:{digest}"


def _head(e: Evidence, year: int | None = None) -> str:
    inner = e.doc_ref or ""
    if e.doc_category:
        inner += f" · {e.doc_category}"
    if year is not None:
        inner += f" · {year}"
    out = f"[{e.n}] 《{e.title}》（{inner}）"
    if e.page_no is not None:
        out += f" 第{e.page_no}页"
    if e.section:
        out += f" · {clip(e.section, 60)}"
    return out


def _evidence(ctx: ToolContext, chunk: Chunk, *, with_score: bool) -> tuple[Evidence, int | None]:
    """给这段资料编号（已经编过的还是原来的号），顺手记下它的文档代号。"""
    info = access.describe_chunk(ctx.db, ctx.me, chunk)
    title = info.title or chunk.doc_name or "（没有标题）"
    dataset_id = getattr(chunk, "dataset_id", None)
    ref = ctx.conv.ref_of(chunk.doc_id, dataset_id=dataset_id, title=title, doc_id=info.doc_id)
    key = chunk_key(chunk)

    def make(n: int) -> Evidence:
        return Evidence(
            n, "doc", title, chunk.text, doc_id=info.doc_id or chunk.doc_id, chunk_key=key[1:],
            page_no=chunk.page, doc_category=info.doc_category, file_name=info.file_name or chunk.doc_name,
            project_no=info.project_no, classification=info.classification,
            score=round(chunk.score, 3) if with_score else None, doc_ref=ref, image_url=chunk.image_url,
            kb_doc_id=chunk.doc_id, dataset_id=dataset_id)

    return ctx.conv.add(key, make), info.year


def _expanded(ctx: ToolContext, query: str) -> str:
    """交给知识库的搜索词：把公司词表里别名对应的标准说法、已审定的中英对照并进去（老系统 InjectTermsAsync）。
    只用来找资料，给人看的还是原来那句。客户的全名只给内部同事用。"""
    from app.modules.evolve import hints        # 用到再引，不让工具这边一引入就带上业务模块

    terms = hints.entries(ctx.db, customers=ctx.me.has("qa.internal") and not ctx.me.is_customer)
    return hints.add_translations(hints.expand(query, terms), hints.term_pairs(ctx.db))


def _can_search(me: Any, db: Any) -> bool:
    return access.can_search(me)


@tool(
    "search_knowledge", label="搜索资料",
    description="在公司资料库里搜索（技术协议、技术方案、报价单、合同、手册、图纸说明、标准规范、故障案例等）。"
                "返回最相关的原文片段，每段带编号 [n]、所属文档代号（D1、D2…）和页码。关键词越具体越好，可以多次换说法搜。"
                "只能搜到当前用户有权看的资料。回答里用到哪段就在句末写它的编号，如 [1]；要看片段前后的内容用 read_document。",
    schema=obj({"query": string("要找的内容，自然语言或关键词，如「尼龙66 聚合釜 设计压力」")}, "query"),
    allowed=_can_search, read_only=True, slow=True,
)
def search_knowledge(ctx: ToolContext, args: dict) -> ToolOutcome:
    query = arg_str(args, "query") or ""
    top_k = min(12, max(2, ctx.config_int(CONFIG_TOP_K, 6)))
    with ctx.conv.lock:
        ctx.conv.turn.searches.append(query)

    # 第一道：这个人能查哪些资料库、哪些文件
    scope = access.allowed_scope(ctx.db, ctx.me)
    dataset_ids, document_ids, _ = scope
    if not dataset_ids or (document_ids is not None and not document_ids):
        return ToolOutcome("当前用户没有可以查的资料（没有资料库，或者没有他能看的文件）。回答时请说明没能在公司资料库里核实。",
                           summary="没有可查的资料", detail=query, empty=True)
    ctx.progress(0, 2, f"正在 {len(dataset_ids)} 个资料库里找「{clip(query, 30)}」")

    # 第二道：知识库只在这个范围里找
    wider = _expanded(ctx, query)
    try:
        found = ctx.kb.retrieve(wider, dataset_ids, document_ids, top_k=top_k)
    except Exception as e:  # noqa: BLE001 知识库那边出什么错都不能让对话断掉
        log.warning("查资料出错：%s", e)
        return ToolOutcome("公司资料库现在查不了（知识库没有回应）。请根据已有信息回答，并说明没能在公司资料库里核实；不要反复重试。",
                           summary="资料库查不了", detail=query, failed=True)

    # 第三道：回来的每条再核一遍
    ctx.progress(1, 2, "正在核对查到的内容")
    chunks, dropped = access.check_chunks(list(found), scope)
    if dropped:
        log.warning("查资料：知识库回了 %d 条不在 %s 可看范围里的结果，已丢掉", dropped, ctx.me.username)
    chunks = chunks[:top_k]
    if not chunks:
        return ToolOutcome(f"没有搜到和「{query}」相关的资料。可以换个说法再试。", summary="没有相关资料", detail=query)

    low = 0.0
    try:
        low = float(ctx.config(CONFIG_LOW_SCORE, "0") or 0)
    except ValueError:
        pass
    above = low <= 0 or max(c.score for c in chunks) >= low
    lines: list[str] = []
    if not above:
        lines.append("注意：这些片段和问题的相关度偏低，不一定能回答问题，用之前要看清楚内容是否对得上。")
    sources: list[Evidence] = []
    for c in chunks:
        e, year = _evidence(ctx, c, with_score=True)
        sources.append(e)
        lines.append(_head(e, year))
        lines.append(clip(c.text, 1400))
        lines.append("")
    ctx.progress(2, 2, f"找到 {len(chunks)} 段")
    return ToolOutcome("\n".join(lines), detail=query, sources=sources,
                       summary=f"找到 {len(chunks)} 段" if above else f"{len(chunks)} 段，相关度偏低")


# ── 打开原文 ─────────────────────────────────────────

def _all_chunks(ctx: ToolContext, dataset_id: str, kb_doc_id: str) -> tuple[list[Chunk], int]:
    """这份文件的分块，按原文顺序（最多翻 READ_SCAN_LIMIT 段）。返回（分块, 一共多少段）。"""
    out: list[Chunk] = []
    total = 0
    page = 1
    while len(out) < READ_SCAN_LIMIT:
        rows, total = ctx.kb.list_chunks(dataset_id, kb_doc_id, page=page, page_size=200)
        out.extend(rows)
        if len(rows) < 200 or page * 200 >= total:
            break
        page += 1
    return out, max(total, len(out))


@tool(
    "read_document", label="打开原文",
    description="打开某份文档的原文，看连续的几段。用于看清搜索片段前后的上下文、表格的其余行、某一页的完整内容。",
    schema=obj({
        "doc": string("文档代号，如 D2（来自搜索结果）"),
        "around": integer("可选：从编号为 n 的那段前后开始读"),
        "page": integer("可选：从第几页开始读"),
    }, "doc"),
    allowed=_can_search, read_only=True, slow=True,
)
def read_document(ctx: ToolContext, args: dict) -> ToolOutcome:
    doc_arg = arg_str(args, "doc") or ""
    around = arg_int(args, "around")
    page_no = arg_int(args, "page")
    detail = doc_arg + (f" · 第 {around} 段前后" if around is not None else "") + (f" · 第 {page_no} 页" if page_no is not None else "")

    ref = ctx.conv.doc_of(doc_arg)
    around_key: str | None = None
    if around is not None:
        ae = ctx.conv.get(around)
        if ae is not None and ae.kind == "doc" and ae.kb_doc_id and ae.chunk_key:
            around_key = ae.chunk_key
            if ref is None:
                ref = ctx.conv.doc_of(ae.doc_ref or "")
    if ref is None:
        return ToolOutcome("没有这个文档代号。文档代号要用搜索结果里给的（如 D1）。", summary="代号不对", detail=detail)

    # 范围重新算一遍：文件可能刚被撤回，这个人的角色可能刚改
    scope = access.allowed_scope(ctx.db, ctx.me)
    denied = ToolOutcome("这份文档现在不能看（已经撤回、删除，或者当前用户没有权限）。", summary="不能看", detail=detail)
    # 每次都重新问一遍「这份文件在哪个库」：资料那块在这里把不让看的挡掉（给回空字符串）；它说不知道（None）才用搜索时记下的
    located = access.locate_document(ctx.db, ctx.me, ctx.kb, ref.kb_doc_id)
    dataset_id = ref.dataset_id if located is None else located
    if not dataset_id or not access.document_allowed(scope, ref.kb_doc_id, dataset_id):
        return denied
    ctx.progress(0, 1, f"正在打开《{clip(ref.title, 30)}》")
    try:
        status = ctx.kb.status(dataset_id, ref.kb_doc_id)
        if not status.enabled:
            return denied
        if status.state != "done":
            return ToolOutcome("这份文档还没解析入库，读不了原文。", summary="还没解析好", detail=detail)
        rows, total = _all_chunks(ctx, dataset_id, ref.kb_doc_id)
    except KeyError:
        return denied
    except Exception as e:  # noqa: BLE001
        log.warning("读原文出错：%s", e)
        return ToolOutcome("公司资料库现在读不了（知识库没有回应）。请根据已有信息回答，不要反复重试。",
                           summary="资料库读不了", detail=detail, failed=True)
    # 每一段再核一遍（知识库回了别的文件的内容、或者不在范围里的，都丢掉）
    rows = [c for c in rows if c.doc_id == ref.kb_doc_id]
    for c in rows:
        if getattr(c, "dataset_id", None) is None and hasattr(c, "dataset_id"):
            c.dataset_id = dataset_id  # type: ignore[attr-defined]
    rows, _ = access.check_chunks(rows, scope)
    if not rows:
        return ToolOutcome("这份文档里没有读到内容。", summary="没有内容", detail=detail)

    # 从哪段开始：指定了某段 → 它前面留三分之一；指定了页 → 这一页（没有分块就从后面最近的一页起）；都没有 → 开头
    start = 0
    if around_key is not None:
        idx = next((i for i, c in enumerate(rows) if chunk_key(c)[1:] == around_key), None)
        if idx is not None:
            start = max(0, idx - READ_MAX_CHUNKS // 3)
    elif page_no is not None:
        idx = next((i for i, c in enumerate(rows) if c.page is not None and c.page >= page_no), None)
        if idx is not None:
            start = idx
    picked = rows[start:start + READ_MAX_CHUNKS]

    lines = [f"《{ref.title}》（{ref.ref}，共 {total} 段）"]
    sources: list[Evidence] = []
    used = 0
    for c in picked:
        if used > READ_MAX_CHARS:
            break
        e, year = _evidence(ctx, c, with_score=False)
        sources.append(e)
        text = clip(c.text, 1800)
        lines.extend([_head(e, year), text, ""])
        used += len(text)
    pages = [e.page_no for e in sources if e.page_no is not None]
    shown = ref.title + (f" · 第 {min(pages)}–{max(pages)} 页" if pages else "")
    return ToolOutcome("\n".join(lines), summary=f"读了 {len(sources)} 段", detail=shown, sources=sources)
