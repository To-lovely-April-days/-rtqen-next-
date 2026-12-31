package localgoose

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"log"
	"net"
	"net/http"
	"net/http/httputil"
	"strings"
	"time"
)

const (
	mcpTail   = "/mcp"
	modelTail = "/model/v1/chat/completions"
	apiPrefix = "/api/local-goose"
	linkHead  = "X-Rtqen-Link"
)

// forwarder 是本机转发口：只听 127.0.0.1，只转「公司工具」和「问模型」两处，经公司通道交给后端。
// linkToken 只在这里的内存里：goose 和它跑的命令看不到，不写盘、不进日志、不给界面。
type forwarder struct {
	addr  string // 127.0.0.1:端口
	path  string // 每次都换的随机一段
	token string // 模型那条要带的本机令牌

	linkToken string
	host      string
	srv       *http.Server
	proxy     *httputil.ReverseProxy
}

func newForwarder(linkToken, host string, dial func(context.Context, string, string) (net.Conn, error), logf func(string, ...any)) (*forwarder, error) {
	ln, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		return nil, err
	}
	f := &forwarder{addr: ln.Addr().String(), path: newSecret(), token: newSecret(), linkToken: linkToken, host: host}
	f.proxy = &httputil.ReverseProxy{
		FlushInterval: -1, // 收到就转，不攒
		Transport: &http.Transport{
			Proxy: nil, DialContext: dial, MaxIdleConnsPerHost: 8, IdleConnTimeout: 60 * time.Second, DisableCompression: true,
		},
		ErrorLog: log.New(logWriter(logf), "", 0),
		Rewrite: func(pr *httputil.ProxyRequest) {
			tail := strings.TrimPrefix(pr.In.URL.Path, "/"+f.path)
			pr.Out.URL.Scheme, pr.Out.URL.Host, pr.Out.URL.Path = "http", host, apiPrefix+tail
			pr.Out.URL.RawPath, pr.Out.URL.RawQuery = "", ""
			pr.Out.Host = host
			for k := range pr.Out.Header {
				// 本机上的程序不能替自己编来历；登录 cookie 也不该从这里过
				if strings.HasPrefix(k, "X-Rtqen-") || k == "X-Real-Ip" || k == "Cookie" {
					pr.Out.Header.Del(k)
				}
			}
			if tail == modelTail {
				pr.Out.Header.Del("Authorization")
			}
			pr.Out.Header.Set(linkHead, f.linkToken)
		},
		ErrorHandler: func(w http.ResponseWriter, r *http.Request, err error) {
			if r.Context().Err() == nil {
				logf("本机助手：转给公司服务器没成：%v", err)
			}
			refuse(w, http.StatusBadGateway, "LOCAL_FORWARD_FAILED", "和公司的连接断了")
		},
	}
	f.srv = &http.Server{Handler: f, ReadHeaderTimeout: 15 * time.Second, ErrorLog: f.proxy.ErrorLog}
	go f.srv.Serve(ln)
	return f, nil
}

type logWriter func(string, ...any)

func (w logWriter) Write(b []byte) (int, error) {
	w("本机助手的转发口：%s", strings.TrimSpace(string(b)))
	return len(b), nil
}

func (f *forwarder) mcpURL() string { return "http://" + f.addr + "/" + f.path + mcpTail }

// close 马上关：正在转的也断掉。
func (f *forwarder) close() {
	f.srv.Close()
	f.proxy.Transport.(*http.Transport).CloseIdleConnections()
}

func same(a, b string) bool { return subtle.ConstantTimeCompare([]byte(a), []byte(b)) == 1 }

func refuse(w http.ResponseWriter, status int, code, msg string) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	json.NewEncoder(w).Encode(map[string]string{"code": code, "message": msg})
}

func (f *forwarder) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	// 网页发来的一律带 Origin；用别的名字连进来的（骗浏览器改了解析）Host 对不上
	if r.Host != f.addr || len(r.Header.Values("Origin")) > 0 {
		refuse(w, http.StatusForbidden, "FORBIDDEN", "来源不对")
		return
	}
	first, tail, _ := strings.Cut(strings.TrimPrefix(r.URL.Path, "/"), "/")
	if !same(first, f.path) {
		refuse(w, http.StatusNotFound, "NOT_FOUND", "没有这个地址")
		return
	}
	switch "/" + tail {
	case mcpTail:
		if r.Method != http.MethodPost && r.Method != http.MethodGet && r.Method != http.MethodDelete {
			break
		}
		f.proxy.ServeHTTP(w, r)
		return
	case modelTail:
		if r.Method != http.MethodPost {
			break
		}
		if !same(r.Header.Get("Authorization"), "Bearer "+f.token) {
			refuse(w, http.StatusUnauthorized, "UNAUTHORIZED", "令牌不对")
			return
		}
		f.proxy.ServeHTTP(w, r)
		return
	}
	refuse(w, http.StatusNotFound, "NOT_FOUND", "没有这个地址")
}
