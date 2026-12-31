"""「商机线索」的纯逻辑（照搬老系统 LeadRules.cs）：拿什么去搜、搜到的网页哪些直接不要、让模型怎么判断是不是线索、
同一条公告怎么认出来、公告日期怎么认。

来源是系统自己的联网搜索，不直接去招标网站取：2026-12-30 在公司服务器上试过，中国政府采购网第一次请求就回「访问过于频繁」、
采购意向公开系统要过浏览器验证，都是不收程序的访问；用联网搜索搜「关键词 + 招标公告」这类，一个月能搜到几十条真公告。
"""
from __future__ import annotations

import calendar
import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Iterable, Sequence
from urllib.parse import unquote, urlsplit

# 没在后台填关键词时用的（按公司做的设备定的）
DEFAULT_KEYWORDS = "反应釜,高压釜,聚合装置,合成装置,中试装置,加氢装置,评价装置"
MAX_KEYWORDS = 12
# 每个关键词配这几种说法各搜一次
KINDS = ("招标公告", "采购公告", "采购意向", "环境影响评价 公示")
# 公告日期比这还早的不要（搜索引擎会混进老的，十年前的都有；日期怎么认见 guess_date、page_date）
MAX_AGE_DAYS = 60

# 线索的种类。tender 正在买（招标、采购、竞价）/ plan 打算买（采购意向、计划）/ award 已经定了卖家（中标、成交）/ eia 要上新项目（环评公示）
TYPES = ("tender", "plan", "award", "eia")

_SPLIT = re.compile(r"[,，、;；\n\r]")


def keywords(raw: str | None) -> list[str]:
    source = raw if raw is not None and raw.strip() else DEFAULT_KEYWORDS
    out: list[str] = []
    for part in _SPLIT.split(source):
        k = part.strip()
        if 2 <= len(k) <= 20 and k not in out:
            out.append(k)
    out = out[:MAX_KEYWORDS]
    return out if out else keywords(DEFAULT_KEYWORDS)


def queries(words: Sequence[str]) -> list[tuple[str, str]]:
    """这一轮要搜的：每个关键词 × 每种说法。返回（关键词, 搜索词）。"""
    return [(k, f"{k} {kind}") for k in words for kind in KINDS]


# 转载公告的聚合站：标题和摘要里有谁在买、买什么，但看全文多半要登录或付费。照样收，页面上标明是转载站
_AGGREGATORS = (
    "bidcenter", "qianlima", "zhaobiao", "chinabidding", "bidnews", "okcis", "jianyu360", "cecbid", "bidizhaobiao", "zbytb", "ebnew",
    "infobidding", "bidchance", "gc-zb", "zgazxxw", "tiepayun", "bidradar", "zhaobiaoziyuan",
)
# 直接不要的：卖设备的、电商、问答、文库、搜索引擎自己的页面
_NOISE = (
    "1688.com", "alibaba", "taobao", "tmall", "jd.com", "51sole", "app17", "jobui", "coatingol", "hc360", "made-in-china", "china.cn", "b2b",
    "baidu.com", "so.com", "sogou.com", "bing.com", "zhihu.com", "sohu.com", "163.com", "sina.com", "qq.com", "douyin", "bilibili",
    "book118", "docin", "doc88", "wenku", "instrument.com.cn", "chem17", "hbzhan", "huangye88", "11467.com", "qcc.com", "tianyancha", "aiqicha",
)

# 转载站上按关键词、按地区、按供应商凑出来的汇总页，不是哪一条公告（都是用户 2026-12-30 贴回来的清单里真出现过的）：
# 千里马 /gjxx/、采招网 zbkeyw- 和 /gys/、比比招标网 /sk…
_LISTING_PATHS = (("qianlima", "/gjxx/"), ("bidcenter", "/zbkeyw-"), ("bidcenter", "/gys/"), ("bibenet", "/sk"))
_INDEX_FILE = re.compile(r"^(?:index|default|list)\.[a-z]{2,5}$", re.IGNORECASE)
# 网站名字里的字眼（「新疆石化招标采购网-中国石化新疆公司物资采购网」）：看标题有没有公告的字眼之前先去掉
_SITE_NAME = re.compile("招标采购网|招标网|采购网|交易网|交易平台|交易中心")
# 一条公告的标题里总会有的字眼。标题很短、又一个都没有的（「唐山市行政审批局」「盛虹石化产业集团」），只是个单位或网站的页面
_NOTICE_WORD = re.compile(
    "公告|公示|招标|采购|中标|成交|询价|询比|比价|比选|竞价|竞争性|磋商|谈判|意向|预告|计划|项目|环评|环境影响|受理|批复|选商|结果|需求|工程")


def _absolute(url: str | None):  # noqa: ANN202
    """是个完整的网址就给拆开的结果，不是返回 None。"""
    try:
        u = urlsplit((url or "").strip())
    except ValueError:
        return None
    if not u.scheme or not u.netloc or not u.hostname:
        return None
    return u


def is_listing(url: str | None, title: str | None) -> bool:
    """这个网页是栏目页、汇总页、首页，不是某一条公告：网址以 / 结尾又不带文章编号的、index 这类的、转载站的汇总页，
    标题很短、只是个网站或单位名字的（去掉「招标网」这类字眼以后，一个公告的字眼都没有）。
    这些不交给模型判，已经存着的也清掉（模型判的时候会把它们放进来，清单里有十来条）。"""
    u = _absolute(url)
    if u is not None:
        host = (u.hostname or "").lower()
        path = u.path or "/"
        low_path = path.lower()
        if any(h in host and p in low_path for h, p in _LISTING_PATHS):
            return True
        last = path.rstrip("/").split("/")[-1]
        if not u.query:
            if not last or _INDEX_FILE.match(last):                       # 首页、index.html
                return True
            # 以 / 结尾的目录：最后一段既没有五位以上的编号、也不是一长串字符，就是栏目
            if path.endswith("/") and len(last) < 12 and not re.search(r"\d{5}", last):
                return True
    t = (title or "").strip()
    if not t:
        return False
    rest = _SITE_NAME.sub("", t)
    return len(rest) <= 20 and not _NOTICE_WORD.search(rest)


def site_kind(host: str) -> str:
    """这个网站算哪一类：official 官方（政府、学校、研究院所）/ aggregator 转载站 / other 别的。"""
    h = host.lower()
    if any(a in h for a in _AGGREGATORS):
        return "aggregator"
    if h.endswith((".gov.cn", ".edu.cn", ".ac.cn", ".cas.cn", ".org.cn")):
        return "official"
    return "other"


def is_noise(host: str) -> bool:
    h = host.lower()
    return any(n in h for n in _NOISE)


def id_of(url: str) -> str:
    """网页的固定编号（按地址算，「L + 12 位数字」）。同一个地址不重复收。"""
    u = url.strip().lower()
    at = u.find("#")
    if at >= 0:
        u = u[:at]
    u = u.replace("https://", "").replace("http://", "").rstrip("/")
    if u.startswith("www."):
        u = u[4:]
    if u.startswith("m."):
        u = u[2:]
    digest = hashlib.sha256(u.encode("utf-8")).digest()
    return "L" + f"{int.from_bytes(digest[:8], 'little') % 1_000_000_000_000:012d}"


_SITE_SUFFIX = re.compile(r"[\-_—|｜·\s]+[^\-_—|｜·]{2,14}(网|平台|中心|标讯|官网|信息网)\s*$")


def title_key(title: str) -> str:
    """同一条公告在几个网站上各有一份，标题大同小异：去掉结尾的「- 某某网」和标点空格，剩下的一样就算同一条。"""
    t = title.strip()
    for _ in range(2):
        t = _SITE_SUFFIX.sub("", t)
    t = "".join(ch for ch in t if ch.isalpha() or unicodedata.category(ch) == "Nd").lower()
    return t[:40]


# ── 日期 ─────────────────────────────────────────────────

_CN_DATE = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
# 分隔的除了 - / . 还有长横线：漳州市政府网站的发布时间写的是「2026—12—21 10:08」
_ISO_DATE = re.compile(r"(?<!\d)((?:19|20)\d{2})[-/.—–－](\d{1,2})[-/.—–－](\d{1,2})(?!\d)")
_EXACT = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


def _iso(d: date) -> str:
    return d.isoformat()


def _ymd(y: int, mo: int, d: int) -> date | None:
    if 1 <= mo <= 12 and 1 <= d <= calendar.monthrange(y, mo)[1]:
        return date(y, mo, d)
    return None


def _day(m: re.Match[str]) -> date | None:
    return _ymd(int(m.group(1)), int(m.group(2)), int(m.group(3)))


def parse_exact(s: str | None) -> date | None:
    """正好写成 2026-12-03 这样的才认。"""
    m = _EXACT.match(s or "")
    if not m:
        return None
    y = int(m.group(1))
    return _ymd(y, int(m.group(2)), int(m.group(3))) if y >= 1 else None


def find_date(text: str | None) -> str:
    """从一段字里找公告日期，写成 2026-12-03；找不到返回空。日期不像真的（月、日不对）也返回空。"""
    if not text:
        return ""
    m = _CN_DATE.search(text) or _ISO_DATE.search(text)
    d = _day(m) if m else None
    return _iso(d) if d else ""


def _date_at(s: str, at: int) -> date | None:
    """这段字从第 at 个字起正好是一个日期，就返回它。"""
    if at >= len(s):
        return None
    m = _CN_DATE.match(s, at) or _ISO_DATE.match(s, at)
    return _day(m) if m else None


def dates(text: str | None) -> list[date]:
    """一段字里写着的所有日期（年月日齐全的），按出现的先后。"""
    if not text:
        return []
    found: list[tuple[int, date]] = []
    for pattern in (_CN_DATE, _ISO_DATE):
        for m in pattern.finditer(text):
            d = _day(m)
            if d is not None:
                found.append((m.start(), d))
    found.sort(key=lambda x: x[0])
    return [d for _, d in found]


def too_old(day: str, today: date) -> bool:
    """这个日期是不是太早了（早于今天往前 MAX_AGE_DAYS 天）。空的、读不懂的不算早：
    没认出日期的另有说法（见 guess_date），不在这里放行或丢掉。"""
    d = parse_exact(day)
    return d is not None and d < today - timedelta(days=MAX_AGE_DAYS)


# ── 公告日期到底是哪天 ──
# 搜索时带了「只要最近一个月」，但搜索引擎（现在只有 360 在出结果）是按它自己记的网页时间筛的，十年前的老网页照样混进来；
# 它也不给发布日期。所以日期要自己认，认的先后：网址里的日期 → 标题和摘要里的 → 标题里写的年份 → 打开原文读（service 去取，这里只管读）。
# 都认不出来的不当成新的：照样收，但排在最后、标明「没认出日期」，不算进「近 7 天」。

@dataclass(frozen=True)
class DateGuess:
    """认出来的公告日期和它是从哪认的。by：url 网址 / text 标题和摘要 / title 标题里的年份（只用来判太早）/ page 原文 / none 都试过了没认出来。"""

    date: str
    by: str


_URL_YMD = re.compile(r"(?<!\d)((?:19|20)\d{2})[-/_.]?(0[1-9]|1[0-2])[-/_.]?(0[1-9]|[12]\d|3[01])(?!\d)")
_URL_YMD_LOOSE = re.compile(r"(?<!\d)((?:19|20)\d{2})([-/_.])(\d{1,2})\2(\d{1,2})(?!\d)")


def url_date(url: str, today: date) -> str:
    """网址里带的发布日期：政府、学校网站的地址里多半有（…/201603/t20160321_123.html、…/art/2016/3/21/art_1.html、…/2016/0321/c1a2/page.htm）。
    只看路径，不看问号后面的（那里常是版本号、时间戳）；年份早于 2000、晚于今天的不认；有几个取最靠后的。没有返回空。"""
    u = _absolute(url)
    if u is None:
        return ""
    path = unquote(u.path or "/")
    found: list[tuple[int, date]] = []
    for m in _URL_YMD.finditer(path):
        d = _day(m)
        if d is not None:
            found.append((m.start(), d))
    for m in _URL_YMD_LOOSE.finditer(path):
        d = _ymd(int(m.group(1)), int(m.group(3)), int(m.group(4)))
        if d is not None:
            found.append((m.start(), d))
    latest = today + timedelta(days=1)
    ok = sorted((x for x in found if x[1].year >= 2000 and x[1] <= latest), key=lambda x: x[0])
    return _iso(ok[-1][1]) if ok else ""


_AGO = re.compile(r"^\s*(?:(\d{1,3})\s*(分钟|小时|天|周|个月|年)前|(今天|昨天|前天))")


def _add_months(d: date, months: int) -> date:
    total = d.year * 12 + (d.month - 1) + months
    y, mo = divmod(total, 12)
    mo += 1
    return date(y, mo, min(d.day, calendar.monthrange(y, mo)[1]))


def ago_date(snippet: str | None, today: date) -> date | None:
    """摘要开头搜索引擎标的「7天前」「3小时前」「昨天」，算成哪一天。只认开头的；正文里的「三天前」不是网页的时间。"""
    m = _AGO.match(snippet or "")
    if not m:
        return None
    if m.group(3):
        return today - timedelta(days={"昨天": 1, "前天": 2}.get(m.group(3), 0))
    n = int(m.group(1))
    unit = m.group(2)
    if unit == "分钟":
        return today
    if unit == "小时":
        return today - timedelta(days=n // 24)
    if unit == "天":
        return today - timedelta(days=n)
    if unit == "周":
        return today - timedelta(days=7 * n)
    if unit == "个月":
        return _add_months(today, -n)
    return _add_months(today, -12 * n)


def text_date(title: str | None, snippet: str | None, model_date: str | None, today: date) -> str:
    """从标题和摘要里认公告日期。模型给的日期，要标题或摘要里真的写着才认（它偶尔会自己编一个）；
    不然用摘要开头搜索引擎标的那个；再不然用里面不晚于今天的最新的一个（截止日期在以后，不是公告日期）。没有返回空。"""
    latest = today + timedelta(days=1)
    ago = ago_date(snippet, today)
    in_text = dates(title) + dates(snippet)
    md = parse_exact(model_date)
    if md is not None and md <= latest and (md in in_text or ago == md):
        return _iso(md)
    if ago is not None:
        return _iso(ago)
    lead = _date_at((snippet or "").lstrip(), 0)
    if lead is not None and lead <= latest:
        return _iso(lead)
    past = [d for d in in_text if d <= latest]
    return _iso(max(past)) if past else ""


_TITLE_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*年(?!产)")


def title_year(title: str | None) -> int:
    """标题里写的年份里最晚的一个（「2019年度设备采购」「2023-2024年框架协议」算 2024）；「年产 2000 吨」这类不算。没有返回 0。"""
    years = [int(m.group(1)) for m in _TITLE_YEAR.finditer(title or "")]
    return max(years) if years else 0


def guess_date(url: str, title: str | None, snippet: str | None, model_date: str | None, today: date) -> DateGuess:
    """不打开原文能认出的公告日期：先看网址，再看标题和摘要；都没有、而标题里写的年份是前年或更早的，按那一年的年底算（只为判它太早）。
    都认不出来返回空（by 也是空），由 service 决定要不要打开原文读。"""
    u = url_date(url, today)
    if u:
        return DateGuess(u, "url")
    year = title_year(title)
    if 0 < year < today.year - 1:
        return DateGuess(f"{year:04d}-12-31", "title")
    t = text_date(title, snippet, model_date, today)
    return DateGuess(t, "text") if t else DateGuess("", "")


_META_TAG = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_META_NAME = re.compile(r"\b(?:name|property|itemprop)\s*=\s*[\"']?([\w:.\-]+)", re.IGNORECASE)
_META_CONTENT = re.compile(r"\bcontent\s*=\s*[\"']([^\"']*)[\"']", re.IGNORECASE)
# 网页自己标发布时间的几种写法。PubDate 是政府网站统一要求写的
_META_DATE_NAMES = frozenset((
    "pubdate", "publishdate", "publish_date", "publish-date", "publishtime", "publish_time", "publishedtime", "firstpublishedtime", "datepublished",
    "article:published_time", "og:published_time", "og:release_date", "weibo:article:create_at", "dc.date", "dcterms.date", "dcterms.issued",
))
# 网页里夹带的数据写的发布时间：给搜索引擎看的那段说明（schema.org 的 datePublished），或者网页自己带的一段数据（剑鱼标讯写的是 publishtime）。
# 引号前面可能带反斜杠（数据是塞在脚本里的一段字）
_JSON_DATE = re.compile(
    r'\\?"(?:datePublished|dateCreated|uploadDate|publishtime|publish_time|publishdate|publish_date|pubdate|pubtime|releasetime|release_time)\\?"'
    r'\s*:\s*\\?"\s*(?=(?:19|20)\d{2})', re.IGNORECASE)
# 论坛的帖子（环评爱好者网 eiafans.com 这类）：「发表于 2020-9-24 17:27」，近几天的帖子日期藏在 title 里（<span title="2026-12-28 10:00:00">前天 10:00</span>）。
# 一页里第一个是楼主发帖的时间
_POSTED_AT = re.compile(r"发表于\s*(?:<span\b[^>]*?\btitle\s*=\s*[\"'])?\s*(?=(?:19|20)\d{2})", re.IGNORECASE)
_LABELED = re.compile(
    r"(?:发布时间|发布日期|发文日期|发稿时间|发稿日期|成文日期|公示时间|公示日期|公告时间|公告日期|信息时间|信息日期|发表时间|发帖时间|发表于|发布于)"
    r"\s*[:：]?\s*(?=(?:19|20)\d{2})")
# 说得含糊的：光写「日期：」「时间：」「更新时间：」。有的网站这后面填的是打开网页的那一刻，所以排在最后认
_LABELED_WEAK = re.compile(r"(?:更新时间|更新日期|(?<![\u4e00-\u9fff])(?:时间|日期))\s*[:：]?\s*(?=(?:19|20)\d{2})")

_FORM_TAG = re.compile(r"</?form\b[^>]*>", re.IGNORECASE)


def unwrap(html: str) -> str:
    """认日期前先把 form 这层壳去掉（里面的字留着）。不少学校、政府的网站把整篇正文包在一个 form 里，
    抽正文的时候 form 是整块丢掉的，正文连同「发布日期：」就全没了（华侨大学土木工程学院的采购公告就是这样没认出日期）。"""
    return _FORM_TAG.sub("", html)


def _claimed(html: str, body: str, latest: date) -> date | None:
    """网页自己说的发布日期，没说返回 None。认的先后：meta 里的 PubDate 这类 → 网页里夹带的数据写的 datePublished、publishtime →
    论坛帖子的「发表于」→ 正文里「发布时间：」「发布日期：」后面的 → 正文里光写「日期：」「时间：」「更新时间：」后面的。晚于 latest 的不认。"""
    for tag in _META_TAG.finditer(html):
        n = _META_NAME.search(tag.group(0))
        if not n or n.group(1).lower() not in _META_DATE_NAMES:
            continue
        c = _META_CONTENT.search(tag.group(0))
        if c:
            d = _date_at(c.group(1).lstrip(), 0)
            if d is not None and d <= latest:
                return d
    for pattern in (_JSON_DATE, _POSTED_AT):
        for m in pattern.finditer(html):
            d = _date_at(html, m.end())
            if d is not None and d <= latest:
                return d
    for label in (_LABELED, _LABELED_WEAK):
        for m in label.finditer(body):
            d = _date_at(body, m.end())
            if d is not None and d <= latest:
                return d
    return None


def page_date(html: str | None, text: str | None, today: date) -> str:
    """从原文里读公告日期。html 是网页原样，text 是去掉标签后的正文。

    先看网页自己说的发布日期（见 _claimed）。说的是近的、正文里别的日期却全都比它早一年以上，就不信它，按正文里最新的那个算：
    有的网站「日期：」后面填的是打开网页的那一刻（pxlihua.com 一条 2013 年的招标公告就这样被当成了当天的，用户 2026-12-30 发来截图），
    也有多年以后才转载的。真的新公告，正文里总有报名、开标、公示这些近的或者以后的日期。
    网页没说发布日期的：正文里的日期全都太早（一个近的都没有），那它就是旧网页，取其中最新的一个；
    有近的日期又说不清哪个是发布日期的（旁边常挂着别的新闻的日期），返回空，不乱猜。晚于今天的日期不当发布日期。"""
    latest = today + timedelta(days=1)
    body = text or ""
    every = dates(body)
    said = _claimed(html or "", body, latest)
    if said is not None:
        others = [d for d in every if d != said]
        if not too_old(_iso(said), today) and others and max(others) < _add_months(said, -12):
            return _iso(max(others))
        return _iso(said)
    past = [d for d in every if d <= latest]
    return _iso(max(past)) if past and too_old(_iso(max(past)), today) else ""


# ── 交给模型判 ───────────────────────────────────────────

@dataclass(frozen=True)
class Candidate:
    """交给模型判断的一条：编号、标题、网站、搜索引擎给的摘要。"""

    n: int
    title: str
    site: str
    snippet: str


@dataclass(frozen=True)
class Verdict:
    """模型的判断。type 是 TYPES 里的一种，或者 none（不是线索）。别的几项标题和摘要里没写就是空的。"""

    n: int
    type: str
    buyer: str
    item: str
    region: str
    date: str
    budget: str


JUDGE_SYSTEM = """你在帮一家设备公司从搜索结果里挑商机。这家公司做的是实验室和中试用的反应设备：反应釜、高压釜，还有聚合、加氢、合成、催化剂评价这几类成套的实验装置、中试装置。
下面每一条是搜到的一个网页：编号、标题、网站、摘要。逐条判断它是哪一种，只输出一个 JSON 数组，每条一项，不要写别的字：
[{"n":1,"type":"tender","buyer":"南京工业大学","item":"实验反应釜","region":"江苏南京","date":"2026-12-02","budget":""}]

type 只能是下面五种之一：
- tender：有人正在买，还没定卖家（招标公告、采购公告、竞价公告、询价公告、比选公告）
- plan：打算买，还没开始（采购意向、采购计划、招标预告）
- award：已经定了卖家（中标公告、成交公告、结果公告）
- eia：要新建、扩建、改造生产装置的项目（环评受理公示、拟批准公示、公众参与公示）
- none：不算线索

下面两条有一条不满足，就是 none：
一、它是一条具体的公告，标题说得出是谁的什么项目、要买什么。招标网站的栏目页、按关键词或地区凑的汇总页（标题像「四川试验机招标采购-四川招标网」「新疆石化招标采购网」）、只有一个单位名字的页面、卖设备的广告、新闻、文章，都是 none。
二、它和这家公司的设备对得上：
- tender、plan、award：要买的得是反应釜、高压釜，或者聚合、加氢、合成、评价、中试这类装置本身（整套装置的采购、设计供货、工程总承包都算）。
  只是给某套装置配的东西，是 none：催化剂、助剂、药剂、泵、阀、换热器、仪表、电气、备件、密封件。
  只是服务，是 none：检修、维修、劳务、监理、检测、运输、电梯。
  名字里带「装置」但不是做化学反应的，是 none：污水处理装置、废气处理装置、取样加药装置、射线装置、光伏并网装置、无功补偿装置。
- eia：项目得是化工、石化、医药、新材料这类用得到反应设备的生产线或中试线。医院、食品、建材、木材加工、加油站、给汽车加氢气的加氢站，是 none。

buyer 写买方或建设单位的名字；item 写要买的东西或项目内容，20 个字以内；region 写省和市；date 写公告日期，格式 年-月-日；budget 写预算金额。
这几项只照标题和摘要里写着的填，没写就留空字符串，不要猜。拿不准它是不是一条真的公告，就写 none。"""


def clip(s: str | None, n: int) -> str:
    t = re.sub(r"\s+", " ", s or "").strip()
    return t if len(t) <= n else t[:n] + "…"


def judge_prompt(items: Iterable[Candidate]) -> str:
    items = list(items)
    lines = [f"{c.n}. 标题：{clip(c.title, 120)}｜网站：{c.site}｜摘要：{clip(c.snippet, 220)}\n" for c in items]
    return "".join(lines) + f"一共 {len(items)} 条，每条都要有一项。只输出 JSON 数组。"


def _int(o: dict[str, Any], name: str) -> int:
    """编号：写成数或写成字的数都认，别的返回 -1。"""
    v = o.get(name)
    if isinstance(v, bool):
        return -1
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        try:
            return int(v.strip())
        except ValueError:
            return -1
    return -1


def _str(o: dict[str, Any], name: str) -> str:
    v = o.get(name)
    return v.strip() if isinstance(v, str) else ""


def parse_verdicts(reply: str | None, count: int) -> list[Verdict]:
    """读模型的回话。读不懂返回空表（这一批下次再判）；编号对不上的、种类不认识的那几项丢掉。"""
    if reply is None or not reply.strip():
        return []
    s = re.sub(r"<think>.*?</think>", "", reply, flags=re.DOTALL)
    a, b = s.find("["), s.rfind("]")
    if a < 0 or b <= a:
        return []
    try:
        root = json.loads(s[a:b + 1])
    except ValueError:
        return []
    if not isinstance(root, list):
        return []
    out: list[Verdict] = []
    seen: set[int] = set()
    for e in root:
        if not isinstance(e, dict):
            continue
        n = _int(e, "n")
        if n < 1 or n > count or n in seen:
            continue
        seen.add(n)
        kind = _str(e, "type").lower()
        if kind != "none" and kind not in TYPES:
            continue
        out.append(Verdict(n, kind, clip(_str(e, "buyer"), 60), clip(_str(e, "item"), 40), clip(_str(e, "region"), 20),
                           find_date(_str(e, "date")), clip(_str(e, "budget"), 30)))
    return out


def host_of(url: str) -> str:
    """网址里的网站名。读不出来返回空。"""
    u = _absolute(url)
    if u is None or u.scheme.lower() not in ("http", "https"):
        return ""
    return (u.hostname or "").lower()
