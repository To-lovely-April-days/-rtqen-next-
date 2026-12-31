"""各项服务在不在：公司模型、数据库、知识库、存文件的目录、goose、工具用的几个容器。"""
from __future__ import annotations

import logging
import os
import shutil
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.config import settings
from app.core.db import Base, utcnow
from app.core.deps import CurrentUser
from app.core.kb_gateway import KbGateway
from app.goose.settings import goose_settings
from app.modules.accounts.models import AuditLog

log = logging.getLogger("rtqen.ops.health")

# 测试里换成假的
http_transport: httpx.BaseTransport | None = None


def _get(url: str, seconds: float, headers: dict[str, str] | None = None) -> httpx.Response:
    with httpx.Client(transport=http_transport, timeout=seconds, trust_env=False) as client:
        return client.get(url, headers=headers or {})


def reachable(url: str, seconds: float = 6.0, headers: dict[str, str] | None = None) -> bool:
    try:
        return _get(url, seconds, headers).is_success
    except (httpx.HTTPError, ValueError):
        return False


# ── 公司模型 ────────────────────────────────────────────────

def model_status(db: Session) -> dict[str, Any]:
    """对话模型在不在（后台首页状态条）：探一次 /v1/models，3 秒为限。
    模型的地址和名字现在在环境变量里（OPENAI_HOST / GOOSE_MODEL，接 goose 的那一组）。"""
    vision = runtime_config.get_str(db, "vision.enabled", "false").strip().lower() == "true"
    max_tokens = runtime_config.get_int(db, "model.chat.max_tokens", 1024)
    mode = (goose_settings.goose_provider or "openai").strip()
    name = (goose_settings.goose_model or "").strip()
    out: dict[str, Any] = {"mode": mode, "online": False, "name": name, "maxModelLen": None, "vision": vision,
                           "maxTokens": max_tokens, "error": None}
    base = (goose_settings.openai_host or "").strip().rstrip("/")
    if not base:
        out["error"] = "还没有配置公司模型的地址（OPENAI_HOST）"
        return out
    headers = {"Authorization": f"Bearer {goose_settings.openai_api_key}"} if goose_settings.openai_api_key else {}
    try:
        resp = _get(f"{base}/v1/models", 3.0, headers)
        out["online"] = resp.is_success
        if not resp.is_success:
            out["error"] = f"HTTP {resp.status_code}"
        else:
            data = resp.json().get("data")
            for m in data if isinstance(data, list) else []:
                if isinstance(m, dict) and isinstance(m.get("max_model_len"), int):
                    out["maxModelLen"] = m["max_model_len"]
                    break
    except httpx.TimeoutException:
        out["error"] = "3 秒内没有响应"
    except httpx.HTTPError:
        out["error"] = "连不上模型服务"
    except (ValueError, AttributeError):
        out["error"] = "返回格式不认识"
    return out


# ── 整体 ────────────────────────────────────────────────────

def kb_label() -> str:
    return "RAGFlow 知识库" if settings.ragflow_url.strip() else "内存里的假知识库（没配 RAGFLOW_URL）"


def system_health(db: Session, kb: KbGateway) -> dict[str, Any]:
    """一张总表：每一项 ``{"ok": 真假, "detail": 说明}``。"""
    from app.modules.ops import backup

    out: dict[str, Any] = {}
    try:
        db.execute(text("SELECT 1"))
        out["database"] = {"ok": True, "detail": "PostgreSQL" if backup.is_postgres() else "SQLite（本机试用）"}
    except Exception as e:  # noqa: BLE001
        out["database"] = {"ok": False, "detail": type(e).__name__}

    if not settings.ragflow_url.strip():
        out["knowledgeBase"] = {"ok": False, "detail": "没配 RAGFLOW_URL，用的是内存里的假知识库（重启就清空）"}
    else:
        try:
            n = len(kb.list_datasets())
            out["knowledgeBase"] = {"ok": True, "detail": f"连得上，{n} 个库"}
        except Exception as e:  # noqa: BLE001
            out["knowledgeBase"] = {"ok": False, "detail": f"连不上（{type(e).__name__}）"}

    root = Path(settings.files_dir).resolve()
    try:
        root.mkdir(parents=True, exist_ok=True)
        probe = root / ".rtqen-write-test"
        probe.write_bytes(b"ok")
        probe.unlink()
        free = shutil.disk_usage(root).free
        out["files"] = {"ok": free > 1024 ** 3, "detail": f"{root}，还剩 {free / 1024 ** 3:.1f} GB", "freeBytes": free}
    except OSError as e:
        out["files"] = {"ok": False, "detail": f"{root} 写不了（{type(e).__name__}）"}

    model = model_status(db)
    out["model"] = {"ok": bool(model["online"]), "detail": model["error"] or model["name"] or "在线"}

    kind = (goose_settings.goose_runner or "local").strip().lower()
    running = 0
    try:
        from app.goose.runner import get_runner

        running = len(getattr(get_runner(), "_instances", {}) or {})
        ok, detail = True, ("每人一个容器" if kind == "docker" else "本机进程") + f"，现在起着 {running} 份"
        if kind != "docker" and goose_settings.developer_tools:
            ok, detail = False, "本机进程这种跑法下开了「跑命令、写文件」（GOOSE_DEVELOPER_TOOLS），助手能读到后端的密钥，请关掉或换成每人一个容器"
    except Exception as e:  # noqa: BLE001
        ok, detail = False, str(e)[:200]
    out["goose"] = {"ok": ok, "detail": detail, "runner": kind, "running": running}

    if not backup.is_postgres():
        out["backup"] = {"ok": False, "detail": backup.MSG_SQLITE}
    else:
        bad = backup.alerts(db)
        out["backup"] = {"ok": not bad and shutil.which("pg_dump") is not None,
                         "detail": "；".join(f"{a['kind']} 连着失败 {a['consecutiveFailures']} 次" for a in bad)
                         or ("正常" if shutil.which("pg_dump") else backup.MSG_NO_PG_DUMP)}
    out["ok"] = all(v.get("ok") for v in out.values() if isinstance(v, dict))
    return out


# ── 工具用的几个容器 ────────────────────────────────────────

def _origin(url: str) -> str:
    u = urlsplit(url)
    return f"{u.scheme}://{u.netloc}" if u.scheme and u.netloc else url.rstrip("/")


def tools_health(db: Session, me: CurrentUser) -> dict[str, Any]:
    """运行环境检查：跑代码的、搜索、转 PDF、浏览器、画图、流程模拟连不连得上；几样数据在不在。"""
    from app.tools import services
    from app.tools.outbound import searx_url

    cfg = lambda key, default="": runtime_config.get_str(db, key, default).strip()  # noqa: E731
    image_base = services.image_gen_url(db)
    dwsim_headers = {}
    token = os.environ.get("DWSIM_TOKEN", "").strip()
    if token:
        dwsim_headers["X-MCP-Token"] = token
    out: dict[str, Any] = {
        "sandbox": reachable(services.sandbox_url(db).rstrip("/") + "/health"),
        "search": reachable(searx_url(db).rstrip("/") + "/healthz"),
        "office": reachable(_origin(cfg(services.CONFIG_OFFICE_URL) or services.DEFAULT_OFFICE_URL) + "/health"),
        "browser": reachable((cfg(services.CONFIG_BROWSER_URL) or services.DEFAULT_BROWSER_URL).rstrip("/") + "/health"),
        "dwsim": reachable(services.dwsim_url(db) + "/health", headers=dwsim_headers),
        "imagegenSet": bool(image_base),
        "imagegen": bool(image_base) and reachable(image_base + "/healthz"),
        "epo": bool(cfg("assistant.epo_api_key")) and bool(cfg("assistant.epo_secret_api_key")),
        "vision": cfg("vision.enabled", "false").lower() == "true",
        "hazchem": _table_has_rows(db, ("hazard_chemical", "hazard_chemicals")),
    }
    users = total = 0
    try:
        from app.modules.memory import service as memory

        users, total = memory.stats(db, me.company_id)
    except Exception:  # noqa: BLE001 记忆那块没装、表还没建：按 0 算
        db.rollback()
    out["memory"] = {"users": int(users), "total": int(total)}      # 只给条数，不给内容
    return out


def _table_has_rows(db: Session, names: tuple[str, ...]) -> bool:
    for name in names:
        table = Base.metadata.tables.get(name)
        if table is not None:
            try:
                return db.execute(select(table).limit(1)).first() is not None
            except Exception:  # noqa: BLE001
                db.rollback()
                return False
    return False


def tools_stats(db: Session) -> dict[str, Any]:
    """近 7 天每个工具调用了几次、失败几次。

    数的是操作记录：老系统记成 ``qa.tool``（工具名在 detail.tool 里），现在各工具记成 ``tool.<工具名>``。
    没有记操作记录的工具这里数不到。"""
    since = utcnow() - timedelta(days=7)
    rows = db.execute(select(AuditLog.action, AuditLog.detail, AuditLog.result).where(
        AuditLog.at >= since, (AuditLog.action == "qa.tool") | AuditLog.action.like("tool.%"))).all()
    by: dict[str, list[int]] = {}
    total = 0
    for action, detail, result in rows:
        if action == "tool.denied":
            continue
        d = detail if isinstance(detail, dict) else {}
        tool = str(d.get("tool") or "?") if action == "qa.tool" else action[len("tool."):]
        ms = d.get("ms") if isinstance(d.get("ms"), (int, float)) else 0
        cur = by.setdefault(tool, [0, 0, 0])
        cur[0] += 1
        cur[1] += 0 if result == "Success" else 1
        cur[2] += int(ms)
        total += 1
    asks = db.scalar(select(func.count()).select_from(AuditLog).where(
        AuditLog.at >= since, AuditLog.action.in_(("qa.assistant.ask", "chat.ask")))) or 0
    tools = sorted(({"tool": k, "calls": v[0], "failed": v[1], "avgMs": v[2] // v[0] if v[0] else 0}
                    for k, v in by.items()), key=lambda x: -x["calls"])
    return {"total": total, "asks": int(asks), "files": _made_files(db, since),
            "delegate": {"runs": 0, "avgTasks": 0, "failedPct": 0}, "tools": tools, "catalog": []}


def _made_files(db: Session, since) -> list[dict[str, Any]]:  # noqa: ANN001
    """助手做的文件：每种做了几份、几份检查没过。做文件那块的表还没有时给空的。"""
    table = Base.metadata.tables.get("made_file")
    if table is None or not {"kind", "ok", "created_at"} <= set(table.c.keys()):
        return []
    try:
        rows = db.execute(select(table.c.kind, table.c.ok).where(table.c.created_at >= since)).all()
    except Exception:  # noqa: BLE001
        db.rollback()
        return []
    out: dict[str, list[int]] = {}
    for kind, ok in rows:
        if kind in ("dwxmz", "png", "dxf", "step"):
            continue
        cur = out.setdefault("xlsx" if kind == "csv" else str(kind), [0, 0])
        cur[0 if ok else 1] += 1
    return [{"kind": k, "made": v[0], "failed": v[1]} for k, v in sorted(out.items())]


def test_search(db: Session, me: CurrentUser, query: str) -> dict[str, Any]:
    """试一下联网搜索（同样会先隐去内部信息）。"""
    import time

    from app.tools import outbound

    started = time.monotonic()
    q, changed = outbound.redact_for(db, me, query or "")
    engines = runtime_config.get_str(db, "assistant.searx_engines", "bing,360search,baidu,sogou")
    try:
        result = outbound.searx_search(outbound.searx_url(db), q, engines, 8)
    except outbound.SearchUnavailable as e:
        return {"ok": False, "query": q, "redacted": changed, "error": str(e)}
    hits = result.hits
    per: dict[str, int] = {}
    for h in hits:
        per[h.engine] = per.get(h.engine, 0) + 1
    return {
        "ok": bool(hits), "query": q, "redacted": changed, "seconds": round(time.monotonic() - started, 1),
        "count": len(hits), "engines": per,
        "hits": [{"title": h.title, "url": h.url, "snippet": h.snippet, "engine": h.engine} for h in hits[:3]],
        "failed": [{"engine": e, "reason": r} for e, r in result.failed],
        "error": None if hits else ("搜索引擎都没返回结果" if result.failed else "搜索服务没有返回结果"),
    }
