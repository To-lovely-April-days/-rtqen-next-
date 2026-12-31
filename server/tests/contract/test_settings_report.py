"""系统设置页上的每一项，后端要么真的在用，要么写进 ``docs/界面走查问题.md``。

界面存得进去、页面说「即时生效」、其实没有代码去用的项，光看接口对照看不出来（接口是通的），所以单独查一遍：

- 五个设置页面上出现的配置键，在 ``server/app`` 里要有真的读它的地方；没有的，文档里要写着这个键。
  只拿来显示的（后台首页状态、跑分对比的叫法）、只有「按权限查资料」接口才读的（助手不走它），不算真的在用。
- 助手工具页的每个开关要管着至少一个工具；反过来，工具认的每个开关键在页面上要有一行。对不上的也要写进文档。

看的是源码文字：读出来以后又没往下用的（比如思考档位的轮数、长度、温度）查不出来，靠人看，文档里另外写着。
"""
from __future__ import annotations

import re

import pytest

from app.modules.org.config_keys import OLD_KEYS
from tests.contract.web_routes import REPO_DIR, SERVER_DIR, WEB_SRC

APP = SERVER_DIR / "app"
ADMIN = WEB_SRC / "pages" / "admin"
REPORT = REPO_DIR / "docs" / "界面走查问题.md"
PAGES = ("SettingsPage.tsx", "LevelsCard.tsx", "DelegateCard.tsx", "ToolLoadingCard.tsx", "OpenSwitches.tsx", "ToolsTab.tsx")
# 这几个文件里出现不算「在用」：登记键名、跑分对比的叫法、状态显示、助手不走的那条查资料的路
NOT_READERS = ("modules/org/config_keys.py", "modules/quality/logic.py", "modules/ops/health.py", "modules/documents/retrieval.py")


def page_keys(text: str) -> set[str]:
    """页面源码里写着的配置键（加引号、后端认得的）。"""
    return set(re.findall(r"'([a-z_]+(?:\.[a-z_]+)+)'", text)) & set(OLD_KEYS)


def reads(key: str, sources: dict[str, str]) -> bool:
    """有没有代码读这个键：直接写着键名（登记默认值的那种不算），或者先起了名字、别处又用了这个名字；f"a.{x}.b" 也认。"""
    for text in sources.values():
        for m in re.finditer(r'f"([a-z_]+\.[a-z_.]*\{[^"]*)"', text):
            if re.fullmatch(re.sub(r"\\\{.*?\\\}", "[a-z_]+", re.escape(m.group(1))), key):
                return True
        for line in text.splitlines():
            if f'"{key}"' not in line:
                continue
            named = re.match(r"\s*([A-Z][A-Z0-9_]*)\s*(?::[^=]+)?=\s*\"", line)
            if named is None:
                if not re.match(rf'\s*"{re.escape(key)}"\s*:', line):
                    return True
            elif any(re.search(rf"\b{named.group(1)}\b(?!\s*(?::|=[^=]))", t) for t in sources.values()):
                return True
    return False


def in_report(key: str, report: str) -> bool:
    """文档里用反引号写着这个键（可以用 * 代一段）。"""
    marks = re.findall(r"`([a-z_*]+(?:\.[a-z_*]+)+)`", report)
    return any(re.fullmatch(re.escape(m).replace(r"\*", "[a-z_]+"), key) for m in marks)


def backend_sources() -> dict[str, str]:
    files = {p.relative_to(APP).as_posix(): p for p in APP.rglob("*.py")}
    assert set(NOT_READERS) <= set(files), "NOT_READERS 里有文件挪走了，改一下这张单子"
    return {name: p.read_text(encoding="utf-8") for name, p in files.items() if name not in NOT_READERS}


def tool_rows(text: str) -> dict[str, bool]:
    """助手工具页的每一行：键 → 是不是「始终开着」。做文件的四种、长期记忆用的不是 assistant.tool.*，不在这里。"""
    rows = [ln for ln in text.splitlines() if re.match(r"\s*\{ key: '", ln)]
    return {re.search(r"key: '(\w+)'", ln).group(1): "fixed: true" in ln
            for ln in rows if " file: '" not in ln and "cfgKey:" not in ln}


# ── 查法自己的测试 ──

def test_reads_tells_use_from_registration():
    assert reads("a.b", {"x.py": 'v = get_str(db, "a.b", "")'})
    assert reads("a.b", {"x.py": 'KEY = "a.b"', "y.py": "get_str(db, x.KEY, '')"})
    assert reads("a.fast.c", {"x.py": 'get_str(db, f"a.{lv}.c", d)'})
    assert not reads("a.b", {"x.py": 'KEY = "a.b"\nDEFAULTS = {\n    KEY: "1",\n    "a.b": "1",\n}'})
    assert not reads("a.b", {"x.py": 'get_str(db, "a.bc", "")'})
    assert not reads("a.b", {"x.py": 'name = f"{x}.{y}"'})


def test_report_marks_may_use_star():
    assert in_report("a.fast.rounds", "见 `a.*.rounds`")
    assert not in_report("a.fast.effort", "见 `a.*.rounds`")
    assert not in_report("a.b", "没加反引号的 a.b 不算")


# ── 比真的 ──

@pytest.fixture(scope="module")
def report() -> str:
    return REPORT.read_text(encoding="utf-8")


def test_every_setting_on_the_pages_is_used_or_reported(report):
    sources = backend_sources()
    keys = {k: page for page in PAGES for k in page_keys((ADMIN / page).read_text(encoding="utf-8"))}
    assert len(keys) > 60, "页面上的配置键没认出来，查法要改"
    silent = sorted(f"{k}（{page}）" for k, page in keys.items() if not reads(k, sources) and not in_report(k, report))
    assert not silent, "页面上能改、后端没真的在用、文档里也没写：\n  " + "\n  ".join(silent)


def test_tool_switches_match_the_tools_or_are_reported(app, report):
    from app.tools.base import TOOLS

    rows = tool_rows((ADMIN / "ToolsTab.tsx").read_text(encoding="utf-8"))
    assert {"browser", "web_search", "run_python"} <= set(rows)
    used = {t.config_key for t in TOOLS.values() if t.config_key}
    no_tool = sorted(k for k, fixed in rows.items() if not fixed and k not in used and not in_report(f"assistant.tool.{k}", report))
    no_row = sorted(k for k in used - set(rows) if not in_report(f"assistant.tool.{k}", report))
    assert not no_tool, f"页面上有开关、后端没有工具认它，文档里也没写：{no_tool}"
    assert not no_row, f"工具认这个开关、页面上没有，管理员关不掉，文档里也没写：{no_row}"
