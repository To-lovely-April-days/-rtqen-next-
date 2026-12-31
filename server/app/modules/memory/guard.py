"""记忆写入前的检查（照老系统 MemoryGuard）：不存联系方式、证件号、银行卡、口令这类敏感内容；长度有上限。
只看文字形态（通用规则），不针对任何业务内容。"""
from __future__ import annotations

import re

KINDS = ("偏好", "工作", "客户")

_SENSITIVE: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "手机号"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "邮箱"),
    (re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"), "身份证号"),
    (re.compile(r"(?<!\d)\d{16,19}(?!\d)"), "银行卡号"),
    (re.compile(r"(密码|口令|password|passwd|pwd)\s*[:：是为=]", re.I), "口令"),
    (re.compile(r"(?<!\d)0\d{2,3}-?\d{7,8}(?!\d)"), "电话号码"),
)


def reject(text: str | None) -> str | None:
    """不能存就返回原因，能存返回 None。"""
    t = (text or "").strip()
    if len(t) < 2:
        return "内容太短"
    if len(t) > 200:
        return "一条记忆不超过 200 字，请拆成几条或精简"
    for pattern, why in _SENSITIVE:
        if pattern.search(t):
            return f"含有{why}，这类敏感信息不记"
    return None


def normalize_kind(kind: str | None) -> str:
    k = (kind or "").strip()
    return k if k in KINDS else "偏好"
