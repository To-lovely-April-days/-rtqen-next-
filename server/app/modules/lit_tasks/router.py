"""文献任务（老系统 LitTasksController）：在对话里的卡片上点「开始文献任务」后开（范围用户确认过），后台跑（worker.py）；
界面每几秒取一次进度，可以停下（先把已经读到的整理出来）。只看得到自己的。

- POST /api/lit-tasks                    开一个（{sessionId, offerMessageId, spec}）
- GET  /api/lit-tasks?sessionId=&active= 我的任务
- GET  /api/lit-tasks/{id}               一个任务（带每篇的情况）
- POST /api/lit-tasks/{id}/stop          停下
- GET  /api/lit-tasks/{id}/files/{xlsx|docx}   做完交的 Excel 对比表 / Word 报告
"""
from __future__ import annotations

import copy
import uuid
from datetime import timedelta
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.db import get_db, utcnow
from app.core.deps import CurrentUser, current_user
from app.core.errors import ApiError
from app.core.schemas import CamelModel
from app.modules.accounts.permissions import PermissionKeys
from app.modules.chat.models import QaMessage, QaSession
from app.modules.lit_tasks import files, plan, worker
from app.modules.lit_tasks.models import LitTask, LitTaskStatus

router = APIRouter(prefix="/api/lit-tasks", tags=["lit-tasks"])

# 同时排着、在跑的最多几个（一个人）
MAX_ACTIVE = 3


class CreateBody(CamelModel):
    session_id: uuid.UUID
    offer_message_id: uuid.UUID | None = None
    spec: dict[str, Any] | None = None


def _iso(t) -> str | None:
    return t.isoformat() if t is not None else None


def dto(t: LitTask, with_items: bool) -> dict[str, Any]:
    """给界面的样子。进度里每篇的摘要、链接只在看单个任务时给（列表里不带，省流量）。"""
    spec = plan.Spec.from_dict(t.spec)
    p = plan.Progress.from_dict(t.progress)
    items = [{"n": i.n, "kind": i.kind, "title": i.title, "year": i.year, "url": i.url, "full": i.full, "read": i.read,
              "why": i.why, "note": i.note, "rows": i.rows} for i in p.items if i.relevant or i.read] if with_items else []
    return {
        "id": str(t.id), "sessionId": str(t.session_id), "title": t.title, "status": t.status, "error": t.error,
        "createdAt": _iso(t.created_at), "startedAt": _iso(t.started_at), "finishedAt": _iso(t.finished_at),
        "resultMessageId": str(t.result_message_id) if t.result_message_id else None,
        "spec": spec.to_dict(),
        "progress": {"stage": p.stage, "found": p.found, "relevant": p.relevant, "fullWanted": p.full_wanted,
                     "downloaded": p.downloaded, "read": p.read, "bytes": p.bytes, "sandbox": p.sandbox,
                     "notes": p.notes, "logs": p.logs, "items": items},
    }


def _mine(db: Session, me: CurrentUser, task_id: uuid.UUID) -> LitTask:
    t = db.scalar(select(LitTask).where(LitTask.id == task_id, LitTask.user_id == me.id))
    if t is None:
        raise ApiError.not_found("NOT_FOUND", "没有这个文献任务")
    return t


@router.post("")
def create(body: CreateBody, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    if me.has(PermissionKeys.CUSTOMER_SELF) or me.is_customer:
        raise ApiError.forbidden("FORBIDDEN", "客户账号不能开文献任务。")
    session = db.get(QaSession, body.session_id)
    if session is None or session.user_id != me.id:
        raise ApiError.not_found("NOT_FOUND", "这条对话找不到了。")
    spec = plan.Spec.from_dict(body.spec).clamp()
    if not spec.topic:
        raise ApiError(400, "BAD_REQUEST", "写一下查什么。")
    active = int(db.scalar(select(func.count()).select_from(LitTask).where(
        LitTask.user_id == me.id, LitTask.status.in_(LitTaskStatus.ACTIVE))) or 0)
    if active >= MAX_ACTIVE:
        raise ApiError(400, "TOO_MANY", f"你已经有 {active} 个文献任务在跑或排着，等做完一个再开。")

    task = LitTask(company_id=me.company_id, user_id=me.id, session_id=body.session_id,
                   offer_message_id=body.offer_message_id, title=plan.clip(spec.topic, 60),
                   status=LitTaskStatus.QUEUED, spec=spec.to_dict(), created_at=utcnow())
    db.add(task)
    db.flush()
    # 出卡片的那条回答记上开了哪个任务：打开历史对话时卡片就是任务进度，不会再让人点一次「开始」
    if body.offer_message_id is not None:
        msg = db.scalar(select(QaMessage).where(QaMessage.id == body.offer_message_id,
                                                QaMessage.session_id == body.session_id))
        if msg is not None and isinstance(msg.payload, dict) and isinstance(msg.payload.get("artifacts"), list):
            payload = copy.deepcopy(msg.payload)
            for a in payload["artifacts"]:
                if isinstance(a, dict) and a.get("kind") == "lit_offer":
                    a["taskId"] = str(task.id)
            msg.payload = payload
    db.commit()
    worker.worker.kick()
    return dto(task, with_items=False)


@router.get("")
def list_tasks(session_id: uuid.UUID | None = Query(None, alias="sessionId"), active: bool = Query(False),
               me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """我的文献任务：sessionId 给了就只要这条对话的；active=true 只要排着、在跑的和最近 1 小时做完的（顶栏提醒用）。"""
    q = select(LitTask).where(LitTask.user_id == me.id)
    if session_id is not None:
        q = q.where(LitTask.session_id == session_id)
    if active:
        since = utcnow() - timedelta(hours=1)
        q = q.where(or_(LitTask.status.in_(LitTaskStatus.ACTIVE), LitTask.finished_at > since))
    rows = db.scalars(q.order_by(LitTask.created_at.desc()).limit(20)).all()
    return [dto(t, with_items=False) for t in rows]


@router.get("/{task_id:uuid}")
def get_task(task_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    return dto(_mine(db, me, task_id), with_items=True)


@router.post("/{task_id:uuid}/stop")
def stop(task_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """停下：在跑的先把已经读到的整理出来再结束；还在排队的直接取消。"""
    t = _mine(db, me, task_id)
    if t.status == LitTaskStatus.RUNNING:
        t.status = LitTaskStatus.STOPPING
    elif t.status == LitTaskStatus.QUEUED:
        t.status = LitTaskStatus.FAILED
        t.error = "还没开始就取消了"
        t.finished_at = utcnow()
    db.commit()
    return dto(t, with_items=False)


_FILE_TYPES = {
    "xlsx": ("条件对比.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    "docx": ("文献调研.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
}


@router.get("/{task_id:uuid}/files/{kind}")
def download(task_id: uuid.UUID, kind: str, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    from app.modules.documents.storage import get_storage

    t = _mine(db, me, task_id)
    if kind not in _FILE_TYPES:
        raise ApiError.not_found("NOT_FOUND", "没有这个文件")
    storage = get_storage()
    key = worker.storage_key(t.id, kind)
    if not storage.exists(key):
        raise ApiError.not_found("NOT_FOUND", "这个文件没做成，或者已经清理掉了")
    suffix, media = _FILE_TYPES[kind]
    name = f"{files.safe_name(t.title)} {suffix}"
    return Response(content=storage.read(key), media_type=media,
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


# ── 启停 ────────────────────────────────────────────────

def wire() -> None:
    """接到对话那块上：任务做完后的下一问，把结论和对比表附给模型（context.py）。可以反复调。"""
    from app.modules.chat import service as chat_service
    from app.modules.lit_tasks import context

    chat_service.register_prompt_context(context.prompt_context)


wire()      # 引入时就接上（没跑启动钩子的测试里也管用）


async def on_startup(app) -> None:  # noqa: ANN001
    wire()
    try:
        worker.fail_interrupted()
    except Exception:  # noqa: BLE001
        worker.log.exception("文献任务：启动时清理中断的任务失败")
    worker.worker.start()


async def on_shutdown(app) -> None:  # noqa: ANN001
    await worker.worker.stop()
