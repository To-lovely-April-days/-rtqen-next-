"""把回答导出成 Word / PDF，老格式文件转 PDF 预览。登录即可用，只处理调用方自己提交的内容，都不存。"""
from __future__ import annotations

from pathlib import PurePath

import httpx
from fastapi import APIRouter, Depends, File, Response, UploadFile
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.db import get_db
from app.core.deps import CurrentUser, current_user
from app.core.errors import ApiError
from app.core.schemas import CamelModel
from app.modules.export import docx, text
from app.modules.webpanel.common import download
from app.tools import services

router = APIRouter(prefix="/api/export")

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PREVIEW_EXTS = {".doc", ".dot", ".wps", ".rtf", ".ppt", ".pps", ".xls", ".et"}
PREVIEW_MAX = 50 * 1024 * 1024


class ExportBody(CamelModel):
    title: str | None = None
    markdown: str | None = None
    sources: list[str] | None = None


class ConvertDown(Exception):
    """转换服务连不上、太久没回。"""


def to_pdf(db: Session, file_name: str, data: bytes, seconds: float) -> bytes | None:
    """office 容器（LibreOffice）转 PDF。它说转不了返回 None；连不上抛 ConvertDown。"""
    url = runtime_config.get_str(db, services.CONFIG_OFFICE_URL, "").strip() or services.DEFAULT_OFFICE_URL
    db.rollback()                       # 只读过；等转换时不占着数据库连接
    try:
        with httpx.Client(transport=services.http_transport, trust_env=False, timeout=httpx.Timeout(seconds, connect=8.0)) as client:
            resp = client.post(url, files={"file": (file_name, data, "application/octet-stream")})
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        raise ConvertDown from e
    return resp.content if resp.status_code < 300 and resp.content else None


@router.post("/docx")
def export_docx(body: ExportBody, me: CurrentUser = Depends(current_user)) -> Response:
    markdown = text.clean(body.markdown)
    title = text.file_title(body.title, markdown)
    data = docx.build(markdown, body.sources)
    write_audit("export.docx", user=me, detail={"title": title, "chars": len(body.markdown or "")})
    return download(data, DOCX, f"{title}.docx")


@router.post("/pdf")
def export_pdf(body: ExportBody, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> Response:
    """先按 Word 的样子排好，再转 PDF。"""
    markdown = text.clean(body.markdown)
    title = text.file_title(body.title, markdown)
    try:
        pdf = to_pdf(db, "export.docx", docx.build(markdown, body.sources), 60)
    except ConvertDown:
        pdf = None
    if pdf is None:
        raise ApiError(503, "PDF_UNAVAILABLE", "PDF 转换服务没连上，可以先导出 Word")
    write_audit("export.pdf", user=me, detail={"title": title, "chars": len(body.markdown or "")})
    return download(pdf, "application/pdf", f"{title}.pdf")


@router.post("/preview-pdf")
def preview_pdf(file: UploadFile | None = File(default=None), me: CurrentUser = Depends(current_user),
                db: Session = Depends(get_db)) -> Response:
    """预览老格式（Word 97–2003 的 .doc、.ppt、WPS、RTF）：浏览器里还原不了版式，网页把已经取到的原件交上来，
    转成 PDF 返回，只给预览窗口看。转不了返回 503，网页照旧给「下载原件」。"""
    data = file.file.read(PREVIEW_MAX + 1) if file is not None else b""
    if file is None or not data:
        raise ApiError(400, "NO_FILE", "没有收到文件")
    if len(data) > PREVIEW_MAX:
        raise ApiError(413, "TOO_LARGE", "文件超过 50 MB，请下载原件看")
    ext = PurePath(file.filename or "").suffix.lower()
    if ext not in PREVIEW_EXTS:
        ext = ".doc"                    # 名字不可靠时按最常见的老 Word 交给它认
    try:
        pdf = to_pdf(db, "preview" + ext, data, 150)
    except ConvertDown:
        raise ApiError(503, "PREVIEW_UNAVAILABLE", "预览转换服务没连上，请下载原件看") from None
    if pdf is None:
        raise ApiError(503, "PREVIEW_UNAVAILABLE", "这个文件转不出可预览的版式，请下载原件看")
    return Response(pdf, media_type="application/pdf")
