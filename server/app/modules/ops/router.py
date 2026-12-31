"""运维的接口（后台「系统设置」「管理首页」用），都要 ``system.config`` 权限。

- ``GET  /api/ops/model-status``           对话模型在不在
- ``GET  /api/ops/health``                 一张总表：数据库、知识库、存文件的目录、模型、goose、备份
- ``GET  /api/ops/backup/status``          最近一次各类备份
- ``POST /api/ops/backup/run``             立即执行一类备份
- ``GET  /api/ops/alerts``                 告警（备份失败且之后还没成功过）
- ``POST /api/ops/backup/{编号}/ack``      我已知悉（只记不撤）
- ``GET  /api/ops/embedding-consistency``  知识库对账的那一行数字（老地址；数的是文件）
- ``POST /api/ops/embedding-rebuild``      把对不上的重新送进知识库（老地址）
- ``GET  /api/ops/kb-consistency``         对账的完整清单（``?deep=true`` 一份份去问知识库）
- ``POST /api/ops/kb-consistency/repush``  同 embedding-rebuild
- ``GET  /api/ops/remote-access``          终端绑定和最近登录
- ``GET  /api/ops/tools/stats`` ``/health``、``POST /api/ops/tools/test-search`` ``/test-epo``  助手工具那一页

另外挂着 goose 容器用的模型转发（``/internal/model/...``，见 app/goose/docker_runner.py），
并在启动时：起备份的后台调度、认回还跑着的 goose 容器、套上「从 goose 容器那张网来的只许碰两处」。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from datetime import timedelta

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.db import get_db, utcnow
from app.core.deps import CurrentUser, require_permission
from app.core.errors import ApiError
from app.core.kb_gateway import KbGateway, get_kb_gateway
from app.core.schemas import CamelModel
from app.goose import docker_runner
from app.goose.settings import goose_settings
from app.modules.accounts.models import AppUser, AuditLog, UserTerminal
from app.modules.accounts.permissions import PermissionKeys
from app.modules.documents.storage import FileStorage, get_storage
from app.modules.ops import backup, consistency, health
from app.modules.ops.models import BackupRun

log = logging.getLogger("rtqen.ops")

_config = require_permission(PermissionKeys.SYSTEM_CONFIG)

router = APIRouter(prefix="/api/ops", tags=["ops"])
routers = [router, docker_runner.model_router]


# ── 启停 ────────────────────────────────────────────────────

_stop: asyncio.Event | None = None
_worker: asyncio.Task | None = None


async def on_startup(app) -> None:  # noqa: ANN001
    global _stop, _worker
    with contextlib.suppress(Exception):
        from app.modules.org import config_keys

        config_keys.register_keys(numeric=[backup.KEY_KEEP_INCREMENTAL, backup.KEY_KEEP_FULL])
    _stop = asyncio.Event()
    _worker = asyncio.create_task(backup.worker(_stop), name="backup-worker")
    if (goose_settings.goose_runner or "local").strip().lower() == "docker":
        docker_runner.install_gate(app)
        try:
            from app.goose.runner import get_runner

            await get_runner().adopt()
        except Exception as e:  # noqa: BLE001 Docker 这会儿连不上不拦着启动，用到的时候会说清楚
            log.warning("没能认回还跑着的 goose 容器：%s", e)


async def on_shutdown(app) -> None:  # noqa: ANN001, ARG001
    global _stop, _worker
    stop, worker, _stop, _worker = _stop, _worker, None, None
    if stop is not None:
        stop.set()
    if worker is not None:
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await worker
    await docker_runner.close_model_client()


# ── 模型、总表 ──────────────────────────────────────────────

@router.get("/model-status")
def model_status(_: CurrentUser = Depends(_config), db: Session = Depends(get_db)):
    return health.model_status(db)


@router.get("/health")
def system_health(_: CurrentUser = Depends(_config), db: Session = Depends(get_db),
                  kb: KbGateway = Depends(get_kb_gateway)):
    return health.system_health(db, kb)


# ── 备份 ────────────────────────────────────────────────────

@router.get("/backup/status")
def backup_status(_: CurrentUser = Depends(_config), db: Session = Depends(get_db)):
    return backup.status(db)


class RunBody(CamelModel):
    kind: str


@router.post("/backup/run")
def run_backup(body: RunBody, me: CurrentUser = Depends(_config)):
    """立即执行一类备份。备份本身失败不算接口出错：返回 ``ok=false`` 和原因，界面照着显示。"""
    run = backup.run_backup(body.kind, me.id, me.username)
    return {"id": run.id, "ok": run.ok, "target": run.target, "sizeBytes": run.size_bytes, "error": run.error}


@router.get("/alerts")
def alerts(_: CurrentUser = Depends(_config), db: Session = Depends(get_db)):
    return backup.alerts(db)


@router.post("/backup/{run_id}/ack", status_code=204)
def acknowledge(run_id: uuid.UUID, me: CurrentUser = Depends(_config), db: Session = Depends(get_db)) -> Response:
    """知悉告警：只记操作记录和知悉人，不撤告警。"""
    run = db.get(BackupRun, run_id)
    if run is None:
        raise ApiError.not_found("NOT_FOUND", "没有这条备份记录")
    run.acknowledged_by = me.id
    run.acknowledged_at = utcnow()
    db.commit()
    write_audit("backup.acknowledge", user=me, target_type="backup_run", target_id=run_id,
                detail={"note": "知悉不撤告警，须同类型备份成功一次才消"})
    return Response(status_code=204)


# ── 知识库对账 ──────────────────────────────────────────────

def _report(db: Session, kb: KbGateway, deep: bool, fresh: bool = False) -> consistency.Report:
    if deep:
        report = None if fresh else consistency.kept()
        if report is None:
            report = consistency.check(db, kb, deep=True)
            consistency.keep(report)
        return report
    return consistency.kept() or consistency.check(db, None, deep=False)


@router.get("/embedding-consistency")
def embedding_consistency(_: CurrentUser = Depends(_config), db: Session = Depends(get_db),
                          kb: KbGateway = Depends(get_kb_gateway)):
    """页面底下常驻的那一行。快查（不去问知识库）；10 分钟内做过细查就用细查的结果。"""
    return consistency.view(_report(db, kb, deep=False), health.kb_label())


@router.get("/kb-consistency")
def kb_consistency(deep: bool = Query(False), refresh: bool = Query(False),
                   _: CurrentUser = Depends(_config), db: Session = Depends(get_db),
                   kb: KbGateway = Depends(get_kb_gateway)):
    return consistency.view(_report(db, kb, deep, refresh), health.kb_label())


def _repush(me: CurrentUser, db: Session, kb: KbGateway, storage: FileStorage) -> dict[str, int]:
    report = consistency.check(db, kb, deep=True)             # 动手之前一定重新细查一遍
    if not report.reachable and not report.items:
        raise ApiError(503, "KB_UNREACHABLE", "知识库现在连不上，没法对账。等它恢复后再点。")
    items = list(report.items)
    db.commit()
    result = consistency.repush(db, kb, storage, me.id, items)
    write_audit("kb.repush", user=me, detail={"mismatched": len(items), **result,
                                               "reasons": sorted({m.reason for m in items})})
    return result


@router.post("/embedding-rebuild")
def embedding_rebuild(me: CurrentUser = Depends(_config), db: Session = Depends(get_db),
                      kb: KbGateway = Depends(get_kb_gateway), storage: FileStorage = Depends(get_storage)):
    return _repush(me, db, kb, storage)


@router.post("/kb-consistency/repush")
def kb_repush(me: CurrentUser = Depends(_config), db: Session = Depends(get_db),
              kb: KbGateway = Depends(get_kb_gateway), storage: FileStorage = Depends(get_storage)):
    return _repush(me, db, kb, storage)


# ── 远程接入一览 ────────────────────────────────────────────

@router.get("/remote-access")
def remote_access(_: CurrentUser = Depends(_config), db: Session = Depends(get_db)):
    """终端绑定关系 + 最近 7 天的登录（来自操作记录）。"""
    rows = db.execute(select(UserTerminal, AppUser).join(AppUser, AppUser.id == UserTerminal.user_id)
                      .order_by(AppUser.username)).all()
    bindings = [{
        "id": t.id, "terminalId": t.terminal_id, "name": t.name, "isActive": t.is_active, "boundAt": t.bound_at,
        "lastSeenAt": t.last_seen_at, "lastIp": t.last_ip,
        "user": u.username, "display": u.display_name,            # 老接口的两个名字
        "username": u.username, "displayName": u.display_name,    # 界面读的是这两个
        "online": u.active_terminal_id == t.terminal_id and u.active_session_id is not None,
    } for t, u in rows]
    since = utcnow() - timedelta(days=7)
    logins = db.scalars(select(AuditLog).where(AuditLog.action == "auth.login", AuditLog.at > since)
                        .order_by(AuditLog.at.desc()).limit(100)).all()
    return {"bindings": bindings,
            "recentLogins": [{"at": a.at, "username": a.username, "result": a.result, "ip": a.ip,
                              "terminalId": a.terminal_id} for a in logins]}


# ── 助手工具那一页 ──────────────────────────────────────────

@router.get("/tools/stats")
def tools_stats(_: CurrentUser = Depends(_config), db: Session = Depends(get_db)):
    return health.tools_stats(db)


@router.get("/tools/health")
def tools_health(me: CurrentUser = Depends(_config), db: Session = Depends(get_db)):
    return health.tools_health(db, me)


class TestSearchBody(CamelModel):
    query: str | None = None


@router.post("/tools/test-search")
def test_search(body: TestSearchBody, me: CurrentUser = Depends(_config), db: Session = Depends(get_db)):
    return health.test_search(db, me, body.query or "")


@router.post("/tools/test-epo")
def test_epo(_: CurrentUser = Depends(_config), db: Session = Depends(get_db)):
    """试一下欧洲专利局的密钥。没填密钥直接说；填了的话交给查论文专利那块去验（那块没装时如实说验不了）。"""
    from app.core import runtime_config

    key = runtime_config.get_str(db, "assistant.epo_api_key", "").strip()
    secret = runtime_config.get_str(db, "assistant.epo_secret_api_key", "").strip()
    if not key or not secret:
        return {"ok": False, "error": "还没填密钥"}
    check = None
    for mod_name in ("app.modules.academic.literature", "app.modules.academic.service", "app.tools.literature"):
        try:
            mod = __import__(mod_name, fromlist=["check_patent_key"])
        except Exception:  # noqa: BLE001
            continue
        check = getattr(mod, "check_patent_key", None)
        if callable(check):
            break
        check = None
    if check is None:
        return {"ok": False, "error": "查专利那块还没接上，现在验不了这对密钥"}
    try:
        return {"ok": bool(check(key, secret))}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:200]}
