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
        c.execute(text("DROP TABLE ticket"))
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
    assert by["document"].inserted == 4 and by["audit_log"].inserted == 7
    assert by["ticket"].in_source is False and "backup_run" not in by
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
    assert IDS["d_virtual"] not in docs                                  # 没有原件的空壳条目不搬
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


# ── 其余的业务数据 ─────────────────────────────────────────

def add_rest(url: str, now: datetime = NOW) -> dict[str, uuid.UUID]:
    """往老库里再放：对话、项目、价格、案例、技能……各一两行，挑的都是要换算的。用老库自己的表结构，SQLite、PostgreSQL 都能用。"""
    import json as js
    from datetime import timedelta

    from sqlalchemy import MetaData

    i = {k: uuid.uuid4() for k in ("chat", "chat2", "m1", "m2", "m3", "att", "made", "case", "case_got", "skill", "ver", "pt", "pv",
                                   "issue", "imp", "imp_old", "eq", "run", "lit", "pub_kb", "pub", "boss", "pr", "tpl", "gen", "mark")}
    eng = create_engine(url)
    meta = MetaData()
    want = ["app_user", "role", "sys_config", "knowledge_base", "document", "publish_record", "chat_project", "qa_session", "qa_message",
            "answer_issue", "chat_attachment", "made_file", "project", "price_table", "price_version", "price_item", "fault_case",
            "assistant_skill", "assistant_skill_version", "skill_use", "improvement", "eval_question", "eval_run", "eval_result",
            "paper_mark", "lit_task", "vocab_term", "chunk", "audit_log", "template", "generation_session", "gen_chat_message"]
    with eng.connect() as c:
        from sqlalchemy import inspect
        have = set(inspect(c).get_table_names())
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            meta.reflect(bind=c, only=[t for t in want if t in have], resolve_fks=False)
    sqlite = url.startswith("sqlite")

    with eng.begin() as c:
        def put(table: str, **row):
            t = meta.tables[table]
            for col in t.columns:
                if col.name in row or col.nullable or col.server_default is not None or col.identity is not None or (
                        col.name == "id" and "INT" in str(col.type)):
                    continue
                kind = str(col.type).upper()
                row[col.name] = (now if "TIME" in kind else now.date() if kind == "DATE" else uuid.uuid4() if "UUID" in kind or "CHAR(32)" in kind else [] if "JSON" in kind
                                 else False if "BOOL" in kind else 0 if any(k in kind for k in ("INT", "NUM", "FLOAT", "DOUBLE")) else "")
            if sqlite:                                 # SQLite 反射出来的列认不出编号
                row = {k: v.hex if isinstance(v, uuid.UUID) else v for k, v in row.items()}
            c.execute(t.insert(), [row])

        put("app_user", id=i["boss"], username="boss", display_name="主管", password_hash=HASH, kind="Employee",
            role_id=IDS["sales_role"], company_id=IDS["company"], is_active=True, created_at=now)
        for k, v in (("sync.hq_url", "http://server-hq:8080"), ("sync.token", "very-secret-token-value"),
                     ("model.chat.name", "老模型"), ("backup.remote_dir", "/mnt/nas"), ("retrieval.score_threshold", "0.4"),
                     ("retrieval.rerank_top_n", "8")):
            put("sys_config", key=k, value=v, updated_at=now)
        put("knowledge_base", id=i["pub_kb"], name="对外公开库", tier="Public", company_id=IDS["company"], is_active=True, created_at=now)
        put("document", id=i["pub"], kb_id=i["pub_kb"], file_name="样本.pdf", title="公开样本", file_key="2026/05/样本.pdf", file_size=3,
            classification="Public", parse_status="Parsed", review="Approved", uploaded_by_id=IDS["zhang"], visibility="Company",
            version=1, parse_version=1)
        put("publish_record", id=i["pr"], source_doc_id=IDS["d_parsed"], public_doc_id=i["pub"], operator_id=IDS["zhang"],
            snapshot_key="x", published_at=now, confirmed_at=now)
        if "is_active" in meta.tables["chunk"].c:
            put("chunk", doc_id=i["pub"], kb_id=i["pub_kb"], text="删掉的底价", search_text="", parse_version=1, is_active=False)
        # 对话：主管问过下属没分享的文件
        put("qa_session", id=i["chat"], user_id=i["boss"], company_id=IDS["company"], title="老对话", created_at=now, updated_at=now)
        private = {"kind": "doc", "docId": str(IDS["d_pending"]), "title": "d_pending", "text": "机密正文", "n": 1}
        put("qa_message", id=i["m1"], session_id=i["chat"], question="多少钱", answer="五万 [1]", intent="assistant", at=now,
            payload={"kind": "assistant", "evidence": {"used": [private], "other": []}, "checkpoint": {"messages": ["机密正文"]},
                     "pending": {"run": 1}, "ask": {"question": "哪台"}, "searches": [{"query": "价", "hints": ["d_pending"]}],
                     "artifacts": [{"kind": "calc"}, {"kind": "table"}]})
        put("qa_message", id=i["m2"], session_id=i["chat"], question="手册在哪", answer="在这", intent="knowledge", at=now + timedelta(minutes=1),
            no_result_hints="d_pending", sources=[{"docId": str(IDS["d_parsed"]), "docTitle": "d_parsed", "excerpt": "正文",
                                                   "images": [{"id": 1}]}])
        put("answer_issue", id=i["issue"], message_id=i["m1"], source="feedback", created_at=now)
        put("chat_attachment", id=i["att"], uploader_id=i["boss"], company_id=IDS["company"], qa_session_id=i["chat"], file_name="a.pdf",
            file_key="2026/05/a.pdf", status="Queued", created_at=now)
        put("made_file", id=i["made"], company_id=IDS["company"], user_id=i["boss"], session_id=i["chat"], file_name="方案.pptx",
            kind="pptx", size=9, file_key="made/x.pptx", ok=True, info={"spec": {"pages": [1]}}, created_at=now,
            expires_at=datetime(2099, 1, 1, tzinfo=timezone.utc))
        put("project", project_no="HT-001", customer_name="某客户")
        put("price_table", id=i["pt"], company_id=IDS["company"], name="阀门")
        put("price_version", id=i["pv"], table_id=i["pt"])
        put("price_item", id=41, version_id=i["pv"], name="球阀")
        for k, who, status in (("case", IDS["zhang"], "Shared"), ("case_got", uuid.UUID(int=0), "Pending")):
            put("fault_case", id=i[k], case_no=k, company_id=IDS["company"], created_by_id=who, sync_status=status, created_at=now, updated_at=now)
        put("assistant_skill", id=i["skill"], company_id=IDS["company"], code="my-skill", name="自己写的", body="先 search_documents 再说\n加的一行",
            description="用 fetch_url", status="Enabled", version=1, updated_by_id=IDS["admin"], roles=[], ref_doc_ids=[])
        put("assistant_skill_version", id=71, skill_id=i["skill"], version=1, name="自己写的", body="先 search_documents 再说")
        put("skill_use", id=81, skill_id=i["skill"], company_id=IDS["company"], message_id=i["m1"], user_id=i["boss"], version=1, at=now)
        ids = [str(i["issue"])] if sqlite else [i["issue"]]       # PostgreSQL 上老库这一列是编号数组
        put("improvement", id=i["imp"], company_id=IDS["company"], code="E1", type="skill", title="t", change={"add": "用 search_documents"},
            issue_ids=ids, status="Ready", test={"better": 1, "rows": []}, created_at=now)
        put("eval_question", id=i["eq"], company_id=IDS["company"], code="Q1", question="?")
        put("eval_run", id=i["run"], company_id=IDS["company"], status="Done")
        put("eval_result", id=91, run_id=i["run"], question_id=i["eq"], missing_points=[], found_docs=["d_pending"], answer="照着没分享的写的")
        card = js.dumps({"WorkId": "W1", "Title": "论文", "ZhTitle": "中文"}, ensure_ascii=False)
        put("paper_mark", id=i["mark"], user_id=i["boss"], company_id=IDS["company"], work_id="W1", kind="fav", title="论文",
            card=card)
        put("lit_task", id=i["lit"], company_id=IDS["company"], user_id=i["boss"], session_id=i["chat"], title="查文献", status="Queued",
            spec={}, created_at=now)
        put("vocab_term", id=uuid.uuid4(), vocab_key="customer_name", value="某客户", is_active=True)
        if "gen_chat_message" in meta.tables:
            put("template", id=i["tpl"], name="合同")
            put("generation_session", id=i["gen"], template_id=i["tpl"], created_by_id=i["boss"], company_id=IDS["company"], qa_session_id=i["chat"])
            for role, text_ in (("user", "做份合同"), ("user", "给某客户"), ("assistant", "做好了")):
                put("gen_chat_message", session_id=i["gen"], role=role, content=text_, at=now)
        c.execute(meta.tables["document"].update().where(meta.tables["document"].c.id == (
            IDS["d_pending"].hex if sqlite else IDS["d_pending"])).values(visibility="Owner"))
    eng.dispose()
    return i


def check_rest(new: str, i: dict[str, uuid.UUID], report) -> None:
    import json as js

    by = {t.name: t for t in report.tables}
    settings = {r["key"] for r in rows(new, "sys_config")}
    assert "retrieval.rerank_top_n" in settings and not settings & {"sync.hq_url", "sync.token", "model.chat.name", "backup.remote_dir",
                                                                    "retrieval.score_threshold"}
    said = report.text()
    assert "very-secret" not in said and "老模型" in said and "/mnt/nas" in said and "hq" in said
    msgs = {r["id"]: r for r in rows(new, "qa_message")}
    one, two = msgs[i["m1"]], msgs[i["m2"]]
    assert "机密正文" not in js.dumps(one["payload"], ensure_ascii=False) and one["answer"] == "五万 [1]"
    assert one["payload"]["evidence"]["used"][0]["title"] == m.PRIVATE_NAME and one["payload"]["answered"]
    assert one["payload"]["searches"] == [{"query": "价"}]
    assert one["payload"]["artifacts"] == [{"kind": "calc", "fromFiles": True}, {"kind": "table"}]
    assert two["sources"][0]["images"] == [] and two["sources"][0]["excerpt"] == "正文"
    assert two["payload"]["evidence"]["used"][0]["docId"] == str(IDS["d_parsed"]) and js.loads(two["no_result_hints"]) == ["手册在哪"]
    assert "1 条老回答用到了别人没分享的文件" in said
    att = rows(new, "chat_attachment")[0]
    assert att["status"] == "Failed" and "重新上传" in att["error"]
    tool = rows(new, "tool_made_file")
    assert [(t["file_id"], t["session_id"], t["info"]) for t in tool] == [(str(i["made"]), str(i["chat"]), {"spec": {"pages": [1]}})]
    cases = {r["id"]: (r["kb_dirty"], r["shared_kb_dirty"]) for r in rows(new, "fault_case")}
    assert cases == {i["case"]: (True, True), i["case_got"]: (False, False)}
    skill = rows(new, "assistant_skill")[0]
    assert skill["body"].startswith("先 steward__search_knowledge") and "steward__open_webpage" in skill["description"]
    assert "steward__search_knowledge" in rows(new, "assistant_skill_version")[0]["body"]
    imp = rows(new, "improvement")[0]
    assert imp["issue_ids"] == [str(i["issue"])] and imp["status"] == "Failed" and imp["test"] is None
    assert imp["change"] == {"add": "用 steward__search_knowledge"}
    assert rows(new, "eval_result")[0]["doc_ids"] == [str(IDS["d_pending"])]
    assert rows(new, "paper_mark")[0]["card"] == {"workId": "W1", "title": "论文", "zhTitle": "中文"}
    assert rows(new, "lit_task")[0]["status"] == "Failed"
    assert rows(new, "project")[0]["project_no"] == "HT-001" and rows(new, "price_item")[0]["id"] == 41
    assert by["vocab_term"].inserted == 1 and by["skill_use"].inserted == 1


def test_everything_else_comes_over_and_is_converted(dbs):
    old, new, files, new_files = dbs
    i = add_rest(old)
    report = m.migrate(old, new, apply=True)
    check_rest(new, i, report)
    again = m.migrate(old, new, apply=True, merge=True)
    assert all(t.inserted == 0 for t in again.tables if t.in_source)
    assert len(rows(new, "tool_made_file")) == 1 and len(rows(new, "price_item")) == 1


def test_second_database_with_the_same_numbers_loses_nothing(dbs, tmp_path):
    """公司、总部两个老库：各自往后排的编号会撞，不能当成同一条丢掉。同一条案例总部审过了，以总部的为准。"""
    old, new, *_ = dbs
    m.migrate(old, new, apply=True)
    other = f"sqlite+pysqlite:///{tmp_path / 'hq.db'}"
    build_old(other)
    i = add_rest(other)
    eng = create_engine(other)
    with eng.begin() as c:
        c.execute(text("UPDATE audit_log SET username = 'hq', detail = '{}'"))
    eng.dispose()
    case = {"id": i["case"], "case_no": "case", "company_id": IDS["company"], "device_model": "", "phenomenon": "", "cause_analysis": "",
            "steps": "", "result": "", "sync_status": "Pending", "created_by_id": IDS["zhang"], "created_at": NOW, "updated_at": NOW}
    eng = create_engine(new)
    with eng.begin() as c:
        c.execute(m._target_tables()["fault_case"].insert(), [{**case, "phenomenon": "没改过的原稿"}])
    eng.dispose()
    m.migrate(other, new, apply=True, merge=True)
    assert count(new, "audit_log") == 14 and len({r["id"] for r in rows(new, "audit_log")}) == 14
    got = {r["id"]: r for r in rows(new, "fault_case")}[i["case"]]
    assert (got["sync_status"], got["phenomenon"], got["shared_kb_dirty"]) == ("Shared", "", True)      # 文字以总部审定的为准
    m.migrate(other, new, apply=True, merge=True)
    assert count(new, "audit_log") == 14


def test_files_already_there_are_not_overwritten(dbs):
    old, new, files, new_files = dbs
    (new_files / "2026" / "05").mkdir(parents=True)
    (new_files / "2026" / "05" / "a_手册.pdf").write_bytes(b"new")
    (files / "made").mkdir()
    (files / "made" / "x-mesh4.json").write_bytes(b"{}")
    m.migrate(old, new, apply=True)
    report = m.migrate(old, new, apply=True, merge=True, files_from=files, files_to=new_files)
    assert (new_files / "2026" / "05" / "a_手册.pdf").read_bytes() == b"new" and report.kept_files == ["2026/05/a_手册.pdf"]
    assert not (new_files / "made").exists() and not list(new_files.rglob("*.part"))
    assert report.free_bytes and "没有覆盖" in report.text()


def test_files_the_new_system_made_give_way_and_old_pictures_stay_behind(dbs):
    """搬进空库：线索清单这种新系统刚起来自己生成的，换成老系统攒下的那份。老知识库抠的图不复制。"""
    old, new, files, new_files = dbs
    for root, body in ((files, b"old leads"), (new_files, b"new")):
        (root / "leads").mkdir(parents=True)
        (root / "leads" / "leads.json").write_bytes(body)
    (files / "2026" / "05" / "抠的图.png").write_bytes(b"x")
    eng = create_engine(old)
    with eng.begin() as c:
        c.execute(text("CREATE TABLE doc_image (id INTEGER PRIMARY KEY, file_key TEXT)"))
        c.execute(text("INSERT INTO doc_image (file_key) VALUES ('2026/05/抠的图.png')"))
    eng.dispose()
    dry = m.migrate(old, new, files_from=files, files_to=new_files)
    assert dry.replaced_files == ["leads/leads.json"] and (new_files / "leads" / "leads.json").read_bytes() == b"new"
    report = m.migrate(old, new, apply=True, files_from=files, files_to=new_files)
    assert (new_files / "leads" / "leads.json").read_bytes() == b"old leads"
    assert (new_files / "leads" / "leads.json.before-move").read_bytes() == b"new"
    assert report.pictures_left == 1 and not (new_files / "2026" / "05" / "抠的图.png").exists()
    assert "抠的图 1 个" in report.text()


def test_headquarters_ids_and_withdrawals_follow(dbs, tmp_path):
    """总部那个库里编号不一样的公司、技能、资料库：几列合起来当主键的、写在 JSON 里的也要换；总部撤下的共享文件跟着撤下。"""
    old, new, *_ = dbs
    other = f"sqlite+pysqlite:///{tmp_path / 'hq.db'}"
    build_old(other)
    t = m._target_tables()
    kb2, hq_kb2, skill, hq_skill, imp = (uuid.uuid4() for _ in range(5))
    for url, kid, sid in ((old, kb2, skill), (other, hq_kb2, hq_skill)):
        eng = create_engine(url)
        with eng.begin() as c:
            c.execute(text("UPDATE knowledge_base SET tier = 'Shared'"))
            c.execute(text("INSERT INTO knowledge_base (id, name, tier, company_id, is_active, default_chunk_strategy, created_at) "
                           "VALUES (:i, '二号库', 'Private', :c, 1, 'General', :n)"), {"i": kid.hex, "c": IDS["company"].hex, "n": NOW})
            c.execute(t["assistant_skill"].insert(), [{"id": sid, "company_id": IDS["company"], "code": "s", "name": "s", "category": "",
                                                       "description": "", "body": "", "source": "", "status": "Enabled", "version": 1,
                                                       "in_menu": True, "roles": [], "ref_doc_ids": [], "created_at": NOW, "updated_at": NOW}])
        eng.dispose()
    eng = create_engine(other)
    with eng.begin() as c:
        c.execute(text("UPDATE document SET is_withdrawn = 1 WHERE id = :i"), {"i": IDS["d_parsed"].hex})
        only_hq = uuid.uuid4()
        c.execute(text("UPDATE document SET id = :n WHERE id = :i"), {"n": only_hq.hex, "i": IDS["d_stored"].hex})
        c.execute(t["document_kb"].insert(), [{"document_id": only_hq, "kb_id": hq_kb2}])
        c.execute(t["improvement"].insert(), [{"id": imp, "company_id": IDS["company"], "code": "E9", "type": "skill", "title": "",
                                               "change": {"skillId": str(hq_skill), "add": "x"}, "before": {"skillId": str(hq_skill)},
                                               "issue_ids": [], "status": "Adopted", "auto": False, "created_at": NOW}])
    eng.dispose()
    m.migrate(old, new, apply=True)
    report = m.migrate(other, new, apply=True, merge=True)
    assert {r["document_id"]: r["kb_id"] for r in rows(new, "document_kb")}[only_hq] == kb2
    one = rows(new, "improvement")[0]
    assert one["change"]["skillId"] == str(skill) == one["before"]["skillId"]
    assert {d["id"]: d["is_withdrawn"] for d in rows(new, "document")}[IDS["d_parsed"]] and "总部撤下" in report.text()


def test_half_finished_answer_still_says_which_files_it_used():
    doc, owner, asker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    row = {"payload": {"kind": "assistant", "interrupted": True, "checkpoint": {"messages": ["机密"], "run": {"evidence": [
        {"n": 1, "kind": "doc", "docId": str(doc), "title": "底价表", "text": "机密"}]}}}, "sources": None}
    assert m.old_rows.message(row, asker, {doc: owner}, False) is True
    card = row["payload"]["evidence"]["used"][0]
    assert card["docId"] == str(doc) and card["title"] == m.PRIVATE_NAME and "机密" not in str(row) and "底价表" not in str(row)


def test_errors_do_not_print_the_data(dbs, capsys):
    old, new, *_ = dbs
    eng = create_engine(old)
    with eng.begin() as c:
        c.execute(text("DROP INDEX ix_app_user_username"))
        c.execute(text("UPDATE app_user SET username = 'admin'"))
    eng.dispose()
    assert m.main(["--source", old, "--target", new, "--apply"]) == 1
    err = capsys.readouterr().err
    assert "搬不了" in err and "pbkdf2" not in err and "张三" not in err
