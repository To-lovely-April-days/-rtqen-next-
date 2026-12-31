"""调内网里那几个干活的服务（照搬老系统 ToolClients.cs / BrowserClient.cs / ImageGenClient.cs / DwsimClient.cs / OpenAiVisionClient.cs）。

- 代码解释器（deploy/sandbox）：``sandbox_run``
- 文件检查和转图（deploy/office）：``office_check`` / ``office_render``
- 公司模型（OpenAI 兼容接口）：``model_chat`` / ``model_see``
- 图像服务（deploy/imagegen）：``image_generate``
- 流程模拟（DWSIM 的无界面版）：``dwsim_call``
- 内置浏览器（deploy/browser）：``Browser``

这些都是我们自己部署在内网的服务，地址在系统设置里配，不过「只连公网」那道关（那道关是给模型点名的网址用的）。
对面大多是 Python 标准库的小服务，分块发的请求体它读不到：所以请求体一律先拼成字节、带着 Content-Length 发。
测试里把 ``http_transport`` 换成 ``httpx.MockTransport`` 就不会真去连。
"""
from __future__ import annotations

import base64
import json
import os
import re
import threading
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin

import httpx
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.config import settings
from app.tools.base import release_db

# 运行参数的键（和老系统同名，导老配置不用改）
CONFIG_SANDBOX_URL = "assistant.sandbox_url"
CONFIG_SANDBOX_TIMEOUT = "assistant.sandbox_timeout"
CONFIG_SANDBOX_AUTO_FIX = "assistant.sandbox_auto_fix"
CONFIG_OFFICE_URL = "pdf.converter_url"
CONFIG_FILE_KEEP_DAYS = "assistant.file.keep_days"
CONFIG_BROWSER_URL = "browser.url"
CONFIG_BROWSER_ALLOW = "browser.allow_hosts"
CONFIG_BROWSER_BLOCK = "browser.block_hosts"
CONFIG_IMAGE_GEN_URL = "assistant.image_gen_url"
CONFIG_DWSIM_URL = "assistant.dwsim_url"
CONFIG_DWSIM_FILES_DIR = "assistant.dwsim_files_dir"
CONFIG_VISION_URL = "vision.url"
CONFIG_VISION_MODEL = "vision.name"
CONFIG_MODEL_URL = "model.chat.url"          # 系统设置里没填过，就用接 goose 的那一组（OPENAI_HOST / GOOSE_MODEL）
CONFIG_MODEL_NAME = "model.chat.name"
CONFIG_MODEL_KEY = "model.chat.api_key"

DEFAULT_SANDBOX_URL = "http://sandbox:8000"
DEFAULT_OFFICE_URL = "http://office:3000/convert"
DEFAULT_BROWSER_URL = "http://browser:8100"
DEFAULT_DWSIM_URL = "http://dwsim:5901"
DEFAULT_DWSIM_FILES_DIR = "/dwsim-files"

# 这一批工具新加的几个开关（老系统没有单独的键）：登记了默认值，系统设置页才认得
runtime_config.register_defaults({
    "assistant.tool.make_ppt": "on",        # 做 PPT（另外还要后台开了 PPT 这种文件：assistant.file.pptx）
    "assistant.tool.browser_look": "on",    # 内置浏览器的「看画面」
    "assistant.tool.remember": "on",        # 记住 / 删记忆（另外还看长期记忆的总开关和本人开没开）
})

# 测试里换成假的传输层
http_transport: httpx.BaseTransport | None = None


class ServiceDown(Exception):
    """服务连不上、太久没回、回的东西读不懂。话是给人看的一句。"""


def _client(seconds: float, connect: float = 8.0) -> httpx.Client:
    # 要等外面的服务了（可能几十秒到十几分钟）：先把数据库连接还回池里，不占着等
    release_db()
    return httpx.Client(transport=http_transport, trust_env=False, follow_redirects=False,
                        timeout=httpx.Timeout(seconds, connect=connect))


def json_body(body: Any) -> tuple[bytes, dict[str, str]]:
    """请求体先拼成字节，带上长度（对面的小服务读不了分块发的）。"""
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    return data, {"Content-Type": "application/json; charset=utf-8", "Content-Length": str(len(data))}


def clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def keep_days(db: Session) -> int:
    return clamp(runtime_config.get_int(db, CONFIG_FILE_KEEP_DAYS, 7), 1, 90)


# ── 代码解释器 ───────────────────────────────────────

@dataclass
class SandFile:
    name: str
    data: bytes


@dataclass
class RunResult:
    stdout: str
    error: str | None
    images: list[str]
    seconds: float
    files: list[SandFile] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


def sandbox_url(db: Session) -> str:
    return runtime_config.get_str(db, CONFIG_SANDBOX_URL, DEFAULT_SANDBOX_URL).strip() or DEFAULT_SANDBOX_URL


def sandbox_timeout(db: Session, low: int = 5, high: int = 120) -> int:
    return clamp(runtime_config.get_int(db, CONFIG_SANDBOX_TIMEOUT, 30), low, high)


def sandbox_run(base_url: str, code: str, timeout_seconds: int, inputs: list[SandFile] | None = None) -> RunResult:
    """在隔离容器里跑一段 Python。``inputs`` 放进 in/（只读）；代码写到 out/ 的文件带回来。连不上抛 ServiceDown。"""
    body, headers = json_body({
        "code": code, "timeout": timeout_seconds,
        "inputs": [{"name": f.name, "data": base64.b64encode(f.data).decode("ascii")} for f in (inputs or [])],
    })
    try:
        with _client(timeout_seconds + 30) as client:
            resp = client.post(f"{base_url.rstrip('/')}/run", content=body, headers=headers)
            resp.raise_for_status()
            r = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        raise ServiceDown("计算环境（沙箱）连不上") from e
    if not isinstance(r, dict):
        raise ServiceDown("计算环境（沙箱）回的东西读不懂")
    files: list[SandFile] = []
    for f in r.get("files") or []:
        if not isinstance(f, dict):
            continue
        try:
            files.append(SandFile(str(f.get("name") or "file"), base64.b64decode(str(f.get("data") or ""))))
        except ValueError:
            continue
    error = r.get("error")
    try:
        seconds = float(r.get("seconds") or 0)
    except (TypeError, ValueError):
        seconds = 0.0
    return RunResult(
        stdout=str(r.get("stdout") or ""),
        error=error if isinstance(error, str) and error else None,
        images=[x for x in (r.get("images") or []) if isinstance(x, str) and x][:3],
        seconds=seconds, files=files,
        skipped=[x for x in (r.get("skipped") or []) if isinstance(x, str) and x],
    )


# ── 文件检查、转图（office 容器）─────────────────────

@dataclass
class CheckResult:
    ok: bool
    problems: list[str]
    info: dict[str, Any] | None
    recalculated: bytes | None = None      # Excel 重算后的那一版（公式带上计算结果，手机预览不再是空白）


def _office_base(db: Session) -> str:
    return runtime_config.get_str(db, CONFIG_OFFICE_URL, "").strip() or DEFAULT_OFFICE_URL


def office_check(db: Session, file_name: str, data: bytes) -> CheckResult | None:
    """检查助手做的文件：能不能打开、Excel 公式重算后有没有错、几页。连不上返回 None（调用的地方只做基本检查）。"""
    try:
        url = urljoin(_office_base(db), "/check")
        with _client(150) as client:
            resp = client.post(url, files={"file": (file_name, data, "application/octet-stream")})
        if resp.status_code >= 300:
            return None
        r = resp.json()
        problems = [str(x) for x in (r.get("problems") or []) if isinstance(x, str) and x]
        info = r.get("info") if isinstance(r.get("info"), dict) else None
        fixed = base64.b64decode(r["recalculated"]) if isinstance(r.get("recalculated"), str) else None
        return CheckResult(not problems, problems, info, fixed)
    except (httpx.HTTPError, ValueError, AttributeError):
        return None


def office_render(db: Session, file_name: str, data: bytes, width: int, max_pages: int) -> tuple[list[bytes], int] | None:
    """每页转一张 JPEG（做好的 PPT 每页预览）。连不上返回 None。"""
    try:
        url = urljoin(_office_base(db), f"/render?width={int(width)}&max={int(max_pages)}")
        with _client(200) as client:
            resp = client.post(url, files={"file": (file_name, data, "application/octet-stream")})
        if resp.status_code >= 300:
            return None
        r = resp.json()
        pages = [base64.b64decode(x) for x in (r.get("pages") or []) if isinstance(x, str) and x]
        pages = [p for p in pages if p]
        total = r.get("total") if isinstance(r.get("total"), int) else len(pages)
        return pages, total
    except (httpx.HTTPError, ValueError, AttributeError):
        return None


# ── 公司模型（OpenAI 兼容接口）───────────────────────

class ModelDown(Exception):
    """模型服务连不上、报错。"""


class VisionDown(Exception):
    """模型不收图片，或者看图接口连不上。"""


def _set_value(db: Session, key: str) -> str:
    """系统设置里 **真的填过** 的值（不算登记的默认值）；没填过给空串。"""
    row = db.get(runtime_config._model(), key)
    v = row.value if row is not None else None
    return (v if isinstance(v, str) else "" if v is None else str(v)).strip()


def _model_endpoint(db: Session) -> tuple[str, str, str]:
    """（地址，带 /v1；模型名；密钥）。

    先看系统设置里填没填（``model.chat.url`` / ``model.chat.name`` / ``model.chat.api_key``，和老系统同名）；
    没填就用接 goose 的那一组（环境变量 OPENAI_HOST / GOOSE_MODEL / OPENAI_API_KEY）；都没有才用登记的默认值。
    """
    from app.goose.settings import goose_settings

    url = _set_value(db, CONFIG_MODEL_URL)
    if not url:
        host = (goose_settings.openai_host or "").strip().rstrip("/")
        if host:
            url = host if host.endswith("/v1") else host + "/v1"
    if not url:
        url = runtime_config.get_str(db, CONFIG_MODEL_URL, "").strip()
    name = (_set_value(db, CONFIG_MODEL_NAME) or (goose_settings.goose_model or "").strip()
            or runtime_config.get_str(db, CONFIG_MODEL_NAME, "").strip())
    key = (_set_value(db, CONFIG_MODEL_KEY) or (goose_settings.openai_api_key or "").strip()
           or runtime_config.get_str(db, CONFIG_MODEL_KEY, "").strip())
    return url.rstrip("/"), name, key


def model_ready(db: Session) -> bool:
    return bool(_model_endpoint(db)[0])


def _chat(url: str, key: str, body: dict[str, Any], seconds: float) -> httpx.Response:
    data, headers = json_body(body)
    if key:
        headers["Authorization"] = f"Bearer {key}"
    with _client(seconds) as client:
        return client.post(f"{url}/chat/completions", content=data, headers=headers)


def _answer(resp: httpx.Response) -> str:
    r = resp.json()
    msg = ((r.get("choices") or [{}])[0] or {}).get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):       # 有的接口把正文拆成几段给
        content = "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return str(content or "")


def model_asker(db: Session):
    """先把模型的地址取好，返回一个不再碰数据库的问话函数（几页 PPT 同时画时在别的线程里用）::

        ask(system, user, max_tokens=2000, temperature=0.2, seconds=120) -> 模型写的全文

    出错抛 ModelDown。
    """
    url, name, key = _model_endpoint(db)

    def ask(system: str, user: str, max_tokens: int = 2000, temperature: float = 0.2, seconds: float = 120) -> str:
        if not url:
            raise ModelDown("没有配置公司模型的地址")
        body = {"model": name, "temperature": temperature, "max_tokens": max_tokens, "stream": False,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        try:
            resp = _chat(url, key, body, seconds)
            resp.raise_for_status()
            return _answer(resp)
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
            raise ModelDown(f"模型服务没有回应（{type(e).__name__}）") from e

    return ask


def model_chat(db: Session, system: str, user: str, *, max_tokens: int = 2000, temperature: float = 0.2,
               seconds: float = 120) -> str:
    """问公司模型一句（不带工具、不思考）：自动改代码、画 PPT 的每一页、翻译都走它。出错抛 ModelDown。"""
    return model_asker(db)(system, user, max_tokens, temperature, seconds)


def model_see(db: Session, image: bytes, content_type: str, instruction: str, *, seconds: float = 120) -> str:
    """看图：消息里带 image_url（base64）。模型不收图（400 / 404 / 422）或连不上抛 VisionDown。"""
    url, name, key = _model_endpoint(db)
    vurl = runtime_config.get_str(db, CONFIG_VISION_URL, "").strip().rstrip("/") or url
    vname = runtime_config.get_str(db, CONFIG_VISION_MODEL, "").strip() or name
    if not vurl:
        raise VisionDown("没有配置看图模型的地址")
    body: dict[str, Any] = {
        "model": vname, "temperature": 0.1, "max_tokens": 900, "stream": False,
        "messages": [
            {"role": "system", "content": instruction},
            {"role": "user", "content": [
                {"type": "text", "text": "请按要求整理这张图片。"},
                {"type": "image_url", "image_url": {"url": f"data:{content_type};base64,{base64.b64encode(image).decode('ascii')}"}},
            ]},
        ],
    }
    # 这个模型不带思考强度时按最高的想：看图要的是照实说，给最低的，再多留些字给它想（想的也算在 max_tokens 里）
    if "glimmer" in vname.lower():
        body["reasoning_effort"] = "low"
        body["max_tokens"] = 900 + 1500
    try:
        resp = _chat(vurl, key, body, seconds)
    except httpx.HTTPError as e:
        raise VisionDown(f"看图接口连不上（{type(e).__name__}）") from e
    if resp.status_code in (400, 404, 422):
        raise VisionDown(f"模型不收图片（HTTP {resp.status_code}）")
    try:
        resp.raise_for_status()
        return _answer(resp)
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
        raise VisionDown(f"看图接口出错（{type(e).__name__}）") from e


# ── 图像服务 ─────────────────────────────────────────

class ImageGenError(Exception):
    """``unavailable``：服务连不上、显存不够这类「这会儿用不了」的；否则是这次请求本身的问题，原话可以交给模型。"""

    def __init__(self, message: str, unavailable: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.unavailable = unavailable


@dataclass
class ImageResult:
    images: list[bytes]
    width: int
    height: int
    seconds: float


def image_gen_url(db: Session) -> str:
    return runtime_config.get_str(db, CONFIG_IMAGE_GEN_URL, "").strip().rstrip("/")


def image_generate(db: Session, prompt: str, image: bytes | None, width: int | None, height: int | None,
                   count: int = 2) -> ImageResult:
    """出图。``image`` 不为空就是在这张图上改；宽高都给才按给的比例出，否则改图跟原图、画图出方图。"""
    base = image_gen_url(db)
    if not base:
        raise ImageGenError("没有配置图像服务", unavailable=True)
    if not base.lower().startswith(("http://", "https://")):
        raise ImageGenError("后台填的图像服务地址不对（要像 http://host.docker.internal:8003 这样）", unavailable=True)
    payload: dict[str, Any] = {"prompt": prompt, "n": count}
    if image is not None:
        payload["image"] = base64.b64encode(image).decode("ascii")
    if width is not None and height is not None:
        payload["width"], payload["height"] = width, height
    data, headers = json_body(payload)
    try:
        with _client(600) as client:
            resp = client.post(base + "/v1/images", content=data, headers=headers)
    except httpx.HTTPError as e:
        raise ImageGenError("图像服务连不上或者太久没回", unavailable=True) from e
    try:
        r = resp.json()
    except ValueError:
        raise ImageGenError(f"图像服务回的不是 JSON（HTTP {resp.status_code}）", unavailable=True) from None
    if resp.status_code >= 300:
        why = str((r or {}).get("error") or f"HTTP {resp.status_code}") if isinstance(r, dict) else f"HTTP {resp.status_code}"
        # 400 是这次的要求或图片有问题；别的（503 显存不够、500）算这会儿用不了
        raise ImageGenError(why, unavailable=resp.status_code != 400)
    images: list[bytes] = []
    for item in (r.get("images") if isinstance(r, dict) else None) or []:
        if not isinstance(item, str) or not item:
            continue
        try:
            images.append(base64.b64decode(item))
        except ValueError:
            continue                    # 这一张坏了就不要
    if not images:
        raise ImageGenError("图像服务没有回图", unavailable=True)

    def num(k: str) -> int:
        v = r.get(k)
        return v if isinstance(v, int) and not isinstance(v, bool) else 0

    seconds = r.get("seconds")
    return ImageResult(images, num("width"), num("height"), float(seconds) if isinstance(seconds, (int, float)) else 0.0)


# ── 流程模拟（DWSIM）─────────────────────────────────

class DwsimError(Exception):
    """``unavailable``：服务连不上（容器没起来、口令不对）；否则是这一步本身的错，原话可以交给模型去改。"""

    def __init__(self, message: str, unavailable: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.unavailable = unavailable


_dwsim_id = 0
_dwsim_lock = threading.Lock()


def dwsim_url(db: Session) -> str:
    return runtime_config.get_str(db, CONFIG_DWSIM_URL, DEFAULT_DWSIM_URL).strip().rstrip("/") or DEFAULT_DWSIM_URL


def dwsim_unwrap(text: str) -> Any:
    """JSON-RPC 回复 → 工具结果（content[0].text 里的 JSON）。工具报错、参数错都抛 DwsimError，带对方的原话。"""
    try:
        r = json.loads(text)
    except ValueError:
        raise DwsimError("流程模拟服务回的不是 JSON", unavailable=True) from None
    if not isinstance(r, dict):
        raise DwsimError("流程模拟服务回的不是 JSON", unavailable=True)
    if isinstance(r.get("error"), dict):
        raise DwsimError(str(r["error"].get("message") or "调用出错"))
    res = r.get("result") if isinstance(r.get("result"), dict) else {}
    content = res.get("content") or []
    inner = str(content[0].get("text") or "{}") if content and isinstance(content[0], dict) else "{}"
    try:
        val: Any = json.loads(inner)
    except ValueError:
        val = inner
    if res.get("isError") is True:
        raise DwsimError(str(val.get("error") or inner) if isinstance(val, dict) else inner)
    return val


def dwsim_call(base_url: str, tool: str, args: dict[str, Any]) -> Any:
    """调 DWSIM 的一个工具：POST /mcp 发 JSON-RPC 的 tools/call，口令（部署配置 DWSIM_TOKEN）放 X-MCP-Token。"""
    global _dwsim_id
    with _dwsim_lock:
        _dwsim_id += 1
        call_id = _dwsim_id
    data, headers = json_body({"jsonrpc": "2.0", "id": call_id, "method": "tools/call",
                               "params": {"name": tool, "arguments": args}})
    token = settings.dwsim_token_value
    if token:
        headers["X-MCP-Token"] = token
    try:
        with _client(180) as client:
            resp = client.post(base_url.rstrip("/") + "/mcp", content=data, headers=headers)
    except httpx.HTTPError as e:
        raise DwsimError("流程模拟服务连不上（dwsim 容器没起来？）", unavailable=True) from e
    if resp.status_code == 401:
        raise DwsimError("流程模拟服务的口令不对（DWSIM_TOKEN 两边要一致）", unavailable=True)
    if resp.status_code >= 300:
        raise DwsimError(f"流程模拟服务出错（HTTP {resp.status_code}）", unavailable=True)
    return dwsim_unwrap(resp.text)


# ── 内置浏览器 ───────────────────────────────────────

class BrowserError(Exception):
    """浏览器那边回了错（网页打不开、找不到编号、超过上限……），话是给人看的一句。"""

    def __init__(self, message: str, status: int = 500) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass
class TabInfo:
    tab: str
    url: str
    title: str
    rev: int = 0


@dataclass
class Download:
    id: str
    name: str
    size: int
    ok: bool
    note: str | None
    tab: str | None


def _tab_info(r: dict[str, Any]) -> TabInfo:
    rev = r.get("rev")
    return TabInfo(str(r.get("tab") or ""), str(r.get("url") or ""), str(r.get("title") or ""),
                   rev if isinstance(rev, int) else 0)


# 浏览器环境、标签、下载的编号要拼进地址里：只认字母、数字、- 和 _。别的一律不认——
# 不然「../../别人的对话/t/标签」这种写法会被当成路径，够到别人的浏览器；带 ? # 的会把后半截地址截掉。
_BROWSER_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def browser_id_ok(value: Any) -> bool:
    return isinstance(value, str) and _BROWSER_ID.fullmatch(value) is not None


def _bid(value: Any, what: str) -> str:
    if not browser_id_ok(value):
        raise BrowserError(f"没有这个{what}", 404)
    return value


class Browser:
    """内置浏览器容器的客户端。每条对话一个浏览器环境，用对话编号当钥匙。

    对话编号、标签号、下载编号进地址之前都过一遍 ``_bid``（只认字母数字和 - _）。"""

    def __init__(self, db: Session) -> None:
        self.base = runtime_config.get_str(db, CONFIG_BROWSER_URL, DEFAULT_BROWSER_URL).strip().rstrip("/") or DEFAULT_BROWSER_URL
        self.allow_hosts = [h.strip() for h in runtime_config.get_str(db, CONFIG_BROWSER_ALLOW, "").split(",") if h.strip()]
        self.extra_block = [h.strip() for h in runtime_config.get_str(db, CONFIG_BROWSER_BLOCK, "").split(",") if h.strip()]

    def _send(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        content: bytes | None = None
        headers: dict[str, str] = {}
        if body is not None:
            content, headers = json_body(body)
        try:
            with _client(90) as client:
                resp = client.request(method, self.base + path, content=content, headers=headers)
        except httpx.HTTPError as e:
            raise BrowserError("内置浏览器连不上（browser 容器没起来？）", 503) from e
        try:
            r = resp.json() if resp.text.strip() else {}
        except ValueError:
            r = {}
        if not isinstance(r, dict):
            r = {}
        if resp.status_code >= 300:
            raise BrowserError(str(r.get("error") or "浏览器出错了"), resp.status_code)
        return r

    def open(self, sid: str, url: str, tab: str | None) -> TabInfo:
        if tab is not None:
            _bid(tab, "标签")
        return _tab_info(self._send("POST", f"/s/{_bid(sid, '对话')}/open", {"url": url, "tab": tab, "allow": self.allow_hosts}))

    def tabs(self, sid: str) -> tuple[bool, list[TabInfo]]:
        """这条对话的浏览器还开着没有、开着哪些标签。"""
        r = self._send("GET", f"/s/{_bid(sid, '对话')}/tabs")
        tabs = [_tab_info(t) for t in r.get("tabs") or [] if isinstance(t, dict)]
        return r.get("alive") is True, tabs

    def read(self, sid: str, tab: str) -> dict[str, Any]:
        return self._send("POST", f"/s/{_bid(sid, '对话')}/t/{_bid(tab, '标签')}/read", {})

    def act(self, sid: str, tab: str, action: str, n: int | None, text: str | None, value: str | None,
            submit: bool) -> TabInfo:
        return _tab_info(self._send("POST", f"/s/{_bid(sid, '对话')}/t/{_bid(tab, '标签')}/act",
                                    {"action": action, "n": n, "text": text, "value": value, "submit": submit}))

    def input(self, sid: str, tab: str, body: dict[str, Any]) -> TabInfo:
        """用户自己在画面上点、打字、按键、滚动。"""
        return _tab_info(self._send("POST", f"/s/{_bid(sid, '对话')}/t/{_bid(tab, '标签')}/input", body))

    def close_tab(self, sid: str, tab: str) -> None:
        self._send("DELETE", f"/s/{_bid(sid, '对话')}/t/{_bid(tab, '标签')}")

    def shot_rev(self, sid: str, tab: str) -> tuple[bytes, int] | None:
        """截图和它是页面的第几版（面板靠版本号知道画面变了没有）。网页关了、连不上返回 None。"""
        if not browser_id_ok(sid) or not browser_id_ok(tab):
            return None
        try:
            with _client(60) as client:
                resp = client.get(self.base + f"/s/{sid}/t/{tab}/shot")
        except httpx.HTTPError:
            return None
        if resp.status_code >= 300 or not resp.content:
            return None
        try:
            rev = int(resp.headers.get("X-Rev") or 0)
        except ValueError:
            rev = 0
        return resp.content, rev

    def shot(self, sid: str, tab: str) -> bytes | None:
        r = self.shot_rev(sid, tab)
        return r[0] if r is not None else None

    def stream_url(self, sid: str, tab: str) -> str:
        """实时画面（MJPEG）在浏览器容器上的地址。"""
        return self.base + f"/s/{_bid(sid, '对话')}/t/{_bid(tab, '标签')}/stream"

    def take_download(self, sid: str, download_id: str) -> tuple[str, bytes]:
        """把网页下载的那个文件取过来：文件名、内容。"""
        path = f"/s/{_bid(sid, '对话')}/downloads/{_bid(download_id, '下载的文件')}"
        try:
            with _client(120) as client:
                resp = client.get(self.base + path)
        except httpx.HTTPError as e:
            raise BrowserError("内置浏览器连不上（browser 容器没起来？）", 503) from e
        if resp.status_code >= 300:
            raise BrowserError("这个下载的文件已经没了", resp.status_code)
        name = "download"
        raw = resp.headers.get("X-File-Name")
        if raw:
            try:
                name = base64.b64decode(raw).decode("utf-8") or name
            except (ValueError, UnicodeDecodeError):
                pass
        return name, resp.content

    def drop_download(self, sid: str, download_id: str) -> None:
        self._send("DELETE", f"/s/{_bid(sid, '对话')}/downloads/{_bid(download_id, '下载的文件')}")

    def downloads(self, sid: str) -> list[Download]:
        r = self._send("GET", f"/s/{_bid(sid, '对话')}/downloads")
        out: list[Download] = []
        for d in r.get("downloads") or []:
            if not isinstance(d, dict) or not d.get("id"):
                continue
            size = d.get("size")
            out.append(Download(str(d["id"]), str(d.get("name") or "download"), size if isinstance(size, int) else 0,
                                d.get("ok") is True, d.get("note") if isinstance(d.get("note"), str) else None,
                                d.get("tab") if isinstance(d.get("tab"), str) else None))
        return out
