"""文献任务做完以后，让对话里的助手也知道结果。

做完的结论和对比表是我们直接加进对话记录的（qa_message），goose 那边的会话里没有：
不补的话，用户接着问「第 3 篇的停留时间再展开说说」「按这个结论写个选型建议」，模型手里什么都没有。
所以登记到对话那块的「附加说明」上：任务做完后的下一问，把结论和对比表（截短）附给模型，只附一次——
附过的那一问留在 goose 的历史里，后面的追问都看得到。附没附过记在任务进度里（toldModel）。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser
from app.modules.chat.models import QaMessage
from app.modules.lit_tasks import plan
from app.modules.lit_tasks.models import LitTask, LitTaskStatus

# 一次最多带几个任务的结果、每个任务结论多长、表多少行、总共多长（字）
MAX_TASKS = 2
MAX_ANSWER = 4000
MAX_ROWS = 60
MAX_TOTAL = 9000

TOLD_KEY = "toldModel"


def _row_line(r: dict[str, Any], fields: list[str]) -> str:
    values = r.get("values") if isinstance(r.get("values"), dict) else {}
    cells = "；".join(f"{f}={values.get(f, '—')}" for f in fields)
    year = f"{r.get('year')}，" if r.get("year") else ""
    read = "读了全文" if r.get("full") else "只读了摘要"
    page = f"；第 {r['page']} 页" if r.get("page") else ""
    url = f"；{r['url']}" if r.get("url") else ""
    return f"[{r.get('n')}] {plan.clip(str(r.get('title') or ''), 80)}（{year}{r.get('kind') or '文献'}，{read}）{cells}{page}{url}"


def result_text(title: str, answer: str, payload: Any) -> str:
    """一个做完的任务给模型看的样子：结论原文 + 对比表一行一条。"""
    card = next((a for a in (payload.get("artifacts") if isinstance(payload, dict) else None) or []
                 if isinstance(a, dict) and a.get("kind") == "lit_result"), {})
    fields = [str(f) for f in card.get("fields") or []]
    rows = [r for r in card.get("rows") or [] if isinstance(r, dict)]
    lines = [f"文献任务《{title}》的结论（已经显示给用户）：", plan.clip((answer or "").strip(), MAX_ANSWER)]
    if rows:
        lines.append(f"对比表（每行是一篇文献的一组条件，[n] 是文献编号，共 {len(rows)} 行）：")
        lines += [_row_line(r, fields) for r in rows[:MAX_ROWS]]
        if len(rows) > MAX_ROWS:
            lines.append(f"（后面还有 {len(rows) - MAX_ROWS} 行没列出来，完整的在用户那边的表和 Excel 里）")
    return "\n".join(lines)


def prompt_context(db: Session, me: CurrentUser, session: Any, body: dict[str, Any]) -> str | None:  # noqa: ARG001
    """这条对话里有做完了、还没告诉过模型的文献任务：把结果附给这一问。"""
    tasks = db.scalars(select(LitTask).where(
        LitTask.session_id == session.id, LitTask.user_id == me.id, LitTask.status == LitTaskStatus.DONE,
        LitTask.result_message_id.isnot(None)).order_by(LitTask.finished_at.desc()).limit(10)).all()
    fresh = [t for t in tasks if not (isinstance(t.progress, dict) and t.progress.get(TOLD_KEY))]
    if not fresh:
        return None
    parts: list[str] = []
    for t in reversed(fresh):                   # 先做完的在前；太多时只带最近的几个，其余的也记成附过
        progress = t.progress if isinstance(t.progress, dict) else {}
        t.progress = {**progress, TOLD_KEY: True}
        msg = db.get(QaMessage, t.result_message_id)
        if msg is not None and t in fresh[:MAX_TASKS]:
            parts.append(result_text(t.title, msg.answer or "", msg.payload))
    if not parts:
        return None
    head = ("这条对话里开的文献任务已经在后台做完，结论和对比表已经显示在对话里了（用户看得到，你的历史里没有，原样附在下面）。"
            "用户接着问「第几篇」「按这个结论」时就照下面的内容答，引用时带上文献编号 [n]；"
            "下面没有的数不要编，要更细的内容就如实说表里没有、可以再查。")
    return plan.clip(head + "\n\n" + "\n\n".join(parts), MAX_TOTAL)
