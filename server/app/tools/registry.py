"""每条对话一份的引用编号表（老系统 AssistantService 里的 Run）。

一条对话里，同一段依据不管被查到几次，编号 [n] 都是同一个；文档代号（D1、D2…）也一样。
按「人 + 会话编号」存（会话编号在身份令牌里带着）：键一律用 ``conversation_key(人, 会话编号)`` 拼，
下面按键找的几个方法（``begin_turn`` / ``drop`` / ``peek`` / ``snapshot`` / ``restore``）
既可以给拼好的键，也可以给（人, 会话编号）两样。

内存里这份只是手边的副本：每次工具调用前后，``app/tools/store.py`` 把它和库里的两张表对一遍
（``tool_conv`` / ``tool_conv_item``），所以后端重启、开多个进程，编号和文档代号都接得上。

另外还记两样「这一轮回答里」的东西（卡片画过没有、同样的查询查过几次）。一轮从用户发话开始：
对话那块每次把用户的话交给 goose 之前调 ``registry.begin_turn(人, 会话编号)``
（``app/modules/chat/service.py`` 里已经在调）；没人调的话，隔 ``TURN_IDLE_SECONDS`` 没有工具调用也当成新的一轮。
"""
from __future__ import annotations

import dataclasses
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

MAX_CONVERSATIONS = 2000        # 内存里最多留多少条对话的编号表（最久没用的先丢）
MAX_EVIDENCE = 3000             # 一条对话最多记多少条依据
TURN_IDLE_SECONDS = 600         # 这么久没有工具调用，就当上一轮回答已经结束
MAX_SAME_CALLS = 2              # 一轮里同样参数的只读查询最多真查几次

log = logging.getLogger("rtqen.tools")


def conversation_key(user_id: Any, session_id: Any) -> str:
    """引用编号表的键：「人:会话编号」。会话编号在两个人之间可能会重，所以带上人。"""
    return f"{user_id}:{session_id}"


def _key(key_or_user: Any, session_id: Any = None) -> str:
    """给一样就是拼好的键，给两样就是（人, 会话编号）。"""
    if session_id is None:
        return str(key_or_user or "")
    return conversation_key(key_or_user, session_id)


def _only_fields(cls: type, data: dict[str, Any]) -> dict[str, Any]:
    """存的时候和现在的字段可能差一两个（升级过）：只拿现在认的。"""
    names = {f.name for f in dataclasses.fields(cls)}
    return {k: v for k, v in data.items() if k in names}


@dataclass
class Evidence:
    """一份依据（可被回答引用的最小单位）。字段照老系统 EvidenceItem；``to_card`` 给出界面认的样子。"""

    n: int
    kind: str                       # doc | ledger | attachment | price | web | reg | mcp
    title: str
    text: str
    doc_id: str | None = None       # 我们自己的文件编号（资料那块给）；没有就是知识库那边的编号
    chunk_id: int | None = None     # 老库的分块编号；知识库换成 RAGFlow 后没有，放 chunk_key
    chunk_key: str | None = None    # 知识库那边的分块编号
    section: str | None = None
    page_no: int | None = None
    doc_category: str | None = None
    file_name: str | None = None
    project_no: str | None = None
    classification: str | None = None
    score: float | None = None
    doc_ref: str | None = None      # 给模型用的短文档代号（D1、D2…）
    url: str | None = None
    price_id: int | None = None
    image_url: str | None = None
    kb_doc_id: str | None = None    # 知识库那边的文件编号（打开原文时用，不给界面）
    dataset_id: str | None = None   # 知识库那边的资料库编号（不给界面）

    def to_card(self) -> dict[str, Any]:
        return {
            "n": self.n, "kind": self.kind, "title": self.title, "text": self.text,
            "docId": self.doc_id, "chunkId": self.chunk_id, "chunkKey": self.chunk_key,
            "section": self.section, "pageNo": self.page_no, "docCategory": self.doc_category,
            "fileName": self.file_name, "projectNo": self.project_no, "classification": self.classification,
            "score": self.score, "docRef": self.doc_ref, "url": self.url, "priceId": self.price_id,
            "imageUrl": self.image_url, "highlights": [],
        }


@dataclass
class DocRef:
    """文档代号指的是哪份文件。"""

    ref: str                 # D1
    kb_doc_id: str           # 知识库那边的文件编号
    dataset_id: str | None
    title: str
    doc_id: str | None = None   # 我们自己的文件编号


@dataclass
class TurnState:
    """这一轮回答里的东西：防止一张卡画了又画、同一个查询查了又查。"""

    block_seen: set[str] = field(default_factory=set)
    block_draws: dict[str, int] = field(default_factory=dict)
    block_last: dict[str, dict[str, Any]] = field(default_factory=dict)   # {draft, flagged, title_key}
    block_sigs: dict[str, set[str]] = field(default_factory=dict)
    block_fixes: dict[str, int] = field(default_factory=dict)
    block_issues: dict[str, int] = field(default_factory=dict)
    same_calls: dict[str, int] = field(default_factory=dict)
    computed: list[float] = field(default_factory=list)    # 系统算出来的数（以后核对回答里的数字用）
    searches: list[str] = field(default_factory=list)
    # 各工具自己在这一轮里要记的东西（跑过哪些代码、做了几版文件、出了几轮图……），键由工具自己定
    memo: dict[str, Any] = field(default_factory=dict)


class Conversation:
    """一条对话的编号表。改它之前先拿 ``lock``（同一条对话可能同时来两个工具调用）。"""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.lock = threading.RLock()
        self.evidence: dict[int, Evidence] = {}
        self.keys: dict[str, int] = {}
        self.doc_refs: dict[str, DocRef] = {}        # 知识库文件编号 → 代号
        self.ref_docs: dict[str, DocRef] = {}        # 代号 → 文件
        self.next_n = 1
        self.turn = TurnState()
        self.touched = time.monotonic()
        self.card_seq = 0
        # 这条对话里跨轮要记、但不用存库的东西（浏览器开着哪个标签、等用户确认的那一步……）。后端重启就没了
        self.memo: dict[str, Any] = {}
        # 和库里那份对账用（app/tools/store.py）
        self.version = 0                      # 手上这份是库里的第几版；0 = 库里还没有
        self.turn_no = 0                      # 库里记的第几轮（别的进程开了新的一轮，这边靠它知道）
        self.dirty_evidence: set[int] = set() # 还没存进库的依据编号
        self.dirty_refs: set[str] = set()     # 还没存进库的文档代号
        self.dirty_card = False               # 卡片编到几号变了，还没存

    # ── 编号 ──
    def add(self, key: str, make: Callable[[int], Evidence]) -> Evidence:
        """同一个 key 再来还是原来那条、原来的编号；新的才往下编。"""
        with self.lock:
            n = self.keys.get(key)
            if n is not None:
                return self.evidence[n]
            item = make(self.next_n)
            item.n = self.next_n
            self.next_n += 1
            self.evidence[item.n] = item
            self.keys[key] = item.n
            self.dirty_evidence.add(item.n)
            if len(self.evidence) > MAX_EVIDENCE:      # 太多了：丢掉最早的原文，编号不回收
                oldest = min(self.evidence)
                dropped = self.evidence.pop(oldest)
                self.keys = {k: v for k, v in self.keys.items() if v != dropped.n}
            return item

    def get(self, n: int) -> Evidence | None:
        with self.lock:
            return self.evidence.get(n)

    def ref_of(self, kb_doc_id: str, *, dataset_id: str | None = None, title: str = "",
               doc_id: str | None = None) -> str:
        """这份文件的短代号（D1、D2…），第一次见到时编。"""
        with self.lock:
            hit = self.doc_refs.get(kb_doc_id)
            if hit is not None:
                before = (hit.dataset_id, hit.title, hit.doc_id)
                if dataset_id and not hit.dataset_id:
                    hit.dataset_id = dataset_id
                if title and not hit.title:
                    hit.title = title
                if doc_id and not hit.doc_id:
                    hit.doc_id = doc_id
                if before != (hit.dataset_id, hit.title, hit.doc_id):
                    self.dirty_refs.add(hit.ref)
                return hit.ref
            ref = DocRef(f"D{len(self.doc_refs) + 1}", kb_doc_id, dataset_id, title, doc_id)
            self.doc_refs[kb_doc_id] = ref
            self.ref_docs[ref.ref] = ref
            self.dirty_refs.add(ref.ref)
            return ref.ref

    def doc_of(self, ref: str) -> DocRef | None:
        with self.lock:
            return self.ref_docs.get((ref or "").strip().upper())

    def next_card_id(self) -> str:
        with self.lock:
            self.card_seq += 1
            self.dirty_card = True
            return f"card-{self.card_seq}"

    # ── 一轮 ──
    def begin_turn(self) -> None:
        with self.lock:
            self.turn = TurnState()

    def touch(self) -> None:
        with self.lock:
            now = time.monotonic()
            if now - self.touched > TURN_IDLE_SECONDS:
                self.turn = TurnState()
            self.touched = now

    # ── 存取 ──
    def snapshot(self) -> dict[str, Any]:
        """能存成 JSON 的样子（老系统的 RunState）。"""
        with self.lock:
            return {
                "evidence": [asdict(e) for _, e in sorted(self.evidence.items())],
                "keys": dict(self.keys),
                "docRefs": [asdict(r) for r in self.ref_docs.values()],
                "nextN": self.next_n,
                "cardSeq": self.card_seq,
            }

    def restore(self, state: dict[str, Any], *, dirty: bool = True) -> None:
        """换成 ``state`` 里的内容。``dirty``：这些内容库里还没有（下次存的时候整份写进去）；
        从库里读出来的传 False。"""
        with self.lock:
            self.evidence = {int(e["n"]): Evidence(**_only_fields(Evidence, e)) for e in state.get("evidence", [])}
            self.keys = {str(k): int(v) for k, v in (state.get("keys") or {}).items() if int(v) in self.evidence}
            self.doc_refs, self.ref_docs = {}, {}
            for r in state.get("docRefs", []):
                ref = DocRef(**_only_fields(DocRef, r))
                self.doc_refs[ref.kb_doc_id] = ref
                self.ref_docs[ref.ref] = ref
            self.next_n = max(int(state.get("nextN") or 1), max(self.evidence, default=0) + 1)
            self.card_seq = int(state.get("cardSeq") or 0)
            if dirty:
                self.mark_all_dirty()
            else:
                self.dirty_evidence, self.dirty_refs, self.dirty_card = set(), set(), False

    def mark_all_dirty(self) -> None:
        """手上的东西库里都没有：下次整份存。"""
        with self.lock:
            self.dirty_evidence = set(self.evidence)
            self.dirty_refs = set(self.ref_docs)
            self.dirty_card = self.card_seq > 0


class Registry:
    """``persist=True``：新的一轮、删对话这两件事同时记进库（见 ``app/tools/store.py``），别的进程也看得到。"""

    def __init__(self, max_conversations: int = MAX_CONVERSATIONS, *, persist: bool = False) -> None:
        self._lock = threading.Lock()
        self._items: OrderedDict[str, Conversation] = OrderedDict()
        self._max = max_conversations
        self._persist = persist

    def get(self, key_or_user: Any, session_id: Any = None) -> Conversation:
        """这条对话的编号表，没有就新建。"""
        key = _key(key_or_user, session_id)
        with self._lock:
            conv = self._items.get(key)
            if conv is None:
                conv = Conversation(key)
                self._items[key] = conv
                while len(self._items) > self._max:
                    self._items.popitem(last=False)
            else:
                self._items.move_to_end(key)
        conv.touch()
        return conv

    def peek(self, key_or_user: Any, session_id: Any = None) -> Conversation | None:
        with self._lock:
            return self._items.get(_key(key_or_user, session_id))

    def begin_turn(self, key_or_user: Any, session_id: Any = None) -> None:
        """用户发了新的一句：清掉「这一轮」的记录（编号不动）。

        给 ``begin_turn(人, 会话编号)``，或者给 ``conversation_key`` 拼好的键。只给一个光的会话编号是找不到的。"""
        key = _key(key_or_user, session_id)
        conv = self.peek(key)
        if conv is not None:
            conv.begin_turn()
        if self._persist:
            # 记进库：这条对话的工具调用要是落在别的进程上，那边也知道是新的一轮了
            try:
                from app.tools import store
                store.bump_turn(key)
            except Exception:  # noqa: BLE001 记不上不耽误这一问（本进程已经清了，别的进程还有「隔很久」那条规矩）
                log.exception("新的一轮没能记进库：%s", key)

    def drop(self, key_or_user: Any, session_id: Any = None) -> None:
        """对话删了：内存里和库里的编号表都丢掉。"""
        key = _key(key_or_user, session_id)
        with self._lock:
            self._items.pop(key, None)
        if self._persist:
            try:
                from app.tools import store
                store.forget(key)
            except Exception:  # noqa: BLE001
                log.exception("编号表没能从库里删掉：%s", key)

    def snapshot(self, key_or_user: Any, session_id: Any = None) -> dict[str, Any] | None:
        conv = self.peek(key_or_user, session_id)
        return conv.snapshot() if conv is not None else None

    def restore(self, key: Any, state: dict[str, Any]) -> Conversation:
        conv = self.get(key)
        conv.restore(state)
        return conv

    def clear(self) -> None:
        """只清内存（库里的不动）。"""
        with self._lock:
            self._items.clear()


registry = Registry(persist=True)
