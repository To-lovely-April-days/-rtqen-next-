"""假模型（OpenAI 兼容接口），给「真 goose 调我们的工具」那个测试用。

第一次被问：调名字以 search_knowledge 结尾的工具，参数 {"query": "高压釜 密封面"}。
拿到工具结果后：回一句带 [1] 的话。
goose 发来的每个请求记到 <日志目录>/requests.jsonl（看它给了模型哪些工具、模型看到了什么工具结果）。

用法：python fake_model.py <端口> <日志目录>
"""
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG_DIR = sys.argv[2] if len(sys.argv) > 2 else "."


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/").endswith("/models"):
            self._json({"object": "list", "data": [{"id": "fake-model", "object": "model"}]})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        req = json.loads(self.rfile.read(n) or b"{}")
        with open(os.path.join(LOG_DIR, "requests.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(req, ensure_ascii=False) + "\n")
        msgs = req.get("messages", [])
        tools = req.get("tools") or []
        has_result = any(m.get("role") == "tool" for m in msgs)
        search = next((t["function"]["name"] for t in tools if t.get("function", {}).get("name", "").endswith("search_knowledge")), None)

        deltas = []
        if search and not has_result:
            deltas.append({"content": "我查一下公司资料。"})
            deltas.append({"tool_calls": [{"index": 0, "id": "call_kb_1", "type": "function",
                                           "function": {"name": search, "arguments": ""}}]})
            deltas.append({"tool_calls": [{"index": 0, "function": {"arguments": json.dumps({"query": "高压釜 密封面"})}}]})
            finish = "tool_calls"
        else:
            deltas.append({"content": "密封面每次开釜后都要检查[1]。" if has_result else "没有查资料的工具。"})
            finish = "stop"

        if not req.get("stream"):
            text = "".join(d.get("content", "") for d in deltas)
            self._json({"id": "x", "object": "chat.completion", "model": "fake-model",
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}})
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        def send(obj):
            self.wfile.write(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode())
            self.wfile.flush()

        base = {"id": "chatcmpl-fake", "object": "chat.completion.chunk", "model": "fake-model"}
        send({**base, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]})
        for d in deltas:
            send({**base, "choices": [{"index": 0, "delta": d, "finish_reason": None}]})
        send({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
        send({**base, "choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150}})
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        self.close_connection = True


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
