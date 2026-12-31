"""假模型：照用户最后一句话里写的 ``做【[…]】`` 一次叫出几个工具，好让真的 goose 发出各种「让不让用」。

``做【[["shell", {"command": "echo 1"}], ["write", {"path": "a", "content": "b"}]]】``：工具名按「等于、或者以 __名字 结尾」找。
拿到全部结果后答一句「做完了。」；没有这样的话就答「你好。」；有「慢慢说」就一直说。
调用编号每一轮都从 call_fake_1 重新数（真模型也有这样的），好试编号重用。

用法：python fake_model.py <端口> <日志目录>
"""
import json
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG_DIR = sys.argv[2] if len(sys.argv) > 2 else "."


def text_of(content):
    if isinstance(content, str):
        return content
    return "".join(p.get("text", "") for p in content or [] if isinstance(p, dict))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def reply(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply({"error": "not found"}, 404)

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
        with open(os.path.join(LOG_DIR, "requests.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": req},
                               ensure_ascii=False) + "\n")
        msgs = req.get("messages") or []
        last = max((i for i, m in enumerate(msgs) if m.get("role") == "user"), default=-1)
        said = text_of(msgs[last].get("content")) if last >= 0 else ""
        if "模型报错" in said:
            self.reply({"error": {"message": f"bad request to http://{self.headers.get('Host')}/v1"}}, 400)
            return
        names = [t.get("function", {}).get("name", "") for t in req.get("tools") or []]
        want = re.findall(r"做【(.*?)】", said, re.S)
        answered = any(m.get("role") == "tool" for m in msgs[last + 1:])
        calls = []
        if want and names and not answered:
            for i, (tool, args) in enumerate(json.loads(want[-1])):
                full = next((n for n in names if n == tool or n.endswith("__" + tool)), tool)
                calls.append({"index": i, "id": f"call_fake_{i + 1}", "type": "function",
                              "function": {"name": full, "arguments": json.dumps(args, ensure_ascii=False)}})
        text = "" if calls else ("做完了。" if answered else "你好。")
        if not req.get("stream"):
            self.reply({"id": "x", "object": "chat.completion", "model": "fake-model",
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": text or "标题"},
                                     "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        base = {"id": "c", "object": "chat.completion.chunk", "model": "fake-model"}

        def send(obj):
            self.wfile.write(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode())
            self.wfile.flush()

        try:
            if "慢慢说" in said:
                for i in range(300):
                    send({**base, "choices": [{"index": 0, "delta": {"content": f"第 {i} 句。"}, "finish_reason": None}]})
                    time.sleep(0.05)
            elif calls:
                send({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": calls}, "finish_reason": None}]})
            else:
                send({**base, "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]})
            send({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if calls else "stop"}]})
            send({**base, "choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
            self.wfile.write(b"data: [DONE]\n\n")
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
