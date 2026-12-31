"""做 PPT 的规矩和干活的过程（照搬老系统 PptPages.cs / PptDesign.cs / PptDesignService.cs / PptTemplateService.cs 里做文件的那部分）。

三种做法：
- 「自由设计」（默认）：模型把每一页画成 SVG，沙箱里检查（htslides + PPT Master）、照报错改、转成可编辑的 PPT；
  标题、页脚、页码由沙箱统一画。做不成就整份退回同一配色的自带主题。
- 自带主题（RTQEN 靛蓝 / 深海蓝 / 石墨橙）：沙箱里的 htdeck 按内容用代码排版，几秒钟做完。
- 外来的模板文件：放在 ``ppt.template_dir`` 指的目录里、在 templates.json 里登记过的，沙箱里的 htppt 套上去。
  管理员上传的、停用的由模板库那块（``app/modules/ppt_templates``）管：它启动时把清单登记进来（``register_templates``），以它的为准。
"""
from __future__ import annotations

import json
import logging
import queue
import re
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.core import runtime_config
from app.tools import services
from app.tools.base import release_db

log = logging.getLogger("rtqen.tools")

# ── 每页内容的检查（PptPages）────────────────────────

TYPES = ("cover", "section", "toc", "list", "items", "num", "table", "img", "end")
MAX_PAGES = 30
TYPE_LABELS = {"cover": "封面", "section": "过渡页", "toc": "目录", "list": "要点", "items": "几栏",
               "num": "大数字", "table": "表格", "img": "图文", "end": "结尾"}


def _text(v: Any) -> str:
    if v is None or isinstance(v, (dict, list)):
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def _clip(v: Any, limit: int) -> str:
    t = _text(v).strip()
    return t[:limit]


def validate(pages_in: Any) -> tuple[list[dict[str, Any]] | None, list[str]]:
    """查每页内容；有问题返回要模型改的话（列出来），没问题给出整理好的一份（多余字段去掉、太长的截断）。"""
    if not isinstance(pages_in, list) or not pages_in:
        return None, ["pages 要是一个数组，每页一项（至少一页）。"]
    errors: list[str] = []
    if len(pages_in) > MAX_PAGES:
        errors.append(f"一份最多 {MAX_PAGES} 页，现在 {len(pages_in)} 页：合并或删减。")
    out: list[dict[str, Any]] = []
    for n, o in enumerate(pages_in, start=1):
        if not isinstance(o, dict):
            errors.append(f"第 {n} 页不是对象。")
            continue
        kind = _text(o.get("type")).strip().lower()
        if kind in ("two", "cols", "columns"):
            kind = "items"
        if kind == "agenda":
            kind = "toc"
        if kind in ("numbers", "kpi"):
            kind = "num"
        if kind not in TYPES:
            errors.append(f"第 {n} 页 type「{kind}」不认识，只能是 {' / '.join(TYPES)}。")
            continue
        p: dict[str, Any] = {"type": kind}
        title = _clip(o.get("title"), 40)
        if not title and kind != "end":
            errors.append(f"第 {n} 页（{TYPE_LABELS[kind]}）没写 title。")
        p["title"] = title
        if _text(o.get("subtitle")):
            p["subtitle"] = _clip(o.get("subtitle"), 80)
        if kind in ("list", "img"):
            raw = o.get("bullets") if isinstance(o.get("bullets"), list) else []
            bullets = [b for b in (_clip(x, 80) for x in raw) if b]
            if not bullets and _text(o.get("text")):
                bullets.append(_clip(o.get("text"), 200))
            if not bullets and kind == "list":
                errors.append(f"第 {n} 页（要点）没有 bullets。")
            if len(bullets) > 7:
                errors.append(f"第 {n} 页要点 {len(bullets)} 条太多：一页最多 7 条，拆成两页。")
            p["bullets"] = bullets[:7]
            if kind == "img" and _text(o.get("image")):
                p["image"] = _clip(o.get("image"), 200)
        elif kind in ("items", "toc"):
            items: list[dict[str, str]] = []
            for it in o.get("items") if isinstance(o.get("items"), list) else []:
                if isinstance(it, dict):
                    items.append({"title": _clip(it.get("title"), 24), "text": _clip(it.get("text"), 90)})
                elif _text(it):
                    items.append({"title": _clip(it, 24), "text": ""})
            most = 8 if kind == "toc" else 6
            if not items:
                errors.append(f"第 {n} 页（{TYPE_LABELS[kind]}）没有 items。")
            elif len(items) > most:
                errors.append(f"第 {n} 页 {len(items)} 栏太多：最多 {most} 栏，拆页。")
            p["items"] = items
        elif kind == "num":
            nums: list[dict[str, str]] = []
            for it in o.get("numbers") if isinstance(o.get("numbers"), list) else []:
                if isinstance(it, dict) and _text(it.get("value")):
                    nums.append({"value": _clip(it.get("value"), 14), "label": _clip(it.get("label"), 30)})
            if not nums:
                errors.append(f"第 {n} 页（大数字）没有 numbers（每个写 value 和 label）。")
            elif len(nums) > 6:
                errors.append(f"第 {n} 页数字 {len(nums)} 个太多：最多 6 个。")
            p["numbers"] = nums
        elif kind == "table":
            rows: list[list[str]] = []
            for r in o.get("rows") if isinstance(o.get("rows"), list) else []:
                if isinstance(r, list) and r:
                    rows.append([_clip(c, 40) for c in r[:6]])
            if len(rows) < 2:
                errors.append(f"第 {n} 页（表格）rows 至少两行（第一行是表头）。")
            elif len(rows) > 12:
                errors.append(f"第 {n} 页表格 {len(rows)} 行太多：最多 12 行，拆页。")
            p["rows"] = rows
        out.append(p)
    return (None, errors) if errors else (out, errors)


_BAD_NAME = set("\\/:*?\"<>|'`$")


def safe_file_name(name: str | None, fallback: str) -> str:
    n = (name or "").strip()
    if n.lower().endswith(".pptx"):
        n = n[:-5]
    s = "".join(ch for ch in n if ch.isprintable() and ch not in _BAD_NAME and ord(ch) >= 32).strip().strip(".").strip()
    if not s:
        s = fallback
    return s[:60] + ".pptx"


def template_report(report: Any, template_name: str, credit: bool) -> tuple[str, list[str]]:
    """沙箱套模板的报告 → 给模型的话：哪些页换了页面类型、缩了字号、放不下要拆页。"""
    r = report if isinstance(report, dict) else {}

    def strs(k: str) -> list[str]:
        return [str(x) for x in (r.get(k) or []) if isinstance(x, str) and x] if isinstance(r.get(k), list) else []

    slides = r.get("slides") if isinstance(r.get("slides"), int) else 0
    fallback, shrunk, overflow = strs("fallback"), strs("shrunk"), strs("overflow")
    cleared = r.get("cleared") if isinstance(r.get("cleared"), int) else 0
    photos = r.get("photos") is True
    checks = [f"{slides} 页", "没有字超出框" if not overflow else f"{len(overflow)} 处放不下"]
    if cleared > 0:
        checks.append("模板原文都换掉了")
    if shrunk:
        checks.append(f"{len(shrunk)} 处缩了字号")
    text: list[str] = []
    if overflow:
        text.append("有放不下的地方（用户看得到）：")
        text += ["- " + o for o in overflow[:8]]
        text.append("把这些页拆开或删减后再调一次 make_ppt（file_name 写同一个，新的一份会换掉这一份）；实在放不下就在回答里说明。")
    if fallback:
        text.append(f"模板「{template_name}」里有些页面类型没有，换成了相近的：")
        text += ["- " + f for f in fallback[:6]]
    if shrunk:
        text.append(f"有 {len(shrunk)} 处字偏多，已自动缩小字号。")
    if credit:
        text.append("模板许可要求署名：最后一页右下角已加一行模板署名，不要删。"
                    + ("用了模板自带的照片，已附上模板的致谢页（照片有各自的许可）。" if photos else ""))
    return "".join(t + "\n" for t in text), checks


# ── 模板 ─────────────────────────────────────────────

CONFIG_TEMPLATE_DIR = "ppt.template_dir"
DEFAULT_TEMPLATE_DIR = "/app/ppt-templates"
THEME_PREFIX = "ht-"
DESIGN_NAME = "自由设计"
DESIGN_TAGS = "推荐,逐页设计,带图示"
THEMES = (("indigo", "RTQEN 靛蓝", "推荐,商务,科技"), ("navy", "深海蓝", "推荐,工业,科技,深色"), ("graphite", "石墨橙", "推荐,简约"))


@dataclass
class Template:
    id: str
    name: str
    tags: str
    kind: str                       # design 自由设计 / theme 自带主题 / file 外来的模板文件
    theme: str | None = None        # 自带主题的代号
    path: str | None = None         # 模板文件
    license: str = "公司自有"
    credit: str | None = None
    source: str = ""


def _tid(slug: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "rtqen-ppt-template:" + slug))


_source: Callable[[Session], list[Template]] | None = None


def register_templates(fn: Callable[[Session], list[Template]] | None) -> None:
    """模板库那块把「现在能用的模板」登记进来（带上传的、去掉停用的）；给 None 就是取消。"""
    global _source
    _source = fn


def templates(db: Session) -> list[Template]:
    """现在能用的模板：自由设计排第一，然后三套自带主题，再是目录里登记过、文件在的外来模板。模板库登记了清单就用它的。"""
    if _source is not None:
        return _source(db)
    out = [Template(_tid(THEME_PREFIX + "design"), DESIGN_NAME, DESIGN_TAGS, "design")]
    out += [Template(_tid(THEME_PREFIX + code), name, tags, "theme", theme=code) for code, name, tags in THEMES]
    folder = Path(runtime_config.get_str(db, CONFIG_TEMPLATE_DIR, DEFAULT_TEMPLATE_DIR).strip() or DEFAULT_TEMPLATE_DIR)
    try:
        listed = json.loads((folder / "templates.json").read_text(encoding="utf-8")).get("templates") or []
    except (OSError, ValueError, AttributeError):
        listed = []
    for t in listed:
        if not isinstance(t, dict) or not t.get("id") or not t.get("file"):
            continue
        path = folder / Path(str(t["file"])).name
        if not path.is_file():
            continue
        tags = ",".join(str(x) for x in t.get("tags") or []) if isinstance(t.get("tags"), list) else ""
        out.append(Template(_tid(str(t["id"])), str(t.get("name") or t["id"]), tags, "file", path=str(path),
                            license=str(t.get("license") or ""), credit=str(t.get("credit") or "") or None,
                            source=str(t.get("source") or "")))
    return out


def pick_template(all_: list[Template], wanted: str | None, chosen: str | None) -> Template | None:
    """挑模板：模型点名的（编号或名字）→ 用户在输入框选的 → 没有就用第一套带「推荐」、再「商务」标签的。"""
    if not all_:
        return None

    def find(pred: Callable[[Template], bool]) -> Template | None:
        return next((t for t in all_ if pred(t)), None)

    w = (wanted or "").strip().strip("「」\"")
    hit: Template | None = None
    if w:
        hit = (find(lambda t: t.id.lower() == w.lower()) or find(lambda t: t.name == w)
               or find(lambda t: w in t.name or t.name in w) or find(lambda t: w in t.tags.split(",")))
    if hit is None and chosen:
        hit = find(lambda t: t.id.lower() == str(chosen).lower())
    if hit is None:
        hit = find(lambda t: "推荐" in t.tags.split(",")) or find(lambda t: "商务" in t.tags.split(","))
    return hit or all_[0]


# ── 自由设计：配色和给模型的话（PptDesign）───────────

MAX_FIX_ROUNDS = 2          # 一页最多照报错改几轮；还不过就用固定版式（内容不丢）
PARALLEL = 4                # 一份 PPT 同时画几页
MAX_MINUTES = 12            # 画和改加起来最多用几分钟；到点没画完的页用固定版式
PAGE_MAX_TOKENS = 6000


@dataclass(frozen=True)
class Palette:
    code: str
    name: str
    theme: str              # 整份退回自带主题时用哪一套
    bg: str
    dark: str
    primary: str
    accent: str
    text: str
    muted: str
    soft: str
    line: str


PALETTES = (
    Palette("navy", "深海蓝", "navy", "#F8FAFC", "#1E293B", "#0F4C81", "#F59E0B", "#334155", "#64748B", "#E8EEF4", "#D5DEE8"),
    Palette("indigo", "靛蓝", "indigo", "#FFFFFF", "#1C1773", "#3A2BE8", "#F08C2E", "#1F2333", "#5B6075", "#F2F1FE", "#E3E5EC"),
    Palette("graphite", "石墨橙", "graphite", "#FFFFFF", "#24272C", "#3A3E45", "#E0662F", "#202328", "#5E636B", "#F6F4F2", "#E6E4E1"),
)


def pick_palette(wanted: str | None) -> Palette:
    """按名字挑配色（「靛蓝」「RTQEN 靛蓝」「indigo」都认）；没写或不认识用深海蓝。"""
    w = (wanted or "").strip().lower()
    if not w:
        return PALETTES[0]
    for p in PALETTES:
        if p.code in w or p.name in w:
            return p
    if "靛" in w or "rtqen" in w or "紫" in w:
        return PALETTES[1]
    if "石墨" in w or "橙" in w or "灰" in w or "黑" in w:
        return PALETTES[2]
    return PALETTES[0]


def design_json(p: Palette) -> dict[str, str]:
    """交给沙箱的配色（htslides 用它画标题、页脚和固定版式）。"""
    return {"bg": p.bg, "dark": p.dark, "primary": p.primary, "accent": p.accent,
            "text": p.text, "muted": p.muted, "soft": p.soft, "line": p.line}


def _design_line(p: Palette) -> str:
    return (f"设计系统：背景色 {p.bg}；深色（大标题、深色块）{p.dark}；主色 {p.primary}；强调色 {p.accent}；正文色 {p.text}；次要文字色 {p.muted}；"
            f"浅底色（卡片底、图标底）{p.soft}；线条色 {p.line}；另外可以用白色 #FFFFFF。字体不用写，系统统一设。")


@lru_cache(maxsize=2)
def _data(name: str) -> str:
    return (Path(__file__).parent / "data" / name).read_text(encoding="utf-8")


def rules() -> str:
    """给模型的画图规则（老系统里调过的原话，放在 data/ppt_rules.txt）。"""
    return _data("ppt_rules.txt")


def example() -> str:
    return _data("ppt_example.txt")


_FREE_TYPES = ("cover", "section", "end")
PLAN_SYSTEM = "你是资深的演示文稿设计师。"


def _content_json(page: dict[str, Any]) -> str:
    """这一页给模型看的内容：去掉 type、image、svg 这些不是文字的字段。"""
    o = {k: v for k, v in page.items() if k not in ("type", "image", "svg") and v is not None}
    return json.dumps(o, ensure_ascii=False, separators=(",", ":"))


def _type_name(kind: str) -> str:
    return {"cover": "封面", "section": "章节过渡页", "end": "结尾页", "toc": "目录页"}.get(kind, "内容页")


def default_layout(kind: str, index: int) -> str:
    """没有策划结果时每种页面的默认版式（按页码换着用，免得各页一个样）。"""
    fixed = {
        "cover": "左边大标题和副标题，右边用基本图形画一个和主题有关的简单示意图",
        "section": "整页主色背景，大标题靠左，旁边一个大的装饰图形",
        "end": "标题居中，下面一条强调色短线和副标题",
        "toc": "两列目录，每项一个序号色块加标题",
        "num": "数字卡片横排，数字用大字号，每张卡片配一个简单图标",
        "table": "表格：主色表头白字、隔行浅底色、第一列加粗，每一行一个 <g>",
        "img": "左边照片，右边要点逐条排开",
    }
    if kind in fixed:
        return fixed[kind]
    if kind == "items":
        return ("横排卡片，每张卡片顶部一个简单图标", "左边一个示意图，右边每一点一张横条卡片", "带序号的步骤，用箭头连起来")[index % 3]
    return ("左边一个主色大色块放最要紧的一条，右边其余要点逐条排开，每条前面一个小图形" if index % 2 == 0
            else "要点做成两列卡片，每张卡片一个序号")


def plan_prompt(pages: list[dict[str, Any]]) -> str:
    lines = [
        "下面是一份幻灯片每一页的内容。给每一页定一个版式（一两句话：用什么形式、怎么摆、配什么简单图示），要求各页的版式不重复、适合内容：",
        "- 数字多的用数字卡片；有先后顺序的用流程或时间线；讲设备结构的用「左边示意图 + 右边引线说明」；做比较的用表格或左右对比；并列的几点用带图标的卡片；type 是 table 的一定用表格。",
        "- 封面、过渡页、结尾也说一下怎么摆（比如左边大标题、右边用基本图形画一个设备示意）。",
        "- 只说版式，不要改内容、不要加内容。图示只能用矩形、圆、线、多边形这些基本图形拼，不要照片。",
        f"只输出一个 JSON 数组，正好 {len(pages)} 个字符串，顺序和下面的页一致，不要解释。",
        "",
    ]
    for i, p in enumerate(pages):
        lines.append(f"第 {i + 1} 页（type={p.get('type')}）：{_content_json(p)}")
    return "".join(x + "\n" for x in lines)


def parse_plan(text: str | None, count: int) -> list[str] | None:
    """读策划结果：正好每页一条才用，否则返回 None（用默认版式）。"""
    s = text or ""
    i, j = s.find("["), s.rfind("]")
    if i < 0 or j <= i:
        return None
    try:
        arr = json.loads(s[i:j + 1])
    except ValueError:
        return None
    if not isinstance(arr, list) or len(arr) != count:
        return None
    out: list[str] = []
    for x in arr:
        if isinstance(x, dict):
            out.append(_text(x.get("layout")).strip())
        else:
            out.append(_text(x).strip())
    return [x[:200] for x in out] if all(out) else None


def page_prompt(palette: Palette, page: dict[str, Any], index: int, total: int, layout: str) -> str:
    """让模型画一页的话。"""
    kind = _text(page.get("type")) or "list"
    free = kind in _FREE_TYPES
    lines = [_design_line(palette), "", "下面是一页合格的内容页例子（只示范格式和写法，版式、颜色不要照抄）：", example(), "",
             f"现在画这一页：第 {index} 页，共 {total} 页，是{_type_name(kind)}。"]
    if free:
        lines.append("这一页整页由你画（系统不加标题和页脚）：大标题要醒目，可以用大色块和基本图形装饰；内容离画布四边至少 60。")
    else:
        sub = _text(page.get("subtitle"))
        lines.append(f"这一页的标题「{_text(page.get('title'))}」" + (f"、副标题「{sub}」" if sub else "")
                     + "和页脚、页码由系统统一画在固定位置，你不要画，也不要再写一遍。")
        lines.append("你只画中间的内容区：x 从 80 到 1200，y 从 150 到 640。这个范围以外不要放任何文字和内容（背景那个矩形除外）。")
    if _text(page.get("image")):
        lines.append("这一页有一张照片，由系统放进去：你画一个 <rect id=\"photo\" x=\"\" y=\"\" width=\"\" height=\"\" fill=\"浅底色\"/> 留出照片的位置"
                     "（宽高比大约 4:3，宽不小于 400，高不小于 300），放在它自己的顶层 <g> 里，上面不要压文字。")
    lines.append(f"版式：{layout}")
    lines.append("这一页的内容（JSON 里所有的字符串值都要出现在页面上；键名不要出现"
                 + ("" if free else "；title、subtitle 系统已经画了，不要再写") + "）：")
    lines.append(_content_json(page))
    return "".join(x + "\n" for x in lines)


def fix_prompt(page_prompt_text: str, last: str | None, problems: list[str]) -> str:
    """检查没过，让模型照着问题改的话。last：它上次画的（太长截断）。"""
    lines = [""]
    if last and last.strip():
        lines += ["你上次画的是：", last[:12000], ""]
    lines.append("检查程序报了这些必须改的问题（里面的 sys-title、sys-footer 是系统画的标题和页脚，你动不了它们，要改的是你自己画的部分）：")
    lines += ["- " + p[:600] for p in problems[:10]]
    lines += ["", "把这些问题全部改掉，其它地方尽量不动，重新输出完整的 SVG。如果上次没写完，就把图形画简单些、元素少一些。"]
    return page_prompt_text + "".join(x + "\n" for x in lines)


def problems_of(report: Any) -> dict[int, list[str]]:
    """沙箱返回的问题清单 {"3": ["…"]} → 页码 → 问题。0 是对不上具体哪一页的，不要。"""
    out: dict[int, list[str]] = {}
    probs = report.get("problems") if isinstance(report, dict) else None
    if not isinstance(probs, dict):
        return out
    for k, v in probs.items():
        try:
            n = int(k)
        except (TypeError, ValueError):
            continue
        if n <= 0 or not isinstance(v, list):
            continue
        items = [_text(x) for x in v if _text(x)]
        if items:
            out[n] = items
    return out


def design_report(slides: int, fallback: list[int], fixed_pages: int, palette_name: str) -> tuple[str, list[str]]:
    """做完以后给模型的话和文件卡上的检查项。fallback：改了几轮还不过、用了固定版式的页码。"""
    checks = [f"{slides} 页", "没有字超出框", "没有自己加的内容"]
    if fixed_pages > 0:
        checks.append(f"{fixed_pages} 页照检查结果改过")
    text = f"这份是「自由设计」做的：每一页的版式和图示是模型按内容画的，配色「{palette_name}」，标题、页脚、页码是系统统一加的。"
    if fallback:
        checks.append(f"{len(fallback)} 页用了固定版式")
        text += (f"第 {'、'.join(str(x) for x in fallback)} 页画了几遍都没通过检查，换成了固定版式（内容都在，样子朴素一些）："
                 "在回答里照实说一句，不要为这个再调一次 make_ppt。")
    return text + "\n", checks


# ── 自由设计：干活（PptDesignService）────────────────

@dataclass
class DesignResult:
    file: bytes | None
    error: str | None
    slides: int
    fallback: list[int] = field(default_factory=list)
    fixed_pages: int = 0
    unavailable: bool = False


@dataclass
class Live:
    """做的过程中给人看的：某一页现在怎么样了。page 从 1 数；0 是开头那一条（带每页的标题）。
    state：start / drawing / drawn（带图）/ missed / fixing / fallback（带图）/ exported / theme。"""

    page: int
    state: str
    svg: str | None = None
    titles: list[str] | None = None


Ask = Callable[[str, str, int, float, float], str]
"""调一次模型：系统提示、用户的话、最多写多少、温度、最多等几秒 → 模型写的全文。"""


def _last_json(stdout: str) -> Any:
    try:
        return json.loads(stdout.strip().split("\n")[-1])
    except (ValueError, IndexError):
        return None


class Designer:
    """做一份「自由设计」的 PPT。``progress`` 和 ``show`` 只在调用它的那条线程里被叫（几页同时画，别的线程的话先排着）。"""

    def __init__(self, sandbox_url: str, sandbox_timeout: int, ask: Ask, progress: Callable[[str], None],
                 show: Callable[[Live], None]) -> None:
        self.url = sandbox_url
        self.timeout = services.clamp(sandbox_timeout, 90, 120)
        self.ask = ask
        self.progress = progress
        self.show = show
        self._said: queue.Queue[tuple[str, Any]] = queue.Queue()

    # 别的线程里说的话先排着，回到主线程再发
    def _drain(self) -> None:
        while True:
            try:
                kind, what = self._said.get_nowait()
            except queue.Empty:
                return
            if kind == "progress":
                self.progress(what)
            else:
                self.show(what)

    def _spec(self, pages: list[dict[str, Any]], svgs: list[str | None], deck: str, palette: Palette) -> dict[str, Any]:
        return {"design": design_json(palette), "deck": deck, "pages": [{**p, "svg": svgs[i]} for i, p in enumerate(pages)]}

    def _preview(self, pages: list[dict[str, Any]], i: int, svg: str | None, deck: str, palette: Palette) -> tuple[str, bool] | None:
        """给人看的一页：沙箱里照最后导出的样子加上标题、页脚。svg 为空就是固定版式的样子。弄不出来返回 None。"""
        spec = {"design": design_json(palette), "deck": deck, "pages": [{**pages[i], "svg": svg}]}
        code = ("import htslides, json\n"
                "spec = json.load(open('in/__spec.json', encoding='utf-8'))\n"
                f"print(json.dumps(htslides.preview(spec, {i + 1}, {len(pages)}), ensure_ascii=False))")
        try:
            r = services.sandbox_run(self.url, code, 30, [services.SandFile("__spec.json", json.dumps(spec, ensure_ascii=False).encode("utf-8"))])
        except services.ServiceDown:
            return None
        if r.error is not None:
            return None
        node = _last_json(r.stdout)
        picture = _text(node.get("svg")) if isinstance(node, dict) else ""
        if not picture:
            return None
        return picture, str(node.get("fallback")).lower() == "true"

    def _run(self, pages: list[dict[str, Any]], svgs: list[str | None], deck: str, palette: Palette,
             images: list[services.SandFile], final: bool) -> tuple[Any, bytes | None, str | None, bool]:
        """沙箱里跑一次 htslides.run：每页内容和模型画的 SVG 放在 in/__spec.json（页数多了放不进代码里）。"""
        spec = self._spec(pages, svgs, deck, palette)
        inputs = [services.SandFile("__spec.json", json.dumps(spec, ensure_ascii=False).encode("utf-8"))] + images[:2]
        code = ("import htslides, json\n"
                "spec = json.load(open('in/__spec.json', encoding='utf-8'))\n"
                f"r = htslides.run(spec, 'out/deck.pptx', final={'True' if final else 'False'})\n"
                "print(json.dumps(r, ensure_ascii=False))")
        try:
            r = services.sandbox_run(self.url, code, self.timeout, inputs)
        except services.ServiceDown:
            return None, None, "计算环境（沙箱）连不上", True
        if r.error is not None:
            log.warning("PPT 自由设计：沙箱里检查、导出出错：%s", r.error)
            return None, None, "检查、导出时出错：" + r.error[-400:], False
        report = _last_json(r.stdout)
        if report is None:
            return None, None, "检查结果读不懂", False
        file = next((f.data for f in r.files if f.name.lower().endswith(".pptx")), None)
        return report, file, None, False

    def build(self, pages: list[dict[str, Any]], deck: str, palette: Palette, images: list[services.SandFile]) -> DesignResult:
        n = len(pages)
        # 先看沙箱里有没有这套程序：没有（镜像没重新构建）就别让模型白画几分钟
        try:
            pre = services.sandbox_run(self.url, "import htslides\nhtslides.ready()\nprint('ok')", 30, [])
        except services.ServiceDown:
            return DesignResult(None, "计算环境（沙箱）连不上", n, unavailable=True)
        if pre.error is not None:
            log.warning("PPT 自由设计：沙箱里的 htslides 没装好（要重新构建 sandbox）：%s", pre.error)
            return DesignResult(None, "沙箱里还没有自由设计的程序", n)

        deadline = time.monotonic() + MAX_MINUTES * 60

        def left() -> float:
            return deadline - time.monotonic()

        # 1. 定版式：让模型看全篇，各页不重复。没定出来就用每种页面的默认版式
        self.progress("看全篇内容，给每一页定版式")
        plan: list[str] | None = None
        try:
            plan = parse_plan(self.ask(PLAN_SYSTEM, plan_prompt(pages), 1500, 0.6, min(180.0, max(5.0, left()))), n)
        except Exception:  # noqa: BLE001 定不出来就用默认版式
            log.warning("PPT 自由设计：定版式这一步出错，用默认版式", exc_info=True)
        prompts = [page_prompt(palette, p, i + 1, n, plan[i] if plan else default_layout(_text(p.get("type")) or "list", i))
                   for i, p in enumerate(pages)]

        # 2. 画：几页同时画。某一页出错、到点了，都不影响别的页（那一页留空，后面换固定版式）
        svgs: list[str | None] = [None] * n
        lock = threading.Lock()
        done = [0]

        def draw(i: int, prompt: str, temperature: float, stage: Callable[[int], str]) -> None:
            drew = False
            if left() > 0:
                self._said.put(("show", Live(i + 1, "drawing")))
                try:
                    text = self.ask(rules(), prompt, PAGE_MAX_TOKENS, temperature, min(300.0, max(5.0, left())))
                    if text and text.strip():
                        svgs[i] = text
                        drew = True
                except Exception:  # noqa: BLE001 这一页这次没画出来
                    log.warning("PPT 自由设计：第 %s 页这次没画出来", i + 1, exc_info=True)
            # 画好一页就给人看一页。这次没画出来、画的读不了：说一声，原来那张留着；图暂时弄不出来（沙箱忙）：只说画好了
            state, picture = "missed", None
            if drew:
                state = "drawn"
                shown = self._preview(pages, i, svgs[i], deck, palette)
                if shown is not None and not shown[1]:
                    picture = shown[0]
                elif shown is not None:
                    state = "missed"
            self._said.put(("show", Live(i + 1, state, picture)))
            with lock:
                done[0] += 1
                k = done[0]
            self._said.put(("progress", stage(k)))

        def draw_all(jobs: list[tuple[int, str]], temperature: float, stage: Callable[[int], str]) -> None:
            done[0] = 0
            release_db()          # 画图在别的线程里等模型，这条线程只是等着：数据库连接先还回去
            with ThreadPoolExecutor(max_workers=PARALLEL, thread_name_prefix="ppt-draw") as pool:
                pending: set[Future] = {pool.submit(draw, i, prompt, temperature, stage) for i, prompt in jobs}
                while pending:
                    _, pending = wait(pending, timeout=0.3)
                    self._drain()
            self._drain()

        self.show(Live(0, "start", titles=[_text(p.get("title")) for p in pages]))
        self.progress(f"开始画，共 {n} 页")
        draw_all(list(enumerate(prompts)), 0.4, lambda k: f"画好 {k}/{n} 页")
        if all(s is None for s in svgs):
            return DesignResult(None, "模型一页都没画出来（模型服务忙或出错）", n)

        # 3. 检查 → 照报错改，最多 MAX_FIX_ROUNDS 轮；最后一次让沙箱把还没过的页换成固定版式，一定导出
        touched: set[int] = set()
        round_no = 0
        while True:
            last = round_no >= MAX_FIX_ROUNDS or left() <= 0
            self.progress("最后检查，导出" if last else "检查每一页" if round_no == 0 else "改完了，再检查")
            report, file, error, unavailable = self._run(pages, svgs, deck, palette, images, last)
            if error is not None:
                return DesignResult(None, error, n, unavailable=unavailable)
            if file is not None:
                raw = report.get("fallback") if isinstance(report, dict) and isinstance(report.get("fallback"), list) else []
                fallback = [x for x in raw if isinstance(x, int) and not isinstance(x, bool) and x > 0]
                # 换成固定版式的页：给人看的也换成最后的样子
                for k in (x for x in fallback if x <= n):
                    shown = self._preview(pages, k - 1, None, deck, palette)
                    self.show(Live(k, "fallback", shown[0] if shown else None))
                self.show(Live(0, "exported"))
                return DesignResult(file, None, n, fallback, len(touched - set(fallback)))
            bad = problems_of(report)
            todo = sorted(k for k in bad if k <= n)
            if last or not todo:
                return DesignResult(None, "检查完没有导出文件", n)
            for k in todo:
                touched.add(k)
                self.show(Live(k, "fixing"))
            self.progress(f"{len(todo)} 页有问题，照检查结果改（第 {round_no + 1} 轮，最多 {MAX_FIX_ROUNDS} 轮）")
            draw_all([(k - 1, fix_prompt(prompts[k - 1], svgs[k - 1], bad[k])) for k in todo], 0.3,
                     lambda d, total=len(todo): f"改好 {d}/{total} 页")
            round_no += 1


# ── 套主题、套模板 ───────────────────────────────────

@dataclass
class BuildResult:
    file: bytes | None
    error: str | None
    report: Any = None
    unavailable: bool = False


def build_with_template(sandbox_url: str, sandbox_timeout: int, tpl: Template, pages: list[dict[str, Any]],
                        file_name: str, images: list[services.SandFile]) -> BuildResult:
    """在沙箱里按自带主题（htdeck）或模板文件（htppt）做 PPT。images：页面里引用的附件（放进 in/）。"""
    import base64

    payload = {"pages": pages, "out": "out/" + file_name, "credit": tpl.credit, "theme": tpl.theme}
    b64 = base64.b64encode(json.dumps(payload, ensure_ascii=False).encode("utf-8")).decode("ascii")
    code = (("import htdeck, json, base64\n" if tpl.theme else "import htppt, json, base64\n")
            + f"a = json.loads(base64.b64decode('{b64}').decode('utf-8'))\n"
            + ("r = htdeck.build(a['theme'], a['pages'], a['out'])\n" if tpl.theme
               else "r = htppt.build('in/__template.pptx', a['pages'], a['out'], credit=a['credit'])\n")
            + "print(json.dumps(r, ensure_ascii=False))")
    inputs: list[services.SandFile] = []
    if not tpl.theme:
        try:
            inputs.append(services.SandFile("__template.pptx", Path(tpl.path or "").read_bytes()))
        except OSError:
            return BuildResult(None, "模板文件找不到了")
    inputs += images[:2]
    try:
        r = services.sandbox_run(sandbox_url, code, services.clamp(sandbox_timeout, 60, 120), inputs)
    except services.ServiceDown:
        return BuildResult(None, "计算环境（沙箱）连不上", unavailable=True)
    if r.error is not None:
        log.warning("做 PPT 出错 %s: %s", tpl.name, r.error)
        return BuildResult(None, "套模板出错：" + r.error[-600:])
    file = next((f.data for f in r.files if f.name.lower().endswith(".pptx")), None)
    if file is None:
        return BuildResult(None, "没做出文件" + ("：" + "、".join(r.skipped) if r.skipped else ""))
    return BuildResult(file, None, _last_json(r.stdout))


_IMAGE_NAME = re.compile(r"\.(png|jpe?g|webp|bmp)$", re.IGNORECASE)


def is_slide_image(name: str, mime: str) -> bool:
    return mime.lower().startswith("image/") or bool(_IMAGE_NAME.search(name or ""))
