"""假模型：装成 OpenAI 兼容接口，代替连不上的公司模型，只为看 goose 发出什么事件。

第一次被问：先吐一段思考，再说一句话，然后调用一个跑命令的工具。
拿到工具结果后：再说一句收尾的话。
goose 发来的每个请求都记到 requests.jsonl，方便看它带了哪些工具、什么系统提示。

用法：python3 fake_model.py 18000
"""
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = "requests.jsonl"


def pick_shell_tool(tools):
    names = [t.get("function", {}).get("name", "") for t in tools or []]
    for n in names:
        if "shell" in n.lower():
            return n
    return None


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
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"path": self.path, "body": req}, ensure_ascii=False) + "\n")

        msgs = req.get("messages", [])
        tools = req.get("tools") or []
        has_tool_result = any(m.get("role") == "tool" for m in msgs)
        last_user = next((m for m in reversed(msgs) if m.get("role") == "user"), {})
        user_text = json.dumps(last_user.get("content", ""), ensure_ascii=False)
        shell = pick_shell_tool(tools)
        want_tool = shell and not has_tool_result and "跑命令" in user_text
        kb = next((t["function"]["name"] for t in tools if "kb_search" in t["function"]["name"]), None)
        want_kb = kb and not has_tool_result and "查资料" in user_text

        chunks = []
        if not has_tool_result:
            for piece in ["我先想一下，", "用户要我跑个命令看看。"]:
                chunks.append({"reasoning_content": piece})
        if want_tool or want_kb:
            for piece in ["好的，", "我来跑一下。"]:
                chunks.append({"content": piece})
            args = json.dumps({"query": "高压釜 密封"} if want_kb else {"command": "echo hello-from-goose && pwd"})
            chunks.append({"tool_calls": [{"index": 0, "id": "call_fake_1", "type": "function",
                                           "function": {"name": kb if want_kb else shell, "arguments": ""}}]})
            half = len(args) // 2
            for part in (args[:half], args[half:]):
                chunks.append({"tool_calls": [{"index": 0, "function": {"arguments": part}}]})
            finish = "tool_calls"
        else:
            text = "命令跑完了，结果在上面。" if has_tool_result else "你好，我是假模型。"
            for i in range(0, len(text), 4):
                chunks.append({"content": text[i:i + 4]})
            finish = "stop"

        if not req.get("stream"):
            msg = {"role": "assistant", "content": "".join(c.get("content", "") for c in chunks)}
            self._json({"id": "x", "object": "chat.completion", "model": "fake-model",
                        "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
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
        for c in chunks:
            time.sleep(0.05)
            send({**base, "choices": [{"index": 0, "delta": c, "finish_reason": None}]})
        send({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
        send({**base, "choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150}})
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        self.close_connection = True


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 18000
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
