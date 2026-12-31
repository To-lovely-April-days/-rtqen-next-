package local

import (
	"io"
	"net/http"
	"strings"
	"testing"

	"rtqen/client/internal/tunnel"
)

func TestGooseOnlyFromOwnWindow(t *testing.T) {
	called := ""
	s, err := Listen(tunnel.NewManager(), Hooks{Goose: func(w http.ResponseWriter, r *http.Request, name string) {
		called = r.Method + " " + name
		WriteJSON(w, 200, map[string]any{})
	}}, "secret", 0)
	if err != nil {
		t.Fatal(err)
	}
	defer s.ln.Close()
	go s.Serve()
	do := func(cookie, origin string) int {
		req, _ := http.NewRequest("POST", s.Origin()+"/__rtqen/goose/start", strings.NewReader("{}"))
		if cookie != "" {
			req.AddCookie(&http.Cookie{Name: cookieName, Value: cookie})
		}
		if origin != "" {
			req.Header.Set("Origin", origin)
		}
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		io.Copy(io.Discard, resp.Body)
		resp.Body.Close()
		return resp.StatusCode
	}
	if c := do("", ""); c != 403 || called != "" {
		t.Errorf("没带暗号：%d %q", c, called)
	}
	if c := do("secret", "https://evil.example"); c != 403 || called != "" {
		t.Errorf("别的网页叫的：%d %q", c, called)
	}
	if c := do("secret", s.Origin()); c != 200 || called != "POST start" {
		t.Errorf("自己的窗口：%d %q", c, called)
	}
}
