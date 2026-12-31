"""翻译页的接口。整组都要「翻译」权限。"""
from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Response, UploadFile
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.deps import CurrentUser, require_permission
from app.core.errors import ApiError
from app.core.schemas import CamelModel
from app.modules.translate import service
from app.modules.webpanel.common import download

router = APIRouter(prefix="/api/translate")
_me = require_permission(service.PERM)


class TextBody(CamelModel):
    text: str | None = None
    direction: str | None = None
    term_domain: str | None = None
    bilingual: bool = False


@router.post("")
def translate_text(body: TextBody, me: CurrentUser = Depends(_me), db: Session = Depends(get_db)) -> dict[str, Any]:
    """文字翻译：带上已审定的术语，分批译，可要双语对照；像合同的给提示。"""
    return service.translate_text(db, me, body.text, body.direction, body.term_domain, body.bilingual)


@router.post("/file")
def translate_file(file: UploadFile | None = File(default=None), direction: str = Form(default=""),
                   termDomain: str | None = Form(default=None),  # noqa: N803 表单字段名
                   me: CurrentUser = Depends(_me), db: Session = Depends(get_db)) -> dict[str, Any]:
    """整份 Word 翻译，保留版式。返回任务号、回填报告、命中的术语；文件按任务号下载。"""
    if file is None:
        raise ApiError.rule("NO_FILE", "没有收到文件")
    data = file.file.read(service.MAX_FILE + 1)
    return service.translate_file(db, me, file.filename or "", data, direction, termDomain)


@router.get("/files/{task_id:uuid}")
def download_file(task_id: uuid.UUID, me: CurrentUser = Depends(_me), db: Session = Depends(get_db)) -> Response:
    data, name = service.open_output(db, me, task_id)
    return download(data, "application/vnd.openxmlformats-officedocument.wordprocessingml.document", name)
