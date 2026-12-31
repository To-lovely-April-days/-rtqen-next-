package localgoose

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

const (
	probeEvery = 100 * time.Millisecond
	settleFor  = 1 * time.Second         // 关掉对话的连接以后，等 goose 自己把命令停下来最多多久
	termGrace  = 1500 * time.Millisecond // 请它退出以后等多久，再不退就硬关
	logMax     = 5 << 20
)

// endpoint 是连 goose 要用的。密钥每次启动都换，只留在本软件的内存里：不写盘、不进日志、不给页面。
type endpoint struct {
	addr   string // 127.0.0.1:端口
	secret string
}

// String 不让密钥跟着 %v 进日志。
func (e endpoint) String() string   { return e.addr }
func (e endpoint) GoString() string { return e.addr }

// launcher 是起 goose 要的几样。
type launcher struct {
	bin     string
	base    string // 这个账号的数据文件夹：root 是 goose 自己的（设置、会话），work 是它待着的空文件夹
	timeout time.Duration
	logf    func(string, ...any)
}

func (l *launcher) logPath() string { return filepath.Join(l.base, "goose.log") }
func (l *launcher) config() string  { return filepath.Join(l.base, "root", "config") }

// prepare 每次起之前把文件夹收拾干净：
//   - root/config 整个删掉（「一直允许」的旧记录、上次的规矩和技能都在里面），对话在 root/data，不动；
//   - work 换成空的：goose 会执行当前文件夹里的插件，不问就跑，所以绝不能是用户的工作文件夹。
func (l *launcher) prepare(ctx context.Context) error {
	reapStale(filepath.Join(l.base, "goose.pid"), l.bin, l.logf) // 上次软件被强行关掉，留下没人管的那一份
	for _, d := range []string{l.config(), filepath.Join(l.base, "work")} {
		if err := patient(ctx, func() error { return os.RemoveAll(d) }); err != nil {
			return fmt.Errorf("上次留下的文件清不掉：%s", explain(err))
		}
		if err := os.MkdirAll(d, 0o700); err != nil {
			return fmt.Errorf("本机助手的文件夹建不了：%s", explain(err))
		}
	}
	if err := patient(ctx, l.blockCatalog); err != nil {
		return fmt.Errorf("本机助手的文件夹建不了：%s", explain(err))
	}
	return nil
}

// blockCatalog 不让 goose 换模型清单。goose 1.64.0 一起来就去 models.dev 下一份清单，下完当场换上，
// 正好碰上第一次新开对话时它会把自己锁死，从此开不了对话。没有开关能关掉；在它放清单的地方占一个空文件，
// 清单存不下，就走不到换的那一步。后端那边是 server/app/goose/runner.py 的 block_model_catalog。
func (l *launcher) blockCatalog() error {
	at := filepath.Join(l.base, "root", "data", "model_catalog")
	if st, err := os.Lstat(at); err == nil && st.Mode().IsRegular() {
		return nil
	}
	if err := os.RemoveAll(at); err != nil { // 以前下过的，只是缓存
		return err
	}
	if err := os.MkdirAll(filepath.Dir(at), 0o700); err != nil {
		return err
	}
	return os.WriteFile(at, nil, 0o600)
}

// process 是起着的一个 goose。
type process struct {
	cmd     *exec.Cmd
	ep      endpoint
	exited  chan struct{}
	waitErr error
	group   procGroup
	family  *family
	pidFile string
	once    sync.Once
}

// stop 关掉它和它起的全部命令。叫之前先把对话的连接关掉，goose 会自己停下正在跑的命令。
func (p *process) stop() {
	p.once.Do(func() {
		p.family.settle(settleFor, p.exited)
		p.family.look()
		p.group.terminate()
		select {
		case <-p.exited:
		case <-time.After(termGrace):
		}
		p.group.kill()
		<-p.exited
		p.family.kill() // 命令在自己的进程组里，只杀 goose 的话它们会接着跑完
		os.Remove(p.pidFile)
	})
}

func newSecret() string {
	b := make([]byte, 32)
	rand.Read(b)
	return hex.EncodeToString(b)
}

func freePort() (int, error) {
	l, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		return 0, err
	}
	defer l.Close()
	return l.Addr().(*net.TCPAddr).Port, nil
}

// launch 起一个，等到能用。端口正好被别的程序抢了就换一个再来一次。
func (l *launcher) launch(ctx context.Context, env map[string]string) (*process, error) {
	var last error
	for range 2 {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		port, err := freePort()
		if err != nil {
			return nil, fmt.Errorf("本机没有可用的端口：%w", err)
		}
		p, err := l.spawn(ctx, port, env)
		if err != nil {
			return nil, err
		}
		if last = l.waitReady(ctx, p); last == nil {
			return p, nil
		}
		p.stop()
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
	}
	return nil, fmt.Errorf("本机助手没能起来（%w），细节在 %s", last, l.logPath())
}

func (l *launcher) spawn(ctx context.Context, port int, env map[string]string) (*process, error) {
	if st, err := os.Stat(l.logPath()); err == nil && st.Size() > logMax {
		os.Rename(l.logPath(), l.logPath()+".old")
	}
	out, err := os.OpenFile(l.logPath(), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		return nil, fmt.Errorf("本机助手的日志写不了：%s", explain(err))
	}
	defer out.Close() // 子进程已经拿到自己的那一份

	p := &process{ep: endpoint{addr: fmt.Sprintf("127.0.0.1:%d", port), secret: newSecret()}, exited: make(chan struct{}),
		pidFile: filepath.Join(l.base, "goose.pid")}
	err = patient(ctx, func() error {
		// 密钥走环境变量，不放在命令行参数里（参数本机别的账号也看得到）
		p.cmd = exec.Command(l.bin, "serve", "--host", "127.0.0.1", "--port", fmt.Sprint(port))
		p.cmd.Dir = filepath.Join(l.base, "work")
		p.cmd.Env = buildEnv(os.Environ(), env, filepath.Join(l.base, "root"), p.ep.secret)
		p.cmd.Stdout, p.cmd.Stderr = out, out
		return p.group.start(p.cmd)
	})
	if err != nil {
		return nil, fmt.Errorf("本机助手启动不了：%s", explain(err))
	}
	os.WriteFile(p.pidFile, []byte(fmt.Sprint(p.cmd.Process.Pid)), 0o600)
	p.family = watchFamily(p.cmd.Process.Pid, p.exited)
	go func() {
		p.waitErr = p.cmd.Wait()
		close(p.exited)
	}()
	return p, nil
}

func (l *launcher) waitReady(ctx context.Context, p *process) error {
	ctx, cancel := context.WithTimeout(ctx, l.timeout)
	defer cancel()
	client := &http.Client{Timeout: 2 * time.Second, Transport: &http.Transport{Proxy: nil, DisableKeepAlives: true}}
	for {
		if code := get(ctx, client, "http://"+p.ep.addr+"/status"); code == http.StatusOK {
			// 不带密钥去敲对话那个口，必须被挡住：挡不住说明密钥没生效，本机上谁都能指使它，宁可不用
			if code := get(ctx, client, "http://"+p.ep.addr+"/acp"); code != http.StatusUnauthorized {
				return fmt.Errorf("它没有核对密钥（回了 %d）", code)
			}
			select {
			case <-p.exited: // 回话的不是它（端口被别人占了，它自己已经退了）
				return fmt.Errorf("它自己退了：%v", p.waitErr)
			default:
				return nil
			}
		}
		select {
		case <-p.exited:
			return fmt.Errorf("它自己退了：%v", p.waitErr)
		case <-ctx.Done():
			return errors.New("等了太久没反应")
		case <-time.After(probeEvery):
		}
	}
}

func get(ctx context.Context, c *http.Client, url string) int {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return 0
	}
	resp, err := c.Do(req)
	if err != nil {
		return 0
	}
	resp.Body.Close()
	return resp.StatusCode
}

// 交给 goose 的系统环境变量只有这些。本软件自己的（RTQEN_ 开头的）、用户给自己装的 goose 设的（GOOSE_、OPENAI_……）都不带。
var passEnv = map[string]bool{
	"PATH": true, "HOME": true, "LANG": true, "LC_ALL": true, "LC_CTYPE": true, "TZ": true, "TMPDIR": true, "USER": true,
	"LOGNAME": true, "SHELL": true, "HTTP_PROXY": true, "HTTPS_PROXY": true, "SSL_CERT_FILE": true, "SSL_CERT_DIR": true,
	// Windows
	"SYSTEMROOT": true, "SYSTEMDRIVE": true, "WINDIR": true, "COMSPEC": true, "PATHEXT": true, "TEMP": true, "TMP": true,
	"USERPROFILE": true, "USERNAME": true, "HOMEDRIVE": true, "HOMEPATH": true, "APPDATA": true, "LOCALAPPDATA": true,
	"PROGRAMDATA": true, "PROGRAMFILES": true, "PROGRAMFILES(X86)": true, "PROGRAMW6432": true, "COMMONPROGRAMFILES": true,
	"NUMBER_OF_PROCESSORS": true, "PROCESSOR_ARCHITECTURE": true, "OS": true, "PSMODULEPATH": true,
}

func buildEnv(system []string, extra map[string]string, root, secret string) []string {
	var out []string
	for _, kv := range system {
		if k, _, ok := strings.Cut(kv, "="); ok && passEnv[strings.ToUpper(k)] {
			out = append(out, kv)
		}
	}
	for k, v := range extra {
		out = append(out, k+"="+v)
	}
	// 这几项放最后：同名的以最后一个为准，外面改不了
	return append(out,
		"GOOSE_MODE=approve", // 跑命令、改文件每次都停下来问；问不问由后端定
		"GOOSE_PATH_ROOT="+root,
		"GOOSE_SERVER__SECRET_KEY="+secret,
		"GOOSE_DISABLE_KEYRING=1",      // 不碰这台电脑的钥匙串
		"NO_PROXY=127.0.0.1,localhost", // 找本机这个软件不能绕去系统设的代理
		"no_proxy=127.0.0.1,localhost",
	)
}

// modelEnv 接模型的那几项：goose 只看得到本机转发口，真的地址和密钥不在这台电脑上。
func modelEnv(goos string, w *welcome, f *forwarder, rulesName string) map[string]string {
	env := map[string]string{
		"GOOSE_PROVIDER":     w.Model.Provider,
		"GOOSE_MODEL":        w.Model.Name,
		"CONTEXT_FILE_NAMES": `["` + rulesName + `"]`,
		"OPENAI_HOST":        "http://" + f.addr,
		"OPENAI_BASE_PATH":   f.path + modelTail,
		"OPENAI_API_KEY":     f.token,
	}
	if w.Model.ContextLimit > 0 {
		env["GOOSE_CONTEXT_LIMIT"] = fmt.Sprint(w.Model.ContextLimit)
	}
	if goos == "windows" {
		env["GOOSE_SHELL"] = "powershell" // 默认的 cmd 遇到换行只跑第一行（源码里看到的，没在 Windows 上试）
	}
	return env
}
