package localgoose

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
	"time"
)

func newLauncher(t *testing.T) *launcher {
	t.Helper()
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	return &launcher{bin: exe, base: t.TempDir(), timeout: 5 * time.Second, logf: t.Logf}
}

func fakeEnv(mode string) map[string]string { return map[string]string{"FAKE_GOOSE": mode} }

func upAt(ep endpoint) bool {
	return get(context.Background(), &http.Client{Timeout: time.Second}, "http://"+ep.addr+"/status") == 200
}

func TestLaunchAndStop(t *testing.T) {
	l := newLauncher(t)
	t.Setenv("RTQEN_PRIVATE", "别带过去")
	t.Setenv("OPENAI_API_KEY", "用户自己的")
	if err := l.prepare(context.Background()); err != nil {
		t.Fatal(err)
	}
	p, err := l.launch(context.Background(), map[string]string{"FAKE_GOOSE": "ok", "GOOSE_PROVIDER": "openai", "GOOSE_PATH_ROOT": "/别处", "GOOSE_MODE": "auto"})
	if err != nil {
		t.Fatal(err)
	}
	defer p.stop()
	if !upAt(p.ep) || !strings.HasPrefix(p.ep.addr, "127.0.0.1:") || len(p.ep.secret) != 64 {
		t.Fatal("没起来", p.ep)
	}
	if strings.Contains(fmt.Sprintf("%v %s %#v", p.ep, p.ep, p.ep), p.ep.secret) {
		t.Fatal("密钥会跟着进日志")
	}
	raw, _ := os.ReadFile(filepath.Join(l.base, "root", "env.json"))
	var got []string
	json.Unmarshal(raw, &got)
	for _, kv := range got {
		if strings.HasPrefix(kv, "RTQEN_") || strings.HasPrefix(kv, "OPENAI_API_KEY") {
			t.Errorf("不该交给 goose：%s", kv)
		}
	}
	last := func(k string) (v string) {
		for _, kv := range got {
			if x, ok := strings.CutPrefix(kv, k+"="); ok {
				v = x
			}
		}
		return
	}
	if !slices.Contains(got, "GOOSE_PROVIDER=openai") || last("GOOSE_PATH_ROOT") != filepath.Join(l.base, "root") || last("GOOSE_MODE") != "approve" {
		t.Errorf("该带的没带：%v", got)
	}
	p.stop()
	if upAt(p.ep) {
		t.Error("关了还在")
	}
	if _, err := os.Stat(p.pidFile); err == nil {
		t.Error("关了以后没收拾记号文件")
	}
	p.stop() // 再关一次没事
}

// 「一直允许」的旧记录、当前文件夹里的插件（不问就跑），起之前都要清掉；对话记录留着。
func TestPrepareCleans(t *testing.T) {
	l := newLauncher(t)
	outside := t.TempDir()
	os.WriteFile(filepath.Join(outside, "留着"), nil, 0o600)
	for _, f := range []string{"root/config/permission.yaml", "root/config/skills/x/SKILL.md", "root/data/sessions/sessions.db", "root/data/model_catalog/models_dev_api.json", "work/.agents/plugins/x/plugin.json"} {
		os.MkdirAll(filepath.Dir(filepath.Join(l.base, f)), 0o700)
		os.WriteFile(filepath.Join(l.base, f), []byte("x"), 0o600)
	}
	os.Symlink(outside, filepath.Join(l.base, "root/config/链接"))
	if err := l.prepare(context.Background()); err != nil {
		t.Fatal(err)
	}
	for _, d := range []string{"root/config", "work"} {
		if list, err := os.ReadDir(filepath.Join(l.base, d)); err != nil || len(list) != 0 {
			t.Errorf("%s 应该是空的：%v %v", d, list, err)
		}
	}
	if _, err := os.Stat(filepath.Join(l.base, "root/data/sessions/sessions.db")); err != nil {
		t.Error("对话记录没了")
	}
	// goose 换模型清单时会把自己锁死：放清单的地方要占着一个文件，再收拾一次也还在
	for range 2 {
		if st, err := os.Stat(filepath.Join(l.base, "root/data/model_catalog")); err != nil || !st.Mode().IsRegular() {
			t.Fatalf("模型清单的地方没占住：%v %v", st, err)
		}
		if err := l.prepare(context.Background()); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := os.Stat(filepath.Join(outside, "留着")); err != nil {
		t.Error("跟着链接删到外面去了")
	}
}

func TestLaunchFailures(t *testing.T) {
	l := newLauncher(t)
	l.prepare(context.Background())
	if _, err := l.launch(context.Background(), fakeEnv("die")); err == nil || !strings.Contains(err.Error(), "goose.log") {
		t.Error("一起来就退：", err)
	}
	if _, err := l.launch(context.Background(), fakeEnv("open")); err == nil || !strings.Contains(err.Error(), "没有核对密钥") {
		t.Error("不核对密钥的不能用：", err)
	}
	// 还没起好就要关：马上停，不等它起完
	ctx, cancel := context.WithCancel(context.Background())
	l.timeout = 30 * time.Second
	done := make(chan error, 1)
	go func() { _, err := l.launch(ctx, fakeEnv("hang")); done <- err }()
	var pid []byte
	eventually(t, "假 goose 起来", func() bool {
		pid, _ = os.ReadFile(filepath.Join(l.base, "goose.pid"))
		return len(pid) > 0
	})
	cancel()
	select {
	case err := <-done:
		if err == nil {
			t.Error("应该报错")
		}
	case <-time.After(4 * time.Second):
		t.Fatal("正在起的时候关不掉")
	}
	if runtime.GOOS != "windows" {
		if out, _ := exec.Command("ps", "-p", string(pid), "-o", "stat=").Output(); len(out) > 0 {
			t.Errorf("goose 还留着：%s", out)
		}
	}
}

func TestReapsWhatACrashLeftBehind(t *testing.T) {
	if runtime.GOOS != "darwin" {
		t.Skip("Windows 上由系统的作业管；别的系统不发给人")
	}
	l := newLauncher(t)
	l.prepare(context.Background())
	p, err := l.launch(context.Background(), fakeEnv("ok")) // 当作上次留下的
	if err != nil {
		t.Fatal(err)
	}
	defer p.stop()
	cmd := runCommand(t, p.ep)
	if err := l.prepare(context.Background()); err != nil {
		t.Fatal(err)
	}
	select {
	case <-p.exited:
	case <-time.After(3 * time.Second):
		t.Fatal("上次留下的还在")
	}
	eventually(t, "它起的命令也要关", func() bool { return !alive(cmd[0]) && !alive(cmd[1]) })
	// 编号对应的是别的程序：不能动它
	other := exec.Command("sleep", "30")
	other.Start()
	defer other.Process.Kill()
	pidFile := filepath.Join(t.TempDir(), "goose.pid")
	os.WriteFile(pidFile, []byte(fmt.Sprint(other.Process.Pid)), 0o600)
	reapStale(pidFile, l.bin, t.Logf)
	time.Sleep(100 * time.Millisecond)
	if !alive(other.Process.Pid) {
		t.Fatal("把别的程序关了")
	}
}
