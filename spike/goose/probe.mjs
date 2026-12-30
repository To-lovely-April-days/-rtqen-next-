// 试验：不用官方库，直接用 WebSocket 和 goose serve 说话，把来回的每一条都记下来。
// 这样看到的就是线上真实的样子，Python 后端以后照这个接。
//
// 用法：node probe.mjs <端口> <密钥> <工作文件夹> <场景> [会话编号]
//   想自己定问什么：环境变量 PROBE_TEXT="……"（接真模型时用）
//   场景：hello（只问好）  tool（让它跑命令）  kb（让它用我们的查资料工具）  load（重开一个老会话）  cancel（中途喊停）
import WebSocket from "ws";
import fs from "node:fs";

const [port, secret, cwd, scenario = "hello", oldSession] = process.argv.slice(2);
const out = fs.createWriteStream(`frames-${scenario}.jsonl`);
const ws = new WebSocket(`ws://127.0.0.1:${port}/acp?token=${secret}`);

let nextId = 1;
const waiting = new Map();
const seen = {};

function send(obj) {
  out.write(JSON.stringify({ dir: "out", ...obj }) + "\n");
  ws.send(JSON.stringify(obj));
}
function call(method, params) {
  const id = nextId++;
  send({ jsonrpc: "2.0", id, method, params });
  return new Promise((resolve, reject) => waiting.set(id, { resolve, reject, method }));
}

ws.on("message", (data) => {
  const msg = JSON.parse(data.toString());
  out.write(JSON.stringify({ dir: "in", ...msg }) + "\n");
  if (msg.id !== undefined && msg.method === undefined) {
    const w = waiting.get(msg.id);
    waiting.delete(msg.id);
    if (msg.error) w.reject(new Error(`${w.method}: ${JSON.stringify(msg.error)}`));
    else w.resolve(msg.result);
    return;
  }
  if (msg.method === "session/update") {
    const u = msg.params.update;
    seen[u.sessionUpdate] = (seen[u.sessionUpdate] ?? 0) + 1;
    const brief = u.content?.text ?? u.title ?? u.status ?? "";
    console.log(`  事件 ${u.sessionUpdate} ${String(brief).slice(0, 60)}`);
    if (scenario === "cancel" && u.sessionUpdate === "agent_thought_chunk" && !seen._cancelled) {
      seen._cancelled = 1;
      send({ jsonrpc: "2.0", method: "session/cancel", params: { sessionId: msg.params.sessionId } });
      console.log("  >> 已喊停");
    }
    return;
  }
  if (msg.method === "session/request_permission") {
    const opts = msg.params.options ?? [];
    console.log(`  要批准：${msg.params.toolCall?.title ?? ""}  选项：${opts.map((o) => `${o.optionId}(${o.kind})`).join(", ")}`);
    const allow = opts.find((o) => o.kind === "allow_once") ?? opts[0];
    send({ jsonrpc: "2.0", id: msg.id, result: { outcome: { outcome: "selected", optionId: allow.optionId } } });
    return;
  }
  console.log(`  其它来信 ${msg.method}`);
  if (msg.id !== undefined) send({ jsonrpc: "2.0", id: msg.id, error: { code: -32601, message: "not supported by probe" } });
});

ws.on("error", (e) => { console.error("连接出错", e.message); process.exit(1); });
ws.on("unexpected-response", (_req, res) => { console.error("连接被拒", res.statusCode); process.exit(1); });

ws.on("open", async () => {
  try {
    const init = await call("initialize", {
      protocolVersion: 1,
      clientInfo: { name: "rtqen-probe", version: "0.0.1" },
      clientCapabilities: {},
    });
    console.log("握手成功，协议版本", init.protocolVersion, "能力", JSON.stringify(init.agentCapabilities));

    let sessionId = oldSession;
    if (scenario === "load") {
      const loaded = await call("session/load", { sessionId, cwd, mcpServers: [] });
      console.log("重开会话返回", JSON.stringify(loaded).slice(0, 200));
    } else {
      const mcpServers = scenario === "kb"
        ? [{ type: "http", name: "steward", url: "http://127.0.0.1:18100/mcp", headers: [{ name: "X-Rtqen-User", value: "zhangsan" }] }]
        : [];
      // locked：只给它我们点名的工具（跑命令、写文件、我们的查资料），其余自带的都不要
      const steward = { type: "http", name: "steward", url: "http://127.0.0.1:18100/mcp", headers: [{ name: "X-Rtqen-User", value: "zhangsan" }] };
      const _meta = scenario === "locked"
        ? { enabledExtensions: [
            { type: "platform", name: "developer", available_tools: ["shell", "write"] },
            { type: "mcp", server: steward },
          ] }
        : undefined;
      const s = await call("session/new", { cwd, mcpServers, ...(_meta ? { _meta } : {}) });
      console.log("这次会话开了哪些扩展", JSON.stringify(s._meta?.extensionResults));
      sessionId = s.sessionId;
      console.log("新会话", sessionId, "附带字段", Object.keys(s).join(","));
      const text = process.env.PROBE_TEXT ? process.env.PROBE_TEXT : scenario === "hello" ? "你好" : (scenario === "kb" || scenario === "locked") ? "请查资料：高压釜密封" : "请跑命令看看当前文件夹";
      const r = await call("session/prompt", { sessionId, prompt: [{ type: "text", text }] });
      console.log("这一轮结束", JSON.stringify(r));
    }
    console.log("各类事件次数", JSON.stringify(seen));
  } catch (e) {
    console.error("失败：", e.message);
    process.exitCode = 1;
  } finally {
    setTimeout(() => { out.end(); ws.close(); }, 300);
  }
});
