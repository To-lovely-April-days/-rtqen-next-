#!/usr/bin/env python3
"""把老系统（htagentpt）PostgreSQL 里的数据搬进新系统的库。一次性用的脚本。

在真的 PostgreSQL 16 上跑通过（server/tests/core/test_pg.py：老库是按老系统的建表语句现造的，只有几行样例数据），
另用两个 SQLite 库测搬的逻辑（deploy/tests/test_migrate.py）。**没有对着公司真的老库跑过**。
第一次用请先不带 ``--apply`` 试跑，把打出来的报告看一遍。

搬哪些表（老库和新库同名同列的）::

    company、role、department、position、app_user、user_terminal、signup、sys_config、
    knowledge_base、doc_folder、document、doc_metadata、document_kb、doc_share、
    remote_key、backup_run、audit_log

以及磁盘上的原件（``--files-from`` 老系统的存储目录 → ``--files-to`` 新系统的 FILES_ROOT）。

不搬的：分块和向量（知识库换成 RAGFlow 了，原件会重新送进去）、解析任务、对话、项目、价格表等别的业务表。

规矩：
- 编号（UUID）、口令哈希、枚举的写法（'Approved' 这种）原样保留；老库有、新库没有的列丢掉，新库多出来的列用默认值；
- 已经在新库里的行（主键相同）跳过，所以可以重复跑；
- 文件的解析状态：老库里读过的（Parsed 等）在新知识库里其实还没有，所以审过的一律改成「等待」（Waiting），
  后端起来以后后台会自己一份份送进 RAGFlow；没审过的改回「没读」；只存档的（StoredOnly）不动；
- 默认只试跑：所有写入在一个事务里做完再撤销，所以报告里的数字是真的会发生的；带 ``--apply`` 才真写；
- 新库应该是空的（表可以还没建，脚本会建）。新库里已经有账号时默认不搬，要搬加 ``--merge``：
  公司、角色、账号按代号 / 账号名对上已有的那一行，老编号换成新库里的编号。

用法（在 server 文件夹里，用后端的环境跑）::

    cd server
    uv run python ../deploy/migrate/migrate_old.py \\
        --source postgresql://老库用户:口令@主机:5432/htagent \\
        --target postgresql://rtqen:口令@主机:5432/rtqen \\
        --files-from /老系统的/data/files --files-to /新系统的/data/files          # 试跑
    （看过报告没问题，同一条命令后面加 --apply）

老系统是公司、总部各一个库。各跑一次，先公司的；第二次要加 ``--merge``。
搬完以后新系统的登录密钥（JWT_SIGNING_KEY）最好沿用老系统的：桌面客户端在公司里直连内网时对的暗号是用它算的。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

SERVER = Path(__file__).resolve().parents[2] / "server"

# 按这个顺序搬（被别人引用的在前）
TABLES = [
    "company", "role", "department", "position", "app_user", "user_terminal", "signup", "sys_config",
    "knowledge_base", "doc_folder", "document", "doc_metadata", "document_kb", "doc_share",
    "remote_key", "backup_run", "audit_log",
]

# --merge 时按这一列对上新库里已有的行（老编号 → 新库里的编号）
NATURAL_KEYS = {"company": "code", "role": "code", "app_user": "username"}

# 老库里表示「在老知识库里处理过 / 处理中」的状态：新知识库里都还没有
OLD_PARSE_DONE = {"Parsed", "Parsing", "Queued", "Reparsing", "Failed", "Waiting"}
VIRTUAL_PREFIX = "virtual:"


def normalize_url(url: str) -> str:
    """只装了 psycopg 3：postgresql:// 要写成 postgresql+psycopg://。"""
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


@dataclass
class TableReport:
    name: str
    in_source: bool = True
    source_rows: int = 0
    inserted: int = 0
    skipped_existing: int = 0
    mapped_to_existing: int = 0
    dropped_columns: list[str] = field(default_factory=list)      # 老库有、新库没有
    defaulted_columns: list[str] = field(default_factory=list)    # 新库有、老库没有（用默认值）
    notes: list[str] = field(default_factory=list)


@dataclass
class Report:
    applied: bool
    tables: list[TableReport] = field(default_factory=list)
    files_total: int = 0
    files_copied: int = 0
    files_same: int = 0
    files_bytes: int = 0
    missing_files: list[str] = field(default_factory=list)        # 库里有记录、磁盘上找不到原件的
    missing_files_count: int = 0
    documents_to_resend: int = 0
    problems: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        d = dict(self.__dict__)
        d["tables"] = [dict(t.__dict__) for t in self.tables]
        return d

    def text(self) -> str:
        lines = ["", "══ 老数据搬迁报告：" + ("已经写进新库" if self.applied else "试跑，什么都没写（确认后加 --apply）") + " ══", ""]
        lines.append(f"{'表':<16}{'老库行数':>10}{'搬进来':>10}{'已有跳过':>10}{'对上已有':>10}")
        for t in self.tables:
            if not t.in_source:
                lines.append(f"{t.name:<16}{'老库里没有这张表':>20}")
                continue
            lines.append(f"{t.name:<16}{t.source_rows:>12}{t.inserted:>12}{t.skipped_existing:>12}{t.mapped_to_existing:>12}")
            if t.dropped_columns:
                lines.append(f"    老库有、新库没有的列（丢掉）：{', '.join(t.dropped_columns)}")
            if t.defaulted_columns:
                lines.append(f"    新库多出来的列（用默认值）：{', '.join(t.defaulted_columns)}")
            lines.extend(f"    {n}" for n in t.notes)
        lines.append("")
        lines.append(f"要重新送进知识库的文件：{self.documents_to_resend} 份（状态改成「等待」，后端起来后后台自己送）")
        if self.files_total or self.missing_files_count:
            done = "复制了" if self.applied else "要复制"
            lines.append(f"原件：一共 {self.files_total} 个，{done} {self.files_copied} 个"
                         f"（{self.files_bytes / 1024 / 1024:.1f} MB），已经在的 {self.files_same} 个")
        if self.missing_files_count:
            lines.append(f"！库里有记录、磁盘上找不到原件的：{self.missing_files_count} 份。前几个：")
            lines.extend(f"    {k}" for k in self.missing_files[:20])
        for p in self.problems:
            lines.append(f"！{p}")
        lines.append("")
        return "\n".join(lines)


class MigrationError(Exception):
    """搬不了。话是给人看的。"""


# ── 取值的换算 ──────────────────────────────────────────────

def _to_uuid(v: Any) -> Any:
    if v is None or isinstance(v, uuid.UUID):
        return v
    try:
        return uuid.UUID(str(v))
    except ValueError:
        return v


def _to_datetime(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v)
        except ValueError:
            return v
    if isinstance(v, datetime) and v.tzinfo is None:
        v = v.replace(tzinfo=timezone.utc)
    return v


def coerce(value: Any, column: Any, remap: dict[uuid.UUID, uuid.UUID]) -> Any:
    """把老库读出来的值换成新库这一列收的样子。"""
    from sqlalchemy import Boolean, Date, DateTime, Uuid

    if value is None:
        return None
    kind = column.type
    impl = getattr(kind, "impl", None)
    if isinstance(kind, Uuid):
        value = _to_uuid(value)
        return remap.get(value, value) if isinstance(value, uuid.UUID) else value
    if isinstance(kind, DateTime) or isinstance(impl, DateTime) or (isinstance(impl, type) and issubclass(impl, DateTime)):
        return _to_datetime(value)
    if isinstance(kind, Date) and isinstance(value, str):
        return date.fromisoformat(value[:10])
    if isinstance(kind, Boolean) and isinstance(value, int):
        return bool(value)
    return value


def transform_document(row: dict[str, Any]) -> bool:
    """文件的解析状态换成新系统里的样子。返回这份要不要重新送进知识库。"""
    status = row.get("parse_status")
    if row.get("visibility") == "Owner" and row.get("review") != "Approved":
        # 新系统里没分享的不用审：老库里等审的、被驳回的「本人和主管」，搬过来只有本人能看，自己直接能用
        row.update(review="Approved", review_note=None, reviewed_by_id=None, reviewed_at=None)
        if status == "NotParsed" and not str(row.get("file_key") or "").startswith(VIRTUAL_PREFIX):
            status = "Parsed"                      # 老库里没过审的没送去读过：和读过的一样排队重新送
    row["kb_dataset_id"] = None
    row["kb_doc_id"] = None
    row["kb_enabled"] = False
    row["chunk_count"] = 0
    if str(row.get("file_key") or "").startswith(VIRTUAL_PREFIX):
        return False                               # 业务模块自己维护的条目，没有原件；由那个模块重新生成
    if status in OLD_PARSE_DONE:
        row["parse_error"] = None
        row["parsed_at"] = None
        if row.get("review") == "Approved":
            row["parse_status"] = "Waiting"
            return True
        row["parse_status"] = "NotParsed"
    return False


# ── 搬表 ────────────────────────────────────────────────────

def _target_tables() -> dict[str, Any]:
    """新库的表（用后端自己的定义，取值的写法才对得上）。"""
    # 后端的代码在哪：仓库里是 ../../server；在后端容器里跑时就是当前文件夹（/app）
    for cand in (SERVER, Path.cwd()):
        if (cand / "app" / "main.py").is_file():
            if str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
            break
    else:
        raise MigrationError("找不到后端的代码。请在仓库的 server 文件夹里跑，或者在后端容器里（/app）跑。")
    os.environ.setdefault("JWT_ALLOW_INSECURE_DEV_KEY", "true")     # 只是为了能引入后端的表定义，不启动后端
    from app.core.db import Base
    from app.main import import_models

    import_models()
    return dict(Base.metadata.tables)


def _batches(result: Any, size: int):  # noqa: ANN202
    while True:
        rows = result.fetchmany(size)
        if not rows:
            return
        yield rows


def copy_table(name: str, src: Any, dst: Any, source_table: Any, target_table: Any, report: Report,
               remap: dict[uuid.UUID, uuid.UUID], merge: bool, batch: int,
               known_docs: frozenset[uuid.UUID] = frozenset()) -> TableReport:
    from sqlalchemy import func, select

    tr = TableReport(name=name)
    src_cols = {c.name for c in source_table.columns}
    dst_cols = {c.name: c for c in target_table.columns}
    common = [c for c in dst_cols if c in src_cols]
    tr.dropped_columns = sorted(src_cols - set(dst_cols))
    tr.defaulted_columns = sorted(set(dst_cols) - src_cols)
    pk = [c.name for c in target_table.primary_key.columns]
    missing_pk = [c for c in pk if c not in src_cols]
    if missing_pk:
        raise MigrationError(f"{name}：老库里没有主键列 {missing_pk}，搬不了。")
    tr.source_rows = int(src.execute(select(func.count()).select_from(source_table)).scalar() or 0)

    natural = NATURAL_KEYS.get(name) if merge else None
    by_natural: dict[Any, Any] = {}
    if natural:
        by_natural = {r[0]: r[1] for r in dst.execute(select(target_table.c[natural], target_table.c[pk[0]]))}
    existing_all: set[tuple] | None = None
    if len(pk) > 1:
        existing_all = {tuple(r) for r in dst.execute(select(*[target_table.c[c] for c in pk]))}

    order = [source_table.c[c] for c in pk]
    result = src.execution_options(stream_results=True).execute(
        select(*[source_table.c[c] for c in common]).order_by(*order))
    for rows in _batches(result, batch):
        out: list[dict[str, Any]] = []
        for raw in rows:
            row = {c: coerce(v, dst_cols[c], {} if c in pk else remap) for c, v in zip(common, raw)}
            # 主键本身也要换算类型，但不套「对上已有」的替换（那是给引用它的列用的）
            if natural and row.get(natural) in by_natural:
                old_id, new_id = row[pk[0]], by_natural[row[natural]]
                if old_id != new_id:
                    remap[old_id] = new_id
                    tr.mapped_to_existing += 1
                else:
                    tr.skipped_existing += 1
                continue
            if name == "document" and transform_document(row):
                report.documents_to_resend += 1
            if name in ("doc_share", "document_kb") and row.get("document_id") in known_docs:
                tr.skipped_existing += 1               # 新系统里已经有的文件：分享给谁以新系统里现在的为准
                continue
            out.append(row)
        if not out:
            continue
        if existing_all is not None:
            fresh = []
            for r in out:
                key = tuple(r[c] for c in pk)
                if key in existing_all:
                    tr.skipped_existing += 1
                else:
                    existing_all.add(key)
                    fresh.append(r)
        else:
            col = target_table.c[pk[0]]
            have = {r[0] for r in dst.execute(select(col).where(col.in_([r[pk[0]] for r in out])))}
            fresh = [r for r in out if r[pk[0]] not in have]
            tr.skipped_existing += len(out) - len(fresh)
        if fresh:
            dst.execute(target_table.insert(), fresh)
            tr.inserted += len(fresh)
    return tr


PRIVATE_NAME = "（没分享的文件）"
NAME_KEYS = {"filename", "title", "name"}


def hide_private(dst: Any, targets: dict[str, Any]) -> None:
    """没分享的（老系统的「本人和主管」）搬过来只有本人能看：它的旧版一起收回，操作记录里的文件名也抹掉。"""
    from sqlalchemy import select, update

    d, log, share = targets["document"], targets["audit_log"], targets["doc_share"]
    docs = {r.id: r for r in dst.execute(select(
        d.c.id, d.c.replaces_id, d.c.uploaded_by_id, d.c.visibility, d.c.deleted_at, d.c.superseded_at, d.c.title, d.c.file_name))}
    kids: dict[Any, list[Any]] = {}
    for r in docs.values():
        kids.setdefault(r.replaces_id, []).append(r.id)
    private = {i for i, r in docs.items() if r.visibility == "Owner"}
    now = datetime.now(timezone.utc)
    for i in list(private):
        top = docs[i]
        if top.deleted_at is not None or top.superseded_at is not None:
            continue                                   # 自己都不在用了，管不着别的版本
        seen, edge = {i}, [i]
        while edge:
            near = {docs[x].replaces_id for x in edge} | {
                k for x in edge for k in kids.get(x, []) if docs[k].superseded_at is not None}
            edge = [x for x in near if x in docs and x not in seen and docs[x].uploaded_by_id == top.uploaded_by_id]
            seen.update(edge)
        for x in seen - {i}:
            private.add(x)
            values: dict[str, Any] = {"visibility": "Owner"}
            if docs[x].superseded_at is None:
                values.update(superseded_at=now, is_withdrawn=True)
            dst.execute(update(d).where(d.c.id == x).values(**values))
            dst.execute(share.delete().where(share.c.document_id == x))
    if not private:
        return
    ids = {str(x).replace("-", "").lower() for x in private}
    called = {n for x in private for n in (docs[x].title, docs[x].file_name) if n}
    rows: list[tuple[Any, bool, dict[str, Any]]] = []
    for row in dst.execute(select(log.c.id, log.c.target_id, log.c.detail).where(
            log.c.action.like("doc.%") | log.c.action.like("drive.%") | (log.c.action == "publish.draft"))):
        detail = row.detail
        if isinstance(detail, str):
            try:
                detail = json.loads(detail)
            except ValueError:
                continue
        if not isinstance(detail, dict):
            continue
        about = str(row.target_id or "").replace("-", "").lower() in ids
        rows.append((row.id, about, detail))
        if about:                                      # 改过名的：以前叫过什么也算
            for k, v in detail.items():
                if k.lower() in NAME_KEYS and isinstance(v, str) and v:
                    called |= {v, Path(v).stem}
    for row_id, about, detail in rows:
        new: dict[str, Any] = {}
        for k, v in detail.items():                    # 老系统写的是 FileName、Title 这种大写开头的
            low = k.lower()
            if about and low == "customername":
                continue
            if v and ((about and low in NAME_KEYS) or (low == "source" and v in called)):
                v = PRIVATE_NAME
            elif low == "titles" and isinstance(v, list):
                v = [PRIVATE_NAME if x in called else x for x in v]
            new[k] = v
        if new != detail:
            dst.execute(update(log).where(log.c.id == row_id).values(detail=new))


def copy_files(src_dir: Path, dst_dir: Path, report: Report, apply: bool) -> None:
    """原件：照原来的相对路径复制。目标已经有、大小一样的跳过。"""
    if not src_dir.is_dir():
        raise MigrationError(f"--files-from 给的不是文件夹：{src_dir}")
    for path in sorted(p for p in src_dir.rglob("*") if p.is_file()):
        report.files_total += 1
        rel = path.relative_to(src_dir)
        dest = dst_dir / rel
        size = path.stat().st_size
        if dest.is_file() and dest.stat().st_size == size:
            report.files_same += 1
            continue
        report.files_copied += 1
        report.files_bytes += size
        if apply:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)


def check_document_files(src: Any, source_table: Any, files_from: Path, report: Report) -> None:
    from sqlalchemy import select

    for (key,) in src.execute(select(source_table.c.file_key)):
        key = str(key or "")
        if not key or key.startswith(VIRTUAL_PREFIX):
            continue
        if not (files_from / key).is_file():
            report.missing_files_count += 1
            if len(report.missing_files) < 50:
                report.missing_files.append(key)


def migrate(source_url: str, target_url: str, *, apply: bool = False, merge: bool = False,
            files_from: str | Path | None = None, files_to: str | Path | None = None,
            only: list[str] | None = None, batch: int = 500) -> Report:
    """搬一遍，返回报告。``apply=False`` 时库里的写入全部撤销、文件不复制。"""
    from sqlalchemy import MetaData, create_engine, func, inspect, select, text

    report = Report(applied=apply)
    names = [t for t in TABLES if not only or t in only]
    unknown = sorted(set(only or []) - set(TABLES))
    if unknown:
        raise MigrationError(f"不认识的表：{unknown}。能搬的有：{', '.join(TABLES)}")
    targets = _target_tables()
    src_engine = create_engine(normalize_url(source_url))
    dst_engine = create_engine(normalize_url(target_url))
    try:
        with src_engine.connect() as src, dst_engine.connect() as dst:
            in_source = set(inspect(src).get_table_names())
            source_meta = MetaData()
            source_meta.reflect(bind=src, only=[n for n in names if n in in_source])
            tx = dst.begin()
            try:
                # 新库里还没有的表先建上（和后端启动时建的是同一套）
                from app.core.db import Base

                Base.metadata.create_all(dst)
                users = int(dst.execute(select(func.count()).select_from(targets["app_user"])).scalar() or 0)
                if users and not merge:
                    raise MigrationError(
                        f"新库里已经有 {users} 个账号了。要搬进一个已经在用的库，加 --merge"
                        "（公司、角色、账号按代号和账号名对上已有的）；否则请换一个空库。")
                remap: dict[uuid.UUID, uuid.UUID] = {}
                doc_t = targets["document"]
                # 只在和 document 一起搬时跳过：分开搬的（先搬文件、后搬分享），这时文件已经在了，分享还是要搬
                known = frozenset(r[0] for r in dst.execute(select(doc_t.c.id))) if "document" in names else frozenset()
                for name in names:
                    if name not in targets:
                        report.problems.append(f"新系统里没有 {name} 这张表（那一块还没装），没搬。")
                        continue
                    if name not in in_source:
                        report.tables.append(TableReport(name=name, in_source=False))
                        continue
                    report.tables.append(copy_table(name, src, dst, source_meta.tables[name], targets[name],
                                                    report, remap, merge, batch, known))
                if {"document", "doc_share", "audit_log"} & set(names):
                    hide_private(dst, targets)
                if dst.dialect.name == "postgresql" and "audit_log" in names and apply:
                    # 操作记录的编号是自增的：把计数拨到最大编号后面，新记录才不会撞号
                    dst.execute(text("SELECT setval(pg_get_serial_sequence('audit_log', 'id'), "
                                     "GREATEST((SELECT COALESCE(MAX(id), 1) FROM audit_log), 1))"))
                if files_from and "document" in in_source and "document" in names:
                    check_document_files(src, source_meta.tables["document"], Path(files_from), report)
                if apply:
                    tx.commit()
                else:
                    tx.rollback()
            except BaseException:
                tx.rollback()
                raise
        if files_from:
            if not files_to:
                raise MigrationError("给了 --files-from 就要同时给 --files-to（新系统的 FILES_ROOT）。")
            copy_files(Path(files_from), Path(files_to), report, apply)
    finally:
        src_engine.dispose()
        dst_engine.dispose()
    return report


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="把老系统 PostgreSQL 里的数据搬进新系统的库（默认只试跑）")
    p.add_argument("--source", required=True, help="老库的地址，如 postgresql://用户:口令@主机:5432/htagent")
    p.add_argument("--target", default=os.environ.get("DATABASE_URL", ""), help="新库的地址（不给就用环境变量 DATABASE_URL）")
    p.add_argument("--files-from", help="老系统存原件的目录（老系统的 Storage:Root，默认是它的 data/files）")
    p.add_argument("--files-to", help="新系统存原件的目录（FILES_ROOT）")
    p.add_argument("--apply", action="store_true", help="真的写。不带这个只试跑")
    p.add_argument("--merge", action="store_true", help="新库里已经有账号也搬（按代号、账号名对上已有的）")
    p.add_argument("--tables", help="只搬这几张表，逗号分开")
    p.add_argument("--batch", type=int, default=500, help="一批多少行（默认 500）")
    p.add_argument("--report", help="把报告另存成 JSON 文件")
    args = p.parse_args(argv)
    if not args.target:
        print("没有给新库的地址（--target 或环境变量 DATABASE_URL）。", file=sys.stderr)
        return 2
    if normalize_url(args.source) == normalize_url(args.target):
        print("老库和新库是同一个地址，不能自己搬给自己。", file=sys.stderr)
        return 2
    try:
        report = migrate(args.source, args.target, apply=args.apply, merge=args.merge, files_from=args.files_from,
                         files_to=args.files_to, only=[t.strip() for t in args.tables.split(",")] if args.tables else None,
                         batch=max(1, args.batch))
    except MigrationError as e:
        print(f"搬不了：{e}", file=sys.stderr)
        return 1
    print(report.text())
    if args.report:
        Path(args.report).write_text(json.dumps(report.as_dict(), ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
