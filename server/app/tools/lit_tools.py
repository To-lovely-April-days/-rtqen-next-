"""查论文、专利（search_literature）。照搬老系统的说明和交回的样子。

出外网的搜索词先隐去客户名、项目编号、金额（``outbound.redact_for``），只连公网（``outbound.public_request``）。
「要不要开文献任务」那张卡（propose_lit_task）和文献任务本身在文献任务那一块（``app/modules/lit_tasks/tools.py``）。
"""
from __future__ import annotations

from typing import Any

from app.core.audit import write_audit
from app.tools import files, lookups, outbound
from app.tools.base import ToolContext, ToolOutcome, arg_str, boolean, obj, string, tool
from app.tools.blocks import clip
from app.tools.registry import Evidence

CONFIG_OPENALEX_MAILTO = "assistant.openalex_mailto"
CONFIG_EPO_KEY = "assistant.epo_api_key"
CONFIG_EPO_SECRET = "assistant.epo_secret_api_key"


@tool(
    "search_literature", label="文献检索",
    description="检索论文（OpenAlex，每次最多 10 篇）和专利（欧洲专利局，含中国专利）。关键词用英文效果最好；返回标题、出处、年份、摘要和链接，"
                "开放获取的论文还给全文地址（用 open_webpage 读，PDF 也能读）。",
    schema=obj({
        "query": string("关键词，建议英文，如 nylon 66 continuous polycondensation"),
        "kind": {"type": "string", "enum": ["both", "paper", "patent"], "description": "查论文、专利还是都查（默认都查）"},
        "full_text_only": boolean("只要有开放全文的论文（要读具体实验条件时用；默认 false）"),
    }, "query"),
    config_key="search_literature", read_only=True, slow=True,
)
def search_literature(ctx: ToolContext, args: dict) -> ToolOutcome:
    query = arg_str(args, "query") or files.question_of(ctx)
    kind = arg_str(args, "kind") or "both"
    q, changed = outbound.redact_for(ctx.db, ctx.me, query)
    # 记一笔：谁、什么时候、往外网搜了什么（记的是隐去内部信息之后的词）
    ctx.db.commit()
    write_audit("tool.search_literature", user=ctx.me, target_type="goose_session", target_id=ctx.session_id,
                detail={"query": clip(q, 200), "kind": kind, "redacted": changed})
    items: list[lookups.LitItem] = []
    notes: list[str] = []
    if kind in ("both", "paper"):
        ctx.progress(0, 2, f"正在查论文：{clip(q, 40)}")
        try:
            items += lookups.papers(q, 10, ctx.config(CONFIG_OPENALEX_MAILTO, ""), str(args.get("full_text_only")).lower() == "true")
        except lookups.LookupFailed:
            notes.append("论文库这次没连上")
    if kind in ("both", "patent"):
        key, secret = ctx.config(CONFIG_EPO_KEY, "").strip(), ctx.config(CONFIG_EPO_SECRET, "").strip()
        if not key or not secret:
            notes.append("专利检索还没配置欧洲专利局密钥，这次只查了论文")
        else:
            ctx.progress(1, 2, f"正在查专利：{clip(q, 40)}")
            try:
                items += lookups.patents(q, 6, key, secret)
            except lookups.LookupFailed as e:
                notes.append(f"专利库这次没查成（{clip(str(e), 60)}）")
    if not items:
        what = "专利" if kind == "patent" else "论文" if kind == "paper" else "专利和论文"
        return ToolOutcome(f"没检索到相关的{what}。{'；'.join(notes)}。可以换英文关键词再试。", summary="没检索到", detail=q, empty=True)
    out = [f"（{'；'.join(notes)}）"] if notes else []
    card_items: list[dict[str, Any]] = []
    sources: list[Evidence] = []
    for it in items:
        text = f"{it.title}\n{it.meta}\n{it.abstract}".strip()
        e = ctx.conv.add(f"lit:{it.url}", lambda n, it=it, text=text: Evidence(
            n, "web", f"{it.kind}：{it.title}", text, url=it.url, classification="Public"))
        sources.append(e)
        out.append(f"[{e.n}] {it.kind}｜{it.title}（{it.meta}）\n{clip(it.abstract, 500)}\n"
                   + (f"开放全文：{it.full_text}（要具体条件时用 open_webpage 打开读全文）\n" if it.full_text else ""))
        card_items.append({"n": e.n, "kind": it.kind, "title": it.title, "meta": it.meta, "abstract": clip(it.abstract, 300),
                           "url": it.url, "fullText": it.full_text})
    n_patents = sum(1 for i in items if i.kind == "专利")
    n_papers = sum(1 for i in items if i.kind == "论文")
    card = {"kind": "lit", "query": q, "items": card_items, "patents": n_patents, "papers": n_papers, "notes": notes}
    return ToolOutcome("".join(x + "\n" for x in out), summary=f"专利 {n_patents} · 论文 {n_papers}", detail=q, cards=[card], sources=sources)
