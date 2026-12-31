"""假模型：装成 OpenAI 兼容接口，代替公司模型，只为让 goose 发出各种事件（照 spike/goose/fake_model.py 改的）。

按用户最后一句话里的字决定怎么答：
- 有「跑命令」：先想、说一句，再调 shell 工具；拿到结果后说一句收尾的话。
- 有「查资料」：先想、说一句，再调查资料的工具（假工具叫 kb_search，真的叫 search_knowledge；参数 {"query": "高压釜 密封"}）；拿到结果后答一句带引用编号 [1] 的话。
- 有「用技能 <代号>」：调 goose 自带的 load_skill 加载这个技能；拿到结果后回一句「技能看过了：」加技能正文的开头。
- 有「问问用户哪一台」：调 ask_user 工具；拿到结果后**接着一点点写很长的话**（真模型也可能不听话接着写：后端应当已经把这一问停掉了）。
- 有「慢慢说」：一点点吐很长的思考和回答（给「中途喊停」用）。
- 其它：想两句，回一句「你好，我是假模型。」

goose 发来的每个请求（带没带密钥也记）记到 <日志目录>/requests.jsonl。

用法：python fake_model.py <端口> [日志目录]
"""
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG_DIR = sys.argv[2] if len(sys.argv) > 2 else "."


def _tool(tools, key):
    for t in tools or []:
        name = t.get("function", {}).get("name", "")
        if key in name.lower():
            return name
    return None


def _text_of(content):
    if isinstance(content, str):
        return content
    return json.dumps(content, ensure_ascii=False)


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
            f.write(json.dumps({"path": self.path, "authorization": self.headers.get("Authorization"), "body": req},
                               ensure_ascii=False) + "\n")

        msgs = req.get("messages", [])
        tools = req.get("tools") or []
        last_user_at = max((i for i, m in enumerate(msgs) if m.get("role") == "user"), default=-1)
        user_text = _text_of(msgs[last_user_at].get("content", "")) if last_user_at >= 0 else ""
        # 只看最后一句用户的话之后有没有工具结果：同一个会话问第二句时不受上一轮影响
        has_tool_result = any(m.get("role") == "tool" for m in msgs[last_user_at + 1:])
        shell = _tool(tools, "shell")
        kb = _tool(tools, "kb_search") or _tool(tools, "search_knowledge")      # 假工具的名字 / 真工具的名字
        load = _tool(tools, "load_skill")
        skill_code = ""
        if "用技能 " in user_text:
            import re as _re
            # 取最后一处：前面可能有后端附的说明
            found = _re.findall(r"用技能 ([a-z0-9-]+)", user_text)
            skill_code = found[-1] if found else ""
        want_skill = bool(load) and bool(skill_code) and not has_tool_result
        want_shell = bool(shell) and not has_tool_result and "跑命令" in user_text
        want_kb = bool(kb) and not has_tool_result and "查资料" in user_text
        ask_tool = _tool(tools, "ask_user")
        want_ask = bool(ask_tool) and not has_tool_result and "问问用户哪一台" in user_text
        slow = "慢慢说" in user_text or (has_tool_result and "问问用户哪一台" in user_text)
        delay = 0.05

        chunks = []
        if slow:
            delay = 0.1
            chunks += [{"reasoning_content": f"想第 {i} 点。"} for i in range(1, 6)]
            chunks += [{"content": f"第 {i} 句。"} for i in range(1, 200)]
            finish = "stop"
        else:
            if not has_tool_result:
                chunks += [{"reasoning_content": "我先想一下，"}, {"reasoning_content": "看看用户要什么。"}]
            if want_skill:
                chunks.append({"tool_calls": [{"index": 0, "id": "call_fake_skill", "type": "function",
                                               "function": {"name": load, "arguments": json.dumps({"name": skill_code})}}]})
                finish = "tool_calls"
            elif has_tool_result and skill_code:
                result = next((_text_of(m.get("content", "")) for m in reversed(msgs) if m.get("role") == "tool"), "")
                text = "技能看过了：" + " ".join(result.split())[:60]
                chunks += [{"content": text[i:i + 8]} for i in range(0, len(text), 8)]
                finish = "stop"
            elif want_ask:
                chunks += [{"content": "我先确认一下。"}]
                chunks.append({"tool_calls": [{"index": 0, "id": "call_fake_ask", "type": "function",
                                               "function": {"name": ask_tool,
                                                            "arguments": json.dumps({"question": "要哪一台？"}, ensure_ascii=False)}}]})
                finish = "tool_calls"
            elif want_shell or want_kb:
                chunks += [{"content": "好的，"}, {"content": "我来查一下。" if want_kb else "我来跑一下。"}]
                args = json.dumps({"query": "高压釜 密封"} if want_kb else {"command": "echo hello-from-goose"},
                                  ensure_ascii=False)
                chunks.append({"tool_calls": [{"index": 0, "id": "call_fake_1", "type": "function",
                                               "function": {"name": kb if want_kb else shell, "arguments": ""}}]})
                half = len(args) // 2
                for part in (args[:half], args[half:]):
                    chunks.append({"tool_calls": [{"index": 0, "function": {"arguments": part}}]})
                finish = "tool_calls"
            else:
                if has_tool_result and "查资料" in user_text:
                    text = "密封面每次开釜后都要检查，压力不超过 10 MPa [1]。"
                elif has_tool_result:
                    text = "命令跑完了，结果在上面。"
                else:
                    text = "你好，我是假模型。"
                chunks += [{"content": text[i:i + 4]} for i in range(0, len(text), 4)]
                finish = "stop"

        if not req.get("stream"):
            msg = {"role": "assistant", "content": "".join(c.get("content", "") for c in chunks)[:40]}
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
        try:
            send({**base, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]})
            for c in chunks:
                time.sleep(delay)
                send({**base, "choices": [{"index": 0, "delta": c, "finish_reason": None}]})
            send({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
            send({**base, "choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150}})
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass          # goose 那边喊停了
        self.close_connection = True


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 18000
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
