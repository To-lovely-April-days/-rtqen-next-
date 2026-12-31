"""技能文件（开放标准 Agent Skills 的 SKILL.md，也是 goose 认的格式）：读、写、导入前的检查。照老系统 SkillFiles。

SKILL.md = 开头 --- 包着的几行元数据 + 下面的 Markdown 正文。goose 只认 ``name`` 和 ``description``；
我们自己的字段（title、category、status、source、menu）按标准放在 ``metadata`` 下面缩进着写。
老系统那种把它们平铺在最外层的写法也照样读得出来。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

# 回答组件里带下划线的名字（show_block 的 kind 和里面的字段名），正文里提到它们不算未知工具
KNOWN_WORDS = ("fault_tree", "risk_matrix", "signal_to", "drawing_no", "full_text_only", "file_name",
               "op_t", "op_p", "design_t", "design_p", "pipe_od", "vessel_od", "shaft_d", "blade_d", "hole_dia")

# 允许导入的许可证（可商用、可修改）。没声明的不让导入
OPEN_LICENSES = ("apache-2.0", "apache 2.0", "mit", "bsd-2-clause", "bsd-3-clause", "isc", "cc-by-4.0", "cc0-1.0",
                 "mpl-2.0", "unlicense")

# 正文上限（字）：技能每用一次全文都进上下文，越短越好（老系统 2026-12-30 定的 6000）
MAX_BODY = 6000

# goose 自带的工具（不带 steward__ 前缀），技能里可以提
GOOSE_TOOLS = ("load_skill",)
# goose 里我们的工具入口叫这个名字（新建会话时登记的），工具全名是 steward__<名字>
PREFIX = "steward__"

_FRONT = re.compile(r"^---\s*\n(.*?)\n---\s*(\n|$)", re.S)
_KV = re.compile(r"^([A-Za-z_][\w-]*)\s*:\s*(.*)$")


@dataclass
class Parsed:
    name: str
    description: str
    license: str | None
    body: str
    meta: dict[str, str] = field(default_factory=dict)      # 最外层的和 metadata 里的都在这（键不分大小写，存小写）


def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
        try:
            return str(json.loads(v))
        except ValueError:
            pass
    return v.strip("\"'")


def parse(text: str | None) -> Parsed:
    t = (text or "").replace("\r\n", "\n").lstrip("\ufeff")
    meta: dict[str, str] = {}
    body = t
    m = _FRONT.match(t)
    if m:
        body = t[m.end():]
        key: str | None = None
        block: list[str] = []
        nested = False               # 正在读 metadata: 下面缩进的那几行

        def flush() -> None:
            if key is not None and not (nested and key == "metadata"):
                meta[key.lower()] = _unquote(" ".join(block).strip())

        for line in m.group(1).split("\n"):
            kv = _KV.match(line.strip()) if line[:1] in (" ", "\t") else _KV.match(line)
            indented = line[:1] in (" ", "\t")
            if kv and not indented:
                flush()
                key, v = kv.group(1), kv.group(2).strip()
                nested = key.lower() == "metadata" and v == ""
                block = [] if v in ("|", ">", "|-", ">-", "") else [v]
            elif indented and nested and kv:
                meta.setdefault(kv.group(1).lower(), _unquote(kv.group(2)))
            elif key is not None and line.strip():
                block.append(line.strip())
        flush()
    lic = meta.get("license") or None
    return Parsed(meta.get("name", ""), meta.get("description", ""), lic if lic and lic.strip() else None,
                  body.strip(), meta)


def _yaml(s: str) -> str:
    return json.dumps(" ".join((s or "").split()), ensure_ascii=False)


def write(code: str, description: str, body: str, license: str | None = None, **metadata: str | None) -> str:
    """写成 SKILL.md。``metadata`` 里给了值的（title、category、status、source、menu）放进 metadata 下面。"""
    lines = ["---", f"name: {code}", "description: " + (description or "").replace("\n", " ").strip()]
    if license and license.strip():
        lines.append(f"license: {license.strip()}")
    extra = {k: v for k, v in metadata.items() if v}
    if extra:
        lines.append("metadata:")
        lines += [f"  {k}: {_yaml(str(v))}" for k, v in extra.items()]
    lines.append("---")
    return "\n".join(lines) + "\n\n" + (body or "").strip() + "\n"


def for_goose(code: str, description: str, body: str) -> str:
    """交给 goose 的那份：description 写成带引号的一行（里面有冒号、井号也不会被 YAML 读歪）。"""
    return f"---\nname: {code}\ndescription: {_yaml(description)}\n---\n\n{(body or '').strip()}\n"


def license_ok(license: str | None) -> bool:
    if not license or not license.strip():
        return False
    low = license.strip().lower()
    return any(x in low for x in OPEN_LICENSES)


_FENCE = re.compile(r"```.*?```", re.S)
_SNAKE = re.compile(r"(?<![\w./-])([a-z]+(?:_[a-z]+)+)(?![\w./-])")
_STEWARD = re.compile(r"(?<![\w./-])" + PREFIX + r"([a-z][a-z0-9_]*)")
_FOREIGN = re.compile(r"`(bash|python|web_fetch|websearch|read|write|edit|grep|glob)`")


def unknown_tools(body: str | None, known: set[str] | frozenset[str] | None = None) -> list[str]:
    """正文里像工具名、但助手现在没有的词。``known`` 是现在有的工具（不带前缀的名字）；不给就取后端登记的。

    - ``steward__xxx``：xxx 不在现有工具里就算（这个工具还没搬过来，或者名字写错了）；
    - 小写加下划线的词、`bash` / `python` 这类别的平台的工具名：不是现有工具就算。代码块里的不看。"""
    if known is None:
        known = known_tools()
    text = _FENCE.sub("", body or "")
    found: list[str] = []
    for m in _STEWARD.finditer(text):
        if m.group(1) not in known:
            found.append(PREFIX + m.group(1))
    text = _STEWARD.sub("", text)
    for m in _SNAKE.finditer(text):
        w = m.group(1)
        if w not in known and w not in KNOWN_WORDS and w not in GOOSE_TOOLS:
            found.append(w)
    found += [m.group(1) for m in _FOREIGN.finditer(text)]
    return list(dict.fromkeys(found))


def known_tools() -> frozenset[str]:
    """后端现在登记了的工具（不带前缀）。工具那块没装上就是空的。"""
    try:
        from app.tools import base
    except Exception:  # noqa: BLE001
        return frozenset()
    return frozenset(base.TOOLS)


def normalize_code(s: str | None) -> str:
    """代号：小写字母、数字、连字符（Agent Skills 的 name 规则，goose 也按这个查），最长 64。"""
    c = re.sub(r"[^a-z0-9-]+", "-", (s or "").strip().lower()).strip("-")
    c = re.sub(r"-{2,}", "-", c)
    return c[:64].strip("-") if len(c) > 64 else c


def length(body: str | None) -> int:
    """字数（去掉空白）。"""
    return len(re.sub(r"\s+", "", body or ""))
