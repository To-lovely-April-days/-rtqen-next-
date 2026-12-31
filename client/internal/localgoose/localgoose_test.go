package localgoose

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
)

// 测试程序自己也能扮成假的 goose：带着 FAKE_GOOSE 这一项被起来时就当 goose（见 TestMain）。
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
	f, _ := os.OpenFile(filepath.Join(root, "starts"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	fmt.Fprintln(f, args[4])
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
	mux.HandleFunc("/acp", func(w http.ResponseWriter, r *http.Request) {
		if mode != "open" && r.URL.Query().Get("token") != secret {
			w.WriteHeader(401)
		}
	})
	mux.HandleFunc("/quit", func(w http.ResponseWriter, r *http.Request) { os.Exit(4) })
	http.ListenAndServe(net.JoinHostPort("127.0.0.1", args[4]), mux)
}

func newTest(t *testing.T, mode string) *Manager {
	t.Helper()
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	m := New(exe, t.TempDir())
	m.StartTimeout = 5 * time.Second
	m.restartWait = 10 * time.Millisecond
	m.Logf = t.Logf
	t.Cleanup(m.Stop)
	return m
}

func up(m *Manager) bool {
	ep, ok := m.Endpoint()
	return ok && get(context.Background(), &http.Client{Timeout: time.Second}, "http://"+ep.Addr+"/status") == 200
}

func eventually(t *testing.T, what string, f func() bool) {
	t.Helper()
	for end := time.Now().Add(8 * time.Second); time.Now().Before(end); time.Sleep(20 * time.Millisecond) {
		if f() {
			return
		}
	}
	t.Fatalf("等了 8 秒：%s", what)
}

func TestBundledPath(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("路径按写测试的系统的斜杠来")
	}
	for _, c := range [][4]string{
		{"/Applications/RTQEN.app/Contents/MacOS/RTQEN", "darwin", "arm64", "/Applications/RTQEN.app/Contents/Helpers/goose-arm64"},
		{"/Applications/RTQEN.app/Contents/MacOS/RTQEN", "darwin", "amd64", "/Applications/RTQEN.app/Contents/Helpers/goose-amd64"},
		{"/dl/RTQEN/RTQEN.exe", "windows", "amd64", "/dl/RTQEN/goose/goose.exe"},
		{"/build/rtqen", "darwin", "arm64", "/build/goose/goose"}, // 没打包成 .app 的
		{"/build/rtqen", "linux", "amd64", "/build/goose/goose"},
	} {
		if got := bundled(c[0], c[1], c[2]); got != c[3] {
			t.Errorf("%s/%s：%s，应该是 %s", c[1], c[2], got, c[3])
		}
	}
}

func TestFindOnlyTakesBundledOrOverride(t *testing.T) {
	dir := t.TempDir()
	exe := filepath.Join(dir, "rtqen")
	if _, err := find("", exe, "linux", "amd64"); err != ErrNotBundled {
		t.Fatalf("没带 goose 应该说没带：%v", err)
	}
	bin := filepath.Join(dir, "goose", "goose")
	os.MkdirAll(filepath.Dir(bin), 0o755)
	os.WriteFile(bin, []byte("x"), 0o644)
	if _, err := find("", exe, "linux", "amd64"); err != ErrNotBundled {
		t.Fatalf("不能执行的不算：%v", err)
	}
	os.Chmod(bin, 0o755)
	if got, err := find("", exe, "linux", "amd64"); err != nil || got != bin {
		t.Fatalf("%s %v", got, err)
	}
	if _, err := find(filepath.Join(dir, "没有这个"), exe, "linux", "amd64"); err != ErrNotBundled {
		t.Fatalf("另指的找不到时不能悄悄用自带的：%v", err)
	}
}

func TestStartStop(t *testing.T) {
	m := newTest(t, "ok")
	t.Setenv("RTQEN_PRIVATE", "别带过去")
	t.Setenv("OPENAI_API_KEY", "用户自己的")
	if s := m.Status(); s.Phase != Off {
		t.Fatal(s)
	}
	env := map[string]string{"FAKE_GOOSE": "ok", "GOOSE_PROVIDER": "openai", "GOOSE_PATH_ROOT": "/别处"}
	if err := m.Start(context.Background(), "u-1", env); err != nil {
		t.Fatal(err)
	}
	ep, ok := m.Endpoint()
	if !ok || !up(m) || !strings.HasPrefix(ep.Addr, "127.0.0.1:") || len(ep.Secret) != 64 {
		t.Fatal("没起来", ep)
	}
	if strings.Contains(fmt.Sprintf("%v %s", ep, ep), ep.Secret) {
		t.Fatal("密钥会跟着进日志")
	}
	if raw, _ := json.Marshal(m.Status()); strings.Contains(string(raw), ep.Secret) {
		t.Fatal("状态里有密钥")
	}
	raw, _ := os.ReadFile(filepath.Join(m.UserDir("u-1"), "root", "env.json"))
	var got []string
	json.Unmarshal(raw, &got)
	for _, kv := range got {
		if strings.HasPrefix(kv, "RTQEN_") || strings.HasPrefix(kv, "OPENAI_API_KEY") {
			t.Errorf("不该交给 goose：%s", kv)
		}
	}
	if !slices.Contains(got, "GOOSE_PROVIDER=openai") || !slices.Contains(got, "GOOSE_PATH_ROOT="+filepath.Join(m.UserDir("u-1"), "root")) {
		t.Errorf("该带的没带：%v", got)
	}
	// 同一个账号再开：还是原来那份
	if err := m.Start(context.Background(), "u-1", env); err != nil {
		t.Fatal(err)
	}
	if again, _ := m.Endpoint(); again != ep {
		t.Error("同一个账号不该重起")
	}
	// 换了账号：原来那份关掉，数据分开，密钥是新的
	if err := m.Start(context.Background(), "u-2", env); err != nil {
		t.Fatal(err)
	}
	if other, _ := m.Endpoint(); other.Secret == ep.Secret || get(context.Background(), http.DefaultClient, "http://"+ep.Addr+"/status") == 200 && other.Addr != ep.Addr {
		t.Error("换了账号，原来那份还在，或者密钥没换")
	}
	if _, err := os.Stat(filepath.Join(m.UserDir("u-2"), "work")); err != nil {
		t.Error(err)
	}
	m.Stop()
	if _, ok := m.Endpoint(); ok || m.Status().Phase != Off {
		t.Error("关了以后还有地址")
	}
	if _, err := os.Stat(filepath.Join(m.UserDir("u-2"), "goose.pid")); err == nil {
		t.Error("关了以后没收拾记号文件")
	}
	m.Stop() // 再关一次没事
}

func TestBadUser(t *testing.T) {
	m := newTest(t, "ok")
	for _, id := range []string{"", "../x", "a/b", `a\b`} {
		if m.Start(context.Background(), id, nil) == nil {
			t.Errorf("%q 不该能用", id)
		}
	}
}

func TestDiesAtOnce(t *testing.T) {
	m := newTest(t, "die")
	err := m.Start(context.Background(), "u", map[string]string{"FAKE_GOOSE": "die"})
	if err == nil || !strings.Contains(err.Error(), "goose.log") {
		t.Fatal(err)
	}
	if s := m.Status(); s.Phase != Failed || s.Error == "" {
		t.Fatal(s)
	}
}

func TestRefusesWhenSecretIsNotChecked(t *testing.T) {
	m := newTest(t, "open")
	err := m.Start(context.Background(), "u", map[string]string{"FAKE_GOOSE": "open"})
	if err == nil || !strings.Contains(err.Error(), "没有核对密钥") {
		t.Fatal(err)
	}
}

func TestRestartsWithNewSecret(t *testing.T) {
	m := newTest(t, "ok")
	var mu sync.Mutex
	var seen []Endpoint
	m.OnReady = func(e Endpoint) { mu.Lock(); seen = append(seen, e); mu.Unlock() }
	if err := m.Start(context.Background(), "u", map[string]string{"FAKE_GOOSE": "ok"}); err != nil {
		t.Fatal(err)
	}
	first, _ := m.Endpoint()
	http.Get("http://" + first.Addr + "/quit")
	eventually(t, "自己退了要再起来", func() bool { e, ok := m.Endpoint(); return ok && e != first && up(m) })
	mu.Lock()
	defer mu.Unlock()
	if len(seen) != 2 || seen[0].Secret == seen[1].Secret {
		t.Fatalf("每次起来都要换密钥：%v", len(seen))
	}
}

func TestStopWhileRestarting(t *testing.T) {
	m := newTest(t, "ok")
	m.restartWait = time.Hour
	if err := m.Start(context.Background(), "u", map[string]string{"FAKE_GOOSE": "ok"}); err != nil {
		t.Fatal(err)
	}
	ep, _ := m.Endpoint()
	http.Get("http://" + ep.Addr + "/quit")
	eventually(t, "发现它退了", func() bool { return m.Status().Phase == Starting })
	done := make(chan struct{})
	go func() { m.Stop(); close(done) }()
	select {
	case <-done:
	case <-time.After(3 * time.Second):
		t.Fatal("等着再起的时候关不掉")
	}
}

// 第一次起、还没等到它能用的时候就要关（用户刚点开就退出软件）：马上关掉，不能等到起的那一头等够了时间；
// 排在后面还没轮到的那次起也一起作罢，不能关完又冒出来一份。
func TestStopWhileFirstStart(t *testing.T) {
	m := newTest(t, "hang")
	m.StartTimeout = 20 * time.Second
	env := map[string]string{"FAKE_GOOSE": "hang"}
	errs := make(chan error, 2)
	go func() { errs <- m.Start(context.Background(), "u", env) }()
	starts := filepath.Join(m.UserDir("u"), "root", "starts")
	eventually(t, "假 goose 起来", func() bool { _, err := os.Stat(starts); return err == nil })
	raw, err := os.ReadFile(filepath.Join(m.UserDir("u"), "goose.pid"))
	if err != nil {
		t.Fatal(err)
	}
	go func() { errs <- m.Start(context.Background(), "u-2", env) }()
	time.Sleep(200 * time.Millisecond) // 让第二次排上队

	done := make(chan struct{})
	go func() { m.Stop(); close(done) }()
	select {
	case <-done:
	case <-time.After(3 * time.Second):
		t.Fatal("正在起的时候关不掉")
	}
	for range 2 {
		select {
		case err := <-errs:
			if !errors.Is(err, ErrStopped) {
				t.Errorf("应该说已经关掉了：%v", err)
			}
		case <-time.After(3 * time.Second):
			t.Fatal("关了以后，起的那一头还没回来")
		}
	}
	if s := m.Status(); s.Phase != Off || s.Error != "" {
		t.Errorf("用户自己关的不算起不来：%+v", s)
	}
	if n, _ := os.ReadFile(starts); strings.Count(string(n), "\n") != 1 {
		t.Errorf("关了以后又起了一次：%q", n)
	}
	if _, err := os.Stat(filepath.Join(m.UserDir("u-2"), "root", "starts")); err == nil {
		t.Error("排队的那次关了以后还是起了")
	}
	if runtime.GOOS != "windows" {
		if out, _ := exec.Command("ps", "-p", string(raw), "-o", "stat=").Output(); len(out) > 0 {
			t.Errorf("goose 还留着：%s", out)
		}
	}
	// 关过以后还能再开
	if err := m.Start(context.Background(), "u", map[string]string{"FAKE_GOOSE": "ok"}); err != nil || !up(m) {
		t.Fatal("关过以后开不了了：", err)
	}
}

func TestReapsWhatACrashLeftBehind(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Windows 上由系统的作业管")
	}
	m := newTest(t, "ok")
	base := m.UserDir("u")
	os.MkdirAll(filepath.Join(base, "root"), 0o700)
	os.MkdirAll(filepath.Join(base, "work"), 0o700)
	p, err := m.spawn(base, 0, map[string]string{"FAKE_GOOSE": "ok"}) // 当作上次留下的
	if err != nil {
		t.Fatal(err)
	}
	if err := m.Start(context.Background(), "u", map[string]string{"FAKE_GOOSE": "ok"}); err != nil {
		t.Fatal(err)
	}
	select {
	case <-p.exited:
	case <-time.After(3 * time.Second):
		p.group.kill()
		t.Fatal("上次留下的还在")
	}
	// 编号对应的是别的程序：不能动它
	other := exec.Command("sleep", "30")
	other.Start()
	defer other.Process.Kill()
	pidFile := filepath.Join(t.TempDir(), "goose.pid")
	os.WriteFile(pidFile, []byte(fmt.Sprint(other.Process.Pid)), 0o600)
	reapStale(pidFile, m.Bin, t.Logf)
	time.Sleep(100 * time.Millisecond)
	if out, _ := exec.Command("ps", "-p", fmt.Sprint(other.Process.Pid), "-o", "stat=").Output(); len(out) == 0 || strings.HasPrefix(string(out), "Z") {
		t.Fatal("把别的程序关了")
	}
}

// 真的 goose（仓库里 spike/goose 装的那份，或者 RTQEN_GOOSE_BIN 指的）；没有就跳过。
func TestRealGoose(t *testing.T) {
	bin := os.Getenv("RTQEN_GOOSE_BIN")
	if bin == "" {
		hits, _ := filepath.Glob("../../../spike/goose/node_modules/@aaif/goose-binary-*/bin/goose*")
		if len(hits) == 0 {
			t.Skip("这台电脑上没有真的 goose")
		}
		bin, _ = filepath.Abs(hits[0])
	}
	m := New(bin, t.TempDir())
	m.Logf = t.Logf
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Cleanup(m.Stop)
	if err := m.Start(context.Background(), "u", map[string]string{"GOOSE_PROVIDER": "openai", "GOOSE_MODEL": "x", "OPENAI_HOST": "http://127.0.0.1:9", "OPENAI_API_KEY": "x"}); err != nil {
		t.Fatal(err)
	}
	ep, _ := m.Endpoint()
	// 带着密钥开得了 WebSocket，带错的开不了
	for token, want := range map[string]string{ep.Secret: "101", "wrong": "401"} {
		c, err := net.Dial("tcp", ep.Addr)
		if err != nil {
			t.Fatal(err)
		}
		fmt.Fprintf(c, "GET /acp?token=%s HTTP/1.1\r\nHost: %s\r\nConnection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n", token, ep.Addr)
		c.SetReadDeadline(time.Now().Add(5 * time.Second))
		line, _ := bufio.NewReader(c).ReadString('\n')
		c.Close()
		if !strings.Contains(line, " "+want+" ") {
			t.Errorf("应该回 %s：%q", want, line)
		}
	}
	if _, err := os.Stat(filepath.Join(m.UserDir("u"), "root", "data")); err != nil {
		t.Error("数据没放在这个账号的文件夹里：", err)
	}
	if left, _ := os.ReadDir(home); len(left) > 0 {
		t.Errorf("往个人文件夹里放了东西：%v", left)
	}
	began := time.Now()
	m.Stop()
	if get(context.Background(), http.DefaultClient, "http://"+ep.Addr+"/status") != 0 {
		t.Error("关了还在")
	}
	t.Logf("关掉用了 %v", time.Since(began))
}
