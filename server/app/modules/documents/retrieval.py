"""按权限查资料（老系统 /api/retrieve 的等价物）。

找和排序交给知识库；这里管三件事：先算出这个人能查的库和文件、只让知识库在里面找、回来的每条再核一遍。
给 goose 的查资料工具走的是同一套（app.modules.documents.access）。
"""
from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.deps import CurrentUser
from app.core.kb_gateway import KbGateway
from app.modules.documents import access as acc
from app.modules.documents.enums import ConfigKeys
from app.modules.documents.models import DocMetadata


def _meta_ids(db: Session, customer: str | None, year: int | None, device: str | None,
              category: str | None) -> set[uuid.UUID] | None:
    """按老的信息表筛（只对从老库导过来、带着这张表的文件有用）。没给条件返回 None。"""
    if not (customer or year is not None or device or category):
        return None
    q = select(DocMetadata.document_id)
    if customer:
        q = q.where(DocMetadata.customer_name == customer)
    if year is not None:
        q = q.where(DocMetadata.year == year)
    if device:
        q = q.where(DocMetadata.device_type == device)
    if category:
        q = q.where(DocMetadata.doc_category == category)
    return set(db.scalars(q).all())


def retrieve(db: Session, me: CurrentUser, kb: KbGateway, query: str, kb_ids: Sequence[uuid.UUID] | None = None,
             customer_name: str | None = None, year: int | None = None, device_type: str | None = None,
             doc_category: str | None = None, allow_below_threshold: bool = False) -> dict[str, Any]:
    top_n = max(1, runtime_config.get_int(db, ConfigKeys.RERANK_TOP_N, 8))
    threshold = runtime_config.get_float(db, ConfigKeys.SCORE_THRESHOLD, 0.62)
    empty = {"aboveThreshold": False, "chunks": [], "possiblyRelatedDocs": [], "topScore": 0,
             "rewrittenQuery": query, "notice": None}

    access = acc.Access(db, me)
    only = _meta_ids(db, customer_name, year, device_type, doc_category)
    dataset_ids, document_ids, post_filter = access.allowed_scope(kb_ids or None, only)
    if not dataset_ids:
        return empty
    try:
        found = kb.retrieve(query, dataset_ids, document_ids, top_k=top_n * 3)
    except Exception:  # noqa: BLE001 知识库连不上要明说，不能冒充「没找到」
        return {**empty, "notice": "知识库暂时连不上，这一轮没查成，请稍后再试。"}
    kept = [c for c in found if post_filter(c)]
    if not kept:
        return empty

    docs = {c.doc_id: access.document_for(c.doc_id) for c in kept}
    metas = {m.document_id: m for m in db.scalars(select(DocMetadata).where(
        DocMetadata.document_id.in_([d.id for d in docs.values() if d is not None]))).all()}
    top_score = max(c.score for c in kept)
    # 最高分不到门槛：不给内容，只列可能相关的文件名让人自己判断
    if top_score < threshold and not allow_below_threshold:
        titles: list[str] = []
        for c in kept[:10]:
            t = docs[c.doc_id].title
            if t not in titles:
                titles.append(t)
        return {**empty, "possiblyRelatedDocs": titles[:5], "topScore": top_score}

    chunks = []
    for i, c in enumerate(kept[:top_n], start=1):
        d = docs[c.doc_id]
        meta = metas.get(d.id)
        chunks.append({
            "chunkId": i, "docId": d.id, "docTitle": d.title, "sectionPath": None, "pageNo": c.page,
            "text": c.text, "fusedScore": c.score, "rerankScore": c.score,
            "classification": d.classification, "projectNo": meta.project_no if meta else None,
        })
    return {"aboveThreshold": True, "chunks": chunks, "possiblyRelatedDocs": [], "topScore": top_score,
            "rewrittenQuery": query, "notice": None}
