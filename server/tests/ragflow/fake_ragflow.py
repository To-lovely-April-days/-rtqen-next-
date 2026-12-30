"""一个假的 RAGFlow：照它的接口说明（docs/references/http_api_reference.md）回同样形状的 JSON。

只为测 ``RagflowGateway`` 发出去的请求对不对、回来的东西认不认得；不是真的 RAGFlow，查找就是数词。
用法：``transport = httpx.MockTransport(FakeRagflow(api_key="k"))``。``fake.requests`` 里记着收到的每个请求。
"""
from __future__ import annotations

import json
import re
import uuid
from typing import Any

import httpx


def _ok(data: Any = None, **more: Any) -> httpx.Response:
    body: dict[str, Any] = {"code": 0}
    if data is not None:
        body["data"] = data
    body.update(more)
    return httpx.Response(200, json=body)


def _fail(code: int, message: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json={"code": code, "message": message})


class FakeRagflow:
    def __init__(self, api_key: str = "ragflow-test-key") -> None:
        self.api_key = api_key
        self.datasets: dict[str, dict[str, Any]] = {}
        self.docs: dict[str, dict[str, Any]] = {}
        self.chunks: dict[str, list[dict[str, Any]]] = {}      # doc_id -> chunks
        self.images: dict[str, bytes] = {}
        self.requests: list[dict[str, Any]] = []
        self.legacy_status = False       # 老版本：文件状态放在 run 里（数字），没有 ingestion_status

    # ── 入口 ──
    def __call__(self, request: httpx.Request) -> httpx.Response:
        body: Any = None
        ctype = request.headers.get("content-type", "")
        if ctype.startswith("application/json") and request.content:
            body = json.loads(request.content)
        self.requests.append({"method": request.method, "path": request.url.path, "query": dict(request.url.params),
                              "json": body, "content_type": ctype, "raw": request.content})
        if request.headers.get("authorization") != f"Bearer {self.api_key}":
            return _fail(109, "Authentication error: API key is invalid!", status=401)
        path, method = request.url.path, request.method
        q = request.url.params

        if path == "/api/v1/datasets":
            if method == "GET":
                return self._list_datasets(q)
            if method == "POST":
                return self._create_dataset(body or {})
        if path == "/api/v1/retrieval" and method == "POST":
            return self._retrieval(body or {})
        m = re.fullmatch(r"/api/v1/documents/images/([^/]+)", path)
        if m and method == "GET":
            data = self.images.get(m.group(1))
            return httpx.Response(200, content=data, headers={"content-type": "image/png"}) if data else httpx.Response(404)
        m = re.fullmatch(r"/api/v1/datasets/([^/]+)/documents", path)
        if m:
            ds = m.group(1)
            if ds not in self.datasets:
                return _fail(102, f"You don't own the dataset {ds}.")
            if method == "POST":
                return self._upload(ds, request)
            if method == "GET":
                return self._list_documents(ds, q)
            if method == "DELETE":
                return self._delete_documents(ds, body or {})
        m = re.fullmatch(r"/api/v1/datasets/([^/]+)/documents/([^/]+)", path)
        if m and method == "PATCH":
            return self._update_document(m.group(1), m.group(2), body or {})
        m = re.fullmatch(r"/api/v1/datasets/([^/]+)/chunks", path)
        if m and method == "POST":
            return self._parse(m.group(1), body or {})
        m = re.fullmatch(r"/api/v1/datasets/([^/]+)/documents/([^/]+)/chunks", path)
        if m and method == "GET":
            return self._list_chunks(m.group(1), m.group(2), q)
        return httpx.Response(404, json={"code": 404, "message": "Not Found"})

    # ── 资料库 ──
    def _list_datasets(self, q: httpx.QueryParams) -> httpx.Response:
        rows = sorted(self.datasets.values(), key=lambda d: d["create_time"])
        page, size = int(q.get("page", 1)), int(q.get("page_size", 30))
        return _ok(rows[(page - 1) * size: page * size], total=len(rows))

    def _create_dataset(self, body: dict[str, Any]) -> httpx.Response:
        name = str(body.get("name") or "")
        if not name:
            return _fail(101, "Field: <name> - Message: <String should have at least 1 character> - Value: <>")
        if len(name) > 128:
            return _fail(101, "Field: <name> - Message: <String should have at most 128 characters>")
        if any(d["name"] == name for d in self.datasets.values()):
            return _fail(103, f"Dataset name '{name}' already exists")
        ds_id = uuid.uuid4().hex
        self.datasets[ds_id] = {"id": ds_id, "name": name, "chunk_count": 0, "document_count": 0,
                                "create_time": len(self.datasets), "parser_id": body.get("parser_id", "general"),
                                "permission": "me", "similarity_threshold": 0.2, "language": body.get("language", "English")}
        return _ok(self.datasets[ds_id])

    # ── 文件 ──
    def _upload(self, ds: str, request: httpx.Request) -> httpx.Response:
        ctype = request.headers.get("content-type", "")
        if not ctype.startswith("multipart/form-data"):
            return _fail(101, "No file part!")
        boundary = ctype.split("boundary=", 1)[1].encode()
        out = []
        for part in request.content.split(b"--" + boundary):
            head, _, data = part.partition(b"\r\n\r\n")
            m = re.search(rb'name="file"; filename="([^"]*)"', head)
            if not m:
                continue
            name = m.group(1).decode("utf-8")
            data = data[:-2] if data.endswith(b"\r\n") else data
            doc_id = uuid.uuid4().hex
            self.docs[doc_id] = {"id": doc_id, "dataset_id": ds, "name": name, "location": name, "size": len(data),
                                 "type": "doc", "status": "1", "ingestion_status": "UNSTART", "progress": 0.0,
                                 "progress_msg": "", "chunk_count": 0, "meta_fields": {}, "_data": data}
            out.append({"id": doc_id, "dataset_id": ds, "name": name, "location": name, "size": len(data),
                        "type": "doc", "run": "UNSTART", "chunk_method": "naive", "thumbnail": ""})
        return _ok(out) if out else _fail(101, "No file part!")

    def _public(self, d: dict[str, Any]) -> dict[str, Any]:
        row = {k: v for k, v in d.items() if not k.startswith("_")}
        if self.legacy_status:
            status = row.pop("ingestion_status")
            row["run"] = {"UNSTART": "0", "RUNNING": "1", "COMPLETED": "3", "FAILED": "4", "STOPPED": "2"}[status]
            row["chunk_num"] = row.pop("chunk_count")
        return row

    def _list_documents(self, ds: str, q: httpx.QueryParams) -> httpx.Response:
        rows = [d for d in self.docs.values() if d["dataset_id"] == ds]
        if q.get("id"):
            rows = [d for d in rows if d["id"] == q["id"]]
        return _ok({"docs": [self._public(d) for d in rows], "total": len(rows), "has_active_tasks": False})

    def _update_document(self, ds: str, doc_id: str, body: dict[str, Any]) -> httpx.Response:
        d = self.docs.get(doc_id)
        if d is None or d["dataset_id"] != ds:
            return _fail(102, "The dataset doesn't own the document.")
        if "enabled" in body:
            if body["enabled"] not in (0, 1):
                return _fail(101, "`enabled` must be 0 or 1")
            d["status"] = str(body["enabled"])
        if "meta_fields" in body:
            if not isinstance(body["meta_fields"], dict):
                return _fail(101, "meta_fields must be a dictionary")
            d["meta_fields"] = body["meta_fields"]
        if "name" in body:
            d["name"] = body["name"]
        return _ok(self._public(d))

    def _delete_documents(self, ds: str, body: dict[str, Any]) -> httpx.Response:
        ids = body.get("ids") or []
        missing = [i for i in ids if i not in self.docs or self.docs[i]["dataset_id"] != ds]
        if missing:
            return _fail(102, f"Documents not found: {missing}")
        for i in ids:
            self.docs.pop(i)
            self.chunks.pop(i, None)
        return _ok()

    def _parse(self, ds: str, body: dict[str, Any]) -> httpx.Response:
        ids = body.get("document_ids")
        if not ids:
            return _fail(102, "`document_ids` is required")
        for i in ids:
            d = self.docs.get(i)
            if d is None or d["dataset_id"] != ds:
                return _fail(102, f"Document not found: {i}")
        for i in ids:
            self.finish_parsing(i)
        return _ok()

    def finish_parsing(self, doc_id: str, state: str = "COMPLETED") -> None:
        """解析完：换页符分页，空行分块；每块带上位置 [页, 左, 右, 上, 下]。"""
        d = self.docs[doc_id]
        d["ingestion_status"] = state
        if state != "COMPLETED":
            d["progress"], d["progress_msg"] = (0.4, "Parsing…") if state == "RUNNING" else (0.0, "解析失败：文件打不开")
            return
        text = d["_data"].decode("utf-8", errors="ignore")
        chunks = []
        for page_no, page in enumerate(text.split("\f"), start=1):
            for i, para in enumerate(p.strip() for p in re.split(r"\n\s*\n", page) if p.strip()):
                chunks.append({"id": uuid.uuid4().hex, "content": para, "document_id": doc_id, "docnm_kwd": d["name"],
                               "available": True, "image_id": "", "important_keywords": [], "tag_kwd": [],
                               "positions": [[page_no, 50, 500, 80 + 40 * i, 110 + 40 * i]]})
        self.chunks[doc_id] = chunks
        d["chunk_count"], d["progress"], d["progress_msg"] = len(chunks), 1.0, "Done"

    def _list_chunks(self, ds: str, doc_id: str, q: httpx.QueryParams) -> httpx.Response:
        d = self.docs.get(doc_id)
        if d is None or d["dataset_id"] != ds:
            return _fail(102, f"you don't own the document {doc_id}")
        rows = self.chunks.get(doc_id, [])
        page, size = int(q.get("page", 1)), int(q.get("page_size", 30))
        return _ok({"chunks": rows[(page - 1) * size: page * size], "doc": self._public(d), "total": len(rows)})

    # ── 查 ──
    def _retrieval(self, body: dict[str, Any]) -> httpx.Response:
        dataset_ids = body.get("dataset_ids")
        if not dataset_ids:
            return _fail(102, "`dataset_ids` is required.")
        for ds in dataset_ids:
            if ds not in self.datasets:
                return _fail(102, f"You don't own the dataset {ds}.")
        doc_ids = body.get("document_ids") or []      # 空列表 = 不限文件（真的 RAGFlow 就是这样）
        conditions = (body.get("metadata_condition") or {}).get("conditions") or []
        terms = [t for t in re.split(r"\s+", str(body.get("question") or "").lower()) if t]
        hits = []
        for doc_id, chunks in self.chunks.items():
            d = self.docs[doc_id]
            if d["dataset_id"] not in dataset_ids or d["status"] == "0":
                continue
            if doc_ids and doc_id not in doc_ids:
                continue
            if any(str(d["meta_fields"].get(c["name"])) != str(c["value"]) for c in conditions
                   if c.get("comparison_operator") in ("=", "is")):
                continue
            for c in chunks:
                matched = sum(1 for t in terms if t in c["content"].lower())
                if not matched:
                    continue
                sim = matched / len(terms)
                hit = {"id": c["id"], "content": c["content"], "document_id": doc_id, "document_keyword": d["name"],
                       "dataset_id": d["dataset_id"], "image_id": c["image_id"], "positions": c["positions"],
                       "important_keywords": [], "tag_kwd": [], "similarity": sim, "term_similarity": sim,
                       "vector_similarity": sim / 2, "highlight": c["content"]}
                if body.get("include_metadata") and d["meta_fields"]:
                    hit["document_metadata"] = d["meta_fields"]
                hits.append(hit)
        hits.sort(key=lambda h: -h["similarity"])
        threshold = float(body.get("similarity_threshold", 0.0))
        hits = [h for h in hits if h["similarity"] >= threshold]
        page, size = int(body.get("page", 1)), int(body.get("page_size", 30))
        shown = hits[(page - 1) * size: page * size]
        aggs: dict[str, dict[str, Any]] = {}
        for h in hits:
            a = aggs.setdefault(h["document_id"], {"doc_id": h["document_id"], "doc_name": h["document_keyword"], "count": 0})
            a["count"] += 1
        return _ok({"chunks": shown, "doc_aggs": list(aggs.values()), "total": len(hits)})
