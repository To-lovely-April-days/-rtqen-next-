#!/usr/bin/env python3
"""把老系统的技能（htagentpt/server/src/HT.Agent.Infrastructure/Skills/*.md）转成 goose 认的技能。

    python3 skills/tools/convert.py                       # 老技能默认在 ../htagentpt/...，转到 skills/<代号>/SKILL.md
    python3 skills/tools/convert.py --src <老技能目录> --out <skills 目录>
    python3 skills/tools/convert.py --check               # 只检查，不写文件：有对不上的工具名就退出码 1

做三件事：

1. 换格式。goose 的技能是 ``<代号>/SKILL.md``，开头的元数据只认 ``name``（小写字母、数字、连字符，和文件夹同名）
   和 ``description``（模型只凭这一句决定要不要加载），别的字段按 Agent Skills 的规矩放进 ``metadata`` 里：
   ``title``（中文名）、``category``、``status``、``source``、``menu``、``license``。
   管家后端启动时读这些文件放进库（assistant_skill），后台「技能」页里改的以库里为准。
2. 换工具名。正文里提到的老工具名换成 goose 里的名字：我们自己的工具是 ``steward__<名字>``，
   加载技能是 goose 自带的 ``load_skill``。代码块里的不动。对照表在下面的 ``TOOL_MAP``。
3. 出一份 ``工具对照表.md``：每个老工具现在叫什么、搬过来没有；每个技能用到了哪些还没搬的工具。
   「搬过来没有」是扫 server/app 里 ``@tool("名字"`` 得出来的，重跑一遍就是最新的。

只用标准库，不依赖后端的代码。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
OLD_SKILLS = REPO.parent / "htagentpt" / "server" / "src" / "HT.Agent.Infrastructure" / "Skills"

# 老工具名 → (新名字, 说明)。新名字不带前缀的是 goose 自带的；None = 这个工具没有了，正文里的名字原样留着、列进对照表。
# 新名字和老名字不一样的几个，是第一批已经搬过来、改了名的（见 server/app/tools）。
TOOL_MAP: dict[str, tuple[str | None, str]] = {
    "search_documents": ("steward__search_knowledge", "查公司资料（上传时那张信息表去掉了，不能再按文档类别、客户、年份筛）"),
    "search_standards": ("steward__search_knowledge", "查标准规范：并进查公司资料（原来靠「文档类别 = 标准规范」筛，那张表去掉了）"),
    "read_document": ("steward__read_document", "读原文"),
    "calculate": ("steward__calculate", "计算"),
    "convert_unit": ("steward__convert_unit", "单位换算"),
    "web_search": ("steward__web_search", "联网搜索"),
    "fetch_url": ("steward__open_webpage", "打开网页"),
    "show_table": ("steward__show_table", "表格卡片"),
    "show_block": ("steward__show_block", "回答组件"),
    "use_skill": ("load_skill", "加载技能：goose 自带"),
    "delegate": (None, "分头查：goose 自己管，没有这个工具了"),
    "plan": (None, "列计划：goose 自己管，没有这个工具了"),
    "find_tools": (None, "按需加载工具：goose 自己管，没有这个工具了"),
    "ask_user": ("steward__ask_user", "问用户"),
    "remember": ("steward__remember", "记住"),
    "forget": ("steward__forget", "忘掉"),
    "note_correction": ("steward__note_correction", "记一笔纠正"),
    "inquiry_form": ("steward__inquiry_form", "询价缺项单"),
    "query_projects": ("steward__query_projects", "查项目"),
    "list_catalog": ("steward__list_catalog", "产品目录"),
    "search_prices": ("steward__search_prices", "查价格"),
    "cost_estimate": ("steward__cost_estimate", "估材料成本"),
    "read_attachments": ("steward__read_attachments", "读附件"),
    "view_image": ("steward__view_image", "看图片"),
    "ocr_image": ("steward__ocr_image", "识别图片里的文字"),
    "translate_file": ("steward__translate_file", "翻译文件"),
    "compare_documents": ("steward__compare_documents", "两份文件逐条对照"),
    "search_literature": ("steward__search_literature", "查论文专利"),
    "propose_lit_task": ("steward__propose_lit_task", "开后台文献任务"),
    "chemical_info": ("steward__chemical_info", "化学品数据"),
    "hazard_lookup": ("steward__hazard_lookup", "危化品和危险工艺"),
    "run_python": ("steward__run_python", "运行计算"),
    "make_ppt": ("steward__make_ppt", "做 PPT"),
    "make_image": ("steward__make_image", "画图改图"),
    "process_sim": ("steward__process_sim", "流程模拟"),
    "browser_open": ("steward__browser_open", "内置浏览器：打开"),
    "browser_read": ("steward__browser_read", "内置浏览器：读"),
    "browser_act": ("steward__browser_act", "内置浏览器：操作"),
    "browser_look": ("steward__browser_look", "内置浏览器：截图看"),
    "use_computer": ("steward__use_computer", "电脑助手"),
    "dingtalk_org": ("steward__dingtalk_org", "钉钉通讯录"),
    "erp_materials": ("steward__erp_materials", "ERP 物料"),
}

# goose 自带、不用我们搬的
GOOSE_BUILTIN = {"load_skill"}

FRONT = re.compile(r"^---\s*\n(.*?)\n---\s*(\n|$)", re.S)
FENCE = re.compile(r"(```.*?```)", re.S)


def parse(text: str) -> tuple[dict[str, str], str]:
    """老技能文件 → （元数据, 正文）。元数据就是开头 --- 之间的「键: 值」，一行一个。"""
    t = text.replace("\r\n", "\n").lstrip("\ufeff")
    m = FRONT.match(t)
    meta: dict[str, str] = {}
    if not m:
        return meta, t.strip()
    key = None
    for line in m.group(1).split("\n"):
        kv = re.match(r"^([A-Za-z_][\w-]*)\s*:\s*(.*)$", line)
        if kv and not line.startswith((" ", "\t")):
            key = kv.group(1)
            v = kv.group(2).strip()
            meta[key] = "" if v in ("|", ">", "|-", ">-") else v
        elif key is not None:
            meta[key] = (meta[key] + " " + line.strip()).strip()
    return {k: v.strip().strip("\"'") for k, v in meta.items()}, t[m.end():].strip()


def _word(name: str) -> re.Pattern[str]:
    return re.compile(r"(?<![\w./-])" + re.escape(name) + r"(?![\w./-])")


def map_tools(body: str) -> tuple[str, list[str]]:
    """正文里的老工具名换成新的（代码块里的不动）。返回（新正文, 用到的老工具名）。"""
    used: list[str] = []
    parts = FENCE.split(body)
    for i, part in enumerate(parts):
        if part.startswith("```"):
            continue
        # 名字长的先换，免得短名字先把长名字里的一截换掉
        for old in sorted(TOOL_MAP, key=len, reverse=True):
            new = TOOL_MAP[old][0]
            pat = _word(old)
            if not pat.search(part):
                continue
            if old not in used:
                used.append(old)
            if new is not None and new != old:
                part = pat.sub(new, part)
        parts[i] = part
    return "".join(parts), used


def yaml_str(s: str) -> str:
    """写成 YAML 里带双引号的一行（JSON 的写法 YAML 都认）。"""
    return json.dumps(" ".join(s.split()), ensure_ascii=False)


def write_skill(code: str, meta: dict[str, str], body: str) -> str:
    lines = ["---", f"name: {code}", f"description: {yaml_str(meta.get('description', ''))}"]
    if meta.get("license"):
        lines.append(f"license: {yaml_str(meta['license'])}")
    lines.append("metadata:")
    lines.append(f"  title: {yaml_str(meta.get('title') or code)}")
    lines.append(f"  category: {yaml_str(meta.get('category') or '其他')}")
    lines.append(f"  status: {meta.get('status') or 'draft'}")
    lines.append(f"  source: {meta.get('source') or 'own'}")
    if meta.get("menu"):
        lines.append(f"  menu: {meta['menu']}")
    lines.append("---")
    return "\n".join(lines) + "\n\n" + body.strip() + "\n"


def ported_tools(server_app: Path) -> set[str]:
    """后端里已经有的工具：扫 ``@tool("名字"``。"""
    found: set[str] = set()
    for path in server_app.rglob("*.py"):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        found.update(re.findall(r"@tool\(\s*[\"']([a-z_]+)[\"']", text))
    return found


def is_ported(new: str | None, ported: set[str]) -> bool:
    if new is None:
        return False
    if new in GOOSE_BUILTIN:
        return True
    return new.startswith("steward__") and new[len("steward__"):] in ported


def table(rows: list[dict], ported: set[str]) -> str:
    out = ["# 技能里的工具名对照表", "",
           "由 `skills/tools/convert.py` 生成，不要手改；后端加了新工具以后重跑一遍，「搬过来没有」就会更新。", "",
           "goose 里我们自己的工具叫 `steward__<名字>`（`steward` 是新建会话时登记的工具入口的名字）；`load_skill` 是 goose 自带的。", "",
           "## 老工具 → 现在叫什么", "",
           "| 老名字 | 现在的名字 | 搬过来没有 | 说明 | 几个技能用到 |", "|---|---|---|---|---|"]
    count = {old: sum(1 for r in rows if old in r["used"]) for old in TOOL_MAP}
    for old, (new, note) in TOOL_MAP.items():
        state = "没有了" if new is None else ("有" if is_ported(new, ported) else "**还没有**")
        out.append(f"| `{old}` | {'—' if new is None else f'`{new}`'} | {state} | {note} | {count[old]} |")
    out += ["", "## 每个技能用到的工具", "",
            "「还没搬的」那一列有东西的技能，照着做到那一步时助手会发现没有这个工具：技能照样能加载，那一步做不了。", "",
            "| 技能 | 名称 | 状态 | 用到的工具 | 还没搬的 | 没有了的 |", "|---|---|---|---|---|---|"]
    for r in rows:
        news = [TOOL_MAP[o][0] for o in r["used"]]
        ok = sorted({n for n in news if n and is_ported(n, ported)})
        missing = sorted({n for n in news if n and not is_ported(n, ported)})
        gone = sorted(o for o in r["used"] if TOOL_MAP[o][0] is None)
        out.append(f"| `{r['code']}` | {r['title']} | {r['status']} | {'、'.join(f'`{n}`' for n in ok) or '—'} | "
                   f"{'、'.join(f'`{n}`' for n in missing) or '—'} | {'、'.join(f'`{n}`' for n in gone) or '—'} |")
    flagged = [r["code"] for r in rows if any((n := TOOL_MAP[o][0]) and not is_ported(n, ported) for o in r["used"])]
    out += ["", f"共 {len(rows)} 个技能，其中 {len(flagged)} 个用到了还没搬的工具。", ""]
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description="把老系统的技能转成 goose 的技能")
    ap.add_argument("--src", type=Path, default=OLD_SKILLS, help="老技能的目录（*.md）")
    ap.add_argument("--out", type=Path, default=REPO / "skills", help="转到哪（<代号>/SKILL.md）")
    ap.add_argument("--server", type=Path, default=REPO / "server" / "app", help="后端代码的目录（看哪些工具已经有了）")
    ap.add_argument("--check", action="store_true", help="只检查，不写文件")
    args = ap.parse_args()

    files = sorted(args.src.glob("*.md"))
    if not files:
        print(f"没找到老技能：{args.src}", file=sys.stderr)
        return 2
    ported = ported_tools(args.server)
    rows, problems = [], []
    for f in files:
        meta, body = parse(f.read_text(encoding="utf-8"))
        code = meta.get("name") or f.stem
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", code) or len(code) > 64:
            problems.append(f"{f.name}：代号「{code}」不合 goose 的规矩（小写字母、数字、连字符，最长 64）")
            continue
        if not meta.get("description"):
            problems.append(f"{f.name}：没有 description")
        new_body, used = map_tools(body)
        # 换完以后正文里不该再有老名字了（没有了的那几个除外）
        left = [o for o in TOOL_MAP if TOOL_MAP[o][0] not in (None, o) and _word(o).search(FENCE.sub("", new_body))]
        if left:
            problems.append(f"{f.name}：换完还有老工具名 {left}")
        rows.append({"code": code, "title": meta.get("title") or code, "status": meta.get("status") or "draft", "used": used})
        if not args.check:
            d = args.out / code
            d.mkdir(parents=True, exist_ok=True)
            (d / "SKILL.md").write_text(write_skill(code, meta, new_body), encoding="utf-8")
    if not args.check:
        (args.out / "工具对照表.md").write_text(table(rows, ported), encoding="utf-8")
    flagged = sum(1 for r in rows if any((n := TOOL_MAP[o][0]) and not is_ported(n, ported) for o in r["used"]))
    print(f"{'检查' if args.check else '转'}了 {len(rows)} 个技能；后端现在有 {len(ported)} 个工具；{flagged} 个技能用到了还没搬的工具。")
    for p in problems:
        print("有问题：" + p, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
