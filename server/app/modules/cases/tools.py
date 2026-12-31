"""给助手用的工具：查故障案例（search_cases）。

故障案例放在知识库里两个专门的库（本公司的、集团共享的，见 ``kbpush.py``），不在「搜索资料」的范围里，
所以单独给一个工具。权限是 ``case.read``（售前、售后）；外部客户用不了。

查三路，合在一起给：
1. 库里按型号、报警代码、关键词精确查（只查本公司的行）；
2. 本公司的案例库里按意思查——回来的每一条都按库里的行核一遍：必须是本公司的案例，核不上的丢掉；
3. 集团共享案例库里按意思查（各公司审核通过的，正文里带来源公司）。
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy import select

from app.core.kb_gateway import Chunk
from app.modules.cases import kbpush, service
from app.modules.cases.models import FaultCase
from app.modules.cases.schemas import CaseSearchRequest
from app.tools.base import ToolContext, ToolOutcome, ToolProblem, arg_str, obj, string, tool

log = logging.getLogger("rtqen.cases.tools")

MAX_RESULTS = 6


def _dataset(ctx: ToolContext, key: str) -> str | None:
    """这个键的库在知识库那边的编号；还没建过就是 None（不为了查而去建）。

    知识库（RAGFlow）的资料库没有「键」这个字段，键是写在名字末尾的 ``[键]``（``ensure_dataset`` 就是这么认的），
    列出来的每一行只有 id 和 name；测试用的假知识库另外带一个 key。两种都认。
    """
    suffix = f"[{key}]"
    try:
        for d in ctx.kb.list_datasets():
            if not isinstance(d, dict) or not d.get("id"):
                continue
            if d.get("key") == key or str(d.get("name") or "").endswith(suffix):
                return str(d["id"])
    except Exception:  # noqa: BLE001
        return None
    return None


def _local_dataset(ctx: ToolContext) -> str | None:
    row = ctx.db.scalar(select(FaultCase.kb_dataset_id).where(
        FaultCase.company_id == ctx.me.company_id, FaultCase.kb_dataset_id.is_not(None)).limit(1))
    return row or _dataset(ctx, kbpush.local_key(ctx.me.company_id))


def _shared_dataset(ctx: ToolContext) -> str | None:
    row = ctx.db.scalar(select(FaultCase.shared_kb_dataset_id).where(FaultCase.shared_kb_dataset_id.is_not(None)).limit(1))
    return row or _dataset(ctx, kbpush.SHARED_KEY)


def _retrieve(ctx: ToolContext, question: str, dataset_id: str | None) -> list[Chunk]:
    if not dataset_id:
        return []
    try:
        return list(ctx.kb.retrieve(question, [dataset_id], None, top_k=MAX_RESULTS))
    except Exception as e:  # noqa: BLE001 知识库出错不让对话断
        log.warning("查故障案例：知识库没查成：%s", e)
        return []


def _whole(ctx: ToolContext, dataset_id: str | None, chunk: Chunk) -> str:
    """一条案例在知识库里可能被切成几段（处理步骤里有空行时）：把整份拿回来。拿不到就用查到的那一段。"""
    if not dataset_id:
        return chunk.text
    try:
        parts, _ = ctx.kb.list_chunks(dataset_id, chunk.doc_id, 1, 20)
    except Exception:  # noqa: BLE001
        return chunk.text
    return "\n".join(p.text for p in parts) or chunk.text


@tool(
    "search_cases", label="查故障案例",
    description="查故障案例（售后处理过的故障：设备型号、报警代码、故障现象、原因判断、处理步骤、所用备件、处理结果）。"
                "query 写故障现象或关键词；知道设备型号、报警代码就一并给，查得更准。"
                "返回本公司录入的案例和集团共享的案例，每条带案例编号；集团共享的会标明来源公司。"
                "回答时写明案例编号；没查到就照实说没有类似案例，不要编。",
    schema=obj({
        "query": string("故障现象或关键词，如「搅拌电机过载停机」"),
        "device_model": string("设备型号，如 CJF-5L（可省略）"),
        "alarm_code": string("报警代码，如 E-17（可省略）"),
    }),
    allowed=lambda me, db: me.has("case.read") and not me.is_customer,
    config_key="search_cases", read_only=True,
)
def search_cases(ctx: ToolContext, args: dict[str, Any]) -> ToolOutcome:
    query = arg_str(args, "query") or ""
    model = arg_str(args, "device_model")
    alarm = arg_str(args, "alarm_code")
    if not (query or model or alarm):
        raise ToolProblem("query、device_model、alarm_code 至少给一个。")
    shown = " ".join(x for x in (model, alarm, query) if x)

    picked: dict[uuid.UUID, FaultCase] = {}

    # 1. 库里精确查（只有本公司的行）
    if model or alarm:
        for c in service._search_rows(ctx.db, ctx.me, CaseSearchRequest(device_model=model, alarm_code=alarm), MAX_RESULTS):
            picked.setdefault(c.id, c)
    if query:
        for c in service._search_rows(ctx.db, ctx.me, CaseSearchRequest(device_model=model, keyword=query), MAX_RESULTS):
            picked.setdefault(c.id, c)

    # 2. 本公司的案例库里按意思查，每条按库里的行核一遍
    question = " ".join(x for x in (model, alarm, query) if x)
    local = _retrieve(ctx, question, _local_dataset(ctx))
    if local:
        by_doc = {c.kb_doc_id: c for c in ctx.db.scalars(select(FaultCase).where(
            FaultCase.company_id == ctx.me.company_id, FaultCase.kb_doc_id.in_([x.doc_id for x in local]))).all()}
        for chunk in local:
            c = by_doc.get(chunk.doc_id)
            if c is not None:           # 核不上的（别家公司的、已经换掉的旧文件）不给
                picked.setdefault(c.id, c)

    lines: list[str] = []
    own = list(picked.values())[:MAX_RESULTS]
    for c in own:
        # 总部从别家收来、已经通过的：带上来源公司那一行
        lines.append(kbpush.shared_text_of(c, c.source_company) if c.is_received else kbpush.text_of(c))
        lines.append("")

    # 3. 集团共享案例库（正文里已经带来源公司）。这一套自己就有那一行的不重复给
    shared_dataset = _shared_dataset(ctx)
    shared = _retrieve(ctx, question, shared_dataset) if ctx.me.can_see("Internal") else []
    own_shared_docs = {c.shared_kb_doc_id for c in own if c.shared_kb_doc_id}
    shared_texts: list[str] = []
    seen_docs: set[str] = set()
    for chunk in shared:
        if chunk.doc_id in own_shared_docs or (chunk.dataset_id is not None and chunk.dataset_id != shared_dataset):
            continue
        if chunk.doc_id in seen_docs or len(shared_texts) >= MAX_RESULTS:
            continue
        seen_docs.add(chunk.doc_id)
        shared_texts.append(_whole(ctx, shared_dataset, chunk))
    if shared_texts:
        lines.append("—— 集团共享的案例 ——")
        for t in shared_texts:
            lines.append(t)
            lines.append("")

    total = len(own) + len(shared_texts)
    if total == 0:
        return ToolOutcome(f"没有查到和「{shown}」类似的故障案例。可以换个说法或只给设备型号再试。",
                           summary="没有类似案例", detail=shown, empty=True)
    summary = f"找到 {total} 条案例" + (f"（其中集团共享 {len(shared_texts)} 条）" if shared_texts else "")
    return ToolOutcome("\n".join(lines).rstrip(), summary=summary, detail=shown)
