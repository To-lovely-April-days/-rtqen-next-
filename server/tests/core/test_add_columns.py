"""更新到新版本：老库里缺的列，启动时自己补上。"""
from __future__ import annotations

import pytest
from sqlalchemy import Column, Integer, Table, Text, inspect, text

from app.core import db as core_db
from app.main import create_app, import_models
from tests import dbs

GONE = {"qa_session": ["local_device_id", "local_device_name", "local_folder"], "document": ["withdrawn_before_trash"]}


@pytest.fixture()
def old_db():
    """上一版建的库：有数据，没有这几列。"""
    dbs.init_fresh()
    import_models()
    engine = core_db.get_engine()
    core_db.create_tables(engine)
    with engine.begin() as c:
        for table, cols in GONE.items():
            for col in cols:
                c.execute(text(f"ALTER TABLE {table} DROP COLUMN {col}"))
    yield engine
    core_db.dispose_engine()


def _columns(engine, table: str) -> dict:
    return {c["name"]: c for c in inspect(engine).get_columns(table)}


def test_startup_adds_what_the_old_database_lacks(old_db):
    from fastapi.testclient import TestClient

    from tests.conftest import ADMIN_PASSWORD

    with old_db.begin() as c:
        c.execute(text("INSERT INTO knowledge_base (id, name, tier, default_chunk_strategy, is_active, created_at) "
                       "VALUES (:i, '旧库', 'Private', 'General', :t, '2026-01-01')"),
                  {"i": _uuid_param(old_db), "t": True})
        c.execute(text(
            "INSERT INTO document (id, kb_id, file_name, title, file_key, file_size, content_type, classification, "
            "parse_status, parse_version, is_withdrawn, uploaded_by_id, uploaded_at, review, in_drive, visibility, "
            "version, kb_enabled, chunk_count) VALUES (:i, :i, '旧.txt', '旧', 'k', 1, 'text/plain', 'Internal', "
            "'Parsed', 0, :f, :i, '2026-01-01', 'Approved', :f, 'Company', 1, :f, 0)"),
            {"i": _uuid_param(old_db), "f": False})
    with TestClient(create_app()) as client:
        for table, cols in GONE.items():
            assert set(cols) <= set(_columns(old_db, table))
        flag = _columns(old_db, "document")["withdrawn_before_trash"]
        assert flag["nullable"] is False
        with old_db.connect() as c:                                    # 老的那一行填上了默认值
            assert not c.execute(text("SELECT withdrawn_before_trash FROM document WHERE title = '旧'")).scalar_one()
        token = client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}).json()["token"]
        r = client.get("/api/qa-sessions", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.text


def _uuid_param(engine) -> str:
    value = "00000000-0000-4000-8000-000000000001"
    return value if engine.dialect.name == "postgresql" else value.replace("-", "")


def test_second_run_changes_nothing(old_db):
    added = core_db.create_tables(old_db)
    assert sorted(added) == sorted(f"{t}.{c}" for t, cols in GONE.items() for c in cols)
    assert core_db.create_tables(old_db) == []


def test_required_column_without_a_default_is_refused(old_db):
    table = Table("tmp_add_column", core_db.Base.metadata, Column("id", Integer, primary_key=True))
    try:
        core_db.create_tables(old_db)
        table.append_column(Column("name", Text, nullable=False))
        with pytest.raises(RuntimeError, match="tmp_add_column.name"):
            core_db.create_tables(old_db)
        assert set(_columns(old_db, "tmp_add_column")) == {"id"}
    finally:
        core_db.Base.metadata.remove(table)
