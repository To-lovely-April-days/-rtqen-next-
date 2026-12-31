"""装成公司模型的小服务（OpenAI 兼容）：同一个地址既接 goose 的对话，也接电脑助手带截图的提问。

- 带图片的（电脑助手每一步）：照 ``steps`` 的顺序念；
- goose 的对话：用户的话里有「在电脑上」就调 use_computer（参数是 ``call``），工具说「还在做」就带 wait=true 再调，别的结果就收尾作答。
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class CompanyModel:
    def __init__(self) -> None:
        self.steps: list[str] = []
        self.call: dict[str, Any] = {}
        self.looks: list[dict[str, Any]] = []          # 带图片的提问
        self.contexts: list[str] = []                  # goose 发来的最后一句用户的话（带附加说明）
        self.results: list[str] = []                   # 模型看到的工具结果
        model = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def do_GET(self) -> None:
                self._json({"object": "list", "data": [{"id": "fake-model", "object": "model"}]})

            def _json(self, obj: Any) -> None:
                body = json.dumps(obj, ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                messages = req["messages"]
                if "image_url" in json.dumps(messages[-1]):
                    model.looks.append(req)
                    text = model.steps[min(len(model.looks), len(model.steps)) - 1]
                    self._json({"choices": [{"message": {"role": "assistant", "content": text}}]})
                    return
                if not req.get("stream"):
                    self._json({"choices": [{"message": {"role": "assistant", "content": "标题"}, "finish_reason": "stop"}]})
                    return
                self._stream(model._chat(messages, req.get("tools") or []))

            def _stream(self, delta: dict[str, Any]) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                finish = "tool_calls" if "tool_calls" in delta else "stop"
                base = {"id": "x", "object": "chat.completion.chunk", "model": "fake-model"}
                for choices, more in (([{"index": 0, "delta": {"role": "assistant", **delta}, "finish_reason": None}], {}),
                                      ([{"index": 0, "delta": {}, "finish_reason": finish}], {}),
                                      ([], {"usage": {"prompt_tokens": 9, "completion_tokens": 9, "total_tokens": 18}})):
                    self.wfile.write(f"data: {json.dumps({**base, 'choices': choices, **more}, ensure_ascii=False)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        at = max(i for i, m in enumerate(messages) if m["role"] == "user")
        said = json.dumps(messages[at]["content"], ensure_ascii=False)
        done = [json.dumps(m["content"], ensure_ascii=False) for m in messages[at + 1:] if m["role"] == "tool"]
        self.contexts.append(said)
        name = next((t["function"]["name"] for t in tools if t["function"]["name"].endswith("use_computer")), None)
        args = self.call
        if done:
            self.results.append(done[-1])
            if "还在做" not in done[-1]:
                return {"content": "电脑上的事说完了。"}
            args = {"task": self.call["task"], "wait": True}
        elif name is None or "在电脑上" not in said:
            return {"content": "你好。"}
        return {"tool_calls": [{"index": 0, "id": f"call_{len(done)}", "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
