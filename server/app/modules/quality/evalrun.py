"""后台「跑一遍」（老系统 Quality/EvalRunner.cs）：用测试账号把所有测试题挨个问一遍，按 logic.grade 打分。

每题开一个临时对话，照员工在聊天页问一样走（同一份 goose、同样的工具和权限），问完就删——不留在测试账号的历史里；
这些提问的操作记录带着终端号 ``eval-runner``，使用统计按它排除，系统发现的问题也不记。
一次只跑一轮；服务重启时没跑完的那轮标成失败。
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
import uuid
from typing import Any

from sqlalchemy import select, update

from app.core.db import session_scope, utcnow
from app.core.deps import CurrentUser, build_current_user
from app.core.errors import ApiError
from app.modules.accounts.models import AppUser
from app.modules.chat import service as chat_service
from app.modules.chat.models import QaSession
from app.modules.lit_tasks.bg import BackgroundLoop
from app.modules.quality import logic
from app.modules.quality.models import EvalQuestion, EvalResult, EvalRun, EvalRunStatus
from app.modules.quality.service import EVAL_TERMINAL

log = logging.getLogger("rtqen.quality.eval")

PER_QUESTION_SECONDS = 300.0
MSG_RESTART = "服务重启，这次没跑完"


def fail_unfinished() -> int:
    """启动时：上次没跑完的标成失败。"""
    with session_scope() as db:
        result = db.execute(update(EvalRun).where(EvalRun.status == EvalRunStatus.RUNNING)
                            .values(status=EvalRunStatus.FAILED, error=MSG_RESTART, finished_at=utcnow()))
        return int(result.rowcount or 0)


def _fail(run_id: uuid.UUID, error: str) -> None:
    with session_scope() as db:
        db.execute(update(EvalRun).where(EvalRun.id == run_id)
                   .values(status=EvalRunStatus.FAILED, error=error, finished_at=utcnow()))


def _load(run_id: uuid.UUID) -> tuple[CurrentUser | None, str, list[dict[str, Any]], str | None]:
    """这一轮用谁问、按哪一档、有哪些题。返回（账号, 档位, 题, 出错的话）。"""
    with session_scope() as db:
        run = db.get(EvalRun, run_id)
        if run is None or run.status != EvalRunStatus.RUNNING:
            return None, "auto", [], ""
        user = db.scalar(select(AppUser).where(AppUser.username == run.run_as, AppUser.company_id == run.company_id,
                                               AppUser.is_active.is_(True)))
        if user is None or user.role is None:
            return None, "auto", [], f"测试账号 {run.run_as} 不存在、已停用或没有角色"
        try:
            me = build_current_user(db, user.id, check_session=False)
        except ApiError as e:
            return None, "auto", [], f"测试账号 {run.run_as} 现在用不了（{e.message}）"
        me = dataclasses.replace(me, ip="eval", terminal_id=EVAL_TERMINAL)
        questions = [{"id": q.id, "code": q.code, "question": q.question, "expect_docs": list(q.expect_docs or []),
                      "expect_projects": list(q.expect_projects or []), "expect_points": list(q.expect_points or []),
                      "expect_ask": bool(q.expect_ask)}
                     for q in db.scalars(select(EvalQuestion).where(
                         EvalQuestion.company_id == run.company_id, EvalQuestion.is_active.is_(True))
                         .order_by(EvalQuestion.code))]
        run.total = len(questions)
        level = run.config.get("eval.level") if isinstance(run.config, dict) else None
        return me, logic.parse_level(level), questions, None


HIDDEN_ANSWER = "（这题用到了没分享的文件，或者后来收回、删掉了的文件，回答不显示。）"


def _hide_private(doc_ids: list[str | None], cards: list[logic.Card]) -> list[logic.Card] | None:
    """测试账号自己没分享的文件，结果里不给别人看。返回去掉它们以后的；没有这种文件返回 None。"""
    from app.modules.quality.visible import private_docs

    with session_scope() as db:
        hidden = private_docs(db, [x for x in doc_ids if x])
    return [c for x, c in zip(doc_ids, cards) if x not in hidden] if hidden else None


def _doc_ids(payload: Any, key: str) -> list[str | None]:
    """和 _cards 一一对应：每张依据是哪份资料。"""
    items = payload.get(key) if isinstance(payload, dict) else None
    return [str(c["docId"]) if (c.get("kind") or "doc") == "doc" and c.get("docId") else None
            for c in items if isinstance(c, dict)] if isinstance(items, list) else []


def _cards(payload: Any, key: str, used: bool) -> list[logic.Card]:
    items = payload.get(key) if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    return [logic.Card(c.get("title") if isinstance(c.get("title"), str) else None,
                       c.get("fileName") if isinstance(c.get("fileName"), str) else None,
                       c.get("projectNo") if isinstance(c.get("projectNo"), str) else None, used)
            for c in items if isinstance(c, dict)]


async def ask_one(me: CurrentUser, q: dict[str, Any], level: str) -> dict[str, Any]:
    """用这个账号问一题、打分。返回要存进 eval_result 的那几项。"""
    from app.modules.chat.turns import _END, manager

    started = time.monotonic()
    session = await chat_service.in_thread(chat_service.open_session, me, None, f"[准确率测试] {q['code']}")
    answer, asked, error = "", False, None
    cards: list[logic.Card] = []
    doc_ids: list[str | None] = []
    body: dict[str, Any] = {"question": q["question"]}
    if level != "auto":
        body["level"] = level
    run = None
    try:
        run = await manager.begin(me, session, q["question"], body)
        queue = run.segment.listen()

        async def listen() -> None:
            nonlocal answer, asked, error
            while True:
                out = await queue.get()
                if out is _END:
                    return
                kind, p = out.kind, out.payload
                if kind == "delta" and isinstance(p, dict):
                    answer += str(p.get("text") or "")
                elif kind in ("text", "replace") and isinstance(p, dict):
                    answer = str(p.get("text") if p.get("text") is not None else p.get("message") or answer)
                elif kind == "ask":
                    asked = True
                elif kind == "evidence":
                    cards.extend(_cards(p, "used", True))
                    cards.extend(_cards(p, "other", False))
                    doc_ids.extend(_doc_ids(p, "used") + _doc_ids(p, "other"))
                elif kind == "error" and isinstance(p, dict):
                    error = str(p.get("message") or "出错了")

        await asyncio.wait_for(listen(), PER_QUESTION_SECONDS)
    except asyncio.TimeoutError:
        error = "超过 5 分钟没答完"
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 一题出错不耽误后面的题
        log.exception("测试题 %s 出错", q["code"])
        error = e.message if isinstance(e, ApiError) else "出错：" + type(e).__name__
    finally:
        if run is not None:
            await run.stop()               # 停下来问用户的、超时的：都收掉
        # 临时对话连同消息一起删掉
        await chat_service.in_thread(_drop_session, session["id"])

    s = logic.grade(q["expect_docs"], q["expect_projects"], q["expect_points"], q["expect_ask"], answer, cards, asked)
    found_docs = s.found_docs
    shown = await chat_service.in_thread(_hide_private, doc_ids, cards)
    if shown is not None:
        found_docs = logic.grade([], [], [], False, "", shown, asked).found_docs
        answer = HIDDEN_ANSWER
    retrieval = s.retrieval_ok if error is None else (None if s.retrieval_ok is None else False)
    answer_ok = s.answer_ok if error is None else (None if s.answer_ok is None else False)
    return {"question_id": q["id"], "retrieval_ok": retrieval, "answer_ok": answer_ok, "ask_ok": s.ask_ok,
            "missing_points": s.missing_points, "found_docs": found_docs,
            "doc_ids": sorted({x for x in doc_ids if x}), "answer": answer[:4000], "error": error,
            "seconds": round(time.monotonic() - started, 1), "used": sum(1 for c in cards if c.used)}


def _drop_session(session_id: uuid.UUID, user_id: uuid.UUID | None = None) -> None:
    with session_scope() as db:
        s = db.get(QaSession, session_id)
        if s is not None:
            user_id = user_id or s.user_id
            db.delete(s)               # 消息跟着删（relationship 上配了）；问题单靠外键跟着删
    if user_id is None:
        return
    try:                               # 工具那块按对话记的编号表也丢掉（那块没装就算了）
        from app.tools.registry import registry

        registry.drop(user_id, str(session_id))
    except Exception:  # noqa: BLE001
        log.debug("清工具那块的编号表没成（不要紧）", exc_info=True)


def _save_result(run_id: uuid.UUID, r: dict[str, Any]) -> None:
    with session_scope() as db:
        run = db.get(EvalRun, run_id)
        if run is None:
            return
        db.add(EvalResult(run_id=run_id, **{k: v for k, v in r.items() if k != "used"}))
        run.finished += 1
        if r["retrieval_ok"] is not None:
            run.retrieval_total += 1
            run.retrieval_ok += 1 if r["retrieval_ok"] else 0
        if r["answer_ok"] is not None:
            run.answer_total += 1
            run.answer_ok += 1 if r["answer_ok"] else 0


def _finish(run_id: uuid.UUID) -> None:
    with session_scope() as db:
        run = db.get(EvalRun, run_id)
        if run is not None and run.status == EvalRunStatus.RUNNING:
            run.status = EvalRunStatus.DONE
            run.finished_at = utcnow()


async def run_once(run_id: uuid.UUID) -> None:
    me, level, questions, error = await chat_service.in_thread(_load, run_id)
    if me is None:
        if error:
            await chat_service.in_thread(_fail, run_id, error)
        return
    for q in questions:
        await chat_service.in_thread(_save_result, run_id, await ask_one(me, q, level))
    await chat_service.in_thread(_finish, run_id)


_done: set[uuid.UUID] = set()


def _next_run() -> uuid.UUID | None:
    with session_scope() as db:
        for rid in db.scalars(select(EvalRun.id).where(EvalRun.status == EvalRunStatus.RUNNING)
                              .order_by(EvalRun.started_at)):
            if rid not in _done:
                return rid
    return None


async def _tick() -> bool:
    run_id = await chat_service.in_thread(_next_run)
    if run_id is None:
        return False
    _done.add(run_id)
    try:
        await run_once(run_id)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        log.exception("跑测试题出错 %s", run_id)
        await chat_service.in_thread(_fail, run_id, "跑的过程中出错，看服务日志")
    return True


worker = BackgroundLoop("eval", _tick, interval=5.0)
