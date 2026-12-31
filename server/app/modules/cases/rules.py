"""故障案例的纯逻辑：固定格式的正文（老系统 CaseRenderer）和提交总部前的敏感信息检测（老系统 SensitiveScanner）。

- ``render``：一条案例按固定格式写成一段文字。同样的内容任何时候写出来都一样，改了案例重写一遍就能原样换掉知识库里那份。
- ``scan``：按客户名单、项目编号样式、电话和邮箱的样子扫全部文字栏。只认名单和样子，不懂意思，
  所以总部审核的人还得自己再看一遍。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Mapping

# ── 固定格式的正文 ───────────────────────────────────────


def _blank(s: str | None) -> bool:
    return s is None or not s.strip()


def render(case_no: str, device_model: str, alarm_code: str | None, phenomenon: str, cause_analysis: str,
           steps: str, spare_parts: str | None, result: str, extra: Mapping[str, str] | None = None) -> str:
    """一条案例写成一段文字（放进知识库的就是它）。没填的可选栏不写标签。"""
    out = f"【故障案例 {case_no}】设备型号：{device_model}"
    if not _blank(alarm_code):
        out += f"　报警代码：{alarm_code}"
    out += "\n"
    out += f"故障现象：{phenomenon.strip()}\n"
    out += f"原因判断：{cause_analysis.strip()}\n"
    out += f"处理步骤：{steps.strip()}\n"
    if not _blank(spare_parts):
        out += f"所用备件：{(spare_parts or '').strip()}\n"
    out += f"处理结果：{result.strip()}"
    if extra:
        out += "\n"
        for k in sorted(extra):
            v = extra[k]
            if not _blank(v):
                out += f"{k}：{str(v).strip()}\n"
    return out.rstrip()


# ── 敏感信息检测 ─────────────────────────────────────────

@dataclass(frozen=True)
class Hit:
    field: str      # 哪一栏
    kind: str       # 客户名称 / 项目编号 / 电话 / 邮箱
    match: str      # 命中的那几个字

    def to_json(self) -> dict[str, str]:
        return {"field": self.field, "kind": self.kind, "match": self.match}


_MOBILE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_LANDLINE = re.compile(r"(?<!\d)0\d{2,3}-\d{7,8}(?!\d)")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

# 配置的项目编号样式最长认这么多字：太长的多半是写坏了的，免得一条正则把检测拖死
_MAX_PATTERN = 200


def scan(fields: Mapping[str, str | None], customer_names: Iterable[str], project_no_pattern: str | None) -> list[Hit]:
    """扫全部文字栏，返回命中的（同一栏同一种同样的字只算一次，按出现的先后）。

    配置的项目编号样式写错了不影响别的三种照扫。
    """
    project_no: re.Pattern[str] | None = None
    if project_no_pattern and project_no_pattern.strip() and len(project_no_pattern) <= _MAX_PATTERN:
        try:
            project_no = re.compile(project_no_pattern, re.IGNORECASE)
        except re.error:
            project_no = None
    names = [n for n in customer_names if n and len(n) >= 2]

    hits: list[Hit] = []
    for field, raw in fields.items():
        if raw is None or not raw.strip():
            continue
        text = raw
        for name in names:
            if name in text:
                hits.append(Hit(field, "客户名称", name))
        if project_no is not None:
            for m in project_no.finditer(text):
                if m.group(0):
                    hits.append(Hit(field, "项目编号", m.group(0)))
        for m in _MOBILE.finditer(text):
            hits.append(Hit(field, "电话", m.group(0)))
        for m in _LANDLINE.finditer(text):
            hits.append(Hit(field, "电话", m.group(0)))
        for m in _EMAIL.finditer(text):
            hits.append(Hit(field, "邮箱", m.group(0)))
    return list(dict.fromkeys(hits))
