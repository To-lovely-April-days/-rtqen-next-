"""从知识库取一份文件的分块和配图给界面看（只读）。权限由调用的地方先核过。

- 分块：资料管理的对照预览页（web/src/pages/admin/DocPreviewPage.tsx）右边那一栏，字段照老系统；
- 配图：知识库给分块配的图（``Chunk.image_id``）。知识库那边的图片地址要带密钥，不能给浏览器，由后端代取。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

from app.core.errors import ApiError
from app.core.kb_gateway import Chunk, KbGateway
from app.modules.documents.models import Document

log = logging.getLogger("rtqen.documents.kb")

PAGE = 100               # RAGFlow 一页最多给 100
MAX_CHUNKS = 3000        # 一份文件最多取这么多块，免得特别大的文件把页面拖死

MSG_KB_DOWN = "知识库现在连不上，分块暂时看不了，请稍后再试"
IMAGE_TYPES = ("image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp", "image/bmp")


def _all_chunks(kb: KbGateway, doc: Document) -> list[Chunk]:
    """这份文件的全部分块，按原文顺序。没送进知识库的是空的；知识库出错照抛。"""
    if not doc.kb_doc_id or not doc.kb_dataset_id:
        return []
    out: list[Chunk] = []
    page = 1
    while len(out) < MAX_CHUNKS:
        try:
            rows, total = kb.list_chunks(doc.kb_dataset_id, doc.kb_doc_id, page=page, page_size=PAGE)
        except KeyError:            # 知识库里已经没有这份了
            return out
        out.extend(c for c in rows if c.doc_id == doc.kb_doc_id)
        if not rows or page * PAGE >= total:
            break
        page += 1
    return out[:MAX_CHUNKS]


def bbox_of(chunk: Chunk) -> str | None:
    """在原件那一页上的位置，``左,上,右,下``（PDF 的点，左上角是原点）。

    知识库给的是 ``[页, 左, 右, 上, 下]``，一段可能占几行：取这一段所在那一页的全部位置合成一个框。
    """
    rows = [p for p in getattr(chunk, "positions", None) or [] if len(p) >= 5 and int(p[0]) == chunk.page]
    if not rows:
        return None
    box = (min(p[1] for p in rows), min(p[3] for p in rows), max(p[2] for p in rows), max(p[4] for p in rows))
    return ",".join(f"{v:g}" for v in box)


def chunk_rows(kb: KbGateway, doc: Document) -> list[dict[str, Any]]:
    try:
        chunks = _all_chunks(kb, doc)
    except Exception as e:  # noqa: BLE001 真知识库抛的是它自己的错
        log.warning("取 %s 的分块没成：%s", doc.id, e)
        raise ApiError(503, "KB_UNAVAILABLE", MSG_KB_DOWN) from e
    # 界面拿 id 当编号用（数字）。知识库那边的分块编号是一串字母数字，放在 chunkKey 里
    return [{"id": i, "seq": i, "sectionPath": None, "pageNo": c.page, "bbox": bbox_of(c), "text": c.text,
             "embeddingModel": None, "isActive": True, "chunkKey": c.chunk_id} for i, c in enumerate(chunks, start=1)]


def _images(kb: KbGateway, doc: Document) -> list[tuple[str, Chunk]]:
    """这份文件的配图（同一张图只算一次），按原文顺序。"""
    seen: dict[str, Chunk] = {}
    for c in _all_chunks(kb, doc):
        if c.image_id and c.image_id not in seen:
            seen[c.image_id] = c
    return list(seen.items())


def image_rows(kb: KbGateway, doc: Document) -> list[dict[str, Any]]:
    try:
        images = _images(kb, doc)
    except Exception as e:  # noqa: BLE001
        log.warning("取 %s 的配图清单没成：%s", doc.id, e)
        return []
    return [{"id": image_id, "caption": None, "pageNo": c.page, "bbox": bbox_of(c), "seq": seq}
            for seq, (image_id, c) in enumerate(images)]


# 一份文件有哪些图，记一小会儿：打开一页会一次来取几十张，不必每张都把全部分块重新列一遍
_KEEP_SECONDS = 120.0
_KEEP_MAX = 200
_known: dict[tuple[str, str], tuple[float, frozenset[str]]] = {}
_known_lock = threading.Lock()


def _image_ids(kb: KbGateway, doc: Document) -> frozenset[str]:
    key = (doc.kb_dataset_id or "", doc.kb_doc_id or "")
    now = time.monotonic()
    with _known_lock:
        hit = _known.get(key)
    if hit is not None and hit[0] > now:
        return hit[1]
    ids = frozenset(i for i, _ in _images(kb, doc))
    with _known_lock:
        if len(_known) >= _KEEP_MAX:
            _known.clear()
        _known[key] = (now + _KEEP_SECONDS, ids)
    return ids


def open_image(kb: KbGateway, doc: Document, image_id: str) -> tuple[bytes, str]:
    """（图片字节, 类型）。先核这张图确实是这份文件的：不然拿着一份能看的文件的编号就能翻到别的文件的图。"""
    try:
        if image_id not in _image_ids(kb, doc):
            raise ApiError.rule("IMAGE_NOT_FOUND", "图片不存在")
        data, content_type = kb.fetch_image(image_id)
    except ApiError:
        raise
    except Exception as e:  # noqa: BLE001
        log.warning("取 %s 的图 %s 没成：%s", doc.id, image_id, e)
        raise ApiError.rule("IMAGE_NOT_FOUND", "图片不存在") from e
    if content_type.lower() not in IMAGE_TYPES:       # 不是图片的不往浏览器送
        content_type = "application/octet-stream"
    return data, content_type
