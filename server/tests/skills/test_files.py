"""技能文件的读、写、检查（照老系统 SkillFilesTests），和仓库里那 43 个转好的技能。"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from app.goose.settings import goose_settings
from app.modules.skills import files, service

REPO = Path(__file__).resolve().parents[3]
SKILLS = REPO / "skills"
CODE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def test_parses_frontmatter_and_body():
    md = ("---\nname: reaction-balancing\ndescription: >\n  Balance chemical equations\n  and check atoms.\n"
          "license: Apache-2.0\n---\n\n# Body\nUse `python` to run.\n")
    p = files.parse(md)
    assert p.name == "reaction-balancing"
    assert p.description == "Balance chemical equations and check atoms."
    assert p.license == "Apache-2.0"
    assert p.body.startswith("# Body")


def test_no_frontmatter_is_all_body():
    p = files.parse("# 只有正文\n内容")
    assert p.name == "" and p.license is None and "内容" in p.body


def test_write_round_trips():
    text = files.write("material-selection", "客户问选材时用", "# 选材\n先确认介质", "MIT")
    p = files.parse(text)
    assert (p.name, p.description, p.license, p.body) == ("material-selection", "客户问选材时用", "MIT", "# 选材\n先确认介质")


def test_metadata_block_and_old_flat_fields_both_read():
    new = files.parse('---\nname: quotation\ndescription: "询价时用：带冒号"\nmetadata:\n  title: "报价答复"\n'
                      '  category: "售前与客户"\n  status: enabled\n  menu: hidden\n---\n\n正文')
    assert new.description == "询价时用：带冒号" and new.meta["title"] == "报价答复" and new.meta["menu"] == "hidden"
    assert new.meta["status"] == "enabled" and "metadata" not in new.meta
    old = files.parse("---\nname: quotation\ntitle: 报价答复\ncategory: 售前与客户\nstatus: enabled\ndescription: 询价时用\n---\n正文")
    assert old.meta["title"] == "报价答复" and old.meta["category"] == "售前与客户" and old.description == "询价时用"
    # 写出去再读回来，metadata 里的也在
    again = files.parse(files.write("q", "说明", "正文", None, title="名字：带冒号", category="其他"))
    assert again.meta["title"] == "名字：带冒号" and again.meta["category"] == "其他"


@pytest.mark.parametrize(("lic", "ok"), [("Apache-2.0", True), ("MIT", True), ("BSD-3-Clause", True),
                                          ("Proprietary. LICENSE.txt has complete terms", False), (None, False), ("", False)])
def test_checks_license(lic, ok):
    assert files.license_ok(lic) is ok


def test_flags_unknown_tool_names():
    known = {"search_knowledge", "show_block"}
    unknown = files.unknown_tools(
        "先用 steward__search_knowledge 查，再用 web_fetch 打开；用 `bash` 跑脚本；用 steward__search_prices 查价；"
        "先 load_skill 加载。文件 references/data_table.md 不算。fault_tree 是组件名。\n```python\nmy_var = 1\n```", known)
    assert "web_fetch" in unknown and "bash" in unknown
    assert "steward__search_prices" in unknown                  # 还没搬过来的工具
    for ok in ("steward__search_knowledge", "search_knowledge", "data_table", "load_skill", "fault_tree", "my_var"):
        assert ok not in unknown
    # 老名字现在不认了
    assert "search_documents" in files.unknown_tools("用 search_documents 查", known)


@pytest.mark.parametrize(("raw", "code"), [("Material Selection", "material-selection"),
                                            ("  Reaction_Balancing!! ", "reaction-balancing"), ("选材", "")])
def test_normalizes_code(raw, code):
    assert files.normalize_code(raw) == code


def test_for_goose_quotes_the_description():
    text = files.for_goose("quotation", "报价：客户询价时用 # 不是注释", "# 报价\n正文")
    assert text.startswith('---\nname: quotation\ndescription: "报价：客户询价时用 # 不是注释"\n---\n\n# 报价')
    assert files.parse(text).description == "报价：客户询价时用 # 不是注释"


# ── 仓库里转好的技能 ────────────────────────────────────────

def test_all_bundled_skills_are_well_formed():
    # 老系统 SkillFilesTests.AllSeedSkillsAreWellFormed / AllSeedSkillsAreFinished
    seeds = service.bundled(SKILLS)
    assert len(seeds) == 43
    for p, title, category, source, status, _ in seeds:
        assert CODE.fullmatch(p.name) and len(p.name) <= 64, p.name
        assert (SKILLS / p.name / "SKILL.md").is_file()            # 文件夹名和代号一致（goose 按这个找）
        assert p.description and len(p.description) <= 200, p.name
        assert title and len(title) <= 40 and category in service.CATEGORIES, p.name
        assert source in ("own", "adapted", "library") and status in ("Enabled", "Review", "Draft"), p.name
        assert "[待写]" not in p.body and p.body.startswith("# "), p.name
        assert files.length(p.body) <= files.MAX_BODY, p.name
    hidden = {p.name for p, *_, in_menu in seeds if not in_menu}
    assert "company-profile" in hidden and "quotation" not in hidden


def test_bundled_skills_use_the_new_tool_names_only():
    old = ("search_documents", "search_standards", "fetch_url", "use_skill", "query_projects", "run_python")
    for p, *_ in service.bundled(SKILLS):
        outside_code = re.sub(r"```.*?```", "", p.body, flags=re.S)
        for name in old:
            assert not re.search(r"(?<![\w./-])" + name + r"(?![\w./-])", outside_code), (p.name, name)
    body = next(p.body for p, *_ in service.bundled(SKILLS) if p.name == "quotation")
    assert "steward__search_prices" in body and "steward__search_knowledge" in body


def test_convert_script_checks_clean_and_the_table_is_there():
    old = REPO.parent / "htagentpt" / "server" / "src" / "HT.Agent.Infrastructure" / "Skills"
    if not old.is_dir():
        pytest.skip("这台机器上没有老系统的技能")
    r = subprocess.run([sys.executable, str(SKILLS / "tools" / "convert.py"), "--check"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "43 个技能" in r.stdout
    table = (SKILLS / "工具对照表.md").read_text(encoding="utf-8")
    assert "| `search_documents` | `steward__search_knowledge` | 有 |" in table and "| `use_skill` | `load_skill` | 有 |" in table


def test_rules_file_exists_and_default_skills_dir_is_the_repo_one():
    assert goose_settings.skills_path == SKILLS
    text = (SKILLS / "_system" / "规矩.md").read_text(encoding="utf-8")
    for must in ("{{company}}", "标注编号", "steward__search_knowledge", "计算书", "load_skill", "采购"):
        assert must in text
