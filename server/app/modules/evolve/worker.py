"""自我改进的后台（老系统 Quality/EvoWorker.cs）：

① 找原因、提改法：看还没处理的错题（员工点「没帮上」的、系统发现的），模型按检索记录里核对出来的事实判断错在哪一步，
  能修的提一条改法（同一件事合并成一条）；
② 试改法：挑受影响的测试题和那几道错题，用测试账号各问两遍——不带改法、带改法（只在这次问答里生效，不上线）——
  比哪些题变对、哪些变差；
③ 每晚 03:00（北京时间）：找改法、试改法，再把全部测试题跑一遍。

一次只做一件事。要试的改法就是库里「排着等试」的那些，服务重启以后接着试；试到一半重启的标成没试成。
别名这种小改动，自动程度设成「测试通过就上」时，没变差、有变对、每题都问成了的自动采用。

问模型走 ``lit_tasks.oneshot``（不带工具的隐藏会话），用的是点「现在找一遍」的那个管理员自己的 goose；
每晚自动跑时用一个有「语料管理」权限的账号（错题里有别人问的话，不放到没有这个权限的人的 goose 里）。
"""
from __future__ import annotations

import dataclasses
import logging
import threading
import time
import uuid
from collections import deque
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select, update

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.db import new_id, session_scope, utcnow
from app.core.deps import CurrentUser, build_current_user
from app.core.errors import ApiError
from app.modules.accounts.models import AppUser, Company
from app.modules.accounts.permissions import PermissionKeys
from app.modules.chat.models import QaMessage, QaSession
from app.modules.chat.service import in_thread
from app.modules.evolve import applier, plan, service
from app.modules.evolve.models import PENDING, Improvement, ImprovementStatus
from app.modules.evolve.overlay import Trial, trying
from app.modules.lit_tasks import oneshot
from app.modules.lit_tasks.bg import BackgroundLoop
from app.modules.lit_tasks.plan import clip
from app.modules.memory import guard
from app.modules.quality import evalrun, service as quality, visible
from app.modules.quality.logic import issue_facts
from app.modules.quality.models import AnswerIssue, EvalQuestion, EvalRun, EvalRunStatus, IssueStatus
from app.modules.skills.models import AssistantSkill

log = logging.getLogger("rtqen.evolve")

CN = timezone(timedelta(hours=8))
NIGHT_HOUR = 3
ISSUE_DAYS = 60
ISSUES_PER_RUN = 10
MODEL_SECONDS = 120.0
MSG_RESTART = "服务重启，没试完，可以再试一次"
MSG_NO_USER = "没有测试账号：在「回答质量 → 测试题」里先跑一遍，或在系统设置里配测试账号"


# ── 正在做什么、排着要做什么 ─────────────────────────────────

_lock = threading.Lock()
_propose: deque[tuple[uuid.UUID, uuid.UUID | None]] = deque()      # （公司, 谁点的）
_doing: tuple[uuid.UUID, str] | None = None


def doing(company_id: uuid.UUID) -> str | None:
    """正在做什么（界面上显示）；空 = 闲着，或者在忙别的公司的。"""
    d = _doing
    return d[1] if d is not None and d[0] == company_id else None


def _set_doing(company_id: uuid.UUID | None, text: str = "") -> None:
    global _doing
    _doing = None if company_id is None else (company_id, text)


def request_propose(company_id: uuid.UUID, user_id: uuid.UUID | None = None) -> None:
    """排上一次「找原因、提改法」。这家公司已经排着一次的不重复排。"""
    with _lock:
        if all(c != company_id for c, _ in _propose):
            _propose.append((company_id, user_id))
    worker.kick()


def _take_propose() -> tuple[uuid.UUID, uuid.UUID | None] | None:
    with _lock:
        return _propose.popleft() if _propose else None


def fail_unfinished() -> int:
    """启动时：上次试到一半的标成没试成。"""
    with session_scope() as db:
        r = db.execute(update(Improvement).where(Improvement.status == ImprovementStatus.TESTING)
                       .values(status=ImprovementStatus.FAILED, error=MSG_RESTART))
        return int(r.rowcount or 0)


# ── 用谁的账号 ────────────────────────────────────────────

def _asker(company_id: uuid.UUID, user_id: uuid.UUID | None) -> uuid.UUID | None:
    """找原因时用谁的 goose 问模型：点的那个人；没有人点（每晚自动）就找一个有语料管理权限的，系统管理员优先。"""
    with session_scope() as db:
        users = db.scalars(select(AppUser).where(AppUser.company_id == company_id, AppUser.is_active.is_(True))
                           .order_by(AppUser.created_at)).all()
        ok = [u for u in users if u.role is not None and PermissionKeys.CORPUS_MANAGE in (u.role.permissions or [])]
        ok.sort(key=lambda u: (u.id != user_id, u.role.code != "admin"))
        return ok[0].id if ok else None


def _eval_user(company_id: uuid.UUID) -> CurrentUser:
    """用哪个账号问测试题。没有、用不了就抛 ApiError，话直接给管理员看。"""
    with session_scope() as db:
        name = service.last_run_as(db, company_id)
        user = db.scalar(select(AppUser).where(AppUser.username == name, AppUser.company_id == company_id,
                                               AppUser.is_active.is_(True))) if name else None
        if user is None or user.role is None:
            raise ApiError.rule("EVAL_USER", MSG_NO_USER)
        try:
            me = build_current_user(db, user.id, check_session=False)
        except ApiError as e:
            raise ApiError.rule("EVAL_USER", f"测试账号 {name} 现在用不了（{e.message}）") from e
        return dataclasses.replace(me, ip="eval", terminal_id=quality.EVAL_TERMINAL)


# ── ① 找原因、提改法 ───────────────────────────────────────

@dataclasses.dataclass
class _Case:
    issue_id: uuid.UUID
    asker_id: uuid.UUID
    asker: str
    facts: list[str]
    prompt: str


def _cases(company_id: uuid.UUID) -> tuple[list[_Case], dict[str, uuid.UUID]]:
    """要看的错题（没处理、还没进哪条改法、近 60 天的，最多 10 条；没判断过原因的在前）和现有的技能。"""
    with session_scope() as db:
        used = {str(i) for ids in db.scalars(select(Improvement.issue_ids).where(Improvement.company_id == company_id))
                for i in ids or []}
        rows = db.execute(select(AnswerIssue, QaMessage, QaSession.user_id)
                          .join(QaMessage, QaMessage.id == AnswerIssue.message_id)
                          .join(QaSession, QaSession.id == QaMessage.session_id)
                          .where(AnswerIssue.company_id == company_id, AnswerIssue.status == IssueStatus.OPEN,
                                 AnswerIssue.created_at >= utcnow() - timedelta(days=ISSUE_DAYS))
                          .order_by(AnswerIssue.category.is_not(None), AnswerIssue.created_at.desc())).all()
        # 用到了没分享的文件、自己带的附件的不拿来找改法：写出来的判断是给管理员看的
        picked = []
        for r in rows:
            if len(picked) >= ISSUES_PER_RUN:
                break
            if str(r[0].id) not in used and not visible.uses_private(db, [r[1].payload, *quality.earlier_payloads(db, r[1])]):
                picked.append(r)
        rows = picked
        skills: dict[str, uuid.UUID] = {}
        for name, sid in db.execute(select(AssistantSkill.name, AssistantSkill.id).where(
                AssistantSkill.company_id == company_id, AssistantSkill.status == "Enabled")
                .order_by(AssistantSkill.category, AssistantSkill.name)):
            skills.setdefault(name, sid)
        rules = applier.company_rules(db)
        threshold = runtime_config.get_float(db, quality.CONFIG_SCORE_THRESHOLD, 0.62)
        names = service._names(db, [asker for _, _, asker in rows])
        out = []
        for issue, m, asker_id in rows:
            asker = names.get(asker_id, "同事")
            facts = issue_facts(m.payload, threshold)
            text = plan.propose_input(plan.IssueInput(asker, m.question, m.answer or "", issue.reason, issue.comment, facts),
                                      list(skills), rules)
            out.append(_Case(issue.id, asker_id, asker, facts, text))
        return out, skills


def _save_proposal(company_id: uuid.UUID, case: _Case, p: plan.Proposal) -> uuid.UUID | None:
    """把判断记到错题上；有改法的存一条（同一件事已经有一条在等着就并进去）。返回新存的那条。"""
    with session_scope() as db:
        issue = db.get(AnswerIssue, case.issue_id)
        if issue is None or issue.status != IssueStatus.OPEN:
            return None                                  # 问模型的这会儿已经有人处理了、撤了
        if issue.category is None:
            issue.category = p.category
        change = p.change
        if p.type == "memory" and change is not None:
            change = plan.clean("memory", {**change, "userId": str(case.asker_id), "userName": case.asker})
            if change is not None and guard.reject(change["text"]) is not None:
                change = None                            # 手机号、口令这类不许记的
        if p.type is None or change is None:
            return None
        every = db.scalars(select(Improvement).where(Improvement.company_id == company_id)
                           .order_by(Improvement.created_at)).all()
        key = plan.key(p.type, change)
        same = next((x for x in every if x.type == p.type and x.status in PENDING and plan.key(x.type, x.change or {}) == key),
                    None)
        if same is not None:
            same.issue_ids = [*(same.issue_ids or []), str(issue.id)]
            same.expect_doc = same.expect_doc or p.expect_doc
            same.expect_point = same.expect_point or p.expect_point
            return None
        top = max((int(x.code[2:]) for x in every if x.code.startswith("E-") and x.code[2:].isdigit()), default=0)
        now = utcnow()
        imp = Improvement(id=new_id(), company_id=company_id, code=f"E-{top + 1:03d}", type=p.type,
                          title=clip(plan.title(p.type, change), 300), change=change, diagnosis=p.diagnosis,
                          category=p.category, evidence=case.facts[:12], issue_ids=[str(issue.id)],
                          expect_doc=p.expect_doc, expect_point=p.expect_point, status=ImprovementStatus.PROPOSED,
                          created_at=now)
        if p.type == "memory":                           # 只影响提问人自己，不拿测试题试
            imp.status, imp.tested_at = ImprovementStatus.READY, now
            imp.test = {"rows": [], "better": 0, "worse": 0, "note": f"只影响{case.asker}自己，不用拿测试题试"}
        db.add(imp)
        return imp.id


async def propose(company_id: uuid.UUID, user_id: uuid.UUID | None = None) -> int:
    """找一遍。返回新提了几条。模型连着两次没回就先不找了（留着下次）。"""
    _set_doing(company_id, "找原因、提改法")
    try:
        cases, skills = await in_thread(_cases, company_id)
        if not cases:
            return 0
        asker = await in_thread(_asker, company_id, user_id)
        if asker is None:
            log.warning("自我改进：公司 %s 没有能用的管理员账号，没法问模型", company_id)
            return 0
        created = misses = 0
        for case in cases:
            try:
                raw = oneshot.strip_think(await oneshot.ask_model(asker, f"{plan.PROPOSE_PROMPT}\n{case.prompt}",
                                                                  timeout=MODEL_SECONDS))
            except oneshot.ModelError as e:
                log.warning("自我改进：模型没回（%s）", e)
                misses += 1
                if misses >= 2:
                    break
                continue
            misses = 0
            p = plan.parse_propose(raw, skills)
            if p is not None and await in_thread(_save_proposal, company_id, case, p) is not None:
                created += 1
        return created
    finally:
        _set_doing(None)


# ── ② 试改法 ──────────────────────────────────────────────

@dataclasses.dataclass
class _Job:
    id: uuid.UUID
    company_id: uuid.UUID
    code: str
    trial: Trial
    questions: list[tuple[dict[str, Any], str]]          # （题, test / issue）


def _next_test() -> _Job | None:
    """拿下一条排着等试的，标成正在试，挑好要问的题。"""
    with session_scope() as db:
        imp = db.scalar(select(Improvement).where(Improvement.status == ImprovementStatus.PROPOSED)
                        .order_by(Improvement.created_at).limit(1).with_for_update(skip_locked=True))
        if imp is None:
            return None
        imp.status, imp.error = ImprovementStatus.TESTING, None
        change = plan.full(imp.change)
        bank = db.scalars(select(EvalQuestion).where(EvalQuestion.company_id == imp.company_id,
                                                     EvalQuestion.is_active.is_(True)).order_by(EvalQuestion.code)).all()
        picked = {q.id for q in plan.affected(imp.type, change, [plan.Question(q.id, q.code, q.question) for q in bank])}
        questions = [({"id": q.id, "code": q.code, "question": q.question, "expect_docs": list(q.expect_docs or []),
                       "expect_projects": list(q.expect_projects or []), "expect_points": list(q.expect_points or []),
                       "expect_ask": bool(q.expect_ask)}, "test") for q in bank if q.id in picked]
        # 那几道错题本身也问一遍（最多 3 道）：写了应该查到什么的按那个判，没写的按用没用上资料判
        asked = db.scalars(select(QaMessage.question).join(AnswerIssue, AnswerIssue.message_id == QaMessage.id)
                           .where(AnswerIssue.id.in_(imp.issue_uuids()), AnswerIssue.company_id == imp.company_id)
                           .order_by(AnswerIssue.created_at)).all()
        for text in list(dict.fromkeys(t for t in asked if t))[:3]:
            questions.append(({"id": new_id(), "code": "错题", "question": text, "expect_projects": [], "expect_ask": False,
                               "expect_docs": [imp.expect_doc] if imp.expect_doc else [],
                               "expect_points": [imp.expect_point] if imp.expect_point else []}, "issue"))
        return _Job(imp.id, imp.company_id, imp.code, Trial(imp.type, change), questions)


async def _ask(me: CurrentUser, q: dict[str, Any], trial: Trial | None) -> dict[str, Any]:
    """问一题；没问成（模型没回、超时）再问一次，免得把偶然出错算成变好、变差。"""
    with trying(trial):
        r = await evalrun.ask_one(me, q, "auto")
        return await evalrun.ask_one(me, q, "auto") if r.get("error") else r


async def _run_test(job: _Job) -> plan.TestReport:
    me = await in_thread(_eval_user, job.company_id)
    report = plan.TestReport()
    started = time.monotonic()
    for n, (q, source) in enumerate(job.questions, start=1):
        _set_doing(job.company_id, f"试改法 {job.code} · 第 {n} / {len(job.questions)} 题")
        b = await _ask(me, q, None)
        a = await _ask(me, q, job.trial)
        report.rows.append(plan.TestRow(
            q["code"], clip(q["question"], 200), source, plan.passed(q, b), plan.passed(q, a), b["retrieval_ok"],
            a["retrieval_ok"], b["answer_ok"], a["answer_ok"], clip(a["answer"] or "", 400), a["error"] or b["error"],
            sorted({*(a.get("doc_ids") or []), *(b.get("doc_ids") or [])})))
    report.seconds = time.monotonic() - started
    if report.rows and report.errors == len(report.rows):
        raise ApiError.rule("EVO_TEST", f"每一题都没问成（{report.rows[0].error}）")
    return report


def _finish_test(job: _Job, report: plan.TestReport | None, error: str | None) -> None:
    adopted: dict[str, Any] | None = None
    with session_scope() as db:
        imp = db.scalar(select(Improvement).where(Improvement.id == job.id).with_for_update())
        if imp is None or imp.status != ImprovementStatus.TESTING:
            return                                       # 试的这会儿管理员已经点了「不采用」：以他的为准
        if report is None:
            imp.status, imp.error = ImprovementStatus.FAILED, clip(error or "出错了", 300)
            return
        imp.test, imp.tested_at, imp.status = report.view(), utcnow(), ImprovementStatus.READY
        # 自动程度：别名测试没变差、有变对的，自动上线。有题没问成的不算数，留给管理员看
        if (runtime_config.get_str(db, service.KEY_AUTO, "suggest").strip() == "alias" and imp.type == "alias"
                and report.worse == 0 and report.better > 0 and report.errors == 0):
            try:
                applier.adopt(db, imp, None, auto=True)
                adopted = {"code": imp.code, "type": imp.type, "title": imp.title, "auto": True}
            except ApiError as e:                        # 上不了（别名那一栏满了）：留着等管理员看
                log.warning("自我改进：%s 没能自动上线：%s", imp.code, e.message)
    if adopted is not None:
        write_audit("evolve.adopt", username="自动", company_id=job.company_id, target_type="improvement",
                    target_id=job.id, detail=adopted)


async def run_test(job: _Job) -> None:
    _set_doing(job.company_id, f"试改法 {job.code}")
    try:
        try:
            report, error = await _run_test(job), None
        except ApiError as e:
            report, error = None, e.message
        except Exception as e:  # noqa: BLE001 一条出错不耽误后面的
            log.exception("自我改进：试改法 %s 出错", job.code)
            report, error = None, "出错：" + type(e).__name__
        await in_thread(_finish_test, job, report, error)
    finally:
        _set_doing(None)


# ── ③ 每晚 ───────────────────────────────────────────────

def _start_full_run(company_id: uuid.UUID) -> uuid.UUID | None:
    """把全部测试题跑一遍（和后台「跑一遍」一样）。正在跑、没有题、没配测试账号的就不跑。"""
    try:
        me = _eval_user(company_id)
    except ApiError as e:
        log.info("自我改进：今晚不跑测试题：%s", e.message)
        return None
    with session_scope() as db:
        if db.scalar(select(EvalRun.id).where(EvalRun.company_id == company_id,
                                              EvalRun.status == EvalRunStatus.RUNNING).limit(1)) is not None:
            return None
        total = db.scalar(select(func.count()).select_from(EvalQuestion).where(
            EvalQuestion.company_id == company_id, EvalQuestion.is_active.is_(True))) or 0
        if total == 0:
            return None
        # 当时的配置和资料数量照样记下来：下一次「跑一遍」才比得出中间改了什么
        snap = {**quality.snapshot(db, me, total), "eval.level": "auto", "evo.nightly": "on"}
        run = EvalRun(id=new_id(), company_id=company_id, total=total, run_as=me.username, started_by_id=applier.NOBODY,
                      started_at=utcnow(), config=snap, changes="每晚自动跑", status=EvalRunStatus.RUNNING)
        db.add(run)
        return run.id


def _nightly_companies() -> list[uuid.UUID]:
    with session_scope() as db:
        if runtime_config.get_str(db, service.KEY_NIGHTLY, "on").strip().lower() != "on":
            return []
        return list(db.scalars(select(Company.id).where(Company.is_active.is_(True))).all())


_night_done: date | None = None


async def nightly_tick(now: datetime | None = None) -> bool:
    """每 10 分钟看一眼：到了夜里 3 点、今天还没跑过，就跑。"""
    global _night_done
    now = (now or utcnow()).astimezone(CN)
    if now.hour != NIGHT_HOUR or _night_done == now.date():
        return False
    _night_done = now.date()
    for company_id in await in_thread(_nightly_companies):
        request_propose(company_id)
        if await in_thread(_start_full_run, company_id) is not None:
            evalrun.worker.kick()
    return False


# ── 后台循环 ──────────────────────────────────────────────

async def tick() -> bool:
    """做一件：先找改法，再试排着的。做了返回 True。"""
    want = _take_propose()
    if want is not None:
        await propose(*want)
        return True
    job = await in_thread(_next_test)
    if job is None:
        return False
    await run_test(job)
    return True


worker = BackgroundLoop("evolve", tick, interval=15.0)
nightly = BackgroundLoop("evolve-nightly", nightly_tick, interval=600.0, first_delay=600.0)


def reset() -> None:
    """清掉排着的和「今晚跑过了」（启动时、测试里用）。"""
    global _night_done
    with _lock:
        _propose.clear()
    _night_done = None
    _set_doing(None)
