"""哪些文件值得送去读（照搬老系统 FileFormats.cs）。

三维图、CAD、压缩包、视频这类读不出文字，送去必然失败还占着队列，这些只存档，不算失败。
"""
from __future__ import annotations

import os

_READABLE = {
    ".pdf", ".txt", ".md", ".csv", ".html", ".htm", ".json", ".xml", ".log",
    ".docx", ".docm", ".dotx", ".dotm", ".xlsx", ".xlsm", ".xltx", ".xltm", ".pptx", ".pptm", ".potx", ".potm",
    # 老版 Office / WPS：另存一下就能读，留在「没成功」里提示怎么办，不归到只存档
    ".doc", ".xls", ".ppt", ".rtf", ".wps", ".et", ".dps", ".odt",
    ".png", ".jpg", ".jpeg", ".jp2", ".webp", ".gif", ".bmp", ".tif", ".tiff",
}
_OFFICE_XML = {".docx", ".docm", ".dotx", ".dotm", ".xlsx", ".xlsm", ".xltx", ".xltm", ".pptx", ".pptm", ".potx", ".potm"}

# 知识库（RAGFlow）不收，或者收了读出来是乱码的
_SAVE_AS = {".wps": ".docx", ".odt": ".docx", ".rtf": ".docx", ".et": ".xlsx", ".dps": ".pptx", ".jp2": ".png"}

_ENCRYPTED_HEAD = bytes([0x00, 0x00, 0x5B, 0x00, 0xE5, 0x8B, 0x87, 0x65])   # 公司加密软件留下的开头
_OLE_HEAD = bytes([0xD0, 0xCF, 0x11, 0xE0])


def _ext(file_name: str) -> str:
    return os.path.splitext(file_name or "")[1].lower()


def can_read(file_name: str) -> bool:
    """这种格式有没有可能读出内容。没有扩展名的照旧送去试。"""
    ext = _ext(file_name)
    return ext == "" or ext in _READABLE


def head_problem(file_name: str, head: bytes) -> str | None:
    """看文件开头，判断内容和扩展名对不对得上。正常返回 None，不对返回给人看的原因。

    先挡掉知识库不收的格式。开头只查 PDF 和新版 Office：这两类开头固定，对不上就一定读不了。要在送去知识库之前查，
    不然加过密的文件在那边只会得到一句看不懂的报错。
    """
    ext = _ext(file_name)
    if ext in _SAVE_AS:
        return f"{ext} 这种格式知识库读不了：请另存为 {_SAVE_AS[ext]}，再重新上传"
    pdf = ext == ".pdf"
    if not pdf and ext not in _OFFICE_XML:
        return None
    if len(head) == 0:
        return "文件是空的（0 字节），请重新上传"
    # PDF 的标记前面允许有少量别的内容；新版 Office 本质是 zip，开头是 PK
    if (b"%PDF" in head) if pdf else head.startswith(b"PK"):
        return None
    if head.startswith(_ENCRYPTED_HEAD):
        return "文件被加密软件加过密，系统读不了：请先解密，再重新上传"
    if not pdf and head.startswith(_OLE_HEAD):
        return "文件加了打开密码，或者其实是老版 Office 格式：用 Office/WPS 打开，去掉密码，另存为 .docx/.xlsx/.pptx 后重新上传"
    hex_head = head[:8].hex().upper()
    kind = " PDF" if pdf else " Office 文件"
    return (f"文件内容不是正常的{kind}：可能被加密软件加过密，或者没有完整下载。"
            f"请在能正常打开它的电脑上解密或另存后重新上传（文件开头 {hex_head}）")
