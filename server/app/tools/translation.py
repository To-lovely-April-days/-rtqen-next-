"""整份翻译 Word 文件（照搬老系统 TranslationService.cs / DocxTranslator.cs / TextSegmenter.cs）。

做法：把文件里的段落取出来，凑成一批一批（每批不超过 ``translate.batch_chars`` 个字）交给公司模型；
批内段落之间用单独一行哨兵 ``<<<SEG>>>`` 隔开，要求译文按同样的哨兵隔开、段数完全一致。
译出的段数和原文对不上的那一批不硬对齐：整批保留原文，并在报告里如实列出。

回填范围：正文、表格单元格、页眉页脚、脚注尾注、文本框（都是 w:p）。回填时第一个 w:t 承载全部译文并继承它的格式，
其余 w:t 清空；图片、换行、域这些原位保留。域代码、图表、SmartArt、批注不翻译，照实列在「没法回填」里。

已审定的术语：命中的术语以强制对照写进提示词，全文译名一致。术语由术语那一块给，认两种写法（先找到哪个用哪个）::

    app.modules.terms.api.approved(db, user, domain=None)      -> 一串术语，每条有 zh、en、domain
    app.modules.terms.service.approved_terms(db, domain=None)  -> 同上（那一块现在给的是这个）

那一块没装就不带术语对照。
"""
from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass, field
from typing import Any, Callable

from lxml import etree

SENTINEL = "<<<SEG>>>"
DIRECTIONS = ("zh2en", "en2zh")
CONFIG_BATCH_CHARS = "translate.batch_chars"
CONTRACT_MARKERS = ("甲方", "乙方", "违约责任", "本合同", "争议解决", "合同价款")
CONTRACT_NOTICE = "该文本疑似合同类内容：机器译文仅供参考，法律文本须经人工复核后方可对外使用。"

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_PART = re.compile(r"^word/(document|header\d*|footer\d*|footnotes|endnotes)\.xml$")
_SENTENCE_END = "。！？.;；"


class BadDocx(Exception):
    """不是能读的 Word 文件。"""


# ── 分段分批（TextSegmenter）─────────────────────────

def split_paragraphs(text: str) -> list[str]:
    return [line.strip() for line in text.replace("\r\n", "\n").split("\n") if line.strip()]


def _hard_split(para: str, max_chars: int) -> list[str]:
    if len(para) <= max_chars:
        return [para]
    out: list[str] = []
    start = 0
    while start < len(para):
        size = min(max_chars, len(para) - start)
        if start + size < len(para):
            # 回退到最近的句边界，避免拦腰截断
            window = para[start:start + size]
            cut = max(window.rfind(ch) for ch in _SENTENCE_END)
            if cut > max_chars // 2:
                size = cut + 1
        out.append(para[start:start + size].strip())
        start += size
    return out


def batch(paragraphs: list[str], max_chars: int) -> list[list[str]]:
    """把段落装批：每批总长不超 max_chars；超长单段按句号 / 换行硬切。"""
    max_chars = max(200, max_chars)
    batches: list[list[str]] = []
    current: list[str] = []
    size = 0
    for para in (piece for p in paragraphs for piece in _hard_split(p, max_chars)):
        if size > 0 and size + len(para) > max_chars:
            batches.append(current)
            current, size = [], 0
        current.append(para)
        size += len(para)
    if current:
        batches.append(current)
    return batches


# ── 术语、提示词 ─────────────────────────────────────

@dataclass
class Term:
    zh: str
    en: str
    domain: str | None = None


def approved_terms(db: Any, user: Any, domain: str | None = None) -> list[Term]:
    """已审定的术语。术语那一块没装返回空。"""
    rows: Any = None
    try:
        from app.modules.terms import api  # 那一块和这里是分头写的

        rows = api.approved(db, user, domain)
    except (ImportError, AttributeError):
        try:
            from app.modules.terms import service

            rows = service.approved_terms(db, domain)
        except (ImportError, AttributeError):
            return []
    out: list[Term] = []
    for t in rows or []:
        zh = t.get("zh") if isinstance(t, dict) else getattr(t, "zh", None)
        en = t.get("en") if isinstance(t, dict) else getattr(t, "en", None)
        dom = t.get("domain") if isinstance(t, dict) else getattr(t, "domain", None)
        if zh and en:
            out.append(Term(str(zh), str(en), str(dom) if dom else None))
    return out[:3000]


def match_terms(text: str, direction: str, terms: list[Term]) -> list[Term]:
    """命中术语：源语言那一边出现在原文里的已审定术语（最多 100 条）。"""
    low = text.lower()
    hit = [t for t in terms
           if (len(t.zh) >= 2 and t.zh in text if direction == "zh2en" else len(t.en) >= 2 and t.en.lower() in low)]
    return hit[:100]


def system_prompt(direction: str, terms: list[Term]) -> str:
    target = "英文" if direction == "zh2en" else "中文"
    lines = [f"你是专业的实验仪器工程翻译。把用户消息中的段落逐段翻译为{target}。规则：",
             f"1. 只输出译文。段落之间用单独一行 {SENTINEL} 分隔，输出段数必须与输入段数完全一致。",
             "2. 不解释、不添加内容、不合并段落。"]
    if terms:
        # 命中术语以强制对照写入提示词：同一设备或工艺全文译名一致
        lines += ["3. [术语对照] 中的术语必须严格按给定译法翻译，全文一致：", "[术语对照]"]
        lines += [f"{t.zh} => {t.en}" if direction == "zh2en" else f"{t.en} => {t.zh}" for t in terms]
    return "".join(x + "\n" for x in lines)


def translate_batch(ask: Callable[[str, str], str], paragraphs: list[str], direction: str, terms: list[Term]) -> list[str]:
    """译一批。段数不一致时不硬对齐：整批作为一段返回，调用的地方（回填）会把这一批标成没回填。"""
    output = ask(system_prompt(direction, terms), f"\n{SENTINEL}\n".join(paragraphs))
    parts = [p.strip() for p in output.split(SENTINEL)]
    parts = [p for p in parts if p]
    return parts if len(parts) == len(paragraphs) else [output.strip()]


def detect_contract(text: str) -> str | None:
    return CONTRACT_NOTICE if sum(1 for m in CONTRACT_MARKERS if m in text) >= 2 else None


# ── Word 文件回填（DocxTranslator）──────────────────

@dataclass
class DocxResult:
    output: bytes
    paragraphs: int
    translated: int
    unfillable: list[str] = field(default_factory=list)
    sample: str = ""            # 原文的开头一段（认是不是合同用）


def _in_fallback(el: Any) -> bool:
    """mc:Fallback 是 Choice 的降级副本，翻译它会把同一个文本框译两遍。"""
    p = el.getparent()
    while p is not None:
        if isinstance(p.tag, str) and etree.QName(p).localname == "Fallback":
            return True
        p = p.getparent()
    return False


def _texts(p: Any) -> list[Any]:
    return [t for t in p.iter(f"{{{_W}}}t") if not _in_fallback(t)]


def translate_docx(data: bytes, translate: Callable[[list[str]], list[str]], batch_chars: int) -> DocxResult:
    """把一份 .docx 的段落译掉、回填原位。``translate(一批原文) -> 一批译文``（段数对不上就整批保留原文）。"""
    try:
        zin = zipfile.ZipFile(io.BytesIO(data))
        names = zin.namelist()
    except (zipfile.BadZipFile, OSError, ValueError) as e:
        raise BadDocx("不是有效的 Word 文档（打不开）") from e
    if "word/document.xml" not in names:
        raise BadDocx("不是有效的 Word 文档（缺少主文档部件）")
    roots: dict[str, Any] = {}
    try:
        for name in names:
            if _PART.match(name):
                roots[name] = etree.fromstring(zin.read(name))
    except etree.XMLSyntaxError as e:
        raise BadDocx("不是有效的 Word 文档（内容读不了）") from e

    # 收集可译段落
    targets: list[tuple[Any, str]] = []
    for name in sorted(roots, key=lambda n: (n != "word/document.xml", n)):
        for p in roots[name].iter(f"{{{_W}}}p"):
            if _in_fallback(p):
                continue
            text = "".join(t.text or "" for t in _texts(p))
            if text.strip():
                targets.append((p, text))

    # 分批翻译：批内段数与译出段数必须一致，不一致的批整批标记失败、原样保留
    translations: list[str | None] = [None] * len(targets)
    pending: list[int] = []
    size = 0
    sample: list[str] = []
    sampled = 0

    def flush() -> None:
        nonlocal pending, size, sampled
        if not pending:
            return
        sources = [targets[i][1] for i in pending]
        if sampled < 8000:
            sample.extend(sources)
            sampled += sum(len(s) + 1 for s in sources)
        outputs = translate(sources)
        if len(outputs) == len(sources):
            for k, i in enumerate(pending):
                translations[i] = outputs[k]
        pending, size = [], 0

    for i, (_, text) in enumerate(targets):
        if size > 0 and size + len(text) > batch_chars:
            flush()
        pending.append(i)
        size += len(text)
    flush()

    # 回填：首个 w:t 承载全部译文并继承其 run 格式，其余 w:t 清空。非文本 run（图片、换行、域）原位保留
    translated = 0
    for i, (p, _) in enumerate(targets):
        value = translations[i]
        if value is None:
            continue
        texts = _texts(p)
        if not texts:
            continue
        texts[0].text = value
        texts[0].set(_XML_SPACE, "preserve")
        for t in texts[1:]:
            t.text = ""
        translated += 1

    # 没法回填的，如实列出
    unfillable: list[str] = []
    fields = sum(len(list(r.iter(f"{{{_W}}}fldSimple"))) + len(list(r.iter(f"{{{_W}}}instrText"))) for r in roots.values())
    if fields > 0:
        unfillable.append(f"域代码（页码/交叉引用等）× {fields}：保留原样未翻译")
    charts = sum(1 for n in names if re.match(r"^word/charts/chart\d*\.xml$", n))
    if charts > 0:
        unfillable.append(f"图表 × {charts}：图表内文字未翻译")
    diagrams = sum(1 for n in names if re.match(r"^word/diagrams/data\d*\.xml$", n))
    if diagrams > 0:
        unfillable.append(f"SmartArt × {diagrams}：图形内文字未翻译")
    if "word/comments.xml" in names:
        unfillable.append("批注：未翻译（批注是审阅痕迹，不属正文）")
    failed = sum(1 for t in translations if t is None)
    if failed > 0:
        unfillable.append(f"段落 × {failed}：译出段数与原文不对应，保留原文")

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            if item.filename in roots:
                body = etree.tostring(roots[item.filename], xml_declaration=True, encoding="UTF-8", standalone=True)
            else:
                body = zin.read(item.filename)
            zout.writestr(item, body)
    zin.close()
    return DocxResult(out.getvalue(), len(targets), translated, unfillable, "\n".join(sample)[:8000])


def output_name(file_name: str, direction: str) -> str:
    stem = file_name.rsplit(".", 1)[0] if "." in file_name else file_name
    return stem + (".en" if direction == "zh2en" else ".zh") + ".docx"
