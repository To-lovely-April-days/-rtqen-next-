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
	"regexp"
	"strings"
	"sync"
	"time"
)

// Phase 是本机这份 goose 现在的样子。
type Phase string

const (
	Off      Phase = "off"      // 没开
	Starting Phase = "starting" // 正在起
	Running  Phase = "running"  // 能用
	Failed   Phase = "failed"   // 起不来，或者一起来就退
)

const (
	defaultStartTimeout = 30 * time.Second // 第一次跑，杀毒软件可能要先把整个程序看一遍
	probeEvery          = 100 * time.Millisecond
	stopGrace           = 5 * time.Second
	maxRestarts         = 5               // 连着退这么多次就不再自己起了
	steadyAfter         = 1 * time.Minute // 稳稳跑过这么久，前面退过几次不再算
	logMax              = 5 << 20
)

// ErrStopped 还没起好就被关掉了（退出软件、退出登录、换了人）。
var ErrStopped = errors.New("本机助手已经关掉了")

// Status 给界面和日志看的。里面没有端口和密钥。
type Status struct {
	Phase Phase  `json:"phase"`
	Error string `json:"error,omitempty"` // 给用户看的一句话
}

// Endpoint 是连它要用的。密钥每次启动都换，只留在本软件的内存里：不写盘、不进日志、不经本机入口给页面。
type Endpoint struct {
	Addr   string // 127.0.0.1:端口
	Secret string
}

// ACP 是对话用的 WebSocket 地址（goose 认的是地址里的 token）。
func (e Endpoint) ACP() string { return "ws://" + e.Addr + "/acp?token=" + e.Secret }

// String 不让密钥跟着 %v 进日志。
func (e Endpoint) String() string { return e.Addr }

// Manager 管着一份 goose。同一时间只有一个账号的那份在跑。
type Manager struct {
	Bin          string        // goose 程序在哪
	Dir          string        // 数据放在哪；每个账号在下面各有一个文件夹
	StartTimeout time.Duration // 等它能用最多多久；0 用默认的
	Logf         func(format string, args ...any)
	// OnReady 每次起来（包括自己退了又起来的）叫一次，带着这一次的地址和密钥。
	OnReady func(Endpoint)

	op sync.Mutex // 起和停一次只做一件

	mu     sync.Mutex
	phase  Phase
	err    string
	user   string
	ep     Endpoint
	cancel context.CancelFunc
	done   chan struct{}
	// life 到下一次 Stop 为止。Stop 先结束它，正在起的、排队等着起的都马上作罢，不用等它们把 op 让出来。
	life    context.Context
	endLife context.CancelFunc

	restartWait time.Duration // 退了以后第一次隔多久再起；测试里调小
}

// New 建一个还没开的。
func New(bin, dir string) *Manager {
	m := &Manager{Bin: bin, Dir: dir, Logf: func(string, ...any) {}, phase: Off, restartWait: time.Second}
	m.life, m.endLife = context.WithCancel(context.Background())
	return m
}

// Status 现在的样子。
func (m *Manager) Status() Status {
	m.mu.Lock()
	defer m.mu.Unlock()
	return Status{Phase: m.phase, Error: m.err}
}

// Endpoint 现在能用的地址；没在跑返回 false。
func (m *Manager) Endpoint() (Endpoint, bool) {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.ep, m.phase == Running
}

var safeUser = regexp.MustCompile(`^[A-Za-z0-9-]{1,64}$`)

// UserDir 这个账号的数据文件夹：root 是 goose 自己的（设置、会话），work 是默认的工作文件夹。
func (m *Manager) UserDir(userID string) string { return filepath.Join(m.Dir, userID) }

// Start 给这个账号起一份，等到能用再返回。已经在跑同一个账号的就直接返回；是别的账号的先关掉。
// 等的时候被 Stop 了，返回 ErrStopped。
// env 是接模型用的那几项（GOOSE_PROVIDER、OPENAI_HOST……），由调用的人给。
func (m *Manager) Start(ctx context.Context, userID string, env map[string]string) error {
	if !safeUser.MatchString(userID) {
		return errors.New("还不知道现在登录的是谁")
	}
	m.mu.Lock()
	life := m.life // 排队之前就拿：排队时被 Stop 了也算
	m.mu.Unlock()
	ctx, cancelStart := context.WithCancel(ctx)
	defer cancelStart()
	defer context.AfterFunc(life, cancelStart)()

	m.op.Lock()
	defer m.op.Unlock()
	if life.Err() != nil {
		return ErrStopped
	}
	m.mu.Lock()
	same := m.user == userID && m.phase == Running
	m.mu.Unlock()
	if same {
		return nil
	}
	m.stop()

	base := m.UserDir(userID)
	for _, d := range []string{base, filepath.Join(base, "root"), filepath.Join(base, "work")} {
		if err := os.MkdirAll(d, 0o700); err != nil {
			return m.fail(fmt.Errorf("本机助手的文件夹建不了：%w", err))
		}
	}
	reapStale(filepath.Join(base, "goose.pid"), m.Bin, m.Logf) // 上次软件被强行关掉，留下没人管的那一份

	m.mu.Lock()
	m.phase, m.err, m.user = Starting, "", userID
	m.mu.Unlock()
	p, err := m.launch(ctx, base, env)
	if err != nil && life.Err() != nil {
		m.stop() // 是要它关的，不算起不来
		return ErrStopped
	}
	if err != nil {
		return m.fail(err)
	}
	rctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	m.mu.Lock()
	m.cancel, m.done = cancel, done
	m.mu.Unlock()
	m.ready(p)
	go m.watch(rctx, done, p, base, env)
	return nil
}

func (m *Manager) fail(err error) error {
	m.mu.Lock()
	m.phase, m.err, m.ep = Failed, err.Error(), Endpoint{}
	m.mu.Unlock()
	m.Logf("本机助手：%v", err)
	return err
}

func (m *Manager) ready(p *process) {
	m.mu.Lock()
	m.phase, m.err, m.ep = Running, "", p.ep
	m.mu.Unlock()
	m.Logf("本机助手起来了：%s", p.ep.Addr)
	if m.OnReady != nil {
		m.OnReady(p.ep)
	}
}

// Stop 关掉（没开着就什么都不做）。软件退出、退出登录时都要叫。
// 正在起的也马上停：macOS 退出软件时是在主线程上叫的，不能等它起完。
func (m *Manager) Stop() {
	m.mu.Lock()
	m.endLife()
	m.life, m.endLife = context.WithCancel(context.Background())
	m.mu.Unlock()
	m.op.Lock()
	defer m.op.Unlock()
	m.stop()
}

func (m *Manager) stop() {
	m.mu.Lock()
	cancel, done := m.cancel, m.done
	m.cancel, m.done = nil, nil
	m.mu.Unlock()
	if cancel != nil {
		cancel()
		<-done
	}
	m.mu.Lock()
	m.phase, m.err, m.user, m.ep = Off, "", "", Endpoint{}
	m.mu.Unlock()
}

// watch 守着它：自己退了就隔一会儿再起（每次都是新的端口和密钥），退得太勤就不起了。
func (m *Manager) watch(ctx context.Context, done chan struct{}, p *process, base string, env map[string]string) {
	defer close(done)
	exits := 0
	for {
		began := time.Now()
		select {
		case <-ctx.Done():
			p.stop()
			return
		case <-p.exited:
		}
		p.stop() // 它起过的命令可能还在，一起收拾
		if time.Since(began) >= steadyAfter {
			exits = 0
		}
		for {
			exits++
			m.mu.Lock()
			m.phase, m.ep = Starting, Endpoint{}
			m.mu.Unlock()
			if exits > maxRestarts {
				m.fail(errors.New("本机助手一打开就退出，先不再试了。细节在 " + filepath.Join(base, "goose.log")))
				return
			}
			m.Logf("本机助手自己退了（%v），第 %d 次再起", p.waitErr, exits)
			select {
			case <-ctx.Done():
				return
			case <-time.After(m.restartWait << (exits - 1)):
			}
			next, err := m.launch(ctx, base, env)
			if ctx.Err() != nil {
				if next != nil {
					next.stop()
				}
				return
			}
			if err == nil {
				p = next
				m.ready(p)
				break
			}
			m.Logf("本机助手：%v", err)
		}
	}
}

// process 是起着的一个 goose。
type process struct {
	cmd     *exec.Cmd
	ep      Endpoint
	exited  chan struct{}
	waitErr error
	group   procGroup
	pidFile string
	once    sync.Once
}

func (p *process) stop() {
	p.once.Do(func() {
		p.group.terminate()
		select {
		case <-p.exited:
		case <-time.After(stopGrace):
		}
		p.group.kill()
		<-p.exited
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
func (m *Manager) launch(ctx context.Context, base string, env map[string]string) (*process, error) {
	var last error
	for range 2 {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		port, err := freePort()
		if err != nil {
			return nil, fmt.Errorf("本机没有可用的端口：%w", err)
		}
		p, err := m.spawn(base, port, env)
		if err != nil {
			return nil, err
		}
		if last = m.waitReady(ctx, p); last == nil {
			return p, nil
		}
		p.stop()
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
	}
	return nil, fmt.Errorf("本机助手没能起来（%w），细节在 %s", last, filepath.Join(base, "goose.log"))
}

func (m *Manager) spawn(base string, port int, env map[string]string) (*process, error) {
	logPath := filepath.Join(base, "goose.log")
	if st, err := os.Stat(logPath); err == nil && st.Size() > logMax {
		os.Rename(logPath, logPath+".old")
	}
	out, err := os.OpenFile(logPath, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		return nil, err
	}
	defer out.Close() // 子进程已经拿到自己的那一份

	p := &process{ep: Endpoint{Addr: fmt.Sprintf("127.0.0.1:%d", port), Secret: newSecret()}, exited: make(chan struct{}),
		pidFile: filepath.Join(base, "goose.pid")}
	// 密钥走环境变量，不放在命令行参数里（参数本机别的账号也看得到）
	p.cmd = exec.Command(m.Bin, "serve", "--host", "127.0.0.1", "--port", fmt.Sprint(port))
	p.cmd.Dir = filepath.Join(base, "work")
	p.cmd.Env = buildEnv(os.Environ(), env, filepath.Join(base, "root"), p.ep.Secret)
	p.cmd.Stdout, p.cmd.Stderr = out, out
	if err := p.group.start(p.cmd); err != nil {
		return nil, fmt.Errorf("本机助手启动不了：%w", err)
	}
	os.WriteFile(p.pidFile, []byte(fmt.Sprint(p.cmd.Process.Pid)), 0o600)
	go func() {
		p.waitErr = p.cmd.Wait()
		close(p.exited)
	}()
	return p, nil
}

func (m *Manager) waitReady(ctx context.Context, p *process) error {
	limit := m.StartTimeout
	if limit <= 0 {
		limit = defaultStartTimeout
	}
	ctx, cancel := context.WithTimeout(ctx, limit)
	defer cancel()
	client := &http.Client{Timeout: 2 * time.Second, Transport: &http.Transport{Proxy: nil, DisableKeepAlives: true}}
	for {
		if code := get(ctx, client, "http://"+p.ep.Addr+"/status"); code == http.StatusOK {
			// 不带密钥去敲对话那个口，必须被挡住：挡不住说明密钥没生效，本机上谁都能指使它，宁可不用
			if code := get(ctx, client, "http://"+p.ep.Addr+"/acp"); code != http.StatusUnauthorized {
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
		"GOOSE_PATH_ROOT="+root,
		"GOOSE_SERVER__SECRET_KEY="+secret,
		"GOOSE_DISABLE_KEYRING=1",      // 不碰这台电脑的钥匙串
		"NO_PROXY=127.0.0.1,localhost", // 找本机这个软件不能绕去系统设的代理
		"no_proxy=127.0.0.1,localhost",
	)
}
