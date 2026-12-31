"""出外网的规矩和干活的家伙（照搬老系统 ToolKit.cs 和 ToolClients.cs 里搜索、读网页那部分）。

规矩写在这里，不靠提示词：
- ``is_public_ip`` / ``is_allowed_url``：只许连公网的 http/https（80/443），不带账号密码。
  否则「打开网页」就成了从服务器探内网（数据库、模型服务、云元数据接口）的跳板。
- ``redact``：发到外网的搜索词，把客户名、项目编号、金额换成泛称。宁可搜得粗一点，也不把内部信息送出去。
- ``WebFetcher``：连接那一刻按真实解析出的地址判断（换 DNS 也绕不进内网），每次跳转重新查；
  最多跟 3 次跳转、网页读 3MB、PDF 读 25MB；不走系统代理。
- ``searx_search``：问自己部署的 SearXNG。
"""
from __future__ import annotations

import html as html_lib
import io
import ipaddress
import json
import re
import socket
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable
from urllib.parse import quote, urljoin, urlsplit

import httpx
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.config import settings
from app.core.deps import CurrentUser
from app.tools.base import release_db as _release_db

# 运行参数的键（和老系统同名，导老配置不用改）
CONFIG_SEARX_URL = "assistant.searx_url"
CONFIG_SEARX_ENGINES = "assistant.searx_engines"
CONFIG_PROJECT_NO_PATTERN = "intent.project_no_pattern"
CONFIG_REDACT_NAMES = "assistant.redact_names"        # 另外要隐去的名字，逗号或换行分开（新加的）
DEFAULT_SEARX_URL = "http://searxng:8080"
DEFAULT_SEARX_ENGINES = "bing,360search,baidu,sogou"

runtime_config.register_defaults({
    CONFIG_SEARX_ENGINES: DEFAULT_SEARX_ENGINES,
    CONFIG_PROJECT_NO_PATTERN: r"P-\d{4}-\d+",
})

USER_AGENT = "Mozilla/5.0 (compatible; HTLAB-Assistant/1.0)"

# 测试里换成假的传输层（httpx.MockTransport），就不会真去连外网
http_transport: httpx.BaseTransport | None = None


# ── 只连公网 ─────────────────────────────────────────

_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
_IPV4_COMPATIBLE = ipaddress.IPv6Network("::/96")
_GLOBAL_UNICAST = ipaddress.IPv6Network("2000::/3")     # IPv6 的公网地址现在都在这一段里


def _embedded_ipv4(addr: ipaddress.IPv6Address) -> list[ipaddress.IPv4Address]:
    """IPv6 地址里包着的 IPv4 地址（最后真正连到的是它）：IPv4 映射、IPv4 兼容、NAT64、6to4、Teredo。没包返回空。"""
    if addr.ipv4_mapped is not None:
        return [addr.ipv4_mapped]
    if addr in _NAT64 or addr in _IPV4_COMPATIBLE:
        return [ipaddress.IPv4Address(addr.packed[12:])]
    if addr.sixtofour is not None:
        return [addr.sixtofour]
    return list(addr.teredo or ())          # Teredo 里有两个：中转服务器和对方


def is_public_ip(ip: str | ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """这个地址是不是公网地址。本机、内网、链路本地、运营商 NAT、测试网段、组播和保留地址都不算；
    IPv6 里包着 IPv4 的，拆出来看里面那个。"""
    try:
        addr = ipaddress.ip_address(ip) if isinstance(ip, str) else ip
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        inner = _embedded_ipv4(addr)
        if inner:
            return all(is_public_ip(x) for x in inner)
        if addr not in _GLOBAL_UNICAST:
            return False
    return addr.is_global and not (addr.is_multicast or addr.is_reserved or addr.is_loopback)


def is_allowed_url(url: str) -> bool:
    """网址本身合不合规矩：只认 http/https，不带账号密码，端口只许 80/443。"""
    try:
        u = urlsplit((url or "").strip())
        port = u.port
    except ValueError:
        return False
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    if u.username is not None or u.password is not None or "@" in u.netloc:
        return False
    return port is None or port in (80, 443)


# ── 搜索词隐去内部信息 ───────────────────────────────

_MONEY = re.compile(r"\d+(?:\.\d+)?\s*(?:万元|亿元|元|万|RMB|CNY|USD|美元)", re.IGNORECASE)


def _replace_ci(text: str, needle: str, replacement: str) -> str:
    return re.sub(re.escape(needle), lambda _: replacement, text, flags=re.IGNORECASE)


def redact(text: str, customer_names: Iterable[str], project_nos: Iterable[str],
           project_no_pattern: str | None) -> tuple[str, bool]:
    """把客户名、项目编号、金额换成泛称。返回（换过的话, 有没有换）。"""
    s = text
    for n in sorted({n for n in customer_names if n and len(n) >= 2}, key=len, reverse=True):
        s = _replace_ci(s, n, "某客户")
    for p in sorted({p for p in project_nos if p and len(p) >= 3}, key=len, reverse=True):
        s = _replace_ci(s, p, "某项目")
    if project_no_pattern and project_no_pattern.strip():
        try:
            s = re.sub(project_no_pattern, "某项目", s)
        except re.error:
            pass    # 配置的正则写错了就不用它
    s = _MONEY.sub("某金额", s)
    return s, s != text


# 客户名、项目编号从哪来（老系统 RedactAsync：客户名单 + 项目台账里的客户名、项目编号）：
# 1. 配置里另外写的名字（assistant.redact_names）；
# 2. 组织那块的客户名单（app/modules/org：新增客户、申请通过的都在里面）——这里直接去读；
# 3. 资料信息表里的客户名、项目编号（doc_metadata：从老库导过来的文件带着）——这里直接去读；
# 4. 别的块登记进来的（项目台账写好后登记一个函数）：fn(db, user) -> (客户名列表, 项目编号列表)。
# 读名单出错时不吞：这次搜索不发出去（工具报「出错了」），宁可搜不成也不把没隐去的词发到外网。
SensitiveProvider = Callable[[Session, CurrentUser], tuple[Iterable[str], Iterable[str]]]
_sensitive_providers: list[SensitiveProvider] = []

MAX_SENSITIVE_NAMES = 2000      # 和老系统一样的上限
MAX_SENSITIVE_NOS = 5000


def register_sensitive_terms(fn: SensitiveProvider) -> None:
    """登记一个「哪些词不能出外网」的来源（客户名、项目编号）。可以登记多个。"""
    if fn not in _sensitive_providers:
        _sensitive_providers.append(fn)


def clear_sensitive_terms() -> None:
    """去掉别的块登记进来的来源（自带的两处照读）。"""
    _sensitive_providers.clear()


def _org_customer_names(db: Session, user: CurrentUser) -> list[str] | None:
    """组织那块的客户名单。那块没装返回 None。"""
    try:
        from app.modules.org import service as org_service
    except ImportError:
        return None
    return [n for n in org_service.customer_names(db, user) if n]


def _doc_metadata_terms(db: Session, user: CurrentUser) -> tuple[list[str], list[str]] | None:
    """资料信息表里出现过的客户名、项目编号。资料那块没装返回 None。
    不分公司：多隐去几个词没有坏处，少隐去一个就漏了。"""
    try:
        from app.modules.documents.models import DocMetadata
    except ImportError:
        return None
    from sqlalchemy import select

    names = db.scalars(select(DocMetadata.customer_name).where(DocMetadata.customer_name != "")
                       .distinct().limit(MAX_SENSITIVE_NAMES)).all()
    nos = db.scalars(select(DocMetadata.project_no).where(DocMetadata.project_no.is_not(None), DocMetadata.project_no != "")
                     .distinct().limit(MAX_SENSITIVE_NOS)).all()
    return [n for n in names if n], [n for n in nos if n]


def sensitive_terms(db: Session, user: CurrentUser) -> tuple[list[str], list[str]]:
    """现在知道的、不能出外网的客户名和项目编号。"""
    names: list[str] = [x.strip() for x in re.split(r"[,，\n]+", runtime_config.get_str(db, CONFIG_REDACT_NAMES, ""))
                        if x.strip()]
    nos: list[str] = []
    names.extend(_org_customer_names(db, user) or [])
    found = _doc_metadata_terms(db, user)
    if found is not None:
        names.extend(found[0])
        nos.extend(found[1])
    for fn in list(_sensitive_providers):
        more_names, more_nos = fn(db, user)
        names.extend(more_names)
        nos.extend(more_nos)
    names = list(dict.fromkeys(n.strip() for n in names if n and n.strip()))
    nos = list(dict.fromkeys(n.strip() for n in nos if n and n.strip()))
    return names, nos


def sensitive_gaps() -> list[str]:
    """隐去内部信息现在缺哪些名单（启动时写进日志，让人看得见）。"""
    import importlib.util

    def has(module: str) -> bool:
        try:
            return importlib.util.find_spec(module) is not None
        except (ImportError, ValueError):
            return False

    gaps: list[str] = []
    if not has("app.modules.org.service"):
        gaps.append("联网搜索隐去内部信息：组织那块没装，读不到客户名单。")
    if not has("app.modules.documents.models"):
        gaps.append("联网搜索隐去内部信息：资料那块没装，读不到资料信息表里的客户名、项目编号。")
    if not _sensitive_providers:
        gaps.append("联网搜索隐去内部信息：还没有哪一块登记项目台账里的客户名、项目编号（项目台账还没做）。"
                    "现在只按客户名单、资料信息表、配置 assistant.redact_names 和项目编号样式来隐去；"
                    "台账做好后用 app.tools.outbound.register_sensitive_terms 登记。")
    return gaps


def redactor(db: Session, user: CurrentUser) -> Callable[[str], str]:
    """名单只读一次，返回「隐去内部信息」的函数：一次要处理好几段话（订阅的一串关键词）时用。"""
    names, nos = sensitive_terms(db, user)
    pattern = runtime_config.get_str(db, CONFIG_PROJECT_NO_PATTERN, "")
    return lambda text: redact(text, names, nos, pattern)[0]


def redact_for(db: Session, user: CurrentUser, text: str) -> tuple[str, bool]:
    """按库里现有的客户名、项目编号和配置的项目编号样式，隐去 ``text`` 里的内部信息。返回（换过的话, 有没有换）。"""
    s = redactor(db, user)(text)
    return s, s != text


# ── 网页 → 正文 ──────────────────────────────────────

# 网页是外人写的：几十万个没有收尾的标签，会让「从头到尾找一对」的正则算上几小时，而 Python 的正则算的时候整个后端都停着。
# 所以下面都只往前扫一遍：找一对的自己一步步找（找不到收尾就不再找第二遍），单个标签的先切到最后一个 > 为止（_sub_tags）。
_DROP = re.compile(r"<(script|style|noscript|svg|nav|footer|header|form|iframe)", re.IGNORECASE)
_BLOCK = re.compile(r"<\s*(br|/p|/div|/li|/h[1-6]|/tr|/section|/article|/table|p|li|h[1-6]|tr)\b[^>]*>", re.IGNORECASE)
_CELL_CLOSE = re.compile(r"<\s*/\s*(td|th)\s*>", re.IGNORECASE)
_CELL_OPEN = re.compile(r"<\s*(td|th)\b[^>]*>", re.IGNORECASE)
_TAG = re.compile(r"<[^>]+>")
_TITLE_OPEN = re.compile(r"<title", re.IGNORECASE)
_TITLE_CLOSE = re.compile(r"</title>", re.IGNORECASE)
_SPACES = re.compile("[ \t\r\f\v\u00a0\u3000]+")


def _clean(s: str) -> str:
    return _SPACES.sub(" ", s).strip().strip("|").strip()


def _sub_tags(rx: re.Pattern[str], repl: str, s: str) -> str:
    """换掉一种标签。最后一个 > 之后不会再有完整的标签，先切掉，免得每个没写完的标签都往后找到底。"""
    end = s.rfind(">") + 1
    return rx.sub(repl, s[:end]) + s[end:]


def _title_html(s: str) -> str:
    """第一对 <title>…</title> 中间的东西。第一个开头配不上，后面的也配不上，不用再试。"""
    m = _TITLE_OPEN.search(s)
    start = s.find(">", m.end()) if m else -1
    end = _TITLE_CLOSE.search(s, start + 1) if start >= 0 else None
    return s[start + 1:end.start()] if end else ""


def _drop_comments(s: str) -> str:
    out: list[str] = []
    last = 0
    while (i := s.find("<!--", last)) >= 0 and (j := s.find("-->", i + 4)) >= 0:
        out += [s[last:i], " "]
        last = j + 3
    out.append(s[last:])
    return "".join(out)


def _drop_parts(s: str) -> str:
    """脚本、样式、导航这些标签连里面的东西一起去掉（不管嵌套，遇到第一个收尾就算）。"""
    out: list[str] = []
    last = pos = 0
    gt = -1
    closers: dict[str, re.Pattern[str] | None] = {}       # None = 后面再也没有这种收尾了
    while (m := _DROP.search(s, pos)) is not None:
        pos = m.end()
        if gt < pos:
            gt = s.find(">", pos)
            if gt < 0:
                break
        tag = m.group(1).lower()
        if tag not in closers:
            closers[tag] = re.compile(rf"</{tag}\s*>", re.IGNORECASE)
        closer = closers[tag]
        end = closer.search(s, gt + 1) if closer is not None else None
        if end is None:
            closers[tag] = None
            continue
        out += [s[last:m.start()], " "]
        last = pos = end.end()
    out.append(s[last:])
    return "".join(out)


def extract_text(html: str) -> tuple[str, str]:
    """网页 → (标题, 正文)：去掉脚本、样式、导航这些，留下可读文字。不求完美，够模型读就行。"""
    title = _clean(html_lib.unescape(_sub_tags(_TAG, "", _title_html(html))))
    s = _drop_parts(_drop_comments(html))
    s = _sub_tags(_CELL_OPEN, " ", s)
    s = _CELL_CLOSE.sub(" | ", s)
    s = _sub_tags(_BLOCK, "\n", s)
    s = _sub_tags(_TAG, " ", s)
    s = html_lib.unescape(s)
    lines = [line for line in (_clean(x) for x in s.split("\n")) if len(line) > 1]
    return title, "\n".join(lines)


_LINK = re.compile(r"<a\b", re.IGNORECASE)
_HREF = re.compile(r"\bhref\s*=\s*", re.IGNORECASE)
_HREF_VALUE = re.compile(r"\"([^\"]*)\"|'([^']*)'|([^\s>\"']+)")
MAX_LINKS = 500


def _hrefs(html: str) -> Iterable[str]:
    """每个 <a …> 里的 href。和找成对标签一样只往前扫一遍：一段里找过没有的，不再找第二遍。"""
    pos = 0
    while (m := _LINK.search(html, pos)) is not None:
        end = html.find(">", m.end())
        end = len(html) if end < 0 else end
        pos = end
        for name in _HREF.finditer(html, m.end(), end):
            value = _HREF_VALUE.match(html, name.end())
            if value is not None:
                yield next(g for g in value.groups() if g is not None)
                pos = value.end()
                break


def page_links(html: str, base: str) -> list[str]:
    """网页上的链接（拼成完整网址），只要 http/https 的。"""
    out: dict[str, None] = {}
    for href in _hrefs(html):
        try:
            url = urljoin(base, html_lib.unescape(href).strip())
        except ValueError:
            continue
        if url.startswith(("http://", "https://")):
            out[url] = None
            if len(out) >= MAX_LINKS:
                break
    return list(out)


def pieces(text: str, size: int = 900) -> list[str]:
    """正文切成段（按换行聚合到约 size 字），给排序挑相关段用。"""
    out: list[str] = []
    buf = ""
    for line in text.split("\n"):
        if buf and len(buf) + len(line) > size:
            out.append(buf)
            buf = ""
        if buf:
            buf += "\n"
        buf += line[:size]
    if buf:
        out.append(buf)
    return out


def _bigrams(s: str) -> set[str]:
    t = re.sub(r"\s+", "", (s or "").lower())
    return {t[i:i + 2] for i in range(len(t) - 1)}


def rank_pieces(all_pieces: list[str], focus: str, take: int) -> list[tuple[str, int]]:
    """挑和关注点最相关的几段（按两个字一组的重合数），按原文顺序给回。没有关注点就取开头几段。"""
    f = _bigrams(focus)
    scored = []
    for i, p in enumerate(all_pieces):
        score = float(-i) if not f else len(_bigrams(p) & f) / (max(1, len(p)) ** 0.5)
        scored.append((score, i, p))
    top = sorted(scored, key=lambda x: -x[0])[:take]
    return [(p, i) for _, i, p in sorted(top, key=lambda x: x[1])]


def decode_html(data: bytes, charset: str | None) -> str:
    """按响应头或网页里写的编码解（国内不少网页是 GBK）。"""
    name = charset
    if not name or not name.strip():
        head = data[:4096].decode("ascii", errors="ignore")
        m = re.search(r"charset\s*=\s*[\"']?([\w-]+)", head, re.IGNORECASE)
        name = m.group(1) if m else None
    if name and name.strip():
        try:
            return data.decode(name.strip().strip('"'), errors="replace")
        except LookupError:
            pass
    return data.decode("utf-8", errors="replace")


def is_block_page(html: str) -> bool:
    """网站防火墙的拦截页（状态码常常还是 200）：页面很短、写着拦截。不当正文读。"""
    if len(html) > 20000:
        return False
    text = _sub_tags(_TAG, " ", html)
    return bool(re.search(r"WAF|防火墙|安全狗|云防护|Web应用防护", text, re.IGNORECASE)
                and re.search(r"拦截|阻断|攻击|访问被拒绝|非法请求", text))


def pdf_text(data: bytes, max_pages: int = 60) -> tuple[str, str | None]:
    """PDF 抽文字（按页）。最多读前 60 页；扫描件没有文字层，读不出来就明说。返回（文字, 读不了的原因）。"""
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        total = len(reader.pages)
        parts: list[str] = []
        for n, page in enumerate(reader.pages, start=1):
            if n > max_pages:
                parts.append(f"（后面还有 {total - max_pages} 页没读）")
                break
            parts.append(page.extract_text() or "")
        text = "\n".join(parts).strip()
    except Exception:  # noqa: BLE001 坏文件、加密文件，pypdf 抛的种类很多
        return "", "这个 PDF 打不开（文件损坏或加密）"
    if len(text) < 200:
        return "", "这个 PDF 读不出文字（可能是扫描件）；可以下载后作为附件上传，系统会做文字识别"
    return text, None


# ── 读网页 ───────────────────────────────────────────

class FetchError(Exception):
    """网页打不开：话直接给模型看。"""


@dataclass
class Page:
    url: str
    title: str
    text: str
    note: str | None = None      # 读不了的原因（有它就没有正文）
    links: list[str] = field(default_factory=list)      # 网页上的链接（接着打开它们不用再问用户，见 urlguard.py）


def _system_resolver(host: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as e:
        raise FetchError("这个网址解析不出地址") from e
    seen: list[str] = []
    for info in infos:
        ip = info[4][0].split("%", 1)[0]
        if ip not in seen:
            seen.append(ip)
    return seen


class WebFetcher:
    """只连公网的网页读取器。``resolver`` 和 ``transport`` 测试里可以换成假的。"""

    HTML_CAP = 3 * 1024 * 1024
    PDF_CAP = 25 * 1024 * 1024
    MAX_HOPS = 4

    def __init__(self, *, transport: httpx.BaseTransport | None = None,
                 resolver: Callable[[str, int], list[str]] | None = None) -> None:
        self._transport = transport
        self._resolver = resolver or _system_resolver

    def _client(self) -> httpx.Client:
        # 等连接最多 8 秒；等响应头、等下一段数据各最多 15 秒；不跟跳转（自己一跳一跳查）；不走系统代理
        return httpx.Client(transport=self._transport or http_transport, follow_redirects=False, trust_env=False,
                            timeout=httpx.Timeout(15.0, connect=8.0))

    def _pin(self, url: str) -> tuple[str, dict[str, str], dict[str, Any]]:
        """查这个网址指向哪，全是公网地址才放行；然后钉死连这个地址（防 DNS 换来换去绕进内网）。"""
        u = urlsplit(url)
        host = u.hostname or ""
        port = u.port or (443 if u.scheme == "https" else 80)
        try:
            literal: ipaddress.IPv4Address | ipaddress.IPv6Address | None = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        addrs = [str(literal)] if literal is not None else self._resolver(host, port)
        public = [a for a in addrs if is_public_ip(a)]
        if not public:
            raise FetchError("这个网址指向内网或本机地址，不能打开")
        if len(public) != len(addrs):
            raise FetchError("这个网址解析到了内网地址，不能打开")
        ip = public[0]
        netloc = f"[{ip}]" if ":" in ip else ip
        if u.port is not None:
            netloc += f":{u.port}"
        target = f"{u.scheme}://{netloc}{u.path or '/'}" + (f"?{u.query}" if u.query else "")
        host_header = host if u.port is None else f"{host}:{u.port}"
        extensions: dict[str, Any] = {"sni_hostname": host} if u.scheme == "https" and literal is None else {}
        return target, {"Host": host_header}, extensions

    def fetch(self, url: str) -> Page:
        """打开一个公开网页读正文（PDF 也读）。打不开抛 FetchError；读不了的（要登录、不是网页）在 ``note`` 里说。"""
        url = (url or "").strip()
        if not is_allowed_url(url):
            raise FetchError("只能打开 http/https 的公开网页")
        _release_db()
        with self._client() as client:
            for _ in range(self.MAX_HOPS):
                target, headers, extensions = self._pin(url)
                headers.update({"User-Agent": USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
                                "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5"})
                try:
                    with client.stream("GET", target, headers=headers, extensions=extensions) as resp:
                        if 300 <= resp.status_code < 400 and resp.headers.get("location"):
                            url = urljoin(url, resp.headers["location"])
                            if not is_allowed_url(url):
                                raise FetchError("网页跳转到了不允许的地址")
                            continue
                        return self._read(url, resp)
                except httpx.TimeoutException as e:
                    raise FetchError("等了很久对方没有回应") from e
                except httpx.HTTPError as e:
                    raise FetchError(f"连接失败（{type(e).__name__}）") from e
        raise FetchError("网页跳转次数太多")

    def _read(self, url: str, resp: httpx.Response) -> Page:
        host = urlsplit(url).hostname or ""
        if resp.status_code in (401, 403):
            return Page(url, host, "", "这个网站拒绝了访问（可能要登录，或者不让程序读取）")
        if resp.status_code >= 400:
            raise FetchError(f"网站返回了 {resp.status_code}")
        ctype = resp.headers.get("content-type", "")
        media = ctype.split(";", 1)[0].strip().lower()
        m = re.search(r"charset\s*=\s*[\"']?([\w-]+)", ctype, re.IGNORECASE)
        charset = m.group(1) if m else None
        looks_pdf = "pdf" in media or (media in ("application/octet-stream", "binary/octet-stream")
                                       and urlsplit(url).path.lower().endswith(".pdf"))
        if looks_pdf:
            data = read_capped(resp.iter_bytes(), self.PDF_CAP, seconds=45)    # PDF 大，多等一会儿
            if len(data) >= self.PDF_CAP:
                return Page(url, host, "", "这个 PDF 超过 25MB，读不了；可以下载后作为附件上传")
            text, note = pdf_text(data)
            if note is not None:
                return Page(url, host, "", note)
            first = next((line.strip() for line in text.split("\n") if len(line.strip()) >= 8), host)
            return Page(url, "PDF：" + (first[:80] + "…" if len(first) > 80 else first), text)
        if not ("html" in media or media.startswith("text/") or not media):
            return Page(url, host, "", f"这个链接不是网页（{media}），读不了")
        html = decode_html(read_capped(resp.iter_bytes(), self.HTML_CAP), charset)
        if is_block_page(html):
            return Page(url, host, "", "网站的防火墙把这次访问拦下了（回的是拦截页，不是正文），可以在新窗口打开原网页看")
        if "html" in media or "<html" in html.lower():
            title, text = extract_text(html)
            links = page_links(html, url)
        else:
            title, text, links = "", html, []
        return Page(url, title.strip() or host, text, links=links)


def read_capped(chunks: Iterable[bytes], cap: int, seconds: float = 20) -> bytes:
    """读正文：最多 cap 字节，最多等 seconds 秒。

    等响应头的时限只管到收到响应头为止；正文传到一半对方不再发数据（跨境线路上会有），不限时就一直等下去，
    整条回答卡在「打开网页」这一步出不来。等够了还没传完、或者传到一半断了，都按「打不开」处理。
    """
    deadline = time.monotonic() + seconds
    buf = bytearray()
    try:
        for chunk in chunks:
            buf.extend(chunk)
            if len(buf) >= cap:
                return bytes(buf[:cap])
            if time.monotonic() > deadline:
                raise FetchError(f"等了 {int(seconds)} 秒正文还没传完")
    except httpx.TimeoutException as e:
        raise FetchError(f"等了 {int(seconds)} 秒正文还没传完") from e
    except httpx.HTTPError as e:
        raise FetchError("正文传到一半断了") from e
    return bytes(buf)


_fetcher: WebFetcher | None = None


def get_fetcher() -> WebFetcher:
    global _fetcher
    if _fetcher is None:
        _fetcher = WebFetcher()
    return _fetcher


def set_fetcher(fetcher: WebFetcher | None) -> None:
    """换掉读网页的那个（测试用）；给 None 回到默认。"""
    global _fetcher
    _fetcher = fetcher


class PublicTransport(httpx.BaseTransport):
    """给自己开 ``httpx.Client`` 的地方用（论文库、期刊官网、天气、头像）：和读网页过同一关——只连公网，
    连接那一刻按真实解析出的地址判断，并钉死连这个地址。跟着跳转时每一跳都从这里过，所以每一跳都查。

    不让连的抛 ``httpx.ConnectError``（各处本来就接着 ``httpx.HTTPError``）。用它的 Client 要写 ``trust_env=False``：
    走系统代理的话，连到哪由代理说了算，这里就管不住了。"""

    def __init__(self) -> None:
        # 连接按地址存着复用，两个网站可能在同一个地址上：不留闲着的连接，免得用着甲的证书去连乙
        self._inner: httpx.BaseTransport = get_fetcher()._transport or http_transport or httpx.HTTPTransport(
            trust_env=False, limits=httpx.Limits(max_connections=20, max_keepalive_connections=0))

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        try:
            if not is_allowed_url(url):
                raise FetchError("只能连 http/https 的公开地址")
            target, pinned, extensions = get_fetcher()._pin(url)
        except FetchError as e:
            raise httpx.ConnectError(str(e), request=request) from e
        headers = httpx.Headers(request.headers)
        headers.update(pinned)
        return self._inner.handle_request(httpx.Request(
            request.method, target, headers=headers, stream=request.stream, extensions={**request.extensions, **extensions}))

    def close(self) -> None:
        self._inner.close()


# ── 联网搜索（SearXNG）───────────────────────────────

class SearchUnavailable(Exception):
    """搜索服务连不上、回的不是 JSON。"""


@dataclass
class Hit:
    title: str
    url: str
    snippet: str
    engine: str


@dataclass
class SearchResult:
    hits: list[Hit]
    failed: list[tuple[str, str]]     # 这次没响应、报错的搜索引擎和原因。全挂了和「真没搜到」要分开说


def parse_searx(root: Any, take: int) -> SearchResult:
    failed: list[tuple[str, str]] = []
    if not isinstance(root, dict):
        return SearchResult([], failed)
    for x in root.get("unresponsive_engines") or []:
        if isinstance(x, list) and x:
            failed.append((str(x[0] or ""), str(x[1] or "") if len(x) > 1 else ""))
    results = root.get("results")
    if not isinstance(results, list):
        return SearchResult([], failed)
    hits: list[Hit] = []
    seen: set[str] = set()
    for r in results:
        if not isinstance(r, dict):
            continue
        url = str(r.get("url") or "")
        if not url.lower().startswith("http") or url in seen:
            continue
        seen.add(url)
        hits.append(Hit(str(r.get("title") or ""), url, str(r.get("content") or ""), str(r.get("engine") or "")))
        if len(hits) >= take:
            break
    return SearchResult(hits, failed)


def searx_url(db: Session) -> str:
    """SearXNG 的地址：部署配置 SEARXNG_URL（``settings.searxng_url``）→ 系统设置 assistant.searx_url → 默认 http://searxng:8080。"""
    return settings.searxng_url.strip() or runtime_config.get_str(db, CONFIG_SEARX_URL, DEFAULT_SEARX_URL)


def searx_search(base_url: str, query: str, engines: str, take: int = 8, time_range: str | None = None) -> SearchResult:
    """问 SearXNG。time_range：只要最近多久的（day / week / month / year）。连不上抛 SearchUnavailable。"""
    url = f"{base_url.rstrip('/')}/search?format=json&language=zh-CN&safesearch=0&q={quote(query, safe='')}"
    if engines and engines.strip():
        url += f"&engines={quote(engines, safe='')}"
    if time_range and time_range.strip():
        url += f"&time_range={quote(time_range, safe='')}"
    try:
        _release_db()
        with httpx.Client(transport=http_transport, timeout=httpx.Timeout(20.0, connect=8.0), trust_env=False) as client:
            resp = client.get(url, headers={"User-Agent": USER_AGENT})
            resp.raise_for_status()
            return parse_searx(resp.json(), take)
    except (httpx.HTTPError, json.JSONDecodeError, ValueError) as e:
        raise SearchUnavailable(str(e)) from e


# ── 调公开的接口（PubChem、OpenAlex、欧洲专利局）────

def public_request(method: str, url: str, *, headers: dict[str, str] | None = None, data: dict[str, str] | None = None,
                   seconds: float = 20.0) -> httpx.Response:
    """调一个公开的接口，返回读完了的响应（状态码由调用的地方自己看）。

    和读网页一样过「只连公网」这一关：网址要合规矩，连接那一刻按真实解析出的地址判断，每次跳转重新查。
    连不上、被拦下抛 FetchError。
    """
    url = (url or "").strip()
    if not is_allowed_url(url):
        raise FetchError("只能连 http/https 的公开地址")
    fetcher = get_fetcher()
    transport = fetcher._transport or http_transport
    _release_db()
    with httpx.Client(transport=transport, follow_redirects=False, trust_env=False,
                      timeout=httpx.Timeout(seconds, connect=8.0)) as client:
        for _ in range(WebFetcher.MAX_HOPS):
            target, pinned, extensions = fetcher._pin(url)
            pinned.update({"User-Agent": USER_AGENT, **(headers or {})})
            try:
                resp = client.request(method, target, headers=pinned, data=data, extensions=extensions)
            except httpx.TimeoutException as e:
                raise FetchError("等了很久对方没有回应") from e
            except httpx.HTTPError as e:
                raise FetchError(f"连接失败（{type(e).__name__}）") from e
            if method.upper() == "GET" and 300 <= resp.status_code < 400 and resp.headers.get("location"):
                url = urljoin(url, resp.headers["location"])
                if not is_allowed_url(url):
                    raise FetchError("接口跳转到了不允许的地址")
                continue
            return resp
    raise FetchError("接口跳转次数太多")
