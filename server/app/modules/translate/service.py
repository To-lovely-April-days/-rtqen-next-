"""翻译页的活（照搬老系统 TranslationService.cs）。

分段、分批、哨兵、术语对照、Word 回填都用工具那块现成的（``app.tools.translation``，助手的「整份翻译」也是它），
这里只管：文字翻译的双语对照、整份翻译的任务记录和下载、合同提示写进译文的页眉。
"""
from __future__ import annotations

import io
import logging
import uuid
from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.db import new_id
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.modules.documents.storage import get_storage
from app.modules.translate.models import TranslationTask
from app.modules.webpanel.common import releasing
from app.tools import services, translation
from app.tools.translation import Term

log = logging.getLogger("rtqen.translate")

PERM = "translate"
MAX_FILE = 30 * 1024 * 1024
MSG_DOWN = "翻译模型服务暂时不可用，请稍后重发——你的内容没有被丢弃，重发即可。"


def _direction(value: str | None) -> str:
    if value not in translation.DIRECTIONS:
        raise ApiError.rule("TRANSLATE_DIRECTION", "direction 须为 zh2en 或 en2zh")
    return value


def _hit(t: Term) -> dict[str, str]:
    return {"zh": t.zh, "en": t.en, "domain": t.domain or ""}


def _batch_chars(db: Session) -> int:
    return max(200, runtime_config.get_int(db, translation.CONFIG_BATCH_CHARS, 3000))


def _translator(db: Session, direction: str, hits: list[Term]) -> Callable[[list[str]], list[str]]:
    """译一批段落的函数（段数对不上时整批作为一段返回）。先把模型地址取好，译的时候不再碰数据库。"""
    ask = services.model_asker(db)
    return lambda batch: translation.translate_batch(lambda system, user: ask(system, user, 8000, 0.2, 300), batch, direction, hits)


def translate_text(db: Session, me: CurrentUser, text: str | None, direction: str | None, domain: str | None,
                   bilingual: bool) -> dict[str, Any]:
    if not text or not text.strip():
        raise ApiError.rule("TRANSLATE_EMPTY", "没有可翻译的内容")
    direction = _direction(direction)
    hits = translation.match_terms(text, direction, translation.approved_terms(db, me, domain or None))
    batches = translation.batch(translation.split_paragraphs(text), _batch_chars(db))
    translate = _translator(db, direction, hits)
    pairs: list[dict[str, str]] = []
    try:
        with releasing(db):
            for batch in batches:
                outputs = translate(batch)
                if len(outputs) == len(batch):
                    pairs += [{"source": s, "target": t} for s, t in zip(batch, outputs)]
                else:
                    # 段数对不上：这一批整批对整批。不能只算一段，否则后面每一段的对照都会错位
                    pairs.append({"source": "\n".join(batch), "target": outputs[0]})
    except services.ModelDown:
        raise ApiError.rule("TRANSLATE_UNAVAILABLE", MSG_DOWN) from None
    notice = translation.detect_contract(text)
    write_audit("translate.text", user=me, detail={"direction": direction, "chars": len(text), "terms": len(hits),
                                                   "contract": notice is not None})
    return {"translation": "\n".join(p["target"] for p in pairs), "pairs": pairs if bilingual else [],
            "termsApplied": [_hit(t) for t in hits], "contractNotice": notice}


def _all_text(data: bytes, batch_chars: int) -> str:
    """整份 Word 的可译文字：借回填那一遍来收（一段都不交回，文件不变）。"""
    seen: list[str] = []
    translation.translate_docx(data, lambda batch: seen.extend(batch) or [], batch_chars)
    return "\n".join(seen)


def stamp_header(data: bytes, notice: str) -> bytes:
    """把合同提示写进译文每一节的页眉（界面上说了「该提示已写入下载文件页眉」）。"""
    from docx import Document
    from docx.shared import Pt

    doc = Document(io.BytesIO(data))
    even = doc.settings.odd_and_even_pages_header_footer
    for i, section in enumerate(doc.sections):
        headers = [section.header]
        if section.different_first_page_header_footer:
            headers.append(section.first_page_header)
        if even:
            headers.append(section.even_page_header)
        for h in headers:
            if h.is_linked_to_previous and i > 0:
                continue                # 沿用上一节的，那里已经写了
            fresh = h.is_linked_to_previous
            h.is_linked_to_previous = False
            p = h.paragraphs[0] if fresh and h.paragraphs else h.add_paragraph()
            p.add_run(notice).font.size = Pt(8)
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def translate_file(db: Session, me: CurrentUser, file_name: str, data: bytes, direction: str | None,
                   domain: str | None) -> dict[str, Any]:
    direction = _direction(direction)
    if not file_name.lower().endswith(".docx"):
        raise ApiError.rule("TRANSLATE_FORMAT", "格式回填目前只支持 .docx；其他格式请粘贴文本翻译")
    if len(data) > MAX_FILE:
        raise ApiError.rule("TRANSLATE_TOO_LARGE", "文件超过 30 MB：先把里面的图片压缩一下")
    batch_chars = _batch_chars(db)
    try:
        # 术语命中在全文层面做一次，整篇共用同一份对照——同一设备全文译名一致
        full = _all_text(data, batch_chars)
        hits = translation.match_terms(full, direction, translation.approved_terms(db, me, domain or None))
        translate = _translator(db, direction, hits)
        with releasing(db):
            result = translation.translate_docx(data, translate, batch_chars)
    except translation.BadDocx as e:
        raise ApiError.rule("TRANSLATE_BAD_FILE", f"文件无法解析：{e}") from None
    except services.ModelDown:
        raise ApiError.rule("TRANSLATE_UNAVAILABLE", MSG_DOWN) from None

    output, unfillable = result.output, list(result.unfillable)
    notice = translation.detect_contract(full)
    if notice is not None:
        try:
            output = stamp_header(output, notice)
        except Exception:  # noqa: BLE001 有的文件结构怪，python-docx 打不开；译文照给，如实说
            log.warning("合同提示没写进页眉：%s", file_name, exc_info=True)
            unfillable.append("合同提示：没能写进这份文件的页眉，请自己注明机器译文须经人工复核")

    name = translation.output_name(file_name, direction)
    storage = get_storage()
    key, _, _ = storage.save(output, name)
    report = {"paragraphs": result.paragraphs, "translated": result.translated, "unfillable": unfillable}
    task = TranslationTask(id=new_id(), user_id=me.id, company_id=me.company_id, source_file_name=file_name, direction=direction,
                           term_domain=domain or None, output_file_key=key, report=report)
    try:
        db.add(task)
        db.commit()
    except Exception:
        db.rollback()
        storage.delete(key)
        raise
    write_audit("translate.file", user=me, target_type="translation_task", target_id=task.id,
                detail={"fileName": file_name, "direction": direction, "paragraphs": result.paragraphs,
                        "translated": result.translated, "unfillable": len(unfillable)})
    return {"taskId": task.id, "outputFileName": name, "report": report, "termsApplied": [_hit(t) for t in hits],
            "contractNotice": notice}


def open_output(db: Session, me: CurrentUser, task_id: uuid.UUID) -> tuple[bytes, str]:
    task = db.get(TranslationTask, task_id)
    if task is None:
        raise ApiError.rule("TASK_NOT_FOUND", "翻译任务不存在")
    # 自己译的可以下；同公司有翻译权限的也可以下（校对协作），跨公司不行
    if task.user_id != me.id and (task.company_id != me.company_id or not me.has(PERM)):
        write_audit("translate.download", "Denied", user=me, target_type="translation_task", target_id=task_id)
        raise ApiError.forbidden("FORBIDDEN", "你没有该翻译产物的下载权限。本次请求已被记录。")
    try:
        data = get_storage().read(task.output_file_key)
    except OSError:
        raise ApiError.not_found("FILE_MISSING", "译文文件已经不在了，请重新翻译") from None
    return data, translation.output_name(task.source_file_name, task.direction)
