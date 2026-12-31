package localgoose

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"sync"
	"time"
	"unicode"

	"golang.org/x/net/websocket"
)

const (
	linkPath   = apiPrefix + "/link"
	linkOrigin = "rtqen://client" // 后端只认这个来历；网页改不了自己的 Origin

	defaultPing = 20 * time.Second
	silentLimit = 60 * time.Second  // 这么久什么都没收到就当断了
	sendLimit   = 60 * time.Second  // 发一帧最多这么久
	startLimit  = 110 * time.Second // 从收到 welcome 到 goose 能用；后端最多等 120 秒
	greetLimit  = 30 * time.Second
	upLimit     = 120 * time.Second
	byeLimit    = time.Second
)

// 断开的原因，和 docs/本机助手接口.md 2.5 的表一样。
const (
	byeLogin      = "LOGIN"
	byeNotAllowed = "NOT_ALLOWED"
	byeDevice     = "DEVICE"
	byeVersion    = "VERSION"
	byeReplaced   = "REPLACED"
	byeRestart    = "RESTART"
	byeProtocol   = "PROTOCOL"
	byeUnasked    = "UNASKED"
	byeBye        = "BYE"
)

// result 是一根线怎么结束的。
type result struct {
	code    string        // 后端（或者自己）说的原因；空的是没说就断了
	message string        // 后端给人看的话
	status  int           // 握手没过时对面回了几号
	failed  string        // goose 没起来：给用户看的话
	swapped bool          // 没起来是因为程序被换过：要重新下
	up      time.Duration // 能用了多久；0 是没到能用
	err     error
}

// link 是一根线，用一次就扔。一根线 = goose 的一次运行。
type link struct {
	dial            func(ctx context.Context, network, addr string) (net.Conn, error) // 经公司通道
	host            string                                                            // 公司服务器在通道里的地址
	token, terminal string
	hello           map[string]any
	fetch           *fetcher
	base            string // 这个账号的数据文件夹
	folder          func(asked *string) map[string]any
	phase           func(Phase)
	logf            func(string, ...any)
	ping            time.Duration
	extraEnv        map[string]string // 只有测试用

	end    context.CancelFunc
	once   sync.Once
	res    result
	parts  *parts
	out    *queue // 发给后端的
	toACP  *queue // 后端发来、要交给 goose 的
	toFile *queue // 后端发来的规矩和技能
	mu     sync.Mutex
	upAt   time.Time
	sent   bool // ready 发了
}

// parts 是起好的那一套。
type parts struct {
	proc  *process
	fwd   *forwarder
	ws    *websocket.Conn // 连 goose 的
	conn  net.Conn
	rules *rules
}

// close 按说好的顺序关：先断对话的连接（goose 会自己停下命令），再关转发口，再关 goose 和它起的命令。
func (p *parts) close() {
	if p.ws != nil {
		t := time.AfterFunc(300*time.Millisecond, func() { p.conn.Close() }) // 它不收了，说再见也会卡住
		p.ws.Close()
		t.Stop()
	}
	if p.fwd != nil {
		p.fwd.close()
	}
	if p.proc != nil {
		p.proc.stop()
	}
}

func (l *link) finish(r result) {
	l.once.Do(func() {
		l.res = r
		l.end()
	})
}

// run 连上、起 goose、来回传话，一直到断。ctx 结束就是要它关。返回的时候 goose 一定已经关干净了。
func (l *link) run(parent context.Context) result {
	raw, err := l.dial(parent, "tcp", l.host)
	if err != nil {
		return result{err: err}
	}
	header := http.Header{"Authorization": {"Bearer " + l.token}}
	if l.terminal != "" {
		header.Set("X-Terminal-Id", l.terminal)
	}
	ws, status, err := openWS(parent, raw, "ws://"+l.host+linkPath, linkOrigin, header)
	if err != nil {
		return result{err: err, status: status}
	}
	ws.MaxPayloadBytes = maxFrame

	ctx, cancel := context.WithCancel(parent)
	defer cancel()
	l.end = cancel
	l.out, l.toACP, l.toFile = newQueue(queueMax), newQueue(queueMax), newQueue(queueMax)

	wrote := make(chan struct{})
	go l.write(ws, raw, wrote)
	l.out.first(ctl("hello", l.hello))
	go l.keepAlive(ctx)
	greeted := make(chan *welcome, 1)
	read := make(chan struct{})
	go func() { defer close(read); l.read(ctx, ws, raw, greeted) }()

	select {
	case <-ctx.Done():
	case <-time.After(greetLimit):
		l.finish(result{err: errors.New("公司服务器没有打招呼")})
	case w := <-greeted:
		l.phase(Starting)
		if p, err := l.start(ctx, w); err != nil {
			if ctx.Err() == nil {
				l.out.first(ctl("failed", map[string]any{"message": err.Error()}))
				l.finish(result{failed: err.Error(), swapped: errors.Is(err, errSwapped)})
			}
		} else {
			l.serve(ctx, p)
		}
	}

	// ---- 收尾 ----
	l.finish(result{code: byeBye}) // 走到这里还没有结论，就是上面要它关
	l.phase(Linking)               // 收尾要一两秒，这期间不能还说「就绪」：界面会让人接着发
	var bye []byte
	switch l.res.code {
	case byeBye:
		if l.res.err == nil && l.res.message == "" {
			bye = ctl("bye", map[string]any{"code": byeBye, "message": "RTQEN 关掉了本机助手"})
		}
	case byeProtocol:
		if l.res.message == "" {
			bye = ctl("bye", map[string]any{"code": byeProtocol, "message": l.res.err.Error()})
		}
	case "":
		if l.res.err == errGooseGone {
			bye = ctl("bye", map[string]any{"code": byeBye, "message": errGooseGone.Error()})
		}
	}
	l.out.close(bye)
	l.toACP.close(nil)
	l.toFile.close(nil)
	raw.SetWriteDeadline(time.Now().Add(byeLimit))
	if l.parts != nil {
		l.parts.close()
	}
	select {
	case <-wrote:
	case <-time.After(byeLimit):
	}
	raw.Close()
	<-read
	r := l.res
	l.mu.Lock()
	if !l.upAt.IsZero() {
		r.up = time.Since(l.upAt)
	}
	l.mu.Unlock()
	return r
}

var errGooseGone = errors.New("本机助手自己退了")

func (l *link) protocol(why string) {
	l.logf("本机助手：公司服务器发来的不对：%s", why)
	l.finish(result{code: byeProtocol, err: errors.New(why)})
}

func (l *link) write(ws *websocket.Conn, raw net.Conn, done chan struct{}) {
	defer close(done)
	for {
		b, ok := l.out.pop()
		if !ok {
			return
		}
		l.out.mu.Lock()
		closing := l.out.closed
		l.out.mu.Unlock()
		if closing {
			raw.SetWriteDeadline(time.Now().Add(byeLimit))
		} else {
			raw.SetWriteDeadline(time.Now().Add(sendLimit))
		}
		if err := sendText(ws, b); err != nil {
			l.finish(result{err: fmt.Errorf("发不出去：%w", err)})
			return
		}
	}
}

func (l *link) keepAlive(ctx context.Context) {
	every := l.ping
	if every <= 0 {
		every = defaultPing
	}
	t := time.NewTicker(every)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			l.out.first(ctl("ping", nil))
		}
	}
}

var linkTokenText = regexp.MustCompile(`^[0-9a-f]{64}$`)

func (l *link) read(ctx context.Context, ws *websocket.Conn, raw net.Conn, greeted chan<- *welcome) {
	var join joiner
	welcomed := false
	asking := make(chan struct{}, 8)
	for {
		raw.SetReadDeadline(time.Now().Add(silentLimit))
		b, err := recvText(ws)
		if errors.Is(err, websocket.ErrFrameTooLarge) {
			l.protocol("一帧太大")
			return
		} else if errors.Is(err, errNotText) {
			l.protocol(err.Error())
			return
		} else if err != nil {
			l.finish(result{err: fmt.Errorf("线断了：%w", err)})
			return
		}
		var f inFrame
		if err := json.Unmarshal(b, &f); err != nil {
			l.protocol("不是说好的格式")
			return
		}
		switch f.Ch {
		case "acp":
			if f.D == nil {
				l.protocol("acp 里没有内容")
				return
			}
			msg, done, err := join.add(*f.D, f.More)
			if err != nil {
				l.protocol(err.Error())
				return
			}
			if done && !l.toACP.push([]byte(msg)) {
				return
			}
		case "file":
			if !l.toFile.push(b) {
				return
			}
		case "ctl":
			switch f.T {
			case "ping":
			case "welcome":
				if welcomed || !linkTokenText.MatchString(f.LinkToken) || f.Model.Name == "" || f.Model.Provider == "" ||
					strings.ContainsFunc(f.Model.Name+f.Model.Provider, unicode.IsControl) {
					l.protocol("welcome 不对")
					return
				}
				welcomed = true
				greeted <- &welcome{LinkID: f.LinkID, LinkToken: f.LinkToken, Model: f.Model}
			case "up":
				l.mu.Lock()
				ok := l.sent && l.upAt.IsZero()
				if ok {
					l.upAt = time.Now()
				}
				l.mu.Unlock()
				if ok {
					l.phase(Ready)
				}
			case "bye":
				if f.Code == "" {
					f.Code = byeBye
				}
				msg := oneLine(f.Message)
				if msg == "" {
					msg = "公司服务器断开了本机助手"
				}
				l.logf("本机助手：公司服务器说断开：%s（%s）", oneLine(f.Code), msg)
				l.finish(result{code: f.Code, message: msg})
				return
			case "folder":
				select { // 网络盘可能很久没反应，不能堵着别的消息
				case asking <- struct{}{}:
				case <-ctx.Done():
					return
				}
				go func() {
					defer func() { <-asking }()
					a := l.folder(f.Path)
					a["id"] = f.ID
					l.out.first(ctl("folder", a))
				}()
			default:
				l.logf("本机助手：不认识的消息 %q", oneLine(f.T))
			}
		default:
			l.protocol("不认识的通道")
			return
		}
	}
}

// oneLine 后端给的话要显示给人、写进日志：去掉控制字符，太长就截断。
func oneLine(s string) string {
	s = strings.TrimSpace(strings.Map(func(r rune) rune {
		if unicode.IsControl(r) {
			return ' '
		}
		return r
	}, s))
	if r := []rune(s); len(r) > 300 {
		s = string(r[:300]) + "…"
	}
	return s
}

// start 核对程序、收拾文件夹、开转发口、起 goose、连上它。中途不成的，已经起的都收掉。
func (l *link) start(ctx context.Context, w *welcome) (p *parts, err error) {
	ctx, cancel := context.WithTimeout(ctx, startLimit)
	defer cancel()
	p = &parts{}
	defer func() {
		if err != nil {
			p.close()
			if errors.Is(err, context.DeadlineExceeded) {
				err = errors.New("本机助手等了太久没起来，可能是杀毒软件在检查。过一会儿再试。")
			}
		}
	}()
	if err := l.fetch.verifyBin(ctx); err != nil {
		return p, err
	}
	run := &launcher{bin: l.fetch.bin(), base: l.base, timeout: 50 * time.Second, logf: l.logf}
	if err := run.prepare(ctx); err != nil {
		return p, err
	}
	p.rules = &rules{dir: run.config(), name: "rtqen-" + newSecret()[:16] + ".md"}
	if p.fwd, err = newForwarder(w.LinkToken, l.host, l.dial, l.logf); err != nil {
		return p, fmt.Errorf("本机没有可用的端口：%w", err)
	}
	env := modelEnv(runtime.GOOS, w, p.fwd, p.rules.name)
	for k, v := range l.extraEnv {
		env[k] = v
	}
	if p.proc, err = run.launch(ctx, env); err != nil {
		return p, err
	}
	if p.conn, err = (&net.Dialer{Timeout: 5 * time.Second}).DialContext(ctx, "tcp4", p.proc.ep.addr); err != nil {
		return p, fmt.Errorf("连不上本机助手，细节在 %s", run.logPath())
	}
	if p.ws, _, err = openWS(ctx, p.conn, "ws://"+p.proc.ep.addr+"/acp?token="+p.proc.ep.secret, "http://"+p.proc.ep.addr, nil); err != nil {
		return p, fmt.Errorf("连不上本机助手，细节在 %s", run.logPath())
	}
	p.ws.MaxPayloadBytes = maxACP
	l.logf("本机助手起来了：%s", p.proc.ep)
	return p, nil
}

// serve 报「好了」，然后两头传话，一直到断。
func (l *link) serve(ctx context.Context, p *parts) {
	l.parts = p
	l.mu.Lock()
	l.sent = true
	l.mu.Unlock()
	l.phase(Linking)
	l.out.first(ctl("ready", map[string]any{"mcpUrl": p.fwd.mcpURL()}))

	go func() { // 后端 → goose
		for {
			b, ok := l.toACP.pop()
			if !ok {
				return
			}
			p.conn.SetWriteDeadline(time.Now().Add(sendLimit))
			if sendText(p.ws, b) != nil {
				l.finish(result{err: errGooseGone})
				return
			}
		}
	}()
	go func() { // goose → 后端
		for {
			b, err := recvText(p.ws)
			if errors.Is(err, websocket.ErrFrameTooLarge) {
				l.protocol(errTooBig.Error())
				return
			}
			if err != nil || !json.Valid(b) { // 发到一半断了，会收到半条
				l.finish(result{err: errGooseGone})
				return
			}
			cut := pieces(string(b), pieceChars)
			for i, d := range cut {
				if !l.out.push(encode(acpFrame{Ch: "acp", D: d, More: i < len(cut)-1})) {
					return
				}
			}
		}
	}()
	go func() { // 规矩和技能
		for {
			b, ok := l.toFile.pop()
			if !ok {
				return
			}
			var f inFrame
			json.Unmarshal(b, &f)
			for _, r := range p.rules.handle(&f, l.logf) {
				l.out.first(r)
			}
		}
	}()
	late := time.AfterFunc(upLimit, func() {
		l.mu.Lock()
		up := !l.upAt.IsZero()
		l.mu.Unlock()
		if !up {
			l.finish(result{err: errors.New("公司服务器一直没有说能用了")})
		}
	})
	defer late.Stop()
	select {
	case <-ctx.Done():
	case <-p.proc.exited:
		l.logf("本机助手自己退了（%v），细节在 %s", p.proc.waitErr, filepath.Join(l.base, "goose.log"))
		l.finish(result{err: errGooseGone})
	}
}
