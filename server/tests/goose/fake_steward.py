"""假的管家工具：只用标准库写的一个 MCP 服务（HTTP），开 kb_search 和 ask_user（结果里带问题卡）两个工具。测试用，代替真的 app/tools。

- 每次被调工具，把带来的请求头（看身份令牌带没带）和参数记到 <日志目录>/tool_calls.jsonl；
- 干活中途报三次进度；日志目录里有 slow.txt 时，再多等它里面写的那么多秒（测工具的时间上限用）；
- 结果分两处：content 是给模型看的一句话（带 [1]），structuredContent 是 {"rtqen": {"cards": [...], "sources": [...]}}。

用法：python fake_steward.py <端口> [日志目录]
"""
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG_DIR = sys.argv[2] if len(sys.argv) > 2 else "."

TOOLS = [{
    "name": "kb_search",
    "description": "在公司资料库里查资料，返回带出处的片段。",
    "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
}]

TOOLS.append({
    "name": "ask_user",
    "description": "请用户确认或选择。调用后这一轮就停下，等用户回答再继续。",
    "inputSchema": {"type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]},
})
ASK = {"question": "要哪一台？", "multiple": False, "more": None,
       "options": [{"label": "50L 加氢釜", "detail": "2024 年，316L"}, {"label": "100L 反应釜", "detail": None}]}

SOURCE = {"n": 1, "kind": "doc", "title": "高压釜操作规程.pdf", "fileName": "高压釜操作规程.pdf",
          "docId": "11111111-1111-1111-1111-111111111111", "chunkId": 7, "section": "4.2 密封", "pageNo": 12,
          "docCategory": "操作规程", "classification": "Internal",
          "text": "密封面每次开釜后检查。设计压力 10 MPa，超过时停用。"}
CARD = {"kind": "table", "style": "plain", "title": "查到的资料", "note": "",
        "columns": [{"label": "文件", "type": "text"}, {"label": "页", "type": "number"}],
        "rows": [["高压釜操作规程.pdf", "12"]], "highlight": None}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200, extra=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _empty(self, code):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):          # 不开服务端主动推送的通道
        self._empty(405)

    def do_DELETE(self):
        self._empty(200)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        msg = json.loads(self.rfile.read(n) or b"{}")
        method = msg.get("method")
        rid = msg.get("id")
        if rid is None:                       # 通知，不用回内容
            self._empty(202)
            return
        if method == "initialize":
            version = (msg.get("params") or {}).get("protocolVersion") or "2025-03-26"
            self._json({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": version, "capabilities": {"tools": {}},
                "serverInfo": {"name": "steward", "version": "test"}}}, extra={"Mcp-Session-Id": "fake-session"})
        elif method == "tools/list":
            self._json({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            self._call(rid, msg.get("params") or {})
        elif method == "ping":
            self._json({"jsonrpc": "2.0", "id": rid, "result": {}})
        else:
            self._json({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found"}})

    def _call(self, rid, params):
        headers = {k.lower(): v for k, v in self.headers.items()}
        args = params.get("arguments") or {}
        with open(os.path.join(LOG_DIR, "tool_calls.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"tool": params.get("name"), "arguments": args,
                                "authorization": headers.get("authorization")}, ensure_ascii=False) + "\n")
        token = (params.get("_meta") or {}).get("progressToken")

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        def send(obj):
            self.wfile.write(("event: message\ndata: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode())
            self.wfile.flush()

        if token is not None:
            for i in range(3):
                send({"jsonrpc": "2.0", "method": "notifications/progress",
                      "params": {"progressToken": token, "progress": i + 1, "total": 3,
                                 "message": f"正在查第 {i + 1} 个资料库"}})
                time.sleep(0.1)
        slow = os.path.join(LOG_DIR, "slow.txt")
        if os.path.exists(slow):
            with open(slow, encoding="utf-8") as f:
                time.sleep(float(f.read()))
        if params.get("name") == "ask_user":
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": "问题已经交给用户，这一轮到此为止，等用户回答了再继续。"}],
                "structuredContent": {"rtqen": {"result": "2 个选项，等你选", "ask": ASK}},
                "isError": False}})
        elif params.get("name") != "kb_search":
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": "没有这个工具"}], "isError": True}})
        else:
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text",
                             "text": "[1] 高压釜操作规程.pdf 第12页：密封面每次开釜后检查。设计压力 10 MPa，超过时停用。"}],
                "structuredContent": {"rtqen": {"cards": [CARD], "sources": [SOURCE], "result": "1 条"}},
                "isError": False}})
        self.close_connection = True


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 18100
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
