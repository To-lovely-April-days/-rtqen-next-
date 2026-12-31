package localgoose

import (
	"context"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

type gotReq struct {
	method, uri, host, body string
	header                  http.Header
}

func newForwardTest(t *testing.T, h http.HandlerFunc) (*forwarder, func() []gotReq) {
	var mu sync.Mutex
	var got []gotReq
	back := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		mu.Lock()
		got = append(got, gotReq{r.Method, r.RequestURI, r.Host, string(b), r.Header.Clone()})
		mu.Unlock()
		h(w, r)
	}))
	t.Cleanup(back.Close)
	addr := strings.TrimPrefix(back.URL, "http://")
	f, err := newForwarder(testToken, "10.8.0.3:8080", func(ctx context.Context, _, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, "tcp", addr)
	}, t.Logf)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(f.close)
	return f, func() []gotReq { mu.Lock(); defer mu.Unlock(); return got }
}

func ask(t *testing.T, method, url, body string, head map[string]string) (int, string) {
	t.Helper()
	req, _ := http.NewRequest(method, url, strings.NewReader(body))
	for k, v := range head {
		if k == "Host" {
			req.Host = v
		} else {
			req.Header.Set(k, v)
		}
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	return resp.StatusCode, readAll(resp.Body)
}

func TestForwardHeaders(t *testing.T) {
	f, got := newForwardTest(t, func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, "好") })
	base := "http://" + f.addr + "/" + f.path
	dirty := func(auth string) map[string]string {
		return map[string]string{"Authorization": auth, "X-Rtqen-Link": "假的", "X-Rtqen-Entry": "portal", "X-Real-IP": "10.8.0.9",
			"X-Forwarded-For": "1.2.3.4", "Cookie": "a=b", "Content-Type": "application/json"}
	}
	if code, body := ask(t, "POST", base+modelTail+"?x=1", "问", dirty("Bearer "+f.token)); code != 200 || body != "好" {
		t.Fatal(code, body)
	}
	for _, m := range []string{"POST", "GET", "DELETE"} {
		if code, _ := ask(t, m, base+mcpTail, "工具", dirty("Bearer 工具令牌")); code != 200 {
			t.Fatal(m, code)
		}
	}
	reqs := got()
	if len(reqs) != 4 {
		t.Fatal(len(reqs))
	}
	for i, r := range reqs {
		for _, k := range []string{"X-Rtqen-Entry", "X-Real-Ip", "X-Forwarded-For", "Cookie"} {
			if r.header.Get(k) != "" {
				t.Errorf("%s 不该带过去", k)
			}
		}
		if v := r.header.Values("X-Rtqen-Link"); len(v) != 1 || v[0] != testToken {
			t.Error("线的令牌应该只有我们自己加的那个", v)
		}
		if r.host != "10.8.0.3:8080" {
			t.Error(r.host)
		}
		if i == 0 {
			if r.header.Get("Authorization") != "" || r.uri != "/api/local-goose/model/v1/chat/completions" || r.body != "问" {
				t.Error("模型那条不对", r)
			}
		} else if r.header.Get("Authorization") != "Bearer 工具令牌" || r.uri != "/api/local-goose/mcp" {
			t.Error("工具那条不对", r)
		}
	}
}

func TestForwardRefuses(t *testing.T) {
	f, got := newForwardTest(t, func(w http.ResponseWriter, r *http.Request) {})
	base := "http://" + f.addr + "/" + f.path
	auth := map[string]string{"Authorization": "Bearer " + f.token}
	with := func(k, v string) map[string]string {
		return map[string]string{"Authorization": "Bearer " + f.token, k: v}
	}
	_, port, _ := net.SplitHostPort(f.addr)
	for _, c := range []struct {
		name, method, url string
		head              map[string]string
		code              int
	}{
		{"网页发的", "POST", base + modelTail, with("Origin", "https://evil.example"), 403},
		{"本机网页发的也不行", "POST", base + mcpTail, with("Origin", "http://"+f.addr), 403},
		{"Origin: null", "POST", base + mcpTail, with("Origin", "null"), 403},
		{"别的名字连进来", "POST", base + mcpTail, with("Host", "evil.example:"+port), 403},
		{"localhost 也不认", "POST", base + mcpTail, with("Host", "localhost:"+port), 403},
		{"没有随机那段", "POST", "http://" + f.addr + mcpTail, auth, 404},
		{"随机那段不对", "POST", "http://" + f.addr + "/" + newSecret() + mcpTail, auth, 404},
		{"模型没带令牌", "POST", base + modelTail, nil, 401},
		{"模型令牌不对", "POST", base + modelTail, map[string]string{"Authorization": "Bearer x"}, 401},
		{"模型只收 POST", "GET", base + modelTail, auth, 404},
		{"问有哪些模型", "GET", base + "/model/v1/models", auth, 404},
		{"别的后端地址", "POST", base + "/../../api/auth/me", auth, 404},
		{"绕路", "POST", base + "/mcp/../../auth/me", auth, 404},
		{"编过码的绕路", "POST", base + "/mcp%2F..%2Fx", auth, 404},
		{"工具只收三种", "PUT", base + mcpTail, auth, 404},
	} {
		if code, body := ask(t, c.method, c.url, "", c.head); code != c.code {
			t.Errorf("%s：回了 %d，应该 %d（%s）", c.name, code, c.code, body)
		}
	}
	if n := len(got()); n != 0 {
		t.Errorf("挡下的不该到后端（到了 %d 个）", n)
	}
	if strings.Contains(f.mcpURL(), testToken) || strings.Contains(f.mcpURL(), f.token) {
		t.Error("给后端的地址里带了令牌")
	}
}

// 一个字一个字转，不攒；关了以后正在转的马上断。
func TestForwardStreamsAndCloses(t *testing.T) {
	gone := make(chan struct{})
	f, _ := newForwardTest(t, func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprint(w, "一")
		w.(http.Flusher).Flush()
		<-r.Context().Done()
		close(gone)
	})
	req, _ := http.NewRequest("POST", "http://"+f.addr+"/"+f.path+mcpTail, nil)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	b := make([]byte, 10)
	if n, _ := resp.Body.Read(b); string(b[:n]) != "一" {
		t.Fatal("第一个字没有马上过来")
	}
	f.close()
	if _, err := io.ReadAll(resp.Body); err == nil {
		t.Error("关了以后应该断")
	}
	select {
	case <-gone:
	case <-time.After(3 * time.Second):
		t.Error("后端那头没有跟着断")
	}
	if c, err := net.Dial("tcp", f.addr); err == nil {
		c.Close()
		t.Error("关了以后还连得上")
	}
}

func TestForwardSaysPlainlyWhenLinkDown(t *testing.T) {
	f, err := newForwarder(testToken, "10.8.0.3:8080", func(context.Context, string, string) (net.Conn, error) { return nil, io.ErrClosedPipe }, t.Logf)
	if err != nil {
		t.Fatal(err)
	}
	defer f.close()
	code, body := ask(t, "POST", "http://"+f.addr+"/"+f.path+mcpTail, "", nil)
	if code != 502 || strings.Contains(body, "10.8.0.3") {
		t.Error(code, body)
	}
}
