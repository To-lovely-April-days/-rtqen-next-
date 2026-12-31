"""备份。本机没有 PostgreSQL，pg_dump 是假的（换掉 subprocess.run）；真的 pg_dump 一次都没跑过。"""
from __future__ import annotations

import asyncio
import tarfile
import uuid
from datetime import timedelta

import pytest

from app.core import db as core_db
from app.core.db import utcnow
from app.core.errors import ApiError
from app.modules.ops import backup
from app.modules.ops.models import BackupKind, BackupRun


class FakePgDump:
    """假的 pg_dump：把要写的文件写出来；fail 给了就按它失败。"""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict]] = []
        self.fail: tuple[int, str] | None = None
        self.missing = False

    def __call__(self, cmd, env=None, **kw):  # noqa: ANN001
        self.calls.append((cmd, env or {}))
        if self.missing:
            raise FileNotFoundError("pg_dump")
        out = cmd[cmd.index("-f") + 1]
        if self.fail:
            return type("P", (), {"returncode": self.fail[0], "stderr": self.fail[1]})()
        with open(out, "wb") as f:
            f.write(b"PGDMP" + b"x" * 95)
        return type("P", (), {"returncode": 0, "stderr": ""})()


@pytest.fixture()
def pg(monkeypatch, tmp_path, set_config, files_root):
    """装成在用 PostgreSQL：备份目录在临时目录里，pg_dump 是假的。"""
    fake = FakePgDump()
    monkeypatch.setattr(backup, "is_postgres", lambda: True)
    monkeypatch.setattr(backup.subprocess, "run", fake)
    set_config("backup.dir", str(tmp_path / "backup"))
    files_root.mkdir(parents=True, exist_ok=True)
    (files_root / "2026" / "12").mkdir(parents=True)
    (files_root / "2026" / "12" / "a_手册.txt").write_text("高压釜", encoding="utf-8")
    fake.dir = tmp_path / "backup"
    return fake


def runs(kind=None):
    with core_db.session_scope() as s:
        rows = s.query(BackupRun).order_by(BackupRun.started_at).all()
        s.expunge_all()
        return [r for r in rows if kind is None or r.kind == kind]


def test_pg_dump_command_keeps_the_password_off_the_command_line():
    cmd, env = backup.pg_dump_command("postgresql+psycopg://rtqen:s3cr%40t@pg:5433/rtqen", backup.Path("/b/x.dump"))
    assert cmd == ["pg_dump", "-h", "pg", "-p", "5433", "-U", "rtqen", "-Fc", "-f", "/b/x.dump", "rtqen"]
    assert env == {"PGPASSWORD": "s3cr@t"} and "s3cr" not in " ".join(cmd)
    cmd, _ = backup.pg_dump_command("postgresql+psycopg://u@/db", backup.Path("x"))
    assert cmd[1:7] == ["-h", "127.0.0.1", "-p", "5432", "-U", "u"]


def test_sqlite_is_skipped_with_a_clear_message(admin_client):
    assert backup.is_postgres() is False
    assert backup.run_due() == []                                    # 后台那一轮：什么都不做，也不记失败
    asyncio.run(backup.worker(asyncio.Event(), start_delay=0, poll=0))   # 调度直接结束，不空转
    r = admin_client.post("/api/ops/backup/run", json={"kind": "LocalFull"})
    assert r.status_code == 422 and r.json()["code"] == "BACKUP_NEEDS_POSTGRES" and "SQLite" in r.json()["message"]
    assert runs() == []
    st = admin_client.get("/api/ops/backup/status").json()
    assert st["available"] is False and "SQLite" in st["note"]
    assert admin_client.get("/api/ops/alerts").json() == []


def test_incremental_dumps_the_database(admin_client, pg):
    r = admin_client.post("/api/ops/backup/run", json={"kind": "LocalIncremental"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"id", "ok", "target", "sizeBytes", "error"}
    assert body["ok"] is True and body["sizeBytes"] == 100 and body["error"] is None
    (f,) = list(pg.dir.glob("db-*.dump"))
    assert body["target"] == str(f)
    (run,) = runs()
    assert run.kind == "LocalIncremental" and run.ok is True and run.finished_at is not None
    st = admin_client.get("/api/ops/backup/status").json()
    assert [r["kind"] for r in st["rows"]] == ["LocalIncremental", "LocalFull", "RemoteFull"]
    assert [r["configured"] for r in st["rows"]] == [True, True, False]
    last = st["rows"][0]["last"]
    assert set(last) == {"startedAt", "finishedAt", "ok", "sizeBytes", "target", "error", "acknowledgedBy", "acknowledgedAt"}
    assert last["ok"] is True and st["rows"][1]["last"] is None
    assert "向量索引不纳入常规备份" in st["note"]


def test_full_backup_archives_the_files_root(admin_client, pg, files_root):
    body = admin_client.post("/api/ops/backup/run", json={"kind": "LocalFull"}).json()
    assert body["ok"] is True
    (dump,) = list(pg.dir.glob("full-*.dump"))
    (tar,) = list(pg.dir.glob("files-*.tar.gz"))
    assert body["target"] == f"{dump} + {tar}" and body["sizeBytes"] == 100 + tar.stat().st_size
    with tarfile.open(tar) as t:
        assert "2026/12/a_手册.txt" in t.getnames()
        assert t.extractfile("2026/12/a_手册.txt").read().decode() == "高压釜"


def test_files_removed_while_archiving_do_not_fail_the_backup(tmp_path, monkeypatch):
    """老系统的 BackupTarTests：归档时有临时文件被清理掉，归档照样完整，不算失败；真读不了才算。"""
    root = tmp_path / "files"
    root.mkdir()
    (root / "keep.txt").write_text("留着")
    (root / "gone.tmp").write_text("马上被清掉")
    real_add = tarfile.TarFile.add

    def add(self, name, *a, **kw):  # noqa: ANN001
        if str(name).endswith("gone.tmp"):
            raise FileNotFoundError(name)
        return real_add(self, name, *a, **kw)

    monkeypatch.setattr(tarfile.TarFile, "add", add)
    out = tmp_path / "b" / "files.tar.gz"
    assert backup.archive_files(root, out) > 0
    with tarfile.open(out) as t:
        assert t.getnames() == ["keep.txt"]

    def broken(self, name, *a, **kw):  # noqa: ANN001
        raise PermissionError("读不了")

    monkeypatch.setattr(tarfile.TarFile, "add", broken)
    with pytest.raises(backup.BackupFailed, match="文件归档失败"):
        backup.archive_files(root, tmp_path / "b" / "files2.tar.gz")
    assert not (tmp_path / "b" / "files2.tar.gz").exists()


def test_backup_dir_inside_files_root_is_not_archived_into_itself(tmp_path):
    root = tmp_path / "files"
    (root / "backup").mkdir(parents=True)
    (root / "a.txt").write_text("a")
    out = root / "backup" / "files-1.tar.gz"
    backup.archive_files(root, out)
    with tarfile.open(out) as t:
        assert "a.txt" in t.getnames() and not any(n.endswith(".tar.gz") for n in t.getnames())


def test_remote_full_needs_a_target_and_copies_there(admin_client, pg, set_config, tmp_path, audit_rows):
    body = admin_client.post("/api/ops/backup/run", json={"kind": "RemoteFull"}).json()
    assert body["ok"] is False and "异地目标未配置" in body["error"]
    remote = tmp_path / "offsite"
    set_config("backup.remote_dir", str(remote))
    body = admin_client.post("/api/ops/backup/run", json={"kind": "RemoteFull"}).json()
    assert body["ok"] is True and body["target"] == str(remote)
    assert len(list(remote.glob("full-*.dump"))) == 1 and len(list(remote.glob("files-*.tar.gz"))) == 1
    assert admin_client.get("/api/ops/backup/status").json()["rows"][2]["configured"] is True
    assert admin_client.get("/api/ops/alerts").json() == []          # 同类型成功一次，告警就消了
    assert len(audit_rows("backup.failed")) == 1


def test_failure_is_recorded_alerted_and_survives_ack(admin_client, pg, audit_rows):
    pg.fail = (1, "connection refused " + "x" * 400)
    for _ in range(2):
        body = admin_client.post("/api/ops/backup/run", json={"kind": "LocalIncremental"}).json()
        assert body["ok"] is False and body["error"].startswith("pg_dump 退出码 1：connection refused")
        assert len(body["error"]) < 330
    assert list(pg.dir.glob("*.dump")) == []
    rows = audit_rows("backup.failed")
    assert len(rows) == 2 and rows[0].result == "Failed" and rows[0].detail["kind"] == "LocalIncremental"
    (alert,) = admin_client.get("/api/ops/alerts").json()
    assert set(alert) >= {"kind", "runId", "startedAt", "error", "consecutiveFailures", "acknowledgedAt"}
    assert alert["kind"] == "LocalIncremental" and alert["consecutiveFailures"] == 2 and alert["acknowledgedAt"] is None
    # 知悉：记下是谁，不撤告警
    assert admin_client.post(f"/api/ops/backup/{alert['runId']}/ack").status_code == 204
    (again,) = admin_client.get("/api/ops/alerts").json()
    assert again["acknowledgedAt"] is not None and again["consecutiveFailures"] == 2
    assert audit_rows("backup.acknowledge")[0].target_id == alert["runId"]
    assert admin_client.post(f"/api/ops/backup/{uuid.uuid4()}/ack").status_code == 404
    # 成功一次才消
    pg.fail = None
    assert admin_client.post("/api/ops/backup/run", json={"kind": "LocalIncremental"}).json()["ok"] is True
    assert admin_client.get("/api/ops/alerts").json() == []
    # 再失败：只数这次成功之后的
    pg.fail = (2, "disk full")
    admin_client.post("/api/ops/backup/run", json={"kind": "LocalIncremental"})
    assert admin_client.get("/api/ops/alerts").json()[0]["consecutiveFailures"] == 1


def test_missing_pg_dump_is_explained(admin_client, pg):
    pg.missing = True
    body = admin_client.post("/api/ops/backup/run", json={"kind": "LocalIncremental"}).json()
    assert body["ok"] is False and "pg_dump" in body["error"] and "WITH_PG_CLIENT" in body["error"]


def test_bad_kind_and_permissions(admin_client, auth_client, client, pg):
    r = admin_client.post("/api/ops/backup/run", json={"kind": "Everything"})
    assert r.status_code == 422 and r.json()["code"] == "BACKUP_KIND_INVALID"
    c = auth_client(role="presales")
    for method, path in (("GET", "/api/ops/backup/status"), ("POST", "/api/ops/backup/run"), ("GET", "/api/ops/alerts"),
                         ("POST", f"/api/ops/backup/{uuid.uuid4()}/ack"), ("GET", "/api/ops/model-status"),
                         ("GET", "/api/ops/health"), ("GET", "/api/ops/embedding-consistency"),
                         ("POST", "/api/ops/embedding-rebuild"), ("GET", "/api/ops/kb-consistency"),
                         ("POST", "/api/ops/kb-consistency/repush"), ("GET", "/api/ops/remote-access"),
                         ("GET", "/api/ops/tools/stats"), ("GET", "/api/ops/tools/health"),
                         ("POST", "/api/ops/tools/test-search"), ("POST", "/api/ops/tools/test-epo")):
        assert c.request(method, path, json={"kind": "LocalFull"}).status_code == 403, path
        assert client.request(method, path, json={}).status_code == 401, path
    assert runs() == []


def test_only_one_backup_at_a_time(pg):
    assert backup._run_lock.acquire(blocking=False)
    try:
        with pytest.raises(ApiError) as e:
            backup.run_backup(BackupKind.LOCAL_INCREMENTAL)
        assert e.value.code == "BACKUP_BUSY"
    finally:
        backup._run_lock.release()


def test_retention_keeps_the_newest(tmp_path, pg, set_config):
    d = tmp_path / "x"
    d.mkdir()
    for i in range(1, 7):
        (d / f"db-2026010{i}-000000.dump").write_bytes(b"x")
    (d / "full-20260101-000000.dump").write_bytes(b"x")
    assert sorted(backup.prune(d, "db-*.dump", 2)) == [f"db-2026010{i}-000000.dump" for i in range(1, 5)]
    assert sorted(p.name for p in d.iterdir()) == ["db-20260105-000000.dump", "db-20260106-000000.dump",
                                                    "full-20260101-000000.dump"]
    assert backup.prune(d, "db-*.dump", 0) == ["db-20260105-000000.dump"]      # 至少留一份
    assert backup.prune(tmp_path / "nowhere", "*.dump", 3) == []
    # 跑完一次按配置清
    set_config("backup.keep_incremental", "2")
    pg.dir.mkdir(parents=True, exist_ok=True)
    for i in range(1, 5):
        (pg.dir / f"db-2020010{i}-000000.dump").write_bytes(b"old")
    (pg.dir / "full-20200101-000000.dump").write_bytes(b"old")
    backup.run_backup(BackupKind.LOCAL_INCREMENTAL)
    left = sorted(p.name for p in pg.dir.iterdir())
    assert len([n for n in left if n.startswith("db-")]) == 2 and "db-20200104-000000.dump" in left
    assert "full-20200101-000000.dump" in left                      # 别的种类不动


def test_schedule_runs_what_is_due(pg, set_config, tmp_path, db):
    # 从没跑过：增量和全量都到期；没配异地目录，异地的不跑（不空跑失败刷屏）
    assert backup.run_due() == ["LocalIncremental", "LocalFull"]
    assert backup.run_due() == []
    assert [r.kind for r in runs()] == ["LocalIncremental", "LocalFull"]
    # 增量过了 6 小时
    db.execute(BackupRun.__table__.update().where(BackupRun.kind == "LocalIncremental")
               .values(started_at=utcnow() - timedelta(hours=6, minutes=1)))
    db.commit()
    assert backup.run_due() == ["LocalIncremental"]
    # 间隔可配
    set_config("backup.local_full_days", "0")
    assert backup.due_kinds(db) == ["LocalFull"]
    set_config("backup.local_full_days", "7")
    set_config("backup.remote_dir", str(tmp_path / "offsite"))
    assert backup.due_kinds(db) == ["RemoteFull"]
    # 失败了不连着重试：上一次（失败的）开始时间也算数，等下个间隔
    pg.fail = (1, "boom")
    assert backup.run_due() == ["RemoteFull"]
    assert backup.run_due() == []


async def test_worker_loop_runs_and_stops(pg):
    stop = asyncio.Event()
    task = asyncio.create_task(backup.worker(stop, start_delay=0.01, poll=30))
    for _ in range(100):
        await asyncio.sleep(0.05)
        if len(runs()) >= 2:
            break
    stop.set()
    await asyncio.wait_for(task, 5)
    assert {r.kind for r in runs()} == {"LocalIncremental", "LocalFull"}
