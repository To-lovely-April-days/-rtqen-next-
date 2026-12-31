"""「商机线索」（照搬老系统 LeadService.cs）：每天用系统自己的联网搜索，按关键词搜最近一个月的招标、采购、采购意向、环评公告，
把搜到的标题和摘要交给模型判断是不是真线索、抽出谁要买、买什么、在哪、哪天发的，存成一张单子给销售看。

- 不直接去招标网站取（它们不收程序的访问，见 rules.py）。判是不是线索只用搜索引擎给的标题和摘要。
- 公告日期先从网址、标题、摘要里认，认不出来才打开那一个网页读它的发布日期（只为认日期，一轮最多开 60 个，不把正文给模型）。
  为什么这么认真认日期：搜索引擎的「最近一个月」是按它自己记的网页时间筛的，十年前的旧公告照样混进来。
- 公告日期超过 60 天的不收；都试过了还认不出日期的照样收，但标明没认出日期、排在最后，不当成新的。
- 每天一轮（后台到点来叫）：搜一次隔 5 秒，一轮最多判 150 条。存成一个文件（``<FILES_ROOT>/leads/leads.json``，格式和老系统一样），重启不用重搜。
- 搜索引擎没回应、模型没判出来都记下原因，页面上照实说，已经找到的照旧显示。

出外网的两件事都走 ``app.tools.outbound``（用到才引）：
- 搜索词发出去之前先过一遍隐去内部信息（关键词里要是写了客户名、项目编号，换成泛称再搜）；
- 打开网页用它的 ``WebFetcher``：只连公网地址、每次跳转重新查、限大小限时间。

模型用的是公司模型（``OPENAI_HOST`` / ``OPENAI_API_KEY`` / ``GOOSE_MODEL``，和对话用的同一个），按 OpenAI 兼容接口直接问，不经过 goose。
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import httpx
from sqlalchemy import select

from app.core import runtime_config
from app.core.config import settings
from app.core.db import session_scope, utcnow
from app.core.deps import CurrentUser
from app.modules.leads import rules

log = logging.getLogger("rtqen.leads")

CONFIG_ENABLED = "leads.enabled"
CONFIG_KEYWORDS = "leads.keywords"
CONFIG_SEARX_ENGINES = "assistant.searx_engines"
DEFAULT_SEARX_ENGINES = "bing,360search,baidu,sogou"
runtime_config.register_defaults({CONFIG_ENABLED: "on", CONFIG_KEYWORDS: ""})

# 给模型的说明（rules.JUDGE_SYSTEM）现在是第几版。改了说明、想让已存的线索重判一遍，就加一。
# 2：写明这家公司做什么，给装置配的催化剂、泵、备件，检修劳务，污水、射线这类装置，医院食品加油站的环评都不算。
JUDGE_RULES_NOW = 2
# 认日期的规则现在是第几版。改了 rules.page_date 这类规则、想让已存的线索重新核一遍，就加一。
# 2：原文里「日期：」后面写的可能是打开网页的那一刻，要拿正文里别的日期对一下。
# 3：认论坛帖子的「发表于」和网页里夹带的 publishtime。
DATE_RULES_NOW = 3

KEEP = 600
KEEP_SEEN = 6000
MAX_JUDGE_PER_RUN = 150          # 一轮最多交给模型判这么多条
BATCH = 12                       # 一次判这么多条
MAX_OPEN_PER_RUN = 60            # 一轮里为了认日期最多打开这么多个新搜到的网页
RECHECK_BUDGET = 8 * 60.0        # 复查已有的线索最多花这么久（秒），没核完的下一回接着核
EVERY = timedelta(hours=20)
RETRY_AFTER = timedelta(hours=2)
MANUAL_GAP = timedelta(minutes=30)   # 手动点「现在找一次」，离上一次不到这么久就不找
PAGE_CHARS = 400_000             # 打开原文只读前这么多个字（发布时间都写在前面）
PAGE_SECONDS = 12.0

ENGINE_NAMES = {"bing": "必应", "baidu": "百度", "sogou": "搜狗", "360search": "360"}


class ModelUnavailable(Exception):
    """模型没回应，或者回的东西读不出来。"""


class _Stopped(Exception):
    """服务要关了，这一轮不往下做。"""


# ── 问模型 ───────────────────────────────────────────────

# 测试里换成假的传输层（httpx.MockTransport）
model_transport: httpx.BaseTransport | None = None


def _complete_with_company_model(system: str, user: str) -> str:
    from app.goose.settings import goose_settings      # 用到才引

    host = goose_settings.openai_host.strip().rstrip("/")
    model = goose_settings.goose_model.strip()
    if not host or not model:
        raise ModelUnavailable("还没有配公司模型（OPENAI_HOST、GOOSE_MODEL）")
    url = f"{host}/chat/completions" if host.endswith("/v1") else f"{host}/v1/chat/completions"
    headers = {"Authorization": f"Bearer {goose_settings.openai_api_key}"} if goose_settings.openai_api_key else {}
    body = {"model": model, "temperature": 0, "stream": False,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    try:
        with httpx.Client(transport=model_transport, timeout=httpx.Timeout(180.0, connect=10.0), trust_env=False) as http:
            resp = http.post(url, json=body, headers=headers)
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as e:
        raise ModelUnavailable(f"{type(e).__name__}: {e}") from e
    return content if isinstance(content, str) else ""


# ── 一条线索、上一轮的情况 ───────────────────────────────

def _now() -> datetime:
    return utcnow()


def _parse_time(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if not isinstance(v, str) or not v:
        return None
    try:
        t = datetime.fromisoformat(v)
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def beijing_today() -> date:
    """按北京时间算「今天」。"""
    return (_now() + timedelta(hours=8)).date()


def _empty_status() -> dict[str, Any]:
    return {"lastOk": None, "lastTry": None, "error": None, "added": 0, "enginesDown": [], "dropped": 0}


def _lead(id_: str, type_: str, title: str, buyer: str, item: str, region: str, day: str, budget: str, url: str,
          site: str, site_kind: str, keyword: str, found_at: datetime, date_by: str | None) -> dict[str, Any]:
    """一条线索（键名和老系统存的文件一样）。dateBy 是日期从哪认的：url 网址 / text 标题和摘要 / title 标题里的年份 /
    page 原文 / none 都试过了没认出来；空的是还没核过（这一轮开网页的名额用完了），下一轮会核。"""
    return {"id": id_, "type": type_, "title": title, "buyer": buyer, "item": item, "region": region, "date": day,
            "budget": budget, "url": url, "site": site, "siteKind": site_kind, "keyword": keyword,
            "foundAt": found_at.isoformat(), "dateBy": date_by}


def _clean_lead(raw: Any) -> dict[str, Any] | None:
    """从文件里读回来的一条：缺的键补上，不像样的丢掉。"""
    if not isinstance(raw, dict) or not raw.get("id") or not raw.get("url"):
        return None

    def s(key: str) -> str:
        v = raw.get(key)
        return v if isinstance(v, str) else ""

    found = _parse_time(raw.get("foundAt")) or _now()
    return _lead(s("id"), s("type"), s("title"), s("buyer"), s("item"), s("region"), s("date"), s("budget"), s("url"),
                 s("site"), s("siteKind"), s("keyword"), found, raw.get("dateBy") if isinstance(raw.get("dateBy"), str) else None)


def sorted_leads(leads: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    """要留下的线索，排好：公告日期新的在前，没认出日期的排在最后（按找到的时间）；已有的里公告日期太早的清掉，最多留 KEEP 条。"""
    kept = [x for x in leads if not rules.too_old(x["date"], today - timedelta(days=30))]
    kept.sort(key=lambda x: (bool(x["date"]), x["date"], _parse_time(x["foundAt"]) or datetime.min.replace(tzinfo=timezone.utc)),
              reverse=True)
    return kept[:KEEP]


# ── 服务（全站一份）──────────────────────────────────────

class LeadService:
    def __init__(self) -> None:
        self._load_lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._state: dict[str, Any] | None = None
        self._state_path: Path | None = None
        self.stop = threading.Event()
        # 下面几样测试里会换
        self.search_gap = 5.0                 # 搜一次隔几秒
        self.open_gap = 0.3                   # 开一个网页隔几秒
        self.complete: Callable[[str, str], str] = _complete_with_company_model
        self.search: Callable[..., Any] | None = None           # (地址, 搜索词, 引擎, 条数, 时间范围) -> outbound.SearchResult
        self.fetch_html: Callable[[str], str] | None = None      # 网址 -> 网页原样（打不开返回空）
        self.redact: Callable[[str], str] | None = None          # 搜索词 -> 隐去内部信息后的搜索词

    # ── 存和取 ──

    @staticmethod
    def path() -> Path:
        return settings.files_dir / "leads" / "leads.json"

    def reset(self) -> None:
        """忘掉内存里那份（测试换了存文件的目录时用）。"""
        with self._load_lock:
            self._state = None
            self._state_path = None

    def _load(self) -> dict[str, Any]:
        path = self.path()
        state = self._state
        if state is not None and self._state_path == path:
            return state
        with self._load_lock:
            if self._state is not None and self._state_path == path:
                return self._state
            loaded: dict[str, Any] = {}
            try:
                if path.is_file():
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        loaded = raw
            except (OSError, ValueError):
                log.warning("商机线索：存着的那份读不出来，当作没有，重新找", exc_info=True)
            status = loaded.get("status") if isinstance(loaded.get("status"), dict) else None
            state = {
                "leads": [x for x in (_clean_lead(r) for r in (loaded.get("leads") or [])) if x is not None],
                "seen": [x for x in (loaded.get("seen") or []) if isinstance(x, str)],
                "status": {**_empty_status(), **status} if status else None,
                "dateRules": loaded.get("dateRules") if isinstance(loaded.get("dateRules"), int) else 0,
                "judgeRules": loaded.get("judgeRules") if isinstance(loaded.get("judgeRules"), int) else 0,
            }
            self._state, self._state_path = state, path
            return state

    def _save(self, state: dict[str, Any]) -> None:
        path = self.path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
        with self._load_lock:
            self._state, self._state_path = state, path

    # ── 给接口用的 ──

    @property
    def running(self) -> bool:
        return self._run_lock.locked()

    @staticmethod
    def enabled() -> bool:
        with session_scope() as db:
            return runtime_config.get_str(db, CONFIG_ENABLED, "on").strip().lower() != "off"

    @staticmethod
    def keywords() -> list[str]:
        with session_scope() as db:
            return rules.keywords(runtime_config.get_str(db, CONFIG_KEYWORDS, ""))

    def leads(self) -> list[dict[str, Any]]:
        """找到的线索，公告日期新的在前。"""
        return list(self._load()["leads"])

    def status(self) -> dict[str, Any]:
        return dict(self._load()["status"] or _empty_status())

    def refresh_if_due(self) -> bool:
        """到点了就找一轮：上次找成不到 20 小时的不找；上次没找成的，过 2 小时再试。返回这次有没有去找。
        没到点、但已有的线索里有日期还没核过的，就只核日期、清掉太早的，不去搜。"""
        if not self.enabled():
            return False
        cur = self._load()
        st = cur["status"]
        tried = _parse_time(st.get("lastTry")) if st else None
        if tried is not None and _now() - tried < (EVERY if st.get("error") is None else RETRY_AFTER):
            if (cur["dateRules"] < DATE_RULES_NOW or cur["judgeRules"] < JUDGE_RULES_NOW
                    or any(not x.get("dateBy") or rules.is_listing(x["url"], x["title"]) for x in cur["leads"])):
                self._run_once(search=False)
            return False
        return self._run_once(search=True)

    def why_not_now(self) -> str | None:
        """现在能不能手动找一轮：能就返回 None；正在找、或者离上一次不到半小时，返回原因。"""
        if not self.enabled():
            return "商机线索在后台关着"
        if self.running:
            return "正在找，过一两分钟再来看"
        st = self._load()["status"]
        tried = _parse_time(st.get("lastTry")) if st else None
        if tried is not None and _now() - tried < MANUAL_GAP:
            return f"刚找过（{int((_now() - tried).total_seconds() // 60)} 分钟前），半小时内不重复找"
        return None

    def refresh_now(self) -> None:
        """手动找一轮（要几分钟）。先用 why_not_now 看能不能找。"""
        if self.why_not_now() is None:
            self._run_once(search=True)

    def _run_once(self, search: bool) -> bool:
        if not self._run_lock.acquire(blocking=False):
            return False
        try:
            self._run(search)
            return True
        except _Stopped:
            return False
        finally:
            self._run_lock.release()

    # ── 出外网的两件事（都走 app.tools.outbound）──

    def _pause(self, seconds: float) -> None:
        if seconds > 0 and self.stop.wait(seconds):
            raise _Stopped
        if self.stop.is_set():
            raise _Stopped

    def _redact(self, query: str) -> str:
        """搜索词发出去之前隐去内部信息（关键词里写了客户名、项目编号的，换成泛称）。"""
        if self.redact is not None:
            return self.redact(query)
        from app.modules.accounts.models import Company
        from app.tools import outbound      # 用到才引

        with session_scope() as db:
            company_id = db.scalar(select(Company.id).order_by(Company.created_at).limit(1)) or uuid.UUID(int=0)
            worker = CurrentUser(id=uuid.UUID(int=0), username="leads-worker", display_name="商机线索",
                                 role_code="system", role_id=uuid.UUID(int=0), company_id=company_id,
                                 permissions=frozenset(), classifications=frozenset())
            return outbound.redact_for(db, worker, query)[0]

    def _search(self, query: str) -> Any:
        from app.tools import outbound

        with session_scope() as db:
            url = outbound.searx_url(db)
            engines = runtime_config.get_str(db, CONFIG_SEARX_ENGINES, DEFAULT_SEARX_ENGINES)
        if self.search is not None:
            return self.search(url, query, engines, 20, "month")
        return outbound.searx_search(url, query, engines, 20, "month")

    def _fetch_html(self, url: str) -> str:
        if self.fetch_html is not None:
            return self.fetch_html(url)
        return _raw_fetcher().fetch(url).text

    def _page_date(self, url: str, today: date) -> str:
        """打开原文读公告日期。打不开（要登录、被拦、超时、是 PDF、地址不对）、读不出来都返回空：
        这一步是顺带的，哪一个网页出什么岔子都不能让这一轮停下。"""
        from app.tools import outbound

        try:
            html = self._fetch_html(url)
            if not html:
                return ""
            html = html[:PAGE_CHARS]
            return rules.page_date(html, outbound.extract_text(rules.unwrap(html))[1], today)
        except Exception as e:  # noqa: BLE001
            log.debug("商机线索：打开 %s 读日期没成：%s", url, e)
            return ""

    def _judge(self, items: list[rules.Candidate]) -> list[rules.Verdict]:
        try:
            reply = self.complete(rules.JUDGE_SYSTEM, rules.judge_prompt(items))
        except ModelUnavailable as e:
            log.warning("商机线索：模型这一批没判成：%s", e)
            return []
        return rules.parse_verdicts(reply, len(items))

    # ── 干活 ──

    def _recheck(self, leads: list[dict[str, Any]], today: date) -> tuple[list[dict[str, Any]], int, int, int, int]:
        """已有的线索里日期还没核过的（上一轮开网页的名额用完了的，或者规则改过作废了的），核一遍：
        网址里有日期就用网址的；标题写着前年或更早的年份就按那年算；不然打开原文读，读到了用原文的；
        都没有就保留原来的日期，原来也没有的记成「没认出来」。最多花 RECHECK_BUDGET 这么久，没核完的原样留着下一回再核。"""
        started = time.monotonic()
        out: list[dict[str, Any]] = []
        done = by_url = by_page = unknown = 0
        for x in leads:
            if x.get("dateBy") or time.monotonic() - started > RECHECK_BUDGET:
                out.append(x)
                continue
            done += 1
            g = rules.guess_date(x["url"], x["title"], None, None, today)
            if g.by in ("url", "title"):
                by_url += 1
                out.append({**x, "date": g.date, "dateBy": g.by})
                continue
            if done > 1:
                self._pause(self.open_gap)
            page = self._page_date(x["url"], today)
            # 原文说的发布日期比我们找到它的那天还晚：公告不可能是找到以后才发的，那是网页现填的时间或者后来改动的时间，不算数
            found_day = ((_parse_time(x["foundAt"]) or _now()) + timedelta(hours=8)).date()
            page_day = rules.parse_exact(page)
            if page_day is not None and page_day > found_day:
                page = ""
            if page:
                by_page += 1
                out.append({**x, "date": page, "dateBy": "page"})
                continue
            # 原来记的日期在今天以后（多半是把截止日期当成了公告日期）：不算数
            old = rules.parse_exact(x["date"])
            had = x["date"] if old is not None and old <= today + timedelta(days=1) else ""
            keep = had or g.date
            if not keep:
                unknown += 1
            out.append({**x, "date": keep, "dateBy": "text" if keep else "none"})
        return out, done, by_url, by_page, unknown

    def _rejudge(self, leads: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool, list[str]]:
        """给模型的说明改过以后，把已有的线索按新的说明重判一遍，判成不算线索的清掉。只有标题和网站可看（摘要没存）。
        模型漏掉没判的那几条留着；哪一批模型没判出来就停下，下一回从头再判。"""
        keep: list[dict[str, Any]] = []
        gone: list[str] = []
        for at in range(0, len(leads), BATCH):
            part = leads[at:at + BATCH]
            verdicts = self._judge([rules.Candidate(k + 1, x["title"], x["site"], "") for k, x in enumerate(part)])
            if not verdicts:
                keep.extend(leads[at:])
                return keep, False, gone
            none = {v.n for v in verdicts if v.type == "none"}
            for i, x in enumerate(part):
                if i + 1 in none:
                    gone.append(rules.clip(x["title"], 30))
                else:
                    keep.append(x)
        return keep, True, gone

    def _run(self, search: bool) -> None:
        """search 为假时只整理已有的线索（清掉栏目页、核日期、清掉太早的、说明改过就重判），不去搜。"""
        cur = self._load()
        stored: list[dict[str, Any]] = list(cur["leads"])
        # 认日期的规则改过：靠原文认的日期作废重认，靠摘要认的和没认出来的也再打开原文核一遍；网址、标题里认的不用动
        if cur["dateRules"] < DATE_RULES_NOW:
            fresh = []
            for x in stored:
                if x.get("dateBy") == "page":
                    x = {**x, "date": "", "dateBy": None}
                elif x.get("dateBy") in ("text", "none"):
                    x = {**x, "dateBy": None}
                fresh.append(x)
            stored = fresh
        seen: dict[str, None] = dict.fromkeys(cur["seen"])       # 判过的网页（不管是不是线索）：下次搜到不再判。保持先后
        for x in stored:
            seen.setdefault(x["id"])                             # 清掉的也留在「判过的」里，下次搜到不再收
        # 栏目页、汇总页不是线索：清掉（以前模型放进来的）
        listing = sum(1 for x in stored if rules.is_listing(x["url"], x["title"]))
        if listing:
            stored = [x for x in stored if not rules.is_listing(x["url"], x["title"])]
            log.info("商机线索：清掉栏目页、汇总页 %d 条", listing)
        titles = {rules.title_key(x["title"]) for x in stored}
        today = beijing_today()

        # 给模型的说明改过：已有的按新的说明重判一遍（放在核日期前面：判掉的就不用再打开原文了）
        rejudged = cur["judgeRules"] >= JUDGE_RULES_NOW or not stored
        if not rejudged:
            stored, rejudged, gone = self._rejudge(stored)
            log.info("商机线索：按新的说明重判已有的线索%s，不算线索清掉 %d 条：%s",
                     "" if rejudged else "（模型中途没判出来，下一回接着判）", len(gone), "；".join(gone))
        judge_rules = JUDGE_RULES_NOW if rejudged else cur["judgeRules"]

        # 0. 已有的线索里日期还没核过的，先核一遍
        leads, rechecked, by_url, by_page, unknown = self._recheck(stored, today)
        if rechecked:
            log.info("商机线索：复查了已有的 %d 条的公告日期：按网址或标题认出 %d 条，打开原文认出 %d 条，还是没认出 %d 条",
                     rechecked, by_url, by_page, unknown)
        prev = cur["status"]
        if not search:
            kept = sorted_leads(leads, today)
            cleared = len(leads) - len(kept)
            self._save({"dateRules": DATE_RULES_NOW, "judgeRules": judge_rules, "leads": kept,
                        "seen": list(seen)[-KEEP_SEEN:], "status": {**(prev or _empty_status()), "dropped": cleared}})
            log.info("商机线索：这一回只核日期，清掉公告日期太早的 %d 条，现在共 %d 条", cleared, len(kept))
            return

        from app.tools import outbound      # 用到才引

        words = self.keywords()

        # 1. 搜：每个关键词 × 每种说法，只要最近一个月的
        found: list[tuple[str, str, Any, str]] = []      # (编号, 关键词, 搜到的一条, 网站)
        down: set[str] = set()
        searched = search_failed = 0
        error: str | None = None
        for keyword, query in rules.queries(words):
            if searched > 0:
                self._pause(self.search_gap)
            searched += 1
            try:
                r = self._search(self._redact(query))
            except outbound.SearchUnavailable as e:
                search_failed += 1
                log.warning("商机线索：搜「%s」没成：%s", query, e)
                # 连着都搜不成就是联网搜索本身不通，不往下试了
                if search_failed >= 4 and not found:
                    error = "联网搜索连不上（" + rules.clip(str(e), 100) + "）"
                    break
                continue
            for engine, _ in r.failed:
                down.add(engine)
            for hit in r.hits:
                host = rules.host_of(hit.url)
                if not host or rules.is_noise(host) or rules.is_listing(hit.url, hit.title):
                    continue
                id_ = rules.id_of(hit.url)
                if id_ in seen:
                    continue
                seen[id_] = None
                # 同一条公告别的网站已经收过了
                key = rules.title_key(hit.title)
                if key in titles:
                    continue
                titles.add(key)
                found.append((id_, keyword, hit, host))
        if error is None and searched > 0 and search_failed == searched:
            error = "联网搜索每一次都没成"

        # 2. 判：官方网站的排前面，一轮最多判 MAX_JUDGE_PER_RUN 条，一批一批交给模型
        todo = sorted(found, key=lambda x: 0 if rules.site_kind(x[3]) == "official" else 1)[:MAX_JUDGE_PER_RUN]
        picked = {x[0] for x in todo}
        for left in found:
            if left[0] not in picked:
                seen.pop(left[0], None)                  # 这一轮没排上的，下一轮再判
        added: list[dict[str, Any]] = []
        judge_failed = opened = too_old = 0
        now = _now()
        for at in range(0, len(todo), BATCH):
            self._pause(0)
            part = todo[at:at + BATCH]
            verdicts = self._judge([rules.Candidate(k + 1, x[2].title, x[3], x[2].snippet) for k, x in enumerate(part)])
            if not verdicts:
                # 这一批没判出来：下一轮再判；连着两批都这样就是模型现在不行，不往下试了
                for x in part:
                    seen.pop(x[0], None)
                judge_failed += 1
                if judge_failed >= 2:
                    for x in todo[at + BATCH:]:
                        seen.pop(x[0], None)
                    error = error or "模型现在判不了（没回应，或者回的话读不懂）"
                    break
                continue
            by_n = {v.n: v for v in verdicts}
            for i, (id_, keyword, hit, host) in enumerate(part):
                v = by_n.get(i + 1)
                if v is None:
                    seen.pop(id_, None)                  # 模型漏了这一条，下一轮再判
                    continue
                if v.type == "none":
                    continue
                # 公告日期：网址、标题里认不出来的，都打开原文读一下，原文读到了就用原文的，读不到才用摘要里写的。
                # 摘要里的日期不能全信：论坛的旧帖子页脚印着「现在几点」，会被搜索引擎抄进摘要。
                # 一轮最多开 MAX_OPEN_PER_RUN 个；名额用完的先记成没核过，下一回再核
                g = rules.guess_date(hit.url, hit.title, hit.snippet, v.date, today)
                if g.by not in ("url", "title"):
                    if opened < MAX_OPEN_PER_RUN:
                        if opened > 0:
                            self._pause(self.open_gap)
                        opened += 1
                        page = self._page_date(hit.url, today)
                        if page:
                            g = rules.DateGuess(page, "page")
                        elif not g.by:
                            g = rules.DateGuess("", "none")
                    else:
                        g = rules.DateGuess(g.date, "")
                if rules.too_old(g.date, today):
                    too_old += 1
                    continue
                added.append(_lead(id_, v.type, rules.clip(hit.title, 160), v.buyer, v.item, v.region, g.date, v.budget,
                                   hit.url, host, rules.site_kind(host), keyword, now, g.by or None))

        # 3. 存：公告日期新的在前，没认出日期的排在最后；太早的清掉
        everything = sorted_leads(leads + added, today)
        dropped = too_old + (len(leads) + len(added) - len(everything))
        self._save({
            "dateRules": DATE_RULES_NOW, "judgeRules": judge_rules, "leads": everything, "seen": list(seen)[-KEEP_SEEN:],
            "status": {"lastOk": now.isoformat() if error is None else (prev or {}).get("lastOk"),
                       "lastTry": now.isoformat(), "error": error, "added": len(added),
                       "enginesDown": sorted(down), "dropped": dropped},
        })
        if error is None:
            log.info("商机线索：搜了 %d 次，新网页 %d 个，判出线索 %d 条（其中没认出日期 %d 条，为认日期打开原文 %d 个），"
                     "公告日期太早没收或清掉 %d 条，现在共 %d 条",
                     searched, len(found), len(added), sum(1 for x in added if not x["date"]), opened, dropped, len(everything))
        else:
            log.warning("商机线索：这一轮没找成（%s），新判出 %d 条", error, len(added))


_raw: Any = None


def _raw_fetcher() -> Any:
    """只为认日期用的网页读取器：就是 ``app.tools.outbound.WebFetcher``（只连公网、每跳重新查），
    只是不抽正文，把网页原样交回来（发布时间写在 meta 和脚本里，抽了正文就没了）。"""
    global _raw
    if _raw is not None:
        return _raw
    from app.tools import outbound      # 用到才引

    class RawFetcher(outbound.WebFetcher):
        def _read(self, url: str, resp: httpx.Response) -> Any:
            if resp.status_code >= 400:
                return outbound.Page(url, "", "", f"网站返回了 {resp.status_code}")
            ctype = resp.headers.get("content-type", "")
            media = ctype.split(";", 1)[0].strip().lower()
            if media and not ("html" in media or media.startswith("text/")):
                return outbound.Page(url, "", "", "不是网页")
            charset = None
            for piece in ctype.split(";")[1:]:
                name, _, value = piece.strip().partition("=")
                if name.strip().lower() == "charset":
                    charset = value.strip().strip("\"'") or None
            # 按字节封顶：一个汉字最多 4 个字节
            data = outbound.read_capped(resp.iter_bytes(), PAGE_CHARS * 4, seconds=PAGE_SECONDS)
            html = outbound.decode_html(data, charset)
            if outbound.is_block_page(html):
                return outbound.Page(url, "", "", "被网站的防火墙拦下了")
            return outbound.Page(url, "", html)

    _raw = RawFetcher()
    return _raw


service = LeadService()
