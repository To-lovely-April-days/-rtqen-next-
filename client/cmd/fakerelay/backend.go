package main

import (
	"context"
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"log"
	"net"
	"net/http"
	"net/http/httputil"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"

	"golang.zx2c4.com/wireguard/conn"
	"golang.zx2c4.com/wireguard/device"
	"golang.zx2c4.com/wireguard/tun/netstack"
)

// 对着真后端测：通道是真的 WireGuard，通道里的 10.8.0.3:8080 不再是假的公司系统，而是照正式部署里 nginx 的样子
// 把请求转给本机起着的后端（X-Real-IP、X-Forwarded-For 写成来访的通道地址）。tools/check-backend.py 用它。
//
//	FAKE_BACKEND=http://127.0.0.1:8590 go run ./cmd/fakerelay <放东西的文件夹>
//
// 在文件夹里写三样：doors.txt（门铃钥匙，编进客户端用的那一行字）、rtqen-keys-import.json（要导进后端的钥匙文件）、
// calls.jsonl（经过这里的每个请求：从哪来、方法、地址、回了几号）。
//
//	FAKE_WEB=文件夹          不是 /api/ 的地址从这个文件夹里拿（打好包的界面），不给就回一页占位的
//	FAKE_NGINX=文件          web/nginx.conf.template：把里面写的内容安全策略也带给网页（要和 FAKE_WEB 一起用）
//	FAKE_LAN=127.0.0.1:18080  另外开一个入口当作「公司内网」，来访地址写成 192.168.77.5
//	FAKE_PORT=51998           中转的 UDP 端口，默认 51998
//
// 在文件夹里建一个叫 cut 的空文件，就把经过这里的 WebSocket 全都掐断（模拟网络断了一下），别的请求不动；掐完文件会删掉。
const (
	poolSize = 6
	doorAddr = "10.8.0.250"
	lanIP    = "192.168.77.5"
)

// lines 是现在经过这里的 WebSocket，掐断它们用。
type lines struct {
	mu   sync.Mutex
	n    int
	cuts map[int]context.CancelFunc
}

func (l *lines) add(cancel context.CancelFunc) (done func()) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.n++
	id := l.n
	l.cuts[id] = cancel
	return func() { l.mu.Lock(); delete(l.cuts, id); l.mu.Unlock() }
}

func (l *lines) cut() {
	l.mu.Lock()
	defer l.mu.Unlock()
	log.Printf("掐断 %d 根 WebSocket", len(l.cuts))
	for _, c := range l.cuts {
		c()
	}
}

var open = &lines{cuts: map[int]context.CancelFunc{}}

type callLog struct {
	mu sync.Mutex
	f  *os.File
}

func (l *callLog) add(via, from, method, path string, status int) {
	raw, _ := json.Marshal(map[string]any{"via": via, "from": from, "method": method, "path": path, "status": status})
	l.mu.Lock()
	l.f.Write(append(raw, '\n'))
	l.mu.Unlock()
}

type statusWriter struct {
	http.ResponseWriter
	status int
}

func (w *statusWriter) WriteHeader(code int)        { w.status = code; w.ResponseWriter.WriteHeader(code) }
func (w *statusWriter) Unwrap() http.ResponseWriter { return w.ResponseWriter }

// front 是照着 web/nginx.conf.template 做的那一层。via 是 tunnel 或 lan。
func front(target *url.URL, web, csp string, calls *callLog, via string) http.Handler {
	proxy := &httputil.ReverseProxy{
		FlushInterval: -1,
		Rewrite: func(pr *httputil.ProxyRequest) {
			pr.SetURL(target)
			pr.Out.Host = pr.In.Host
			ip, _, _ := net.SplitHostPort(pr.In.RemoteAddr)
			if via == "lan" {
				ip = lanIP
			}
			pr.Out.Header.Set("X-Real-IP", ip)
			pr.Out.Header.Set("X-Forwarded-For", ip)
			pr.Out.Header.Set("X-Forwarded-Proto", "http")
		},
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasPrefix(r.URL.Path, "/api/") {
			if web == "" {
				w.Header().Set("Content-Type", "text/html; charset=utf-8")
				fmt.Fprint(w, "<!doctype html><meta charset=utf-8><p>界面没有放进来（FAKE_WEB）")
				return
			}
			if csp != "" {
				w.Header().Set("Content-Security-Policy", csp)
			}
			p := filepath.Join(web, filepath.FromSlash(filepath.Clean("/"+r.URL.Path)))
			if st, err := os.Stat(p); err != nil || st.IsDir() {
				p = filepath.Join(web, "index.html")
			}
			http.ServeFile(w, r, p)
			return
		}
		if strings.EqualFold(r.Header.Get("Upgrade"), "websocket") {
			ctx, cancel := context.WithCancel(r.Context()) // 取消了，转发的那一层会把两头的连接都关掉
			defer open.add(cancel)()
			defer cancel()
			r = r.WithContext(ctx)
		}
		sw := &statusWriter{ResponseWriter: w, status: 200}
		proxy.ServeHTTP(sw, r)
		from, _, _ := net.SplitHostPort(r.RemoteAddr)
		calls.add(via, from, r.Method, r.URL.Path, sw.status)
	})
}

func runBackend(backend, dir string) {
	target, err := url.Parse(backend)
	if err != nil || target.Host == "" {
		log.Fatalf("FAKE_BACKEND 写得不对：%s", backend)
	}
	port := 51998
	fmt.Sscanf(os.Getenv("FAKE_PORT"), "%d", &port)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		log.Fatal(err)
	}
	f, err := os.OpenFile(filepath.Join(dir, "calls.jsonl"), os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0o600)
	if err != nil {
		log.Fatal(err)
	}
	calls := &callLog{f: f}
	b64 := base64.StdEncoding.EncodeToString

	// 钥匙：一把门铃，几把备用的，格式和 deploy/wg-relay/wg-relay.sh 写出来的一样
	sPriv, sPub := keypair()
	uapi := fmt.Sprintf("private_key=%s\nlisten_port=%d\n", hex.EncodeToString(sPriv), port)
	peer := func(addr string) string {
		priv, pub := keypair()
		psk := make([]byte, 32)
		rand.Read(psk)
		uapi += fmt.Sprintf("public_key=%s\npreshared_key=%s\nallowed_ip=%s/32\n", hex.EncodeToString(pub), hex.EncodeToString(psk), addr)
		return fmt.Sprintf("[Interface]\nPrivateKey = %s\nAddress = %s/24\n\n[Peer]\nPublicKey = %s\nPresharedKey = %s\nEndpoint = 127.0.0.1:%d\nAllowedIPs = 10.8.0.0/24\nPersistentKeepalive = 25\n",
			b64(priv), addr, b64(sPub), b64(psk), port)
	}
	door := peer(doorAddr)
	keys := []map[string]string{}
	for i := 0; i < poolSize; i++ {
		addr := fmt.Sprintf("10.8.0.%d", 20+i)
		keys = append(keys, map[string]string{"name": fmt.Sprintf("rtqen-pool-%03d", i+1), "address": addr, "conf": peer(addr)})
	}
	raw, _ := json.Marshal(map[string]any{"doors": []map[string]string{{"name": "rtqen-door-1", "address": doorAddr}}, "keys": keys})

	tun, tnet, err := netstack.CreateNetTUN([]netip.Addr{netip.MustParseAddr("10.8.0.3")}, nil, 1420)
	if err != nil {
		log.Fatal(err)
	}
	dev := device.NewDevice(tun, conn.NewStdNetBind(), device.NewLogger(device.LogLevelError, "fakerelay: "))
	if err := dev.IpcSet(uapi); err != nil {
		log.Fatal(err)
	}
	if err := dev.Up(); err != nil {
		log.Fatal(err)
	}
	ln, err := tnet.ListenTCP(&net.TCPAddr{Port: 8080})
	if err != nil {
		log.Fatal(err)
	}
	web, csp := os.Getenv("FAKE_WEB"), ""
	if p := os.Getenv("FAKE_NGINX"); p != "" {
		text, err := os.ReadFile(p)
		m := regexp.MustCompile(`set \$csp "([^"]+)";`).FindSubmatch(text)
		if err != nil || m == nil {
			log.Fatalf("FAKE_NGINX 里没找到内容安全策略：%s", p)
		}
		csp = string(m[1])
	}
	go func() {
		for ; ; time.Sleep(50 * time.Millisecond) {
			if os.Remove(filepath.Join(dir, "cut")) == nil {
				open.cut()
			}
		}
	}()
	if addr := os.Getenv("FAKE_LAN"); addr != "" {
		go func() { log.Fatal(http.ListenAndServe(addr, front(target, web, csp, calls, "lan"))) }()
		log.Printf("当作公司内网的入口：http://%s", addr)
	}
	// 都开好了再写文件：等着的脚本看到文件就能接着做
	os.WriteFile(filepath.Join(dir, "rtqen-keys-import.json"), raw, 0o600)
	os.WriteFile(filepath.Join(dir, "doors.txt"), []byte(b64([]byte(door+"---\n"))), 0o600)
	log.Printf("中转开着：UDP 127.0.0.1:%d，通道里 10.8.0.3:8080 转给 %s", port, backend)
	srv := &http.Server{Handler: front(target, web, csp, calls, "tunnel"), ReadHeaderTimeout: 15 * time.Second}
	log.Fatal(srv.Serve(ln))
}
