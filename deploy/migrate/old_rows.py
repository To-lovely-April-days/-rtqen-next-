"""搬老数据时一行一行的换算：老系统写进去的样子 → 新系统读得懂的样子。给 migrate_old.py 用，不单独跑。

每条都是照着老系统写入的代码和新系统读取的代码对出来的（两边不一样、照搬会出错或露出不该露的才换）。
"""
from __future__ import annotations

import json
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VIRTUAL_PREFIX = "virtual:"             # 老系统给故障案例开的空壳条目，没有原件；新系统的案例另外存
PENDING_PREFIX = "pending-sync:"        # 总部的共享文件还没拉下来的占位，没有原件
PRIVATE_NAME = "（没分享的文件）"
NOT_RESUMED = "（换了新系统，没有接着做；需要的话请重新说一遍）"
NOBODY = uuid.UUID(int=0)               # 别家公司交来的案例，录入人写的是全 0
OLD_DEFAULT_ADMIN_PASSWORD = "Admin@12345"

# 不搬的系统设置。写的是老系统自己的地址、文件夹、老检索的参数，搬过来会盖掉新系统部署时配好的
SKIP_KEYS = {
    "sync.hq_url", "sync.token", "sync.accept_token",
    "model.chat.provider", "model.chat.url", "model.chat.name", "model.chat.api_key",
    "model.chat.context_tokens", "model.chat.max_tokens", "model.chat.temperature", "vision.url", "vision.name",
    "backup.dir", "backup.remote_dir",
    "assistant.sandbox_url", "browser.url", "assistant.dwsim_url", "assistant.dwsim_files_dir", "assistant.searx_url",
    "pdf.converter_url", "ppt.template_dir", "assistant.hazchem_file", "assistant.engine",
}
SKIP_PREFIXES = ("retrieval.", "model.embedding.", "model.rerank.", "parser.", "chunking.", "assistant.mcp.url.")
KEEP_KEYS = {"retrieval.rerank_top_n"}
_SECRET = re.compile(r"key|token|secret|password|conf", re.I)


def skip_setting(key: str) -> bool:
    return key not in KEEP_KEYS and (key in SKIP_KEYS or key.startswith(SKIP_PREFIXES))


def shown_setting(key: str, value: Any) -> str:
    """报告里怎么写一条没搬的设置：密钥、口令只说有没有，不写出来。"""
    text = "" if value is None else str(value).strip()
    if text and _SECRET.search(key.rsplit(".", 1)[-1]):
        text = "（有值，不显示）"
    return f"{key} = {re.sub(r'//[^/@]*@', '//', text)[:120] or '（空）'}"


def plain_json(value: Any) -> Any:
    """要存进 JSON 列的：里面的编号写成字符串。"""
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, list | tuple):
        return [plain_json(v) for v in value]
    if isinstance(value, dict):
        return {k: plain_json(v) for k, v in value.items()}
    return value


def load_map_tools() -> Any:
    """老工具名 → 新工具名的对照（skills/tools/convert.py，和转自带技能时用的是同一份）。"""
    for root in (Path(__file__).resolve().parent.parent.parent, Path.cwd()):
        if (root / "skills" / "tools" / "convert.py").is_file():
            sys.path.append(str(root / "skills" / "tools"))
            from convert import map_tools

            return lambda text: map_tools(text)[0] if isinstance(text, str) and text else text
    raise RuntimeError("找不到 skills/tools/convert.py（老工具名和新工具名的对照）。")


def paper_card(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        d = json.loads(value)
    except ValueError:
        return None
    return {k[:1].lower() + k[1:]: v for k, v in d.items()} if isinstance(d, dict) else None


def fault_case(row: dict[str, Any]) -> None:
    """案例的正文只在老知识库的分块里，要重新送进新知识库：标成「还没跟上」，后台会补。"""
    row["kb_dirty"] = row.get("created_by_id") != NOBODY
    row["shared_kb_dirty"] = row.get("sync_status") == "Shared"
    for c in ("kb_dataset_id", "kb_doc_id", "shared_kb_dataset_id", "shared_kb_doc_id"):
        row[c] = None


def improvement(row: dict[str, Any], map_tools: Any, remap: dict[uuid.UUID, uuid.UUID]) -> None:
    for col in ("change", "before"):                   # 里面记着改的是哪个技能、哪个人：编号对上已有的那一个
        if isinstance(row.get(col), dict):
            row[col] = {k: _swap(v, remap) if k in ("skillId", "userId", "termId") else v for k, v in row[col].items()}
    if row.get("type") == "skill":                     # 和技能正文换成一样的，撤回时才找得到那一段
        for col, key in (("change", "add"), ("before", "block")):
            if isinstance(row.get(col), dict) and key in row[col]:
                row[col] = {**row[col], key: map_tools(row[col][key])}
    if row.get("type") != "memory" and row.get("status") in ("Proposed", "Testing", "Ready"):
        row.update(status="Failed", error="从老系统搬过来的，要在新系统里重新试一遍", test=None, tested_at=None)
    test = row.get("test")
    if isinstance(test, dict) and isinstance(test.get("rows"), list):
        row["test"] = {**test, "rows": [{**r, "answer": "（已隐去）"} if isinstance(r, dict) and r.get("answer") else r
                                        for r in test["rows"]]}


def _swap(value: Any, remap: dict[uuid.UUID, uuid.UUID]) -> Any:
    try:
        old = uuid.UUID(str(value))
    except ValueError:
        return value
    return str(remap[old]) if old in remap else value


def attachment(row: dict[str, Any]) -> None:
    row["next_attempt_at"] = None
    if row.get("status") not in ("Parsed", "Failed"):
        row.update(status="Failed", error="搬到新系统时还没读完，请重新上传一次")


def lit_task(row: dict[str, Any]) -> None:
    if row.get("status") in ("Queued", "Running", "Stopping"):
        row.update(status="Failed", error="搬到新系统时还没做完，请重新发起",
                   finished_at=row.get("finished_at") or datetime.now(timezone.utc))


def _doc_id(card: dict[str, Any]) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(card.get("docId") or card.get("DocId") or ""))
    except ValueError:
        return None


def message(row: dict[str, Any], asker: Any, private: dict[uuid.UUID, Any], used_files: bool) -> bool:
    """一条回答。``private``：没分享的文件 → 谁传的。返回这条里有没有别人没分享的文件（正文是照它写的，正文不动）。"""
    others = False

    def is_hidden(card: dict[str, Any]) -> bool:
        i = _doc_id(card)
        return i in private and private[i] != asker

    payload = dict(row["payload"]) if isinstance(row.get("payload"), dict) else None
    sources = row.get("sources") if isinstance(row.get("sources"), list) else None
    if sources is not None:
        clean = []
        for s in sources:
            if isinstance(s, dict):
                s = {**s, "images": []}                # 图在老知识库里，不搬
                if is_hidden(s):
                    others = True
                    s.update(docTitle=PRIVATE_NAME, excerpt="")
            clean.append(s)
        row["sources"] = clean
    ledger = None
    if payload is not None:
        # 老助手做到一半的现场，新系统接不上，里面还有资料全文：不要。但没答完的回答用过哪些资料只记在这里，先留下名目
        for part in (payload.pop("checkpoint", None), payload.pop("pending", None)):
            run = part.get("run") if isinstance(part, dict) else None
            cards = run.get("evidence") if isinstance(run, dict) else None
            if isinstance(cards, list) and cards and not isinstance(payload.get("evidence"), dict):
                payload["evidence"] = {"other": [], "used": [
                    {**{k: c.get(k) for k in ("n", "kind", "docId", "title", "fileName", "section", "pageNo", "classification")},
                     "text": "", "highlights": []} for c in cards if isinstance(c, dict)]}
        if payload.get("ask") and not payload.get("answered"):
            payload["answered"] = NOT_RESUMED
        if payload.get("interrupted") and not payload.get("resumed"):
            payload["resumed"] = NOT_RESUMED
        if isinstance(payload.get("searches"), list):
            payload["searches"] = [{k: v for k, v in s.items() if k != "hints"} if isinstance(s, dict) else s
                                   for s in payload["searches"]]
        ev = payload.get("evidence")
        if isinstance(ev, dict):
            ev = dict(ev)
            for part in ("used", "other"):
                cards = []
                for c in ev.get(part) or []:
                    if isinstance(c, dict) and is_hidden(c):
                        others = True
                        c = {**c, "title": PRIVATE_NAME, "text": "", "fileName": None, "section": None, "highlights": []}
                    cards.append(c)
                ev[part] = cards
            payload["evidence"] = ev
        if used_files and isinstance(payload.get("artifacts"), list):
            payload["artifacts"] = [{**a, "fromFiles": True} if isinstance(a, dict) and a.get("kind") in ("calc", "file", "made_image")
                                    else a for a in payload["artifacts"]]
        table = payload.get("table") if isinstance(payload.get("table"), dict) else {}
        if payload.get("kind") == "table" or (payload.get("kind") == "multi_agent" and table):
            seen = table.get("amountVisible", payload.get("amountVisible", True))
            ledger = {"kind": "ledger", "title": "项目台账", "text": "", "highlights": [],
                      "classification": "Confidential" if seen else "Internal"}
    # 老的资料问答没写依据：补上，「质量」页才知道这条用了哪些资料、谁能看
    if row.get("sources") and not isinstance((payload or {}).get("evidence"), dict):
        payload = payload or {"kind": "knowledge"}
        payload["evidence"] = {"used": [
            {"kind": "doc", "docId": s.get("docId"), "title": s.get("docTitle"), "text": "", "section": s.get("section"),
             "pageNo": s.get("pageNo"), "classification": s.get("classification"), "score": s.get("score"), "highlights": []}
            for s in row["sources"] if isinstance(s, dict)], "other": []}
    if ledger and payload is not None:
        ev = payload.get("evidence") if isinstance(payload.get("evidence"), dict) else {}
        payload["evidence"] = {"used": [*(ev.get("used") or []), ledger], "other": ev.get("other") or []}
    if row.get("payload") is not None or payload is not None:
        row["payload"] = payload if payload is not None else row["payload"]
    if row.get("no_result_hints") is not None and row.get("intent") != "assistant":
        row["no_result_hints"] = json.dumps([row.get("rewritten_query") or row.get("question") or ""], ensure_ascii=False)
    return others


def template_turns(messages: list[Any]) -> list[dict[str, Any]]:
    """老系统「按模板做文件」那段对话的文字 → 一问一答。messages 按先后排好，有 id、role、content、at。"""
    out: list[dict[str, Any]] = []
    asked: list[str] = []
    for m in messages:
        if str(m.role).lower() == "user":
            asked.append(m.content or "")
            last = m
            continue
        out.append({"id": uuid.uuid5(NOBODY, f"gen_chat_message:{m.session_id}:{m.id}"), "question": "\n".join(asked),
                    "answer": m.content or "", "at": m.at, "intent": "generate"})
        asked = []
    if asked:
        out.append({"id": uuid.uuid5(NOBODY, f"gen_chat_message:{last.session_id}:{last.id}"), "question": "\n".join(asked),
                    "answer": "", "at": last.at, "intent": "generate"})
    return out


# 原件文件夹里不搬的：老的三维预览（格式换了，打开时会重做）、老的文件封面（新系统不用）
_SKIP_FILE = re.compile(r"^(made/[^/]*-mesh\d*\.json|doc-covers/.*)$")


def skip_file(rel: str) -> bool:
    return bool(_SKIP_FILE.match(rel))
