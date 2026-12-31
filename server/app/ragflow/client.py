"""接 RAGFlow：``KbGateway`` 的真实现。

照 RAGFlow 的 HTTP 接口说明（docs/references/http_api_reference.md，1.x）写的：
- 资料库      GET/POST ``/api/v1/datasets``
- 传文件      POST ``/api/v1/datasets/{id}/documents``（multipart，字段名 ``file``）
- 解析        POST ``/api/v1/datasets/{id}/chunks``  ``{"document_ids": [...]}``
- 看状态      GET ``/api/v1/datasets/{id}/documents?id={doc}``
- 停用/启用   PATCH ``/api/v1/datasets/{id}/documents/{doc}``  ``{"enabled": 0|1}``
- 删          DELETE ``/api/v1/datasets/{id}/documents``  ``{"ids": [...]}``
- 查          POST ``/api/v1/retrieval``  ``{"question", "dataset_ids", "document_ids", "page_size", "metadata_condition"}``
- 看分块      GET ``/api/v1/datasets/{id}/documents/{doc}/chunks``
- 分块配图    GET ``/api/v1/documents/images/{image_id}``

RAGFlow 的回答一律是 ``{"code": 0, "data": ...}``；HTTP 200 也可能 ``code`` 不是 0，所以两样都看。
出错统一抛 ``RagflowError``（话是给人看的，带上 RAGFlow 自己说的原因）。

权限不在这里管：调用的地方先算出这个人能看的资料库和文件，用 ``dataset_ids`` / ``document_ids`` 限定范围，
拿回来的每条再核一遍（见 ``app/tools/access.py``）。

注意：这份代码只对着自己写的假 RAGFlow（tests/ragflow）跑过，还没连过真的 RAGFlow。
"""
from __future__ import annotations

import json
import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.core.kb_gateway import Chunk, KbDocStatus

log = logging.getLogger("rtqen.ragflow")


class RagflowError(RuntimeError):
    """RAGFlow 那边出错了。``code`` 是它回的业务码（连不上、超时是 None），``status`` 是 HTTP 状态码。"""

    def __init__(self, message: str, *, code: int | None = None, status: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


@dataclass
class RagChunk(Chunk):
    """比地基的 Chunk 多几样 RAGFlow 才有的东西。"""

    # 分块编号 chunk_id、资料库 dataset_id、配图编号 image_id 在地基的 Chunk 上
    # 在原文件里的位置：[[页码, 左, 右, 上, 下], …]（页码从 1 起；没有版面信息的文件是空的）
    positions: list[list[float]] = field(default_factory=list)
    highlight: str | None = None             # 带 <em> 的命中片段
    term_similarity: float | None = None
    vector_similarity: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)   # 文件的元数据（查的时候要了才有）


# 文件处理状态：RAGFlow 的 ingestion_status（新）或 run（旧，也可能是数字）→ 我们的四种
_STATE = {
    "UNSTART": "pending", "0": "pending", "": "pending",
    "CREATED": "running", "SCHEDULED": "running", "RUNNING": "running", "1": "running", "STOPPING": "running",
    "COMPLETED": "done", "DONE": "done", "3": "done",
    "FAILED": "failed", "FAIL": "failed", "4": "failed",
    "STOPPED": "failed", "CANCEL": "failed", "2": "failed",
}


def _first_page(positions: Any) -> int | None:
    for p in positions or []:
        if isinstance(p, (list, tuple)) and p:
            try:
                n = int(float(p[0]))
            except (TypeError, ValueError):
                continue
            if n > 0:
                return n
    return None


def _positions(raw: Any) -> list[list[float]]:
    out: list[list[float]] = []
    for p in raw or []:
        if isinstance(p, (list, tuple)) and len(p) >= 5:
            try:
                out.append([float(x) for x in p[:5]])
            except (TypeError, ValueError):
                continue
    return out


class RagflowGateway:
    """用法：``RagflowGateway(base_url="http://ragflow:9380", api_key="ragflow-xxx")``。

    线程安全（里面是一个共用的 httpx.Client）。``transport`` 给测试用（httpx.MockTransport）。
    """

    def __init__(self, base_url: str, api_key: str, *, timeout: float = 30.0, upload_timeout: float = 300.0,
                 retrieve_timeout: float = 60.0, similarity_threshold: float | None = None,
                 dataset_options: dict[str, Any] | None = None,
                 transport: httpx.BaseTransport | None = None) -> None:
        if not base_url:
            raise RagflowError("没有配 RAGFLOW_URL")
        if not api_key:
            raise RagflowError("没有配 RAGFLOW_API_KEY")
        self.base_url = base_url.rstrip("/")
        self._upload_timeout = upload_timeout
        self._retrieve_timeout = retrieve_timeout
        self._similarity_threshold = similarity_threshold
        # 新建资料库时带上的设置（解析方式、向量模型等）；不给就用 RAGFlow 的默认
        self._dataset_options = dict(dataset_options or {})
        self._client = httpx.Client(
            base_url=self.base_url, transport=transport, trust_env=False,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=httpx.Timeout(timeout, connect=10.0),
        )
        self._lock = threading.Lock()
        self._dataset_by_name: dict[str, str] = {}

    def close(self) -> None:
        self._client.close()

    # ── 一次请求 ──
    def _call(self, method: str, path: str, *, what: str, timeout: float | None = None, **kwargs: Any) -> Any:
        """发一次请求，返回回答里的 ``data``。``what`` 是这件事的中文名，出错时写进话里。"""
        if timeout is not None:
            kwargs["timeout"] = httpx.Timeout(timeout, connect=10.0)
        try:
            resp = self._client.request(method, path, **kwargs)
        except httpx.TimeoutException as e:
            raise RagflowError(f"{what}：知识库（RAGFlow）等了很久没有回应") from e
        except httpx.HTTPError as e:
            raise RagflowError(f"{what}：连不上知识库（RAGFlow，{type(e).__name__}）") from e
        body: Any = None
        try:
            body = resp.json()
        except (json.JSONDecodeError, ValueError):
            body = None
        if resp.status_code in (401, 403) and not isinstance(body, dict):
            raise RagflowError(f"{what}：知识库（RAGFlow）不认我们的密钥", status=resp.status_code)
        if not isinstance(body, dict):
            raise RagflowError(f"{what}：知识库（RAGFlow）回的不是 JSON（HTTP {resp.status_code}）", status=resp.status_code)
        code = body.get("code", 0 if resp.status_code < 400 else resp.status_code)
        if code not in (0, "0") or resp.status_code >= 400:
            msg = str(body.get("message") or body.get("error") or "").strip() or f"HTTP {resp.status_code}"
            if code in (109, 401) or resp.status_code == 401:
                raise RagflowError(f"{what}：知识库（RAGFlow）不认我们的密钥（{msg}）", code=_int(code), status=resp.status_code)
            raise RagflowError(f"{what}：知识库（RAGFlow）说「{msg}」", code=_int(code), status=resp.status_code)
        return body.get("data")

    # ── 资料库 ──
    def list_datasets(self) -> list[dict[str, Any]]:
        """这把密钥能看到的全部资料库：[{id, name, …}]。"""
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            data = self._call("GET", "/api/v1/datasets", what="列资料库", params={"page": page, "page_size": 100})
            rows = [d for d in (data or []) if isinstance(d, dict)]
            out.extend(rows)
            if len(rows) < 100 or page >= 100:
                return out
            page += 1

    def _find_dataset(self, key: str) -> str | None:
        suffix = f"[{key}]"
        return next((str(d["id"]) for d in self.list_datasets()
                     if d.get("id") and str(d.get("name") or "").endswith(suffix)), None)

    def find_dataset(self, key: str) -> str | None:
        """按键找资料库，只找不建（认法和 ``ensure_dataset`` 一样）。每次都去问，不用记着的编号；没有返回 None。"""
        found = self._find_dataset(key)
        with self._lock:
            if found is None:
                self._dataset_by_name.pop(key, None)
            else:
                self._dataset_by_name[key] = found
        return found

    @contextmanager
    def _dataset_in_use(self, dataset_id: str) -> Iterator[None]:
        """往资料库里写东西时套上：RAGFlow 说不行、而这个资料库确实已经不在了（有人在它那边删了），
        就把记着的编号忘掉。错照样往外抛；调用的地方过一会儿重试时，``ensure_dataset`` 会重新找、没有就重建。"""
        try:
            yield
        except RagflowError as e:
            if e.code is not None:                  # 连不上、超时不算：那时候问什么都没用
                self._forget_if_gone(dataset_id)
            raise

    def _forget_if_gone(self, dataset_id: str) -> None:
        with self._lock:
            if dataset_id not in self._dataset_by_name.values():
                return
        try:
            alive = {str(d.get("id")) for d in self.list_datasets()}
        except RagflowError:
            return                                  # 问不到就先留着，下次出错再看
        if dataset_id in alive:
            return
        with self._lock:
            for key in [k for k, v in self._dataset_by_name.items() if v == dataset_id]:
                del self._dataset_by_name[key]
        log.warning("知识库（RAGFlow）里的资料库 %s 已经不在了，下次用到时重新找或重建", dataset_id)

    def ensure_dataset(self, key: str, name: str) -> str:
        """按我们自己的键找资料库，没有就建。

        RAGFlow 的资料库没有「外部键」这种字段，所以把键写进名字里：``<name> [<key>]``，按这个后缀认。
        名字改了（``name`` 变了）不去改 RAGFlow 那边的名字，只要后缀在就还是它。
        """
        suffix = f"[{key}]"
        with self._lock:
            hit = self._dataset_by_name.get(key)
            if hit:
                return hit
            found = self._find_dataset(key)
            if found is not None:
                self._dataset_by_name[key] = found
                return found
            # 名字太长 RAGFlow 不收（128 字）；键要完整留着
            head = (name or key).strip()[: max(1, 120 - len(suffix))]
            payload = {"name": f"{head} {suffix}", **self._dataset_options}
            data = self._call("POST", "/api/v1/datasets", what="建资料库", json=payload)
            if not isinstance(data, dict) or not data.get("id"):
                raise RagflowError("建资料库：知识库（RAGFlow）没给资料库编号")
            self._dataset_by_name[key] = str(data["id"])
            return str(data["id"])

    # ── 文件 ──
    def upload_document(self, dataset_id: str, filename: str, data: bytes, meta: dict[str, Any] | None = None) -> str:
        """传一份文件（还没解析）。``meta`` 有内容的话写成这份文件的元数据（查的时候可以按它筛）。"""
        files = {"file": (filename, data, "application/octet-stream")}
        with self._dataset_in_use(dataset_id):
            rows = self._call("POST", f"/api/v1/datasets/{dataset_id}/documents", what=f"传文件「{filename}」",
                              files=files, timeout=self._upload_timeout)
        doc = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else None
        if not doc or not doc.get("id"):
            raise RagflowError(f"传文件「{filename}」：知识库（RAGFlow）没给文件编号")
        doc_id = str(doc["id"])
        if meta:
            self._call("PATCH", f"/api/v1/datasets/{dataset_id}/documents/{doc_id}", what=f"写文件「{filename}」的元数据",
                       json={"meta_fields": meta})
        return doc_id

    def parse(self, dataset_id: str, doc_ids: list[str]) -> None:
        if not doc_ids:
            return
        with self._dataset_in_use(dataset_id):
            self._call("POST", f"/api/v1/datasets/{dataset_id}/chunks", what="开始解析",
                       json={"document_ids": list(doc_ids)})

    def _document(self, dataset_id: str, doc_id: str) -> dict[str, Any] | None:
        data = self._call("GET", f"/api/v1/datasets/{dataset_id}/documents", what="看文件状态",
                          params={"id": doc_id, "page": 1, "page_size": 1})
        docs = (data or {}).get("docs") if isinstance(data, dict) else None
        for d in docs or []:
            if isinstance(d, dict) and str(d.get("id")) == doc_id:
                return d
        return None

    def status(self, dataset_id: str, doc_id: str) -> KbDocStatus:
        d = self._document(dataset_id, doc_id)
        if d is None:
            raise KeyError(f"资料库 {dataset_id} 里没有这份文件：{doc_id}")
        raw = d.get("ingestion_status")
        if raw in (None, ""):
            raw = d.get("run")
        state = _STATE.get(str(raw if raw is not None else "").strip().upper(), "pending")
        try:
            progress = float(d.get("progress") or 0.0)
        except (TypeError, ValueError):
            progress = 0.0
        if progress < 0:            # 老版本用负数表示失败
            state, progress = "failed", 0.0
        if state == "done":
            progress = 1.0
        chunk_count = d.get("chunk_count")
        if chunk_count is None:
            chunk_count = d.get("chunk_num")
        return KbDocStatus(state=state, progress=max(0.0, min(1.0, progress)),
                           message=str(d.get("progress_msg") or ""), chunk_count=int(chunk_count or 0),
                           enabled=str(d.get("status", "1")).strip() != "0")

    def set_enabled(self, dataset_id: str, doc_id: str, enabled: bool) -> None:
        with self._dataset_in_use(dataset_id):
            self._call("PATCH", f"/api/v1/datasets/{dataset_id}/documents/{doc_id}",
                       what="启用文件" if enabled else "停用文件", json={"enabled": 1 if enabled else 0})

    def delete_document(self, dataset_id: str, doc_id: str) -> None:
        """删掉；本来就没有也不报错。"""
        try:
            self._call("DELETE", f"/api/v1/datasets/{dataset_id}/documents", what="删文件", json={"ids": [doc_id]})
        except RagflowError as e:
            # 已经不在了：再看一眼确实没有，就当删成了
            if e.code is None and e.status is None:
                raise
            try:
                if self._document(dataset_id, doc_id) is None:
                    return
            except RagflowError:
                pass
            raise

    # ── 查 ──
    def retrieve(self, question: str, dataset_ids: list[str], document_ids: list[str] | None = None,
                 top_k: int = 8, *, metadata_condition: dict[str, Any] | None = None,
                 similarity_threshold: float | None = None, highlight: bool = False) -> list[Chunk]:
        """只在给定的资料库（和文件）里找，按相关程度从高到低，最多 ``top_k`` 段。

        ``document_ids``：None = 这些资料库里的文件都行；空列表 = 一份都不行（直接返回空，不去问 RAGFlow——
        RAGFlow 把空列表当成「不限文件」，照传过去就成了越权）。
        ``metadata_condition``：按文件元数据筛，``{"logic": "and", "conditions": [{"name", "comparison_operator", "value"}]}``。
        """
        if not (question or "").strip() or not dataset_ids or top_k <= 0:
            return []
        if document_ids is not None and len(document_ids) == 0:
            return []
        payload: dict[str, Any] = {"question": question, "dataset_ids": list(dataset_ids), "page": 1,
                                   "page_size": int(top_k), "highlight": bool(highlight)}
        if document_ids is not None:
            payload["document_ids"] = list(document_ids)
        if metadata_condition:
            payload["metadata_condition"] = metadata_condition
            payload["include_metadata"] = True
        threshold = similarity_threshold if similarity_threshold is not None else self._similarity_threshold
        if threshold is not None:
            payload["similarity_threshold"] = threshold
        data = self._call("POST", "/api/v1/retrieval", what="查资料", json=payload, timeout=self._retrieve_timeout)
        rows = (data or {}).get("chunks") if isinstance(data, dict) else None
        names = {str(a.get("doc_id")): str(a.get("doc_name") or "")
                 for a in ((data or {}).get("doc_aggs") or []) if isinstance(a, dict)} if isinstance(data, dict) else {}
        chunks = [self._to_chunk(r, names) for r in rows or [] if isinstance(r, dict)]
        chunks.sort(key=lambda c: c.score, reverse=True)
        return chunks[:top_k]

    def list_chunks(self, dataset_id: str, doc_id: str, page: int = 1, page_size: int = 100) -> tuple[list[Chunk], int]:
        """一份文件的分块，按 RAGFlow 给的顺序。返回（这一页的分块, 一共多少块）。停用的分块不给。"""
        data = self._call("GET", f"/api/v1/datasets/{dataset_id}/documents/{doc_id}/chunks", what="读原文",
                          params={"page": page, "page_size": page_size})
        if not isinstance(data, dict):
            return [], 0
        doc = data.get("doc") if isinstance(data.get("doc"), dict) else {}
        name = str(doc.get("name") or "")
        out: list[Chunk] = []
        for r in data.get("chunks") or []:
            if not isinstance(r, dict) or r.get("available") in (False, 0, "0"):
                continue
            r = {"dataset_id": dataset_id, "document_id": doc_id, **r}
            out.append(self._to_chunk(r, {doc_id: name}))
        return out, int(data.get("total") or len(out))

    def image_url(self, image_id: str) -> str:
        """分块配图在 RAGFlow 上的地址（要带密钥才取得到，不能直接给浏览器；用 ``fetch_image`` 代取）。"""
        return f"{self.base_url}/api/v1/documents/images/{image_id}"

    def fetch_image(self, image_id: str) -> tuple[bytes, str]:
        """代取一张分块配图：返回（图片字节, 类型）。"""
        # 编号会拼进地址里，只收 RAGFlow 自己会给的那种（字母数字、-、_），免得被人拿 ../ 拼去别的接口
        if not image_id or not all(ch.isascii() and (ch.isalnum() or ch in "-_") for ch in image_id):
            raise RagflowError("取图片：图片编号不对", status=404)
        try:
            resp = self._client.get(f"/api/v1/documents/images/{image_id}")
        except httpx.HTTPError as e:
            raise RagflowError(f"取图片：连不上知识库（RAGFlow，{type(e).__name__}）") from e
        if resp.status_code != 200:
            raise RagflowError(f"取图片：知识库（RAGFlow）回了 HTTP {resp.status_code}", status=resp.status_code)
        return resp.content, resp.headers.get("content-type", "image/jpeg").split(";", 1)[0]

    def _to_chunk(self, r: dict[str, Any], names: dict[str, str]) -> RagChunk:
        doc_id = str(r.get("document_id") or r.get("doc_id") or "")
        positions = _positions(r.get("positions") or r.get("position_int"))
        image_id = str(r.get("image_id") or r.get("img_id") or "").strip() or None
        dataset_id = r.get("dataset_id") or r.get("kb_id")
        if isinstance(dataset_id, list):
            dataset_id = dataset_id[0] if dataset_id else None
        meta = r.get("document_metadata")
        return RagChunk(
            doc_id=doc_id,
            doc_name=str(r.get("document_keyword") or r.get("docnm_kwd") or r.get("document_name")
                         or names.get(doc_id) or ""),
            text=str(r.get("content") or r.get("content_with_weight") or ""),
            page=_first_page(positions),
            score=_float(r.get("similarity")) or 0.0,
            image_url=self.image_url(image_id) if image_id else None,
            chunk_id=str(r.get("id") or r.get("chunk_id") or ""),
            dataset_id=str(dataset_id) if dataset_id else None,
            positions=positions,
            image_id=image_id,
            highlight=(str(r["highlight"]) if r.get("highlight") else None),
            term_similarity=_float(r.get("term_similarity")),
            vector_similarity=_float(r.get("vector_similarity")),
            metadata=dict(meta) if isinstance(meta, dict) else {},
        )


def _int(v: Any) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _float(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
