"""文献任务的后台（老系统 Workers/LitTaskWorker.cs）：一次跑一个，五段：检索 → 筛选 → 下全文 → 读全文 → 整理。

- 只连论文库（OpenAlex）、专利库（欧洲专利局）和论文库给的开放全文网址（内网地址一律不连）；下载的 PDF 不进公司资料库。
- 发出去的关键词先去掉客户名、项目编号、金额（工具那块的 ``outbound.redact_for``）。
- 要模型做的三件事（筛选、摘条件、写结论）问的是 **开任务的这个人自己的 goose**（不带工具的临时会话，见 oneshot.py），
  提示词是老系统里调过的原话；和在线问答共用并发上限，不抢。模型没回的那一步按老规矩降级（判断不了的先当相关、
  摘不出条件就只留一句说明、结论写不成就让人直接看表）。
- 每一步都存进度（界面每几秒取一次）；到了时间上限或用户点了「停下」，就用已经读到的整理。
- 做完往发起的那条对话里加一条回答：结论、对比表（每篇一行，标读了全文还是只读了摘要）、Excel 对比表和 Word 报告。
- 重启前没跑完的记成没做成（可以重新开一个）。
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select, update

from app.core import runtime_config
from app.core.db import new_id, session_scope, utcnow
from app.core.deps import CurrentUser, build_current_user
from app.core.errors import ApiError
from app.modules.chat.models import QaMessage, QaSession
from app.modules.lit_tasks import fetch, files, oneshot, plan, sources
from app.modules.lit_tasks.bg import BackgroundLoop
from app.modules.lit_tasks.models import LitTask, LitTaskStatus

log = logging.getLogger("rtqen.lit")

POLL_SECONDS = 5.0
READ_CHARS = 24000
MSG_RESTART = "服务重启时中断了，可以重新开一个"
MODEL_SECONDS = 120.0


async def _db(fn, *args):  # noqa: ANN001
    """库操作放到线程里跑。本机用 SQLite 时同一时刻只让一个连接写，撞上了等一下再来（对话那块现成的做法）。"""
    from app.modules.chat import service as chat_service

    return await chat_service.in_thread(fn, *args)


def storage_key(task_id: uuid.UUID, kind: str) -> str:
    return f"lit-tasks/{task_id.hex}/{'table.xlsx' if kind == 'xlsx' else 'report.docx'}"


def fail_interrupted() -> int:
    """启动时：重启前没跑完的，进度还在，但模型和下载都断了，记成没做成。"""
    with session_scope() as db:
        result = db.execute(update(LitTask).where(LitTask.status.in_((LitTaskStatus.RUNNING, LitTaskStatus.STOPPING)))
                            .values(status=LitTaskStatus.FAILED, error=MSG_RESTART, finished_at=utcnow()))
        return int(result.rowcount or 0)


def _next_queued() -> uuid.UUID | None:
    with session_scope() as db:
        return db.scalar(select(LitTask.id).where(LitTask.status == LitTaskStatus.QUEUED)
                         .order_by(LitTask.created_at).limit(1))


@dataclass
class _Job:
    task_id: uuid.UUID
    me: CurrentUser
    session_id: uuid.UUID
    title: str
    spec: plan.Spec
    queries: list[str]              # 隐去内部信息之后的检索词
    mailto: str
    epo_key: str
    epo_secret: str
    started_at: datetime
    deadline: datetime


def _claim(task_id: uuid.UUID) -> _Job | None:
    """把排着的任务接过来：标成在跑，算好检索词。账号用不了的直接记失败。"""
    from app.tools import outbound

    with session_scope() as db:
        task = db.get(LitTask, task_id)
        if task is None or task.status != LitTaskStatus.QUEUED:
            return None
        try:
            me = build_current_user(db, task.user_id, check_session=False)
        except ApiError as e:
            task.status, task.error, task.finished_at = LitTaskStatus.FAILED, plan.clip(e.message, 300), utcnow()
            return None
        spec = plan.Spec.from_dict(task.spec).clamp()
        # 发到外网的关键词先去掉客户名、项目编号、金额
        queries = [outbound.redact_for(db, me, kw)[0] for kw in spec.keywords]
        now = utcnow()
        task.status, task.started_at = LitTaskStatus.RUNNING, now
        task.progress = plan.Progress().to_dict()
        return _Job(task_id, me, task.session_id, task.title, spec, queries,
                    runtime_config.get_str(db, sources.CONFIG_MAILTO, "").strip(),
                    runtime_config.get_str(db, sources.CONFIG_EPO_KEY, "").strip(),
                    runtime_config.get_str(db, sources.CONFIG_EPO_SECRET, "").strip(),
                    now, now + timedelta(minutes=spec.minutes))


def _save(task_id: uuid.UUID, p: plan.Progress) -> None:
    with session_scope() as db:                 # 只动进度这一列：用户这时点的「停下」不能被盖掉
        db.execute(update(LitTask).where(LitTask.id == task_id).values(progress=p.to_dict()))


def _status(task_id: uuid.UUID) -> str | None:
    with session_scope() as db:
        return db.scalar(select(LitTask.status).where(LitTask.id == task_id))


def _fail(task_id: uuid.UUID, error: str, p: plan.Progress | None = None) -> None:
    with session_scope() as db:
        values: dict[str, Any] = {"status": LitTaskStatus.FAILED, "error": plan.clip(error, 300), "finished_at": utcnow()}
        if p is not None:
            values["progress"] = p.to_dict()
        db.execute(update(LitTask).where(LitTask.id == task_id).values(**values))


class Pipeline:
    def __init__(self, job: _Job) -> None:
        self.job = job
        self.p = plan.Progress()

    # ── 小工具 ──
    async def save(self) -> None:
        await _db(_save, self.job.task_id, self.p)

    async def enough(self) -> bool:
        """用户点了「停下」或到了时间上限：后面几段跳过，用已经读到的整理。"""
        if utcnow() >= self.job.deadline:
            return True
        return await _db(_status, self.job.task_id) == LitTaskStatus.STOPPING

    async def ask(self, instructions: str, material: str, timeout: float = MODEL_SECONDS) -> str:
        """问模型一句（不带工具），2 分钟没回来就算了（返回空字符串，那一步按「模型没回」降级）。"""
        try:
            raw = await oneshot.ask_model(self.job.me.id, f"{instructions}\n{material}", timeout=timeout)
            return oneshot.strip_think(raw)
        except oneshot.ModelError as e:
            log.info("文献任务：模型没回（%s）", e)
            return ""

    # ── ① 检索 ──
    async def search(self) -> None:
        job, p = self.job, self.p
        spec = job.spec
        can_patents = bool(job.epo_key and job.epo_secret)
        if spec.patents and not can_patents:
            p.notes.append("专利检索还没配置欧洲专利局密钥，这次只查了论文")
        seen: set[str] = set()
        per_keyword = max(10, min(25, spec.max_papers // max(1, len(job.queries)) + 6))
        for q in job.queries:
            if len(p.items) >= spec.max_papers:
                break
            got: list[sources.Item] = []
            if spec.papers:
                try:
                    got += await asyncio.to_thread(sources.papers, q, per_keyword, job.mailto)
                except (httpx.HTTPError, ValueError):
                    p.add(f"论文库没连上（{plan.clip(q, 30)}）")
            if spec.patents and can_patents:
                try:
                    got += await asyncio.to_thread(sources.patents, q, 8, job.epo_key, job.epo_secret)
                except (httpx.HTTPError, ValueError, sources.PatentError):
                    p.add(f"专利库没查成（{plan.clip(q, 30)}）")
            added = 0
            for g in got:
                if len(p.items) >= spec.max_papers:
                    break
                key = plan.title_key(g.title)
                if key in seen:
                    continue
                seen.add(key)
                p.items.append(plan.Item(n=len(p.items) + 1, kind=g.kind, title=plan.clip(g.title, 200),
                                         meta=plan.clip(g.meta, 120), year=plan.year_of(g.meta),
                                         abstract=plan.clip(g.abstract, 1200), url=g.url, full_url=g.full_text))
                added += 1
            p.found = len(p.items)
            p.add(f"检索「{plan.clip(q, 40)}」", f"新增 {added} 篇，共 {p.found} 篇")
            await self.save()

    # ── ② 筛选 ──
    async def screen(self) -> None:
        p, spec = self.p, self.job.spec
        for i in range(0, len(p.items), 15):
            batch = p.items[i:i + 15]
            verdicts = plan.parse_screen(await self.ask(plan.screen_prompt(spec), plan.screen_input(batch)))
            for it in batch:
                # 判断不了的（模型没回、漏了这篇）先当相关，读的时候再看
                if it.n in verdicts:
                    it.relevant, it.why = verdicts[it.n]
                else:
                    it.relevant = not verdicts
        # 相关的最多留 25 篇（按检索顺序，越靠前越相关）
        for it in [x for x in p.items if x.relevant][25:]:
            it.relevant = False
        p.relevant = sum(1 for x in p.items if x.relevant)
        p.add("筛选完", f"相关 {p.relevant} 篇")

    async def extract(self, it: plan.Item, source: str) -> None:
        raw = await self.ask(plan.extract_prompt(self.job.spec), source)
        it.rows, it.note = plan.parse_extract(raw, self.job.spec.fields, source)

    # ── 整条流水 ──
    async def run(self) -> None:
        job, p = self.job, self.p
        spec = job.spec
        await self.search()
        await self.save()

        if not await self.enough():
            p.stage = "screen"
            await self.save()
            await self.screen()
            await self.save()
        else:
            for it in p.items:
                it.relevant = True

        # ③ 下全文
        pdfs: dict[int, bytes] = {}
        relevant = [x for x in p.items if x.relevant]
        wanted = [x for x in relevant if x.kind == "论文" and x.full_url][:spec.max_full]
        p.full_wanted = len(wanted)
        if wanted and not await self.enough():
            p.stage = "download"
            await self.save()
            for it in wanted:
                if await self.enough():
                    break
                pdf, why = await asyncio.to_thread(fetch.download_pdf, it.full_url or "")
                if pdf is None:
                    p.add(f"[{it.n}] 没下到全文，只读摘要", why)
                    await self.save()
                    continue
                pdfs[it.n] = pdf
                p.downloaded += 1
                p.bytes += len(pdf)
                p.add(f"下载 [{it.n}] {plan.clip(it.title, 40)}", f"{len(pdf) // 1024} KB")
                await self.save()

        # ④ 读全文
        p.stage = "read"
        await self.save()
        for it in [x for x in relevant if x.n in pdfs]:
            if await self.enough():
                break
            if p.sandbox:
                # 老系统把 PDF 交给没网、只读的沙箱解析；这里在后端解析（只抽文字，不执行里面的东西）
                p.sandbox = False
                p.notes.append("PDF 在后端解析（只抽文字）")
            text, pages = await asyncio.to_thread(fetch.pdf_pages_text, pdfs[it.n])
            if len(text) < 200:
                p.add(f"[{it.n}] 全文读不出字（可能是扫描件），只读摘要")
                await self.save()
                continue
            it.pages = pages
            p.add(f"正在读 [{it.n}] {plan.clip(it.title, 40)}", f"{pages} 页" if pages > 0 else None)
            await self.save()
            await self.extract(it, f"{it.title}\n{plan.clip(text, READ_CHARS)}")
            it.full = it.read = True
            p.read += 1
            p.add(f"读完 [{it.n}] {plan.clip(it.title, 40)} · 全文",
                  plan.row_brief(it.rows[0], spec.fields) if it.rows else it.note)
            await self.save()
        # 相关但没读全文的：从摘要里摘（标「只读了摘要」）
        for it in [x for x in relevant if not x.read]:
            if utcnow() >= job.deadline + timedelta(minutes=5):
                break
            if len(it.abstract) < 40:
                continue
            await self.extract(it, f"{it.title}\n{it.abstract}")
            it.read = True
            if it.rows:
                p.add(f"[{it.n}] 只读了摘要", plan.row_brief(it.rows[0], spec.fields))
            await self.save()

        # ⑤ 整理
        p.stage = "organize"
        p.add("整理对比表和报告")
        await self.save()
        await self.finish()

    async def finish(self) -> None:
        job, p = self.job, self.p
        spec = job.spec
        read = [x for x in p.items if x.read and (x.rows or x.full)]
        stopped = await _db(_status, job.task_id) == LitTaskStatus.STOPPING
        if not read:
            answer = ("这次没读到能用的文献：检索到的要么和调研关系不大，要么没有开放全文、摘要里也没写具体条件。"
                      "可以换几个关键词（英文效果更好）再开一次。")
        else:
            answer = (await self.ask(plan.summary_prompt(spec), plan.summary_input(spec, read))).strip()
            if len(answer) < 20:
                full_n = sum(1 for x in read if x.full)
                answer = f"这次读了 {len(read)} 篇（全文 {full_n} 篇），各篇的条件都列在下面的对比表里；结论这次没写成，请直接看表。"
        minutes = int(round((utcnow() - job.started_at).total_seconds() / 60))
        full = sum(1 for x in read if x.full)
        abstract_only = len(read) - full
        if stopped:
            answer = f"（你点了停下，下面按已经读到的 {len(read)} 篇整理）\n\n" + answer

        rows = [{"n": it.n, "kind": it.kind, "year": it.year, "title": it.title, "url": it.url, "full": it.full,
                 "values": {f: r.get(f, "—") for f in spec.fields}, "page": r.get("page")}
                for it in read for r in (it.rows or [{}])]
        artifacts: list[dict[str, Any]] = [{
            "kind": "lit_result", "taskId": str(job.task_id), "title": job.title, "fields": list(spec.fields),
            "rows": rows, "stopped": stopped,
            "stats": {"found": p.found, "relevant": p.relevant, "full": full, "abstractOnly": abstract_only,
                      "minutes": minutes},
            "notes": p.notes,
        }]

        # Excel 对比表、Word 报告：做不成就只给对话里的表
        if read:
            data = {
                "title": job.title, "topic": spec.topic, "fields": list(spec.fields), "summary": answer,
                "rows": [{**r, "read": "读了全文" if r["full"] else "只读了摘要", "page": r["page"] or ""} for r in rows],
                "refs": [{"n": it.n, "kind": it.kind, "title": it.title, "meta": it.meta, "url": it.url, "full": it.full}
                         for it in read],
                "stats": f"检索 {p.found} 篇 · 相关 {p.relevant} 篇 · 读全文 {full} 篇 · 只读摘要 {abstract_only} 篇 · 用时 {minutes} min",
            }
            try:
                artifacts += await asyncio.to_thread(self._make_files, data, len(read))
            except Exception:  # noqa: BLE001 文件做不成不耽误结论
                log.exception("文献任务 %s：做文件没成功", job.task_id)
                p.notes.append("Excel 和 Word 这次没做成，对比表在对话里")

        # 右侧「这次用到的」：每篇一条（网上的资料，标读了全文还是只读了摘要）
        used = [{
            "n": it.n, "kind": "web", "title": f"{it.kind}：{it.title}", "docId": None, "chunkId": None,
            "section": "全文" if it.full else "摘要", "pageNo": None, "docCategory": None, "fileName": None,
            "projectNo": None, "classification": "Public", "url": it.url,
            "text": plan.clip("\n".join(b for b in (plan.row_brief(r, spec.fields) for r in it.rows) if b) or it.abstract, 1200),
            "highlights": [],
        } for it in read]
        p.stage = "done"
        p.add("做完了", f"读全文 {full} 篇 · 只读摘要 {abstract_only} 篇")
        payload = {"kind": "assistant", "steps": [], "evidence": {"used": used, "other": []}, "artifacts": artifacts,
                   "seconds": minutes * 60, "litTaskId": str(job.task_id)}
        await _db(self._store_result, answer, payload)

    def _make_files(self, data: dict[str, Any], read_count: int) -> list[dict[str, Any]]:
        from app.modules.documents.storage import get_storage

        storage = get_storage()
        name = files.safe_name(self.job.title)
        out = []
        for kind, make, file_name, detail in (
            ("xlsx", files.make_xlsx, f"{name} 条件对比.xlsx", f"{read_count} 篇 · 每篇一行 · 带出处"),
            ("docx", files.make_docx, f"{name} 文献调研.docx", "结论、对比、参考文献"),
        ):
            storage.save_at(storage_key(self.job.task_id, kind), make(data))
            out.append({"kind": "file", "title": file_name, "url": f"/api/lit-tasks/{self.job.task_id}/files/{kind}",
                        "ok": True, "detail": detail})
        return out

    def _store_result(self, answer: str, payload: dict[str, Any]) -> None:
        job = self.job
        with session_scope() as db:
            task = db.get(LitTask, job.task_id)
            if task is None:
                return
            message_id = new_id()
            session = db.get(QaSession, job.session_id)
            if session is not None:             # 对话被彻底删了就没地方放回答：任务照样算做完，结果在任务卡里看
                db.add(QaMessage(id=message_id, session_id=job.session_id, question="", intent="assistant",
                                 answer=answer, payload=payload, at=utcnow()))
                session.updated_at = utcnow()
                task.result_message_id = message_id
            task.progress = self.p.to_dict()
            task.status = LitTaskStatus.DONE
            task.finished_at = utcnow()


async def run_task(task_id: uuid.UUID) -> None:
    job = await _db(_claim, task_id)
    if job is None:
        return
    pipeline = Pipeline(job)
    try:
        await pipeline.run()
    except asyncio.CancelledError:
        raise                                   # 服务要停了：留着「在跑」，下次启动时记成中断
    except Exception as e:  # noqa: BLE001
        log.exception("文献任务 %s 出错", task_id)
        try:
            await _db(_fail, task_id, str(e) or type(e).__name__, pipeline.p)
        except Exception:  # noqa: BLE001
            log.exception("文献任务：记失败没存上")


async def _tick() -> bool:
    task_id = await _db(_next_queued)
    if task_id is None:
        return False
    await run_task(task_id)
    return True


worker = BackgroundLoop("lit-tasks", _tick, interval=POLL_SECONDS)
