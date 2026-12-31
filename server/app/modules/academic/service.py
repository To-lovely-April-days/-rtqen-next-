"""「学术发现」页（老系统 AcademicController）：
我的订阅——订期刊、学者、关键词，看它们新出的论文；AI 速览把订阅里最近的论文用中文讲一遍；
期刊库——国际期刊、中国期刊两栏，找期刊、订期刊、看各刊新论文。论文都来自 OpenAlex；
只有中国期刊里的化工学报、化工进展是每天从期刊官网取来的（cn_journals.py，OpenAlex 里没有这两本）。
发给 OpenAlex 的词（找期刊、找学者、订的关键词）先隐去客户名、项目编号、金额（工具那块的 ``outbound``）。
卡片上的中文标题和中文要点是大模型翻的（打开页面后另外取，不拖慢列表）；收藏只自己看，点赞按公司计数。
"""
from __future__ import annotations

import json
import logging
import math
import re
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.db import utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.modules.academic import cn_journals, openalex
from app.modules.academic.models import AcademicSub, PaperMark
from app.modules.home.cache import cache
from app.modules.lit_tasks import oneshot, sources
from app.tools import outbound

log = logging.getLogger("rtqen.academic")

PAGE_SIZE = 12
MAX_SUBS = 100
MSG_DOWN = "论文库暂时连不上，过一会儿再看"

# 期刊库默认列出的期刊：化工方向常看的，「国际期刊」「中国期刊」各一组（OpenAlex 编号）
INTL_JOURNALS = ("S149937609", "S33892871", "S147177414", "S202680183", "S2764466794", "S94212472",
                 "S7407122749", "S150671403", "S166351637", "S97378760", "S69753523", "S1959426")
CN_JOURNALS = ("S78268018", "S165997068", "S2500128275", "S62602987", "S177501576", "S2898348030",
               "S4210218186", "S120870440", "S138757394", "S2764488932", "S2764938866")

SOURCE_ID = re.compile(r"^S\d{2,12}$")
AUTHOR_ID = re.compile(r"^A\d{2,12}$")
WORK_ID = re.compile(r"^W\d{2,12}$")
# 能收藏、点赞的论文编号：OpenAlex 的（W…），或者从期刊官网取来的（C…，见 cn_journals.id_of）
MARK_ID = re.compile(r"^[WC]\d{2,12}$")
# OpenAlex 筛选串里有特殊含义的符号（逗号分条件、竖线是「或」、冒号、引号），关键词里的换成空格
_FILTER_UNSAFE = re.compile(r'[,|:"!<>]+')
_CJK = re.compile(r"[\u4e00-\u9fff]")
_SPACES = re.compile(r"\s+")

ZH_PROMPT = (
    "你帮化工企业的工程师读学术论文。下面是几篇论文的标题和摘要。对每一篇：\n"
    "1. title：把标题译成通顺的中文（标题本来就是中文就照抄）。专业名词用国内化工行业的通行译法，化学式、缩写保留。\n"
    "2. gist：用中文一到两句话说清这篇做了什么、得到什么结果（有数字就带上），不超过 90 个字；没有摘要就回空字符串，不要编。\n"
    '只回 JSON 数组，比如 [{"n":1,"title":"…","gist":"…"}]，不要别的话。')

BRIEF_PROMPT = (
    "你是化工企业的文献助理。下面是这位工程师订阅的期刊、学者、关键词最近新出的论文（编号、来源、日期、标题、摘要）。"
    "用中文给他写今天的速览：第一行一句话说这批论文总体在讲什么；然后分 3 到 6 条，每条一行，以「- 」开头，"
    "讲一个值得看的发现、方法或趋势，能带数字就带，句末用 [编号] 标出处（可以标多篇）。"
    "只根据给的内容写，摘要里没有的不要补；不要客套话，不要标题，不要 Markdown 加粗。")


def bad(message: str) -> ApiError:
    return ApiError(400, "BAD_REQUEST", message)


def mailto_of(db: Session) -> str:
    return runtime_config.get_str(db, sources.CONFIG_MAILTO, "").strip()


# ── 订阅 ────────────────────────────────────────────────

def sub_row(s: AcademicSub) -> dict[str, Any]:
    return {"id": str(s.id), "kind": s.kind, "lang": s.lang, "key": s.key, "name": s.name}


def list_subs(db: Session, me: CurrentUser) -> list[AcademicSub]:
    return list(db.scalars(select(AcademicSub).where(AcademicSub.user_id == me.id).order_by(AcademicSub.created_at)))


def add_sub(db: Session, me: CurrentUser, kind: str | None, lang: str | None, key: str | None,
            name: str | None) -> dict[str, Any]:
    """订阅一个期刊（S…）、学者（A…）或关键词。订过的再订直接返回原来那条。"""
    kind = (kind or "").strip()
    key, name = (key or "").strip(), (name or "").strip()
    if kind == "keyword":
        key = _SPACES.sub(" ", key)
        name = key
    ok = {"journal": bool(SOURCE_ID.match(key)), "author": bool(AUTHOR_ID.match(key)),
          "keyword": 2 <= len(key) <= 60}.get(kind, False)
    if not ok or not (0 < len(name) <= 200):
        raise bad("订阅的内容不对")
    if kind == "keyword":
        lang = "zh" if _CJK.search(key) else "en"
    elif kind == "author":
        lang = "en"
    else:
        lang = "zh" if lang == "zh" else "en"
    old = db.scalar(select(AcademicSub).where(AcademicSub.user_id == me.id, AcademicSub.kind == kind,
                                              AcademicSub.lang == lang, AcademicSub.key == key))
    if old is not None:
        return sub_row(old)
    if int(db.scalar(select(func.count()).select_from(AcademicSub).where(AcademicSub.user_id == me.id)) or 0) >= MAX_SUBS:
        raise bad(f"最多订阅 {MAX_SUBS} 个，先取消几个不看的")
    sub = AcademicSub(user_id=me.id, kind=kind, lang=lang, key=key, name=name, created_at=utcnow())
    db.add(sub)
    db.commit()
    return sub_row(sub)


def delete_sub(db: Session, me: CurrentUser, sub_id: uuid.UUID) -> None:
    db.execute(delete(AcademicSub).where(AcademicSub.id == sub_id, AcademicSub.user_id == me.id))
    db.commit()


def sub_queries(subs: list[AcademicSub], clean: Callable[[str], str]) -> list[tuple[str, str | None]]:
    """把订阅拆成几次查询（期刊一起查、学者一起查、关键词一个一个查）。clean：隐去关键词里的内部信息。"""
    since = (datetime.now(timezone.utc) - timedelta(days=2 * 365)).strftime("%Y-%m-%d")
    queries: list[tuple[str, str | None]] = []
    journals = list(dict.fromkeys(s.key for s in subs if s.kind == "journal"))
    if journals:
        queries.append(("primary_location.source.id:" + "|".join(journals), None))
    authors = list(dict.fromkeys(s.key for s in subs if s.kind == "author"))
    if authors:
        queries.append(("authorships.author.id:" + "|".join(authors), None))
    # 关键词一个词一次查（标题、摘要里要有这个词的每个字），查得准；超过 8 个的并成一次查
    words = list(dict.fromkeys((s.lang, _FILTER_UNSAFE.sub(" ", clean(s.key)).strip()) for s in subs if s.kind == "keyword"))
    words = [w for w in words if len(w[1]) >= 2]
    base = "language:{},primary_location.source.type:journal,from_publication_date:" + since + ",title_and_abstract.search:{}"
    for lang, word in words[:8]:
        queries.append((base.format(lang, word), None))
    rest: dict[str, list[str]] = {}
    for lang, word in words[8:]:
        rest.setdefault(lang, []).append(word)
    for lang, ws in rest.items():
        queries.append((base.format(lang, "|".join(ws)), None))
    return queries


def sub_papers(db: Session, me: CurrentUser, subs: list[AcademicSub], page: int) -> tuple[list[dict[str, Any]], bool]:
    """每页每次查询取几篇，合起来按日期排。返回（论文, 有没有哪次没取到）。"""
    queries = sub_queries(subs, outbound.redactor(db, me))
    mailto = mailto_of(db)
    if not queries:
        return [], False
    per = max(3, math.ceil(PAGE_SIZE / len(queries)))
    key = "acad-feed:" + ";".join(f"{f}~{s or ''}" for f, s in queries) + f":{page}"
    hit = cache.get(key)
    if hit is not None:
        return hit, False

    def one(q: tuple[str, str | None]) -> list[dict[str, Any]] | None:
        try:
            return openalex.works(q[0], q[1], "publication_date:desc", page, per, mailto)
        except Exception as e:  # noqa: BLE001
            log.warning("学术发现：订阅论文没取到（%s）：%s", q[0], e)
            return None

    with ThreadPoolExecutor(max_workers=min(6, len(queries))) as pool:
        lists = list(pool.map(one, queries))
    failed = any(x is None for x in lists)
    seen: set[str] = set()
    papers = []
    for p in (p for x in lists for p in (x or [])):
        if p["workId"] not in seen:
            seen.add(p["workId"])
            papers.append(p)
    papers.sort(key=lambda p: p["date"], reverse=True)
    if not failed:
        cache.set(key, papers, 1800)
    return papers, failed


# ── 卡片：收藏、点赞、中文 ───────────────────────────────────

def _card(p: dict[str, Any]) -> dict[str, Any]:
    return {"workId": p["workId"], "title": p["title"], "source": p.get("source"), "sourceId": p.get("sourceId"),
            "date": p.get("date") or "", "cited": p.get("cited") or 0, "authors": list(p.get("authors") or []),
            "abstract": p.get("abstract") or "", "url": p.get("url") or "", "lang": p.get("lang"),
            "fav": False, "liked": False, "likes": 0, "zhTitle": p.get("zhTitle"), "gist": p.get("gist"),
            "fullText": p.get("fullText")}


def marked(db: Session, me: CurrentUser, cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """带上收藏、点赞、同事点赞数，已翻好的中文也带上。"""
    if not cards:
        return cards
    ids = [c["workId"] for c in cards]
    marks = db.execute(select(PaperMark.work_id, PaperMark.kind, PaperMark.user_id).where(
        PaperMark.company_id == me.company_id, PaperMark.work_id.in_(ids))).all()
    for c in cards:
        mine = {kind for wid, kind, uid in marks if wid == c["workId"] and uid == me.id}
        c["fav"], c["liked"] = "fav" in mine, "like" in mine
        c["likes"] = sum(1 for wid, kind, _ in marks if wid == c["workId"] and kind == "like")
        zh = cache.get("acad-zh:" + c["workId"])
        if zh:
            c["zhTitle"], c["gist"] = zh[0] or c.get("zhTitle"), zh[1] or c.get("gist")
    return cards


def cards_of(db: Session, me: CurrentUser, papers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """论文 → 卡片：记下来（翻中文时要用），带上收藏、点赞。"""
    for p in papers:
        cache.set("acad-card:" + p["workId"], p, 86400)
    return marked(db, me, [_card(p) for p in papers])


def feed(db: Session, me: CurrentUser, sub: str | None, page: int) -> dict[str, Any]:
    """订阅里新出的论文，最新的在前。sub=all 全部订阅一起看；或某一条订阅的编号。"""
    page = max(1, min(50, page))
    subs = list_subs(db, me)
    try:
        sid = uuid.UUID(sub) if sub else None
    except ValueError:
        sid = None
    if sid is not None:
        subs = [s for s in subs if s.id == sid]
    if not subs:
        return {"items": [], "more": False}
    papers, failed = sub_papers(db, me, subs, page)
    if failed and not papers:
        return {"items": [], "more": False, "error": MSG_DOWN}
    return {"items": cards_of(db, me, papers), "more": len(papers) >= PAGE_SIZE // 2}


def _cn_card(p: dict[str, Any]) -> dict[str, Any]:
    return _card({"workId": p["id"], "title": p["title"], "source": p["source"], "date": p.get("date") or "",
                  "authors": p.get("authors") or [], "abstract": p.get("abstract") or "", "url": p["url"], "lang": "zh"})


def _cn_hit(p: dict[str, Any], q: str) -> bool:
    q = q.lower()
    return (q in p["title"].lower() or q in (p.get("abstract") or "").lower()
            or any(q in a.lower() for a in p.get("authors") or []))


def explore(db: Session, me: CurrentUser, scope: str | None, q: str | None, journal: str | None, page: int) -> dict[str, Any]:
    """期刊库。scope=intl 国际期刊 / cn 中国期刊。
    中国期刊不带词：从期刊官网取来的化工学报、化工进展，新的在前（还一篇没取到时，退回去显示在中国出版的那一组刊，并说明）；
    中国期刊带词：这两本刊里对得上的排在第一页最前面，后面照旧是论文库里的。
    不带词：这一栏常看期刊的新论文；带词：先给对得上的期刊（可订阅），再给近三年相关的论文；journal=S…：只看这本刊。"""
    page = max(1, min(50, page))
    cn = scope == "cn"
    q = (q or "").strip()[:100]
    note = None
    local_hits: list[dict[str, Any]] = []
    if cn and journal is None:
        local = cn_journals.papers()
        if not q:
            note = cn_journals.note(len(local))
            if local:
                slice_ = [_cn_card(p) for p in local[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]]
                return {"journals": [], "items": marked(db, me, slice_), "more": len(local) > page * PAGE_SIZE, "note": note}
        elif page == 1:
            local_hits = [_cn_card(p) for p in local if _cn_hit(p, q)][:PAGE_SIZE]

    if q:
        q = outbound.redact_for(db, me, q)[0]          # 往下都是发到外网去的
    mailto = mailto_of(db)
    search = None
    if journal is not None and SOURCE_ID.match(journal):
        filter_, sort = "primary_location.source.id:" + journal, "publication_date:desc"
    elif q:
        since = (datetime.now(timezone.utc) - timedelta(days=3 * 365)).strftime("%Y-%m-%d")
        filter_ = ("primary_location.source.type:journal,primary_location.source.country_code:"
                   f"{'cn' if cn else '!cn'},from_publication_date:{since}")
        search, sort = q, ""
    else:
        filter_, sort = "primary_location.source.id:" + "|".join(CN_JOURNALS if cn else INTL_JOURNALS), "publication_date:desc"

    found: list[dict[str, Any]] = []
    if q and page == 1 and journal is None:
        try:
            found = openalex.journals(q, cn, 6, mailto)
        except Exception as e:  # noqa: BLE001
            log.info("学术发现：找期刊没找到（%s）", e)
    mine = set(db.scalars(select(AcademicSub.key).where(AcademicSub.user_id == me.id, AcademicSub.kind == "journal")))
    journals = [{"id": j["id"], "name": j["name"], "publisher": j["publisher"], "works": j["works"],
                 "subscribed": j["id"] in mine} for j in found]

    key = f"acad-explore:{filter_}~{search or ''}~{sort}:{page}"
    papers = cache.get(key)
    if papers is None:
        try:
            papers = openalex.works(filter_, search, sort, page, PAGE_SIZE, mailto)
        except Exception as e:  # noqa: BLE001
            log.warning("学术发现：期刊库没取到（%s）", e)
            return {"journals": journals, "items": marked(db, me, local_hits), "more": False, "error": MSG_DOWN, "note": note}
        cache.set(key, papers, 1800)
    items = marked(db, me, local_hits) + cards_of(db, me, papers)
    return {"journals": journals, "items": items, "more": len(papers) >= PAGE_SIZE, "note": note}


def find_authors(db: Session, me: CurrentUser, q: str | None) -> list[dict[str, Any]]:
    """订阅学者时找人。"""
    q = (q or "").strip()
    if len(q) < 2:
        return []
    try:
        return openalex.authors(outbound.redact_for(db, me, q[:80])[0], 8, mailto_of(db))
    except Exception as e:  # noqa: BLE001
        log.info("学术发现：找学者没找到（%s）", e)
        return []


def _cut(v: Any, n: int) -> str:
    return (v if isinstance(v, str) else "")[:n]


def mark(db: Session, me: CurrentUser, work_id: str, kind: str, card: dict[str, Any] | None) -> None:
    """收藏（fav）或点赞（like）。收藏时把卡片内容存下来，「我的收藏」直接用。"""
    if not MARK_ID.match(work_id) or kind not in ("fav", "like"):
        raise bad("不对")
    if db.scalar(select(PaperMark.id).where(PaperMark.user_id == me.id, PaperMark.work_id == work_id,
                                            PaperMark.kind == kind)) is not None:
        return
    saved = None
    c = card if isinstance(card, dict) else None
    if c and c.get("workId") == work_id and isinstance(c.get("title"), str) and c["title"].strip():
        full = c.get("fullText")
        saved = {
            "workId": work_id, "title": _cut(c["title"], 500), "source": _cut(c.get("source"), 200) or None,
            "sourceId": c.get("sourceId") if isinstance(c.get("sourceId"), str) else None, "date": _cut(c.get("date"), 20),
            "cited": c.get("cited") if isinstance(c.get("cited"), int) and not isinstance(c.get("cited"), bool) else 0,
            "authors": [_cut(a, 100) for a in (c.get("authors") or [])[:3]] if isinstance(c.get("authors"), list) else [],
            "abstract": _cut(c.get("abstract"), 900), "url": _cut(c.get("url"), 500),
            "lang": c.get("lang") if isinstance(c.get("lang"), str) else None, "fav": False, "liked": False, "likes": 0,
            "zhTitle": _cut(c.get("zhTitle"), 300) if isinstance(c.get("zhTitle"), str) else None,
            "gist": _cut(c.get("gist"), 300) if isinstance(c.get("gist"), str) else None,
            "fullText": _cut(full, 500) if isinstance(full, str) and full.lower().startswith("http") else None,
        }
    db.add(PaperMark(user_id=me.id, company_id=me.company_id, work_id=work_id, kind=kind,
                     title=(saved["title"] if saved else work_id)[:500],
                     card=saved if kind == "fav" else None, created_at=utcnow()))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()               # 同时点了两下，另一下已经存了


def unmark(db: Session, me: CurrentUser, work_id: str, kind: str) -> None:
    db.execute(delete(PaperMark).where(PaperMark.user_id == me.id, PaperMark.work_id == work_id, PaperMark.kind == kind))
    db.commit()


def favs(db: Session, me: CurrentUser, page: int) -> dict[str, Any]:
    """我的收藏，最近收的在前。"""
    page = max(1, min(200, page))
    rows = db.execute(select(PaperMark.work_id, PaperMark.title, PaperMark.card)
                      .where(PaperMark.user_id == me.id, PaperMark.kind == "fav")
                      .order_by(PaperMark.created_at.desc()).offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE + 1)).all()
    cards = []
    for work_id, title, card in rows[:PAGE_SIZE]:
        if isinstance(card, str):                   # 老库导来的是 JSON 文字
            try:
                card = json.loads(card)
            except ValueError:
                card = None
        base = {"workId": work_id, "title": title, "url": f"https://openalex.org/{work_id}"}
        cards.append(_card({**base, **card} if isinstance(card, dict) else base))
    return {"items": marked(db, me, cards), "more": len(rows) > PAGE_SIZE}


# ── 中文标题、中文要点；AI 速览（要问模型，在 async 的接口里用）──────────────

def zh_todo(ids: list[str] | None) -> tuple[dict[str, tuple[str, str]], list[dict[str, Any]]]:
    """这几篇里哪些翻过了、哪些还要翻。一次最多 12 篇。"""
    done: dict[str, tuple[str, str]] = {}
    todo: list[dict[str, Any]] = []
    for wid in list(dict.fromkeys(i for i in ids or [] if isinstance(i, str) and WORK_ID.match(i)))[:PAGE_SIZE]:
        z = cache.get("acad-zh:" + wid)
        if z is not None:
            done[wid] = z
            continue
        p = cache.get("acad-card:" + wid)
        if p is not None:
            todo.append(p)
    return done, todo


def zh_input(papers: list[dict[str, Any]]) -> str:
    return "\n\n".join(f"[{i}] 标题：{p['title']}\n摘要：{(p.get('abstract') or '')[:700] or '（无）'}"
                       for i, p in enumerate(papers, start=1))


def parse_zh(answer: str, papers: list[dict[str, Any]]) -> dict[str, tuple[str, str]]:
    a, b = answer.find("["), answer.rfind("]")
    if a < 0 or b <= a:
        return {}
    try:
        items = json.loads(answer[a:b + 1])
    except ValueError:
        return {}
    out: dict[str, tuple[str, str]] = {}
    for x in items if isinstance(items, list) else []:
        n = x.get("n") if isinstance(x, dict) else None
        if isinstance(n, bool) or not isinstance(n, int) or not (1 <= n <= len(papers)):
            continue
        title = x["title"].strip() if isinstance(x.get("title"), str) else ""
        gist = x["gist"].strip() if isinstance(x.get("gist"), str) else ""
        if title or gist:
            out[papers[n - 1]["workId"]] = (title[:300], gist[:300])
    return out


async def translate(me: CurrentUser, ids: list[str] | None) -> list[dict[str, Any]]:
    """给卡片配中文标题和一两句中文要点（大模型翻，一篇只翻一次，存 7 天）。"""
    done, todo = zh_todo(ids)
    if todo:
        try:
            answer = oneshot.strip_think(await oneshot.ask_model(me.id, f"{ZH_PROMPT}\n\n{zh_input(todo)}", timeout=90.0))
        except oneshot.ModelError as e:
            log.info("学术发现：中文标题没翻出来（%s）", e)
            answer = ""
        for wid, z in parse_zh(answer, todo).items():
            done[wid] = z
            cache.set("acad-zh:" + wid, z, 7 * 86400)
    return [{"workId": wid, "title": z[0], "gist": z[1]} for wid, z in done.items()]


def brief_key(me: CurrentUser) -> tuple[str, str]:
    today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    return f"acad-brief:{me.id}:{today}", today


def brief_papers(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    subs = list_subs(db, me)
    if not subs:
        raise bad("先订阅几个期刊、学者或关键词，速览才有内容")
    papers, _ = sub_papers(db, me, subs, 1)
    papers = papers[:15]
    if not papers:
        raise bad("订阅里暂时没取到新论文，过一会儿再试")
    for p in papers:
        cache.set("acad-card:" + p["workId"], p, 86400)
    return papers


def brief_input(papers: list[dict[str, Any]]) -> str:
    return "\n\n".join(f"[{i}] {p.get('source')} · {p.get('date')}\n标题：{p['title']}\n摘要：{(p.get('abstract') or '')[:600] or '（无）'}"
                       for i, p in enumerate(papers, start=1))


async def brief(me: CurrentUser, papers: list[dict[str, Any]], key: str, today: str) -> dict[str, Any]:
    """AI 速览：把订阅里最新的十几篇论文用中文讲一遍（先一句总括，再分条讲值得看的，每条标出处）。"""
    try:
        text = oneshot.strip_think(await oneshot.ask_model(me.id, f"{BRIEF_PROMPT}\n\n{brief_input(papers)}",
                                                           timeout=120.0)).strip()
    except oneshot.ModelError as e:
        log.warning("学术发现：AI 速览没生成出来（%s）", e)
        raise bad("大模型暂时没回应，过一会儿再点一次") from e
    if not text:
        raise bad("大模型没写出内容，再点一次试试")
    result = {"date": today, "text": text[:3000],
              "refs": [{"n": i, "workId": p["workId"], "title": p["title"], "source": p.get("source"), "url": p.get("url")}
                       for i, p in enumerate(papers, start=1)]}
    cache.set(key, result, 26 * 3600)
    return result
