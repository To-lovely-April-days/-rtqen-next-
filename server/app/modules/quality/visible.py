"""后台看别人的一条回答时，按**看的人**自己的权限裁一遍。

「回答质量」给的权限是管资料（corpus.manage），不是什么都能看：别人的回答里可能引着采购价、合同金额、
他自己打不开的机密文件，系统发现的问题单又是自动建的，提问的人并不知道。规矩和在别处看这些东西时一样：

- 采购价（price）、材料估算卡：要有看采购价的权限；
- 项目台账（ledger）：要能看台账；带金额的那种（记的是「机密」）还要看得了机密；
- 资料（doc）：这份文件他现在打得开才给；找不到是哪份的不给；
- 对话里带的附件、项目资料：是提问人自己的（可能就是从他资料夹里没分享的文件复制来的），不给；
- 其余的看密级。

看不了的依据不删掉，只留编号、种类、相关度和一句「你没有权限看」，这样「搜到几段、用上几段」照样对得上。
只要有一处看不了，回答正文、卡片、思考过程、工具算出来的数也一起不给：它们就是照那些依据写的，光遮依据没有用。
同一条对话前几问里有看不了的也算（追问时常常直接接着上面的数说）。
"""
from __future__ import annotations

import json
import uuid
from collections.abc import Iterable
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser
from app.modules.accounts.permissions import PermissionKeys as P
from app.modules.documents.access import Access
from app.modules.documents.enums import DocVisibility
from app.modules.documents.models import Document
from app.modules.prices import service as prices
from app.modules.projects import service as projects

HIDDEN_TITLE = "（你没有权限看这一条）"
HIDDEN_ANSWER = "（这条回答用到了你没有权限看的资料、价格或金额，正文不显示。要处理的话，请找有权限的同事。）"
HIDDEN_VALUE = "（已隐去）"

_PRICE_TOOLS = {"search_prices", "cost_estimate"}
_LEDGER_TOOLS = {"query_projects"}
_CASE_TOOLS = {"search_cases"}
_FILE_TOOLS = {"read_attachments", "compare_documents", "translate_file", "view_image", "ocr_image"}
# 只查公开资料的卡片：有看不了的依据时也还能给
_PUBLIC_CARDS = {"webpage", "lit", "chem", "hazard"}
# 这几样的搜索词、结果（「5 段」「0 条」）是看「当时怎么查的」要用的，留着；别的工具的说明和结果里可能就有数
_SEARCH_TOOLS = {"search_knowledge", "search_documents", "search_standards", "web_search", "open_webpage",
                 "search_literature", "search_prices", "query_projects", "search_cases"}


def _dicts(v: Any) -> list[dict[str, Any]]:
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def _uuid(v: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(v))
    except ValueError:
        return None


class Viewer:
    def __init__(self, db: Session, me: CurrentUser) -> None:
        self.db, self.me = db, me
        self.access = Access(db, me)
        self.price = prices.can_view(me)
        self.ledger = projects.can_read(me)
        self.cases = any(me.has(p) for p in (P.CASE_READ, P.CASE_WRITE, P.CASE_REVIEW))
        self._docs: dict[str, bool] = {}

    def _doc(self, doc_id: Any) -> bool:
        key = str(doc_id or "").strip()
        if not key:
            return False
        if key not in self._docs:
            ours = _uuid(key)
            # 存的是我们自己的文件编号；资料那块认不出时存的是知识库那边的编号
            doc = self.db.scalar(select(Document).where(
                or_(Document.id == ours, Document.kb_doc_id == key) if ours else Document.kb_doc_id == key).limit(1))
            self._docs[key] = doc is not None and self.access.can_read(doc)
        return self._docs[key]

    def card_ok(self, c: dict[str, Any]) -> bool:
        kind, level = c.get("kind") or "doc", c.get("classification")
        if kind == "price":
            return self.price
        if kind == "ledger":
            return self.ledger and self.me.can_see(level or "Confidential")
        if kind == "doc":
            return self._doc(c.get("docId"))
        if kind == "web":
            return True
        if kind == "attachment":
            return False
        return self.me.can_see(level or "Internal")

    def _tool_ok(self, tool: Any) -> bool:
        if tool in _PRICE_TOOLS:
            return self.price
        if tool in _LEDGER_TOOLS:
            return self.ledger
        if tool in _FILE_TOOLS:
            return False
        return self.cases if tool in _CASE_TOOLS else True

    def all_ok(self, payload: Any) -> bool:
        """这一条回答用到的东西他是不是都看得了。"""
        p = _load(payload)
        if not isinstance(p, dict):
            return True
        ev = p.get("evidence") if isinstance(p.get("evidence"), dict) else {}
        return (all(self.card_ok(c) for c in _dicts(ev.get("used")) + _dicts(ev.get("other")))
                and all(self._tool_ok(s.get("tool")) for s in _dicts(p.get("steps")))
                and not _from_files(p)
                and (self.price or all(a.get("kind") != "estimate" for a in _dicts(p.get("artifacts")))))

    def cut(self, payload: Any) -> Any:
        """有看不了的东西时，这一条能给他看的部分。"""
        p = _load(payload)
        if not isinstance(p, dict):
            return None
        # 一项项挑着给，不是一项项删：以后 payload 里多了新东西，默认是不给
        out: dict[str, Any] = {k: p[k] for k in ("kind", "seconds", "tokens", "level", "truncated", "interrupted") if k in p}
        out["restricted"] = True
        out["steps"] = [self._step(s) for s in _dicts(p.get("steps"))]
        out["artifacts"] = [a for a in _dicts(p.get("artifacts")) if a.get("kind") in _PUBLIC_CARDS]
        if isinstance(p.get("searches"), list):
            out["searches"] = p["searches"]
        ev = p.get("evidence")
        if isinstance(ev, dict):
            out["evidence"] = {k: [c if self.card_ok(c) else self._blank(c) for c in _dicts(ev.get(k))]
                               for k in ("used", "other")}
        vf = p.get("verify")
        if isinstance(vf, dict):
            out["verify"] = {**{k: vf[k] for k in ("cited", "checked", "verified") if isinstance(vf.get(k), int)},
                             "issues": [{"value": HIDDEN_VALUE} for _ in _dicts(vf.get("issues"))]}
        return out

    @staticmethod
    def _blank(c: dict[str, Any]) -> dict[str, Any]:
        return {"n": c.get("n"), "kind": c.get("kind") or "doc", "title": HIDDEN_TITLE, "docId": None, "section": None,
                "pageNo": None, "text": "", "highlights": [], "score": c.get("score"), "restricted": True}

    @staticmethod
    def _step(s: dict[str, Any]) -> dict[str, Any]:
        out = {k: s.get(k) for k in ("id", "tool", "label", "status", "seconds") if k in s}
        shown = s.get("tool") in _SEARCH_TOOLS
        return {**out, "detail": s.get("detail") if shown else None, "result": s.get("result") if shown else None}


def _from_files(p: dict[str, Any]) -> bool:
    """卡片上带着这个记号的：是拿对话里的附件算出来、做出来的（运行代码、做 PPT、改图）。"""
    return any(a.get("fromFiles") for a in _dicts(p.get("artifacts")))


def _load(payload: Any) -> Any:
    if isinstance(payload, str):
        try:
            return json.loads(payload)
        except ValueError:
            return None
    return payload


def for_viewer(db: Session, me: CurrentUser, payload: Any, answer: str | None,
               earlier: Iterable[Any] = ()) -> tuple[Any, str | None]:
    """（给他看的 payload, 给他看的回答）。``earlier``：同一条对话前几问的 payload。"""
    v = Viewer(db, me)
    if v.all_ok(payload) and all(v.all_ok(p) for p in earlier):
        return payload, answer
    return v.cut(payload), HIDDEN_ANSWER


def uses_private(db: Session, payloads: Iterable[Any]) -> bool:
    """这几条回答里有没有用到没分享的文件，或者提问人自己带的附件。有的话，由它写出来的东西都不能给别人看。"""
    docs: set[str] = set()
    for payload in payloads:
        p = _load(payload)
        if not isinstance(p, dict):
            continue
        if any(s.get("tool") in _FILE_TOOLS for s in _dicts(p.get("steps"))) or _from_files(p):
            return True
        ev = p.get("evidence") if isinstance(p.get("evidence"), dict) else {}
        for c in _dicts(ev.get("used")) + _dicts(ev.get("other")):
            if c.get("kind") == "attachment":
                return True
            if (c.get("kind") or "doc") == "doc" and c.get("docId"):
                docs.add(str(c["docId"]))
    return bool(private_docs(db, docs))


def private_docs(db: Session, doc_ids: Iterable[str]) -> set[str]:
    """这些编号（我们的或知识库那边的）里，哪些是没分享的、或者已经找不到了的。"""
    out = set()
    for key in {str(x) for x in doc_ids}:
        ours = _uuid(key)
        vis = db.scalar(select(Document.visibility).where(
            or_(Document.id == ours, Document.kb_doc_id == key) if ours else Document.kb_doc_id == key).limit(1))
        if vis is None or vis == DocVisibility.OWNER:
            out.add(key)
    return out
