"""助手做文件、跑代码的规矩（照搬老系统 MadeFiles.cs / Redo.cs / CodeFix.cs，纯判断，不碰外部服务）。

- 哪种文件、基本检查（文件本身没坏）、卡片上的说明、检查没过时告诉模型什么；
- 不让助手原地打转：一模一样的代码不再运行、同一段改着重跑有兜底的次数；
- 代码跑出错时系统先自己改了再跑：把模型给的改动套回原代码。
"""
from __future__ import annotations

import io
import re
import zipfile
from typing import Any

# ── 做的文件 ─────────────────────────────────────────

KINDS = ("xlsx", "docx", "pptx", "pdf")         # 四种文件，后台各自开关；csv 算在 Excel 里
CAD_KINDS = ("dxf", "step")                     # CAD 文件：能运行代码就能做，不另设开关，也不过 office 检查
MAX_ATTEMPTS = 5                                # 文件检查没过，一个回答里同一种文件最多做几遍（兜底）

_LABELS = {"xlsx": "Excel", "docx": "Word", "pptx": "PPT", "pdf": "PDF", "csv": "CSV", "dxf": "DXF 图纸", "step": "STEP 三维模型"}
_DIAGRAM_WORDS = re.compile(r"P&ID|\bPID\b|\bPFD\b|管道仪表|工艺流程|流程图|仪表图", re.IGNORECASE)

LAYOUT_HINT = ("排版：这些格子里的字比格子宽、旁边格子又有内容，打开后会被截断或和旁边挤在一起。"
               "加宽这一列（column_dimensions[列].width）、把标签和内容放进合并单元格，或给这个格子设自动换行并调高行高")

MIME = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "pdf": "application/pdf", "csv": "text/csv", "dxf": "application/dxf", "step": "model/step",
    "png": "image/png", "jpg": "image/jpeg",
    "dwxmz": "application/zip",         # DWSIM 的文件本身是个 zip；对话附件那块不认这个扩展名，按 zip 收
}


def is_cad(kind: str) -> bool:
    return kind in CAD_KINDS


def label(kind: str) -> str:
    return _LABELS.get(kind, kind)


def kind_of(file_name: str | None) -> str | None:
    """文件名 → 种类（xlsx/docx/pptx/pdf/csv/dxf/step）；不认的返回 None。"""
    name = (file_name or "").replace("\\", "/").rsplit("/", 1)[-1]
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext in ("xlsx", "docx", "pptx", "pdf", "csv", "dxf", "step"):
        return ext
    return "step" if ext == "stp" else None


def skill_kind(skill_code: str) -> str | None:
    """做文件的技能对应哪种文件：这种文件没开时，技能也不列给模型。"""
    return {"excel-files": "xlsx", "word-files": "docx", "ppt-files": "pptx", "pdf-files": "pdf"}.get(skill_code)


def switch_of(kind: str) -> str:
    """开关和角色按哪一种算：csv 跟着 Excel。"""
    return "xlsx" if kind == "csv" else kind


def hand_drawn_diagram(code: str) -> str | None:
    """用 ezdxf 手画管道仪表图、工艺流程图：中文成问号、线乱连，还要来回改很久。是这种代码就返回退回给模型的话。"""
    if "ezdxf" not in code or "htcad" in code:
        return None
    if not _DIAGRAM_WORDS.search(code):
        return None
    return ("这段代码没有运行：管道仪表图、工艺流程图不要用代码画。改用 show_block 的 pid（管道仪表图）或 pfd（工艺流程图）出图，"
            "只给设备、管线、阀门、仪表的结构化内容，系统按图例画、自动排版；卡片上可以直接下载 DXF（CAD 能打开，按图层分）、draw.io、PDF。"
            "用户要 CAD 图纸也这样做，回答里告诉用户点卡片上的「DXF」下载。ezdxf 只用来出设备外形图（htcad.vessel）。")


def basic_problems(data: bytes, kind: str) -> list[str]:
    """不依赖外部服务的检查：是不是这种文件、包里该有的部分在不在。"""
    if len(data) == 0:
        return ["文件是空的"]
    if kind == "csv":
        return []
    if kind in ("dxf", "step"):
        head = data[:4096].decode("ascii", "replace")
        tail = data[-256:].decode("ascii", "replace")
        if kind == "dxf" and not ("SECTION" in head and "EOF" in tail):
            return ["不是完整的 DXF 文件（缺 SECTION 或 EOF）"]
        if kind == "step" and not head.lstrip().startswith("ISO-10303-21"):
            return ["不是 STEP 文件（开头不是 ISO-10303-21）"]
        return []
    if kind == "pdf":
        return [] if data[:4] == b"%PDF" and len(data) >= 5 else ["不是 PDF 文件"]
    must = {"xlsx": "xl/workbook.xml", "docx": "word/document.xml"}.get(kind, "ppt/presentation.xml")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if must not in z.namelist():
                return [f"不是 {label(kind)} 文件（缺 {must}）"]
    except (zipfile.BadZipFile, OSError, ValueError):
        return [f"不是合法的 {label(kind)} 文件（打不开）"]
    return []


def layout_issues(info: dict[str, Any] | None) -> list[str]:
    """Excel 排版问题（office 检查报的：字比格子宽、旁边格子有内容，打开后被截断或挤在一起）。"""
    if not isinstance(info, dict) or not isinstance(info.get("layout"), list):
        return []
    return [x for x in info["layout"] if isinstance(x, str) and x]


def fix_layout_first(fails_so_far: int) -> bool:
    """排版问题要不要让助手先改了再交：还有重做次数就改（留最后一次照样交付，免得为排版把文件卡死）。"""
    return fails_so_far < MAX_ATTEMPTS - 1


def detail(kind: str, info: dict[str, Any] | None, full_check: bool) -> str:
    """卡片上的一行说明，比如「3 个工作表 · 42 个公式 · 已检查：能打开，公式没有错误」。"""
    def num(k: str) -> int | None:
        v = info.get(k) if isinstance(info, dict) else None
        return v if isinstance(v, int) and not isinstance(v, bool) else None

    parts: list[str] = []
    if kind == "xlsx":
        if num("sheets") is not None:
            parts.append(f"{num('sheets')} 个工作表")
        if num("formulas") is not None:
            parts.append(f"{num('formulas')} 个公式")
    elif kind == "docx":
        if (num("revisions") or 0) > 0:
            parts.append(f"修订 {num('revisions')} 处")
        if (num("comments") or 0) > 0:
            parts.append(f"批注 {num('comments')} 条")
        if num("pages") is not None:
            parts.append(f"{num('pages')} 页")
    elif kind == "pptx":
        if num("slides") is not None:
            parts.append(f"{num('slides')} 页")
    elif kind == "pdf":
        if num("pages") is not None:
            parts.append(f"{num('pages')} 页")
    elif kind == "dxf":
        return "AutoCAD、中望、浩辰等 CAD 软件能打开"
    elif kind == "step":
        return "可以在右边转着看；下载后 SolidWorks、FreeCAD 等三维软件能打开"
    if not full_check:
        parts.append("检查服务没连上，只确认了文件能打开")
    elif kind == "xlsx" and (num("formulas") or 0) > 0:
        parts.append("已检查：能打开，公式没有错误")
    else:
        parts.append("已检查：能打开")
    return " · ".join(parts)


def for_model_after_fail(file_name: str, problems: list[str], attempts: int) -> str:
    """检查没过时交给模型的话：错在哪；次数用完就别再做文件了。"""
    what = f"《{file_name}》检查没过，没有交给用户：\n- " + "\n- ".join(problems)
    if attempts < MAX_ATTEMPTS:
        return what + "\n照上面说的改正后重新运行代码生成，改到检查通过为止。"
    return what + (f"\n已经试了 {MAX_ATTEMPTS} 次都没过，不要再做这个文件了：在回答里用表格或文字给出内容，"
                   "并告诉用户文件没做成、原因是什么。")


# ── 不原地打转 ───────────────────────────────────────

MAX_RUNS = 8            # 同一段代码改着重跑还是没做成，一次回答里最多运行几次（第一次也算）。兜底
MAX_VERSIONS = 5        # 同名的文件，一次回答里最多交出几版（新的一版换掉上一版）。兜底

_WS = re.compile(r"\s+")


def writes_file(code: str) -> bool:
    """这段代码是不是要做文件的（往 out/ 里写，或者用 htcad 出模型、出图）：运行完一个文件都没交出来，就是没做成。"""
    return "out/" in code or "htcad.build(" in code or "htcad.vessel(" in code


def squash(text: str) -> str:
    """去掉所有空白：比「是不是一模一样」用（只改了缩进、空行的算一样）。"""
    return _WS.sub("", text)


def code_lines(code: str) -> set[str]:
    """一段代码里有内容的行（去掉空白；空行、注释、import 不算）。"""
    out: set[str] = set()
    for raw in code.split("\n"):
        line = squash(raw)
        if len(line) < 6 or line[0] == "#" or line.startswith("import") or line.startswith("from"):
            continue
        out.add(line)
    return out


def same_job(one: set[str], other: set[str]) -> bool:
    """两段代码是不是同一件事改着重跑：短的那段有六成以上的行在另一段里原样出现。太短的（不到 3 行）不比。"""
    small = min(len(one), len(other))
    if small < 3:
        return False
    shared = sum(1 for line in one if line in other)
    return shared * 10 >= small * 6


def new_version(made: dict[str, dict[str, Any]], file_name: str) -> tuple[str | None, int]:
    """同名的文件这次回答里又交了一版：返回上一张卡的编号（界面按它把旧卡收掉；第一版是 None）和这是第几版。

    ``made`` 的键是小写的文件名，值是 ``{"count", "draft"}``；调用的地方做好新卡以后把（第几版、新卡编号）记回去。
    """
    prior = made.get(file_name.lower())
    if not prior or int(prior.get("count") or 0) <= 0:
        return None, 1
    return str(prior.get("draft") or "") or None, int(prior["count"]) + 1


# ── 跑出错先自己改 ───────────────────────────────────

CODE_FIX_PROMPT = """你是代码修复员。下面是一段在隔离环境里运行出错的 Python 代码和报错。
只改出错的地方，不改计算思路、数值、文字和文件名。每次运行都是全新环境（上次的变量和 out/ 里的文件都不在），不能上网。
回答只写修改，按下面的格式，可以有多处：
<<<<<<< 原
（原代码里要换掉的几行，一字不差照抄）
=======
（换成的新几行）
>>>>>>> 新
改动太多时，直接给完整的新代码，放在 ```python 代码块里。改不了就只回答「改不了」。
"""

_FIX_BLOCK = re.compile(r"<<<<<<<[^\n]*\n(.*?)\n?=======[^\n]*\n(.*?)\n?>>>>>>>", re.DOTALL)
_FIX_FULL = re.compile(r"```(?:python|py)?[ \t]*\n(.*?)```", re.DOTALL)


def worth_fixing(error: str | None) -> bool:
    """值得自动改：真报错了，且不是跑超时（超时改代码一般没用，交回助手换做法）。"""
    return bool(error and error.strip()) and not (error or "").startswith("运行超过")


def fix_input(code: str, error: str, stdout: str) -> str:
    s = f"代码：\n```python\n{code}\n```\n报错：\n{error}"
    if stdout and stdout.strip():
        s += "\n出错前打印出来的（最后一段）：\n" + stdout[-1500:]
    return s


def apply_fix(code: str, reply: str | None) -> str | None:
    """把模型给的改动套回原代码。套不上（原样那几行在代码里找不到）、没给改动、改完和原来一样，都返回 None。"""
    if not reply or not reply.strip():
        return None
    src = code.replace("\r\n", "\n")
    text = reply.replace("\r\n", "\n")
    blocks = list(_FIX_BLOCK.finditer(text))
    nxt: str | None = None
    if blocks:
        nxt = src
        for m in blocks:
            old = m.group(1)
            if not old.strip():
                return None
            at = nxt.find(old)
            if at < 0:
                return None
            nxt = nxt[:at] + m.group(2) + nxt[at + len(old):]
    else:
        full = _FIX_FULL.search(text)
        if full and full.group(1).strip():
            nxt = full.group(1).rstrip("\n")
    if nxt is None or nxt.strip() == src.strip():
        return None
    return nxt


def fix_diff(before: str, after: str) -> str:
    """改了哪几行（去掉的 - / 加上的 +，各最多 6 行），告诉助手，免得它以后接着用出错的写法。"""
    a = [line.rstrip() for line in before.replace("\r\n", "\n").split("\n")]
    b = [line.rstrip() for line in after.replace("\r\n", "\n").split("\n")]
    removed = ["- " + line.strip() for line in a if line.strip() and line not in b][:6]
    added = ["+ " + line.strip() for line in b if line.strip() and line not in a][:6]
    return "\n".join(removed + added)
