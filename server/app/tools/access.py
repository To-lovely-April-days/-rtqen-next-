"""查资料时这个人能看什么。

工具查资料分三步：先在这里算出他能查的资料库和文件 → 让知识库只在里面找 → 回来的每一条再用
``post_filter`` 核一遍（知识库那边漏了、缓存了旧结果，都在这一道挡住）。

这里放的是**默认实现**，规矩很粗：有检索问答权限（qa.internal 或 qa.public）的员工能查全部资料库，
不分密级、不分部门。资料那块（app/modules/documents）写好后用 ``install(...)`` 换成真的：
按密级、部门可见、审核状态、撤回、回收站来算。

    from app.tools import access
    access.install(allowed_scope=我的函数, describe_chunk=我的函数, locate_document=我的函数)
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.deps import CurrentUser
from app.core.kb_gateway import Chunk, KbGateway

PostFilter = Callable[[Chunk], bool]
Scope = tuple[list[str], list[str] | None, PostFilter]

# 运行参数：只让助手查这几个资料库（知识库那边的编号，逗号分开）。空着 = 知识库里有的全部
CONFIG_DATASETS = "tools.kb.dataset_ids"

QA_PERMISSIONS = ("qa.internal", "qa.public")


def can_search(me: CurrentUser) -> bool:
    """有没有查资料的权限（老系统的 canDocs）。"""
    return any(me.has(p) for p in QA_PERMISSIONS)


def known_dataset_ids(kb: KbGateway) -> list[str]:
    """知识库里现在有哪些资料库。真知识库有 ``list_datasets()``；内存里的假知识库直接看它的 ``datasets``。"""
    lister = getattr(kb, "list_datasets", None)
    if callable(lister):
        return [str(d["id"]) if isinstance(d, dict) else str(d) for d in lister()]
    datasets = getattr(kb, "datasets", None)
    if isinstance(datasets, dict):
        return [str(k) for k in datasets]
    return []


def _default_allowed_scope(db: Session, user: CurrentUser, kb: KbGateway | None = None) -> Scope:
    """默认：没有检索权限 → 什么都不能查；有 → 配置里点名的资料库（没配就是全部），文件不限。"""
    if not can_search(user) or user.is_customer:
        return [], [], lambda chunk: False
    configured = [x.strip() for x in runtime_config.get_str(db, CONFIG_DATASETS, "").split(",") if x.strip()]
    if kb is None:
        from app.core.kb_gateway import get_kb_gateway

        kb = get_kb_gateway()
    dataset_ids = configured or known_dataset_ids(kb)
    allowed = set(dataset_ids)

    def post_filter(chunk: Chunk) -> bool:
        # 知识库给了资料库编号的，必须在允许的范围里；没给的（假知识库）不拦
        ds = getattr(chunk, "dataset_id", None)
        return ds is None or ds in allowed

    return dataset_ids, None, post_filter


@dataclass
class ChunkInfo:
    """一段资料在我们自己库里对应什么（资料那块给）。都可以不填。"""

    doc_id: str | None = None           # 我们自己的文件编号（界面打开原文用）
    title: str | None = None            # 文件标题
    file_name: str | None = None
    doc_category: str | None = None
    classification: str | None = None   # Confidential / Internal / Public
    project_no: str | None = None
    year: int | None = None


def _default_describe_chunk(db: Session, user: CurrentUser, chunk: Chunk) -> ChunkInfo:
    return ChunkInfo(title=chunk.doc_name, file_name=chunk.doc_name)


def _default_locate_document(db: Session, user: CurrentUser, kb: KbGateway, kb_doc_id: str) -> str | None:
    """这份文件在哪个资料库。默认只会看假知识库；真的由资料那块按自己的表给。"""
    docs = getattr(kb, "docs", None)
    if isinstance(docs, dict) and kb_doc_id in docs:
        return getattr(docs[kb_doc_id], "dataset_id", None)
    return None


_allowed_scope: Callable[..., Scope] = _default_allowed_scope
_describe_chunk: Callable[[Session, CurrentUser, Chunk], ChunkInfo] = _default_describe_chunk
_locate_document: Callable[[Session, CurrentUser, KbGateway, str], str | None] = _default_locate_document


def install(*, allowed_scope: Callable[..., Scope] | None = None,
            describe_chunk: Callable[[Session, CurrentUser, Chunk], ChunkInfo] | None = None,
            locate_document: Callable[[Session, CurrentUser, KbGateway, str], str | None] | None = None) -> None:
    """换掉默认实现（资料那块启动时调）。只给要换的那几个。"""
    global _allowed_scope, _describe_chunk, _locate_document
    if allowed_scope is not None:
        _allowed_scope = allowed_scope
    if describe_chunk is not None:
        _describe_chunk = describe_chunk
    if locate_document is not None:
        _locate_document = locate_document


def reset() -> None:
    """回到默认实现（测试用）。"""
    global _allowed_scope, _describe_chunk, _locate_document
    _allowed_scope, _describe_chunk, _locate_document = (
        _default_allowed_scope, _default_describe_chunk, _default_locate_document)


def allowed_scope(db: Session, user: CurrentUser) -> Scope:
    """这个人能查的范围：(资料库编号, 文件编号或 None, 每条结果再核一遍的函数)。

    - ``dataset_ids`` 空 → 什么都不能查。
    - ``document_ids`` 是 None → 这些资料库里的文件都行；是列表 → 只能是这些（空列表 = 一份都不行）。
    - ``post_filter(chunk)`` 返回 False 的结果丢掉。
    编号都是知识库那边的编号。
    """
    dataset_ids, document_ids, post_filter = _allowed_scope(db, user)
    return list(dataset_ids), (None if document_ids is None else list(document_ids)), post_filter


def describe_chunk(db: Session, user: CurrentUser, chunk: Chunk) -> ChunkInfo:
    return _describe_chunk(db, user, chunk) or ChunkInfo()


def locate_document(db: Session, user: CurrentUser, kb: KbGateway, kb_doc_id: str) -> str | None:
    return _locate_document(db, user, kb, kb_doc_id)


def check_chunks(chunks: list[Chunk], scope: Scope) -> tuple[list[Chunk], int]:
    """回来的每条再核一遍：资料库、文件都得在范围里，还要过 ``post_filter``。返回（留下的, 丢掉几条）。"""
    dataset_ids, document_ids, post_filter = scope
    ds_ok = set(dataset_ids)
    doc_ok = None if document_ids is None else set(document_ids)
    kept: list[Chunk] = []
    for c in chunks:
        ds = getattr(c, "dataset_id", None)
        if ds is not None and ds not in ds_ok:
            continue
        if doc_ok is not None and c.doc_id not in doc_ok:
            continue
        try:
            if not post_filter(c):
                continue
        except Exception:  # noqa: BLE001 核不了的一律不给，宁可少给
            continue
        kept.append(c)
    return kept, len(chunks) - len(kept)


def document_allowed(scope: Scope, kb_doc_id: str, dataset_id: str | None, sample: Any = None) -> bool:
    """打开原文前核一遍：这份文件还在不在这个人能看的范围里。"""
    dataset_ids, document_ids, post_filter = scope
    if not dataset_ids:
        return False
    if dataset_id is not None and dataset_id not in set(dataset_ids):
        return False
    if document_ids is not None and kb_doc_id not in set(document_ids):
        return False
    if sample is not None:
        try:
            return bool(post_filter(sample))
        except Exception:  # noqa: BLE001
            return False
    return True
