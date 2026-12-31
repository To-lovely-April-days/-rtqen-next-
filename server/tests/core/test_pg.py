"""只有真的 PostgreSQL 才试得出来的：并发、锁、备份恢复、搬老数据。平时跳过，``uv run pytest --pg`` 才跑。"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text

from app.core import db as core_db
from app.core.audit import write_audit
from app.core.config import settings
from app.core.db import utcnow
from app.modules.accounts.models import AppUser, Company
from tests import dbs

pytestmark = pytest.mark.pg_only


def together(n: int, fn):
    """n 个线程同时做一件事，返回各自的结果。"""
    gate = threading.Barrier(n)

    def one(i: int):
        gate.wait(10)
        return fn(i)

    with ThreadPoolExecutor(n) as pool:
        return [f.result(30) for f in [pool.submit(one, i) for i in range(n)]]


# ── 撞号、撞名 ───────────────────────────────────────────

def test_cases_recorded_at_the_same_time_get_different_numbers(auth_client, kb):
    from tests.cases.conftest import body
    c = auth_client(role="aftersales")
    got = together(6, lambda i: c.post("/api/cases", json=body(phenomenon=f"升温慢 {i}")))
    assert {r.status_code for r in got} <= {200, 201}, [r.text for r in got]
    from app.modules.cases.models import FaultCase
    with core_db.session_scope() as s:
        assert len(set(s.scalars(select(FaultCase.case_no)).all())) == 6


def test_logging_in_many_times_at_once(app, make_user, login_as):
    make_user("zhang")
    assert len({c.token for c in together(8, lambda i: login_as("zhang"))}) == 8


def test_same_name_at_the_same_time_is_a_clear_refusal(admin_client):
    """先查有没有、再新建，两个人同时做就都查不到：靠唯一索引拦住，要回一句人话，不是「服务内部错误」。"""
    with core_db.session_scope() as s:
        me = s.scalar(select(AppUser).where(AppUser.username == "admin"))
        role_id, company_id = str(me.role_id), str(me.company_id)
    body = {"username": "same", "displayName": "同名", "initialPassword": "Passw0rd-test", "roleId": role_id, "companyId": company_id,
            "kind": "Employee"}
    got = together(6, lambda i: admin_client.post("/api/users", json=body))
    ok = [r for r in got if r.status_code < 300]
    assert len(ok) == 1, [r.text for r in got]
    assert all(r.status_code in (409, 422) for r in got if r not in ok), [r.text for r in got]


# ── 锁 ───────────────────────────────────────────────────

def test_audit_is_written_while_the_business_change_is_still_open(app, audit_rows):
    """操作记录走第二个连接：业务那边改了账号、公司还没提交，也不能互相等。"""
    with core_db.session_scope() as s:
        user = s.scalar(select(AppUser).with_for_update(of=AppUser))
        user.display_name = "改了一半"
        s.scalars(select(Company).with_for_update()).all()
        s.flush()
        write_audit("t.locked", user_id=user.id, username="x", company_id=user.company_id)
        assert len(audit_rows("t.locked")) == 1
        s.rollback()
    assert len(audit_rows("t.locked")) == 1          # 业务回滚，记录还在


def test_a_document_being_pushed_elsewhere_is_skipped(admin_client, auth_client, kb, db, monkeypatch):
    from app.modules.documents import kbsync
    from app.modules.documents.models import Document
    from app.modules.documents.storage import get_storage
    from tests.documents.test_kbsync import _waiting

    doc = _waiting(auth_client(role="presales"), admin_client, kb)
    with core_db.session_scope() as other:           # 另一个进程正拿着这一行
        assert other.scalar(select(Document).where(Document.id == uuid.UUID(str(doc))).with_for_update(of=Document)) is not None
        assert kbsync.sync_pending(db, kb, get_storage(), force=True) == 0
    assert kbsync.sync_pending(db, kb, get_storage(), force=True) == 1


# ── 存不下的 ─────────────────────────────────────────────

def test_not_a_number_in_json_is_stored_as_empty(app, audit_rows):
    write_audit("t.nan", username="x", detail={"a": float("nan"), "b": [float("inf"), 1.5]})
    assert audit_rows("t.nan")[0].detail == {"a": None, "b": [None, 1.5]}


def test_too_long_or_too_big_is_a_clear_refusal(app, client):
    from app.modules.projects.models import Project

    @app.get("/_t/long")
    def long(n: int):
        with core_db.session_scope() as s:
            company = s.scalars(select(Company)).first()
            s.add(Project(project_no="长" * n, company_id=company.id, customer_name="x", year=2026, device_type="x",
                          created_at=utcnow(), updated_at=utcnow()))
        return {}

    assert client.get("/_t/long?n=64").status_code == 200
    r = client.get("/_t/long?n=65")
    assert r.status_code == 422 and "太长" in r.json()["message"]

    @app.get("/_t/index")
    def index():                                     # 有索引的列也有上限（约 2700 字节，还压不小的）
        with core_db.session_scope() as s:
            s.add(Company(code="".join(uuid.uuid4().hex for _ in range(200)), name="x"))
        return {}

    r = client.get("/_t/index")
    assert r.status_code == 422 and "太长" in r.json()["message"]


# ── 备份能恢复 ───────────────────────────────────────────

def _pg_bin() -> str | None:
    try:
        import pgserver
        return str(Path(pgserver.__file__).parent / "pginstall" / "bin")
    except ImportError:
        found = shutil.which("pg_dump")
        return str(Path(found).parent) if found else None


def test_backup_really_restores(admin_client, monkeypatch, tmp_path, set_config, audit_rows):
    """真的 pg_dump 导一份，真的 pg_restore 恢复进一个空库，数据对得上，还能接着写。"""
    from app.modules.ops import backup

    if _pg_bin() is None:
        pytest.skip("没有 pg_dump")
    monkeypatch.setenv("PATH", _pg_bin() + os.pathsep + os.environ["PATH"])
    monkeypatch.setattr(settings, "database_url", core_db.get_engine().url.render_as_string(hide_password=False))
    monkeypatch.setenv("FILES_ROOT", str(tmp_path / "files"))
    (tmp_path / "files").mkdir()
    (tmp_path / "files" / "a.txt").write_text("高压釜", encoding="utf-8")
    set_config("backup.dir", str(tmp_path / "backup"))
    write_audit("t.before", username="x", detail={"字": "中文"})

    r = admin_client.post("/api/ops/backup/run", json={"kind": "LocalFull"})
    assert r.status_code == 200, r.text
    assert backup.run_due() == ["LocalIncremental"]              # 后台那一轮也真的跑得了
    dump = next((tmp_path / "backup").glob("full-*.dump"))
    assert list((tmp_path / "backup").glob("files-*.tar.gz"))

    target = dbs.new_pg_database(empty=True)
    done = subprocess.run(["pg_restore", "--no-owner", "-d", target.replace("+psycopg", ""), str(dump)],
                          capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    core_db.init_engine(target)
    from app.main import create_app
    create_app()                                                 # 在恢复出来的库上能照常启动
    assert audit_rows("t.before")[0].detail == {"字": "中文"}
    write_audit("t.after", username="x")
    assert audit_rows("t.after")[0].id > audit_rows("t.before")[0].id


# ── 两个后端同时第一次启动 ───────────────────────────────

def test_starting_again_on_the_same_database_changes_nothing(app, db):
    from app.main import create_app

    before = {t.name: db.execute(select(text("count(*)")).select_from(t)).scalar() for t in core_db.Base.metadata.sorted_tables}
    db.rollback()
    create_app()
    after = {t.name: db.execute(select(text("count(*)")).select_from(t)).scalar() for t in core_db.Base.metadata.sorted_tables}
    assert before == after


# ── 搬老数据 ─────────────────────────────────────────────

def test_old_data_moves_between_two_postgres_databases(kb):
    deploy = Path(__file__).resolve().parents[3] / "deploy"
    if not (deploy / "migrate" / "migrate_old.py").is_file():
        pytest.skip("没有 deploy/migrate")
    sys.path[:0] = [str(deploy / "migrate"), str(deploy / "tests")]
    import migrate_old as m
    import test_migrate as old_tests
    from tests.core.pg_old_db import build_old_on_pg

    old, new = dbs.new_pg_database(empty=True), dbs.new_pg_database(empty=True)
    build_old_on_pg(old, old_tests)
    rest = old_tests.add_rest(old)
    dry = m.migrate(old, new)
    assert dry.applied is False and old_tests.count(new, "app_user") == 0
    report = m.migrate(old, new, apply=True)
    old_tests.check_rest(new, rest, report)
    # 公开出去的那份当时删过段落：搬过来先下架，要重新发布
    docs = {d["id"]: d for d in old_tests.rows(new, "document")}
    assert docs[rest["pub"]]["is_withdrawn"] and old_tests.rows(new, "publish_record")[0]["confirmed_at"] is None
    assert "公开样本" in report.text() and "底价" not in report.text()
    assert "gen_chat_message" in report.not_moved and not [n for n in report.not_moved if n.startswith("audit_log")]
    turn = next(r for r in old_tests.rows(new, "qa_message") if r["intent"] == "generate")
    assert (turn["question"], turn["answer"], turn["session_id"]) == ("做份合同\n给某客户", "做好了", rest["chat"])
    ids = old_tests.IDS
    users = {u["username"]: u for u in old_tests.rows(new, "app_user")}
    assert users["zhang"]["id"] == ids["zhang"] and users["zhang"]["last_login_at"] == old_tests.NOW
    assert {r["code"]: r for r in old_tests.rows(new, "role")}["presales"]["permissions"] == ["qa.internal"]
    again = m.migrate(old, new, apply=True, merge=True)
    assert all(t.inserted == 0 for t in again.tables if t.in_source)

    # 后端在搬好的库上能启动，新的操作记录接着往后编号
    core_db.init_engine(new)
    try:
        from app.main import create_app
        create_app()
        write_audit("t.after", username="x")
        eng = create_engine(new)
        with eng.begin() as c:
            for t, top in (("price_item", 41), ("skill_use", 81), ("eval_result", 91), ("assistant_skill_version", 71)):
                assert c.execute(text(f"SELECT nextval(pg_get_serial_sequence('{t}', 'id'))")).scalar() > top
        with eng.connect() as c:
            assert c.execute(text("SELECT id FROM audit_log WHERE action = 't.after'")).scalar() == 107
        eng.dispose()
    finally:
        core_db.dispose_engine()
        dbs.drop_used()
