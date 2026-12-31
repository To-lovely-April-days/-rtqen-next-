"""界面和后端的接口对照。

把 ``web/src`` 里每一处调后端的地方（地址 + 方式）找出来，和 ``create_app()`` 挂上的接口比，
写成一份 Markdown：``docs/界面接口对照.md``，按界面文件分组，分三类：对上了、后端还没有、方式对不上。

用法::

    cd server && uv run python -m tests.contract.web_routes            # 写报告
    cd server && uv run python -m tests.contract.web_routes --stdout   # 只打印，不写文件

怎么找的（都是看源码文字，不跑界面）：

- 先把注释去掉，再取出所有以 ``/api/`` 开头的字符串（单引号、双引号、反引号都算）。
- 反引号里的 ``${...}`` 当成一段会变的内容，记成 ``{}``；问号后面的查询参数不算在地址里。
  紧贴在地址末尾、前面没有斜杠的 ``${qs}`` 当成查询参数。
- 同一个文件里 ``const base = `/api/...` `` 这样的常量，后面 `` `${base}/xxx` `` 会接上再算。
- 方式看它前面是哪个函数：``get`` / ``post`` / ``put`` / ``del`` / ``patch`` / ``upload`` / ``sse`` / ``download`` ……
  （``import { patch as patchReq }`` 这种改名也认）；``api(地址, { method: 'X' })`` 取里面写的；
  ``x.open('POST', 地址)`` 取前一个参数。认不出来的（当成图片地址、存进变量再用的）记成「没认出方式」，只比地址。
- 地址一段一段比：后端的 ``{id}`` 能对上任何一段；界面这边会变的那段能对上后端任何一段。
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[2]
REPO_DIR = SERVER_DIR.parent
WEB_SRC = REPO_DIR / "web" / "src"
REPORT = REPO_DIR / "docs" / "界面接口对照.md"

# lib/api.ts 里的函数各自用哪种方式
FUNC_METHOD = {
    "get": "GET",
    "post": "POST",
    "put": "PUT",
    "del": "DELETE",
    "patch": "PATCH",
    "upload": "POST",
    "uploadForBlob": "POST",
    "postDownload": "POST",
    "sse": "POST",
    "download": "GET",
    "fetchBlob": "GET",
    "fetchBlobUrl": "GET",
}
UNKNOWN = "?"


@dataclass(frozen=True)
class Call:
    file: str      # 相对 web/src 的路径
    line: int
    method: str    # GET / POST / … / "?"
    path: str      # /api/users/{}/password


@dataclass(frozen=True)
class Literal:
    start: int     # 引号所在的位置
    end: int       # 结束引号之后的位置
    text: str      # 内容；模板里的 ${...} 已换成 \x00名字\x00（名字只在是单个标识符时保留）


# ---------------------------------------------------------------- 读源码

def scan(src: str) -> tuple[str, list[Literal]]:
    """去掉注释，取出所有字符串。返回（去掉注释后的源码，字符串清单）。

    去掉的注释用空格顶上，位置和行号都不变。
    """
    out = list(src)
    lits: list[Literal] = []
    i, n = 0, len(src)

    def blank(a: int, b: int) -> None:
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    def read_template(pos: int) -> tuple[int, str]:
        """pos 指在开头的反引号上。返回（结束位置，内容）。"""
        buf: list[str] = []
        k = pos + 1
        while k < n:
            c = src[k]
            if c == "\\":
                buf.append(src[k + 1:k + 2])
                k += 2
            elif c == "`":
                return k + 1, "".join(buf)
            elif c == "$" and src[k + 1:k + 2] == "{":
                depth, j = 1, k + 2
                while j < n and depth:
                    cj = src[j]
                    if cj == "`":                       # 里面又套了一层模板
                        j, _ = read_template(j)
                        continue
                    if cj in "'\"":
                        j = skip_quoted(j)
                        continue
                    if cj == "{":
                        depth += 1
                    elif cj == "}":
                        depth -= 1
                    j += 1
                expr = src[k + 2:j - 1].strip()
                name = expr if re.fullmatch(r"[A-Za-z_$][\w$]*", expr) else ""
                buf.append(f"\x00{name}\x00")
                k = j
            else:
                buf.append(c)
                k += 1
        return n, "".join(buf)

    def skip_quoted(pos: int) -> int:
        q = src[pos]
        k = pos + 1
        while k < n and src[k] != q and src[k] != "\n":
            k += 2 if src[k] == "\\" else 1
        return min(k + 1, n)

    while i < n:
        c = src[i]
        nxt = src[i + 1:i + 2]
        if c == "/" and nxt == "/":
            j = src.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif c == "/" and nxt == "*":
            j = src.find("*/", i + 2)
            j = n if j < 0 else j + 2
            blank(i, j)
            i = j
        elif c in "'\"":
            j = skip_quoted(i)
            lits.append(Literal(i, j, src[i + 1:j - 1]))
            i = j
        elif c == "`":
            j, text = read_template(i)
            lits.append(Literal(i, j, text))
            i = j
        else:
            i += 1
    return "".join(out), lits


def normalize(text: str) -> str | None:
    """把字符串变成可以比的地址；不是后端地址就返回 None。"""
    if not text.startswith("/api/"):
        return None
    text = text.split("?", 1)[0].split("#", 1)[0]
    # 末尾紧贴着的 ${qs}（前面不是斜杠）是查询参数
    text = re.sub(r"(?<=[^/\x00])\x00[^\x00]*\x00$", "", text)
    text = re.sub(r"\x00[^\x00]*\x00", "{}", text)
    text = text.rstrip("/")
    if not re.fullmatch(r"[\w\-./{}%~:@]+", text):
        return None
    return text


def import_aliases(code: str) -> dict[str, str]:
    """这个文件里，哪些名字是 lib/api 里函数的别名。"""
    names = dict(FUNC_METHOD)
    for m in re.finditer(r"import\s*\{([^}]*)\}\s*from\s*['\"][^'\"]*lib/api['\"]", code):
        for part in m.group(1).split(","):
            bits = part.split()
            if len(bits) == 3 and bits[1] == "as" and bits[0] in FUNC_METHOD:
                names[bits[2]] = FUNC_METHOD[bits[0]]
    return names


_CALL_BEFORE = re.compile(r"([A-Za-z_$][\w$.]*)\s*(?:<[^()]*>)?\s*\(\s*$", re.S)
_OPEN_BEFORE = re.compile(r"\.open\(\s*['\"]([A-Za-z]+)['\"]\s*,\s*$")


def method_of(code: str, lit: Literal, names: dict[str, str]) -> str:
    before = code[max(0, lit.start - 240):lit.start]
    m = _OPEN_BEFORE.search(before)
    if m:
        return m.group(1).upper()
    m = _CALL_BEFORE.search(before)
    if not m:
        return UNKNOWN
    func = m.group(1).split(".")[-1]
    if func in names:
        return names[func]
    if func in ("api", "fetch"):
        # 看这次调用的括号里有没有写 method
        depth, k = 1, lit.end
        while k < len(code) and depth:
            if code[k] in "([{":
                depth += 1
            elif code[k] in ")]}":
                depth -= 1
            k += 1
        mm = re.search(r"method\s*:\s*['\"]([A-Za-z]+)['\"]", code[lit.end:k])
        return mm.group(1).upper() if mm else "GET"
    return UNKNOWN


def extract_calls(src: str, file: str = "") -> list[Call]:
    """一个文件里所有调后端的地方。"""
    code, lits = scan(src)
    names = import_aliases(code)

    # 文件里的地址常量：const base = `/api/...`
    consts: dict[str, str] = {}
    const_starts: set[int] = set()
    for lit in lits:
        if not lit.text.startswith("/api/"):
            continue
        m = re.search(r"(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*$", code[max(0, lit.start - 120):lit.start])
        if m:
            consts[m.group(1)] = lit.text
            const_starts.add(lit.start)

    used_consts: set[str] = set()
    found: list[Call] = []
    for lit in lits:
        text = lit.text
        m = re.match(r"\x00([^\x00]+)\x00", text)
        if m and m.group(1) in consts:                   # `${base}/xxx`
            used_consts.add(m.group(1))
            text = consts[m.group(1)] + text[m.end():]
        elif lit.start in const_starts:
            continue                                     # 常量本身后面再说
        path = normalize(text)
        if path is None:
            continue
        line = src.count("\n", 0, lit.start) + 1
        found.append(Call(file, line, method_of(code, lit, names), path))

    # 没被 `${常量}/…` 接着用的常量，本身就是一个地址（多半当成图片、预览的地址）
    for lit in lits:
        if lit.start not in const_starts:
            continue
        name = next(k for k, v in consts.items() if v == lit.text)
        path = normalize(lit.text)
        if path is None:
            continue
        # 常量自己也可能被直接拿去调：get(base)
        direct = re.search(r"([A-Za-z_$][\w$]*)\s*(?:<[^()]*>)?\s*\(\s*" + re.escape(name) + r"\s*[,)]", code)
        if name in used_consts and not direct:
            continue
        method = names.get(direct.group(1), UNKNOWN) if direct else UNKNOWN
        found.append(Call(file, src.count("\n", 0, lit.start) + 1, method, path))
    return found


def web_calls(root: Path = WEB_SRC) -> list[Call]:
    calls: list[Call] = []
    for path in sorted(root.rglob("*")):
        if path.suffix not in (".ts", ".tsx") or path.name.endswith(".d.ts"):
            continue
        rel = path.relative_to(root).as_posix()
        calls.extend(extract_calls(path.read_text(encoding="utf-8"), rel))
    return calls


# ---------------------------------------------------------------- 后端的接口

def backend_routes() -> list[tuple[str, str]]:
    """create_app() 挂上的全部接口：[(方式, 地址)]。"""
    os.environ.setdefault("JWT_SIGNING_KEY", "contract-check-key-0123456789-abcdefghij")
    os.environ.setdefault("JWT_ALLOW_INSECURE_DEV_KEY", "true")          # 只看有哪些接口，不真的起服务：不用另定管理员口令
    os.environ.setdefault("PASSWORD_ITERATIONS", "1000")
    os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")
    if str(SERVER_DIR) not in sys.path:
        sys.path.insert(0, str(SERVER_DIR))
    from app.core import db as core_db

    core_db.init_engine(core_db.memory_url())
    try:
        from app.main import create_app

        return routes_of(create_app())
    finally:
        core_db.dispose_engine()


def routes_of(app) -> list[tuple[str, str]]:
    out: set[tuple[str, str]] = set()

    def walk(routes, prefix: str) -> None:
        for route in routes:
            inner = getattr(route, "original_router", None)
            if inner is not None:
                # 新版 FastAPI：include_router 进来的接口不摊开，包在一层里，前缀记在 include_context 上
                extra = getattr(getattr(route, "include_context", None), "prefix", "") or ""
                walk(inner.routes, prefix + extra)
                continue
            path = getattr(route, "path", None)
            methods = getattr(route, "methods", None)
            if not path or not methods:
                continue
            for method in methods:
                if method not in ("HEAD", "OPTIONS"):
                    out.add((method, (prefix + path).rstrip("/") or "/"))

    walk(app.routes, "")
    # 再拿接口说明核一遍，免得上面漏了哪种挂法
    try:
        for path, item in app.openapi().get("paths", {}).items():
            for method in item:
                if method.upper() in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                    out.add((method.upper(), path.rstrip("/") or "/"))
    except Exception:  # noqa: BLE001  接口说明生成不出来不影响对照
        pass
    return sorted(out)


# ---------------------------------------------------------------- 比

def _segment_matches(web: str, back: str) -> bool:
    if back.startswith("{") and back.endswith("}"):
        return True
    if "{" in back:                                       # 像 {task_id}.docx
        pattern = re.sub(r"\\\{[^}]*\\\}", "[^/]+", re.escape(back))
        probe = web.replace("{}", "x")
        return re.fullmatch(pattern, probe) is not None
    if "{}" in web:
        pattern = "[^/]+".join(re.escape(p) for p in web.split("{}"))
        return re.fullmatch(pattern, back) is not None
    return web == back


def path_matches(web: str, back: str) -> bool:
    w, b = web.strip("/").split("/"), back.strip("/").split("/")
    for i, seg in enumerate(b):
        if seg.startswith("{") and seg.endswith(":path}"):  # 吃掉后面全部
            return len(w) > i
        if i >= len(w) or not _segment_matches(w[i], seg):
            return False
    return len(w) == len(b)


def _score(web: str, back: str) -> int:
    """写死的段对得越多越好（/api/users/me 应该先对 /api/users/me，而不是 /api/users/{id}）。"""
    return sum(1 for a, b in zip(web.strip("/").split("/"), back.strip("/").split("/")) if a == b)


@dataclass(frozen=True)
class Verdict:
    call: Call
    status: str            # matched / missing / method
    backend: str = ""      # 对上的后端地址
    backend_methods: tuple[str, ...] = ()


def compare(calls: list[Call], routes: list[tuple[str, str]]) -> list[Verdict]:
    by_path: dict[str, set[str]] = defaultdict(set)
    for method, path in routes:
        by_path[path].add(method)
    out: list[Verdict] = []
    for call in calls:
        hits = sorted((p for p in by_path if path_matches(call.path, p)), key=lambda p: -_score(call.path, p))
        if not hits:
            out.append(Verdict(call, "missing"))
            continue
        if call.method == UNKNOWN:
            out.append(Verdict(call, "matched", hits[0], tuple(sorted(by_path[hits[0]]))))
            continue
        ok = [p for p in hits if call.method in by_path[p]]
        if ok:
            out.append(Verdict(call, "matched", ok[0], tuple(sorted(by_path[ok[0]]))))
        else:
            out.append(Verdict(call, "method", hits[0], tuple(sorted(by_path[hits[0]]))))
    return out


# ---------------------------------------------------------------- 写报告

def _page_of(file: str) -> str:
    parts = file.split("/")
    if parts[0] == "pages" and len(parts) > 2:
        return f"pages/{parts[1]}"
    if parts[0] == "pages":
        return "pages（登录、注册等）"
    return parts[0] if len(parts) > 1 else "（最外层）"


def _show(method: str) -> str:
    return "没认出方式" if method == UNKNOWN else method


def render(verdicts: list[Verdict], routes: list[tuple[str, str]]) -> str:
    total = len(verdicts)
    n_ok = sum(v.status == "matched" for v in verdicts)
    n_missing = sum(v.status == "missing" for v in verdicts)
    n_method = sum(v.status == "method" for v in verdicts)
    missing_endpoints = sorted({(v.call.method, v.call.path) for v in verdicts if v.status == "missing"})

    lines = [
        "# 界面接口对照",
        "",
        "这份是程序生成的，不要手改。重新生成：`cd server && uv run python -m tests.contract.web_routes`。",
        "",
        "它看的是 `web/src` 里的源码文字和后端 `create_app()` 挂上的接口，没有真的去点界面；",
        "「对上了」只说明地址和方式都有，不保证请求和返回的字段一样。地址里的 `{}` 是会变的那一段（编号等）。",
        "",
        "## 总数",
        "",
        "| | 数量 |",
        "|---|---|",
        f"| 界面里调后端的地方 | {total} |",
        f"| 对上了 | {n_ok} |",
        f"| 后端还没有 | {n_missing}（不重复的接口 {len(missing_endpoints)} 个） |",
        f"| 方式对不上 | {n_method} |",
        f"| 后端一共有的接口 | {len(routes)} |",
        "",
    ]

    by_page: dict[str, dict[str, list[Verdict]]] = defaultdict(lambda: defaultdict(list))
    for v in verdicts:
        by_page[_page_of(v.call.file)][v.call.file].append(v)

    lines += ["## 各页一览", "", "| 页 | 对上了 | 后端还没有 | 方式对不上 |", "|---|---|---|---|"]
    for page in sorted(by_page):
        vs = [v for group in by_page[page].values() for v in group]
        lines.append(
            f"| {page} | {sum(v.status == 'matched' for v in vs)} | "
            f"{sum(v.status == 'missing' for v in vs)} | {sum(v.status == 'method' for v in vs)} |"
        )
    lines.append("")

    for page in sorted(by_page):
        lines += [f"## {page}", ""]
        for file in sorted(by_page[page]):
            vs = sorted(by_page[page][file], key=lambda v: (v.call.line, v.call.path))
            lines += [f"### {file}", ""]
            for title, status in (("后端还没有", "missing"), ("方式对不上", "method"), ("对上了", "matched")):
                rows = [v for v in vs if v.status == status]
                if not rows:
                    continue
                lines.append(f"**{title}（{len(rows)}）**")
                lines.append("")
                for v in rows:
                    item = f"- 第 {v.call.line} 行 `{_show(v.call.method)} {v.call.path}`"
                    if status == "method":
                        item += f"：后端的 `{v.backend}` 只有 {'、'.join(v.backend_methods)}"
                    elif status == "matched" and (v.backend != v.call.path or v.call.method == UNKNOWN):
                        item += f" → 后端 `{'/'.join(v.backend_methods)} {v.backend}`"
                    lines.append(item)
                lines.append("")

    # 后端有、界面没用到的（桌面端、门户、工具入口用的也在这里，只是列出来备查）
    used = {v.backend for v in verdicts if v.backend}
    unused = sorted({path for _, path in routes if path not in used and path.startswith("/api/")})
    if unused:
        lines += ["## 后端有、界面源码里没找到调用的", "", "桌面端、客户门户用的接口也会落在这里，不一定是多余的。", ""]
        methods: dict[str, list[str]] = defaultdict(list)
        for method, path in routes:
            methods[path].append(method)
        lines += [f"- `{'/'.join(sorted(methods[p]))} {p}`" for p in unused]
        lines.append("")
    return "\n".join(lines)


def run() -> tuple[list[Verdict], list[tuple[str, str]]]:
    routes = backend_routes()
    return compare(web_calls(), routes), routes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="界面和后端的接口对照")
    parser.add_argument("--stdout", action="store_true", help="只打印，不写 docs/界面接口对照.md")
    args = parser.parse_args(argv)
    verdicts, routes = run()
    text = render(verdicts, routes)
    if args.stdout:
        print(text)
    else:
        REPORT.write_text(text, encoding="utf-8")
        n_missing = sum(v.status == "missing" for v in verdicts)
        n_method = sum(v.status == "method" for v in verdicts)
        print(f"写好了 {REPORT}：{len(verdicts)} 处调用，后端还没有 {n_missing} 处，方式对不上 {n_method} 处")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
