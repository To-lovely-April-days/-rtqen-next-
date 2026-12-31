package localgoose

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"
)

// 真的 goose（仓库里 spike/goose 装的那份）加假模型、假工具、假后端，从连线走到关掉。没有就跳过。
// 用的是真的校验值，所以也核对了钉死的那几个数。

func realRig(t *testing.T) (*rig, *realBack) {
	t.Helper()
	p := thisPin()
	if p == nil {
		t.Skip("这种电脑没有 goose")
	}
	src, _ := filepath.Abs("../../../spike/goose/node_modules/@aaif/goose-binary-" + p.platform + "/bin/" + p.bin)
	if _, err := os.Stat(src); err != nil {
		t.Skip("这台电脑上没有真的 goose")
	}
	t.Setenv("HOME", t.TempDir())
	r := makeRig(t, p, nil)
	b := &realBack{fakeBack: r.back}
	mux := r.back.srv.Config.Handler.(*http.ServeMux)
	mux.HandleFunc("POST "+apiPrefix+modelTail, b.model)
	mux.HandleFunc(apiPrefix+mcpTail, b.mcp)
	os.MkdirAll(r.fetch.dir, 0o700)
	if err := os.Link(src, r.fetch.bin()); err != nil {
		raw, _ := os.ReadFile(src)
		os.WriteFile(r.fetch.bin(), raw, 0o700)
	}
	return r.begin(), b
}

type realBack struct {
	*fakeBack
	lock   sync.Mutex
	models []string // 每次问模型的请求体
	heads  []http.Header
	tools  []http.Header
	paths  []string
	next   []map[string]any // 模型接下来要叫的工具；没有了就说一句话
}

func (b *realBack) model(w http.ResponseWriter, r *http.Request) {
	raw, _ := io.ReadAll(r.Body)
	b.lock.Lock()
	b.models, b.heads, b.paths = append(b.models, string(raw)), append(b.heads, r.Header.Clone()), append(b.paths, r.URL.Path)
	var call map[string]any
	if strings.Contains(string(raw), `"tools":[`) && len(b.next) > 0 { // 起标题那次不带工具
		call, b.next = b.next[0], b.next[1:]
	}
	n := len(b.models)
	b.lock.Unlock()
	w.Header().Set("Content-Type", "text/event-stream")
	say := func(delta obj, finish any) {
		fmt.Fprintf(w, "data: %s\n\n", encode(obj{"id": "x", "object": "chat.completion.chunk", "model": "m", "choices": []obj{{"index": 0, "delta": delta, "finish_reason": finish}}}))
	}
	if call != nil {
		args, _ := json.Marshal(call["args"])
		say(obj{"role": "assistant", "tool_calls": []obj{{"index": 0, "id": fmt.Sprintf("call_%d", n), "type": "function",
			"function": obj{"name": call["name"], "arguments": string(args)}}}}, nil)
		say(obj{}, "tool_calls")
	} else {
		say(obj{"role": "assistant", "content": "做好了。"}, nil)
		say(obj{}, "stop")
	}
	fmt.Fprint(w, "data: [DONE]\n\n")
}

func (b *realBack) mcp(w http.ResponseWriter, r *http.Request) {
	b.lock.Lock()
	b.tools = append(b.tools, r.Header.Clone())
	b.lock.Unlock()
	if r.Method != http.MethodPost {
		w.WriteHeader(405)
		return
	}
	var m struct {
		ID     any
		Method string
		Params struct{ ProtocolVersion string }
	}
	json.NewDecoder(r.Body).Decode(&m)
	var res any
	switch m.Method {
	case "initialize":
		res = obj{"protocolVersion": m.Params.ProtocolVersion, "capabilities": obj{"tools": obj{}}, "serverInfo": obj{"name": "steward", "version": "1"}}
	case "tools/list":
		res = obj{"tools": []obj{{"name": "kb_search", "description": "查公司资料", "inputSchema": obj{"type": "object", "properties": obj{"query": obj{"type": "string"}}}}}}
	case "tools/call":
		res = obj{"content": []obj{{"type": "text", "text": "资料里写着：高压釜 316L"}}}
	}
	if m.ID == nil {
		w.WriteHeader(202)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	if res == nil { // goose 会先试一种更新的开头（server/discover），不认识就要说不认识
		w.Write(encode(obj{"jsonrpc": "2.0", "id": m.ID, "error": obj{"code": -32601, "message": "Method not found"}}))
		return
	}
	w.Write(encode(obj{"jsonrpc": "2.0", "id": m.ID, "result": res}))
}

// talker 是最小的一个 ACP 客户端，经那根线和真的 goose 说话。
type talker struct {
	l       *fakeLink
	id      int
	asked   []string // 问过的：工具参数
	onAsk   func(input map[string]any) string
	updates []string
}

func (k *talker) call(method string, params any) map[string]any {
	k.l.t.Helper()
	k.id++
	id := k.id
	k.say(obj{"jsonrpc": "2.0", "id": id, "method": method, "params": params})
	for {
		var m map[string]any
		json.Unmarshal([]byte(k.l.acp()), &m)
		if m["method"] == "session/request_permission" {
			in := m["params"].(map[string]any)["toolCall"].(map[string]any)["rawInput"].(map[string]any)
			k.asked = append(k.asked, string(encode(in)))
			k.say(obj{"jsonrpc": "2.0", "id": m["id"], "result": obj{"outcome": obj{"outcome": "selected", "optionId": k.onAsk(in)}}})
			continue
		}
		if m["method"] != nil {
			k.updates = append(k.updates, string(encode(m)))
			continue
		}
		if m["id"] == float64(id) {
			if m["error"] != nil {
				k.l.t.Fatal(method, m["error"])
			}
			return m["result"].(map[string]any)
		}
	}
}

func (k *talker) say(v any) { k.l.send(acpFrame{Ch: "acp", D: string(encode(v))}) }

func TestRealGoose(t *testing.T) {
	r, b := realRig(t)
	work := filepath.Join(r.dir, "资料 张三")
	os.Mkdir(work, 0o700)
	os.WriteFile(filepath.Join(work, ".goosehints"), []byte("用户文件夹里的提示词"), 0o600)
	r.is(Off)
	r.pick = work
	r.PickFolder()
	r.Enable()
	began := time.Now()
	l := r.back.next()
	mcp := l.open()
	t.Logf("从连上到能用 %v", time.Since(began))
	r.is(Ready)

	l.send(obj{"ch": "file", "t": "sync", "id": "1", "files": []wantFile{item("rules.md", "公司规矩第一条"), item("skills/baojia/SKILL.md", "---\nname: baojia\ndescription: 报价单怎么写\n---\n正文")}})
	l.want("need")
	l.send(obj{"ch": "file", "t": "put", "id": "1", "path": "rules.md", "text": "公司规矩第一条"})
	l.send(obj{"ch": "file", "t": "put", "id": "1", "path": "skills/baojia/SKILL.md", "text": "---\nname: baojia\ndescription: 报价单怎么写\n---\n正文"})
	l.want("done")

	k := &talker{l: l}
	k.call("initialize", obj{"protocolVersion": 1, "clientCapabilities": obj{}, "clientInfo": obj{"name": "t", "version": "1"}})
	ext := []obj{
		{"type": "platform", "name": "developer", "available_tools": []string{"shell", "write", "edit"}},
		{"type": "mcp", "server": obj{"type": "http", "name": "steward", "url": mcp, "headers": []obj{{"name": "Authorization", "value": "Bearer tool-token-1"}}}},
	}
	s := k.call("session/new", obj{"cwd": work, "mcpServers": []any{}, "_meta": obj{"enabledExtensions": ext}})
	sid := s["sessionId"].(string)
	ask := func(text string) {
		k.call("session/prompt", obj{"sessionId": sid, "prompt": []obj{{"type": "text", "text": text}}})
	}

	// 写文件、跑命令：没同意之前什么都没发生，同意了才做；不同意就不做
	out := filepath.Join(work, "写的.txt")
	b.next = []map[string]any{{"name": "write", "args": obj{"path": out, "content": "你好"}}, {"name": "steward__kb_search", "args": obj{"query": "高压釜"}},
		{"name": "shell", "args": obj{"command": "echo 不许 > 不许.txt"}}} // 不同意以后这一轮就停了，所以放最后
	k.onAsk = func(in map[string]any) string {
		if in["path"] == out {
			if _, err := os.Stat(out); err == nil {
				t.Error("还没同意就写了")
			}
			return "allow_once"
		}
		if in["command"] != nil {
			return "reject_once"
		}
		return "allow_once"
	}
	ask("写一个文件")
	if raw, _ := os.ReadFile(out); strings.TrimSpace(string(raw)) != "你好" {
		t.Errorf("同意了却没写：%q", raw)
	}
	if _, err := os.Stat(filepath.Join(work, "不许.txt")); err == nil {
		t.Error("不同意的还是跑了")
	}
	if len(k.asked) != 3 {
		t.Errorf("三次都该来问：%v", k.asked)
	}
	all := strings.Join(b.models, "\n")
	for _, want := range []string{"公司规矩第一条", "baojia", "资料里写着：高压釜 316L"} {
		if !strings.Contains(all, want) {
			t.Errorf("模型没看到「%s」", want)
		}
	}
	if strings.Contains(all, "用户文件夹里的提示词") {
		t.Error("读了用户文件夹里的 .goosehints")
	}
	for i, h := range b.heads {
		if h.Get(linkHead) != testToken || h.Get("Authorization") != "" || b.paths[i] != apiPrefix+modelTail {
			t.Error("问模型的请求不对", h, b.paths[i])
		}
	}
	for _, h := range b.tools {
		if h.Get(linkHead) != testToken || h.Get("Authorization") != "Bearer tool-token-1" {
			t.Error("调工具的请求不对", h)
		}
	}
	if len(b.heads) == 0 || len(b.tools) == 0 {
		t.Fatal("没有经过转发口")
	}

	// 命令跑到一半关掉：命令真的没了
	b.lock.Lock()
	b.next = []map[string]any{{"name": "shell", "args": obj{"command": "echo $$ > 编号; sleep 299; echo 跑完了 > 跑完.txt"}}}
	b.lock.Unlock()
	k.onAsk = func(map[string]any) string { return "allow_once" }
	k.id++
	k.say(obj{"jsonrpc": "2.0", "id": k.id, "method": "session/prompt", "params": obj{"sessionId": sid, "prompt": []obj{{"type": "text", "text": "跑"}}}})
	for {
		var m map[string]any
		json.Unmarshal([]byte(l.acp()), &m)
		if m["method"] == "session/request_permission" {
			k.say(obj{"jsonrpc": "2.0", "id": m["id"], "result": obj{"outcome": obj{"outcome": "selected", "optionId": "allow_once"}}})
			break
		}
	}
	var pid int
	eventually(t, "命令跑起来", func() bool {
		raw, _ := os.ReadFile(filepath.Join(work, "编号"))
		fmt.Sscan(string(raw), &pid)
		return pid != 0
	})
	began = time.Now()
	r.Disable()
	t.Logf("关掉用了 %v", time.Since(began))
	if runtime.GOOS == "darwin" && (alive(pid) || childOf(pid) != 0) {
		t.Error("关了以后命令还在")
	}
	l.over()

	// 再打开：老对话接得上，照样要问，停掉的命令不会自己再跑
	os.Remove(filepath.Join(work, "编号"))
	r.Enable()
	l = r.back.next()
	mcp = l.open()
	k = &talker{l: l, onAsk: func(map[string]any) string { return "reject_once" }}
	k.call("initialize", obj{"protocolVersion": 1, "clientCapabilities": obj{}, "clientInfo": obj{"name": "t", "version": "1"}})
	k.call("session/load", obj{"sessionId": sid, "cwd": work, "mcpServers": []obj{{"type": "http", "name": "steward", "url": mcp, "headers": []obj{{"name": "Authorization", "value": "Bearer tool-token-2"}}}}})
	if !strings.Contains(strings.Join(k.updates, ""), "写一个文件") {
		t.Error("以前的对话没了")
	}
	time.Sleep(time.Second)
	if _, err := os.Stat(filepath.Join(work, "编号")); err == nil {
		t.Error("重开以后没问就又跑了一遍")
	}
	if left, _ := os.ReadDir(os.Getenv("HOME")); len(left) > 0 {
		t.Errorf("往个人文件夹里放了东西：%v", left)
	}
}
