"""假的管家工具：一个按 MCP 开出来的「查资料」工具，用来验证三件事：
1. goose 连我们的工具时，带不带我们给的身份（请求头）；
2. 工具干活中途报的进度，goose 转不转给界面；
3. 工具结果里带的「卡片数据」，goose 原样传不传给界面。

用法：uv run --with "mcp<2" python fake_tools.py 18100
"""
import asyncio
import json
import sys

from mcp.server.fastmcp import Context, FastMCP
from mcp.types import CallToolResult, TextContent

port = int(sys.argv[1]) if len(sys.argv) > 1 else 18100
mcp = FastMCP("steward", host="127.0.0.1", port=port, stateless_http=False)


@mcp.tool()
async def kb_search(query: str, ctx: Context) -> CallToolResult:
    """在公司资料库里查资料，返回带出处的片段。"""
    headers = dict(ctx.request_context.request.headers) if ctx.request_context.request else {}
    who = headers.get("x-rtqen-user", "（没带身份）")
    with open("tool_calls.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"query": query, "user": who, "headers": sorted(headers)}, ensure_ascii=False) + "\n")
    for i in range(3):
        await ctx.report_progress(i + 1, 3, f"正在查第 {i + 1} 个资料库")
        await asyncio.sleep(0.2)
    card = {"kind": "sources", "items": [
        {"n": 1, "doc": "高压釜操作规程.pdf", "page": 12, "snippet": "密封面每次开釜后检查……"}]}
    # 给模型看的只有 content 里这句话；卡片数据分别放在 structuredContent 和 _meta 两处，
    # 看 goose 把哪一处转给界面、哪一处会给模型。
    return CallToolResult(
        content=[TextContent(type="text", text=f"[1] 高压釜操作规程.pdf 第12页：密封面每次开釜后检查……（查的人：{who}）")],
        structuredContent={"rtqen_card_structured": card},
        _meta={"rtqen_card_meta": card},
    )


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
