"""后台「回答质量」（老系统 QualityController）：答错的问题（员工反馈 + 系统发现）、测试题与准确率。
只看本公司的；跟语料管理放在一起，同一个权限（corpus.manage）。

另外两个给提问人自己的接口（老系统在 QaSessionsController 里）：
- GET  /api/qa-sessions/feedback/resolved   我反馈过、处理好了、还没看过的
- POST /api/qa-sessions/feedback/{id}/seen
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.deps import CurrentUser, current_user, require_permission
from app.core.schemas import CamelModel
from app.modules.accounts.permissions import PermissionKeys
from app.modules.quality import evalrun, service

router = APIRouter(prefix="/api/quality", tags=["quality"])
mine_router = APIRouter(prefix="/api/qa-sessions/feedback", tags=["quality"])
routers = [router, mine_router]

_manage = require_permission(PermissionKeys.CORPUS_MANAGE)


class IssueUpdate(CamelModel):
    category: str | None = None
    status: str | None = None
    note: str | None = None


class AliasBody(CamelModel):
    alias: str | None = None
    value: str | None = None
    kind: str | None = None


class QuestionBody(CamelModel):
    question: str | None = None
    expect_docs: list[str] | None = None
    expect_projects: list[str] | None = None
    expect_points: list[str] | None = None
    expect_ask: bool = False
    dept: str | None = None
    issue_id: uuid.UUID | None = None


class ImportBody(CamelModel):
    text: str | None = None


class StartRunBody(CamelModel):
    level: str | None = None          # 按哪一档跑：auto / fast / standard / deep，空 = 和员工一样按默认


# ── 概况、答错的问题 ──────────────────────────────────────

@router.get("/summary")
def summary(days: int = Query(7), me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    return service.summary(db, me, max(1, min(90, days)))


@router.get("/issues")
def issues(status: str = Query("open"), source: str | None = Query(None), reason: str | None = Query(None),
           me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    return service.list_issues(db, me, status, source, reason)


@router.get("/issues/{issue_id:uuid}")
def issue(issue_id: uuid.UUID, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    return service.get_issue(db, me, issue_id)


@router.put("/issues/{issue_id:uuid}", status_code=204)
def update_issue(issue_id: uuid.UUID, body: IssueUpdate, me: CurrentUser = Depends(_manage),
                 db: Session = Depends(get_db)):
    service.update_issue(db, me, issue_id, body.category, body.status, body.note)
    return Response(status_code=204)


@router.post("/aliases", status_code=204)
def add_alias(body: AliasBody, me: CurrentUser = Depends(_manage),
              _meta: CurrentUser = Depends(require_permission(PermissionKeys.META_MANAGE)),
              db: Session = Depends(get_db)):
    service.add_alias(db, me, body.alias, body.value, body.kind)
    return Response(status_code=204)


# ── 测试题 ───────────────────────────────────────────────

@router.get("/eval/questions")
def questions(me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    return service.list_questions(db, me)


@router.post("/eval/questions")
def add_question(body: QuestionBody, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    return service.add_question(db, me, body)


@router.put("/eval/questions/{question_id:uuid}", status_code=204)
def update_question(question_id: uuid.UUID, body: QuestionBody, me: CurrentUser = Depends(_manage),
                    db: Session = Depends(get_db)):
    service.update_question(db, me, question_id, body)
    return Response(status_code=204)


@router.delete("/eval/questions/{question_id:uuid}", status_code=204)
def remove_question(question_id: uuid.UUID, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    service.remove_question(db, me, question_id)
    return Response(status_code=204)


@router.post("/eval/questions/import")
def import_questions(body: ImportBody, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    return service.import_questions(db, me, body.text)


# ── 跑一遍 ───────────────────────────────────────────────

@router.get("/eval/runs")
def runs(me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    return service.list_runs(db, me)


@router.post("/eval/runs")
def start_run(body: StartRunBody | None = None, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    run_id = service.start_run(db, me, body.level if body else None)
    evalrun.worker.kick()
    return {"id": str(run_id)}


@router.get("/eval/runs/{run_id:uuid}")
def run(run_id: uuid.UUID, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    return service.get_run(db, me, run_id)


# ── 提问人自己的 ──────────────────────────────────────────

@mine_router.get("/resolved")
def resolved(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    return service.resolved_for_me(db, me)


@mine_router.post("/{issue_id:uuid}/seen", status_code=204)
def seen(issue_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    service.mark_seen(db, me, issue_id)
    return Response(status_code=204)


# ── 启停 ────────────────────────────────────────────────

def wire() -> None:
    """接到对话那块上：答完时记系统发现的问题、点反馈时建 / 撤问题单。可以反复调。"""
    from app.modules.chat import service as chat_service

    chat_service.register_answer_listener(service.on_answer)
    chat_service.register_feedback_listener(service.on_feedback)


wire()      # 引入时就接上（对话那块的登记口不依赖别的块；没跑启动钩子的测试里也管用）


async def on_startup(app) -> None:  # noqa: ANN001
    wire()
    try:
        evalrun.fail_unfinished()
    except Exception:  # noqa: BLE001
        evalrun.log.exception("清理没跑完的测试失败")
    evalrun.worker.start()


async def on_shutdown(app) -> None:  # noqa: ANN001
    await evalrun.worker.stop()
