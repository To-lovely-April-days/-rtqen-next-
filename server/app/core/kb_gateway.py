"""知识库的抽象（KbGateway）和一个内存里的假实现。

业务代码只认 ``KbGateway``：``kb: KbGateway = Depends(get_kb_gateway)``。
没配 ``RAGFLOW_URL`` 时拿到的是假的（测试、本机开发）；配了就用 ``app.ragflow.client.RagflowGateway``
（用 ``RagflowGateway(base_url=..., api_key=...)`` 建）。

权限不在这里管：调用的地方先算出这个人能看的资料库和文件，再用 ``dataset_ids`` / ``document_ids`` 限定范围，
拿回来的每条再核一遍。
"""
from __future__ import annotations

import re
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from app.core.config import settings


@dataclass
class Chunk:
    """查出来的一段。"""

    doc_id: str
    doc_name: str
    text: str
    page: int | None = None
    score: float = 0.0
    image_url: str | None = None


@dataclass
class KbDocStatus:
    """一份文件在知识库里处理到哪了。state：pending（没开始）/ running / done / failed。"""

    state: str = "pending"
    progress: float = 0.0
    message: str = ""
    chunk_count: int = 0
    enabled: bool = True


@runtime_checkable
class KbGateway(Protocol):
    def ensure_dataset(self, key: str, name: str) -> str:
        """按我们自己的键找资料库，没有就建；返回知识库那边的编号。"""

    def upload_document(self, dataset_id: str, filename: str, data: bytes, meta: dict[str, Any] | None = None) -> str:
        """传一份文件进去（还没解析）；返回知识库那边的文件编号。"""

    def parse(self, dataset_id: str, doc_ids: list[str]) -> None:
        """让这些文件开始解析。"""

    def status(self, dataset_id: str, doc_id: str) -> KbDocStatus:
        """这份文件处理到哪了。"""

    def set_enabled(self, dataset_id: str, doc_id: str, enabled: bool) -> None:
        """停用的文件查不到（撤回、等审核时用）。"""

    def delete_document(self, dataset_id: str, doc_id: str) -> None:
        """删掉；本来就没有也不报错。"""

    def retrieve(self, question: str, dataset_ids: list[str], document_ids: list[str] | None = None,
                 top_k: int = 8) -> list[Chunk]:
        """只在给定的资料库（和文件）里找，按相关程度从高到低。"""


# ── 假实现 ───────────────────────────────────────────────

@dataclass
class _FakeDoc:
    id: str
    dataset_id: str
    filename: str
    data: bytes
    meta: dict[str, Any]
    enabled: bool = True
    state: str = "pending"
    chunks: list[tuple[int | None, str]] = field(default_factory=list)


def _terms(question: str) -> list[str]:
    """把问题拆成要找的词：按空白和标点分；连着的汉字再拆成两个字一组。"""
    out: list[str] = []
    for part in re.split(r"[\s,.;:!?，。；：！？、（）()\[\]【】\"'“”]+", question.lower()):
        if not part:
            continue
        out.append(part)
        for run in re.findall(r"[\u4e00-\u9fff]{3,}", part):
            out.extend(run[i:i + 2] for i in range(len(run) - 1))
    seen: set[str] = set()
    return [t for t in out if not (t in seen or seen.add(t))]


class InMemoryKbGateway:
    """内存里的假知识库：文件按 UTF-8 文字读，按空行切段，查的时候数问题里的词有几个出现在段里。

    测试里可以直接看 ``datasets``、``docs``，也可以用 ``add_text`` 一步放进一份解析好的文件。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.datasets: dict[str, dict[str, str]] = {}   # dataset_id -> {key, name}
        self.docs: dict[str, _FakeDoc] = {}

    def reset(self) -> None:
        with self._lock:
            self.datasets.clear()
            self.docs.clear()

    def ensure_dataset(self, key: str, name: str) -> str:
        with self._lock:
            for ds_id, ds in self.datasets.items():
                if ds["key"] == key:
                    ds["name"] = name
                    return ds_id
            ds_id = "ds-" + uuid.uuid4().hex[:12]
            self.datasets[ds_id] = {"key": key, "name": name}
            return ds_id

    def _need_dataset(self, dataset_id: str) -> None:
        if dataset_id not in self.datasets:
            raise KeyError(f"没有这个资料库：{dataset_id}")

    def _need_doc(self, dataset_id: str, doc_id: str) -> _FakeDoc:
        doc = self.docs.get(doc_id)
        if doc is None or doc.dataset_id != dataset_id:
            raise KeyError(f"资料库 {dataset_id} 里没有这份文件：{doc_id}")
        return doc

    def upload_document(self, dataset_id: str, filename: str, data: bytes, meta: dict[str, Any] | None = None) -> str:
        with self._lock:
            self._need_dataset(dataset_id)
            doc_id = "doc-" + uuid.uuid4().hex[:12]
            self.docs[doc_id] = _FakeDoc(doc_id, dataset_id, filename, bytes(data), dict(meta or {}))
            return doc_id

    def parse(self, dataset_id: str, doc_ids: list[str]) -> None:
        with self._lock:
            for doc_id in doc_ids:
                doc = self._need_doc(dataset_id, doc_id)
                text = doc.data.decode("utf-8", errors="ignore").replace("\0", "")
                # 换页符（\f）当分页；页里按空行分段
                chunks: list[tuple[int | None, str]] = []
                pages = text.split("\f")
                for n, page in enumerate(pages, start=1):
                    for para in re.split(r"\n\s*\n", page):
                        if para.strip():
                            chunks.append((n if len(pages) > 1 else None, para.strip()))
                doc.chunks = chunks
                doc.state = "done"

    def status(self, dataset_id: str, doc_id: str) -> KbDocStatus:
        with self._lock:
            doc = self._need_doc(dataset_id, doc_id)
            return KbDocStatus(state=doc.state, progress=1.0 if doc.state == "done" else 0.0,
                               chunk_count=len(doc.chunks), enabled=doc.enabled)

    def set_enabled(self, dataset_id: str, doc_id: str, enabled: bool) -> None:
        with self._lock:
            self._need_doc(dataset_id, doc_id).enabled = enabled

    def delete_document(self, dataset_id: str, doc_id: str) -> None:
        with self._lock:
            doc = self.docs.get(doc_id)
            if doc is not None and doc.dataset_id == dataset_id:
                del self.docs[doc_id]

    def retrieve(self, question: str, dataset_ids: list[str], document_ids: list[str] | None = None,
                 top_k: int = 8) -> list[Chunk]:
        terms = _terms(question or "")
        if not terms or not dataset_ids:
            return []
        allowed_ds = set(dataset_ids)
        allowed_docs = None if document_ids is None else set(document_ids)
        hits: list[Chunk] = []
        with self._lock:
            for doc in self.docs.values():
                if doc.dataset_id not in allowed_ds or not doc.enabled or doc.state != "done":
                    continue
                if allowed_docs is not None and doc.id not in allowed_docs:
                    continue
                for page, text in doc.chunks:
                    low = text.lower()
                    matched = sum(1 for t in terms if t in low)
                    if matched:
                        hits.append(Chunk(doc_id=doc.id, doc_name=doc.filename, text=text, page=page,
                                          score=round(matched / len(terms), 4)))
        hits.sort(key=lambda c: c.score, reverse=True)
        return hits[:max(0, top_k)]

    # 测试方便用
    def add_text(self, dataset_id: str, filename: str, text: str, meta: dict[str, Any] | None = None) -> str:
        """放进一份文字并当场解析好，返回文件编号。"""
        doc_id = self.upload_document(dataset_id, filename, text.encode("utf-8"), meta)
        self.parse(dataset_id, [doc_id])
        return doc_id


_fake = InMemoryKbGateway()
_real: KbGateway | None = None


def fake_kb() -> InMemoryKbGateway:
    """进程里那一个假知识库（测试里拿它放资料、看状态）。"""
    return _fake


def get_kb_gateway() -> KbGateway:
    """FastAPI 依赖，也可以直接调。配了 RAGFLOW_URL 用真的，没配用假的。"""
    global _real
    if not settings.ragflow_url:
        return _fake
    if _real is None:
        from app.ragflow.client import RagflowGateway  # 配了才引，没写好之前不影响别的

        _real = RagflowGateway(base_url=settings.ragflow_url, api_key=settings.ragflow_api_key)
    return _real
