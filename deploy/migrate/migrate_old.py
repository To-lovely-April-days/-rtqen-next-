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

还有词表、项目、价格、客户、案例、工单、对话、附件、做好的文件、记忆、技能、测试题、文献、PPT 模板、国家目录（见 ``TABLES``）。
不搬的见 ``NOT_MOVED``（老知识库的分块和图、按模板填空做文件那几张表、条款库、备份记录），报告里会写各有几行。
一行行怎么换算（没分享的文件在别人的对话里隐去、老系统的地址不带过来……）见 ``old_rows.py``。

在服务器上用 ``bash migrate/move.sh`` 跑（先演练、再真搬），不用自己拼下面的命令。

规矩：
- 编号（UUID）、口令哈希、枚举的写法（'Approved' 这种）原样保留；老库有、新库没有的列丢掉，新库多出来的列用默认值；
- 已经在新库里的行（主键相同）跳过，所以可以重复跑；
- 文件的解析状态：老库里读过的（Parsed 等）在新知识库里其实还没有，所以审过的一律改成「等待」（Waiting），
  后端起来以后后台会自己一份份送进 RAGFlow；没审过的改回「没读」；只存档的（StoredOnly）不动；
- 默认只试跑：所有写入在一个事务里做完再撤销，所以报告里的数字是真的会发生的；带 ``--apply`` 才真写；
- 新库应该是空的（表可以还没建，脚本会建）。新库里已经有账号时默认不搬，要搬加 ``--merge``：
  公司、角色、账号等按代号 / 账号名对上已有的那一行，老编号换成新库里的编号。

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

sys.path.insert(0, str(Path(__file__).resolve().parent))
import old_rows  # noqa: E402

SERVER = Path(__file__).resolve().parent.parent.parent / "server"      # 挂在容器的 /migrate 时没有这么多层，不能用 parents[2]

# 按这个顺序搬（被别人引用的在前）
TABLES = [
    "company", "role", "department", "position", "app_user", "user_terminal", "signup", "sys_config",
    "knowledge_base", "doc_folder", "document", "doc_metadata", "document_kb", "doc_share",
    "remote_key",
    # 词表、项目、价格、客户、案例、工单
    "vocab_term", "term", "project", "price_table", "price_version", "price_item",
    "customer_device", "customer_request", "fault_case", "ticket", "publish_record", "sync_log",
    # 对话
    "chat_project", "qa_session", "qa_message", "answer_issue", "chat_attachment", "made_file", "user_memory",
    "translation_task",
    # 技能、测试题、自我改进
    "assistant_skill", "assistant_skill_version", "skill_use", "eval_question", "eval_run", "eval_result", "improvement",
    # 学术、文献、PPT 模板、国家目录
    "academic_sub", "paper_mark", "lit_task", "ppt_template", "hazard_process", "hazard_chemical", "controlled_chemical",
    "audit_log",
]

# 老库有、不搬的表和为什么（报告里照实写出来，里面有几行也数一下）
NOT_MOVED = {
    "chunk": "老知识库切的块，新知识库会重新读原件",
    "doc_image": "老知识库从原件里抠的图，新知识库会重新读原件",
    "parse_job": "老知识库读文件的排队记录",
    "backup_run": "老系统的备份记录，新系统自己备份、自己记",
    "template": "按模板填空做文件，新系统去掉了",
    "template_slot": "按模板填空做文件，新系统去掉了",
    "generation_session": "按模板填空做文件，新系统去掉了（在对话里做的，当时说的话搬进那条对话）",
    "gen_chat_message": "同上",
    "clause": "条款库，新系统没有；要留的话先从老系统里另存",
}

OLD_ONLY = {"template_slot", "__EFMigrationsHistory", "__ef_migrations_history"}      # 只有老系统的库里才有的

# --merge 时按这几列对上新库里已有的行（老编号 → 新库里的编号）
NATURAL_KEYS: dict[str, tuple[str, ...]] = {
    "company": ("code",), "role": ("code",), "app_user": ("username",),
    "user_terminal": ("user_id", "terminal_id"), "knowledge_base": ("company_id", "tier", "name"),
    "remote_key": ("address",), "vocab_term": ("vocab_key", "value"), "price_table": ("company_id", "name"),
    "customer_device": ("customer_no", "device_no"), "fault_case": ("case_no",), "ticket": ("ticket_no",),
    "answer_issue": ("message_id", "source"), "assistant_skill": ("company_id", "code"),
    "eval_question": ("company_id", "code"), "academic_sub": ("user_id", "kind", "lang", "key"),
    "paper_mark": ("user_id", "work_id", "kind"), "ppt_template": ("slug",),
    "hazard_process": ("no",), "controlled_chemical": ("list", "no"),
}
# 撞了号可能其实是两件事的：对上了要在报告里点名，让人看一眼
TELL_CLASH = {"fault_case", "ticket", "price_table", "eval_question", "remote_key"}

# 编号是数据库自己往后排的表：两个老库的编号会撞，不能凭编号认。
# 跟着上一级走的：上一级本来就在新库里的，不再搬；其余的靠这几列认是不是同一条
CHILD_OF = {"price_item": "version_id", "eval_result": "run_id", "assistant_skill_version": "skill_id"}
SAME_ROW = {"audit_log": ("at", "username", "action", "target_id"), "skill_use": ("at", "skill_id", "user_id", "message_id")}
# 整份导入、没有能认的编号：新库里已经有了就不再搬第二份
WHOLE_SET = {"hazard_chemical"}

# 老库里表示「在老知识库里处理过 / 处理中」的状态：新知识库里都还没有
OLD_PARSE_DONE = {"Parsed", "Parsing", "Queued", "Reparsing", "Failed", "Waiting"}
VIRTUAL_PREFIX = old_rows.VIRTUAL_PREFIX


def from_env(place: str, user: str, password: str) -> str:
    """move.sh 用：地址写在环境变量里（容器名/库名），口令另放一个，拼成连接地址。没给就是空。"""
    from urllib.parse import quote

    where = os.environ.get(place, "")
    return f"postgresql://{user}:{quote(os.environ.get(password, ''), safe='')}@{where}" if where else ""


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
    files_only_counted: bool = False
    free_bytes: int | None = None                                 # 新系统存原件的盘还剩多少
    settings_skipped: list[str] = field(default_factory=list)     # 没搬的系统设置
    not_moved: dict[str, int] = field(default_factory=dict)       # 不搬、但老库里有数据的表
    kept_files: list[str] = field(default_factory=list)           # 新系统里已有同名、大小不一样的，没覆盖
    kept_files_count: int = 0
    replaced_files: list[str] = field(default_factory=list)       # 新系统刚生成的同名文件，换成老系统的
    pictures_left: int = 0                                        # 老知识库抠的图，没复制
    problems: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        d = dict(self.__dict__)
        d["tables"] = [dict(t.__dict__) for t in self.tables]
        return d

    def text(self) -> str:
        lines = ["", "══ 老数据搬迁报告：" + ("演练：搬进了临时的库，原件只数了数" if self.files_only_counted else "已经写进新库" if self.applied else "试跑，什么都没写（确认后加 --apply）") + " ══", ""]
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
        if self.not_moved:
            lines.append("")
            lines.append("没有搬的（老库里有数据）：")
            for n, k in self.not_moved.items():
                lines.append(f"    {n}：{k} 行。{NOT_MOVED.get(n, '新系统里没有这张表')}")
        lines.append("")
        lines.append(f"要重新送进知识库的文件：{self.documents_to_resend} 份（状态改成「等待」，后端起来后后台自己送）")
        if self.files_total or self.missing_files_count:
            done = "复制了" if self.applied and not self.files_only_counted else "要复制"
            lines.append(f"原件：一共 {self.files_total} 个，{done} {self.files_copied} 个"
                         f"（{self.files_bytes / 1024 / 1024:.1f} MB），已经在的 {self.files_same} 个")
        if self.missing_files_count:
            lines.append(f"！库里有记录、磁盘上找不到原件的：{self.missing_files_count} 份。前几个：")
            lines.extend(f"    {k}" for k in self.missing_files[:20])
        if self.pictures_left:
            lines.append(f"老知识库从原件里抠的图 {self.pictures_left} 个，新系统用不上，不复制")
        if self.replaced_files:
            lines.append(f"新系统自己生成的 {len(self.replaced_files)} 个同名文件换成老系统的（新的改名留着）："
                         + "、".join(self.replaced_files[:20]))
        if self.kept_files_count:
            lines.append(f"！新系统里已经有同名但大小不一样的：{self.kept_files_count} 个，没有覆盖。前几个：")
            lines.extend(f"    {k}" for k in self.kept_files[:20])
        if self.free_bytes is not None:
            lines.append(f"新系统存原件的盘还剩 {self.free_bytes / 1024 ** 3:.1f} GB")
            if self.free_bytes < self.files_bytes * 1.1 and (not self.applied or self.files_only_counted):
                lines.append("！盘不够放这些原件，先腾地方再真搬。")
        if self.settings_skipped:
            lines.append("没有搬的系统设置（写的是老系统自己的地址和参数，新系统用自己的；要沿用的到「系统设置」里填）：")
            lines.extend(f"    {k}" for k in self.settings_skipped)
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
    from sqlalchemy import JSON, Boolean, Date, DateTime, Uuid

    if value is None:
        return None
    kind = column.type
    impl = getattr(kind, "impl", None)
    if isinstance(kind, JSON) or isinstance(impl, JSON) or (isinstance(impl, type) and issubclass(impl, JSON)):
        return old_rows.plain_json(value)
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
        return False
    if status in OLD_PARSE_DONE:
        row["parse_error"] = None
        row["parsed_at"] = None
        if row.get("review") == "Approved":
            row["parse_status"] = "Waiting"
            return True
        row["parse_status"] = "NotParsed"
    return False


# ── 要看别的表才能换算的 ────────────────────────────────────

class Helper:
    """一行行换算时要用到的别处的数据。"""

    def __init__(self, src: Any, dst: Any, targets: dict[str, Any], in_source: set[str],
                 remap: dict[uuid.UUID, uuid.UUID], report: Report) -> None:
        self.src, self.dst, self.targets, self.in_source = src, dst, targets, in_source
        self.remap, self.report = remap, report
        self.private: dict[Any, Any] = {}              # 没分享的文件 → 谁传的
        self.private_names: dict[str, list[str]] = {}
        self.askers: dict[Any, Any] = {}               # 对话 → 谁的
        self.with_files: set[Any] = set()              # 带过附件的对话
        self.skip_docs: set[Any] = set()               # 没有原件的空壳条目
        self.edited_public: set[Any] = set()           # 公开出去的、当时手工删改过段落的
        self.shared_kbs: set[Any] = set()              # 集团共享库
        self.from_hq: dict[Any, dict[str, Any]] = {}   # 两边都有的同一行，以总部为准的那几列
        self.hidden_answers = 0
        self._map: Any = None

    def _old(self, name: str) -> Any:
        """老库里的一张表；没有就是 None。"""
        import warnings

        from sqlalchemy import MetaData, Table

        if name not in self.in_source:
            return None
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")            # 向量那一列它不认识，用不到
            return Table(name, MetaData(), autoload_with=self.src, resolve_fks=False)

    def map_tools(self, text: Any) -> Any:
        if self._map is None:
            self._map = old_rows.load_map_tools()
        return self._map(text)

    def before(self, name: str) -> None:
        """搬这张表之前要备好的。"""
        from sqlalchemy import select

        if name == "document":
            self._look_at_documents()
            kb = self.targets["knowledge_base"]
            self.shared_kbs = set(self.dst.scalars(select(kb.c.id).where(kb.c.tier == "Shared")))
        elif name in ("qa_message", "eval_result"):
            d = self.targets["document"]
            rows = self.dst.execute(select(d.c.id, d.c.uploaded_by_id, d.c.title, d.c.file_name).where(d.c.visibility == "Owner")).all()
            self.private = {r.id: r.uploaded_by_id for r in rows}
            self.private_names = {}
            for r in rows:
                for n in {r.title, r.file_name, Path(r.file_name or "").stem} - {None, ""}:
                    self.private_names.setdefault(n, []).append(str(r.id))
            if name == "qa_message":
                s, a = self.targets["qa_session"], self._old("chat_attachment")
                chats = self.dst.execute(select(s.c.id, s.c.user_id, s.c.project_id)).all()
                self.askers = {r.id: r.user_id for r in chats}
                self.with_files = set()
                if a is not None:
                    own = {_to_uuid(x) for x in self.src.scalars(select(a.c.qa_session_id)) if x}
                    shared = {_to_uuid(x) for x in self.src.scalars(select(a.c.project_id)) if x} if "project_id" in a.c else set()
                    self.with_files = {r.id for r in chats if r.id in own or (r.project_id and r.project_id in shared)}

    def _look_at_documents(self) -> None:
        from sqlalchemy import or_, select

        d, kb, chunk, log = self._old("document"), self._old("knowledge_base"), self._old("chunk"), self._old("audit_log")
        lost = []
        for r in self.src.execute(select(d.c.id, d.c.title, d.c.file_key).where(or_(
                d.c.file_key.like(VIRTUAL_PREFIX + "%"), d.c.file_key.like(old_rows.PENDING_PREFIX + "%")))):
            self.skip_docs.add(_to_uuid(r.id))
            if r.file_key.startswith(old_rows.PENDING_PREFIX):
                lost.append(r.title)
        if lost:
            self.report.problems.append(f"总部共享过来、原件一直没拉到的 {len(lost)} 份没有搬（搬总部那个库时会带过来）："
                                        + "、".join(lost[:20]))
        if chunk is None or "is_active" not in chunk.c or "parse_version" not in chunk.c:
            return
        touched: set[int] = set()
        if log is not None:
            for r in self.src.execute(select(log.c.target_id).where(log.c.action.like("chunk.%"))):
                if str(r.target_id or "").isdigit():
                    touched.add(int(r.target_id))
        docs = {r.id: r for r in self.src.execute(select(d.c.id, d.c.title, d.c.parse_version, d.c.deleted_at, kb.c.tier)
                                                  .join_from(d, kb, d.c.kb_id == kb.c.id))}
        changed = {r.doc_id for r in self.src.execute(select(chunk.c.doc_id, chunk.c.parse_version).where(
            chunk.c.is_active.is_(False)).distinct()) if r.doc_id in docs and docs[r.doc_id].parse_version == r.parse_version}
        ids = sorted(touched)
        for i in range(0, len(ids), 500):
            changed |= set(self.src.scalars(select(chunk.c.doc_id).where(chunk.c.id.in_(ids[i:i + 500]))))
        alive = [docs[i] for i in changed if i in docs and docs[i].deleted_at is None]
        public = [r for r in alive if r.tier == "Public"]
        self.edited_public = {_to_uuid(r.id) for r in public}
        if public:
            self.report.problems.append(
                f"对外公开的资料里有 {len(public)} 份在老系统里手工删改过段落。改动只在老知识库里，原件还是完整的，"
                "所以搬过来先下架，免得删掉的内容又被外面看到。要重新公开，请上传改好的文件再发布，不要直接点确认："
                + "、".join(r.title for r in public[:30]))
        if len(alive) > len(public):
            self.report.problems.append(f"另有 {len(alive) - len(public)} 份内部资料在老系统里手工改过段落，新知识库重读原件，那些改动不会带过来。")

    def keep(self, name: str, row: dict[str, Any]) -> bool:
        """换算一行（直接改 row）。返回 False 就是这一行不搬。"""
        if name == "document":
            if row["id"] in self.skip_docs:
                return False
            if row["id"] in self.edited_public:
                row["is_withdrawn"] = True
        elif name in ("doc_metadata", "document_kb", "doc_share"):
            return row["document_id"] not in self.skip_docs
        elif name == "publish_record":
            if row["public_doc_id"] in self.edited_public and row.get("withdrawn_at") is None:
                row["confirmed_at"] = None
        elif name == "sys_config":
            if old_rows.skip_setting(row["key"]):
                self.report.settings_skipped.append(old_rows.shown_setting(row["key"], row.get("value")))
                return False
            if row["key"] == "remote.lan_url" and row.get("value"):
                self.report.problems.append(f"桌面客户端在公司里直连的地址搬过来是 {row['value']}，端口要和新系统的对上（新系统现在是 8280）。")
        elif name == "app_user":
            self._weak_password(row)
        elif name == "fault_case":
            old_rows.fault_case(row)
        elif name == "chat_attachment":
            old_rows.attachment(row)
        elif name == "lit_task":
            old_rows.lit_task(row)
        elif name == "paper_mark":
            row["card"] = old_rows.paper_card(row.get("card"))
        elif name in ("assistant_skill", "assistant_skill_version"):
            row["body"], row["description"] = self.map_tools(row.get("body")), self.map_tools(row.get("description"))
        elif name == "improvement":
            old_rows.improvement(row, self.map_tools, self.remap)
        elif name == "eval_result":
            hit = [i for n in row.get("found_docs") or [] for i in self.private_names.get(n, [])]
            row["doc_ids"] = list(dict.fromkeys(hit)) or None
        elif name == "qa_message":
            sid = row["session_id"]
            self.hidden_answers += old_rows.message(row, self.askers.get(sid), self.private, sid in self.with_files)
        return True

    def _weak_password(self, row: dict[str, Any]) -> None:
        from app.core.security import verify_password
        from sqlalchemy import select

        r = self.targets["role"]
        if self.dst.scalar(select(r.c.code).where(r.c.id == row["role_id"])) != "admin":
            return
        if verify_password(old_rows.OLD_DEFAULT_ADMIN_PASSWORD, row.get("password_hash")):
            row["must_change_password"] = True
            self.report.problems.append(f"管理员 {row['username']} 还在用老系统出厂时的口令，登录后会要求先改掉。")

    def after(self, name: str) -> None:
        """这张表搬完以后接着做的。"""
        if name == "made_file":
            self._made_files()
        elif name == "qa_message":
            self._template_turns()
            if self.hidden_answers:
                self.report.problems.append(
                    f"有 {self.hidden_answers} 条老回答用到了别人没分享的文件（老系统里主管能看下属的）。依据里的文件名和原文已经隐去，"
                    "回答正文没有动，只有提问的人自己看得到。")
        if self.from_hq:
            from sqlalchemy import update

            t = self.targets[name]
            for i, v in self.from_hq.items():
                where = [t.c.id == i] + ([t.c.sync_status.in_(("Pending", "Shared"))] if name == "fault_case" else [])
                self.dst.execute(update(t).where(*where).values(**v))
            what = "审过的案例（文字以总部审定的为准）" if name == "fault_case" else "总部撤下的共享文件（跟着撤下）"
            self.report.problems.append(f"两个库都有的 {what}：{len(self.from_hq)} 条。")
            self.from_hq = {}

    def already_there(self, name: str, row: dict[str, Any]) -> None:
        """同一行新库里已经有了（先搬公司的、再搬总部的）：总部后来定下的要跟上。"""
        if name == "fault_case" and row.get("sync_status") not in ("Pending", "Local", None):
            old_rows.fault_case(row)
            self.from_hq[row["id"]] = {c: row.get(c) for c in HQ_CASE if c in row}
        elif name == "document" and row["kb_id"] in self.shared_kbs and (
                row.get("is_withdrawn") or row.get("deleted_at") or row.get("superseded_at")):
            self.from_hq[row["id"]] = {c: row.get(c) for c in ("is_withdrawn", "deleted_at", "superseded_at")}

    def _made_files(self) -> None:
        """助手接着改以前做的文件时，从 tool_made_file 里找。"""
        from sqlalchemy import select

        f, t = self.targets["made_file"], self.targets["tool_made_file"]
        have = set(self.dst.scalars(select(t.c.file_id)))
        rows = [{"id": r.id, "user_id": r.user_id, "session_id": str(r.session_id), "file_id": str(r.id), "name": r.file_name,
                 "kind": r.kind, "url": f"/api/chat/made-files/{r.id}", "size": r.size, "info": r.info, "created_at": r.created_at}
                for r in self.dst.execute(select(f).where(f.c.ok.is_(True), f.c.file_key.is_not(None),
                                                          f.c.expires_at > datetime.now(timezone.utc))) if str(r.id) not in have]
        if rows:
            self.dst.execute(t.insert(), rows)

    def _template_turns(self) -> None:
        from itertools import groupby

        from sqlalchemy import select

        g, m, q = self._old("generation_session"), self._old("gen_chat_message"), self.targets["qa_message"]
        if g is None or m is None or "qa_session_id" not in g.c:
            return
        rows = self.src.execute(select(m.c.id, m.c.session_id, m.c.role, m.c.content, m.c.at, g.c.qa_session_id, g.c.created_by_id)
                                .join_from(m, g, m.c.session_id == g.c.id).where(g.c.qa_session_id.is_not(None))
                                .order_by(m.c.session_id, m.c.id)).all()
        have = set(self.dst.scalars(select(q.c.id).where(q.c.intent == "generate")))
        out = []
        for _, group in groupby(rows, key=lambda r: r.session_id):
            said = list(group)
            chat, who = _to_uuid(said[0].qa_session_id), _to_uuid(said[0].created_by_id)
            if self.askers.get(chat) != self.remap.get(who, who):
                continue
            out += [{**t, "session_id": chat, "at": _to_datetime(t["at"])} for t in old_rows.template_turns(said) if t["id"] not in have]
        if out:
            self.dst.execute(q.insert(), out)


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
               known_docs: frozenset[uuid.UUID] = frozenset(),
               known: dict[str, set[Any]] | None = None, helper: Helper | None = None) -> TableReport:
    from sqlalchemy import func, select

    known = known or {}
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
    by_natural: dict[tuple, Any] = {}
    if natural:
        by_natural = {tuple(r[:-1]): r[-1] for r in dst.execute(
            select(*[target_table.c[c] for c in natural], target_table.c[pk[0]]))}
    clashes: list[str] = []
    existing_all: set[tuple] | None = None
    if len(pk) > 1:
        existing_all = {tuple(r) for r in dst.execute(select(*[target_table.c[c] for c in pk]))}

    # 编号自己往后排的表
    numbered = name in CHILD_OF or name in SAME_ROW
    parent, same = CHILD_OF.get(name), SAME_ROW.get(name)
    old_parents: set[Any] = known.get(name, set())
    seen_rows: set[tuple] = set()
    used_ids: set[int] = set()
    next_id = 0
    if numbered:
        used_ids = set(dst.scalars(select(target_table.c[pk[0]])))
        next_id = max([0, *used_ids, int(src.execute(select(func.max(source_table.c[pk[0]]))).scalar() or 0)]) + 1
        if same:
            seen_rows = {tuple(r) for r in dst.execute(select(*[target_table.c[c] for c in same]))}
    if name in WHOLE_SET and int(dst.execute(select(func.count()).select_from(target_table)).scalar() or 0):
        tr.skipped_existing = tr.source_rows
        return tr

    order = [source_table.c[c] for c in pk]
    dropped = 0
    result = src.execute(select(*[source_table.c[c] for c in common]).order_by(*order),
                         execution_options={"stream_results": True})
    for rows in _batches(result, batch):
        out: list[dict[str, Any]] = []
        for raw in rows:
            row = {c: coerce(v, dst_cols[c], {} if pk == [c] else remap) for c, v in zip(common, raw)}
            # 自己的编号不套「对上已有」的替换（那是给引用它的列用的）；几列合起来当主键的，每一列都是引用，要换
            key = tuple(row.get(c) for c in natural) if natural else ()
            if natural and key in by_natural:
                old_id, new_id = row[pk[0]], by_natural[key]
                if old_id != new_id:
                    remap[old_id] = new_id
                    tr.mapped_to_existing += 1
                    if name in TELL_CLASH:
                        clashes.append(" / ".join(str(k) for k in key if not isinstance(k, uuid.UUID)))
                else:
                    tr.skipped_existing += 1
                    if helper:
                        helper.already_there(name, row)
                continue
            if helper and not helper.keep(name, row):
                dropped += 1
                continue
            if name == "document" and transform_document(row):
                report.documents_to_resend += 1
            if name in ("doc_share", "document_kb") and row.get("document_id") in known_docs:
                tr.skipped_existing += 1               # 新系统里已经有的文件：分享给谁以新系统里现在的为准
                continue
            if numbered:
                mark = tuple(row.get(c) for c in same) if same else ()
                if (parent and row.get(parent) in old_parents) or (same and mark in seen_rows):
                    tr.skipped_existing += 1
                    continue
                if row[pk[0]] in used_ids:             # 另一个老库的同号记录：换个新号，不能丢
                    row[pk[0]], next_id = next_id, next_id + 1
                used_ids.add(row[pk[0]])
            out.append(row)
        if not out:
            continue
        if numbered:
            fresh = out
        elif existing_all is not None:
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
            for r in out:
                if helper and r[pk[0]] in have:
                    helper.already_there(name, r)
        if fresh:
            dst.execute(target_table.insert(), fresh)
            tr.inserted += len(fresh)
    if dropped:
        tr.notes.append(f"{dropped} 行不搬（{WHY_DROPPED.get(name, '跟着没搬的那些走')}）")
    if clashes:
        tr.notes.append(f"！和新库里已有的同号、当成同一条没搬的 {len(clashes)} 条，请看一眼是不是同一件事："
                        + "、".join(clashes[:20]) + ("……" if len(clashes) > 20 else ""))
    return tr


PRIVATE_NAME = old_rows.PRIVATE_NAME
HQ_CASE = ("sync_status", "reject_reason", "reviewed_by", "reviewed_at", "shared_kb_dirty", "device_model", "alarm_code",
           "phenomenon", "cause_analysis", "steps", "spare_parts", "result", "extra")
WHY_DROPPED = {"document": "没有原件的空壳条目：老系统给故障案例开的、总部没拉下来的", "sys_config": "见下面"}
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


def copy_files(src_dir: Path, dst_dir: Path, report: Report, apply: bool, *, old_wins: bool = False,
               not_needed: frozenset[str] = frozenset()) -> None:
    """原件：照原来的相对路径复制。目标已经有、大小一样的跳过。

    ``old_wins``：同名、大小不一样时用老系统的（搬进空库时：那是新系统刚起来自己生成的，比如线索清单），
    新系统那份改名留着。``not_needed``：老知识库从原件里抠的图，不复制。"""
    if not src_dir.is_dir():
        raise MigrationError(f"--files-from 给的不是文件夹：{src_dir}")
    disk = dst_dir
    while not disk.exists() and disk != disk.parent:
        disk = disk.parent
    report.free_bytes = shutil.disk_usage(disk).free
    unreadable = 0
    for path in sorted(p for p in src_dir.rglob("*") if p.is_file()):
        rel = path.relative_to(src_dir)
        if old_rows.skip_file(rel.as_posix()):
            continue
        if rel.as_posix() in not_needed:
            report.pictures_left += 1
            continue
        report.files_total += 1
        if not os.access(path, os.R_OK):
            unreadable += 1
            continue
        dest = dst_dir / rel
        size = path.stat().st_size
        if dest.is_file() and dest.stat().st_size == size:
            report.files_same += 1
            continue
        if dest.is_file() and old_wins:
            report.replaced_files.append(rel.as_posix())
            if apply:
                os.replace(dest, dest.with_name(dest.name + ".before-move"))
        elif dest.is_file():                           # 两个老库各有一个同名的，或新系统里已经改过：不覆盖
            report.kept_files_count += 1
            if len(report.kept_files) < 50:
                report.kept_files.append(str(rel))
            continue
        report.files_copied += 1
        report.files_bytes += size
        if apply:
            dest.parent.mkdir(parents=True, exist_ok=True)
            part = dest.with_name(dest.name + ".part")  # 先写成半截的名字，写完再改名：中途断了不会留下残缺的原件
            shutil.copy2(path, part)
            os.replace(part, dest)
    if unreadable:
        report.problems.append(f"有 {unreadable} 个原件没有权限读，没复制。")


def check_document_files(src: Any, source_table: Any, files_from: Path, report: Report) -> None:
    from sqlalchemy import select

    for (key,) in src.execute(select(source_table.c.file_key)):
        key = str(key or "")
        if not key or key.startswith((VIRTUAL_PREFIX, old_rows.PENDING_PREFIX)):
            continue
        if not (files_from / key).is_file():
            report.missing_files_count += 1
            if len(report.missing_files) < 50:
                report.missing_files.append(key)


def migrate(source_url: str, target_url: str, *, apply: bool = False, merge: bool = False,
            files_from: str | Path | None = None, files_to: str | Path | None = None,
            only: list[str] | None = None, batch: int = 500, copy: bool = True) -> Report:
    """搬一遍，返回报告。``apply=False`` 时库里的写入全部撤销、文件不复制。"""
    from sqlalchemy import MetaData, create_engine, func, inspect, select, text

    report = Report(applied=apply)
    pictures: frozenset[str] = frozenset()
    names = [t for t in TABLES if not only or t in only]
    unknown = sorted(set(only or []) - set(TABLES))
    if unknown:
        raise MigrationError(f"不认识的表：{unknown}。能搬的有：{', '.join(TABLES)}")
    targets = _target_tables()
    # 老库只读着连：脚本写错了也写不进去；从头到尾看到的是同一刻的数据，老系统正用着也不会前后对不上
    on_pg = normalize_url(source_url).startswith("postgresql")
    src_engine = create_engine(normalize_url(source_url), hide_parameters=True, **({"isolation_level": "REPEATABLE READ", "connect_args": {
        "options": "-c default_transaction_read_only=on"}} if on_pg else {}))
    dst_engine = create_engine(normalize_url(target_url), hide_parameters=True)      # 出错时不把那几行的内容打出来
    try:
        with src_engine.connect() as src, dst_engine.connect() as dst:
            in_source = set(inspect(src).get_table_names())
            if OLD_ONLY & set(inspect(dst).get_table_names()):
                raise MigrationError("新库的地址指到老系统的库上了，没有动它。请检查地址。")
            dst.rollback()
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
                known_docs = frozenset(r[0] for r in dst.execute(select(doc_t.c.id))) if "document" in names else frozenset()
                # 搬之前就在的上一级：它下面的明细也已经在了
                parents = {"price_item": "price_version", "eval_result": "eval_run", "assistant_skill_version": "assistant_skill"}
                known = {kid: set(dst.scalars(select(targets[up].c.id))) for kid, up in parents.items()}
                helper = Helper(src, dst, targets, in_source, remap, report)
                for name in names:
                    if name not in targets:
                        report.problems.append(f"新系统里没有 {name} 这张表（那一块还没装），没搬。")
                        continue
                    if name not in in_source:
                        report.tables.append(TableReport(name=name, in_source=False))
                        continue
                    helper.before(name)
                    report.tables.append(copy_table(name, src, dst, source_meta.tables[name], targets[name],
                                                    report, remap, merge, batch, known_docs, known, helper))
                    helper.after(name)
                    if name == "doc_share":
                        hide_private(dst, targets)     # 先定下哪些没分享，后面搬对话时要用
                if files_from and "doc_image" in in_source:
                    pictures = frozenset(src.scalars(text("SELECT DISTINCT file_key FROM doc_image WHERE file_key IS NOT NULL")))
                if {"document", "doc_share", "audit_log"} & set(names):
                    hide_private(dst, targets)
                if dst.dialect.name == "postgresql" and apply:
                    # 编号自增的表：把计数拨到最大编号后面，新记录才不会撞号
                    for n in [x for x in names if x in CHILD_OF or x in SAME_ROW]:
                        dst.execute(text(f"SELECT setval(pg_get_serial_sequence('{n}', 'id'), "
                                         f"GREATEST((SELECT COALESCE(MAX(id), 1) FROM {n}), 1))"))
                if not only:
                    for n in sorted(in_source - set(TABLES)):
                        if n.startswith("audit_log_"):
                            continue                   # 操作记录按月分的小表，已经从总表搬了
                        if n in NOT_MOVED or n not in targets and not n.startswith("__"):
                            k = int(src.execute(text(f'SELECT COUNT(*) FROM "{n}"')).scalar() or 0)
                            if k:
                                report.not_moved[n] = k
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
            copy_files(Path(files_from), Path(files_to), report, apply and copy, old_wins=not merge, not_needed=pictures)
            report.files_only_counted = apply and not copy
    finally:
        src_engine.dispose()
        dst_engine.dispose()
    return report


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="把老系统 PostgreSQL 里的数据搬进新系统的库（默认只试跑）")
    p.add_argument("--source", default=from_env("OLD_DB", "htagent", "OLD_PASSWORD"), help="老库的地址，如 postgresql://用户:口令@主机:5432/htagent")
    p.add_argument("--target", default=from_env("NEW_DB", "rtqen", "NEW_PASSWORD") or os.environ.get("DATABASE_URL", ""), help="新库的地址（不给就用环境变量 DATABASE_URL）")
    p.add_argument("--files-from", help="老系统存原件的目录（老系统的 Storage:Root，默认是它的 data/files）")
    p.add_argument("--files-to", help="新系统存原件的目录（FILES_ROOT）")
    p.add_argument("--apply", action="store_true", help="真的写。不带这个只试跑")
    p.add_argument("--count-files", action="store_true", help="带了 --apply 也不复制原件，只数一数（演练用）")
    p.add_argument("--merge", action="store_true", help="新库里已经有账号也搬（按代号、账号名对上已有的）")
    p.add_argument("--tables", help="只搬这几张表，逗号分开")
    p.add_argument("--batch", type=int, default=500, help="一批多少行（默认 500）")
    p.add_argument("--report", help="把报告另存成 JSON 文件")
    args = p.parse_args(argv)
    if not args.source:
        print("没有给老库的地址（--source）。", file=sys.stderr)
        return 2
    if not args.target:
        print("没有给新库的地址（--target 或环境变量 DATABASE_URL）。", file=sys.stderr)
        return 2
    if normalize_url(args.source) == normalize_url(args.target):
        print("老库和新库是同一个地址，不能自己搬给自己。", file=sys.stderr)
        return 2
    try:
        report = migrate(args.source, args.target, apply=args.apply, merge=args.merge, files_from=args.files_from,
                         files_to=args.files_to, only=[t.strip() for t in args.tables.split(",")] if args.tables else None,
                         batch=max(1, args.batch), copy=not args.count_files)
    except MigrationError as e:
        print(f"搬不了：{e}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 只说是哪一步、什么毛病，不把数据本身打出来（里面有密码密文、对话）
        import traceback

        diag = getattr(getattr(e, "orig", None), "diag", None)
        where = [f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in traceback.extract_tb(e.__traceback__)
                 if "site-packages" not in f.filename]
        print(f"搬不了：{type(getattr(e, 'orig', None) or e).__name__}", file=sys.stderr)
        if diag is not None:
            print(f"  表 {diag.table_name}，列 {diag.column_name}，约束 {diag.constraint_name}：{diag.message_primary}", file=sys.stderr)
        elif isinstance(e, OSError):
            print(f"  {e}", file=sys.stderr)
        print("  " + " → ".join(where), file=sys.stderr)
        return 1
    print(report.text())
    if args.report:
        Path(args.report).write_text(json.dumps(report.as_dict(), ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
