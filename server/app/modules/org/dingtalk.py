"""钉钉通讯录（只读）和同步。照搬老系统 DingTalkClient.cs / DingTalkSyncService.cs。

用企业内部应用的 AppKey / AppSecret 把部门树和每个部门的人拉下来，整理成导入用的名单，交给 import_service（规则都在那边）。
AppKey、AppSecret 从环境变量 DINGTALK_APP_KEY / DINGTALK_APP_SECRET 读，不进数据库、不进日志。
用到的接口：取应用凭证（新版 accessToken，不行再用老的 gettoken）、部门详情（get，里面有主管）、
下一级部门（listsub）、部门里的人（user/list，只给本部门直属的，分页）。
钉钉应用要开通「通讯录部门信息读权限」和「通讯录部门成员读权限」，权限范围选全公司。
"""
from __future__ import annotations

import json
import logging
from collections import deque
from dataclasses import dataclass, field, replace
from typing import Any

import httpx

from app.core.errors import ApiError
from app.modules.org import env, names
from app.modules.org.import_service import DINGTALK, ImportData, ImportDept, ImportUser



class _NoDingTalkUrls(logging.Filter):
    """老办法取凭证时密钥在地址上、通讯录接口的凭证也在地址上：httpx 记请求日志时，连钉钉的那几条不记。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            return "dingtalk.com" not in record.getMessage()
        except Exception:  # noqa: BLE001
            return True


logging.getLogger("httpx").addFilter(_NoDingTalkUrls())

ROOT_DEPT_ID = "1"
PAGE_SIZE = 50
MAX_DEPTS = 5000

TOKEN_URL = "https://api.dingtalk.com/v1.0/oauth2/accessToken"
LEGACY_TOKEN_URL = "https://oapi.dingtalk.com/gettoken"
API_BASE = "https://oapi.dingtalk.com/topapi/v2/"


@dataclass(frozen=True)
class Dept:
    """manager_ids：钉钉里标的主管（userid），第一个是排在最前面的那个。"""

    id: str
    name: str
    parent_id: str | None
    manager_ids: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Person:
    """avatar：头像的图片地址；这个人没设头像时是 None。"""

    user_id: str
    name: str
    title: str | None
    dept_ids: list[str] = field(default_factory=list)
    avatar: str | None = None


@dataclass(frozen=True)
class Org:
    depts: list[Dept]
    people: list[Person]


# ── 解析（钉钉文档里的示例有的把数字、布尔写成字符串，这里两种都认）──

def text_of(obj: Any, name: str) -> str | None:
    """一个字段的文字：字符串原样，数字、布尔转成文字，没有或是 null 返回 None。"""
    if not isinstance(obj, dict) or name not in obj:
        return None
    v = obj[name]
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return v
    if isinstance(v, (int, float)):
        return json.dumps(v)
    return None


def list_of(obj: Any, name: str) -> list[str]:
    """一个字段里的一串编号：数组（[2,3] 或 ["a","b"]），或者写成字符串的数组（"[2,3,4]"）。"""
    out: list[str] = []
    if not isinstance(obj, dict) or name not in obj:
        return out
    v = obj[name]
    if isinstance(v, str):
        text = v.strip()
        if not text.startswith("["):
            return out
        try:
            v = json.loads(text)
        except ValueError:
            return out
    if isinstance(v, list):
        for x in v:
            if isinstance(x, bool):
                continue
            s = x if isinstance(x, str) else json.dumps(x) if isinstance(x, (int, float)) else None
            if s and s.strip():
                out.append(s.strip())
    return out


def parse_dept(dept_id: str, result: Any) -> Dept:
    """部门详情 → 部门。根部门没有上级。"""
    name = (text_of(result, "name") or "").strip()
    parent = None if dept_id == ROOT_DEPT_ID else text_of(result, "parent_id")
    if parent in ("", "0"):
        parent = None
    return Dept(dept_id, name or f"部门 {dept_id}", parent, list_of(result, "dept_manager_userid_list"))


def parse_child_ids(result: Any) -> list[str]:
    """下一级部门的编号。"""
    if not isinstance(result, list):
        return []
    return [i for i in (text_of(d, "dept_id") for d in result) if i]


def parse_user_page(result: Any) -> tuple[list[Person], str | None]:
    """一页人员；第二项为 None 表示没有下一页了。"""
    people: list[Person] = []
    if not isinstance(result, dict):
        return people, None
    arr = result.get("list")
    items = arr if isinstance(arr, list) else [arr] if isinstance(arr, dict) else []
    for u in items:
        user_id = text_of(u, "userid")
        name = text_of(u, "name")
        if not (user_id or "").strip() or not (name or "").strip():
            continue
        title = (text_of(u, "title") or "").strip()
        avatar = (text_of(u, "avatar") or "").strip()
        people.append(Person(user_id, name.strip(), title or None, list_of(u, "dept_id_list"), avatar or None))  # type: ignore[arg-type,union-attr]
    more = (text_of(result, "has_more") or "").lower() == "true"
    nxt = text_of(result, "next_cursor")
    return people, (nxt if more and nxt else None)


# ── 调接口 ───────────────────────────────────────────────

def _auth_help() -> str:
    return "请核对 DINGTALK_APP_KEY、DINGTALK_APP_SECRET 是不是这个应用的 Client ID / Client Secret"


class DingTalkClient:
    """``transport`` 是给测试换假的用的（httpx.MockTransport）。"""

    def __init__(self, app_key: str | None = None, app_secret: str | None = None,
                 transport: httpx.BaseTransport | None = None, timeout: float = 30) -> None:
        self.app_key = (env.dingtalk_app_key() if app_key is None else app_key).strip()
        self.app_secret = (env.dingtalk_app_secret() if app_secret is None else app_secret).strip()
        self._transport = transport
        self._timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.app_key and self.app_secret)

    def fetch_org(self) -> Org:
        """整个通讯录：从根部门（编号 1，就是公司本身）一层层往下走。一个人在几个部门只算一个人，部门都记上。"""
        if not self.configured:
            raise ApiError.rule("DINGTALK_NOT_CONFIGURED",
                                "还没配钉钉应用：在服务器的环境变量里填上 DINGTALK_APP_KEY 和 DINGTALK_APP_SECRET，再重启后端")
        with httpx.Client(transport=self._transport, timeout=self._timeout) as http:
            token = self._working_token(http)
            depts: list[Dept] = []
            people: dict[str, Person] = {}
            queue: deque[str] = deque([ROOT_DEPT_ID])
            seen: set[str] = set()
            while queue:
                dept = queue.popleft()
                if dept in seen:
                    continue
                seen.add(dept)
                if len(seen) > MAX_DEPTS:
                    raise ApiError.rule("DINGTALK_ERROR", f"钉钉里的部门超过 {MAX_DEPTS} 个，不像是真的，停了")
                depts.append(parse_dept(dept, self._call(http, token, "department/get", {"dept_id": dept})))
                queue.extend(parse_child_ids(self._call(http, token, "department/listsub", {"dept_id": dept})))
                cursor = "0"
                for _ in range(1000):
                    result = self._call(http, token, "user/list",
                                        {"dept_id": dept, "cursor": cursor, "size": str(PAGE_SIZE)})
                    page, nxt = parse_user_page(result)
                    for p in page:
                        deps_of_p = p.dept_ids if dept in p.dept_ids else [*p.dept_ids, dept]
                        had = people.get(p.user_id)
                        if had is None:
                            people[p.user_id] = replace(p, dept_ids=deps_of_p)
                        else:
                            merged = list(had.dept_ids) + [d for d in deps_of_p if d not in had.dept_ids]
                            people[p.user_id] = replace(had, dept_ids=merged)
                    if nxt is None:
                        break
                    cursor = nxt
            return Org(depts, list(people.values()))

    def _send(self, http: httpx.Client, method: str, url: str, **kwargs: Any) -> tuple[int, str]:
        try:
            resp = http.request(method, url, **kwargs)
            return resp.status_code, resp.text
        except httpx.HTTPError:
            raise ApiError.rule("DINGTALK_UNREACHABLE",
                                "连不上钉钉（oapi.dingtalk.com / api.dingtalk.com）：请确认服务器能上外网") from None

    @staticmethod
    def _json(text: str) -> Any:
        try:
            return json.loads(text)
        except ValueError:
            return None

    def _token(self, http: httpx.Client) -> str:
        """应用凭证（两小时有效；同步不常跑，每次现取）。密钥放在请求体里，不出现在地址上。"""
        status, text = self._send(http, "POST", TOKEN_URL, json={"appKey": self.app_key, "appSecret": self.app_secret})
        root = self._json(text)
        if root is None:
            raise ApiError.rule("DINGTALK_ERROR", f"钉钉取凭证时回的不是 JSON（HTTP {status}）")
        token = text_of(root, "accessToken")
        if token:
            return token
        why = text_of(root, "message") or text_of(root, "code") or "没给原因"
        raise ApiError.rule("DINGTALK_AUTH", f"钉钉不认这对 AppKey / AppSecret（HTTP {status}：{why}）。{_auth_help()}")

    def _working_token(self, http: httpx.Client) -> str:
        """拿一个通讯录接口认的凭证：先用新版接口取（钉钉现在推荐的），拿它查一下根部门试试；
        通讯录接口是老接口，万一不认新版凭证，就换老办法（gettoken）取一次再试，还不行就把这次的报错交出去。"""
        token = self._token(http)
        try:
            self._call(http, token, "department/get", {"dept_id": ROOT_DEPT_ID})
            return token
        except ApiError as e:
            if e.code != "DINGTALK_ERROR":
                raise
            legacy = self._legacy_token(http)
            if legacy is None or legacy == token:
                raise
            self._call(http, legacy, "department/get", {"dept_id": ROOT_DEPT_ID})
            return legacy

    def _legacy_token(self, http: httpx.Client) -> str | None:
        """老办法取凭证（gettoken）。密钥在地址上，所以这个客户端不记请求日志。取不到返回 None。"""
        _, text = self._send(http, "GET", LEGACY_TOKEN_URL, params={"appkey": self.app_key, "appsecret": self.app_secret})
        return text_of(self._json(text), "access_token") or None

    def _call(self, http: httpx.Client, token: str, api: str, form: dict[str, str]) -> Any:
        """调通讯录接口（oapi.dingtalk.com/topapi/v2/…），返回 result 那一段；钉钉报错时把它的原话带出来。"""
        status, text = self._send(http, "POST", API_BASE + api, params={"access_token": token}, data=form)
        root = self._json(text)
        if root is None:
            raise ApiError.rule("DINGTALK_ERROR", f"钉钉接口 {api} 回的不是 JSON（HTTP {status}）")
        code = text_of(root, "errcode")
        if code not in ("0", None) or not isinstance(root, dict) or "result" not in root:
            raise ApiError.rule(
                "DINGTALK_ERROR",
                f"钉钉接口 {api} 报错（{code or '没有错误码'}：{text_of(root, 'errmsg') or '没给原因'}）。"
                "常见原因：应用没开通「通讯录部门信息读权限」「通讯录部门成员读权限」、权限范围没选全公司，或者服务器的出口 IP 不在应用的白名单里")
        return root["result"]


# ── 整理成导入名单 ───────────────────────────────────────

def to_import(org: Org, binds: dict[str, str] | None) -> ImportData:
    """名字的整理和账号名的算法见 names.py；名字里带「测试」的不同步。
    一个人在几个部门：他当主管（排第一个）的那个部门优先，否则取钉钉给的第一个；
    全部部门一起带上，已有账号现在的部门是其中之一就不挪。"""
    dept_ids = {d.id for d in org.depts}
    depts = [ImportDept(d.id, d.name, d.parent_id if d.parent_id is not None and d.parent_id in dept_ids else None,
                        d.manager_ids[0] if d.manager_ids else None) for d in org.depts]
    # 人 → 他排第一个主管的那些部门
    heads: dict[str, set[str]] = {}
    for d in org.depts:
        if d.manager_ids:
            heads.setdefault(d.manager_ids[0], set()).add(d.id)

    users: list[ImportUser] = []
    for p in org.people:
        if names.is_test(p.name):
            continue
        shown = names.display(p.name)
        mine: list[str] = []
        for i in p.dept_ids:
            if i in dept_ids and i not in mine:
                mine.append(i)
        headed = heads.get(p.user_id, set())
        primary = next((i for i in mine if i in headed), None) or (mine[0] if mine else None)
        # 头像：钉钉里没设的传空字符串（清掉我们这边存的），不是 None（None 是「不动」）
        users.append(ImportUser(p.user_id, names.username(shown), shown, primary, mine, p.title, p.avatar or ""))
    company = next((d.name for d in org.depts if d.parent_id is None), None)
    return ImportData(company, depts, users, DINGTALK, dict(binds) if binds else None)


# 测试时换成假的：set_client_factory(lambda: DingTalkClient("k", "s", transport=...))
_client_factory = DingTalkClient


def set_client_factory(factory) -> None:  # noqa: ANN001
    global _client_factory
    _client_factory = factory or DingTalkClient


def sync(db, me, default_password: str | None, binds: dict[str, str] | None, dry_run: bool) -> dict[str, Any]:  # noqa: ANN001
    """和钉钉同步组织架构：拉部门和人 → 整理成名单 → 走整批导入。"""
    from app.modules.org import import_service

    if len(default_password or "") < 8:
        raise ApiError.rule("PASSWORD_TOO_SHORT", "默认口令至少 8 位")
    org = _client_factory().fetch_org()
    return import_service.run_import(db, me, to_import(org, binds), default_password, dry_run)
