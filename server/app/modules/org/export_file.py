"""把钉钉导出的「组织架构全览.html」转成导入用的名单。照搬 deploy/org-import/from_dingtalk.py，
只是拼音改用服务器自己的拼音表（names.py），不再只能在 Mac 上跑，算出来的账号名和钉钉同步的一样。

规则：
- 账号名 = 姓名拼音（小写、连写），姓是多音字的按姓氏读音；同音的后面加 2、3；
- 名字里带的手机号、公司前缀去掉；括号里的说明留在显示名里；名字里带「测试」的当测试账号跳过；
- 一个人在几个部门：他当主管的那个部门优先，否则取第一个；全部部门也一起带上；
- 职位：导出里这个人有职位才带上；每个部门的主管取钉钉里标的第一个主管。
"""
from __future__ import annotations

import json
import re
from typing import Any

from app.core.errors import ApiError
from app.modules.org import names
from app.modules.org.import_service import ImportData, ImportDept, ImportUser

_DATA = re.compile(r"const DATA = (\{.*?\});\s*\n", re.S)
_NORMAL_NAME = re.compile(r"[一-鿿（）()]{2,12}")


def convert(html: str) -> tuple[ImportData, list[dict[str, Any]]]:
    """返回（导入名单, 账号名单）。账号名单每行：姓名、账号名、部门、职位、备注（整理过名字的、同音加了数字的、跳过的都写在备注里）。"""
    m = _DATA.search(html)
    if m is None:
        raise ApiError.rule("ORG_FILE_INVALID", "这不是钉钉导出的「组织架构全览.html」：里面找不到组织架构数据")
    try:
        d = json.loads(m.group(1))
        persons: dict[str, dict[str, Any]] = d["persons"]
        depts: list[dict[str, Any]] = d["depts"]
    except (ValueError, KeyError, TypeError):
        raise ApiError.rule("ORG_FILE_INVALID", "导出文件里的组织架构数据读不出来，请重新导出一份") from None

    by_name = {p["name"]: pid for pid, p in persons.items()}
    managed: dict[str, list[str]] = {}        # 人 → 他当主管的部门
    for x in depts:
        for mgr in (x.get("managers") or [])[:1]:
            if mgr in by_name:
                managed.setdefault(by_name[mgr], []).append(str(x["id"]))
    dept_name = {str(x["id"]): x["name"] for x in depts}
    path = {str(x["id"]): str(x.get("path") or x["name"]).split(" / ", 1)[-1] for x in depts}

    people: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for pid, p in persons.items():
        raw = p["name"]
        if names.is_test(raw):
            skipped.append({"displayName": raw, "username": "", "department": "", "title": "", "note": "测试账号，跳过"})
            continue
        shown = names.display(raw)
        note = "" if shown == raw else f"原名「{raw}」"
        mine = [str(k) for k in (p.get("depts") or [])]
        dept = next((k for k in mine if k in managed.get(pid, [])), mine[0] if mine else None)
        if len(mine) > 1:
            note = (note + "；" if note else "") + f"在 {len(mine)} 个部门，归到「{dept_name.get(dept, '')}」"
        title = (p.get("title") or p.get("job") or "").strip() or None
        people.append({"key": pid, "displayName": shown, "deptKey": dept, "deptKeys": mine, "title": title, "note": note})

    taken: dict[str, int] = {}
    for x in people:
        u = names.username(x["displayName"])
        n = taken.get(u, 0) + 1
        taken[u] = n
        if n > 1:
            x["note"] = (x["note"] + "；" if x["note"] else "") + f"和别人同音，账号名后面加了 {n}"
            u = f"{u}{n}"
        x["username"] = u
        if not _NORMAL_NAME.fullmatch(x["displayName"]):
            x["note"] = (x["note"] + "；" if x["note"] else "") + "名字不是常规中文名，请核对"

    # 公司本身也在部门列表里（最上面那层，没有上级）：照钉钉的样子，各分公司挂在它下面
    data = ImportData(
        company=(d.get("meta") or {}).get("org"),
        departments=[ImportDept(str(x["id"]), x["name"],
                                None if x.get("parent") in (None, "") else str(x["parent"]),
                                by_name.get(x["managers"][0]) if x.get("managers") else None) for x in depts],
        users=[ImportUser(x["key"], x["username"], x["displayName"], x["deptKey"], x["deptKeys"], x["title"])
               for x in people],
    )
    accounts = [{"displayName": x["displayName"], "username": x["username"], "department": path.get(x["deptKey"], ""),
                 "title": x["title"] or "", "note": x["note"]}
                for x in sorted(people, key=lambda x: path.get(x["deptKey"], ""))] + skipped
    return data, accounts
