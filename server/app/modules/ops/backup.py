"""备份（老系统的 BackupService / BackupWorker）。

三种：
- 本地增量（LocalIncremental）：只把数据库导出一份（``pg_dump -Fc``）。名字沿用老系统，实际是「数据库快照」；
- 本地全量（LocalFull）：数据库导出 + 把上传的原件目录（FILES_ROOT）打成一个 tar.gz；
- 异地全量（RemoteFull）：做一份全量，再抄到配置的异地目录（挂进来的另一块盘、同步盘）。没配异地目录就不做。

知识库（RAGFlow）里的索引不备份：恢复以后由原件重新送进去（后台的「知识库对账」）。

规矩：
- 失败不能只写日志：记一条 backup_run（ok=false）加一条操作记录，告警一直挂着，直到同一种备份成功一次；
- 每 10 分钟看一遍哪种到期了；失败了不连着重试，等下一轮；
- 旧的备份按份数清理（``backup.keep_incremental`` / ``backup.keep_full``）；
- 只有 PostgreSQL 才备份。SQLite（本机试用）不做：后台那一轮直接不跑，手动点会得到一句说明。

怎么恢复见 deploy/README.md「备份和恢复」。
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import tarfile
import threading
import uuid
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.beijing import beijing_now
from app.core.config import settings
from app.core.db import new_id, session_scope, utcnow
from app.core.errors import ApiError
from app.modules.ops.models import BackupKind, BackupRun

log = logging.getLogger("rtqen.ops.backup")

KEY_DIR = "backup.dir"
KEY_REMOTE_DIR = "backup.remote_dir"
KEY_INCREMENTAL_HOURS = "backup.local_incremental_hours"
KEY_FULL_DAYS = "backup.local_full_days"
KEY_REMOTE_DAYS = "backup.remote_full_days"
KEY_KEEP_INCREMENTAL = "backup.keep_incremental"
KEY_KEEP_FULL = "backup.keep_full"

runtime_config.register_defaults({
    KEY_DIR: "data/backup",
    KEY_REMOTE_DIR: "",
    KEY_INCREMENTAL_HOURS: "6",
    KEY_FULL_DAYS: "7",
    KEY_REMOTE_DAYS: "3",
    KEY_KEEP_INCREMENTAL: "28",      # 留最近几份数据库快照（6 小时一份就是 7 天）
    KEY_KEEP_FULL: "4",              # 留最近几份全量（本地、异地各算各的）
})

MSG_SQLITE = "现在用的是 SQLite 文件库（本机试用），不做备份。正式环境用 PostgreSQL 时才备份。"
MSG_NO_PG_DUMP = "这台服务器（后端的镜像）里没有 pg_dump，备份不了数据库。构建后端镜像时不要关掉 WITH_PG_CLIENT。"
MSG_NO_REMOTE = "异地目标未配置（backup.remote_dir）——异地容灾这条线现在是断的"

POLL_SECONDS = 600
START_DELAY_SECONDS = 30

_run_lock = threading.Lock()


class BackupFailed(Exception):
    """这一次备份没成。话是给人看的，记进 backup_run.error。"""


def is_postgres() -> bool:
    return make_url(settings.database_url).get_backend_name() == "postgresql"


def _stamp() -> str:
    return beijing_now().strftime("%Y%m%d-%H%M%S")


def _short(text: str, limit: int = 300) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit]


def backup_dir(db: Session) -> Path:
    return Path(runtime_config.get_str(db, KEY_DIR, "data/backup").strip() or "data/backup").resolve()


def remote_dir(db: Session) -> str:
    return runtime_config.get_str(db, KEY_REMOTE_DIR, "").strip()


# ── 干活的三步 ──────────────────────────────────────────────

def pg_dump_command(database_url: str, out_file: Path) -> tuple[list[str], dict[str, str]]:
    """拼 pg_dump 的命令和要带的环境变量（口令走 PGPASSWORD，不出现在命令行里）。"""
    u = make_url(database_url)
    cmd = ["pg_dump", "-h", u.host or "127.0.0.1", "-p", str(u.port or 5432), "-U", u.username or "postgres",
           "-Fc", "-f", str(out_file), u.database or "rtqen"]
    return cmd, {"PGPASSWORD": u.password or ""}


def dump_database(directory: Path, prefix: str = "db") -> tuple[Path, int]:
    if not is_postgres():
        raise BackupFailed(MSG_SQLITE)
    directory.mkdir(parents=True, exist_ok=True)
    out = directory / f"{prefix}-{_stamp()}.dump"
    cmd, extra = pg_dump_command(settings.database_url, out)
    try:
        proc = subprocess.run(cmd, env={**os.environ, **extra}, capture_output=True, text=True, check=False)  # noqa: S603
    except FileNotFoundError:
        raise BackupFailed(MSG_NO_PG_DUMP) from None
    if proc.returncode != 0:
        with_file = out.exists()
        if with_file:
            out.unlink()
        raise BackupFailed(f"pg_dump 退出码 {proc.returncode}：{_short(proc.stderr)}")
    return out, out.stat().st_size


def archive_files(root: Path, out: Path) -> int:
    """把原件目录打成 tar.gz，返回大小。

    备份时系统照常在用：临时文件可能在读到之前被删、或者读的时候被改。这不算失败——
    那些文件本来就不该进备份，跳过去，归档照样完整（老系统是认 tar 的退出码 1，这里直接在打包时跳过）。
    真读不了、写不了才算失败。
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(out, "w:gz") as tar:
            for path in sorted(root.rglob("*")):
                if out == path or out in path.parents:
                    continue                                   # 备份目录正好在原件目录里面：别把自己打进去
                try:
                    tar.add(path, arcname=str(path.relative_to(root)), recursive=False)
                except FileNotFoundError:
                    continue                                   # 刚被删了
    except OSError as e:
        if out.exists():
            out.unlink()
        raise BackupFailed(f"文件归档失败：{_short(str(e))}") from e
    return out.stat().st_size


def full_backup(directory: Path) -> tuple[list[Path], int]:
    """数据库 + 原件。返回（产物，总大小）。"""
    db_file, db_size = dump_database(directory, "full")
    files_root = Path(settings.files_dir).resolve()
    if not files_root.is_dir():
        return [db_file], db_size
    tar_file = directory / f"files-{db_file.stem.removeprefix('full-')}.tar.gz"
    return [db_file, tar_file], db_size + archive_files(files_root, tar_file)


def remote_copy(directory: Path, remote: str) -> tuple[str, int]:
    if not remote:
        raise BackupFailed(MSG_NO_REMOTE)
    parts, size = full_backup(directory)
    target = Path(remote)
    copied = 0
    try:
        target.mkdir(parents=True, exist_ok=True)
        for part in parts:
            dest = target / part.name
            shutil.copyfile(part, dest)
            copied += dest.stat().st_size
    except OSError as e:
        raise BackupFailed(f"抄到异地目录没成：{_short(str(e))}") from e
    if copied < size:
        raise BackupFailed("异地副本大小与本地产物不一致")
    return str(target), copied


def prune(directory: Path, pattern: str, keep: int) -> list[str]:
    """按名字（名字里带时间）留最新的 keep 份，其余删掉。返回删了哪些。keep 小于 1 当 1。"""
    keep = max(1, int(keep))
    try:
        files = sorted((p for p in directory.glob(pattern) if p.is_file()), key=lambda p: p.name, reverse=True)
    except OSError:
        return []
    gone: list[str] = []
    for old in files[keep:]:
        try:
            old.unlink()
            gone.append(old.name)
        except OSError:
            log.warning("旧备份没删掉：%s", old)
    return gone


def _prune_after(db: Session, kind: str, directory: Path) -> None:
    keep_inc = runtime_config.get_int(db, KEY_KEEP_INCREMENTAL, 28)
    keep_full = runtime_config.get_int(db, KEY_KEEP_FULL, 4)
    if kind == BackupKind.LOCAL_INCREMENTAL:
        prune(directory, "db-*.dump", keep_inc)
    else:
        # 异地全量也会在本地留一份全量，所以本地的一起清
        prune(directory, "full-*.dump", keep_full)
        prune(directory, "files-*.tar.gz", keep_full)
        remote = remote_dir(db)
        if kind == BackupKind.REMOTE_FULL and remote:
            prune(Path(remote), "full-*.dump", keep_full)
            prune(Path(remote), "files-*.tar.gz", keep_full)


# ── 跑一次、记下来 ──────────────────────────────────────────

def run_backup(kind: str, requested_by: uuid.UUID | None = None, username: str | None = None) -> BackupRun:
    """跑一种备份并记一条 backup_run。自己开会话、自己提交。同一时刻只跑一个。"""
    if kind not in BackupKind.ALL:
        raise ApiError.rule("BACKUP_KIND_INVALID", "备份类型不对")
    if not is_postgres():
        raise ApiError.rule("BACKUP_NEEDS_POSTGRES", MSG_SQLITE)
    if not _run_lock.acquire(blocking=False):
        raise ApiError.rule("BACKUP_BUSY", "已经有一个备份在跑，等它跑完再点")
    try:
        with session_scope() as db:
            run = BackupRun(id=new_id(), kind=kind, started_at=utcnow())
            db.add(run)
            db.commit()
            directory, remote = backup_dir(db), remote_dir(db)
            db.commit()
            error: str | None = None
            try:
                if kind == BackupKind.LOCAL_INCREMENTAL:
                    path, size = dump_database(directory)
                    target = str(path)
                elif kind == BackupKind.LOCAL_FULL:
                    parts, size = full_backup(directory)
                    target = " + ".join(str(p) for p in parts)
                else:
                    target, size = remote_copy(directory, remote)
                run.ok, run.target, run.size_bytes = True, target, size
            except BackupFailed as e:
                error = str(e)
            except OSError as e:
                error = f"写备份文件出错：{_short(str(e))}"
            if error is not None:
                run.ok, run.error = False, error
                log.error("备份失败 %s：%s", kind, error)
            run.finished_at = utcnow()
            db.commit()
            if error is not None:
                # 失败须告警，不得仅写日志：操作记录一条 + 告警接口常驻展示
                write_audit("backup.failed", "Failed", user_id=requested_by,
                            username=username or ("backup-worker" if requested_by is None else "-"),
                            target_type="backup_run", target_id=run.id, detail={"kind": kind, "error": error})
            else:
                _prune_after(db, kind, directory)
            db.refresh(run)
            db.expunge(run)
            return run
    finally:
        _run_lock.release()


def due_kinds(db: Session) -> list[str]:
    """现在该跑哪几种：从没跑过的、离上一次开始已经过了间隔的。没配异地目录时不跑异地的（不空跑失败刷屏）。"""
    now = utcnow()
    plan = [
        (BackupKind.LOCAL_INCREMENTAL, timedelta(hours=runtime_config.get_int(db, KEY_INCREMENTAL_HOURS, 6))),
        (BackupKind.LOCAL_FULL, timedelta(days=runtime_config.get_int(db, KEY_FULL_DAYS, 7))),
        (BackupKind.REMOTE_FULL, timedelta(days=runtime_config.get_int(db, KEY_REMOTE_DAYS, 3))),
    ]
    due: list[str] = []
    for kind, interval in plan:
        if kind == BackupKind.REMOTE_FULL and not remote_dir(db):
            continue
        last = db.scalar(select(BackupRun.started_at).where(BackupRun.kind == kind)
                         .order_by(BackupRun.started_at.desc()).limit(1))
        if last is None or now - last >= interval:
            due.append(kind)
    return due


def run_due() -> list[str]:
    """后台那一轮：到期的各跑一次。返回跑了哪几种。SQLite 上什么都不做。"""
    if not is_postgres():
        return []
    with session_scope() as db:
        kinds = due_kinds(db)
    ran: list[str] = []
    for kind in kinds:
        try:
            run_backup(kind)
            ran.append(kind)
        except ApiError as e:                      # 正好有人手动在跑：这一轮跳过
            log.info("这一轮没跑 %s：%s", kind, e.message)
    return ran


async def worker(stop: asyncio.Event, *, start_delay: float = START_DELAY_SECONDS, poll: float = POLL_SECONDS) -> None:
    """后台的备份调度。先等一会儿（让建表、放初始数据先落定），之后每 10 分钟看一遍。"""
    if not is_postgres():
        log.info("备份没有开：%s", MSG_SQLITE)
        return

    async def nap(seconds: float) -> bool:
        try:
            await asyncio.wait_for(stop.wait(), seconds)
            return True
        except asyncio.TimeoutError:
            return False

    if await nap(start_delay):
        return
    while not stop.is_set():
        try:
            await asyncio.to_thread(run_due)
        except Exception:  # noqa: BLE001
            log.exception("备份调度这一轮出错")
        if await nap(poll):
            return


# ── 给界面的 ────────────────────────────────────────────────

NOTE = "备份覆盖原始文件、业务数据库与配置；向量索引不纳入常规备份，恢复后由原始文件重建。"


def status(db: Session) -> dict:
    """最近一次各类备份的时间、结果与大小。"""
    remote_configured = bool(remote_dir(db))
    rows = []
    for kind in BackupKind.ALL:
        last = db.scalar(select(BackupRun).where(BackupRun.kind == kind).order_by(BackupRun.started_at.desc()).limit(1))
        rows.append({
            "kind": kind,
            "configured": kind != BackupKind.REMOTE_FULL or remote_configured,
            "last": None if last is None else {
                "startedAt": last.started_at, "finishedAt": last.finished_at, "ok": last.ok,
                "sizeBytes": last.size_bytes, "target": last.target, "error": last.error,
                "acknowledgedBy": last.acknowledged_by, "acknowledgedAt": last.acknowledged_at},
        })
    pg = is_postgres()
    return {"rows": rows, "note": NOTE if pg else f"{MSG_SQLITE}{NOTE}", "available": pg,
            "pgDump": shutil.which("pg_dump") is not None}


def alerts(db: Session) -> list[dict]:
    """告警清单：最近一次是失败、且此后同类型还没成功过的备份。「知悉」不撤告警，同类型下一次成功才消。"""
    out: list[dict] = []
    for kind in BackupKind.ALL:
        last = db.scalar(select(BackupRun).where(BackupRun.kind == kind, BackupRun.ok.is_not(None))
                         .order_by(BackupRun.started_at.desc()).limit(1))
        if last is None or last.ok is not False:
            continue
        last_ok = db.scalar(select(BackupRun.started_at).where(BackupRun.kind == kind, BackupRun.ok.is_(True))
                            .order_by(BackupRun.started_at.desc()).limit(1))
        q = select(BackupRun.id).where(BackupRun.kind == kind, BackupRun.ok.is_(False))
        if last_ok is not None:
            q = q.where(BackupRun.started_at > last_ok)
        out.append({"kind": kind, "runId": last.id, "startedAt": last.started_at, "error": last.error,
                    "consecutiveFailures": len(db.execute(q).all()),
                    "acknowledgedBy": last.acknowledged_by, "acknowledgedAt": last.acknowledged_at})
    return out
