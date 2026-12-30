"""接 goose 的测试共用的家伙：读录下来的线上样子、起假模型和假工具、读 SSE。"""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"


def load_frames(name: str) -> list[dict[str, Any]]:
    """读 fixtures/<name>.jsonl：真 goose（1.64.0）接假模型时录下来的每一条来回。"""
    with open(FIXTURES / f"{name}.jsonl", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait_port(port: int, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"端口 {port} 一直没起来")


def start_script(name: str, port: int, log_dir: Path) -> subprocess.Popen:
    """起 fake_model.py / fake_steward.py，等它能连上。用完要 ``stop_process``。"""
    proc = subprocess.Popen([sys.executable, str(HERE / name), str(port), str(log_dir)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_port(port)
    except Exception:
        stop_process(proc)
        raise
    return proc


def stop_process(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(5)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def parse_sse(text: str) -> list[tuple[str, Any]]:
    """SSE 文字 → [(事件名, 内容)]，和聊天页 lib/api.ts 的 sse() 一个读法。"""
    out: list[tuple[str, Any]] = []
    event = "message"
    for raw in text.split("\n"):
        line = raw.rstrip()
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data = line[5:].strip()
            try:
                out.append((event, json.loads(data)))
            except ValueError:
                out.append((event, data))
    return out


def kinds(events: list[tuple[str, Any]]) -> list[str]:
    return [k for k, _ in events]


def of_kind(events: list[tuple[str, Any]], kind: str) -> list[Any]:
    return [p for k, p in events if k == kind]
