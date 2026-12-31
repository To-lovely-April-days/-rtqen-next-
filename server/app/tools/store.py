"""引用编号表存库、读库。

内存里那份（``registry.py``）只是手边的副本，库里的两张表（``models.py``）才作数：

- 每次工具调用 **之前** ``sync``：库里的版本和手上的不一样（后端重启过、上一次调用落在别的进程上）就重读；
  库里记的轮数变了（用户又发了一句）就把「这一轮」的记录清掉。
- 每次工具调用 **之后** ``save``：只把这次新编的依据、文档代号写进去，版本加一。

管不到的一种情况：同一条对话的两个工具调用 **同时** 落在两个进程上，各自从同一个号往下编，编号会撞。
一个进程里不会（有锁）；开多个进程时要靠前面的转发把同一个人固定到同一个进程。
"""
from __future__ import annotations

import logging
from dataclasses import asdict

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.db import Base, get_engine, session_scope, utcnow
from app.tools.models import ToolConv, ToolConvItem, ToolMadeFile
from app.tools.registry import MAX_EVIDENCE, Conversation

log = logging.getLogger("rtqen.tools")

TABLES = [ToolConv.__table__, ToolConvItem.__table__, ToolMadeFile.__table__]


def create_tables() -> None:
    """建工具这块的表（已经有就不动）。启动时 ``server.mount`` 调。"""
    Base.metadata.create_all(get_engine(), tables=TABLES)


def sync(db: Session, conv: Conversation) -> None:
    """工具调用之前：让内存里的这份跟上库里的。"""
    row = db.execute(select(ToolConv.version, ToolConv.turn_no, ToolConv.next_n, ToolConv.card_seq)
                     .where(ToolConv.key == conv.session_id)).first()
    with conv.lock:
        if row is None:
            if conv.version != 0:      # 库里的没了（被删过）而内存里还有：当成都还没存
                conv.version = 0
                conv.mark_all_dirty()
            return
        version, turn_no, next_n, card_seq = row
        if turn_no != conv.turn_no:    # 用户又发了一句（可能是别的进程收到的）
            conv.begin_turn()
            conv.turn_no = turn_no
        if version == conv.version:
            return
        items = db.execute(select(ToolConvItem.kind, ToolConvItem.n, ToolConvItem.ekey, ToolConvItem.data)
                           .where(ToolConvItem.conv_key == conv.session_id, ToolConvItem.kind == "d")).all()
        items += db.execute(select(ToolConvItem.kind, ToolConvItem.n, ToolConvItem.ekey, ToolConvItem.data)
                            .where(ToolConvItem.conv_key == conv.session_id, ToolConvItem.kind == "e")
                            .order_by(ToolConvItem.n.desc()).limit(MAX_EVIDENCE)).all()
        evidence, keys, refs = [], {}, []
        for kind, n, ekey, data in items:
            if kind == "d":
                refs.append(data)
            else:
                evidence.append(data)
                if ekey:
                    keys[ekey] = n
        conv.restore({"evidence": evidence, "keys": keys, "docRefs": refs, "nextN": next_n, "cardSeq": card_seq},
                     dirty=False)
        conv.version = version


def save(db: Session, conv: Conversation) -> None:
    """工具调用之后：把新编的写进库并提交。没有新的就什么都不做。"""
    with conv.lock:
        if not (conv.dirty_evidence or conv.dirty_refs or conv.dirty_card):
            return
        key_of = {n: k for k, n in conv.keys.items()}
        new_e = [(n, key_of.get(n), asdict(conv.evidence[n])) for n in sorted(conv.dirty_evidence) if n in conv.evidence]
        new_d = [(r, asdict(conv.ref_docs[r])) for r in sorted(conv.dirty_refs) if r in conv.ref_docs]
        next_n, card_seq, turn_no, had = conv.next_n, conv.card_seq, conv.turn_no, conv.version
        dirty_e, dirty_d = set(conv.dirty_evidence), set(conv.dirty_refs)

    row = db.get(ToolConv, conv.session_id)
    if row is None:
        row = ToolConv(key=conv.session_id, next_n=1, card_seq=0, turn_no=turn_no, version=0)
        db.add(row)
        try:
            db.flush()
        except IntegrityError:         # 别的进程刚好也在建这一行
            db.rollback()
            row = db.get(ToolConv, conv.session_id)
            if row is None:
                raise
    clean = row.version == had         # 中间没有别的进程存过
    for n, ekey, data in new_e:
        db.merge(ToolConvItem(conv_key=conv.session_id, kind="e", code=str(n), n=n, ekey=ekey, data=data))
    for ref, data in new_d:
        db.merge(ToolConvItem(conv_key=conv.session_id, kind="d", code=ref, n=None, ekey=None, data=data))
    row.next_n = max(row.next_n or 1, next_n)
    row.card_seq = max(row.card_seq or 0, card_seq)
    row.version = (row.version or 0) + 1
    row.updated_at = utcnow()
    version = row.version
    db.commit()

    with conv.lock:
        conv.dirty_evidence -= dirty_e
        conv.dirty_refs -= dirty_d
        conv.dirty_card = conv.card_seq != card_seq
        # 中间别的进程存过：手上这份不全，下次调用前重读
        conv.version = version if clean else -1


def bump_turn(key: str) -> None:
    """新的一轮：库里的轮数加一（这条对话还没用过工具就没有这一行，不用记）。"""
    with session_scope() as db:
        db.execute(update(ToolConv).where(ToolConv.key == key).values(turn_no=ToolConv.turn_no + 1))


def forget(key: str) -> None:
    """对话删了：库里的编号表一起删。"""
    with session_scope() as db:
        db.execute(delete(ToolConvItem).where(ToolConvItem.conv_key == key))
        db.execute(delete(ToolConv).where(ToolConv.key == key))
