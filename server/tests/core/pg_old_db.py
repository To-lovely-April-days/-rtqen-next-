"""在 PostgreSQL 上造一个老系统的库：表是老系统自己的迁移建的（``old_schema.sql``），里面放几行，搬老数据的测试用。"""
from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import MetaData, create_engine

SCHEMA = Path(__file__).with_name("old_schema.sql")


def build_old_on_pg(url: str, base: Any) -> None:
    """``base`` 是 deploy/tests/test_migrate.py（用它的编号和时间）。"""
    import psycopg

    with psycopg.connect(url.replace("+psycopg", ""), autocommit=True) as c:
        c.execute(SCHEMA.read_text(encoding="utf-8"))
    ids, now = base.IDS, base.NOW
    eng = create_engine(url)
    meta = MetaData()
    meta.reflect(bind=eng, only=[*base.m.TABLES, "backup_run"])
    # 老库里非空又没有默认值的列，没写的按类型补一个
    fill = {"UUID": uuid.uuid4, "TEXT": str, "VARCHAR": str, "BOOLEAN": bool, "INTEGER": int, "BIGINT": int,
            "JSONB": list, "TIMESTAMP": lambda: now}

    with eng.begin() as c:
        def put(table: str, **row: Any) -> None:
            t = meta.tables[table]
            for col in t.columns:
                if col.name not in row and not col.nullable and col.server_default is None and col.identity is None:
                    row[col.name] = fill[type(col.type).__name__]()
            c.execute(t.insert(), [row])

        put("company", id=ids["company"], code="HT", name="上海霍桐", is_active=True)
        put("role", id=ids["admin_role"], code="admin", name="系统管理员", classifications=[0, 1, 2],
            permissions=["system.config", "user.manage"], is_system=True)
        put("role", id=ids["sales_role"], code="presales", name="售前", classifications=[1, 2],
            permissions=["qa.internal"], is_system=True)
        put("department", id=ids["dept"], company_id=ids["company"], name="售前部", head_user_id=ids["zhang"])
        put("position", id=ids["pos"], company_id=ids["company"], name="售前工程师", department_id=ids["dept"],
            role_id=ids["sales_role"])
        put("app_user", id=ids["admin"], username="admin", display_name="管理员", password_hash=base.HASH, kind="Employee",
            role_id=ids["admin_role"], company_id=ids["company"], is_active=True)
        put("app_user", id=ids["zhang"], username="zhang", display_name="张三", password_hash=base.HASH + "z", kind="Employee",
            role_id=ids["sales_role"], company_id=ids["company"], department_id=ids["dept"], position_id=ids["pos"],
            last_login_at=now, is_active=True)
        put("user_terminal", user_id=ids["zhang"], terminal_id="pc-1", name="张三的电脑")
        put("sys_config", key="app.drive_only", value="off", updated_by=ids["admin"])
        put("knowledge_base", id=ids["kb"], name="公司资料", tier="Private", company_id=ids["company"], is_active=True)
        put("doc_folder", id=ids["folder"], owner_id=ids["zhang"], name="报价")
        for key, status, review, file_key in (
                ("d_parsed", "Parsed", "Approved", "2026/05/a_手册.pdf"), ("d_pending", "Parsed", "Pending", "2026/05/b_待审.pdf"),
                ("d_stored", "StoredOnly", "Approved", "2026/05/c_图纸.dwg"), ("d_virtual", "Parsed", "Approved", "virtual:case/1")):
            put("document", id=ids[key], kb_id=ids["kb"], file_name=f"{key}.pdf", title=key, file_key=file_key, file_size=3,
                classification="Internal", parse_status=status, review=review, uploaded_by_id=ids["zhang"],
                visibility="Company", version=1, folder_id=ids["folder"] if key == "d_parsed" else None)
        put("doc_metadata", document_id=ids["d_parsed"], customer_name="某客户", year=2025, device_type="反应釜", doc_category="手册")
        put("doc_share", document_id=ids["d_parsed"], department_id=ids["dept"])
        put("document_kb", document_id=ids["d_parsed"], kb_id=ids["kb"])
        put("remote_key", id=ids["key"], name="rtqen-pool-001", address="10.8.0.11", conf="[Interface]", user_id=ids["zhang"],
            device_id="dev-1", issued_at=now)
        put("backup_run", kind="LocalFull", ok=True, started_at=now, finished_at=now, size_bytes=5_000_000_000)
        for i in range(7):
            put("audit_log", id=100 + i, at=now, user_id=ids["zhang"], username="zhang", action="auth.login",
                detail=json.loads(f'{{"n": {i}}}'), result="Success")
    eng.dispose()
