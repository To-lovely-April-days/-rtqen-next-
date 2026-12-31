"""老数据搬迁脚本（deploy/migrate/migrate_old.py）。

**只用两个 SQLite 库测了搬的逻辑**（老库是照新系统的表定义建的，再加上老库才有的列和表、去掉新库才有的列），
快，不用装数据库。真的 PostgreSQL 上的那一遍（老系统的建表语句现造老库、几行样例数据：先试跑、再真搬、合并着重跑、搬完起后端）
在 server/tests/core/test_pg.py，加 ``--pg`` 才跑。公司真的老库没有跑过。

跑法（在 server 文件夹里）：~/.local/bin/uv run pytest ../deploy/tests -q -p no:cacheprovider
"""
from __future__ import annotations

import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text

DEPLOY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DEPLOY / "migrate"))

import migrate_old as m  # noqa: E402

NOW = datetime(2026, 6, 1, 8, 0, tzinfo=timezone.utc)
IDS = {k: uuid.uuid4() for k in ("company", "admin_role", "sales_role", "dept", "pos", "admin", "zhang", "kb",
                                 "d_parsed", "d_pending", "d_stored", "d_virtual", "d_failed", "folder", "key")}
HASH = "pbkdf2$210000$c2FsdA==$aGFzaA=="


def build_old(url: str) -> None:
    """造一个老库：同名的表，多几列老的、少几列新的，外加一张不搬的表。"""
    t = m._target_tables()
    from app.core.db import Base

    eng = create_engine(url)
    Base.metadata.create_all(eng)
    with eng.begin() as c:
        c.execute(t["company"].insert(), [{"id": IDS["company"], "code": "HT", "name": "上海霍桐", "created_at": NOW}])
        c.execute(t["role"].insert(), [
            {"id": IDS["admin_role"], "code": "admin", "name": "系统管理员", "classifications": [0, 1, 2],
             "permissions": ["system.config", "user.manage"], "is_system": True},
            {"id": IDS["sales_role"], "code": "presales", "name": "售前", "classifications": [1, 2],
             "permissions": ["qa.internal"], "is_system": True}])
        c.execute(t["department"].insert(), [{"id": IDS["dept"], "company_id": IDS["company"], "name": "售前部",
                                              "head_user_id": IDS["zhang"], "created_at": NOW}])
        c.execute(t["position"].insert(), [{"id": IDS["pos"], "company_id": IDS["company"], "name": "售前工程师",
                                            "department_id": IDS["dept"], "role_id": IDS["sales_role"], "created_at": NOW}])
        c.execute(t["app_user"].insert(), [
            {"id": IDS["admin"], "username": "admin", "display_name": "管理员", "password_hash": HASH, "kind": "Employee",
             "role_id": IDS["admin_role"], "company_id": IDS["company"], "created_at": NOW}])
        c.execute(t["app_user"].insert(), [      # 分开写：一起写的话后一行多出来的列会被丢掉
            {"id": IDS["zhang"], "username": "zhang", "display_name": "张三", "password_hash": HASH + "z",
             "kind": "Employee", "role_id": IDS["sales_role"], "company_id": IDS["company"],
             "department_id": IDS["dept"], "position_id": IDS["pos"], "last_login_at": NOW, "created_at": NOW}])
        c.execute(t["user_terminal"].insert(), [{"id": uuid.uuid4(), "user_id": IDS["zhang"], "terminal_id": "pc-1",
                                                 "name": "张三的电脑", "bound_at": NOW}])
        c.execute(t["sys_config"].insert(), [{"key": "app.drive_only", "value": "off", "updated_at": NOW,
                                              "updated_by": IDS["admin"]}])
        c.execute(t["knowledge_base"].insert(), [{"id": IDS["kb"], "name": "公司资料", "tier": "Private",
                                                  "company_id": IDS["company"], "created_at": NOW}])
        c.execute(t["doc_folder"].insert(), [{"id": IDS["folder"], "owner_id": IDS["zhang"], "name": "报价", "created_at": NOW}])

        def doc(key: str, status: str, review: str, file_key: str, **extra):
            return {"id": IDS[key], "kb_id": IDS["kb"], "file_name": f"{key}.pdf", "title": key, "file_key": file_key,
                    "file_size": 3, "classification": "Internal", "parse_status": status, "review": review,
                    "uploaded_by_id": IDS["zhang"], "uploaded_at": NOW, "visibility": "Company", "version": 1,
                    "parse_version": 2, "kb_enabled": False, "chunk_count": 0, "in_drive": False,
                    "is_withdrawn": False, "content_type": "application/pdf", "parse_error": extra.pop("parse_error", None),
                    "parsed_at": extra.pop("parsed_at", None), "folder_id": extra.pop("folder_id", None)}

        c.execute(t["document"].insert(), [
            doc("d_parsed", "Parsed", "Approved", "2026/05/a_手册.pdf", parsed_at=NOW, folder_id=IDS["folder"]),
            doc("d_pending", "Parsed", "Pending", "2026/05/b_待审.pdf", parsed_at=NOW),
            doc("d_stored", "StoredOnly", "Approved", "2026/05/c_图纸.dwg"),
            doc("d_virtual", "Parsed", "Approved", "virtual:case/1"),
            doc("d_failed", "Failed", "Approved", "2026/05/丢了.pdf", parse_error="老解析器读不了")])
        c.execute(t["doc_metadata"].insert(), [{"document_id": IDS["d_parsed"], "customer_name": "某客户", "year": 2025,
                                                "device_type": "反应釜", "doc_category": "手册"}])
        c.execute(t["doc_share"].insert(), [{"document_id": IDS["d_parsed"], "department_id": IDS["dept"]}])
        c.execute(t["document_kb"].insert(), [{"document_id": IDS["d_parsed"], "kb_id": IDS["kb"]}])
        c.execute(t["remote_key"].insert(), [{"id": IDS["key"], "name": "rtqen-pool-001", "address": "10.8.0.11",
                                              "is_door": False, "conf": "[Interface]\nPrivateKey = x", "user_id": IDS["zhang"],
                                              "device_id": "dev-1", "issued_at": NOW, "created_at": NOW}])
        c.execute(t["audit_log"].insert(), [
            {"id": 100 + i, "at": NOW, "user_id": IDS["zhang"], "username": "zhang", "action": "auth.login",
             "detail": {"n": i}, "result": "Success"} for i in range(7)])
        # 老库才有的东西：新库没有的列、不搬的表；新库才有的列在老库里没有
        c.execute(text("ALTER TABLE document ADD COLUMN old_vector_model TEXT"))
        c.execute(text("UPDATE document SET old_vector_model = 'bge-m3'"))
        for (ix,) in c.execute(text("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'document' "
                                    "AND sql LIKE '%kb_%'")).all():
            c.execute(text(f'DROP INDEX "{ix}"'))
        for col in ("kb_dataset_id", "kb_doc_id", "kb_enabled", "chunk_count"):
            c.execute(text(f"ALTER TABLE document DROP COLUMN {col}"))
        c.execute(text("ALTER TABLE knowledge_base DROP COLUMN kb_dataset_id"))
        c.execute(text("CREATE TABLE chunk (id INTEGER PRIMARY KEY, doc_id CHAR(32), text TEXT)"))
        c.execute(text("INSERT INTO chunk (doc_id, text) VALUES ('x', '老分块')"))
        c.execute(text("DROP TABLE backup_run"))
    eng.dispose()


@pytest.fixture()
def dbs(tmp_path):
    old, new = f"sqlite+pysqlite:///{tmp_path / 'old.db'}", f"sqlite+pysqlite:///{tmp_path / 'new.db'}"
    build_old(old)
    files = tmp_path / "old-files"
    (files / "2026" / "05").mkdir(parents=True)
    for name in ("a_手册.pdf", "b_待审.pdf", "c_图纸.dwg"):
        (files / "2026" / "05" / name).write_bytes(name.encode())
    (files / "avatars").mkdir()
    (files / "avatars" / "zhang.png").write_bytes(b"png")
    return old, new, files, tmp_path / "new-files"


def rows(url: str, table: str) -> list[dict]:
    t = m._target_tables()[table]
    eng = create_engine(url)
    try:
        with eng.connect() as c:
            return [dict(r._mapping) for r in c.execute(select(t))]
    finally:
        eng.dispose()


def count(url: str, table: str) -> int:
    eng = create_engine(url)
    try:
        with eng.connect() as c:
            return int(c.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar() or 0)
    except Exception:  # noqa: BLE001 表还没建
        return 0
    finally:
        eng.dispose()


def test_dry_run_reports_but_writes_nothing(dbs):
    old, new, files, new_files = dbs
    report = m.migrate(old, new, files_from=files, files_to=new_files)
    assert report.applied is False
    by = {t.name: t for t in report.tables}
    assert by["app_user"].source_rows == 2 and by["app_user"].inserted == 2
    assert by["document"].inserted == 5 and by["audit_log"].inserted == 7
    assert by["backup_run"].in_source is False
    assert by["document"].dropped_columns == ["old_vector_model"]
    assert by["document"].defaulted_columns == ["chunk_count", "kb_dataset_id", "kb_doc_id", "kb_enabled"]
    assert report.files_total == 4 and report.files_copied == 4
    assert report.missing_files == ["2026/05/丢了.pdf"] and report.missing_files_count == 1
    # 什么都没写：库里没有行，文件一个没复制
    for table in ("app_user", "document", "audit_log", "company"):
        assert count(new, table) == 0
    assert not new_files.exists()
    text_report = report.text()
    assert "试跑" in text_report and "--apply" in text_report and "丢了.pdf" in text_report


def test_apply_keeps_ids_hashes_and_enum_strings(dbs):
    old, new, files, new_files = dbs
    report = m.migrate(old, new, apply=True, files_from=files, files_to=new_files)
    assert report.applied is True and "已经写进新库" in report.text()
    users = {u["username"]: u for u in rows(new, "app_user")}
    assert users["zhang"]["id"] == IDS["zhang"] and users["zhang"]["password_hash"] == HASH + "z"
    assert users["zhang"]["role_id"] == IDS["sales_role"] and users["zhang"]["company_id"] == IDS["company"]
    assert users["zhang"]["department_id"] == IDS["dept"] and users["zhang"]["kind"] == "Employee"
    assert users["zhang"]["last_login_at"] == NOW
    roles = {r["code"]: r for r in rows(new, "role")}
    assert roles["admin"]["id"] == IDS["admin_role"]
    assert roles["admin"]["classifications"] == ["Confidential", "Internal", "Public"]      # 库里照旧存 [0,1,2]
    assert roles["presales"]["permissions"] == ["qa.internal"]
    eng = create_engine(new)
    with eng.connect() as c:
        assert c.execute(text("SELECT classifications FROM role WHERE code = 'presales'")).scalar() in ("[1, 2]", "[1,2]")
    eng.dispose()
    assert rows(new, "sys_config") == [{"key": "app.drive_only", "value": "off", "updated_at": NOW, "updated_by": IDS["admin"]}]
    assert rows(new, "department")[0]["head_user_id"] == IDS["zhang"]
    assert rows(new, "remote_key")[0]["conf"].startswith("[Interface]") and rows(new, "remote_key")[0]["user_id"] == IDS["zhang"]
    audit = rows(new, "audit_log")
    assert [a["id"] for a in audit] == list(range(100, 107)) and audit[3]["detail"] == {"n": 3}
    assert rows(new, "doc_metadata")[0]["customer_name"] == "某客户"
    assert rows(new, "doc_share")[0]["department_id"] == IDS["dept"] and count(new, "document_kb") == 1
    assert rows(new, "doc_folder")[0]["owner_id"] == IDS["zhang"]
    # 原件照原来的相对路径过来
    assert (new_files / "2026" / "05" / "a_手册.pdf").read_bytes() == "a_手册.pdf".encode()
    assert (new_files / "avatars" / "zhang.png").is_file()


def test_documents_are_marked_to_be_resent(dbs):
    old, new, files, new_files = dbs
    report = m.migrate(old, new, apply=True)
    docs = {d["id"]: d for d in rows(new, "document")}
    parsed = docs[IDS["d_parsed"]]
    # 审过、老库里读过的：等着重新送进新知识库
    assert parsed["parse_status"] == "Waiting" and parsed["parsed_at"] is None and parsed["kb_doc_id"] is None
    assert parsed["kb_enabled"] is False and parsed["chunk_count"] == 0 and parsed["parse_version"] == 2
    assert parsed["review"] == "Approved" and parsed["classification"] == "Internal" and parsed["visibility"] == "Company"
    assert parsed["file_key"] == "2026/05/a_手册.pdf" and parsed["folder_id"] == IDS["folder"]
    assert docs[IDS["d_failed"]]["parse_status"] == "Waiting" and docs[IDS["d_failed"]]["parse_error"] is None
    assert docs[IDS["d_pending"]]["parse_status"] == "NotParsed"          # 没审过的不送
    assert docs[IDS["d_stored"]]["parse_status"] == "StoredOnly"          # 只存档的不动
    assert docs[IDS["d_virtual"]]["parse_status"] == "Parsed"             # 业务模块自己维护的不动
    assert report.documents_to_resend == 2
    assert rows(new, "knowledge_base")[0]["kb_dataset_id"] is None


def test_running_twice_adds_nothing(dbs):
    old, new, files, new_files = dbs
    m.migrate(old, new, apply=True, files_from=files, files_to=new_files)
    with pytest.raises(m.MigrationError, match="--merge"):
        m.migrate(old, new, apply=True)                                    # 新库里已经有账号：默认不搬
    again = m.migrate(old, new, apply=True, merge=True, files_from=files, files_to=new_files)
    assert all(t.inserted == 0 for t in again.tables if t.in_source)
    assert {t.name: t.skipped_existing for t in again.tables}["audit_log"] == 7
    assert again.files_copied == 0 and again.files_same == 4
    assert count(new, "app_user") == 2 and count(new, "audit_log") == 7


def test_merge_into_a_seeded_database_maps_company_role_and_user(dbs):
    """新库已经启动过（有自己建的公司、角色、管理员，编号和老库不一样）：按代号、账号名对上，引用跟着换。"""
    old, new, files, new_files = dbs
    t = m._target_tables()
    from app.core.db import Base

    eng = create_engine(new)
    Base.metadata.create_all(eng)
    seeded = {k: uuid.uuid4() for k in ("company", "admin_role", "admin")}
    with eng.begin() as c:
        c.execute(t["company"].insert(), [{"id": seeded["company"], "code": "HT", "name": "新库里的公司", "created_at": NOW}])
        c.execute(t["role"].insert(), [{"id": seeded["admin_role"], "code": "admin", "name": "系统管理员",
                                        "classifications": [0, 1, 2], "permissions": ["system.config"], "is_system": True}])
        c.execute(t["app_user"].insert(), [{"id": seeded["admin"], "username": "admin", "display_name": "新管理员",
                                            "password_hash": "new-hash", "kind": "Employee", "role_id": seeded["admin_role"],
                                            "company_id": seeded["company"], "created_at": NOW}])
    eng.dispose()
    report = m.migrate(old, new, apply=True, merge=True)
    by = {x.name: x for x in report.tables}
    assert by["company"].mapped_to_existing == 1 and by["company"].inserted == 0
    assert by["role"].mapped_to_existing == 1 and by["role"].inserted == 1
    assert by["app_user"].mapped_to_existing == 1 and by["app_user"].inserted == 1
    users = {u["username"]: u for u in rows(new, "app_user")}
    assert users["admin"]["id"] == seeded["admin"] and users["admin"]["password_hash"] == "new-hash"   # 已有的不盖
    assert users["zhang"]["company_id"] == seeded["company"] and users["zhang"]["role_id"] == IDS["sales_role"]
    assert rows(new, "knowledge_base")[0]["company_id"] == seeded["company"]
    assert rows(new, "sys_config")[0]["updated_by"] == seeded["admin"]
    assert count(new, "company") == 1


def test_bad_arguments(dbs, capsys):
    old, new, files, new_files = dbs
    with pytest.raises(m.MigrationError, match="不认识的表"):
        m.migrate(old, new, only=["chunk"])
    with pytest.raises(m.MigrationError, match="--files-to"):
        m.migrate(old, new, files_from=files)
    with pytest.raises(m.MigrationError, match="不是文件夹"):
        m.migrate(old, new, files_from=files / "nope", files_to=new_files)
    assert m.main(["--source", old, "--target", old]) == 2
    assert m.main(["--source", old, "--target", new, "--tables", "company,role", "--report", str(new_files.parent / "r.json")]) == 0
    assert "试跑" in capsys.readouterr().out and (new_files.parent / "r.json").is_file()
    assert m.normalize_url("postgresql://u:p@h/db") == "postgresql+psycopg://u:p@h/db"
    assert m.normalize_url("postgres://u@h/db") == "postgresql+psycopg://u@h/db"


def test_only_some_tables(dbs):
    old, new, files, new_files = dbs
    report = m.migrate(old, new, apply=True, only=["company", "role"])
    assert [t.name for t in report.tables] == ["company", "role"]
    assert count(new, "company") == 1 and count(new, "role") == 2 and count(new, "app_user") == 0


def test_unshared_files_come_over_private(dbs):
    """没分享的：直接算通过；还在用的旧版一起收回、下架；操作记录里的文件名抹掉，别的记录不动。"""
    import json as js

    old, new, *_ = dbs
    eng = create_engine(old)
    t = m._target_tables()
    with eng.begin() as c:
        c.execute(text("UPDATE document SET visibility = 'Owner', replaces_id = :o WHERE id = :i"),
                  {"o": IDS["d_parsed"].hex, "i": IDS["d_pending"].hex})
        for n, (target, detail) in enumerate((
                (IDS["d_pending"], {"FileName": "以前叫这个.pdf", "CustomerName": "某客户", "Size": 3}),
                (IDS["d_parsed"], {"Title": "d_parsed"}), (IDS["d_stored"], {"Title": "d_stored"}),
                (None, {"count": 2, "titles": ["以前叫这个", "d_stored"]}))):
            c.execute(t["audit_log"].insert(), [{"id": 500 + n, "at": NOW, "username": "zhang", "action": "doc.upload",
                                                 "target_id": str(target) if target else None, "detail": detail, "result": "Success"}])
    eng.dispose()
    m.migrate(old, new, apply=True)
    docs = {d["id"]: d for d in rows(new, "document")}
    assert (docs[IDS["d_pending"]]["review"], docs[IDS["d_pending"]]["superseded_at"]) == ("Approved", None)
    before = docs[IDS["d_parsed"]]
    assert before["visibility"] == "Owner" and before["is_withdrawn"] and before["superseded_at"] is not None
    assert rows(new, "doc_share") == [] and docs[IDS["d_stored"]]["visibility"] == "Company"
    logs = {r["id"]: r["detail"] if isinstance(r["detail"], dict) else js.loads(r["detail"]) for r in rows(new, "audit_log")}
    assert logs[500] == {"FileName": m.PRIVATE_NAME, "Size": 3} and logs[501] == {"Title": m.PRIVATE_NAME}
    assert logs[502] == {"Title": "d_stored"} and logs[503]["titles"] == [m.PRIVATE_NAME, "d_stored"]


def test_audit_log_copied_on_its_own_is_masked_too(dbs):
    import json as js

    old, new, *_ = dbs
    eng = create_engine(old)
    with eng.begin() as c:
        c.execute(text("UPDATE document SET visibility = 'Owner' WHERE id = :i"), {"i": IDS["d_pending"].hex})
        c.execute(m._target_tables()["audit_log"].insert(), [
            {"id": 500, "at": NOW, "username": "zhang", "action": "doc.upload", "target_id": str(IDS["d_pending"]),
             "detail": {"FileName": "d_pending.pdf"}, "result": "Success"},
            {"id": 501, "at": NOW, "username": "zhang", "action": "publish.draft", "target_id": "x", "detail": {"source": "d_pending"}, "result": "Success"}])
    eng.dispose()
    m.migrate(old, new, apply=True, only=[t for t in m.TABLES if t != "audit_log"])
    m.migrate(old, new, apply=True, merge=True, only=["audit_log"])
    logs = {r["id"]: r["detail"] if isinstance(r["detail"], dict) else js.loads(r["detail"]) for r in rows(new, "audit_log")}
    assert logs[500] == {"FileName": m.PRIVATE_NAME} and logs[501] == {"source": m.PRIVATE_NAME}


def test_second_run_does_not_bring_back_removed_shares(dbs):
    old, new, *_ = dbs
    m.migrate(old, new, apply=True)
    eng = create_engine(new)
    with eng.begin() as c:
        c.execute(text("DELETE FROM doc_share"))
    eng.dispose()
    m.migrate(old, new, apply=True, merge=True)
    assert rows(new, "doc_share") == []
    m.migrate(old, new, apply=True, merge=True, only=["doc_share"])      # 单独点名搬这张表的，照搬
    assert len(rows(new, "doc_share")) == 1
