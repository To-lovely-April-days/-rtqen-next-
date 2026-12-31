"""冒烟用的假模型：在 spike/goose/fake_model.py 上加一条口令，让界面走查能点名调任何一个工具。

用户的话里有「调工具 名字 {参数}」（参数是一段 JSON，可以没有）就去调那个工具，工具回来后说一句收尾的话。
「照着说 <<<…>>>」就原样说出中间那段（看代码块、表格、网页、公式排得对不对）；翻译的请求按段数回一段一段的假译文。
没有这些口令的，照 spike 里那份的样子答（「你好，我是假模型。」、「查资料」、「跑命令」）。
一句话里可以写几条，挨个调。只看最后一次提问之后的内容，所以同一个会话里能接着问。

用法：python3 fake_model.py 18390   （请求记在当前目录的 requests.jsonl）
"""
import importlib.util
import io
import json
import re
import sys
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

SPIKE = Path(__file__).resolve().parents[3] / "spike" / "goose" / "fake_model.py"
spec = importlib.util.spec_from_file_location("spike_fake_model", SPIKE)
spike = importlib.util.module_from_spec(spec)
spec.loader.exec_module(spike)

CALL = re.compile(r"调工具\s*([a-z_]+)\s*")
SAY = re.compile(r"照着说\s*<<<(.*?)>>>", re.S)
SPLIT = re.compile(r"段落之间用单独一行 (\S+) 分隔")


def text_of(content):
    if isinstance(content, str):
        return content
    return "\n".join(p.get("text", "") for p in content or [] if isinstance(p, dict))


def wanted(text):
    """话里点名要调的工具：[(名字, 参数)]。"""
    out = []
    for m in CALL.finditer(text):
        args = {}
        rest = text[m.end():]
        if rest.startswith("{"):
            try:
                args, _ = json.JSONDecoder().raw_decode(rest)
            except json.JSONDecodeError:
                args = {}
        out.append((m.group(1), args))
    return out


class Handler(spike.Handler):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.rfile = io.BytesIO(raw)      # 不归这里管的，原样交给 spike 那份去读
        self.close_connection = True      # rfile 换掉了，这条连接不能再用
        req = json.loads(raw or b"{}")
        msgs = req.get("messages", [])
        system = "\n".join(text_of(m.get("content")) for m in msgs if m.get("role") == "system")
        user = next((text_of(m.get("content")) for m in reversed(msgs) if m.get("role") == "user"), "")
        cut = SPLIT.search(system)
        if cut:
            mark = cut.group(1)
            say = f"\n{mark}\n".join("Translated: " + p.strip()[:40] for p in user.split(mark))
            if req.get("stream"):
                self._stream([{"content": say}], "stop")
            else:
                self._json({"id": "x", "object": "chat.completion", "model": "fake-model",
                            "choices": [{"index": 0, "message": {"role": "assistant", "content": say}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}})
            return
        said = SAY.search(user)
        if said and req.get("stream"):
            text = said.group(1).strip()
            self._stream([{"content": text[i:i + 40]} for i in range(0, len(text), 40)], "stop")
            return
        # goose 会在用户的话后面补环境信息，也可能另起一条；从后往前找带口令的那条
        at = next((i for i in range(len(msgs) - 1, -1, -1)
                   if msgs[i].get("role") == "user" and CALL.search(text_of(msgs[i].get("content")))), None)
        last_plain = next((i for i in range(len(msgs) - 1, -1, -1) if msgs[i].get("role") == "assistant"
                           and not msgs[i].get("tool_calls")), -1)
        if at is None or at < last_plain or not req.get("stream"):
            return super().do_POST()
        plan = wanted(text_of(msgs[at].get("content")))
        done = sum(1 for m in msgs[at:] if m.get("role") == "tool")
        names = [t.get("function", {}).get("name", "") for t in req.get("tools") or []]
        with open(spike.LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"path": self.path, "body": req}, ensure_ascii=False) + "\n")
        if done < len(plan):
            name, args = plan[done]
            full = next((n for n in names if n == name or n.endswith("__" + name)), None)
            if full is None:
                self._stream([{"content": f"没有 {name} 这个工具。"}], "stop")
                return
            self._stream([
                {"reasoning_content": "用户点名要用工具。"},
                {"content": "我来查一下。"},
                {"tool_calls": [{"index": 0, "id": f"call_smoke_{int(time.time() * 1000)}", "type": "function",
                                 "function": {"name": full, "arguments": json.dumps(args, ensure_ascii=False)}}]},
            ], "tool_calls")
            return
        self._stream([{"content": c} for c in ("工具", "用完了，", "结果在上面[1]。")], "stop")

    def _stream(self, chunks, finish):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        base = {"id": "chatcmpl-smoke", "object": "chat.completion.chunk", "model": "fake-model"}
        rows = [{"choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}]
        rows += [{"choices": [{"index": 0, "delta": c, "finish_reason": None}]} for c in chunks]
        rows.append({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
        rows.append({"choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150}})
        for r in rows:
            self.wfile.write(("data: " + json.dumps({**base, **r}, ensure_ascii=False) + "\n\n").encode())
            self.wfile.flush()
            time.sleep(0.03)
        self.wfile.write(b"data: [DONE]\n\n")


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 18390
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
