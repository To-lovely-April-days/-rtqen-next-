package localgoose

import (
	"context"
	"errors"
	"math/rand/v2"
	"net"
	"path/filepath"
	"regexp"
	"slices"
	"sync"
	"sync/atomic"
	"time"
)

// Phase 是本机助手现在的样子，界面按它显示（docs/本机助手接口.md 5.1）。
type Phase string

const (
	Unsupported  Phase = "unsupported"   // 这种电脑没有
	SignedOut    Phase = "signed_out"    // 没登录，或者还没认出是谁
	Off          Phase = "off"           // 没开
	NeedDownload Phase = "need_download" // 开了，程序还没下
	Downloading  Phase = "downloading"
	Verifying    Phase = "verifying"
	Starting     Phase = "starting"
	Linking      Phase = "linking" // 正在连，或者断了等着重连
	Ready        Phase = "ready"
	Failed       Phase = "failed" // 停着，看 error；用户点「重试」才再来
)

// Progress 是下载到哪了。
type Progress struct {
	Done  int64 `json:"done"`
	Total int64 `json:"total"`
}

// Status 是给界面的全部。里面没有端口、密钥、令牌。
type Status struct {
	API        int       `json:"api"`
	Phase      Phase     `json:"phase"`
	Enabled    bool      `json:"enabled"`
	Error      string    `json:"error"`
	DeviceID   string    `json:"deviceId"`
	DeviceName string    `json:"deviceName"`
	Folder     string    `json:"folder"`
	Download   *Progress `json:"download"`
}

// Config 是主程序给的。
type Config struct {
	Dir           string   // 各账号的数据放在哪；每个账号在下面各有一个文件夹
	BinDir        string   // goose 程序放在哪（所有账号共用）
	Own           []string // RTQEN 自己放东西的文件夹：它们自己、上级、下级不能当工作文件夹
	DeviceID      string
	DeviceName    string
	ClientVersion string
	// Auth 页面现在的登录令牌和终端编号；没登录是空的。变了要叫 AuthChanged。
	Auth func() (token, terminal string)
	// Who 这个令牌是哪个账号的。
	Who func(ctx context.Context, token, terminal string) (string, error)
	// Dial 经公司通道连公司服务器；Host 是它在通道里的地址。
	Dial func(ctx context.Context, network, addr string) (net.Conn, error)
	Host func() string
	// Source 从哪下 goose。
	Source func(ctx context.Context) (Source, error)
	// Choose 弹系统的选文件夹窗口；没选返回空。
	Choose func(start string) string
	Logf   func(format string, args ...any)
}

// Service 是总管。所有的事都在 Run 里一件一件做；别的函数只改「想要什么」，再把手上这件事喊停、让它重新看一遍。
type Service struct {
	cfg   Config
	pin   *pin
	fetch *fetcher

	mu       sync.Mutex
	token    string // 现在用的登录令牌；空的就是没登录
	terminal string
	refused  string // 后端说不能用了的那个令牌：等页面换了新的再来
	uid      string
	set      settings
	want     bool   // 用户点过下载
	fail     string // 停着的原因；空的就是没停
	refetch  bool   // 停着是因为程序没下好、被换过：「重试」就是再下
	stuck    bool   // 版本对不上：「重试」也没用，要更新 RTQEN
	banned   string // 没有对话权限的账号：换人之前不再连
	banWhy   string
	phase    Phase
	note     string // 不是停着，但要告诉用户的一句
	backoff  time.Duration
	kick     context.CancelFunc
	busy     chan struct{} // 手上这件事做完了就关

	picking atomic.Bool
	quit    context.CancelFunc
	life    context.Context
	started atomic.Bool
	done    chan struct{}

	extraEnv map[string]string // 只有测试用
	firstGap time.Duration     // 第一次隔多久重连；测试里调小
}

// NewService 建好，还没开始（叫 Run 才开始）。
func NewService(cfg Config) *Service { return newService(cfg, thisPin()) }

func newService(cfg Config, p *pin) *Service {
	s := &Service{cfg: cfg, pin: p, done: make(chan struct{}), busy: make(chan struct{}), kick: func() {}, firstGap: time.Second}
	if p != nil {
		s.fetch = &fetcher{dir: filepath.Join(cfg.BinDir, Version), pin: p, source: cfg.Source, wait: time.Second, logf: cfg.Logf}
	}
	s.life, s.quit = context.WithCancel(context.Background())
	close(s.busy)
	s.backoff = s.firstGap
	s.token, s.terminal = cfg.Auth()
	s.phase = s.idle()
	return s
}

var safeUser = regexp.MustCompile(`^[A-Za-z0-9-]{1,64}$`)

func (s *Service) base() string         { return filepath.Join(s.cfg.Dir, s.uid) }
func (s *Service) settingsPath() string { return filepath.Join(s.base(), "settings.json") }

// idle 按现在知道的算出该是什么样子。要拿着锁叫。
func (s *Service) idle() Phase {
	switch {
	case s.pin == nil:
		return Unsupported
	case s.token == "" || s.uid == "":
		return SignedOut
	case s.fail != "":
		return Failed
	case !s.set.Enabled:
		return Off
	case s.fetch.ready():
		return Linking
	case s.want:
		return Downloading
	}
	return NeedDownload
}

// again 想要的变了：喊停手上的事，重新看一遍。要拿着锁叫。
func (s *Service) again() {
	s.phase = s.idle()
	s.backoff = s.firstGap
	s.kick()
}

// Status 现在的样子。
func (s *Service) Status() Status {
	s.mu.Lock()
	defer s.mu.Unlock()
	st := Status{API: API, Phase: s.phase, Enabled: s.set.Enabled, DeviceID: s.cfg.DeviceID, DeviceName: s.cfg.DeviceName, Folder: s.set.Folder}
	if st.Error = s.fail; st.Error == "" {
		st.Error = s.note
	}
	if s.phase == Downloading || s.phase == Verifying || s.phase == NeedDownload {
		p := &Progress{}
		p.Done, p.Total = s.fetch.progress()
		st.Download = p
	}
	return st
}

// AuthChanged 页面的登录状态变了（登录、退出、换了人、被顶下线）：上一次登录的那根线马上断。
func (s *Service) AuthChanged() {
	token, terminal := s.cfg.Auth()
	s.mu.Lock()
	defer s.mu.Unlock()
	if token != "" && token == s.refused {
		token = ""
	}
	if token == s.token {
		s.terminal = terminal
		return
	}
	s.token, s.terminal, s.uid, s.set = token, terminal, "", settings{}
	s.want, s.fail, s.refetch, s.stuck, s.note = false, "", false, false, ""
	s.again()
}

// Enable 打开（记住）；停着的时候就是「重试」。
func (s *Service) Enable() Status {
	s.known(10 * time.Second)
	s.mu.Lock()
	if s.uid != "" && !(s.set.Enabled && s.fail == "") { // 本来就好好开着的，别打断
		s.set.Enabled, s.want, s.refetch, s.fail = true, s.want || s.refetch, false, ""
		switch {
		case s.stuck:
			s.fail = sayOld
		case s.uid == s.banned:
			s.fail = s.banWhy
		}
		s.keep()
		s.again()
	}
	s.mu.Unlock()
	return s.Status()
}

const sayOld = "更新 RTQEN 以后，助手才能在这台电脑上干活"

// known 刚登录、还没问到是谁的时候，等一等。
func (s *Service) known(limit time.Duration) {
	for end := time.Now().Add(limit); ; time.Sleep(100 * time.Millisecond) {
		s.mu.Lock()
		waiting := s.pin != nil && s.token != "" && s.uid == ""
		s.mu.Unlock()
		if !waiting || time.Now().After(end) {
			return
		}
	}
}

// Disable 关掉（记住）：断线、关 goose、停下载。等关干净了再返回。
func (s *Service) Disable() Status {
	s.mu.Lock()
	if s.uid != "" {
		s.set.Enabled, s.want, s.note, s.fail, s.refetch = false, false, "", "", false
		s.keep()
		s.again()
	}
	busy := s.busy
	s.mu.Unlock()
	select {
	case <-busy:
	case <-time.After(6 * time.Second):
	}
	return s.Status()
}

// Download 开始下，或者接着下。
func (s *Service) Download() Status {
	s.mu.Lock()
	if s.pin != nil && s.uid != "" && s.set.Enabled && !s.want && !s.stuck && s.uid != s.banned && !s.fetch.ready() {
		s.want, s.fail, s.refetch = true, "", false
		s.again()
	}
	s.mu.Unlock()
	return s.Status()
}

// CancelDownload 先不下了；下了一半的留着。
func (s *Service) CancelDownload() Status {
	s.mu.Lock()
	if s.want {
		s.want = false
		s.again()
	}
	busy := s.busy
	s.mu.Unlock()
	select {
	case <-busy:
	case <-time.After(6 * time.Second):
	}
	return s.Status()
}

// PickFolder 弹系统的窗口让人挑工作文件夹。只有这一条路能换文件夹：网页和后端都给不了路径。
// 挑了个不能用的，返回错误，现在用的不变。
func (s *Service) PickFolder() (Status, error) {
	if !s.picking.CompareAndSwap(false, true) {
		return s.Status(), nil
	}
	defer s.picking.Store(false)
	s.mu.Lock()
	uid, start := s.uid, s.set.Folder
	s.mu.Unlock()
	if uid == "" {
		return s.Status(), nil
	}
	path := s.cfg.Choose(start)
	if path == "" {
		return s.Status(), nil
	}
	path = filepath.Clean(path)
	if err := checkFolder(path, s.cfg.Own); err != nil {
		return s.Status(), err
	}
	s.mu.Lock()
	if s.uid == uid { // 挑的时候换了人就不算
		s.set.Folder = path
		if !slices.Contains(s.set.Folders, path) {
			s.set.Folders = append(slices.Clone(s.set.Folders), path)
		}
		s.keep()
	}
	s.mu.Unlock()
	return s.Status(), nil
}

// keep 把设置存下来。要拿着锁叫。
func (s *Service) keep() {
	if err := s.set.save(s.settingsPath()); err != nil {
		s.cfg.Logf("本机助手：设置存不下来：%v", err)
	}
}

// Stop 软件要退出：断线、关 goose。最多等 5 秒。
func (s *Service) Stop() {
	s.quit()
	if !s.started.Load() {
		return
	}
	select {
	case <-s.done:
	case <-time.After(5 * time.Second):
		s.cfg.Logf("本机助手：5 秒没关干净")
	}
}

// Run 一直转到 Stop。
func (s *Service) Run() {
	s.started.Store(true)
	defer close(s.done)
	for s.life.Err() == nil {
		ctx, cancel := context.WithCancel(s.life)
		busy := make(chan struct{})
		s.mu.Lock()
		s.kick, s.busy = cancel, busy
		s.phase = s.idle()
		now, token, terminal, uid := s.phase, s.token, s.terminal, s.uid
		base := s.base()
		s.mu.Unlock()

		switch {
		case now == SignedOut && token != "":
			s.identify(ctx, token, terminal)
		case now == Downloading:
			s.download(ctx)
		case now == Linking:
			s.connect(ctx, token, terminal, uid, base)
		default:
			<-ctx.Done()
		}
		cancel()
		close(busy)
	}
}

// gap 这次要等多久再来，下次翻倍，最多 30 秒，加一点随机免得大家同时来。
func (s *Service) gap() time.Duration {
	s.mu.Lock()
	defer s.mu.Unlock()
	d := s.backoff
	s.backoff = min(d*2, 30*time.Second)
	return min(d+time.Duration(rand.Int64N(int64(d)/4+1)), 30*time.Second)
}

func rest(ctx context.Context, d time.Duration) {
	select {
	case <-ctx.Done():
	case <-time.After(d):
	}
}

// identify 问公司服务器现在登录的是谁，读出这个账号在这台电脑上的设置。
func (s *Service) identify(ctx context.Context, token, terminal string) {
	qctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	uid, err := s.cfg.Who(qctx, token, terminal)
	cancel()
	if err == nil && !safeUser.MatchString(uid) {
		err = errors.New("账号编号不对")
	}
	if err != nil {
		if ctx.Err() == nil {
			rest(ctx, s.gap())
		}
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.token != token {
		return
	}
	s.uid, s.backoff = uid, s.firstGap
	s.set = loadSettings(s.settingsPath())
	if uid == s.banned {
		s.fail = s.banWhy
	}
}

func (s *Service) download(ctx context.Context) {
	err := s.fetch.download(ctx)
	if err == nil {
		s.show(ctx, Verifying)
		if err = s.fetch.unpack(ctx); err == nil && !s.fetch.ready() {
			err = errors.New("本机助手的程序刚放好就不见了，多半是被杀毒软件删掉了。请联系管理员，把 RTQEN 加进杀毒软件的信任名单再试。")
		}
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if ctx.Err() != nil { // 用户取消了、退出登录了
		return
	}
	s.want = false
	if err != nil {
		s.cfg.Logf("本机助手：%v", err)
		s.fail, s.refetch = err.Error(), true
	}
}

// show 改现在的样子；这件事已经被喊停的话就不改了。
func (s *Service) show(ctx context.Context, p Phase) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if ctx.Err() == nil {
		s.phase = p
		if p == Ready {
			s.note = ""
		}
	}
}

// connect 连一次，一直用到断；断了按原因决定停下，还是等一会儿再来。
func (s *Service) connect(ctx context.Context, token, terminal, uid, base string) {
	l := &link{
		dial: s.cfg.Dial, host: s.cfg.Host(), token: token, terminal: terminal, fetch: s.fetch, base: base,
		hello: map[string]any{"api": API, "deviceId": s.cfg.DeviceID, "deviceName": s.cfg.DeviceName, "platform": s.pin.platform,
			"clientVersion": s.cfg.ClientVersion, "gooseVersion": Version},
		folder: func(asked *string) map[string]any {
			s.mu.Lock()
			set := s.set
			mine := s.uid == uid
			s.mu.Unlock()
			if !mine {
				set = settings{}
			}
			return set.answer(asked, s.cfg.Own)
		},
		phase:    func(p Phase) { s.show(ctx, p) },
		logf:     s.cfg.Logf,
		extraEnv: s.extraEnv,
	}
	r := l.run(ctx)
	if wait := s.settle(ctx, token, uid, r); wait > 0 {
		s.show(ctx, Linking)
		rest(ctx, wait)
	}
}

// settle 看这根线是怎么断的，返回隔多久再连；0 是马上重新看一遍（停着的就停着）。
func (s *Service) settle(ctx context.Context, token, uid string, r result) time.Duration {
	if ctx.Err() != nil { // 是我们自己要关的
		return 0
	}
	if r.up >= time.Minute {
		s.mu.Lock()
		s.backoff = s.firstGap
		s.mu.Unlock()
	}
	if r.err != nil {
		s.cfg.Logf("本机助手：%v", r.err)
	}
	stop := func(change func()) time.Duration {
		s.mu.Lock()
		defer s.mu.Unlock()
		if s.token == token {
			change()
		}
		return 0
	}
	if r.failed != "" {
		s.cfg.Logf("本机助手：%s", r.failed)
		return stop(func() { s.fail, s.refetch = r.failed, r.swapped })
	}
	switch r.code {
	case byeLogin:
		return stop(func() { s.refused, s.token, s.uid, s.set, s.note = token, "", "", settings{}, r.message })
	case byeNotAllowed:
		return stop(func() { s.fail, s.banned, s.banWhy = r.message, uid, r.message })
	case byeVersion:
		return stop(func() { s.fail, s.stuck = sayOld, true })
	case byeDevice, byeReplaced:
		return stop(func() { s.fail = r.message })
	case byeUnasked:
		return stop(func() {
			s.fail, s.set.Enabled = r.message, false
			s.keep()
		})
	case byeRestart:
		if r.up > 0 { // 马上重连一次；刚连上又叫重来的，照样隔一会儿
			return time.Millisecond
		}
	}
	if r.status == 403 { // 钥匙或者来历不对，急也没用
		return 30 * time.Second
	}
	return s.gap()
}
