"""首页「为你推荐」（老系统 DiscoverController）：按这个人自己的情况推近期论文（OpenAlex）——
助手记下的他在做的事（长期记忆）排在前面，再加上他选的兴趣方向（「你最近在做什么？」那个框）。
每页还穿插 4 份公司资料：按同样的方向在公司资料库里找（走问答的检索，权限一样）。
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import math
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.deps import CurrentUser
from app.core.kb_gateway import KbGateway
from app.modules.accounts.models import AppUser
from app.modules.discover import covers
from app.modules.discover.catalog import CATALOG, NAMES, Topic
from app.modules.home.cache import cache
from app.modules.lit_tasks import oneshot, sources
from app.tools import outbound

log = logging.getLogger("rtqen.discover")

PAGE_SIZE = 12
DOCS_PER_PAGE = 4
MSG_DOWN = "论文库暂时连不上，过一会儿再看"
_TAGS = re.compile(r"<[^>]+>")

MEMORY_PROMPT = (
    "你帮一位化工企业的员工挑他会想看的学术论文方向。下面是助手记下的关于他的事（在做的项目、设备、工艺、客户、偏好）。"
    "从里面读出他眼下真正在做的技术方向，最多 3 个，越具体越好（比如具体的反应、设备、物料、工况），只取和化工技术有关的；"
    "客户名、人名、价格这类不要。每个方向给一个中文短标签（2 到 8 个字）和一串去英文论文库检索用的英文关键词（3 到 6 个词）。"
    '只回 JSON 数组，比如 [{"tag":"加氢釜放大","query":"hydrogenation reactor scale-up mass transfer"}]；读不出就回 []。')


def parse_interests(raw: str | None) -> list[str]:
    if not raw or not raw.strip():
        return []
    try:
        v = json.loads(raw)
    except ValueError:
        return []
    return [x for x in v if isinstance(x, str)] if isinstance(v, list) else []


def get_interests(db: Session, me: CurrentUser) -> dict[str, Any]:
    """本人选过的方向。picked=false：还没选过，首页弹「你最近在做什么？」。"""
    raw = db.scalar(select(AppUser.interests).where(AppUser.id == me.id))
    return {"picked": raw is not None, "interests": parse_interests(raw)}


def put_interests(db: Session, me: CurrentUser, interests: list[str] | None) -> dict[str, Any]:
    """保存方向；空的也存（= 点了「跳过」，以后不再弹）。"""
    names: list[str] = []
    for n in interests or []:
        if n in NAMES and n not in names:
            names.append(n)
    names = names[:60]
    user = db.get(AppUser, me.id)
    user.interests = json.dumps(names, ensure_ascii=False)
    db.commit()
    return {"interests": names}


def clean_title(title: str) -> str:
    """论文库的标题里偶尔带 <i>、<sub> 这类标记，去掉。"""
    return _TAGS.sub("", title or "").strip()


# ── 从记忆里读方向 ────────────────────────────────────────

def memory_text(memories: list[str]) -> str:
    return "\n".join("- " + m[:200] for m in memories[:30])


def memory_key(text: str) -> str:
    return "discover-mem:" + hashlib.sha256(text.encode()).hexdigest()[:24].upper()


def parse_memory_topics(answer: str) -> list[Topic]:
    a, b = answer.find("["), answer.rfind("]")
    if a < 0 or b <= a:
        return []
    try:
        items = json.loads(answer[a:b + 1])
    except ValueError:
        return []
    out: list[Topic] = []
    for x in items if isinstance(items, list) else []:
        if not isinstance(x, dict):
            continue
        tag = x["tag"].strip() if isinstance(x.get("tag"), str) else ""
        q = x["query"].strip() if isinstance(x.get("query"), str) else ""
        if not (0 < len(tag) <= 12) or not (3 <= len(q) <= 120):
            continue
        out.append(Topic("记忆", "记忆", tag, q))
        if len(out) == 3:
            break
    return out


async def memory_topics(me: CurrentUser, memories: list[str]) -> list[Topic]:
    """从助手记下的这个人在做的事里读出最多 3 个文献方向：中文短标签 + 英文检索词。
    记忆没变就用上次读的（缓存一天）；没有记忆、模型不通都当没有，照样按选的方向推。"""
    if not memories:
        return []
    text = memory_text(memories)
    key = memory_key(text)
    hit = cache.get(key)
    if hit is not None:
        return hit
    try:
        answer = oneshot.strip_think(await oneshot.ask_model(me.id, f"{MEMORY_PROMPT}\n\n{text}", timeout=25.0))
    except oneshot.ModelError as e:
        log.info("为你推荐：从记忆里读方向没读出来（%s）", e)
        return []
    topics = parse_memory_topics(answer)
    cache.set(key, topics, 86400)
    return topics


# ── 推论文 ───────────────────────────────────────────────

def _rec(title: str, tag: str, meta: str, url: str, cover: str | None, kind: str = "paper",
         doc_id: uuid.UUID | None = None, file_name: str | None = None) -> dict[str, Any]:
    return {"title": title, "tag": tag, "meta": meta, "url": url, "cover": cover, "kind": kind,
            "docId": str(doc_id) if doc_id else None, "fileName": file_name}


def choose(topics: list[Topic], page: int) -> list[Topic]:
    """方向多时每页轮着取 6 个。"""
    if len(topics) <= 6:
        return topics
    out: list[Topic] = []
    for i in range(6):
        t = topics[((page - 1) * 6 + i) % len(topics)]
        if t not in out:
            out.append(t)
    return out


def interleave(lists: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """各方向交错排开，标题一样的只留一篇。"""
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    i = 0
    while len(items) < PAGE_SIZE and any(i < len(x) for x in lists):
        for x in lists:
            if i < len(x) and len(items) < PAGE_SIZE and x[i]["title"] and x[i]["title"].lower() not in seen:
                seen.add(x[i]["title"].lower())
                items.append(x[i])
        i += 1
    return items


def papers_page(topics: list[Topic], page: int, mailto: str) -> tuple[list[dict[str, Any]], bool]:
    """推论文，一页 12 篇。返回（论文, 论文库是不是全没连上）。同样几个方向共用 6 小时缓存。"""
    key = "discover:" + "|".join(sorted(f"{t.name}={t.query}" for t in topics)) + f":{page}"
    hit = cache.get(key)
    if hit is not None:
        return hit, False
    chosen = choose(topics, page)
    per = max(2, math.ceil(PAGE_SIZE / len(chosen)))

    def one(t: Topic) -> list[dict[str, Any]] | None:
        try:
            # 多取一倍，拿得到论文图的（Elsevier、Springer Nature、有开放 PDF 的）排前面
            got = sources.recent_papers(t.query, page, per * 2, mailto)
        except Exception as e:  # noqa: BLE001
            log.warning("为你推荐：查「%s」没查到（%s）", t.name, e)
            return None
        recs = [_rec(clean_title(p.title), t.name, p.meta, p.url,
                     f"/api/discover/cover/{p.work_id}" if p.work_id and covers.is_work_id(p.work_id)
                     and covers.likely(p.url, p.has_pdf) else None) for p in got]
        recs.sort(key=lambda r: r["cover"] is None)
        return recs[:per]

    with ThreadPoolExecutor(max_workers=min(6, len(chosen))) as pool:
        results = list(pool.map(one, chosen))
    if all(r is None for r in results):
        return [], True
    items = interleave([r or [] for r in results])
    cache.set(key, items, 6 * 3600)
    return items, False


def mix(papers: list[dict[str, Any]], docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """公司资料穿插在论文里：第 2、5、8、11 张。"""
    out = list(papers)
    for i, d in enumerate(docs):
        out.insert(min(1 + i * 3, len(out)), d)
    return out


def company_docs(db: Session, me: CurrentUser, kb: KbGateway, topics: list[Topic]) -> list[dict[str, Any]]:
    """按这个人的方向在公司资料库里找资料（最多 16 份，每页放 4 份）：走问答用的检索，密级、可见范围和问答一样过滤；
    每个方向取最接近的几份（不卡问答的相关度门槛，推荐不是答题，要保证有公司资料露出来），越相关越靠前。
    不要自己传的、自动维护的条目（故障案例这些）。按人缓存一小时。"""
    from app.modules.documents import retrieval
    from app.modules.documents.access import scope_mark
    from app.modules.documents.enums import VIRTUAL_PREFIX
    from app.modules.documents.models import DocMetadata, Document

    key = f"discover-docs:{me.id}:{scope_mark(db)}:" + "|".join(sorted(t.name for t in topics))
    hit = cache.get(key)
    if hit is not None:
        return hit
    best: dict[uuid.UUID, tuple[float, str]] = {}
    for t in topics[:6]:
        try:
            r = retrieval.retrieve(db, me, kb, t.name if t.tab == "记忆" else f"{t.group} {t.name}",
                                   allow_below_threshold=True)
        except Exception as e:  # noqa: BLE001
            log.info("为你推荐：在公司资料里找「%s」没找成（%s）", t.name, e)
            continue
        for c in r.get("chunks") or []:
            score = float(c.get("rerankScore") or 0)
            if c["docId"] not in best or score > best[c["docId"]][0]:
                best[c["docId"]] = (score, t.name)
    ordered = sorted(best.items(), key=lambda kv: -kv[1][0])
    ids = [doc_id for doc_id, _ in ordered]
    rows = {}
    if ids:
        for d, meta in db.execute(select(Document, DocMetadata).outerjoin(DocMetadata, DocMetadata.document_id == Document.id)
                                  .where(Document.id.in_(ids), Document.uploaded_by_id != me.id,
                                         Document.deleted_at.is_(None), Document.superseded_at.is_(None),
                                         Document.is_withdrawn.is_(False))):
            if not (d.file_key or "").startswith(VIRTUAL_PREFIX):
                rows[d.id] = (d, meta)
    out = []
    for doc_id, (_, tag) in ordered:
        if doc_id not in rows:
            continue
        d, meta = rows[doc_id]
        bits = ["公司资料", meta.doc_category if meta else None, meta.customer_name if meta else None,
                str(meta.year) if meta and meta.year and meta.year > 0 else None]
        # 封面（资料第一页）现在做不了：没有能把文件画成图的服务，先不给，卡片上显示文字
        out.append(_rec(d.title, tag, " · ".join(b for b in bits if b and b.strip()), "", None, "doc", d.id, d.file_name))
        if len(out) >= 4 * DOCS_PER_PAGE:
            break
    cache.set(key, out, 3600)
    return out


def inputs(db: Session, me: CurrentUser) -> dict[str, Any]:
    """推荐要用的：选过的方向、记忆、联系邮箱。"""
    from app.modules.home.service import memories_of

    raw = db.scalar(select(AppUser.interests).where(AppUser.id == me.id))
    names = parse_interests(raw)
    return {"picked": [t for t in CATALOG if t.name in names], "memories": memories_of(db, me, 30),
            "mailto": runtime_config.get_str(db, sources.CONFIG_MAILTO, "").strip()}


def recommend(db: Session, me: CurrentUser, kb: KbGateway, topics: list[Topic], page: int, mailto: str) -> dict[str, Any]:
    if not topics:
        topics = [t for t in CATALOG if t.tab == "查机理"]
    try:
        docs = company_docs(db, me, kb, topics)[(page - 1) * DOCS_PER_PAGE:page * DOCS_PER_PAGE]
    except Exception:  # noqa: BLE001
        log.exception("为你推荐：公司资料没取到")
        docs = []
    # 从记忆里读出来的词是模型写的，提示词让它别带客户名、价格，但不能只靠提示词：发到外网之前再隐去一遍
    if any(t.tab == "记忆" for t in topics):
        clean = outbound.redactor(db, me)
        topics = [dataclasses.replace(t, query=clean(t.query)) if t.tab == "记忆" else t for t in topics]
    papers, down = papers_page(topics, page, mailto)
    if down:
        return {"items": mix([], docs), "more": False, "error": MSG_DOWN}
    return {"items": mix(papers, docs), "more": len(papers) >= PAGE_SIZE}
