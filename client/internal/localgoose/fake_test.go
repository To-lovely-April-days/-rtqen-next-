package localgoose

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"golang.org/x/net/websocket"
)

// 测试程序自己也能扮成假的 goose：带着 FAKE_GOOSE 这一项被起来时就当 goose。
// 假 goose 把自己收到的环境变量记在 GOOSE_PATH_ROOT/env.json 里。
func TestMain(m *testing.M) {
	if mode := os.Getenv("FAKE_GOOSE"); mode != "" {
		fakeGoose(mode)
		return
	}
	os.Exit(m.Run())
}

func fakeGoose(mode string) {
	args := os.Args[1:] // serve --host 127.0.0.1 --port N
	if len(args) != 5 || args[0] != "serve" || args[2] != "127.0.0.1" {
		fmt.Println("参数不对", args)
		os.Exit(2)
	}
	root, secret := os.Getenv("GOOSE_PATH_ROOT"), os.Getenv("GOOSE_SERVER__SECRET_KEY")
	raw, _ := json.Marshal(os.Environ())
	os.WriteFile(filepath.Join(root, "env.json"), raw, 0o600)
	cwd, _ := os.Getwd()
	inCwd, _ := os.ReadDir(cwd)
	inConfig, _ := os.ReadDir(filepath.Join(root, "config"))
	f, _ := os.OpenFile(filepath.Join(root, "starts"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	fmt.Fprintf(f, "%s|%d|%d\n", cwd, len(inCwd), len(inConfig))
	f.Close()
	if mode == "die" {
		os.Exit(3)
	}
	if mode == "hang" { // 起来了，可是一直不开口
		time.Sleep(time.Minute)
		os.Exit(5)
	}
	mux := http.NewServeMux()
	mux.HandleFunc("/status", func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, "ok") })
	talk := websocket.Server{Handler: func(ws *websocket.Conn) {
		ws.MaxPayloadBytes = 64 << 20
		for {
			b, err := recvText(ws)
			if err != nil {
				return
			}
			var m struct {
				Do string
				N  int
			}
			json.Unmarshal(b, &m)
			switch m.Do {
			case "quit":
				os.Exit(4)
			case "big": // 回一条很大的，带中文
				sendText(ws, []byte(`{"big":"`+strings.Repeat("反", m.N)+`"}`))
			case "half": // 不是 JSON
				sendText(ws, []byte(`{"a":`))
			case "nap":
				time.Sleep(time.Duration(m.N) * time.Millisecond)
			case "run": // 像真的 goose 一样，命令在自己的进程组里；连接断了也不停它
				c := exec.Command("/bin/sh", "-c", "sleep 300 & sleep 300; echo x")
				ownGroup(c)
				c.Start()
				sendText(ws, encode(map[string]int{"pid": c.Process.Pid}))
			default:
				sendText(ws, encode(map[string]any{"len": len(b), "sum": sumOf(b)}))
			}
		}
	}}
	mux.HandleFunc("/acp", func(w http.ResponseWriter, r *http.Request) {
		if mode != "open" && r.URL.Query().Get("token") != secret {
			w.WriteHeader(401)
			return
		}
		if r.Header.Get("Upgrade") != "" {
			talk.ServeHTTP(w, r)
		}
	})
	http.ListenAndServe(net.JoinHostPort("127.0.0.1", args[4]), mux)
}

func eventually(t *testing.T, what string, f func() bool) {
	t.Helper()
	for end := time.Now().Add(10 * time.Second); time.Now().Before(end); time.Sleep(20 * time.Millisecond) {
		if f() {
			return
		}
	}
	t.Fatalf("等了 10 秒：%s", what)
}

// selfPin 把测试程序自己当成 goose 时该有的样子。
var selfPin = sync.OnceValues(func() (*pin, []byte) {
	exe, _ := os.Executable()
	raw, err := os.ReadFile(exe)
	if err != nil {
		panic(err)
	}
	h := sha256.Sum256(raw)
	return &pin{platform: "darwin-arm64", bin: "goose", size: int64(len(raw)), sha256: hex.EncodeToString(h[:]), packed: 1000}, raw
})

// pack 打一个和官方包一样样子的压缩包。
func pack(t *testing.T, name string, body []byte, kind byte) []byte {
	t.Helper()
	var out bytes.Buffer
	z, _ := gzip.NewWriterLevel(&out, gzip.BestSpeed)
	w := tar.NewWriter(z)
	w.WriteHeader(&tar.Header{Name: "package/package.json", Mode: 0o644, Size: 2, Typeflag: tar.TypeReg})
	w.Write([]byte("{}"))
	h := &tar.Header{Name: name, Mode: 0o755, Typeflag: kind}
	if kind == tar.TypeReg {
		h.Size = int64(len(body))
	} else {
		h.Linkname = "/bin/sh"
	}
	w.WriteHeader(h)
	if kind == tar.TypeReg {
		w.Write(body)
	}
	w.Close()
	z.Close()
	return out.Bytes()
}

// ---- 假后端 ----

type fakeBack struct {
	t     *testing.T
	srv   *httptest.Server
	links chan *fakeLink
	mu    sync.Mutex
	deny  int // 不为 0：握手就回这个
	pkg   http.HandlerFunc
	seen  []*http.Request // 模型、工具那两条收到的
	body  []string
	uid   string
}

type fakeLink struct {
	t     *testing.T
	ws    *websocket.Conn
	auth  string
	hello map[string]any
	gone  chan struct{}
	in    chan map[string]any // 除了 ping
	pings chan struct{}
}

func newBack(t *testing.T) *fakeBack {
	b := &fakeBack{t: t, links: make(chan *fakeLink, 20), uid: "u-1"}
	mux := http.NewServeMux()
	ws := websocket.Server{
		Handshake: func(c *websocket.Config, r *http.Request) error { return nil },
		Handler: func(ws *websocket.Conn) {
			l := &fakeLink{t: t, ws: ws, auth: ws.Request().Header.Get("Authorization") + "|" + ws.Request().Header.Get("X-Terminal-Id"),
				gone: make(chan struct{}), in: make(chan map[string]any, 10000), pings: make(chan struct{}, 1000)}
			ws.MaxPayloadBytes = maxFrame
			b.links <- l
			defer close(l.gone)
			defer close(l.in)
			for {
				raw, err := recvText(ws)
				if err != nil {
					return
				}
				var m map[string]any
				if json.Unmarshal(raw, &m) != nil {
					t.Errorf("线上收到的不是 JSON：%.80s", raw)
					return
				}
				if m["t"] == "ping" {
					l.pings <- struct{}{}
					continue
				}
				l.in <- m
			}
		},
	}
	mux.HandleFunc("GET "+linkPath, func(w http.ResponseWriter, r *http.Request) {
		b.mu.Lock()
		deny := b.deny
		b.mu.Unlock()
		if r.Header.Get("Origin") != linkOrigin || deny != 0 {
			w.WriteHeader(max(deny, 403))
			return
		}
		ws.ServeHTTP(w, r)
	})
	mux.HandleFunc("GET /api/local-goose/package/1.64.0/{platform}", func(w http.ResponseWriter, r *http.Request) { b.pkg(w, r) })
	b.srv = httptest.NewServer(mux)
	t.Cleanup(b.srv.Close)
	return b
}

func (b *fakeBack) host() string { return strings.TrimPrefix(b.srv.URL, "http://") }

func (b *fakeBack) next() *fakeLink {
	b.t.Helper()
	select {
	case l := <-b.links:
		l.hello = l.want("hello")
		return l
	case <-time.After(10 * time.Second):
		b.t.Fatal("客户端没有连上来")
		return nil
	}
}

func (l *fakeLink) get() map[string]any {
	l.t.Helper()
	select {
	case m, ok := <-l.in:
		if !ok {
			l.t.Fatal("线断了，还在等消息")
		}
		return m
	case <-time.After(20 * time.Second):
		l.t.Fatal("等了 20 秒没有消息")
	}
	return nil
}

func (l *fakeLink) want(kind string) map[string]any {
	l.t.Helper()
	m := l.get()
	if m["t"] != kind {
		l.t.Fatalf("应该是 %s：%v", kind, m)
	}
	return m
}

func (l *fakeLink) send(v any) {
	l.t.Helper()
	if s, ok := v.(string); ok {
		websocket.Message.Send(l.ws, s)
		return
	}
	websocket.Message.Send(l.ws, string(encode(v)))
}

type obj = map[string]any

const testToken = "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789"

// open 走完开头：welcome → ready → up。
func (l *fakeLink) open() (mcp string) {
	l.t.Helper()
	l.send(obj{"ch": "ctl", "t": "welcome", "linkId": "l1", "linkToken": testToken, "model": obj{"provider": "openai", "name": "公司模型", "contextLimit": 1000000}})
	m := l.want("ready")
	l.send(obj{"ch": "ctl", "t": "up"})
	return m["mcpUrl"].(string)
}

// acp 收一条完整的对话消息。
func (l *fakeLink) acp() string {
	l.t.Helper()
	var s strings.Builder
	for {
		m := l.get()
		if m["ch"] != "acp" {
			l.t.Fatalf("应该是 acp：%v", m)
		}
		d := m["d"].(string)
		if len([]rune(d)) > pieceChars {
			l.t.Fatal("一段太长")
		}
		s.WriteString(d)
		if m["more"] != true {
			return s.String()
		}
	}
}

func (l *fakeLink) over() {
	l.t.Helper()
	select {
	case <-l.gone:
	case <-time.After(10 * time.Second):
		l.t.Fatal("线应该断了")
	}
}

// ---- 一整套：总管 + 假后端 + 假 goose ----

type rig struct {
	*Service
	t    *testing.T
	back *fakeBack
	dir  string
	mu   sync.Mutex
	tok  string
	pick string
	logs strings.Builder
}

func newRig(t *testing.T, installed bool) *rig {
	t.Helper()
	p, raw := selfPin()
	r := makeRig(t, p, map[string]string{"FAKE_GOOSE": "ok"})
	if installed {
		os.MkdirAll(r.fetch.dir, 0o700)
		if err := os.WriteFile(r.fetch.bin(), raw, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	return r.begin()
}

func makeRig(t *testing.T, p *pin, extraEnv map[string]string) *rig {
	t.Helper()
	r := &rig{t: t, back: newBack(t), dir: t.TempDir(), tok: "tok-1"}
	if real, err := filepath.EvalSymlinks(r.dir); err == nil {
		r.dir = real
	}
	r.Service = newService(Config{
		Dir: filepath.Join(r.dir, "own", "goose"), BinDir: filepath.Join(r.dir, "own", "bin"), Own: []string{filepath.Join(r.dir, "own")},
		DeviceID: "dev-1", DeviceName: "张三的电脑（Windows）", ClientVersion: "2027.1.1",
		Auth: func() (string, string) { r.mu.Lock(); defer r.mu.Unlock(); return r.tok, "term" },
		Who: func(_ context.Context, token, _ string) (string, error) {
			r.back.mu.Lock()
			defer r.back.mu.Unlock()
			if r.back.uid == "" {
				return "", errors.New("还不知道")
			}
			return r.back.uid, nil
		},
		Dial: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, "tcp", r.back.host())
		},
		Host: r.back.host,
		Source: func(context.Context) (Source, error) {
			return Source{Client: http.DefaultClient, Base: r.back.srv.URL, Token: r.token(), Terminal: "term"}, nil
		},
		Choose: func(string) string { r.mu.Lock(); defer r.mu.Unlock(); return r.pick },
		Logf: func(f string, a ...any) {
			r.mu.Lock()
			defer r.mu.Unlock()
			fmt.Fprintf(&r.logs, f+"\n", a...)
		},
	}, p)
	r.firstGap, r.fetch.wait = 20*time.Millisecond, 5*time.Millisecond
	r.backoff = r.firstGap
	r.extraEnv = extraEnv
	os.MkdirAll(filepath.Join(r.dir, "own"), 0o700)
	return r
}

func (r *rig) begin() *rig {
	go r.Run()
	r.t.Cleanup(func() {
		r.Stop()
		if r.t.Failed() {
			r.t.Log(r.log())
		}
	})
	return r
}

func (r *rig) token() string { r.mu.Lock(); defer r.mu.Unlock(); return r.tok }
func (r *rig) log() string   { r.mu.Lock(); defer r.mu.Unlock(); return r.logs.String() }

func (r *rig) login(token string) {
	r.mu.Lock()
	r.tok = token
	r.mu.Unlock()
	r.AuthChanged()
}

func (r *rig) is(p Phase) {
	r.t.Helper()
	eventually(r.t, "样子变成 "+string(p), func() bool { return r.Status().Phase == p })
}

// never 这段时间里不该再连上来。
func (r *rig) never(d time.Duration) {
	r.t.Helper()
	select {
	case <-r.back.links:
		r.t.Fatal("不该再连")
	case <-time.After(d):
	}
}

func (r *rig) root() string { return filepath.Join(r.cfg.Dir, "u-1", "root") }

func readAll(r io.Reader) string { b, _ := io.ReadAll(r); return string(b) }
