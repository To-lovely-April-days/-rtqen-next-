package localgoose

import (
	"context"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"archive/tar"

	"golang.org/x/net/websocket"
)

func dialGoose(t *testing.T, ep endpoint) *websocket.Conn {
	t.Helper()
	c, err := net.Dial("tcp", ep.addr)
	if err != nil {
		t.Fatal(err)
	}
	ws, _, err := openWS(context.Background(), c, "ws://"+ep.addr+"/acp?token="+ep.secret, "http://"+ep.addr, nil)
	if err != nil {
		t.Fatal(err)
	}
	return ws
}

// runCommand 叫假 goose 跑一条长命令，返回命令和它的孩子的编号。
func runCommand(t *testing.T, ep endpoint) [2]int {
	t.Helper()
	ws := dialGoose(t, ep)
	defer ws.Close()
	sendText(ws, []byte(`{"do":"run"}`))
	b, err := recvText(ws)
	if err != nil {
		t.Fatal(err)
	}
	return pids(t, string(b))
}

func pids(t *testing.T, reply string) [2]int {
	t.Helper()
	var m struct{ Pid int }
	json.Unmarshal([]byte(reply), &m)
	out := [2]int{m.Pid, 0}
	eventually(t, "命令跑起来", func() bool { out[1] = childOf(m.Pid); return out[1] != 0 })
	return out
}

func TestWholeWay(t *testing.T) {
	r := newRig(t, false)
	p, raw := selfPin()
	pkg := pack(t, "package/bin/goose", raw, tar.TypeReg)
	r.back.pkg = serve(&pkg)
	r.is(Off)
	if st := r.Status(); st.API != 1 || st.Enabled || st.DeviceID != "dev-1" || st.DeviceName != "张三的电脑（Windows）" || st.Folder != "" || st.Download != nil {
		t.Fatalf("%+v", st)
	}
	r.never(100 * time.Millisecond) // 没打开就不连
	if st := r.Enable(); st.Phase != NeedDownload || !st.Enabled || st.Download == nil || st.Download.Total != p.packed {
		t.Fatalf("%+v", st)
	}
	r.never(100 * time.Millisecond) // 没下好也不连，也不自己下
	r.Download()
	l := r.back.next()
	want := obj{"ch": "ctl", "t": "hello", "api": 1.0, "deviceId": "dev-1", "deviceName": "张三的电脑（Windows）", "platform": "darwin-arm64", "clientVersion": "2027.1.1", "gooseVersion": "1.64.0"}
	if fmt.Sprint(l.hello) != fmt.Sprint(want) || l.auth != "Bearer tok-1|term" {
		t.Fatal(l.hello, l.auth)
	}
	mcp := l.open()
	r.is(Ready)
	if !strings.HasPrefix(mcp, "http://127.0.0.1:") || !strings.HasSuffix(mcp, "/mcp") {
		t.Error(mcp)
	}

	// 起 goose 用的几项；线的令牌不能让它看到
	envRaw, _ := os.ReadFile(filepath.Join(r.root(), "env.json"))
	var env []string
	json.Unmarshal(envRaw, &env)
	text := strings.Join(env, "\n")
	base := strings.TrimSuffix(mcp, "/mcp")
	for _, kv := range []string{"GOOSE_MODE=approve", "GOOSE_MODEL=公司模型", "GOOSE_PROVIDER=openai", "GOOSE_CONTEXT_LIMIT=1000000", "CONTEXT_FILE_NAMES=[\"rtqen-",
		"OPENAI_HOST=" + base[:strings.LastIndex(base, "/")], "OPENAI_BASE_PATH=" + base[strings.LastIndex(base, "/")+1:] + "/model/v1/chat/completions", "OPENAI_API_KEY="} {
		if !strings.Contains(text, "\n"+kv) && !strings.HasPrefix(text, kv) {
			t.Errorf("少了 %s", kv)
		}
	}
	if strings.Contains(text, testToken) || strings.Contains(text, "tok-1") {
		t.Error("线的令牌、登录令牌进了 goose 的环境变量")
	}
	starts, _ := os.ReadFile(filepath.Join(r.root(), "starts"))
	if got := strings.TrimSpace(string(starts)); got != filepath.Join(r.cfg.Dir, "u-1", "work")+"|0|0" {
		t.Error("goose 起来时当前文件夹要是我们自己的空文件夹，config 要是空的：", got)
	}

	// 来回：小的、很大的（要拆开），一字不差
	l.send(obj{"ch": "acp", "d": `{"hi":"你好"}`})
	if got := l.acp(); !strings.Contains(got, sumOf([]byte(`{"hi":"你好"}`))) {
		t.Error(got)
	}
	big := `{"x":"` + strings.Repeat("流", 400000) + `"}`
	cut := pieces(big, pieceChars)
	for i, d := range cut {
		if i == 1 { // 一条没发完，中间可以夹别的
			l.send(obj{"ch": "ctl", "t": "以后才有的"})
			l.send(obj{"ch": "ctl", "t": "ping"})
		}
		l.send(acpFrame{Ch: "acp", D: d, More: i < len(cut)-1})
	}
	if got := l.acp(); !strings.Contains(got, sumOf([]byte(big))) {
		t.Error("拼起来不一样：", got)
	}
	l.send(obj{"ch": "acp", "d": `{"do":"big","n":500000}`})
	if got := l.acp(); got != `{"big":"`+strings.Repeat("反", 500000)+`"}` {
		t.Error("拆开送回来不一样", len(got))
	}

	// 放规矩
	l.send(obj{"ch": "file", "t": "sync", "id": "f1", "files": []wantFile{item("rules.md", "规矩"), item("skills/a/SKILL.md", "技能")}})
	if m := l.want("need"); fmt.Sprint(m["paths"]) != "[rules.md skills/a/SKILL.md]" || m["id"] != "f1" || m["ch"] != "file" {
		t.Error(m)
	}
	l.send(obj{"ch": "file", "t": "put", "id": "f1", "path": "rules.md", "text": "规矩"})
	l.send(obj{"ch": "file", "t": "put", "id": "f1", "path": "skills/a/SKILL.md", "text": "技能"})
	l.want("done")
	_, after, _ := strings.Cut(text, `CONTEXT_FILE_NAMES=["`)
	name, _, _ := strings.Cut(after, `"]`)
	if raw, _ := os.ReadFile(filepath.Join(r.root(), "config", name)); string(raw) != "规矩" {
		t.Error("规矩没放在 goose 会读的那个名字上", name)
	}
	l.send(obj{"ch": "file", "t": "sync", "id": "f2", "files": []wantFile{item("skills/../../x/y", "x")}})
	if m := l.want("error"); m["id"] != "f2" || m["message"] == "" {
		t.Error(m)
	}

	// 文件夹：只能由人挑
	folder := func(path any) obj {
		l.send(obj{"ch": "ctl", "t": "folder", "id": "q", "path": path})
		return l.want("folder")
	}
	if m := folder(nil); m["ok"] != false || m["code"] != "FOLDER_REQUIRED" || m["id"] != "q" {
		t.Error(m)
	}
	if m := folder(r.dir); m["code"] != "FOLDER_GONE" {
		t.Error("后端给的路径不能认账", m)
	}
	r.pick = filepath.Join(r.dir, "资料")
	os.Mkdir(r.pick, 0o700)
	if st, err := r.PickFolder(); err != nil || st.Folder != r.pick || st.Phase != Ready {
		t.Error(st, err)
	}
	if m := folder(nil); m["ok"] != true || m["path"] != r.pick {
		t.Error(m)
	}
	picked := r.pick
	r.pick = r.dir // RTQEN 自己的上级
	if st, err := r.PickFolder(); err == nil || st.Folder != picked {
		t.Error("不能用的要说原因，原来的不变", st, err)
	}

	// 给界面的、写进日志的，都不能有密钥
	status, _ := json.Marshal(r.Status())
	_, key, _ := strings.Cut(text, "GOOSE_SERVER__SECRET_KEY=")
	key, _, _ = strings.Cut(key, "\n")
	for _, secret := range []string{testToken, key, base[strings.LastIndex(base, "/")+1:], "tok-1", "127.0.0.1"} {
		if strings.Contains(string(status), secret) || secret != "127.0.0.1" && strings.Contains(r.log(), secret) {
			t.Error("漏了密钥：", secret)
		}
	}

	// 关掉：告别、goose 没了、记住
	r.Disable()
	if m := l.want("bye"); m["code"] != "BYE" {
		t.Error(m)
	}
	l.over()
	if st := r.Status(); st.Phase != Off || st.Enabled {
		t.Error(st)
	}
	if c, err := net.Dial("tcp", strings.TrimPrefix(base[:strings.LastIndex(base, "/")], "http://")); err == nil {
		c.Close()
		t.Error("转发口还开着")
	}
	if s := loadSettings(r.settingsPath()); s.Enabled || s.Folder != picked {
		t.Error("没记住", s)
	}
}

// 命令跑到一半关掉、线断了、goose 自己崩了：命令都要真的没了。
func TestCommandsDieWithTheLink(t *testing.T) {
	if runtime.GOOS != "darwin" {
		t.Skip("Windows 上由系统的作业管，没有试过")
	}
	for name, how := range map[string]func(r *rig, l *fakeLink){
		"关掉开关": func(r *rig, l *fakeLink) { r.Disable() },
		"退出软件": func(r *rig, l *fakeLink) { r.Stop() },
		"退出登录": func(r *rig, l *fakeLink) { r.login("") },
		"线断了":  func(r *rig, l *fakeLink) { l.ws.Close() },
		"被顶下线": func(r *rig, l *fakeLink) {
			l.send(obj{"ch": "ctl", "t": "bye", "code": "LOGIN", "message": "在别处登录了"})
		},
		"goose 自己退了": func(r *rig, l *fakeLink) {
			time.Sleep(1200 * time.Millisecond) // 等它被记下来
			l.send(obj{"ch": "acp", "d": `{"do":"quit"}`})
		},
	} {
		t.Run(name, func(t *testing.T) {
			r := newRig(t, true)
			r.is(Off)
			r.Enable()
			l := r.back.next()
			l.open()
			r.is(Ready)
			l.send(obj{"ch": "acp", "d": `{"do":"run"}`})
			cmd := pids(t, l.acp())
			gpid, _ := os.ReadFile(filepath.Join(r.cfg.Dir, "u-1", "goose.pid"))
			began := time.Now()
			how(r, l)
			if name == "线断了" { // 收尾要一会儿（命令不肯停），这期间不能还说「就绪」
				time.Sleep(300 * time.Millisecond)
				if p := r.Status().Phase; p == Ready {
					t.Error("线都断了还说就绪")
				}
			}
			eventually(t, "命令要没了", func() bool { return !alive(cmd[0]) && !alive(cmd[1]) })
			var n int
			fmt.Sscan(string(gpid), &n)
			eventually(t, "goose 要没了", func() bool { return !alive(n) })
			if d := time.Since(began); d > 5*time.Second {
				t.Error("关得太慢", d)
			}
		})
	}
}

func TestReconnects(t *testing.T) {
	r := newRig(t, true)
	r.is(Off)
	r.Enable()
	first := r.back.next()
	mcp := first.open()
	r.is(Ready)
	first.ws.Close()
	second := r.back.next() // 换新的线、新的 goose、新的地址
	if again := second.open(); again == mcp {
		t.Error("重连以后要是一份新的")
	}
	r.is(Ready)
	raw, _ := os.ReadFile(filepath.Join(r.root(), "starts"))
	if n := strings.Count(string(raw), "\n"); n != 2 {
		t.Error("goose 应该起过两次", n)
	}
	second.send(obj{"ch": "ctl", "t": "bye", "code": "RESTART", "message": "换了模型"})
	r.back.next().open()
	r.is(Ready)
	// 本来就好好开着：再点一次打开不打断
	r.Enable()
	r.never(200 * time.Millisecond)
}

func TestByeCodes(t *testing.T) {
	for _, c := range []struct {
		code         string
		phase        Phase
		err          string
		enabled      bool
		retry, relog bool // 点「重试」、重新登录以后会不会再连
	}{
		{"LOGIN", SignedOut, "原话", false, false, true},
		{"NOT_ALLOWED", Failed, "原话", true, false, false},
		{"DEVICE", Failed, "原话", true, true, true},
		{"VERSION", Failed, sayOld, true, false, true},
		{"REPLACED", Failed, "原话", true, true, true},
		{"UNASKED", Failed, "原话", false, true, false},
	} {
		t.Run(c.code, func(t *testing.T) {
			r := newRig(t, true)
			r.is(Off)
			r.Enable()
			l := r.back.next()
			l.open()
			r.is(Ready)
			l.send(obj{"ch": "ctl", "t": "bye", "code": c.code, "message": "原话", "need": obj{"goose": "2"}})
			l.over()
			r.is(c.phase)
			if st := r.Status(); st.Error != c.err || st.Enabled != c.enabled {
				t.Errorf("%+v", st)
			}
			r.never(200 * time.Millisecond)
			r.AuthChanged() // 页面还拿着同一个令牌发请求：不算新登录
			r.never(100 * time.Millisecond)
			r.Enable()
			if c.retry {
				r.back.next()
				return
			}
			r.never(200 * time.Millisecond)
			r.login("tok-2")
			if c.relog {
				if l := r.back.next(); l.auth != "Bearer tok-2|term" {
					t.Error(l.auth)
				}
			} else {
				r.never(300 * time.Millisecond)
				r.is(c.phase)
			}
		})
	}
	// 没有权限的只挡那个人，换个人可以
	r := newRig(t, true)
	r.is(Off)
	r.Enable()
	r.back.next().send(obj{"ch": "ctl", "t": "bye", "code": "NOT_ALLOWED", "message": "不行"})
	r.is(Failed)
	r.back.mu.Lock()
	r.back.uid = "u-2"
	r.back.mu.Unlock()
	r.login("tok-2")
	r.is(Off) // 开关按人记，新来的人没开过
	r.Enable()
	r.back.next()
}

func TestRefusedAtTheDoor(t *testing.T) {
	r := newRig(t, true)
	r.back.deny = 403
	r.is(Off)
	r.Enable()
	r.never(300 * time.Millisecond)
	if d := r.settle(context.Background(), "tok-1", "u-1", result{status: 403}); d != 30*time.Second {
		t.Error("握手回 403 要 30 秒试一次", d)
	}
}

func TestBackoff(t *testing.T) {
	s := newService(Config{Auth: func() (string, string) { return "", "" }, Logf: t.Logf}, thisPinOr(t))
	var got []time.Duration
	for range 8 {
		got = append(got, s.settle(context.Background(), "", "", result{}))
	}
	for i, want := range []int{1, 2, 4, 8, 16, 30, 30, 30} {
		w := time.Duration(want) * time.Second
		if got[i] < w || got[i] > min(w*5/4+1, 30*time.Second) {
			t.Errorf("第 %d 次等 %v，应该 %v 左右", i+1, got[i], w)
		}
	}
	if d := s.settle(context.Background(), "", "", result{up: 61 * time.Second}); d > 2*time.Second {
		t.Error("用满一分钟以后应该从头算", d)
	}
	s.settle(context.Background(), "", "", result{})
	if d := s.settle(context.Background(), "", "", result{code: byeRestart, up: time.Second}); d > 10*time.Millisecond || d == 0 {
		t.Error("RESTART 马上重连", d)
	}
	if d := s.settle(context.Background(), "", "", result{code: byeRestart}); d < time.Second {
		t.Error("刚连上又叫重来，不能连个不停", d)
	}
}

func thisPinOr(t *testing.T) *pin { p, _ := selfPin(); return p }

func TestProtocolErrors(t *testing.T) {
	for name, bad := range map[string]any{
		"不是 JSON":  "你好",
		"不是对象":     "[1]",
		"空的":       "null",
		"不认识的通道":   obj{"ch": "别的"},
		"acp 没有内容": obj{"ch": "acp"},
		"一帧太大":     obj{"ch": "acp", "d": strings.Repeat("x", maxFrame)},
		"再来一次打招呼":  obj{"ch": "ctl", "t": "welcome", "linkToken": testToken, "model": obj{"provider": "openai", "name": "x"}},
	} {
		t.Run(name, func(t *testing.T) {
			r := newRig(t, true)
			r.is(Off)
			r.Enable()
			l := r.back.next()
			l.open()
			r.is(Ready)
			l.send(bad)
			if m := l.want("bye"); m["code"] != "PROTOCOL" {
				t.Error(m)
			}
			l.over()
			r.back.next() // 按退避重连
		})
	}
	t.Run("拼起来太大", func(t *testing.T) {
		r := newRig(t, true)
		r.is(Off)
		r.Enable()
		l := r.back.next()
		l.open()
		for range 18 {
			l.send(acpFrame{Ch: "acp", D: strings.Repeat("x", 1000000), More: true})
		}
		if m := l.want("bye"); m["code"] != "PROTOCOL" {
			t.Error(m)
		}
	})
	t.Run("二进制", func(t *testing.T) {
		r := newRig(t, true)
		r.is(Off)
		r.Enable()
		l := r.back.next()
		websocket.Message.Send(l.ws, []byte("{}"))
		if m := l.want("bye"); m["code"] != "PROTOCOL" {
			t.Error(m)
		}
	})
	t.Run("打招呼里的令牌不对", func(t *testing.T) {
		r := newRig(t, true)
		r.is(Off)
		r.Enable()
		l := r.back.next()
		l.send(obj{"ch": "ctl", "t": "welcome", "linkToken": "x\r\nEvil: 1", "model": obj{"provider": "openai", "name": "x"}})
		if m := l.want("bye"); m["code"] != "PROTOCOL" {
			t.Error(m)
		}
	})
}

// goose 处理得慢：先不读，不丢、不乱，慢完了接着来。
func TestSlowGoose(t *testing.T) {
	r := newRig(t, true)
	r.is(Off)
	r.Enable()
	l := r.back.next()
	l.open()
	r.is(Ready)
	l.send(obj{"ch": "acp", "d": `{"do":"nap","n":1500}`})
	var sums []string
	sent := make(chan struct{})
	for i := range 80 {
		sums = append(sums, sumOf([]byte(fmt.Sprintf(`{"i":%d,"x":"%s"}`, i, strings.Repeat("y", 900000)))))
	}
	go func() {
		defer close(sent)
		for i := range 80 { // 一共 72 MB，超过攒得下的 32 MB
			l.send(obj{"ch": "acp", "d": fmt.Sprintf(`{"i":%d,"x":"%s"}`, i, strings.Repeat("y", 900000))})
		}
	}()
	select {
	case <-sent:
		t.Error("goose 还没醒，不该全收下")
	case <-time.After(800 * time.Millisecond):
	}
	for i, want := range sums {
		if got := l.acp(); !strings.Contains(got, want) {
			t.Fatal("第几条不对：", i)
		}
	}
}

func TestSwappedProgramIsNotStarted(t *testing.T) {
	r := newRig(t, true)
	raw, _ := os.ReadFile(r.fetch.bin())
	raw[len(raw)/2] ^= 1
	os.WriteFile(r.fetch.bin(), raw, 0o700)
	r.is(Off)
	r.Enable()
	l := r.back.next()
	l.send(obj{"ch": "ctl", "t": "welcome", "linkToken": testToken, "model": obj{"provider": "openai", "name": "x"}})
	if m := l.want("failed"); !strings.Contains(m["message"].(string), "被改过") {
		t.Error(m)
	}
	l.over()
	r.is(Failed)
	if _, err := os.Stat(filepath.Join(r.root(), "starts")); err == nil {
		t.Fatal("被换过的程序还是起了")
	}
	r.back.pkg = func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(404) }
	if st := r.Enable(); st.Phase != Downloading && st.Phase != Failed {
		t.Error("重试应该是重新下", st)
	}
}

func TestGooseWillNotStart(t *testing.T) {
	r := newRig(t, true)
	r.extraEnv = map[string]string{"FAKE_GOOSE": "die"}
	r.is(Off)
	r.Enable()
	l := r.back.next()
	l.send(obj{"ch": "ctl", "t": "welcome", "linkToken": testToken, "model": obj{"provider": "openai", "name": "x"}})
	if m := l.want("failed"); !strings.Contains(m["message"].(string), "goose.log") {
		t.Error(m)
	}
	r.is(Failed)
	r.never(200 * time.Millisecond) // 停着，等用户点重试
	r.Enable()
	r.back.next()
}

// 半条消息、突然没了：不把半条交给后端。
func TestHalfMessage(t *testing.T) {
	r := newRig(t, true)
	r.is(Off)
	r.Enable()
	l := r.back.next()
	l.open()
	l.send(obj{"ch": "acp", "d": `{"do":"half"}`})
	if m := l.want("bye"); m["code"] != "BYE" {
		t.Error(m)
	}
	r.back.next()
}

func TestSignedOutAndCancel(t *testing.T) {
	r := newRig(t, false)
	r.is(Off)
	r.back.pkg = func(w http.ResponseWriter, q *http.Request) {
		w.Header().Set("Content-Length", "1000")
		w.Write(make([]byte, 400))
		w.(http.Flusher).Flush()
		<-q.Context().Done()
	}
	r.Enable()
	r.Download()
	eventually(t, "进度", func() bool { d := r.Status().Download; return d != nil && d.Done == 400 && d.Total == 1000 })
	if st := r.CancelDownload(); st.Phase != NeedDownload || st.Error != "" || st.Download.Done != 400 {
		t.Errorf("%+v %+v", st, st.Download)
	}
	r.Download()
	r.is(Downloading)
	r.login("")
	r.is(SignedOut)
	if st := r.Enable(); st.Enabled || st.Phase != SignedOut {
		t.Error("没登录不能开", st)
	}
	if st, _ := r.PickFolder(); st.Folder != "" {
		t.Error(st)
	}
	r.login("tok-3")
	r.is(NeedDownload) // 同一个人回来：开着的还开着，但不自己接着下
}

func TestUnsupported(t *testing.T) {
	s := newService(Config{Auth: func() (string, string) { return "t", "" }, Logf: t.Logf}, nil)
	go s.Run()
	defer s.Stop()
	for _, st := range []Status{s.Status(), s.Enable(), s.Download()} {
		if st.Phase != Unsupported {
			t.Error(st)
		}
	}
}
