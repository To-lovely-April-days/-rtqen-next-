"""这几块（预览面板、导出、翻译、PPT 模板库）都要用的两个小帮手。"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import quote

from fastapi import Response
from sqlalchemy.orm import Session

from app.tools import base


@contextmanager
def releasing(db: Session) -> Iterator[None]:
    """里面调内网服务（沙箱、office、公司模型）时，等回话的工夫不占着数据库连接。

    ``app.tools.services`` 每次往外发请求前会叫 ``release_db()``，它认的是绑在当前线程上的会话。
    也就是说：进来之前写进会话的东西，到第一次往外发请求时就提交了。"""
    base.bind_db(db)
    try:
        yield
    finally:
        base.bind_db(None)


def download(data: bytes, media_type: str, file_name: str) -> Response:
    """当附件下载（文件名带中文也认）。"""
    return Response(data, media_type=media_type,
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(file_name, safe='')}"})
